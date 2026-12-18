"""User management: login, roles (admin/user), session secret.

Users live in /config/users.json (passwords stored as scrypt hashes via
werkzeug). The first account is created by the setup wizard and is an admin.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from functools import wraps
from pathlib import Path

from flask import jsonify, redirect, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from .config import cfg


def _users_path() -> Path:
    p = Path(os.environ.get("NIGHTSHIFT_CONFIG", "/config/config.yaml")).parent / "users.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _secret_path() -> Path:
    return _users_path().parent / ".session-secret"


def session_secret() -> str:
    """Persistent Flask session key – survives container restarts."""
    p = _secret_path()
    if p.exists():
        return p.read_text().strip()
    secret = secrets.token_hex(32)
    p.write_text(secret)
    try:
        p.chmod(0o600)
    except OSError:
        pass
    return secret


def _load() -> list[dict]:
    try:
        with open(_users_path()) as f:
            return json.load(f)
    except Exception:
        return []


def _save(users: list[dict]):
    path = _users_path()
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(users, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def has_users() -> bool:
    return bool(_load())


def list_users() -> list[dict]:
    """Without password hashes – for the management UI."""
    return [{"username": u["username"], "role": u.get("role", "user"),
             "navidrome_user": u.get("navidrome_user", "")}
            for u in _load()]


def get_user(username: str) -> dict | None:
    return next((u for u in _load()
                 if u["username"].lower() == (username or "").lower()), None)


def set_navidrome_user(username: str, navidrome_user: str) -> tuple[bool, str]:
    """Which Navidrome account a user's Discover page works with ("" = by name)."""
    users = _load()
    for u in users:
        if u["username"].lower() == (username or "").lower():
            if navidrome_user:
                u["navidrome_user"] = navidrome_user
            else:
                u.pop("navidrome_user", None)
            _save(users)
            return True, "Saved"
    return False, "User not found"


def create_user(username: str, password: str, role: str = "user") -> tuple[bool, str]:
    username = (username or "").strip()
    if not username or not password:
        return False, "Username and password required"
    if len(password) < 4:
        return False, "Password too short (min. 4 characters)"
    if role not in ("admin", "user"):
        role = "user"
    users = _load()
    if any(u["username"].lower() == username.lower() for u in users):
        return False, "Username already exists"
    users.append({
        "username": username,
        "password_hash": generate_password_hash(password),
        "role": role,
    })
    _save(users)
    return True, "User created"


def delete_user(username: str) -> tuple[bool, str]:
    users = _load()
    target = next((u for u in users
                   if u["username"].lower() == username.lower()), None)
    if not target:
        return False, "User not found"
    if target.get("role") == "admin":
        admins = [u for u in users if u.get("role") == "admin"]
        if len(admins) <= 1:
            return False, "The last admin cannot be deleted"
    _save([u for u in users if u is not target])
    return True, "User deleted"


def change_password(username: str, new_password: str) -> tuple[bool, str]:
    if len(new_password or "") < 4:
        return False, "Password too short (min. 4 characters)"
    users = _load()
    for u in users:
        if u["username"].lower() == username.lower():
            u["password_hash"] = generate_password_hash(new_password)
            _save(users)
            return True, "Password changed"
    return False, "User not found"


def verify(username: str, password: str) -> dict | None:
    for u in _load():
        if (u["username"].lower() == (username or "").lower()
                and check_password_hash(u["password_hash"], password or "")):
            return {"username": u["username"], "role": u.get("role", "user")}
    return None


def linked_to(navidrome_user: str) -> dict | None:
    """The Nightshift account that belongs to a Navidrome account.

    The account of the same name, unless an admin linked that one to another
    Navidrome account; otherwise the one account linked to it under
    Settings -> Users. None when there is none, or more than one.
    """
    name = (navidrome_user or "").lower()
    if not name:
        return None
    users = _load()
    same = next((u for u in users if u["username"].lower() == name), None)
    if same and (same.get("navidrome_user") or name).lower() == name:
        return same
    linked = [u for u in users if (u.get("navidrome_user") or "").lower() == name]
    return linked[0] if len(linked) == 1 else None


def _can_create(navidrome_user: str) -> bool:
    """Whether a first sign-in may make a Nightshift account for this
    Navidrome account: the name is free, nobody is linked to it, and it is
    not the service account Nightshift itself works with."""
    name = (navidrome_user or "").strip().lower()
    if not name or name == (cfg.navidrome.username or "").strip().lower():
        return False
    return not any(u["username"].lower() == name
                   or (u.get("navidrome_user") or "").lower() == name
                   for u in _load())


# Wrong Navidrome passwords per account name: five within ten minutes, then
# Navidrome is not asked again until the oldest has aged out. Nightshift is
# often reachable from outside where Navidrome's own login is not.
_MISSES: dict[str, list[float]] = {}
_MISS_LIMIT = 5
_MISS_WINDOW = 600
_MISS_NAMES = 2000


def verify_navidrome(username: str, password: str) -> dict | None:
    """Sign-in with a Navidrome password, as the linked Nightshift account -
    or, where the admin allows it, as a new one made for that account."""
    from . import navidrome
    if not navidrome.login_enabled():
        return None
    username = (username or "").strip()
    user = linked_to(username)
    create = not user and navidrome.login_creates() and _can_create(username)
    if not user and not create:
        return None
    name = username.lower()
    now = time.time()
    misses = [t for t in _MISSES.get(name, []) if now - t < _MISS_WINDOW]
    if len(misses) >= _MISS_LIMIT:
        _MISSES[name] = misses
        return None
    right = navidrome.check_password(username, password)
    if right is False:
        misses.append(now)
    if misses:
        # With accounts made on the fly any name gets here: keep the list small.
        if name not in _MISSES and len(_MISSES) >= _MISS_NAMES:
            for old in [k for k, v in _MISSES.items() if now - v[-1] >= _MISS_WINDOW]:
                del _MISSES[old]
            if len(_MISSES) >= _MISS_NAMES:
                del _MISSES[min(_MISSES, key=lambda k: _MISSES[k][-1])]
        _MISSES[name] = misses
    else:
        _MISSES.pop(name, None)
    if not right:
        return None
    if create:
        # Nobody knows this password: the account signs in through Navidrome
        # until an admin gives it one under Settings -> Users.
        made, _ = create_user(navidrome.account_name(username, password),
                              secrets.token_urlsafe(32), role="user")
        user = linked_to(username) if made else None
        if not user:
            return None
        print(f"[auth] Nightshift account made for Navidrome account {user['username']!r}",
              flush=True)
    return {"username": user["username"], "role": user.get("role", "user")}


# ------------------------------------------------------------------
# Session helpers and decorators
# ------------------------------------------------------------------

def current_user() -> dict | None:
    if "user" in session:
        return session["user"]
    return None


def is_admin() -> bool:
    u = current_user()
    return bool(u and u.get("role") == "admin")


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            if request.path.startswith("/api/") or request.method != "GET":
                return jsonify({"error": "Not signed in"}), 401
            return redirect("/login")
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            if request.path.startswith("/api/") or request.method != "GET":
                return jsonify({"error": "Not signed in"}), 401
            return redirect("/login")
        if not is_admin():
            return jsonify({"error": "Administrators only"}), 403
        return fn(*args, **kwargs)
    return wrapper
