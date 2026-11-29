"""The automatic switch to another account at the usage limit: its settings and the decision.
"""
from __future__ import annotations

import time

from . import Error, dead_logins, files, limit_wait, profiles, state, switch_signal, switching, usage
from .lock import Lock

# A refusal that comes this soon after a switch to the account in use was most likely made with the
# login from before it: sessions and subagents reach the limit together, and their refusals come in
# a burst. Taken as the new account's own, it switched straight back to the old one.
SWITCH_GRACE_SEC = 90


def _seconds_since_switch_to(name: str, now: float):
    """Seconds since the last switch to `name`, or None when the last switch went elsewhere."""
    try:
        sig = switch_signal.read()
    except ValueError:
        return None
    if not sig or sig.get("to") != name or not sig.get("at"):
        return None
    return now - float(sig["at"])


def current_threshold() -> float:
    return float(state.load()["auto"].get("threshold") or 100)


def configure(on: bool, threshold: float | None) -> dict:
    """Turn the automatic switch on or off (and set its threshold). Returns its settings."""
    with state.edit() as st:
        a = st["auto"]
        a["enabled"] = on
        if threshold is not None:
            if not 1 <= threshold <= 100:
                raise Error("the threshold is a percentage from 1 to 100")
            a["threshold"] = threshold
    return a


def switch_if_at_limit(limit_hit: bool = False) -> str | None:
    """When the account in use is at its limit, move to the saved account that can be used first.
    At a real refusal with the automatic switch off, or with no account better, stay and begin a
    wait (limit_wait).

    Called by the StopFailure hook (limit_hit=True: Claude Code was really refused) and, only when
    a threshold below 100% is set, by the watcher (`auto-check`). At 100% the numbers alone never
    switch: Anthropic shows 100% a while before it refuses requests, and the rest of the account
    would go unused. The numbers come from Anthropic: the status line keeps the numbers of the
    last request that worked. Returns the new account."""
    enabled = state.load()["auto"].get("enabled", True)
    threshold = current_threshold()
    if not limit_hit and (not enabled or threshold >= 100):
        return None  # wait until Claude Code is really refused (StopFailure)
    with Lock():
        cur = profiles.sync_back()
        seq = _switch_seq()
    if not cur:
        return None  # the login in use is not saved: leave it alone
    # The usage requests run without the lock: they can take a while.
    now = time.time()
    ready = {cur: usage.usable_from(cur, now, threshold, timeout=8)[0]}
    if limit_hit and ready[cur] <= now:
        since = _seconds_since_switch_to(cur, now)
        if since is not None and since < SWITCH_GRACE_SEC and not _came_from_expired_login():
            # The numbers say the new account can be used: the refusal was the old login's.
            files.log_event(f"usage limit reached {int(since)}s after the switch to '{cur}': "
                            "taken as the old login's; no switch")
            return None
        ready[cur] = limit_wait.reset_guess(cur, now)  # it did stop at the limit, though the numbers do not show it yet
    if ready[cur] <= now:
        return None
    if not enabled:  # only a real refusal gets here: stay, tell the person, go on when it resets
        limit_wait.begin(cur, ready[cur], limit_wait.WHY_OFF)
        return None
    # The others with an expired login need /login first.
    names = [n for n in profiles.profile_names() if n == cur or not dead_logins.is_dead(n)]
    ready.update({n: usage.usable_from(n, now, threshold, timeout=8)[0] for n in names if n != cur})
    refused = [n for n in names if n != cur and ready[n] == usage.NEVER]
    if refused:
        files.log_event(f"not switching to {refused}: Anthropic refused the saved login (it needs /login)")
    best = min(names, key=lambda n: (ready[n], n))
    if ready[best] >= ready[cur]:
        if limit_hit:
            limit_wait.begin(cur, ready[cur], limit_wait.WHY_NOWHERE, refused)
        return None  # no account is better than the one in use
    with Lock():
        if _switched_meanwhile(cur, seq):
            return None
        switching.switch_to(best, why=f"auto: '{cur}' reached its usage limit")
    return best


def _switch_seq():
    """The number of the last switch (switched.json), or None while the file is being written."""
    try:
        return int((switch_signal.read() or {}).get("seq") or 0)
    except ValueError:
        return None


def _switched_meanwhile(cur: str, seq) -> bool:
    """True when another switch came after this decision began (call with the Lock held). Refusals
    come in a burst: two StopFailure hooks can decide at once, and the second must not switch again
    from the login that the first one already left."""
    now_cur = profiles.current_profile()
    if now_cur != cur:
        files.log_event(f"the login changed to '{now_cur}' while deciding; no switch from '{cur}'")
        return True
    now_seq = _switch_seq()
    if seq is not None and now_seq != seq:
        files.log_event(f"another switch (seq {now_seq}) came while deciding; no switch from '{cur}'")
        return True
    return False


EXPIRED_WHY = "has expired"  # in the `why` of a switch away from an expired login


def _came_from_expired_login() -> bool:
    """True when the last switch left an expired login. A usage-limit refusal soon after it is the
    new account's own: the old login could only have been refused with "Login expired"."""
    try:
        sig = switch_signal.read() or {}
    except ValueError:
        return False
    return EXPIRED_WHY in str(sig.get("why"))


def leave_expired_login() -> str | None:
    """Called by the StopFailure hook when Claude Code was refused with "Login expired": mark the
    login in use, and move back to the account the last switch came from, or another saved account
    with a working login. One that can be used now comes first; when all of them are at their limit,
    encore still moves (the expired login never works again until /login) and waits for that limit
    (limit_wait) instead of asking the sessions to continue. With none, stay. Returns the new account."""
    with Lock():
        cur = profiles.sync_back()
        seq = _switch_seq()
    if not cur:
        return None
    now = time.time()
    try:
        sig = switch_signal.read() or {}
    except ValueError:
        sig = {}
    since = now - float(sig.get("at") or 0)
    if sig.get("to") == cur and EXPIRED_WHY in str(sig.get("why")) and since < SWITCH_GRACE_SEC:
        # encore just left an expired login for this one: a session still sent a request with it.
        files.log_event(f"login expired {int(since)}s after the switch to '{cur}': taken as the old login's")
        return None
    dead_logins.mark(cur)
    files.log_event(f"the saved login of '{cur}' has expired; it needs /login")
    if not state.load()["auto"].get("enabled", True):
        return None
    came_from = sig.get("from") if sig.get("to") == cur else None
    others = [n for n in profiles.profile_names() if n != cur and not dead_logins.is_dead(n)]
    ready = {n: usage.usable_from(n, now, current_threshold(), timeout=8)[0] for n in others}
    others = [n for n in others if ready[n] != usage.NEVER]
    if not others:
        files.log_event(f"no other saved account has a working login; staying on '{cur}'")
        return None
    # Usable now first; then the account the switch came from; then the first to reset.
    best = min(others, key=lambda n: (ready[n] > now, n != came_from, ready[n], n))
    at_limit = ready[best] > now
    with Lock():
        if _switched_meanwhile(cur, seq):
            return None
        switching.switch_to(best, why=f"auto: the login of '{cur}' {EXPIRED_WHY} (run /login with it)"
                            + (f"; '{best}' is at its usage limit" if at_limit else ""), at_limit=at_limit)
    if at_limit:
        limit_wait.begin(best, ready[best], limit_wait.WHY_NOWHERE)
    return best
