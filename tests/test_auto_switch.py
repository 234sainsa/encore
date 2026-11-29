"""The automatic switch at the usage limit, the StopFailure hook, and the background watcher."""
import io
import json
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

from support import Base
from encore import Error, auto_switch, commands, dead_logins, files, hooks, limit_wait, profiles, state, statusline, \
    switch_signal, usage, watcher


class AutoTests(Base):
    """The automatic switch to another account at the usage limit (usage requests are offline here:
    the numbers come from what encore saw last)."""

    def setUp(self):
        super().setUp()
        for tag, email, name in (("a1", "a@example.com", "a"), ("b1", "b@example.com", "b"),
                                 ("c1", "c@example.com", "c")):
            self.login(tag, email)
            self.quiet(commands.cmd_save, name)
        self.quiet(commands.cmd_use, "a")
        self.offline = mock.patch.object(usage, "fetch_usage", side_effect=Error("offline"))
        self.offline.start()
        self.addCleanup(self.offline.stop)

    def full(self, name, hours):
        usage.record_usage(name, [{"label": "5h", "pct": 100.0, "resets": time.time() + hours * 3600}])

    def test_moves_to_an_account_that_is_not_at_its_limit(self):
        self.assertIsNone(auto_switch.switch_if_at_limit())   # 'a' is not at its limit: stays
        self.assertEqual(profiles.current_profile(), "a")
        self.full("a", 2)
        self.full("b", 1)
        self.assertEqual(auto_switch.switch_if_at_limit(limit_hit=True), "c")  # 'c' can be used now
        self.assertEqual(profiles.current_profile(), "c")
        self.assertEqual(files.read_json(switch_signal.path())["to"], "c")  # running sessions are told

    def test_every_account_at_its_limit_moves_to_the_first_reset(self):
        self.full("a", 3)
        self.full("b", 1)
        self.full("c", 2)
        self.assertEqual(auto_switch.switch_if_at_limit(limit_hit=True), "b")
        # 'b' resets first: no further switch
        self.assertIsNone(auto_switch.switch_if_at_limit(limit_hit=True))
        self.assertEqual(profiles.current_profile(), "b")

    def test_a_refusal_just_after_a_switch_is_the_old_logins(self):
        # Several sessions reach the limit together: the first refusal switches, the next ones in
        # the same burst were made with the old login and must not switch back.
        self.full("a", 2)
        self.full("b", 1)
        self.assertEqual(auto_switch.switch_if_at_limit(limit_hit=True), "c")
        self.assertIsNone(auto_switch.switch_if_at_limit(limit_hit=True))
        self.assertEqual(profiles.current_profile(), "c")
        # Later, a refusal is the account's own.
        sig = files.read_json(switch_signal.path())
        files.write_json(switch_signal.path(), dict(sig, at=sig["at"] - auto_switch.SWITCH_GRACE_SEC - 1))
        self.assertEqual(auto_switch.switch_if_at_limit(limit_hit=True), "b")

    def decide_with(self, meanwhile):
        """Decide a switch at the limit, running `meanwhile` while its first usage request is out
        (another StopFailure hook of the same burst deciding at the same time)."""
        real = usage.usable_from
        calls = []

        def slow(*a, **k):
            if not calls:
                calls.append(1)
                meanwhile()
            return real(*a, **k)
        with mock.patch.object(usage, "usable_from", slow):
            return auto_switch.switch_if_at_limit(limit_hit=True)

    def name_in_claude_json(self, name):
        """.claude.json names `name` while the tokens stay as they are."""
        cj = files.read_json(self.cfg / ".claude.json")
        files.write_json(self.cfg / ".claude.json", dict(cj, oauthAccount=profiles.load_secret(name)["oauthAccount"]))

    def test_two_refusals_deciding_at_once_switch_once(self):
        # The second hook began on 'a'. The first one moved to 'c', and .claude.json still names
        # 'a' (the tokens are already those of 'c'). The second must not switch again, and must
        # not save the tokens of 'c' as the login of 'a'.
        self.full("a", 2)
        self.full("b", 1)
        saved_a = profiles.load_secret("a")["claudeAiOauth"]
        seq = files.read_json(switch_signal.path())["seq"]

        def first_hook():
            self.assertEqual(auto_switch.switch_if_at_limit(limit_hit=True), "c")
            self.name_in_claude_json("a")

        self.assertIsNone(self.decide_with(first_hook))
        self.assertEqual(files.read_json(switch_signal.path())["seq"], seq + 1)  # one switch
        self.assertEqual(profiles.current_profile(), "c")
        self.assertEqual(profiles.load_secret("a")["claudeAiOauth"], saved_a)

    def test_a_switch_that_came_and_went_while_deciding_stops_the_decision(self):
        self.full("a", 2)
        self.full("b", 1)
        seq = files.read_json(switch_signal.path())["seq"]

        def away_and_back():
            self.quiet(commands.cmd_use, "c")
            self.quiet(commands.cmd_use, "a")

        self.assertIsNone(self.decide_with(away_and_back))
        self.assertEqual(profiles.current_profile(), "a")
        self.assertEqual(files.read_json(switch_signal.path())["seq"], seq + 2)

    def test_tokens_named_for_another_account_are_not_saved_under_it(self):
        self.quiet(commands.cmd_use, "b")
        saved_a = profiles.load_secret("a")["claudeAiOauth"]
        self.name_in_claude_json("a")
        self.assertEqual(profiles.current_profile(), "b")
        self.assertEqual(profiles.sync_back(), "b")
        self.assertEqual(profiles.load_secret("a")["claudeAiOauth"], saved_a)
        # The account of the tokens is put back: tokens refreshed later go to 'b'.
        cj = files.read_json(self.cfg / ".claude.json")
        self.assertEqual(cj["oauthAccount"]["emailAddress"], "b@example.com")
        self.assertEqual(cj["numStartups"], 7)  # the rest of the file stays

    def expired_hook(self):
        payload = json.dumps({"hook_event_name": "StopFailure", "error": "authentication_failed"})
        with mock.patch("sys.stdin", io.StringIO(payload)):
            hooks.stop_failure()

    def test_an_expired_login_goes_back_to_the_account_before_it(self):
        self.full("a", 2)
        self.full("b", 1)
        self.assertEqual(auto_switch.switch_if_at_limit(limit_hit=True), "c")
        usage.record_usage("a", [])  # 'a' can be used again
        self.expired_hook()  # "Login expired" with 'c'
        self.assertEqual(profiles.current_profile(), "a")
        self.assertIn("has expired", files.read_json(switch_signal.path())["why"])
        self.assertEqual(dead_logins.names(), ["c"])
        self.expired_hook()  # a late refusal made with 'c': 'a' is fine
        self.assertEqual(dead_logins.names(), ["c"])
        self.assertEqual(profiles.current_profile(), "a")
        # 'c' is left out of later switches until it gets a new login.
        sig = files.read_json(switch_signal.path())
        files.write_json(switch_signal.path(), dict(sig, at=sig["at"] - auto_switch.SWITCH_GRACE_SEC - 1))
        self.assertEqual(auto_switch.switch_if_at_limit(limit_hit=True), "b")
        self.login("c2", "c@example.com")  # /login with 'c' replaces the saved login
        profiles.sync_back()
        self.assertEqual(dead_logins.names(), [])

    def test_an_expired_login_goes_back_to_a_limit_and_waits_there(self):
        # 'a' at its limit -> 'c' -> "Login expired": back to 'a' though it is at its limit (the
        # expired login never works), without asking the sessions to continue until it resets.
        self.full("a", 2)
        self.full("b", 3)
        self.assertEqual(auto_switch.switch_if_at_limit(limit_hit=True), "c")
        self.started.clear()
        self.expired_hook()
        self.assertEqual(profiles.current_profile(), "a")
        self.assertEqual(dead_logins.names(), ["c"])
        self.assertTrue(files.read_json(switch_signal.path()).get("at_limit"))
        self.assertEqual(limit_wait.current()["account"], "a")
        self.assertEqual(self.started.count("limit-wait"), 1)
        # More refusals of 'a' at once: no switch to the expired 'c', no second waiter.
        for _ in range(3):
            self.assertIsNone(auto_switch.switch_if_at_limit(limit_hit=True))
        self.assertEqual(profiles.current_profile(), "a")
        self.assertEqual(self.started.count("limit-wait"), 1)

    def test_an_expired_login_stays_when_no_other_login_works(self):
        self.full("a", 2)
        self.assertEqual(auto_switch.switch_if_at_limit(limit_hit=True), "b")
        dead_logins.mark("a")
        dead_logins.mark("c")
        self.expired_hook()
        self.assertEqual(profiles.current_profile(), "b")
        self.assertEqual(sorted(dead_logins.names()), ["a", "b", "c"])

    def test_a_refused_saved_login_is_not_switched_to(self):
        # Anthropic refuses the saved login of 'b' and 'c' (HTTP 401): switching there would end
        # in "Login expired". Stay on 'a' and wait for its limit.
        self.full("a", 2)
        refused = {"b", "c"}

        def fetch(token, timeout=15):
            if token in ("access-b1", "access-c1"):
                raise usage.LoginRefused("HTTP 401")
            raise Error("offline")

        with mock.patch.object(usage, "fetch_usage", fetch):
            self.assertIsNone(auto_switch.switch_if_at_limit(limit_hit=True))
        self.assertEqual(profiles.current_profile(), "a")
        w = limit_wait.current()
        self.assertEqual((w["account"], set(w["refused"])), ("a", refused))

    def test_100_percent_alone_does_not_switch(self):
        # Anthropic shows 100% a while before it refuses requests: use the account up first.
        self.full("a", 2)
        self.assertIsNone(auto_switch.switch_if_at_limit())
        self.assertEqual(profiles.current_profile(), "a")

    def test_off_stays_and_starts_one_waiter_for_a_burst(self):
        self.quiet(commands.cmd_auto, False, None)
        self.full("a", 2)
        self.assertIsNone(auto_switch.switch_if_at_limit())  # the numbers alone: nothing
        self.assertIsNone(limit_wait.current())
        for _ in range(3):  # sessions and subagents are refused together
            self.assertIsNone(auto_switch.switch_if_at_limit(limit_hit=True))
        self.assertEqual(profiles.current_profile(), "a")
        w = limit_wait.current()
        self.assertEqual((w["account"], w["why"]), ("a", limit_wait.WHY_OFF))
        self.assertAlmostEqual(w["until"], time.time() + 2 * 3600, delta=5)
        self.assertEqual(self.started.count("limit-wait"), 1)
        # A waiter that stopped writing is gone: the next refusal starts a new one.
        with state.edit() as st:
            st["limit_wait"]["alive"] -= limit_wait.ALIVE_SEC + 1
        auto_switch.switch_if_at_limit(limit_hit=True)
        self.assertEqual(self.started.count("limit-wait"), 2)

    def test_off_without_numbers_waits_for_the_fullest_limit(self):
        self.quiet(commands.cmd_auto, False, None)
        sig = files.read_json(switch_signal.path())  # the switch to 'a' in setUp: long ago
        files.write_json(switch_signal.path(), dict(sig, at=sig["at"] - auto_switch.SWITCH_GRACE_SEC - 1))
        resets = time.time() + 1800
        usage.record_usage("a", [{"label": "5h", "pct": 97.0, "resets": resets},
                                 {"label": "7d", "pct": 40.0, "resets": time.time() + 86400}])
        self.assertIsNone(auto_switch.switch_if_at_limit(limit_hit=True))
        self.assertEqual(limit_wait.current()["until"], int(resets))

    def test_no_better_account_stays_and_waits(self):
        self.full("a", 1)
        self.full("b", 2)
        self.full("c", 3)
        self.assertIsNone(auto_switch.switch_if_at_limit(limit_hit=True))
        self.assertEqual(profiles.current_profile(), "a")
        self.assertEqual(limit_wait.current()["why"], limit_wait.WHY_NOWHERE)

    def test_statusline_shows_the_wait(self):
        until = time.time() + 3600
        text = statusline.status_text("a", None, None, (), until)
        self.assertIn("上限で止まっています", text)
        self.assertNotIn("上限で", statusline.status_text("a", None, None, (), time.time() - 1))

    def test_stop_failure_hook_switches_without_numbers(self):
        sig = files.read_json(switch_signal.path())  # the switch to 'a' in setUp: long ago
        files.write_json(switch_signal.path(), dict(sig, at=sig["at"] - auto_switch.SWITCH_GRACE_SEC - 1))
        payload = json.dumps({"hook_event_name": "StopFailure", "error": "rate_limit"})
        with mock.patch("sys.stdin", io.StringIO(payload)):
            hooks.stop_failure()
        self.assertEqual(profiles.current_profile(), "b")  # no numbers for 'a', but it did stop at the limit

    def render(self, pct):
        data = {"rate_limits": {"five_hour": {"used_percentage": pct, "resets_at": time.time() + 60}}}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(data))), redirect_stdout(io.StringIO()):
            statusline.run()

    def test_no_watcher_at_the_default_threshold(self):
        started = []
        with mock.patch.object(watcher, "start", lambda: started.append(1)):
            self.render(100)
        self.assertEqual(started, [])  # the switch waits for the StopFailure hook

    def test_statusline_starts_one_watcher_near_an_early_threshold(self):
        self.quiet(commands.cmd_auto, True, 95)
        started = []
        with mock.patch.object(watcher, "start", lambda: started.append(1)):
            self.render(80)
            self.render(91)
            self.render(91)  # the watcher is alive: no second one
        self.assertEqual(started, [1])
        self.assertGreater(state.load()["auto"]["watch_until"], time.time() + 25 * 60)

    def stop_watching(self, _sec):
        with state.edit() as s:
            s["auto"]["watch_until"] = 0  # the status line stopped seeing high usage

    def test_watcher_switches_at_an_early_threshold(self):
        # The status line said 90% (numbers of the last request that worked); Anthropic says 96%.
        self.quiet(commands.cmd_auto, True, 95)
        with state.edit() as st:
            st["auto"]["watch_until"] = time.time() + 600
        usage.record_usage("a", [{"label": "7d", "pct": 96.0, "resets": time.time() + 3600}])
        with mock.patch.object(watcher.time, "sleep", self.stop_watching):
            watcher.run()
        self.assertEqual(profiles.current_profile(), "b")

    def test_watcher_does_nothing_below_the_threshold(self):
        self.quiet(commands.cmd_auto, True, 95)
        with state.edit() as st:
            st["auto"]["watch_until"] = time.time() + 600
        usage.record_usage("a", [{"label": "7d", "pct": 94.0, "resets": time.time() + 3600}])
        with mock.patch.object(watcher.time, "sleep", self.stop_watching):
            watcher.run()
        self.assertEqual(profiles.current_profile(), "a")


if __name__ == "__main__":
    unittest.main()
