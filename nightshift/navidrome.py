"""Navidrome integration: playlist visibility and owner assignment.

Optional – only active when cfg.navidrome.enabled is True.
Uses Navidrome's internal REST API (the same one the web UI uses).
Note: the playlist API's name query parameter raises "ambiguous column
name" in some versions – hence the client-side filtering.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
import urllib.parse
import urllib.request

from .config import cfg


def enabled() -> bool:
    return bool(cfg.navidrome.enabled and cfg.navidrome.username and cfg.navidrome.password)


def _req(method: str, path: str, token: str | None = None, data=None):
    url = cfg.navidrome.url.rstrip("/") + path
    headers = {"Content-Type": "application/json"}
    if token:
        headers["x-nd-authorization"] = f"Bearer {token}"
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw else {}


# A token is reused instead of asked for per request: Navidrome answers the
# third login within a minute with HTTP 429, and every caller here treats a
# failed request as "Navidrome cannot be asked" - which would quietly turn
# owner assignment off halfway through a nightly run.
_TOKEN_TTL = 600
_token: tuple[float, str] | None = None


def login() -> str:
    global _token
    if not enabled():
        raise RuntimeError("Navidrome integration not configured")
    if _token and time.time() - _token[0] < _TOKEN_TTL:
        return _token[1]
    res = _req("POST", "/auth/login",
               data={"username": cfg.navidrome.username,
                     "password": cfg.navidrome.password})
    _token = (time.time(), res["token"])
    return _token[1]


def login_enabled() -> bool:
    """Whether people may sign in to Nightshift with their Navidrome password."""
    return bool(cfg.navidrome.enabled and cfg.navidrome.url
                and cfg.path("navidrome.login", False))


def login_creates() -> bool:
    """Whether a Navidrome account without a Nightshift account gets one."""
    return login_enabled() and bool(cfg.path("navidrome.login_create", False))


def _subsonic(call: str, username: str, password: str,
              more: dict | None = None) -> dict | None:
    """A Subsonic call as that account, with a salted token as every client
    sends it. None when Navidrome cannot be asked."""
    salt = secrets.token_hex(8)
    query = urllib.parse.urlencode({
        "u": username, "s": salt,
        "t": hashlib.md5((password + salt).encode()).hexdigest(),
        "v": "1.16.1", "c": "nightshift", "f": "json", **(more or {})})
    url = f"{cfg.navidrome.url.rstrip('/')}/rest/{call}.view?{query}"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.loads(r.read().decode()).get("subsonic-response") or {}
    except Exception:
        return None


def check_password(username: str, password: str) -> bool | None:
    """Asks Navidrome whether this is the account's password.

    Through the Subsonic API's ping: /auth/login answers the third try within
    a minute with 429. None when Navidrome cannot be asked.
    """
    if not username or not password:
        return False
    answer = _subsonic("ping", username, password)
    if answer is None:
        return None
    if answer.get("status") == "ok":
        return True
    # 40 = wrong username or password; anything else is Navidrome's trouble.
    return False if (answer.get("error") or {}).get("code") == 40 else None


def account_name(username: str, password: str) -> str:
    """The account's name as Navidrome spells it (people type "anna" for
    "Anna"); the typed one where Navidrome does not say."""
    answer = _subsonic("getUser", username, password, {"username": username}) or {}
    name = ((answer.get("user") or {}).get("username") or "").strip()
    return name if name.lower() == (username or "").strip().lower() else (username or "").strip()


def list_users(token: str) -> list[dict]:
    """All Navidrome users (excluding the service account) for the dropdown."""
    try:
        res = _req("GET", "/api/user?_start=0&_end=100&_sort=name", token=token)
        service_user = (cfg.navidrome.username or "").lower()
        return [{"id": u["id"],
                 "userName": u.get("userName", ""),
                 "name": u.get("name", u.get("userName", ""))}
                for u in res
                if u.get("userName", "").lower() != service_user]
    except Exception:
        return []


def list_playlists(token: str) -> list[dict]:
    """All playlists – filtered client-side (the name query is broken)."""
    return _req("GET", "/api/playlist?_start=0&_end=500&_sort=updatedAt&_order=DESC",
                token=token)


def find_playlist_by_name(token: str, name: str):
    """Find a playlist by name – the first match wins."""
    matches = [pl for pl in list_playlists(token) if pl.get("name") == name]
    return matches[0] if matches else None


def _locate(token: str, name: str, path: str | None):
    """The playlist to act on: the row for the file whenever we know the file.

    Personalized playlists carry the same title in every account, so a name
    is not an identity – Urs' "Daily Mix 3" and Meira's are two rows with one
    name, and picking the wrong one is how one account's playlist ends up
    owned by another. The file a playlist was imported from is unique, so it
    is asked for first; falling back to the name is only safe while that name
    belongs to exactly one playlist.
    """
    playlists = list_playlists(token)
    if path:
        for pl in playlists:
            if pl.get("path") == path:
                return pl
    named = [pl for pl in playlists if pl.get("name") == name]
    if path:
        # Not imported yet: a playlist of the same name from another file is
        # someone else's - an old one being replaced, or another account's.
        named = [pl for pl in named if not pl.get("path")]
        return named[0] if len(named) == 1 else None
    return named[0] if named else None


def playlist_ownership() -> tuple[dict[str, str], set[str]] | None:
    """Who owns which imported playlist file, plus the ids of the admins.

    None when Navidrome cannot be asked at all – callers must then keep their
    previous behaviour instead of guessing an owner.
    """
    if not enabled():
        return None
    try:
        token = login()
        owners = {pl["path"]: pl.get("ownerId") or ""
                  for pl in list_playlists(token) if pl.get("path")}
        admins = {u.get("id") for u in
                  _req("GET", "/api/user?_start=0&_end=200", token=token)
                  if u.get("isAdmin")}
    except Exception:
        return None
    return owners, admins


def get_playlist(token: str, playlist_id: str) -> dict:
    return _req("GET", f"/api/playlist/{playlist_id}", token=token)


def update_playlist(token: str, playlist_id: str, fields: dict) -> dict:
    """Sends only the fields that change.

    Navidrome treats the fields present in the body as the ones to update, so
    a partial body leaves everything else alone - sending the whole record
    would also rewrite fields nobody touched.
    """
    return _req("PUT", f"/api/playlist/{playlist_id}", token=token, data=fields)


def delete_playlist(token: str, playlist_id: str):
    return _req("DELETE", f"/api/playlist/{playlist_id}", token=token)


def playlist_cover(playlist_id: str, size: int = 160) -> tuple[bytes, str]:
    """A playlist's cover through the Subsonic API.

    The native API has no cover endpoint of its own; the web UI uses this one
    too. Token auth keeps the password itself off the wire.
    """
    salt = secrets.token_hex(6)
    query = urllib.parse.urlencode({
        "u": cfg.navidrome.username,
        "t": hashlib.md5((cfg.navidrome.password + salt).encode()).hexdigest(),
        "s": salt, "v": "1.16.1", "c": "nightshift",
        "id": f"pl-{playlist_id}", "size": str(int(size)),
    })
    url = cfg.navidrome.url.rstrip("/") + "/rest/getCoverArt?" + query
    with urllib.request.urlopen(url, timeout=15) as r:
        return r.read(), r.headers.get("Content-Type", "image/jpeg")


def set_public(token: str, playlist_id: str, public: bool = True):
    return _req("PUT", f"/api/playlist/{playlist_id}",
                token=token, data={"public": public})


def set_owner(token: str, playlist_id: str, owner_id: str):
    return _req("PUT", f"/api/playlist/{playlist_id}",
                token=token, data={"ownerId": owner_id, "public": False})


def set_comment(name: str, comment: str, path: str | None = None) -> tuple[bool, str]:
    """Gives an imported playlist a real description.

    Navidrome writes "Auto-imported from '<file>'" into every playlist it
    picks up from an m3u8 and keeps whatever comment the playlist has on
    later imports, so this is set after each import. Waits for the import
    like apply_playlist_settings.
    """
    if not enabled() or not comment:
        return True, "skipped"
    try:
        token = login()
    except Exception as e:
        return False, f"Navidrome login failed: {e}"
    pl = None
    for _ in range(int(cfg.navidrome.import_retries)):
        try:
            pl = _locate(token, name, path)
        except Exception:
            pl = None
        if pl:
            break
        time.sleep(int(cfg.navidrome.import_retry_delay))
    if not pl:
        return False, f"Playlist '{name}' not found in Navidrome"
    try:
        _req("PUT", f"/api/playlist/{pl['id']}", token=token, data={"comment": comment})
    except Exception as e:
        return False, f"Could not set the description of '{name}': {e}"
    return True, f"Playlist '{name}': description set"


def set_visibility(name: str, public: bool,
                   path: str | None = None) -> tuple[bool, str]:
    """Apply a visibility change to an already-imported playlist.

    Used by the sync page editor. Unlike apply_playlist_settings this does
    not wait for an import — the playlist is expected to exist already, so
    a single lookup is enough.
    """
    if not enabled():
        return True, "Navidrome integration disabled - skipped"
    try:
        token = login()
    except Exception as e:
        return False, f"Navidrome login failed: {e}"
    try:
        pl = _locate(token, name, path)
    except Exception as e:
        return False, f"Navidrome request failed: {e}"
    if not pl:
        return False, f"Playlist '{name}' not found in Navidrome"
    try:
        set_public(token, pl["id"], public)
    except Exception as e:
        return False, f"Could not update playlist '{name}': {e}"
    return True, (f"Playlist '{name}' set to public in Navidrome" if public
                  else f"Playlist '{name}' set to private in Navidrome")


def set_cover(name: str, draw, path: str | None = None, ours: dict | None = None,
              design: int | None = None, replace: bool = False) -> tuple[bool, str, dict | None]:
    """Gives an imported playlist a picture of its own.

    Waits for the import like set_comment. `draw` is called with the name the
    playlist has in Navidrome and returns the JPEG - Navidrome keeps a
    playlist's name across imports, so it can differ from the title the file
    carries now, and the picture has to say what the list says.

    A picture somebody uploaded is theirs and stays, unless `replace` says
    its owner wants ours instead. `ours` is what this returned last time -
    {"image", "hash", "name", "design"}: Navidrome's file name for the
    picture, its hash of the picture, the name drawn on it and the drawing's
    version. Only a playlist without a picture, or still carrying that one,
    gets a new one, and that only when the name on it is no longer the
    playlist's or the drawing has changed (`design`). The file name alone
    would not do: Navidrome builds it from the playlist's id and name, so a
    picture uploaded in place of ours is called the same.

    The third value is the new `ours`, None when the playlist has a picture
    of somebody's own or nothing could be done.
    """
    if not enabled():
        return True, "skipped", None
    try:
        token = login()
    except Exception as e:
        return False, f"Navidrome login failed: {e}", None
    pl = None
    for _ in range(int(cfg.navidrome.import_retries)):
        try:
            pl = _locate(token, name, path)
        except Exception:
            pl = None
        if pl:
            break
        time.sleep(int(cfg.navidrome.import_retry_delay))
    if not pl:
        return False, f"Playlist '{name}' not found in Navidrome", None
    ours = ours or {}
    have = pl.get("uploadedImage") or ""
    before = pl.get("imageHash") or ""
    shown = pl.get("name") or name
    mine = bool(have) and have == ours.get("image") and \
        (not ours.get("hash") or not before or before == ours.get("hash"))
    if have and not mine and not replace:
        return True, f"Playlist '{name}' has a picture of its own - kept", None
    if mine and ours.get("name") == shown and ours.get("design") == design:
        return True, f"Playlist '{name}': picture unchanged", \
            {"image": have, "hash": ours.get("hash") or before or None, "name": shown, "design": design}
    try:
        image = draw(shown)
    except Exception as e:
        return False, f"Could not draw the picture of '{name}': {e}", None
    boundary = "nightshift-" + secrets.token_hex(12)
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; "
            f"filename=\"cover.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n").encode() \
        + image + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        cfg.navidrome.url.rstrip("/") + f"/api/playlist/{pl['id']}/image", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "x-nd-authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
        # Navidrome measures the picture a moment after taking it.
        now = {}
        for _ in range(8):
            now = get_playlist(token, pl["id"])
            if now.get("imageWidth") and (now.get("imageHash") or "") != before:
                break
            time.sleep(1)
    except Exception as e:
        return False, f"Could not set the picture of '{name}': {e}", None
    stored = now.get("uploadedImage") or ""
    if not stored:
        return False, f"Navidrome did not keep the picture of '{name}'", None
    return True, f"Playlist '{name}': picture set", \
        {"image": stored, "hash": now.get("imageHash") or None, "name": shown, "design": design}


def rename_playlist(name: str, new_name: str,
                    path: str | None = None) -> tuple[bool, str]:
    """Renames an imported playlist so the change shows at once.

    The m3u8 carries the name for good; this only saves everyone the wait for
    the next scan.
    """
    if not enabled():
        return True, "Navidrome integration disabled - skipped"
    try:
        token = login()
        pl = _locate(token, name, path)
    except Exception as e:
        return False, f"Navidrome request failed: {e}"
    if not pl:
        return False, f"Playlist '{name}' not found in Navidrome"
    try:
        _req("PUT", f"/api/playlist/{pl['id']}", token=token, data={"name": new_name})
    except Exception as e:
        return False, f"Could not rename playlist '{name}': {e}"
    return True, f"Playlist renamed to '{new_name}' in Navidrome"


def apply_playlist_settings(name: str, owner_id: str | None = None,
                            path: str | None = None) -> tuple[bool, str]:
    """Waits for the playlist import, then sets it public or assigns an owner.

    `path` is the playlist file just written; it identifies the playlist even
    when another account holds one of the same name. No-op with a success
    message when the integration is disabled.
    """
    if not enabled():
        return True, "Navidrome integration disabled - skipped"

    try:
        token = login()
    except Exception as e:
        return False, f"Navidrome login failed: {e}"

    pl = None
    for _ in range(int(cfg.navidrome.import_retries)):
        try:
            pl = _locate(token, name, path)
        except Exception:
            pl = None
        if pl:
            break
        time.sleep(int(cfg.navidrome.import_retry_delay))

    if not pl:
        return False, f"Playlist '{name}' not found in Navidrome"

    try:
        if owner_id:
            set_owner(token, pl["id"], owner_id)
            return True, f"Playlist '{name}': owner assigned"
        if cfg.navidrome.default_public:
            set_public(token, pl["id"], True)
            return True, f"Playlist '{name}' set to public"
        return True, f"Playlist '{name}' imported (private, default)"
    except Exception as e:
        return False, f"Could not update playlist '{name}': {e}"
