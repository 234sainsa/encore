"""Saved logins that Claude Code found expired ("Login expired · Please run /login").

A saved login can stop working before the expiry it carries (the refresh token was replaced
elsewhere), and encore cannot tell before it is used: encore does not renew tokens itself. So a
login is marked when Claude Code is refused with it, and the mark holds only while the saved login
stays the same: a new /login with that account replaces it, and the mark no longer applies.
"""
from __future__ import annotations

import hashlib

from . import profiles, state


def _stamp(name: str) -> str:
    """What tells the saved login of `name` apart from the next one: a short hash of its refresh
    token (the token itself stays out of state.json)."""
    oauth = profiles.load_secret(name).get("claudeAiOauth") or {}
    token = str(oauth.get("refreshToken") or oauth.get("accessToken") or "")
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def mark(name: str) -> None:
    with state.edit() as st:
        st.setdefault("dead_logins", {})[name] = _stamp(name)


def is_dead(name: str) -> bool:
    seen = (state.load().get("dead_logins") or {}).get(name)
    try:
        return seen is not None and seen == _stamp(name)
    except Exception:  # the profile is gone
        return False


def names() -> list:
    return [n for n in profiles.profile_names() if is_dead(n)]
