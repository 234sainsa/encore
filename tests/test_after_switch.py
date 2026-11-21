"""After a switch: switched.json, the SessionStart and FileChanged hooks, the on-switch settings,
and reading a session's screen and transcript."""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from support import Base
from encore import after_switch, commands, files, hooks, on_switch, screen, switch_signal, transcript


class SignalTests(Base):
    def setUp(self):
        super().setUp()
        self.login("a1", "a@example.com")
        self.quiet(commands.cmd_save, "a")
        self.login("b1", "b@example.com")
        self.quiet(commands.cmd_save, "b")

    def hook(self, session, event="change", windows=False):
        """windows=False: the fallback that tells the model (exit 2). True: typing (recorded, not done)."""
        err = io.StringIO()
        payload = json.dumps({"session_id": session, "event": event, "file_path": str(switch_signal.path())})
        with mock.patch("sys.stdin", io.StringIO(payload)), mock.patch("sys.stderr", err), \
                mock.patch.object(after_switch, "IS_WIN", windows), \
                mock.patch.object(after_switch, "type_after_switch",
                                  lambda data, sig: self.typed.append(data["session_id"])):
            code = hooks.switched()
        return code, err.getvalue()

    typed = None

    def test_windows_types_once_per_session_and_switch(self):
        self.typed = []
        self.quiet(commands.cmd_use, "a")
        code, text = self.hook("s1", windows=True)
        # Typed /remote-control, and the model hears about its agents.
        self.assertEqual(code, 2)
        self.assertIn("may have stopped", text)
        self.assertIn("checked, one by one", text)
        self.assertIn("does not apply now", text)  # Claude Code's limit note was about the old login
        self.assertEqual(self.hook("s1", windows=True), (0, ""))
        self.hook("s2", windows=True)
        self.assertEqual(self.typed, ["s1", "s2"])

    def test_session_start_creates_the_signal_file(self):
        # A session that starts while the file does not exist never hears about a switch.
        self.assertFalse(switch_signal.path().exists())
        with mock.patch("sys.stdin", io.StringIO("{}")), redirect_stdout(io.StringIO()):
            hooks.session_start()
        self.assertTrue(switch_signal.path().exists())
        self.quiet(commands.cmd_use, "a")
        self.assertEqual(files.read_json(switch_signal.path())["seq"], 1)

    def test_on_switch_config(self):
        self.assertEqual(on_switch.config()["commands"], ["/remote-control"])
        self.quiet(commands.cmd_on_switch, "add", ["/color blue"])
        self.assertEqual(on_switch.config()["commands"], ["/remote-control", "/color blue"])
        self.quiet(commands.cmd_on_switch, "set", ["/foo"])
        self.assertEqual(on_switch.config()["commands"], ["/foo"])
        self.quiet(commands.cmd_on_switch, "continue", ["off"])
        self.assertEqual(on_switch.config()["continue_text"], "")
        self.quiet(commands.cmd_on_switch, "clear", [])
        self.assertEqual(on_switch.config()["commands"], [])
        self.quiet(commands.cmd_on_switch, "reset", [])
        self.assertEqual(on_switch.config(), on_switch.DEFAULTS)

    def test_switch_writes_signal_and_wakes_each_session_once(self):
        self.quiet(commands.cmd_use, "a")
        sig = files.read_json(switch_signal.path())
        self.assertEqual((sig["seq"], sig["from"], sig["to"]), (1, "b", "a"))
        code, text = self.hook("s1")
        self.assertEqual(code, 2)
        self.assertIn("/remote-control", text)
        self.assertIn("'b' to 'a'", text)
        self.assertEqual(self.hook("s1"), (0, ""))  # same switch, second file event
        self.assertEqual(self.hook("s2")[0], 2)    # another session
        self.quiet(commands.cmd_use, "a")                 # no change: no new signal
        self.assertEqual(files.read_json(switch_signal.path())["seq"], 1)
        self.quiet(commands.cmd_use, "b")
        self.assertEqual(self.hook("s1")[0], 2)

    def test_session_start_watches_the_signal(self):
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("{}")), redirect_stdout(out):
            hooks.session_start()
        data = json.loads(out.getvalue())
        self.assertEqual(data["hookSpecificOutput"]["watchPaths"], [str(switch_signal.path())])

    def test_cwd_change_keeps_the_signal_watched(self):
        # Claude Code replaces the watched files with what the CwdChanged hooks answer.
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("{}")), redirect_stdout(out):
            hooks.cwd_changed()
        data = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertEqual((data["hookEventName"], data["watchPaths"]), ("CwdChanged", [str(switch_signal.path())]))

    def test_switch_starts_after_switch_on_windows(self):
        # Claude Code does not always run the FileChanged hook: every switch types by itself too.
        with mock.patch("encore.switching.IS_WIN", True):
            self.quiet(commands.cmd_use, "a")
            self.quiet(commands.cmd_use, "a")  # no change: nothing to type
        self.assertEqual(self.started, ["after-switch"])
        with mock.patch("encore.switching.IS_WIN", False):
            self.quiet(commands.cmd_use, "b")
        self.assertEqual(self.started, ["after-switch"])


@unittest.skipUnless(os.name == "nt", "typing into sessions is Windows only")
class AfterSwitchTypingTests(Base):
    def setUp(self):
        super().setUp()
        from encore import session_typing, win_console
        self.session_typing, self.win_console = session_typing, win_console
        self.typed = []
        for name, fake in {
            "type_one": lambda pid, text, *a, **k: self.typed.append((pid, text)) or True,
            "limit_wait_on_screen": lambda pid: False,
            "remote_control_asked_retry": lambda pid, deadline, *a: False,
        }.items():
            p = mock.patch.object(session_typing, name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.sig = {"seq": 3, "at": 1000, "from": "a", "to": "b", "why": "manual"}

    def test_each_session_is_typed_into_once_per_switch(self):
        # The FileChanged hook and `after-switch` can both reach the same session.
        after_switch.type_into(11, self.sig, "s1")
        after_switch.type_into(11, self.sig, "s1")
        after_switch.type_into(12, self.sig, "s2")
        after_switch.type_into(11, dict(self.sig, seq=4), "s1")
        self.assertEqual(self.typed, [(11, "/remote-control"), (12, "/remote-control"), (11, "/remote-control")])

    def test_back_on_a_login_at_its_limit_types_no_continue_text(self):
        # Away from an expired login to one at its limit: continuing now would only be refused
        # again (the wait for that limit continues the sessions when it resets).
        sig = dict(self.sig, at_limit=True)
        with mock.patch.object(self.session_typing, "limit_wait_on_screen", lambda pid: True):
            self.assertFalse(after_switch.type_into(11, sig, "s1"))
        self.assertEqual(self.typed, [(11, "/remote-control")])
        self.assertEqual(self.started, [])  # no watch for the old limit note either

    def test_an_older_switch_leaves_the_session_to_a_newer_one(self):
        # Two switches close together: the older one's process types nothing once the newer came.
        files.write_json(switch_signal.path(), dict(self.sig, seq=4))
        self.assertFalse(after_switch.type_into(11, self.sig, "s1"))
        self.assertEqual(self.typed, [])

    def test_one_process_types_into_a_session_at_a_time(self):
        from encore import paths
        folder = paths.home() / "seen"
        folder.mkdir(parents=True, exist_ok=True)
        lock = folder / "typing-pid11.lock"
        lock.write_text(str(os.getpid()), encoding="ascii")  # another encore, still running
        with self.session_typing.console_turn(11, time.time() + 1.5, "s1") as turn:
            self.assertFalse(turn)
        self.assertTrue(lock.exists())  # still the other one's
        lock.write_text("4000000000", encoding="ascii")  # left by a process that ended
        with self.session_typing.console_turn(11, time.time() + 5, "s1") as turn:
            self.assertTrue(turn)
        self.assertFalse(lock.exists())

    def make_session(self, pid, agent_records, agent_mtime):
        # Claude Code's files: sessions/<pid>.json, the transcript, and one subagent's transcript.
        (self.cfg / "sessions").mkdir(exist_ok=True)
        (self.cfg / "sessions" / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": f"sid-{pid}"}),
                                                          encoding="utf-8")
        folder = self.cfg / "projects" / "C--work"
        (folder / f"sid-{pid}" / "subagents").mkdir(parents=True)
        (folder / f"sid-{pid}.jsonl").write_text(json.dumps(ScreenAndTranscriptTests.ASK) + "\n", encoding="utf-8")
        agent = folder / f"sid-{pid}" / "subagents" / "agent-1.jsonl"
        agent.write_text("".join(json.dumps(r) + "\n" for r in agent_records), encoding="utf-8")
        os.utime(agent, (agent_mtime, agent_mtime))

    def test_a_session_whose_subagent_stopped_gets_the_continue_text(self):
        # Only a subagent stopped at the limit; the session itself went on. Its model heard only
        # "you've hit your limit, resets at ...", so it is told about the switch too.
        self.make_session(11, [ScreenAndTranscriptTests.ASK, ScreenAndTranscriptTests.LIMIT], self.sig["at"] - 5)
        self.make_session(12, [ScreenAndTranscriptTests.ASK, ScreenAndTranscriptTests.REPLY], self.sig["at"] - 5)
        self.make_session(13, [ScreenAndTranscriptTests.ASK, ScreenAndTranscriptTests.LIMIT],  # stopped long before
                          self.sig["at"] - after_switch.AGENT_WINDOW_SEC - 60)
        with mock.patch.object(after_switch.time, "sleep", lambda s: None):
            self.assertTrue(after_switch.type_into(11, self.sig, "s1"))
            self.assertFalse(after_switch.type_into(12, self.sig, "s2"))
            self.assertFalse(after_switch.type_into(13, self.sig, "s3"))
        resume = on_switch.config()["continue_text"]
        self.assertEqual(self.typed, [(11, "/remote-control"), (11, resume),
                                      (12, "/remote-control"), (13, "/remote-control")])

    def test_a_session_told_of_the_old_limit_gets_the_continue_text(self):
        # No request was refused, but Claude Code told the model the limit was reached (it then
        # winds down and stops). Only a typed prompt makes Claude Code take that note back.
        # `cleared` has no "usageLimitNote" field: the text is the fallback.
        note = {"type": "user", "isMeta": True, "usageLimitNote": "wrap_up",
                "timestamp": "1970-01-01T00:16:43.000Z",  # at + 3
                "message": {"role": "user", "content": transcript.LIMIT_NOTE + "; a short grace allowance remains]"}}
        cleared = {"type": "user", "isMeta": True, "timestamp": "1970-01-01T00:16:50.000Z",
                   "message": {"role": "user", "content": transcript.LIMIT_CLEARED_NOTE + ". Continue working.]"}}
        old = dict(note, timestamp="1970-01-01T00:00:10.000Z")  # long before the switch
        for pid, records in ((11, [note]), (12, [note, cleared]), (13, [old])):
            self.make_session(pid, [ScreenAndTranscriptTests.REPLY], self.sig["at"] - 5)
            path = self.cfg / "projects" / "C--work" / f"sid-{pid}.jsonl"
            with open(path, "a", encoding="utf-8") as f:
                f.write("".join(json.dumps(r) + "\n" for r in records + [ScreenAndTranscriptTests.REPLY]))
        with mock.patch.object(after_switch.time, "sleep", lambda s: None):
            self.assertTrue(after_switch.type_into(11, self.sig, "s1"))
            self.assertFalse(after_switch.type_into(12, self.sig, "s2"))
            self.assertFalse(after_switch.type_into(13, self.sig, "s3"))
        resume = on_switch.config()["continue_text"]
        self.assertEqual(self.typed, [(11, "/remote-control"), (11, resume),
                                      (12, "/remote-control"), (13, "/remote-control")])
        # The others are watched: Claude Code may add the note to a later turn.
        self.assertEqual(self.started, ["after-switch --watch 12", "after-switch --watch 13"])

    def watch(self, pid, usable_in=0, newer=False):
        """Run `after-switch --watch` on a session whose next turn after a switch carried the note."""
        from datetime import datetime, timezone
        now = time.time()
        sig = dict(self.sig, at=now - 30)
        files.write_json(switch_signal.path(), sig)
        stamp = datetime.fromtimestamp(now - 5, timezone.utc).isoformat().replace("+00:00", "Z")
        note = {"type": "user", "isMeta": True, "usageLimitNote": "wrap_up", "timestamp": stamp,
                "message": {"role": "user", "content": transcript.LIMIT_NOTE + "]"}}
        self.make_session(pid, [ScreenAndTranscriptTests.REPLY], now - 60)
        with open(self.cfg / "projects" / "C--work" / f"sid-{pid}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(note) + "\n")
        sleeps = []

        def sleep(sec):
            sleeps.append(sec)
            if newer:
                files.write_json(switch_signal.path(), dict(sig, seq=sig["seq"] + 1))
        with mock.patch.object(after_switch.time, "sleep", sleep), \
                mock.patch.object(self.win_console, "started_at", lambda p: 900.0), \
                mock.patch.object(after_switch.usage, "usable_from",
                                  lambda name, t, *a, **k: (t + usable_in, "now")):
            after_switch.watch_one(pid)
        return sleeps

    def test_watch_types_the_continue_text_when_a_later_turn_gets_the_note(self):
        self.watch(21)
        self.assertEqual(self.typed, [(21, on_switch.config()["continue_text"])])

    def test_watch_leaves_a_note_about_the_new_login_alone(self):
        self.watch(22, usable_in=3600)  # the new login is at its limit too
        self.assertEqual(self.typed, [])

    def test_watch_stops_at_a_newer_switch(self):
        self.assertEqual(len(self.watch(23, newer=True)), 1)
        self.assertEqual(self.typed, [])

    def test_only_sessions_from_before_the_switch(self):
        files.write_json(switch_signal.path(), self.sig)
        with mock.patch.object(self.win_console, "session_pids", lambda: [11, 12, 13]), \
                mock.patch.object(self.win_console, "started_at", {11: 900.0, 12: 1005.0, 13: None}.get):
            after_switch.type_into_all()
        self.assertEqual(self.started, ["after-switch --pid 11", "after-switch --pid 13"])

    def test_a_probe_is_not_a_switch(self):
        files.write_json(switch_signal.path(), dict(self.sig, probe=True))
        with mock.patch.object(self.win_console, "session_pids", lambda: [11]):
            after_switch.type_into_all()
            after_switch.type_into_one(11)
        self.assertEqual((self.started, self.typed), ([], []))


class ScreenAndTranscriptTests(unittest.TestCase):
    RULE = "─" * 40

    def screen(self, box, busy=False):
        lines = ["", " ▐▛███▛█   Claude Code", "", "● OK", ""]
        if busy:
            lines.append("✻ Thinking… (3s · esc to interrupt)")
        lines += [self.RULE, box, self.RULE, "  ⏵⏵ auto mode on (shift+tab to cycle)", ""]
        return lines, lines.index(box)

    def test_prompt_ready(self):
        lines, row = self.screen("❯\xa0")
        self.assertTrue(screen.prompt_ready(lines, (2, row)))
        lines, row = self.screen('❯\xa0Try "write a test for <filepath>"')   # example text: cursor at the start
        self.assertTrue(screen.prompt_ready(lines, (2, row)))
        lines, row = self.screen("❯\xa0abc")                                 # typed: cursor after the text
        self.assertFalse(screen.prompt_ready(lines, (5, row)))
        lines, row = self.screen("❯\xa0", busy=True)
        self.assertFalse(screen.prompt_ready(lines, (2, row)))
        self.assertTrue(screen.is_busy(["* Julienning…(19s · ↓ 96 tokens)", self.RULE, "❯ busy draft"]))
        self.assertTrue(screen.is_busy(["✽ Cerebrating… (1m 49s · ↓ 4.9k tokens)", self.RULE, "❯"]))
        self.assertTrue(screen.is_busy(["* Beboppin'… (running PreToolUse hooks… 6/7 · 4m 36s ·", self.RULE, "❯"]))
        self.assertFalse(screen.is_busy(["✻ Churned for 37s · done 9:51 AM", self.RULE, "❯"]))
        dialog = ["", "Remote Control", "❯ 1. Disconnect", "  2. Cancel", ""]   # a menu, not the input box
        self.assertFalse(screen.prompt_ready(dialog + [self.RULE], (0, 0)))

    def test_input_box_with_plain_marks(self):
        # A console without Unicode marks (seen on a real screen): ">" for "❯", "√" for "✔".
        lines = ["● done", "                √ Update installed · Restart to update", self.RULE, ">",
                 self.RULE, "  ⏵⏵ auto mode on (shift+tab to cycle) · ← 1 agent", "", "  ● main",
                 "  ( ) general-purpose  run… 11m 30s · ↓ 263.1k tokens"]
        row = lines.index(">")
        self.assertEqual(screen.input_box(lines), (row, 2, ""))
        self.assertTrue(screen.prompt_ready(lines, (2, row)))
        lines[row] = ">\xa0draft"
        self.assertEqual(screen.input_box(lines)[2], "draft")
        menu = ["", "Remote Control", "> 1. Disconnect", "  2. Cancel", "", "Enter to select"]
        self.assertIsNone(screen.input_box(menu + [self.RULE]))

    def test_waiting_for_reset(self):
        lines, _ = self.screen("❯\xa0")
        self.assertFalse(screen.waiting_for_reset(lines))
        lines += ["  ⚠ Usage limit reached · limit resets 10:17am",
                  "    Continuing automatically at 10:17am · Esc to cancel"]
        self.assertTrue(screen.waiting_for_reset(lines))
        # Newer Claude Code keeps the turn open and retries (seen on 2026-11-05).
        lines, _ = self.screen("❯\xa0")
        self.assertTrue(screen.waiting_for_reset(
            lines[:5] + ["✻", "Weekly li… · Retrying in 5h (Nov 7, 6am) · attempt 1/15", ""] + lines[5:]))

    def test_remote_control_retry_dialog(self):
        dialog = ["   Remote Control", "   × Remote Control isn't connected.",
                  "  ❯ /remote-control                   Disconnect Remote Control",
                  "── To try again, choose Continue, wait about 10 seconds for Remote─Control─to─switch─off,─then",
                  "   ❯ Continue", "   Enter to select · Esc to continue"]
        self.assertTrue(screen.remote_control_says_retry(dialog))
        self.assertFalse(screen.remote_control_says_retry(["  /remote-control is active · Continue here"]))
        self.assertTrue(screen.remote_control_dialog_open(self.RC_CONNECTED))
        self.assertFalse(screen.remote_control_dialog_open(["● Remote Control disconnected", self.RULE, "❯"]))

    RC_CONNECTED = ["   Remote Control", "", "     Disconnect this session", "     Show QR code",
                    "   ❯ Continue", "", "   Enter to select · Esc to continue"]
    RC_RETRY = ["   Remote Control", "   × Remote Control isn't connected.",
                "   To try again, choose Continue, wait about 10", "   seconds for Remote Control to switch off,",
                "     Disconnect this session", "   ❯ Continue", "   Enter to select · Esc to continue"]

    @unittest.skipUnless(os.name == "nt", "typing into sessions is Windows only")
    def test_dialog_that_turns_into_retry_is_answered(self):
        # /remote-control typed before Remote Control noticed the switch: the dialog opens in the
        # connected state and turns into the "try again" one about 12 seconds later.
        from encore import session_typing, win_console
        screens = [self.RC_CONNECTED] * 15 + [self.RC_RETRY]
        clock = iter(range(10 ** 6))
        typed, pressed = [], []
        with mock.patch.object(win_console, "read_screen", lambda pid: (screens.pop(0), (0, 0))), \
                mock.patch.object(win_console, "type_line", lambda pid, text: typed.append(text)), \
                mock.patch.object(win_console, "press_key", lambda *a, **k: pressed.append(a)), \
                mock.patch.object(session_typing.time, "sleep", lambda s: None), \
                mock.patch.object(session_typing.time, "time", lambda: float(next(clock))):
            self.assertTrue(session_typing.remote_control_asked_retry(1, 10 ** 5, "s"))
        self.assertEqual((typed, pressed), ([""], []))

    @unittest.skipUnless(os.name == "nt", "typing into sessions is Windows only")
    def test_dialog_that_stays_connected_is_closed(self):
        from encore import session_typing, win_console
        clock = iter(range(10 ** 6))
        pressed = []
        with mock.patch.object(win_console, "read_screen", lambda pid: (self.RC_CONNECTED, (0, 0))), \
                mock.patch.object(win_console, "type_line", lambda pid, text: self.fail("typed")), \
                mock.patch.object(win_console, "press_key", lambda *a, **k: pressed.append(a[1])), \
                mock.patch.object(session_typing.time, "sleep", lambda s: None), \
                mock.patch.object(session_typing.time, "time", lambda: float(next(clock))), \
                mock.patch.object(files, "log_event", lambda text: None):
            self.assertFalse(session_typing.remote_control_asked_retry(1, 10 ** 5, "s"))
        self.assertEqual(pressed, ["\x1b"])

    def test_viewing_agent(self):
        # A subagent picked from the agent list: the empty box shows "Message @<name>…".
        lines, row = self.screen("❯\xa0Message @general-purpose…")
        self.assertTrue(screen.viewing_agent(lines, (2, row)))
        self.assertFalse(screen.viewing_agent(lines, (27, row)))   # typed by the person: cursor after it
        lines, row = self.screen("❯\xa0")
        self.assertFalse(screen.viewing_agent(lines, (2, row)))
        lines, row = self.screen('❯\xa0Try "write a test for <filepath>"')
        self.assertFalse(screen.viewing_agent(lines, (2, row)))

    # Right after a subagent is picked from the list (seen on a real screen): the cursor stays on
    # its list row, so the box's hint looks like typed text.
    AGENT_LIST = ["✻ Razzmatazzing… (44s · ↓ 34.4k tokens)", "", "─" * 100 + " wait test ─",
                  "❯ Message @general-purpose…", "─" * 120, "  [sub]", "  ↑/↓ to select", "",
                  "  ◯ main", "❯ ● general-purpose  waiting on 1 shell   44s · ↓ 34.4k tokens"]

    def test_in_agent_list(self):
        lines = self.AGENT_LIST
        self.assertTrue(screen.in_agent_list(lines, (0, 9)))
        self.assertFalse(screen.in_agent_list(lines, (2, 3)))           # back in the box
        lines, row = self.screen("❯\xa0first line")
        self.assertFalse(screen.in_agent_list(lines, (4, row)))
        self.assertFalse(screen.in_agent_list(["Enter to select"], (0, 0)))

    MAIN_BOX = (AGENT_LIST[:2] + ["─" * 120, "❯ ", "─" * 120, "  [sub]", ""], (2, 3))

    def run_with_list(self, read_screen, on_key=None):
        from encore import session_typing, win_console
        clock = iter(range(10 ** 6))
        typed, pressed = [], []

        def press(pid, ch, vk, ctrl=False):
            pressed.append(vk)
            if on_key:
                on_key(vk)
        with mock.patch.object(win_console, "read_screen", read_screen), \
                mock.patch.object(win_console, "type_line", lambda pid, text: typed.append(text)), \
                mock.patch.object(win_console, "press_key", press), \
                mock.patch.object(session_typing.time, "sleep", lambda s: None), \
                mock.patch.object(session_typing.time, "time", lambda: float(next(clock))), \
                mock.patch.object(files, "log_event", lambda text: None):
            done = session_typing.type_one(1, "/remote-control", 10 ** 5, "s")
        return done, typed, pressed

    @unittest.skipUnless(os.name == "nt", "typing into sessions is Windows only")
    def test_typing_waits_while_the_agent_list_is_in_use(self):
        # The person goes back to the box by themselves, soon.
        views = [(self.AGENT_LIST, (0, 9))] * 3 + [self.MAIN_BOX]
        done, typed, pressed = self.run_with_list(lambda pid: views.pop(0) if len(views) > 1 else views[0])
        self.assertEqual((done, typed, pressed), (True, ["/remote-control"], []))

    @unittest.skipUnless(os.name == "nt", "typing into sessions is Windows only")
    def test_left_in_the_agent_list_goes_back_up_to_the_box(self):
        # Nobody moves in the list: after a while ↑ (vk 0x26) takes the cursor back to the box.
        where = {"rows_up": 2}

        def read_screen(pid):
            if where["rows_up"] > 0:
                return self.AGENT_LIST, (0, 7 + where["rows_up"])
            return self.MAIN_BOX

        def on_key(vk):
            if vk == 0x26:
                where["rows_up"] -= 1
        done, typed, pressed = self.run_with_list(read_screen, on_key)
        self.assertEqual((done, typed, pressed), (True, ["/remote-control"], [0x26, 0x26]))

    class FakeConsole:
        """A session screen: the main conversation or a subagent, the input box, Ctrl+S's stash."""
        RULE = "─" * 40

        def __init__(self, views, text="", limit_wait=False):
            self.views, self.text, self.stash, self.limit_wait = list(views), text, None, limit_wait
            self.typed, self.pressed = [], []

        def read_screen(self, pid):
            view = self.views.pop(0) if len(self.views) > 1 else self.views[0]
            hint = "Message @general-purpose…" if view == "agent" else ""
            box = "❯\xa0" + (self.text or hint)
            lines = ["● OK", ""] + (["  Continuing automatically at 10:17am · Esc to cancel"]
                                    if self.limit_wait and view == "agent" else [])
            lines += [self.RULE, box, self.RULE, ""]
            return lines, (2 + len(self.text), lines.index(box))

        def press_key(self, pid, ch, vk, ctrl=False):
            self.pressed.append(ch)
            if ch == "\x13":
                if self.text:
                    self.stash, self.text = self.text, ""
                elif self.stash:
                    self.text, self.stash = self.stash, None

        def type_line(self, pid, text):
            self.typed.append(text)

    def run_type_one(self, console, cancel_wait=False):
        from encore import session_typing, win_console
        clock = iter(range(10 ** 6))
        with mock.patch.object(win_console, "read_screen", console.read_screen), \
                mock.patch.object(win_console, "press_key", console.press_key), \
                mock.patch.object(win_console, "type_line", console.type_line), \
                mock.patch.object(session_typing.time, "sleep", lambda s: None), \
                mock.patch.object(session_typing.time, "time", lambda: float(next(clock))), \
                mock.patch.object(files, "log_event", lambda text: None):
            return session_typing.type_one(1, "/remote-control", 10 ** 5, "s", cancel_wait=cancel_wait)

    @unittest.skipUnless(os.name == "nt", "typing into sessions is Windows only")
    def test_typing_waits_while_a_subagent_is_shown(self):
        # What is typed there would go to the subagent, and Esc would stop it.
        console = self.FakeConsole(["agent"] * 6 + ["main"], limit_wait=True)
        self.assertTrue(self.run_type_one(console, cancel_wait=True))
        self.assertEqual((console.typed, console.pressed), (["/remote-control"], []))
        console = self.FakeConsole(["agent"])
        self.assertFalse(self.run_type_one(console))   # still on the subagent at the deadline
        self.assertEqual(console.typed, [])

    @unittest.skipUnless(os.name == "nt", "typing into sessions is Windows only")
    def test_draft_typed_to_a_subagent_is_given_back(self):
        # The draft hides the subagent's hint; it shows once the draft is put aside.
        console = self.FakeConsole(["agent"] * 12 + ["main"], text="draft")
        self.assertTrue(self.run_type_one(console))
        # Put aside, given back, then (main conversation) put aside again before typing.
        self.assertEqual(console.pressed, ["\x13", "\x13", "\x13"])
        self.assertEqual((console.typed, console.stash), (["/remote-control"], "draft"))

    def write(self, records):
        f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
        self.addCleanup(os.unlink, f.name)
        for r in records:
            f.write(json.dumps(r) + "\n")
        f.close()
        return f.name

    LIMIT = {"type": "assistant", "error": "rate_limit", "isApiErrorMessage": True,
             "message": {"role": "assistant", "content": [{"type": "text", "text": "You've hit your limit"}]}}
    ASK = {"type": "user", "message": {"role": "user", "content": "do it"}}
    REPLY = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]}}
    LOCAL = {"type": "user", "message": {"role": "user",
                                         "content": "<command-name>/remote-control</command-name>"}}

    def test_stopped_at_limit(self):
        self.assertTrue(transcript.stopped_at_limit(self.write([self.ASK, self.LIMIT, {"type": "system"}])))
        self.assertTrue(transcript.stopped_at_limit(self.write([self.ASK, self.LIMIT, self.LOCAL])))
        self.assertFalse(transcript.stopped_at_limit(self.write([self.ASK, self.LIMIT, self.ASK, self.REPLY])))
        self.assertFalse(transcript.stopped_at_limit(self.write([self.ASK, self.REPLY])))
        self.assertFalse(transcript.stopped_at_limit(None))


class WindowsCodeIsolationTests(unittest.TestCase):
    def test_the_command_line_loads_without_the_windows_console_code(self):
        # The ctypes code is loaded only when something is typed into a session (Windows).
        src = str(Path(__file__).resolve().parent.parent / "src")
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import encore.cli; "
                "print(sorted(m for m in sys.modules if m.startswith('encore.') "
                "and m.split('.')[1] in ('win_console', 'session_typing')))")
        r = subprocess.run([sys.executable, "-I", "-c", code, src], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
