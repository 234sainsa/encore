"""Staying on the account in use at its usage limit: with the automatic switch off, or when no
saved account can be used sooner. encore remembers the wait (state.json "limit_wait") and starts
one waiter (`encore limit-wait`), which tells the person and, when the limit resets, continues the
sessions that stopped at it.

Sessions and subagents reach the limit together, and their refusals come in a burst: only the
first refusal of a wait starts the waiter.
"""
from __future__ import annotations

import time

from . import background, files, state, usage
from .lock import Lock

ALIVE_SEC = 180       # a waiter that has not written for this long is gone (the PC slept, it crashed)
GUESS_SEC = 5 * 3600  # the reset, when no numbers show when it comes
MIN_WAIT_SEC = 300    # a wait lasts at least this long: never continue a session straight into the limit again

WHY_OFF = "off"            # the automatic switch is off
WHY_NOWHERE = "nowhere"    # no saved account can be used sooner


def reset_guess(name: str, now: float) -> float:
    """When the limit of `name` resets, for a refusal that the numbers do not show yet: the reset
    of its fullest limit among the last numbers seen."""
    seen = state.load()["usage"].get(name) or {}
    live = [w for w in seen.get("windows") or [] if (w.get("resets") or 0) > now]
    if not live:
        return now + GUESS_SEC
    return max(live, key=lambda w: (w["pct"], -w["resets"]))["resets"]


def current():
    """The wait in effect: {"account", "since", "until", "alive", "why"}, or None."""
    w = state.load().get("limit_wait")
    return w if isinstance(w, dict) and w.get("account") else None


def begin(name: str, until: float, why: str, refused=()) -> bool:
    """Called at a refusal at the limit when encore stays on `name`. True when it began a new wait
    (and started its waiter); False when the waiter of this wait is running already. `refused`:
    accounts left out because Anthropic refused their saved login (the notification names them)."""
    now = time.time()
    if until == usage.NEVER:  # the login in use itself was refused: Claude Code will say so
        until = now + GUESS_SEC
    until = max(until, now + MIN_WAIT_SEC)
    with Lock():
        w = current()
        if w and w["account"] == name and now - float(w.get("alive") or 0) < ALIVE_SEC:
            return False
        with state.edit() as st:
            st["limit_wait"] = {"account": name, "since": int(now), "until": int(until),
                                "alive": int(now), "why": why, "refused": list(refused)}
    files.log_event(f"staying on '{name}' at its usage limit ({why}); waiting until {usage.fmt_time(until)}")
    background.start("limit-wait")
    return True


def keep_alive(w: dict, until=None) -> bool:
    """The waiter of `w` is still at it (and the reset moved to `until`). False when `w` is no
    longer the wait in effect."""
    with Lock():
        now = current()
        if not now or now.get("since") != w.get("since"):
            return False
        with state.edit() as st:
            st["limit_wait"]["alive"] = int(time.time())
            if until:
                st["limit_wait"]["until"] = int(until)
    return True


def end(w: dict) -> None:
    with Lock():
        now = current()
        if now and now.get("since") == w.get("since"):
            with state.edit() as st:
                st.pop("limit_wait", None)
