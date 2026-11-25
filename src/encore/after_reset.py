"""`encore limit-wait`: the waiter of a stay at the usage limit (started by limit_wait.begin).

It tells the person once (a desktop notification), waits until the limit resets, then types the
after-limit text into each session that stopped at the limit (Windows; elsewhere it only tells the
person that the limit reset). A switch during the wait ends it: the switch continues the sessions.
"""
from __future__ import annotations

import time

from . import (IS_WIN, background, dead_logins, files, limit_wait, on_switch, profiles, state, switch_signal, toast,
               transcript, usage)

POLL_SEC = 60    # how often the waiter looks at the wait (and says it is alive)
SLACK_SEC = 60   # how long past the reset it waits before asking Anthropic whether the limit reset
AGENT_WINDOW_SEC = 600  # subagents that stopped this long before the wait began count too


def run() -> None:
    w = limit_wait.current()
    if not w:
        return
    name, until = w["account"], float(w["until"])
    text = on_switch.config().get("after_limit_text") or ""
    no_login = sorted((set(dead_logins.names()) | set(w.get("refused") or [])) - {name})
    if w.get("why") == limit_wait.WHY_OFF:
        head = "自動の切り替えは止めてあります。"
    elif no_login:
        head = f"{'・'.join(no_login)} はログインが切れているので切り替えません（{no_login[0]} で /login）。"
    else:
        head = "切り替えられるアカウントがありません。"
    tail = ("戻ったら、止まった会話に続きを打ちます。" if IS_WIN and text else "戻ったらお知らせします。")
    toast.show(f"encore: {name} が使用量の上限です", f"{head}{usage.fmt_time(until)} ごろ戻ります。{tail}")
    checked = int(w["since"])  # numbers seen up to here are the ones of the refusal
    while True:
        time.sleep(POLL_SEC)
        if profiles.current_profile() != name:
            files.log_event(f"limit wait on '{name}': the login changed; the switch continues the sessions")
            limit_wait.end(w)
            return
        if not limit_wait.keep_alive(w):
            return  # a newer wait has its own waiter
        now = time.time()
        if now < until + SLACK_SEC:
            checked, early = _lifted_early(name, now, checked)
            if early:
                files.log_event(f"limit wait on '{name}': the limit lifted before {usage.fmt_time(until)} ({early})")
                break
            continue
        again, source = usage.usable_from(name, now, timeout=8)
        if again <= now or again == usage.NEVER:
            break  # NEVER: the login in use was refused; Claude Code tells the person (/login)
        until = again  # still at a limit (e.g. the weekly one under the 5-hour one)
        limit_wait.keep_alive(w, until)
        files.log_event(f"limit wait on '{name}': still at a limit ({source}); waiting until {usage.fmt_time(until)}")
    limit_wait.end(w)
    files.log_event(f"limit wait on '{name}': the usage limit reset")
    if not IS_WIN or not text:
        toast.show(f"encore: {name} の上限が戻りました", "続きを始められます。")
        return
    from . import win_console  # Windows only (ctypes)

    for pid in win_console.session_pids():
        background.start(f"limit-wait --pid {pid} --since {int(w['since'])}")


def _lifted_early(name: str, now: float, checked: int):
    """(when the numbers were last looked at, where they came from or "" while still at the limit).

    A limit can lift before its reset time: a plan upgrade, or Anthropic resetting it. The status
    line keeps the numbers of the account in use; when numbers newer than `checked` show no limit
    at 100%, ask Anthropic to make sure (only then: one question per change of the numbers)."""
    seen = state.load()["usage"].get(name) or {}
    at = int(seen.get("at") or 0)
    if at <= checked:
        return checked, ""
    if any(w["pct"] >= 100 and (w.get("resets") or 0) > now for w in seen.get("windows") or []):
        return at, ""
    again, source = usage.usable_from(name, now, timeout=8)
    return at, (source if again <= now else "")


def type_into_one(pid: int, since: int) -> None:
    """`encore limit-wait --pid <pid> --since <when the wait began>`: type the after-limit text
    into that session when it, or one of its subagents, stopped at the limit."""
    try:
        _type_into_one(pid, since)
    except Exception as e:  # nobody sees a traceback of a background process
        files.log_event(f"after-limit pid{pid} error: {type(e).__name__}: {e}")


def _type_into_one(pid: int, since: int) -> None:
    from . import session_typing  # Windows only (ctypes)

    cfg = on_switch.config()
    text = cfg.get("after_limit_text") or ""
    session = f"pid{pid}"
    if not text or not switch_signal.first_notice(session, f"limit{since}"):
        return
    path = transcript.of_pid(pid)
    after = since - AGENT_WINDOW_SEC
    if not (session_typing.limit_wait_on_screen(pid) or transcript.stopped_at_limit(path)
            or transcript.limit_note_left(path, after) or transcript.agent_stopped_at_limit(path, after)):
        files.log_event(f"after-limit session={session}: did not stop at the limit; not typing")
        return
    deadline = time.time() + float(cfg.get("wait_sec") or 600)
    with session_typing.console_turn(pid, deadline, session) as turn:
        if not turn:
            files.log_event(f"after-limit session={session}: gave up (another encore kept typing into it)")
            return
        session_typing.type_one(pid, text, deadline, session, cancel_wait=True)
