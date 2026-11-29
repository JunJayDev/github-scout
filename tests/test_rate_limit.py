"""Searches stay at the account's share of GitHub's limit, and the first rate-limit answer stops the command."""

import contextlib
import io
import json
import os
import unittest
import unittest.mock

from fake import FakeAPI, repo

from github_scout import cli, discover
from github_scout import github as gh
from github_scout.github import Client, GitHubError, RateLimited, search_cap

T0 = 1_800_000_000.0     # a whole minute: the fake account counts in minute windows from here

LIMITED = (403, {"Retry-After": "60"}, b'{"message":"You have exceeded a secondary rate limit."}')


class Clock:
    """Wall-clock seconds that move only when someone sleeps."""

    def __init__(self):
        self.t = T0
        self.slept: list[float] = []

    def time(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


class Account:
    """One GitHub account behind every client that holds its token: it counts repository searches per minute,
    answers 403 past the limit, and sends the count back as GitHub does (X-RateLimit-* and GET /rate_limit)."""

    def __init__(self, clock: Clock, api: FakeAPI, limit: int = 30, others: int = 0):
        self.clock, self.api, self.limit, self.others = clock, api, limit, others
        self.window = -1.0
        self.used = 0
        self.per_minute: dict[float, int] = {}
        self.search_times: list[float] = []
        self.over = 0

    def _roll(self) -> float:
        start = (self.clock.t - T0) // 60 * 60 + T0
        if start != self.window:
            self.window, self.used = start, self.others      # `others`: searches another tool makes every minute
        return start

    def quota(self) -> dict:
        return {"limit": self.limit, "used": self.used, "remaining": max(self.limit - self.used, 0),
                "reset": int(self.window + 60)}

    def __call__(self, method, url, headers, body):
        start = self._roll()
        if url.endswith("/rate_limit"):
            return 200, {}, json.dumps({"resources": {"search": self.quota(),
                                                      "code_search": {"limit": 10, "used": 0, "reset": int(start + 60)}}}).encode()
        if "/search/repositories" not in url:
            return self.api(method, url, headers, body)
        self.used += 1
        self.per_minute[start] = self.per_minute.get(start, 0) + 1
        self.search_times.append(self.clock.t)
        q = self.quota()
        h = {"X-RateLimit-Resource": "search", "X-RateLimit-Limit": str(q["limit"]), "X-RateLimit-Used": str(q["used"]),
             "X-RateLimit-Remaining": str(q["remaining"]), "X-RateLimit-Reset": str(q["reset"])}
        if self.used > self.limit:
            self.over += 1
            return 403, h, b'{"message":"API rate limit exceeded"}'
        status, rh, raw = self.api(method, url, headers, body)
        return status, {**rh, **h}, raw


def machine(account: Account, clock: Clock) -> Client:
    """A client as on one machine: its own spacing, the account's count shared through GitHub's replies."""
    return Client(token="t", transport=account, verbose=False, pace=True, sleep=clock.sleep, clock=clock.time)


class StopOnRateLimitTests(unittest.TestCase):
    def test_a_rate_limit_answer_stops_at_once_without_retry(self):
        calls = []

        def transport(method, url, headers, body):
            calls.append(url)
            return LIMITED

        c = Client(token="t", transport=transport, verbose=False)
        with unittest.mock.patch.object(gh.time, "sleep", side_effect=AssertionError("waited to retry")):
            with self.assertRaises(RateLimited) as cm:
                c.search_repos("browser automation")
        self.assertEqual(len(calls), 1)
        self.assertIn("do not retry", str(cm.exception))
        self.assertIn("resets in about 60s", str(cm.exception))
        self.assertNotIsInstance(cm.exception, GitHubError)       # handlers that skip one failed call let it through

    def test_a_403_that_is_not_a_rate_limit_stays_an_ordinary_error(self):
        c = Client(token="t", transport=lambda m, u, h, b: (403, {}, b'{"message":"Repository access blocked"}'),
                   verbose=False)
        with self.assertRaises(GitHubError):
            c.repo("a/b")

    def test_another_hosts_rate_limit_fails_its_search_once(self):
        calls = []

        def transport(method, url, headers, body):
            calls.append(url)
            return 429, {}, b'{"error":"too many requests"}'

        with self.assertRaises(GitHubError) as cm:
            Client(token="t", transport=transport, verbose=False).npm_search("browser")
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(len(calls), 1)

    def seeded(self, ok_searches: int):
        """A fake GitHub that answers `ok_searches` repository searches, then says rate limit."""
        api = FakeAPI()
        alive = f" pushed:>{discover.window(discover.HIDE)}"
        api.search["xiaohongshu" + alive] = [api.add(repo("a/xhs-mcp", 900, "MCP for xiaohongshu"))]
        api.search["reddit" + alive] = [api.add(repo("b/reddit-cli", 700, "reddit from the terminal"))]
        seen = {"searches": 0, "after": []}

        def transport(method, url, headers, body):
            if seen["searches"] >= ok_searches:
                seen["after"].append(url)
                return LIMITED
            if "/search/" in url:
                seen["searches"] += 1
            return api(method, url, headers, body)
        return transport, seen

    def test_a_scan_stops_at_the_first_rate_limit_and_keeps_what_it_found(self):
        transport, seen = self.seeded(ok_searches=2)
        q = {"project": "quick", "id": "q", "ask": "x", "entities": ["xiaohongshu", "reddit", "twitter"]}
        sc = discover.Scan(None, Client(token="t", transport=transport, verbose=False), q, progress=False)
        scan = sc.run("EP")
        errors = [s.get("error") for s in scan["searches"]]
        first = next(i for i, e in enumerate(errors) if e)
        self.assertTrue(errors[first].startswith("stopped: GitHub rate limit (HTTP 403)"))
        self.assertTrue(all(e == "skipped: GitHub rate limit" for e in errors[first + 1:]))
        self.assertEqual(len(seen["after"]), 1)                 # the one answer that said stop, nothing after it
        self.assertIn("rate limit", sc.stopped)
        self.assertEqual({c["repo"] for c in scan["candidates"]}, {"a/xhs-mcp", "b/reddit-cli"})

    def test_quick_prints_the_stop_and_exits_3(self):
        transport, _ = self.seeded(ok_searches=1)
        old = cli.make_client
        cli.make_client = lambda args, store=None: Client(token="t", transport=transport, verbose=False)
        self.addCleanup(setattr, cli, "make_client", old)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["quick", "read a feed", "-e", "xiaohongshu|小红书", "-e", "reddit", "--lenses", "EP"])
        self.assertEqual(code, cli.STOPPED)
        self.assertIn("stopped: GitHub rate limit (HTTP 403)", out.getvalue())
        self.assertIn("not with gh search or github.com pages", out.getvalue())
        self.assertIn("a/xhs-mcp", out.getvalue())               # what ran before the stop is still shown

    def test_commands_refuse_to_call_github_without_a_token(self):
        calls = []
        with unittest.mock.patch.object(gh, "_token", return_value=None), \
                unittest.mock.patch.object(gh.Client, "_urlopen", side_effect=lambda *a: calls.append(a)):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["quick", "read a feed", "-e", "xiaohongshu|小红书"])
        self.assertEqual(code, 1)
        self.assertIn("needs a token", err.getvalue())
        self.assertEqual(calls, [])


class AccountPaceTests(unittest.TestCase):
    def test_the_share_is_half_of_githubs_limit_and_at_most_15(self):
        with unittest.mock.patch.dict(os.environ, {"GITHUB_SCOUT_SEARCHES_PER_MINUTE": ""}):
            self.assertEqual([search_cap(n) for n in (30, 10, 100, 1)], [15, 5, 15, 1])
        with unittest.mock.patch.dict(os.environ, {"GITHUB_SCOUT_SEARCHES_PER_MINUTE": "6"}):
            self.assertEqual(search_cap(30), 6)
        for raised in ("40", "many"):
            with unittest.mock.patch.dict(os.environ, {"GITHUB_SCOUT_SEARCHES_PER_MINUTE": raised}):
                self.assertEqual(search_cap(30), 15)              # the setting can lower the share, never raise it

    def test_one_machine_spreads_its_searches_over_the_minute(self):
        clock = Clock()
        account = Account(clock, FakeAPI())
        c = machine(account, clock)
        for i in range(6):
            c.search_repos(f"q{i}")
        gaps = [b - a for a, b in zip(account.search_times, account.search_times[1:])]
        self.assertTrue(all(g >= 4 for g in gaps), gaps)

    def test_two_machines_on_one_token_stay_under_15_a_minute_together(self):
        clock = Clock()
        account = Account(clock, FakeAPI())
        a, b = machine(account, clock), machine(account, clock)    # no shared file: only GitHub's count joins them
        for i in range(60):
            (a if i % 2 else b).search_repos(f"q{i}")
        self.assertEqual(sum(account.per_minute.values()), 60)
        self.assertEqual(account.over, 0)
        self.assertLessEqual(max(account.per_minute.values()), 15, account.per_minute)

    def test_searches_wait_while_another_tool_uses_the_share(self):
        clock = Clock()
        account = Account(clock, FakeAPI(), others=10)             # another tool makes 10 searches every minute
        c = machine(account, clock)
        for i in range(12):
            c.search_repos(f"q{i}")
        self.assertEqual(account.over, 0)
        self.assertLessEqual(max(account.per_minute.values()), 15)
        self.assertTrue(any(s > 4 for s in clock.slept))           # it waited for the minute to turn

    def test_an_account_kept_at_its_share_stops_the_command(self):
        clock = Clock()
        account = Account(clock, FakeAPI(), others=20)             # the share is used before we search at all
        c = machine(account, clock)
        with self.assertRaises(RateLimited):
            c.search_repos("q")
        self.assertEqual(account.search_times, [])
        self.assertEqual(len([s for s in clock.slept if s > 4]), gh.QUOTA_WAITS)

    def test_a_server_without_rate_limit_is_asked_once_and_searches_are_only_spaced(self):
        clock = Clock()
        api = FakeAPI()                                             # no /rate_limit, no X-RateLimit headers
        c = Client(token="t", transport=api, verbose=False, pace=True, sleep=clock.sleep, clock=clock.time)
        for i in range(3):
            c.search_repos(f"q{i}")
        self.assertEqual(len([u for u in api.calls if u.endswith("/rate_limit")]), 1)
        self.assertEqual(c.github_calls, 3)                         # GET /rate_limit is not part of a scan's budget
        self.assertEqual(clock.slept, [4.0, 4.0])


if __name__ == "__main__":
    unittest.main()
