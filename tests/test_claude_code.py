"""What encore puts into Claude Code: the status line, and settings.json (install, uninstall)."""
import io
import json
import os
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from support import Base
from encore import claude_settings, commands, files, paths, profiles, state, statusline


class ReloginTests(Base):
    def test_login_inside_claude_code_is_kept_in_the_profile(self):
        self.login("a1", "a@example.com")
        self.quiet(commands.cmd_save, "a")
        self.login("a2", "a@example.com")  # the login expired; /login in Claude Code, same account
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("{}")), redirect_stdout(out):
            statusline.run()
        self.assertEqual(profiles.load_secret("a")["claudeAiOauth"], self.live()["claudeAiOauth"])

    def test_statusline_warns_before_the_login_expires(self):
        self.login("a1", "a@example.com")
        self.quiet(commands.cmd_save, "a")
        meta = profiles.load_meta("a")
        meta["loginExpiresAt"] = int((time.time() + 86400) * 1000)
        profiles.save_profile("a", meta, profiles.load_secret("a"))
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("{}")), redirect_stdout(out), \
                mock.patch.object(profiles, "sync_back", lambda: "a"):
            statusline.run()
        self.assertIn("ログインの期限", out.getvalue())


class StatusLineTests(Base):
    def test_statusline_shows_usage_in_words(self):
        self.login("a1", "a@example.com")
        self.quiet(commands.cmd_save, "a")
        data = {"rate_limits": {"seven_day": {"used_percentage": 94, "resets_at": time.time() + 3 * 86400}}}
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(data))), redirect_stdout(out):
            statusline.run()
        self.assertRegex(out.getvalue(), r"^\[a\] 1週間 94%\(\d{1,2}/\d{1,2} \d{1,2}:\d\d\)")


class InstallTests(Base):
    def test_install_keeps_existing_status_line_and_hooks(self):
        files.write_json(paths.settings_path(), {
            "statusLine": {"type": "command", "command": "my-line"},
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "x"}]}]},
            "theme": "dark"})
        self.quiet(commands.cmd_install)
        self.quiet(commands.cmd_install)  # twice: no duplicates
        s = claude_settings.load()
        self.assertEqual(s["statusLine"]["command"], "encore statusline")
        self.assertEqual([g["matcher"] for g in s["hooks"]["StopFailure"]], ["rate_limit", "authentication_failed"])
        self.assertEqual(len(s["hooks"]["SessionStart"]), 1)
        fc = s["hooks"]["FileChanged"][0]
        self.assertEqual(fc["matcher"], "switched.json")
        self.assertTrue(fc["hooks"][0]["async"] and fc["hooks"][0]["asyncRewake"])
        self.assertEqual(len(s["hooks"]["CwdChanged"]), 1)
        self.assertEqual(state.load()["statusline_then"], "my-line")
        self.quiet(commands.cmd_uninstall)
        s = claude_settings.load()
        self.assertEqual(s["statusLine"]["command"], "my-line")
        self.assertEqual(s["hooks"], {"Stop": [{"hooks": [{"type": "command", "command": "x"}]}]})
        self.assertEqual(s["theme"], "dark")

    def test_install_makes_claude_code_stop_at_the_usage_limit(self):
        key, value = claude_settings.STOP_AT_LIMIT
        files.write_json(paths.settings_path(), {"env": {"CLAUDE_CODE_RETRY_WATCHDOG": "1"}})
        self.quiet(commands.cmd_install)
        self.assertEqual(claude_settings.load()["env"][key], value)
        # Taken out by the person: it stays out (also when a new session starts).
        s = claude_settings.load()
        del s["env"][key]
        claude_settings.save(s)
        self.quiet(commands.cmd_install)
        claude_settings.add_stop_at_limit()
        self.assertNotIn(key, claude_settings.load()["env"])

    def test_uninstall_takes_out_only_the_value_encore_put_in(self):
        key, value = claude_settings.STOP_AT_LIMIT
        self.quiet(commands.cmd_install)
        self.quiet(commands.cmd_uninstall)
        self.assertNotIn("env", claude_settings.load())
        # A value the person set is theirs: install leaves it, uninstall too.
        files.write_json(paths.settings_path(), {"env": {key: "60000"}})
        with state.edit() as st:
            st.pop("stop_at_limit_added", None)
        self.quiet(commands.cmd_install)
        self.quiet(commands.cmd_uninstall)
        self.assertEqual(claude_settings.load()["env"][key], "60000")

    def test_session_start_adds_hooks_that_an_older_install_lacks(self):
        self.quiet(commands.cmd_install)
        s = claude_settings.load()
        del s["hooks"]["CwdChanged"]
        s["hooks"]["StopFailure"] = s["hooks"]["StopFailure"][:1]  # before "Login expired" was handled
        claude_settings.save(s)
        claude_settings.add_missing_hooks()
        self.assertEqual(len(claude_settings.load()["hooks"]["CwdChanged"]), 1)
        self.assertEqual([g["matcher"] for g in claude_settings.load()["hooks"]["StopFailure"]],
                         ["rate_limit", "authentication_failed"])
        claude_settings.add_missing_hooks()  # nothing twice
        self.assertEqual(len(claude_settings.load()["hooks"]["StopFailure"]), 2)
        # Not installed (after uninstall): nothing is added.
        self.quiet(commands.cmd_uninstall)
        claude_settings.add_missing_hooks()
        self.assertNotIn("hooks", claude_settings.load())

    def test_only_command_lines_that_run_encore_are_ours(self):
        self.assertTrue(claude_settings.is_ours('"C:/py.exe" "C:/src/encore/encore.py" statusline'))
        self.assertTrue(claude_settings.is_ours('"/usr/bin/python3" -m encore hook-stop-failure'))
        self.assertTrue(claude_settings.is_ours(f'"py" "C:/src/{paths.OLD_NAME}/{paths.OLD_NAME}.py" statusline'))
        self.assertFalse(claude_settings.is_ours("python encore-backup.py"))
        self.assertFalse(claude_settings.is_ours("notify --title encore done"))

    def test_install_replaces_the_entries_of_the_old_name_and_keeps_the_rest(self):
        old = f'"py" "C:/src/{paths.OLD_NAME}/{paths.OLD_NAME}.py"'
        other = {"hooks": [{"type": "command", "command": "python encore-backup.py"}]}
        files.write_json(paths.settings_path(), {
            "statusLine": {"type": "command", "command": f"{old} statusline", "padding": 0},
            "hooks": {"StopFailure": [{"matcher": "rate_limit",
                                       "hooks": [{"type": "command", "command": f"{old} hook-stop-failure"}]},
                                      other]}})
        self.quiet(commands.cmd_install)
        s = claude_settings.load()
        self.assertEqual(s["statusLine"]["command"], "encore statusline")
        self.assertNotIn("statusline_then", state.load())
        self.assertEqual(s["hooks"]["StopFailure"][0], other)
        self.assertEqual(s["hooks"]["StopFailure"][1]["hooks"][0]["command"], "encore hook-stop-failure")
        self.assertEqual(len(s["hooks"]["StopFailure"]), 3)  # theirs, ours for the limit and for "Login expired"
        self.assertNotIn(paths.OLD_NAME, json.dumps(s))


class OldFolderTests(Base):
    def test_old_folder_is_used_until_install_moves_it(self):
        root = Path(self.tmp.name) / "user"
        old = root / f".{paths.OLD_NAME}"
        old.mkdir(parents=True)
        (old / "state.json").write_text('{"auto": {"enabled": false}}', encoding="utf-8")
        env = dict(os.environ)
        env.pop("ENCORE_HOME")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("pathlib.Path.home", return_value=root):
            self.assertEqual(paths.home(), old)
            self.quiet(commands.cmd_install)
            self.assertEqual(paths.home(), root / ".encore")
            self.assertFalse(old.exists())
            self.assertFalse(state.load()["auto"]["enabled"])


if __name__ == "__main__":
    unittest.main()
