"""The waiter of a stay at the usage limit (`encore limit-wait`), with a fake clock: a real wait
needs a real limit and hours."""
import time
import types
import unittest
from unittest import mock

from support import Base
from encore import Error, after_reset, commands, limit_wait, profiles, toast, usage


class Clock:
    def __init__(self):
        self.now = time.time()

    def time(self):
        return self.now

    def sleep(self, sec):
        self.now += sec


class WaiterTests(Base):
    def setUp(self):
        super().setUp()
        for tag, email, name in (("a1", "a@example.com", "a"), ("b1", "b@example.com", "b")):
            self.login(tag, email)
            self.quiet(commands.cmd_save, name)
        self.quiet(commands.cmd_use, "a")
        self.quiet(commands.cmd_auto, False, None)
        p = mock.patch.object(usage, "fetch_usage", side_effect=Error("offline"))
        p.start()
        self.addCleanup(p.stop)
        self.toasts = []
        p = mock.patch.object(toast, "show", lambda title, body: self.toasts.append((title, body)))
        p.start()
        self.addCleanup(p.stop)
        self.clock = Clock()
        p = mock.patch.object(after_reset, "time", self.clock)
        p.start()
        self.addCleanup(p.stop)
        # session_pids is all the waiter needs from win_console
        fake = types.SimpleNamespace(session_pids=lambda: [11, 22])
        p = mock.patch.dict("sys.modules", {"encore.win_console": fake})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(after_reset, "IS_WIN", True)
        p.start()
        self.addCleanup(p.stop)

    def begin(self, hours):
        resets = self.clock.now + hours * 3600
        usage.record_usage("a", [{"label": "5h", "pct": 100.0, "resets": resets}])
        self.assertTrue(limit_wait.begin("a", resets, limit_wait.WHY_OFF))
        self.started.clear()
        return resets

    def test_waits_for_the_reset_then_continues_each_session(self):
        resets = self.begin(1)
        # time.time of every module (limit_wait, usage) follows the fake clock
        with mock.patch.object(time, "time", lambda: self.clock.now):
            after_reset.run()
        self.assertGreaterEqual(self.clock.now, resets)  # never before the reset
        self.assertLess(self.clock.now, resets + 5 * 60)
        self.assertEqual(len(self.toasts), 1)            # told once, at the start
        self.assertIn("a", self.toasts[0][0])
        self.assertIsNone(limit_wait.current())          # the wait is over
        self.assertEqual([s.split(" --since")[0] for s in self.started],
                         ["limit-wait --pid 11", "limit-wait --pid 22"])

    def test_a_switch_during_the_wait_ends_it_without_typing(self):
        self.begin(1)
        self.quiet(commands.cmd_use, "b")
        self.started.clear()
        with mock.patch.object(time, "time", lambda: self.clock.now):
            after_reset.run()
        self.assertIsNone(limit_wait.current())
        self.assertEqual(self.started, [])
        self.assertEqual(profiles.current_profile(), "b")

    def test_a_limit_that_lifts_early_ends_the_wait_early(self):
        # e.g. a plan upgrade: the status line shows the account below its limit long before the reset
        resets = self.begin(3)
        real_sleep = after_reset.time.sleep

        def sleep(sec):
            real_sleep(sec)
            if self.clock.now > resets - 2 * 3600:  # an hour into the wait
                usage.record_usage("a", [{"label": "5h", "pct": 55.0, "resets": resets + 3600}])

        with mock.patch.object(self.clock, "sleep", sleep), \
                mock.patch.object(time, "time", lambda: self.clock.now):
            after_reset.run()
        self.assertLess(self.clock.now, resets - 2 * 3600 + 5 * 60)
        self.assertIsNone(limit_wait.current())
        self.assertEqual(len(self.started), 2)

    def test_numbers_still_at_the_limit_do_not_end_the_wait(self):
        resets = self.begin(1)
        real_sleep = after_reset.time.sleep

        def sleep(sec):
            real_sleep(sec)
            usage.record_usage("a", [{"label": "5h", "pct": 100.0, "resets": resets},
                                     {"label": "7d", "pct": self.clock.now % 50, "resets": resets + 9e5}])

        with mock.patch.object(self.clock, "sleep", sleep), \
                mock.patch.object(time, "time", lambda: self.clock.now):
            after_reset.run()
        self.assertGreaterEqual(self.clock.now, resets)

    def test_still_at_a_limit_after_the_reset_waits_for_the_next(self):
        resets = self.begin(1)
        weekly = resets + 3 * 3600
        answers = iter([(weekly, "now"), (self.clock.now, "now")])

        def usable_from(name, now, threshold=100.0, timeout=15):
            at, source = next(answers)
            return (at if at > now else now), source

        with mock.patch.object(usage, "usable_from", usable_from), \
                mock.patch.object(time, "time", lambda: self.clock.now):
            after_reset.run()
        self.assertGreaterEqual(self.clock.now, weekly)
        self.assertEqual(len(self.started), 2)


if __name__ == "__main__":
    unittest.main()
