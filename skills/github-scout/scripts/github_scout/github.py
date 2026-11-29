"""GitHub (and npm) access with the standard library only.

Auth: GITHUB_TOKEN or GH_TOKEN, else `gh auth token` when the GitHub CLI is
installed and logged in. The command line does not call GitHub without a token.

Searches stay at half of GitHub's per-minute limit or less, counted for the
account: GitHub's own count comes back with every reply, so several machines
and tools on one token keep under the cap together. The first rate-limit answer
stops the command: no retry, no next search.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__

API = (os.environ.get("GITHUB_SCOUT_GITHUB_API") or os.environ.get("REUSE_FIRST_GITHUB_API") or "https://api.github.com")
NPM = (os.environ.get("GITHUB_SCOUT_NPM_API") or os.environ.get("REUSE_FIRST_NPM_API") or "https://registry.npmjs.org")
SKILLS = (os.environ.get("GITHUB_SCOUT_SKILLS_API") or os.environ.get("REUSE_FIRST_SKILLS_API") or "https://skills.sh/api")
MCP = (os.environ.get("GITHUB_SCOUT_MCP_API") or os.environ.get("REUSE_FIRST_MCP_API") or "https://registry.modelcontextprotocol.io/v0")
NPM_DOWNLOADS = os.environ.get("GITHUB_SCOUT_NPM_DOWNLOADS_API") or "https://api.npmjs.org"
UA = f"github-scout/{__version__}"
PROBE_TIMEOUT = 5   # seconds a live site gets to answer `look`; one try, no retries

# Searches a minute for the account: never more than this, nor more than half of GitHub's own limit (30 for
# repository search with a token, 10 for code search). GITHUB_SCOUT_SEARCHES_PER_MINUTE can lower it, not raise it.
SEARCHES_PER_MINUTE = 15
DEFAULT_LIMIT = {"search": 30, "code_search": 10}   # until GitHub says otherwise
QUOTA_FRESH = 10    # seconds a count read from a reply is trusted; older, or near the cap, GET /rate_limit reads it again
QUOTA_WAITS = 3     # minutes a search waits for the account's count to drop before the command stops


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class RateLimited(RuntimeError):
    """GitHub answered 403 or 429 for a rate limit, or other tools keep the account's search quota used up. Every
    command stops here: no retry and no next search. Not a GitHubError, so the handlers that skip one failed call
    let it through."""

    def __init__(self, status: int, message: str, wait: float | None = None):
        when = f"; GitHub's count resets in about {wait:.0f}s" if wait else ""
        super().__init__(f"GitHub rate limit (HTTP {status}): {message.rstrip('. ')}{when}. Stopped here: do not retry "
                         "it now, and do not make up for it with other GitHub calls")
        self.status = status
        self.wait = wait


def searches_per_minute() -> int:
    """The cap on searches a minute: SEARCHES_PER_MINUTE, or fewer when GITHUB_SCOUT_SEARCHES_PER_MINUTE says so."""
    try:
        n = int(os.environ.get("GITHUB_SCOUT_SEARCHES_PER_MINUTE") or SEARCHES_PER_MINUTE)
    except ValueError:
        n = SEARCHES_PER_MINUTE
    return max(1, min(n, SEARCHES_PER_MINUTE))


def search_cap(limit: int) -> int:
    """How many of GitHub's `limit` searches a minute this tool uses: half of them, and at most the cap."""
    return max(1, min(searches_per_minute(), limit // 2))


def _token() -> str | None:
    for var in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(var):
            return os.environ[var]
    gh = shutil.which("gh")
    if gh:
        try:
            out = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


class Client:
    """Thin REST/GraphQL client. `transport` can be swapped in tests; searches are paced only on the real network
    unless `pace` says otherwise, and `sleep` and `clock` (wall-clock seconds) stand in for time in tests."""

    def __init__(self, token: str | None = None, transport=None, verbose: bool = True, stamp_dir: Path | None = None,
                 pace: bool | None = None, sleep=None, clock=None):
        self.token = token if token is not None else _token()
        self.transport = transport or self._urlopen
        self.verbose = verbose
        self.stamp_dir = stamp_dir
        self.pace = self.transport == self._urlopen if pace is None else pace
        self.sleep = sleep or time.sleep
        self.clock = clock or time.time
        self.calls = 0           # every request, to any host
        self.github_calls = 0    # those to api.github.com, but GET /rate_limit: the budget of a scan counts these only
        self._last = {"search": 0.0, "code_search": 0.0}
        self._quota: dict[str, dict] = {}    # "search" / "code_search": used, limit, reset (epoch s), at (when read)
        self._no_quota = False               # the server has no /rate_limit: space the calls only

    # -- transport -------------------------------------------------------
    def _urlopen(self, method: str, url: str, headers: dict, body: bytes | None):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            # GitHub may be slow under load; skills.sh, npm and the MCP registry answer in a second or are down
            with urllib.request.urlopen(req, timeout=60 if url.startswith(API) else 20) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers or {}), exc.read()

    def _headers(self, accept: str = "application/vnd.github+json") -> dict:
        h = {"Accept": accept, "User-Agent": UA, "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _log(self, msg: str):
        if self.verbose:
            print(msg, file=sys.stderr)

    def request(self, method: str, url: str, *, accept: str | None = None, body: dict | None = None,
                headers: dict | None = None, retries: int = 3):
        h = headers or self._headers(accept or "application/vnd.github+json")
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            h["Content-Type"] = "application/json"
        github = url.startswith(API)
        for attempt in range(retries + 1):
            self.calls += 1
            if github and url != f"{API}/rate_limit":
                self.github_calls += 1
            try:
                status, rh, raw = self.transport(method, url, h, data)
            except http.client.HTTPException as exc:      # a reply cut short (IncompleteRead) or garbled
                raise ConnectionError(f"bad reply from {urllib.parse.urlsplit(url).netloc}: {exc!r}") from None
            if github:
                self._note_quota(rh)
            if status in (403, 429) and _rate_limited(rh, raw, status):
                if github:
                    raise RateLimited(status, _message(raw), _reset_in(rh, self.clock()))
                raise GitHubError(status, _message(raw))      # another host's limit: its search fails, never retried
            if status >= 500 and attempt < retries:
                self.sleep(2 * (attempt + 1))
                continue
            if status >= 400:
                raise GitHubError(status, _message(raw))
            return status, rh, raw
        raise GitHubError(599, "retries exhausted")

    # -- REST ------------------------------------------------------------
    def get(self, path: str, params: dict | None = None, accept: str | None = None):
        url = path if path.startswith("http") else f"{API}/{path.lstrip('/')}"
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        status, _, raw = self.request("GET", url, accept=accept)
        if accept and "raw" in accept:
            return raw.decode("utf-8", "replace")
        return _json(status, raw)

    def get_or_none(self, path: str, params: dict | None = None, accept: str | None = None):
        try:
            return self.get(path, params, accept)
        except GitHubError as exc:
            if exc.status in (404, 409, 451):
                return None
            raise

    # -- pacing searches ---------------------------------------------------
    def _pace(self, kind: str):
        """Before a search (`kind` "search" or "code_search"): space this machine's searches evenly, then wait while
        the account has used its share of this minute. GitHub counts every call made with the token, from any machine
        or tool, and sends the count back with each reply: machines that share a token keep under the cap together
        without talking to each other."""
        if not self.pace:
            return
        self._space(kind)
        fresh = False
        for waited in range(QUOTA_WAITS + 1):
            q = self._quota.get(kind)
            now = self.clock()
            near = q is not None and q["used"] >= search_cap(q["limit"]) - 2
            if not fresh and (q is None or now - q["at"] > QUOTA_FRESH or near):
                q, fresh, now = self._read_quota(kind), True, self.clock()
            if q is None or now >= q["reset"]:
                return                               # no count to go by, or a new minute
            cap = search_cap(q["limit"])
            if q["used"] < cap:
                q["used"] += 1                       # this search; its reply brings GitHub's own count
                return
            if waited == QUOTA_WAITS:
                break
            wait = q["reset"] - now + 1
            self._log(f"GitHub search quota: {q['used']} used this minute on this account, this tool's share is {cap}; "
                      f"waiting {wait:.0f}s")
            self.sleep(min(wait, 61))
            self._quota.pop(kind, None)
            fresh = False
        raise RateLimited(429, f"other tools kept this account at its {kind.replace('_', ' ')} share for "
                               f"{QUOTA_WAITS} minutes")

    def _space(self, kind: str):
        """Space this machine's searches evenly over the minute. With a stamp file, processes on one machine take
        turns; machines that share a token are kept apart by GitHub's count in `_pace`."""
        gap = 60.0 / search_cap(DEFAULT_LIMIT[kind])
        if self.stamp_dir is None:
            wait = self._last[kind] + gap - self.clock()
            if wait > 0:
                self.sleep(wait)
            self._last[kind] = self.clock()
            return
        self.stamp_dir.mkdir(parents=True, exist_ok=True)
        path = self.stamp_dir / f".throttle-{'code' if kind == 'code_search' else kind}"
        with open(path, "a+", encoding="utf-8") as f:
            _lock(f)
            try:
                f.seek(0)
                try:
                    last = float(f.read().strip() or 0)
                except ValueError:
                    last = 0.0
                wait = last + gap - self.clock()
                if wait > 0:
                    self.sleep(min(wait, gap * 4))
                f.seek(0)
                f.truncate()
                f.write(str(self.clock()))
                f.flush()
            finally:
                _unlock(f)

    def _note_quota(self, headers: dict):
        """Keep the account's search count from a reply's X-RateLimit-* headers."""
        low = {k.lower(): v for k, v in (headers or {}).items()}
        kind = low.get("x-ratelimit-resource")
        if kind not in DEFAULT_LIMIT:
            return
        try:
            self._quota[kind] = {"used": int(low["x-ratelimit-used"]), "limit": int(low["x-ratelimit-limit"]),
                                 "reset": float(low["x-ratelimit-reset"]), "at": self.clock()}
        except (KeyError, ValueError):
            pass

    def _read_quota(self, kind: str) -> dict | None:
        """The account's search counts from GET /rate_limit, which GitHub does not count against the limit."""
        if self._no_quota:
            return None
        try:
            status, _, raw = self.request("GET", f"{API}/rate_limit", retries=0)
            data = _json(status, raw) or {}
        except (GitHubError, OSError):
            data = {}
        now = self.clock()
        for name in DEFAULT_LIMIT:
            r = (data.get("resources") or {}).get(name) if isinstance(data, dict) else None
            try:
                self._quota[name] = {"used": int(r["used"]), "limit": int(r["limit"]), "reset": float(r["reset"]),
                                     "at": now}
            except (KeyError, TypeError, ValueError):
                pass
        if kind not in self._quota:
            self._no_quota = True                    # e.g. a proxy without the endpoint: space the searches only
            return None
        return self._quota[kind]

    def search_repos(self, q: str, sort: str = "stars", per_page: int = 30) -> list[dict]:
        return self.search_repos_total(q, sort, per_page)[0]

    def search_repos_total(self, q: str, sort: str = "stars", per_page: int = 30) -> tuple[list[dict], int]:
        """One page of a repository search and how many repos match in all. sort="" is GitHub's best match."""
        self._pace("search")
        params = {"q": q, "per_page": per_page}
        if sort:
            params.update(sort=sort, order="desc")
        data = self.get("search/repositories", params) or {}
        items = data.get("items", [])
        return items, int(data.get("total_count") or len(items))

    def search_code(self, q: str, per_page: int = 30) -> list[str]:
        if not self.token:
            raise GitHubError(401, "code search needs a token (GITHUB_TOKEN or `gh auth login`)")
        self._pace("code_search")
        items = (self.get("search/code", {"q": q, "per_page": per_page}) or {}).get("items", [])
        return sorted({i["repository"]["full_name"] for i in items if i.get("repository")})

    def repo(self, slug: str) -> dict | None:
        return self.get_or_none(f"repos/{slug}")

    def readme(self, slug: str, ref: str | None = None) -> str | None:
        return self.get_or_none(f"repos/{slug}/readme", {"ref": ref} if ref else None,
                                accept="application/vnd.github.raw")

    def file(self, slug: str, path: str, ref: str | None = None) -> str | None:
        return self.get_or_none(f"repos/{slug}/contents/{urllib.parse.quote(path)}",
                                {"ref": ref} if ref else None, accept="application/vnd.github.raw")

    def tree(self, slug: str, ref: str) -> dict | None:
        return self.get_or_none(f"repos/{slug}/git/trees/{ref}", {"recursive": "1"})

    def head(self, slug: str, branch: str) -> str | None:
        data = self.get_or_none(f"repos/{slug}/commits/{urllib.parse.quote(branch)}")
        return data.get("sha") if data else None

    def latest_release(self, slug: str) -> dict | None:
        return self.get_or_none(f"repos/{slug}/releases/latest")

    def releases(self, slug: str, per_page: int = 20) -> list[dict]:
        return self.get_or_none(f"repos/{slug}/releases", {"per_page": per_page}) or []

    def commits_since(self, slug: str, since_iso: str) -> int:
        """Commits on the default branch since a date (capped at 100)."""
        return len(self.get_or_none(f"repos/{slug}/commits", {"since": since_iso, "per_page": 100}) or [])

    def commit(self, slug: str, ref: str) -> dict | None:
        return self.get_or_none(f"repos/{slug}/commits/{urllib.parse.quote(ref)}")

    def path_commits(self, slug: str, path: str, branch: str, since_iso: str, per_page: int = 100) -> list[dict] | None:
        """Commits on a branch that touched a file or folder since a date, newest first (capped at per_page)."""
        return self.get_or_none(f"repos/{slug}/commits", {"path": path, "sha": branch, "since": since_iso,
                                                          "per_page": per_page})

    def exists(self, slug: str, path: str, ref: str) -> bool:
        """Whether a file or folder is in the repo at a commit or branch."""
        try:
            self.request("GET", f"{API}/repos/{slug}/contents/{urllib.parse.quote(path)}?"
                         + urllib.parse.urlencode({"ref": ref}))
        except GitHubError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def contributors(self, slug: str, n: int = 10) -> list[dict]:
        return self.get_or_none(f"repos/{slug}/contributors", {"per_page": n}) or []

    def compare(self, slug: str, base: str, head: str) -> dict | None:
        return self.get_or_none(f"repos/{slug}/compare/{base}...{head}")

    def starred(self, user: str, pages: int = 3) -> list[dict]:
        out: list[dict] = []
        for page in range(1, pages + 1):
            batch = self.get_or_none(f"users/{user}/starred", {"per_page": 100, "page": page}) or []
            out.extend(batch)
            if len(batch) < 100:
                break
        return out

    def graphql_repos(self, slugs: list[str]) -> dict[str, dict]:
        """Metadata for many repos, 40 per query. Returns {lower slug: REST-shaped dict}."""
        out: dict[str, dict] = {}
        fields = ("nameWithOwner description stargazerCount createdAt pushedAt isArchived isFork "
                  "homepageUrl primaryLanguage{name} "
                  "repositoryTopics(first:12){nodes{topic{name}}} defaultBranchRef{name}")
        for start in range(0, len(slugs), 40):
            chunk = slugs[start : start + 40]
            parts = []
            for n, slug in enumerate(chunk):
                owner, name = slug.split("/", 1)
                parts.append(f'r{n}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ {fields} }}')
            query = "query {\n" + "\n".join(parts) + "\n}"
            if not self.token:
                for slug in chunk:  # anonymous GraphQL is not allowed; fall back to REST
                    data = self.repo(slug)
                    if data:
                        out[data["full_name"].lower()] = data
                        out.setdefault(slug.lower(), data)
                continue
            status, _, raw = self.request("POST", f"{API}/graphql", body={"query": query})
            payload = _json(status, raw) or {}
            for n, slug in enumerate(chunk):
                node = (payload.get("data") or {}).get(f"r{n}")
                if node:
                    rest = _graphql_to_rest(node)
                    out[rest["full_name"].lower()] = rest
                    out.setdefault(slug.lower(), rest)
        return out

    def tarball(self, slug: str, ref: str, dest: Path) -> Path:
        """Download and safely extract a tarball of `ref` into `dest` (created)."""
        _, _, raw = self.request("GET", f"{API}/repos/{slug}/tarball/{ref}",
                                 headers=self._headers("application/vnd.github+json"))
        dest.mkdir(parents=True, exist_ok=False)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            root = dest.resolve()
            for member in tar.getmembers():
                parts = member.name.split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                member.name = parts[1]
                target = (dest / member.name).resolve()
                if root not in target.parents and target != root:
                    continue  # path traversal
                if member.issym() or member.islnk():
                    continue  # links are not needed for reading source
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tar.extractfile(member)
                    if src is not None:
                        target.write_bytes(src.read())
        return dest

    # -- directories -----------------------------------------------------
    def _get_json(self, url: str):
        status, _, raw = self.request("GET", url, headers={"User-Agent": UA, "Accept": "application/json"})
        return _json(status, raw)

    def skills_search(self, text: str, limit: int = 30) -> list[tuple[str, int, str]]:
        """skills.sh search: [(owner/repo, installs, skill id)], most installed first."""
        data = self._get_json(f"{SKILLS}/search?" + urllib.parse.urlencode({"q": text, "limit": limit})) or {}
        out = []
        for item in data.get("skills", []):
            slug = github_slug(f"github.com/{item.get('source', '')}")
            if slug:
                out.append((slug, int(item.get("installs") or 0), str(item.get("skillId") or item.get("name") or "")))
        return out

    def mcp_search(self, text: str, limit: int = 30) -> list[str]:
        """Official MCP registry search: GitHub repositories of matching servers."""
        data = self._get_json(f"{MCP}/servers?" + urllib.parse.urlencode({"search": text, "limit": limit})) or {}
        slugs = []
        for item in data.get("servers", []):
            url = ((item.get("server") or {}).get("repository") or {}).get("url") or ""
            slug = github_slug(url)
            if slug and slug.lower() not in {s.lower() for s in slugs}:
                slugs.append(slug)
        return slugs

    # -- outside GitHub: is it live, is it used ---------------------------
    def reachable(self, url: str, timeout: float = PROBE_TIMEOUT) -> bool:
        """Whether a site answers: HEAD, then GET when HEAD is not allowed; one try each, no token, a short timeout.
        A bot wall (401, 403, 429) is a site that answers; 404, 410 and 5xx are not."""
        for method in ("HEAD", "GET"):
            try:
                status = self._probe(method, url, timeout)
            except (OSError, http.client.HTTPException, ValueError):
                return False
            if status < 400 or status in (401, 403, 429):
                return True
            if status not in (405, 501):
                return False
        return False

    def _probe(self, method: str, url: str, timeout: float) -> int:
        headers = {"User-Agent": UA}
        if self.transport != self._urlopen:
            return self.transport(method, url, headers, None)[0]
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:   # the body is never read
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def npm_downloads(self, name: str) -> int | None:
        """An npm package's downloads in the last month; None when it is not published or npm does not answer."""
        url = f"{NPM_DOWNLOADS}/downloads/point/last-month/{urllib.parse.quote(name, safe='@/')}"
        try:
            status, _, raw = self.request("GET", url, headers={"User-Agent": UA, "Accept": "application/json"}, retries=0)
            data = _json(status, raw)
        except (GitHubError, OSError):
            return None
        return int(data.get("downloads") or 0) if isinstance(data, dict) else None

    # -- npm -------------------------------------------------------------
    def npm_search(self, text: str, size: int = 20) -> list[str]:
        url = f"{NPM}/-/v1/search?" + urllib.parse.urlencode({"text": text, "size": size})
        status, _, raw = self.request("GET", url, headers={"User-Agent": UA, "Accept": "application/json"})
        slugs = []
        for obj in (_json(status, raw) or {}).get("objects", []):
            links = obj.get("package", {}).get("links", {})
            slug = github_slug(links.get("repository") or "") or github_slug(links.get("homepage") or "")
            if slug:
                slugs.append(slug)
        return slugs


def _lock(f):
    try:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
    except ImportError:  # Windows: no cross-process lock; each process still spaces its own calls
        pass


def _unlock(f):
    try:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except ImportError:
        pass


def _rate_limited(headers: dict, raw: bytes, status: int) -> bool:
    """Whether a 403 or 429 is a rate limit (primary or secondary) rather than, say, a blocked repository."""
    low = {k.lower(): v for k, v in (headers or {}).items()}
    body = (raw or b"").lower()
    return (status == 429 or "retry-after" in low or low.get("x-ratelimit-remaining") == "0"
            or b"rate limit" in body or b"abuse" in body)


def _reset_in(headers: dict, now: float) -> float | None:
    """Seconds until GitHub's count resets, from Retry-After or X-RateLimit-Reset; None when the reply does not say."""
    low = {k.lower(): v for k, v in (headers or {}).items()}
    try:
        if "retry-after" in low:
            return float(low["retry-after"])
        if low.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in low:
            return max(1.0, float(low["x-ratelimit-reset"]) - now)
    except ValueError:
        pass
    return None


def _json(status: int, raw: bytes):
    """A reply's JSON. A page that is not JSON (a challenge or proxy page sent with 200) is an error like a 5xx."""
    try:
        return json.loads(raw.decode("utf-8", "replace") or "null")
    except ValueError:
        text = " ".join(raw[:80].decode("utf-8", "replace").split())
        raise GitHubError(status, f"reply is not JSON: {text}") from None


def _message(raw: bytes) -> str:
    try:
        return json.loads(raw.decode()).get("message", "")[:300]
    except (ValueError, AttributeError):
        return raw[:300].decode("utf-8", "replace")


def _graphql_to_rest(node: dict) -> dict:
    return {
        "full_name": node["nameWithOwner"],
        "description": node.get("description"),
        "stargazers_count": node.get("stargazerCount", 0),
        "created_at": node.get("createdAt"),
        "pushed_at": node.get("pushedAt"),
        "archived": node.get("isArchived", False),
        "fork": node.get("isFork", False),
        "homepage": node.get("homepageUrl"),
        "language": (node.get("primaryLanguage") or {}).get("name"),
        "topics": [t["topic"]["name"] for t in (node.get("repositoryTopics") or {}).get("nodes", [])],
        "default_branch": (node.get("defaultBranchRef") or {}).get("name"),
    }


_SLUG_RE = None


def github_slug(text: str) -> str | None:
    """'https://github.com/a/b(.git|/tree/..)', 'git+https://...', 'github.com/a/b', 'a/b' -> 'a/b'."""
    import re

    global _SLUG_RE
    if _SLUG_RE is None:
        _SLUG_RE = re.compile(
            r"^(?:git\+)?(?:(?:https?|git|ssh)://)?(?:git@)?(?:www\.)?(?:github\.com[/:])?"
            r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_.-]+?)(?:\.git)?(?:[/#?].*)?$"
        )
    s = text.strip()
    if not s:
        return None
    if "://" in s or s.startswith(("git@", "github.com", "www.github.com", "git+")):
        if "github.com" not in s:
            return None
    m = _SLUG_RE.match(s)
    if not m:
        return None
    owner, name = m.group(1), m.group(2)
    if name in (".", "..") or owner.lower() in ("orgs", "topics", "sponsors", "features", "marketplace", "settings", "about", "apps", "collections", "trending", "search", "login", "site", "explore",
                                                "advisories", "enterprise", "security", "pricing", "readme", "resources", "solutions", "customer-stories", "users", "organizations", "notifications", "codespaces", "events"):
        return None
    return f"{owner}/{name}"
