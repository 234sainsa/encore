"""The automatic switch to another account at the usage limit: its settings and the decision.
"""
from __future__ import annotations

import time

from . import Error, files, profiles, state, switch_signal, switching, usage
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

    Called by the StopFailure hook (limit_hit=True: Claude Code was really refused) and, only when
    a threshold below 100% is set, by the watcher (`auto-check`). At 100% the numbers alone never
    switch: Anthropic shows 100% a while before it refuses requests, and the rest of the account
    would go unused. The numbers come from Anthropic: the status line keeps the numbers of the
    last request that worked. Returns the new account."""
    st = state.load()
    if not st["auto"].get("enabled", True):
        return None
    threshold = current_threshold()
    if not limit_hit and threshold >= 100:
        return None  # wait until Claude Code is really refused (StopFailure)
    with Lock():
        cur = profiles.sync_back()
    if not cur:
        return None  # the login in use is not saved: leave it alone
    names = profiles.profile_names()
    if len(names) < 2:
        return None
    # The usage requests run without the lock: they can take a while.
    now = time.time()
    ready = {cur: usage.usable_from(cur, now, threshold, timeout=8)[0]}
    if limit_hit and ready[cur] <= now:
        since = _seconds_since_switch_to(cur, now)
        if since is not None and since < SWITCH_GRACE_SEC:
            # The numbers say the new account can be used: the refusal was the old login's.
            files.log_event(f"usage limit reached {int(since)}s after the switch to '{cur}': "
                            "taken as the old login's; no switch")
            return None
        ready[cur] = now + 5 * 3600  # it did stop at the limit, though the numbers do not show it yet
    if ready[cur] <= now:
        return None
    ready.update({n: usage.usable_from(n, now, threshold, timeout=8)[0] for n in names if n != cur})
    best = min(names, key=lambda n: (ready[n], n))
    if ready[best] >= ready[cur]:
        return None  # no account is better than the one in use
    with Lock():
        if profiles.current_profile() != cur:
            return None  # someone switched in the meantime
        switching.switch_to(best, why=f"auto: '{cur}' reached its usage limit")
    return best
