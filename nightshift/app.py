"""Nightshift – Flask app: auth, routes, job streaming, config API.

Flow: no users.json  → /setup (wizard creates admin + config)
      not signed in  → /login
      signed in      → app; /settings and config/user APIs are admin-only
"""
from __future__ import annotations

import json
import os
import time
import queue
import socket
from pathlib import Path

from flask import (Flask, Response, jsonify, redirect, render_template,
                   request, session)

from . import (__version__, aigenre, auth, beetsconf, cookies, discover, discover_text,
               navidrome, nightly, notify, outcomes, scheduler, syncreg)
from .config import DEFAULTS, cfg
from .downloader import run_ytdlp_download
from .jobs import enqueue, jobs, new_job, queue_status, start_thread
from .logs import (LiveLog, download_log_path, nightly_log_path,
                   remove_download_log)
from .search import bp as search_bp
from .spotify import _ensure_playlist_directive, run_spotify_download

SUPPORTED_URL_DOMAINS = ("spotify.com", "soundcloud.com", "youtube.com", "youtu.be")


def create_app() -> Flask:
    app = Flask(__name__, template_folder="../templates",
                static_folder="../static")
    app.secret_key = auth.session_secret()
    app.register_blueprint(search_bp)

    # ------------------------------------------------------------------
    # Access gate: setup wizard → login → app
    # ------------------------------------------------------------------
    OPEN_PATHS = ("/static/", "/health", "/api/version")
    SETUP_PATHS = ("/setup", "/api/setup")
    LOGIN_PATHS = ("/login", "/api/login")

    @app.before_request
    def _gate():
        path = request.path
        if path.startswith(OPEN_PATHS):
            return None
        configured = cfg.exists and auth.has_users()
        if not configured:
            if path.startswith(SETUP_PATHS):
                return None
            return redirect("/setup")
        if path.startswith(SETUP_PATHS):
            return redirect("/")  # setup is locked once completed
        if not auth.current_user():
            if path.startswith(LOGIN_PATHS):
                return None
            if path.startswith("/api/") or request.method != "GET":
                return jsonify({"error": "Not signed in"}), 401
            return redirect("/login")
        return None

    # ------------------------------------------------------------------
    # Health / Setup / Login
    # ------------------------------------------------------------------
    @app.route("/health")
    def health():
        return jsonify({"status": "ok",
                        "configured": cfg.exists and auth.has_users(),
                        "version": __version__})

    @app.route("/api/version")
    def api_version():
        """Open on purpose: clients check what they are talking to before they
        have a session, so they can warn about a server too old for them."""
        return jsonify({"name": "Nightshift", "version": __version__})

    @app.route("/setup")
    def setup():
        return render_template("setup.html",
                               docker=os.path.exists("/.dockerenv"))

    def _validate_music_root(updates: dict):
        """Reject library paths that do not exist in this environment.

        The most common Docker mistake is typing the HOST path here; the
        container only sees /music (wherever the volume points)."""
        root = (updates.get("library") or {}).get("music_root")
        if root is None:
            return None
        if os.path.isdir(root):
            return None
        msg = f"Music library path not found: {root}"
        if os.path.exists("/.dockerenv"):
            msg += (". In Docker, keep /music and point the volume in "
                    "docker-compose.yml at your library instead")
        return jsonify({"error": msg}), 400

    @app.route("/api/setup", methods=["POST"])
    def api_setup():
        """Initial setup: admin account + base config in one step."""
        if cfg.exists and auth.has_users():
            return jsonify({"error": "Already set up"}), 403
        data = request.json or {}
        username = (data.get("username") or "").strip()
        password = data.get("password") or ""
        bad = _validate_music_root(data.get("config") or {})
        if bad:
            return bad
        ok, msg = auth.create_user(username, password, role="admin")
        if not ok:
            return jsonify({"error": msg}), 400
        cfg.save(data.get("config") or {})
        session["user"] = {"username": username, "role": "admin"}
        return jsonify({"ok": True})

    @app.route("/login")
    def login_page():
        if auth.current_user():
            return redirect("/")
        return render_template("login.html", navidrome_login=navidrome.login_enabled())

    @app.route("/api/login", methods=["POST"])
    def api_login():
        data = request.json or {}
        user = (auth.verify(data.get("username"), data.get("password"))
                or auth.verify_navidrome(data.get("username"), data.get("password")))
        if not user:
            return jsonify({"error": "Wrong username or password"}), 401
        session["user"] = user
        session.permanent = True
        return jsonify({"ok": True, "user": user})

    @app.route("/api/logout", methods=["POST"])
    def api_logout():
        session.pop("user", None)
        return jsonify({"ok": True})

    @app.route("/api/artist-listeners")
    @auth.login_required
    def api_artist_listeners():
        """Spotify's monthly listeners for a Navidrome artist (Musik app)."""
        from . import listeners
        artist_id = (request.args.get("id") or "").strip()
        name = (request.args.get("name") or "").strip()
        if not artist_id or not name:
            return jsonify({"error": "id and name are required"}), 400
        return jsonify(listeners.lookup(artist_id, name))

    @app.route("/api/me")
    @auth.login_required
    def api_me():
        return jsonify({"user": auth.current_user(),
                        "is_admin": auth.is_admin(),
                        "sync_enabled": syncreg.sync_enabled(),
                        "discover_allowed": auth.is_admin() or bool(
                            cfg.path("discover.allow_users", False)),
                        "navidrome_enabled": navidrome.enabled(),
                        "nightly_schedule": cfg.nightly.schedule,
                        "language": cfg.server.language,
                        "theme": cfg.server.theme})

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------
    @app.route("/")
    @auth.login_required
    def index():
        return render_template("index.html", hostname=socket.gethostname())

    @app.route("/settings")
    @auth.login_required
    def settings():
        if not auth.is_admin():
            return redirect("/")
        return render_template("settings.html")

    @app.route("/sync")
    @auth.login_required
    def sync_page():
        return render_template("sync.html")

    @app.route("/playlists")
    @auth.login_required
    def playlists_page():
        if not auth.is_admin():
            return redirect("/")
        return render_template("playlists.html")

    # ------------------------------------------------------------------
    # Downloads
    # ------------------------------------------------------------------
    @app.route("/download", methods=["POST"])
    @auth.login_required
    def download():
        data = request.json or {}
        url = (data.get("url") or "").strip()
        owner_id = data.get("owner_id") or None
        sync = bool(data.get("sync")) and syncreg.sync_enabled()

        if not url or not any(d in url for d in SUPPORTED_URL_DOMAINS):
            return jsonify({"error":
                            "Not a valid Spotify, SoundCloud or YouTube URL"}), 400

        job_id, _ = new_job()
        target = (run_spotify_download if "spotify.com" in url
                  else run_ytdlp_download)
        source = ("Spotify" if "spotify.com" in url
                  else "SoundCloud" if "soundcloud.com" in url else "YouTube")
        requested_by = auth.current_user()["username"]
        # "Öffentlich" im Owner-Dropdown (kein owner_id) → für alle sichtbar
        sync_public = owner_id is None

        def tracked(job_id_inner, *args):
            # Written down before and after, so the one who asked can learn
            # later how it ended (GET /api/requests, outcomes.py).
            outcomes.started(job_id_inner)
            outcome = None
            try:
                outcome = target(job_id_inner, *args)
            finally:
                outcomes.finished(job_id_inner, outcome)

        outcomes.queued(job_id, requested_by, url)
        position = enqueue(job_id, tracked, url, owner_id, sync,
                           requested_by, sync_public, label=source)
        return jsonify({"job_id": job_id, "position": position})

    @app.route("/api/requests")
    @auth.login_required
    def api_requests():
        """What this user asked for in the last two weeks and how it ended.

        state: queued, running, done or failed. A finished one carries
        arrived, total, missing_count, missing (names, at most fifty) and
        reason: not_found (no match on YouTube Music), refused (no audio
        was served), interrupted (Nightshift restarted meanwhile) or error.
        """
        user = auth.current_user()["username"]
        return jsonify({"requests": outcomes.of_user(user)})

    @app.route("/stream/<job_id>")
    @auth.login_required
    def stream(job_id):
        if job_id not in jobs:
            return "Job not found", 404

        def gen():
            q = jobs[job_id]
            while True:
                try:
                    event = q.get(timeout=300)
                    yield f"data: {json.dumps(event)}\n\n"
                    if event["type"] in ("done", "error"):
                        jobs.pop(job_id, None)
                        break
                except queue.Empty:
                    yield ": ping\n\n"

        return Response(gen(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache",
                                 "X-Accel-Buffering": "no"})

    # A live run writes. Fifteen minutes of silence in an unfinished log is
    # the same threshold the rebuild guard uses to decide a run is over.
    STALE_SECONDS = 15 * 60

    def _download_running(state: dict) -> bool:
        """Whether this user's download log describes a run that is still going.

        The end markers alone are not enough. A run that was killed - a
        container rebuild, a crash, an OOM - never gets its marker, and the
        interface then shows "running" forever and refuses to start anything
        new. That happened on 16.11.2026 and left the queue blocked.

        Two things know better. The queue itself is exact: every download goes
        through the one worker thread, so an empty queue means nothing is
        running anywhere - which is also the state after a restart, when the
        in-memory queue is empty but the log file still has no marker. And if
        the worker is busy with something else, the file's age decides.
        """
        if not state["log"] or state["finished"] or state["failed"]:
            return False
        status = queue_status()
        if not status["running"] and not status["pending"]:
            return False
        return (time.time() - state["mtime"]) < STALE_SECONDS

    @app.route("/download-log")
    @auth.login_required
    def download_log():
        # Everyone reads their own log: downloads run one at a time, but the
        # next person's run must not overwrite what this user sees.
        user = auth.current_user()["username"]
        state = LiveLog(download_log_path(user)).read_state()
        state["running"] = _download_running(state)
        return jsonify(state)

    # ------------------------------------------------------------------
    # Nightly
    # ------------------------------------------------------------------
    @app.route("/nightly", methods=["POST"])
    @auth.login_required
    def nightly_start():
        if nightly.is_running():
            return jsonify({"error": "Nightly sync is already running"}), 409
        job_id, q = new_job()

        def run(job_id_inner):
            qq = jobs[job_id_inner]

            def emit_line(line):
                qq.put({"type": "log", "line": line})

            ok = nightly.run_nightly(emit_fn=emit_line)
            if ok:
                qq.put({"type": "done",
                        "message": "Nightly sync completed!",
                        "progress": 100, "total_tracks": 0})
            else:
                qq.put({"type": "error", "message": "Nightly sync failed"})

        position = enqueue(job_id, run, label="Nightly")
        return jsonify({"job_id": job_id, "position": position})

    @app.route("/api/queue")
    @auth.login_required
    def api_queue():
        return jsonify(queue_status())

    @app.route("/nightly-status")
    @auth.login_required
    def nightly_status():
        return jsonify({"running": nightly.is_running()})

    @app.route("/nightly-log")
    @auth.login_required
    def nightly_log():
        state = LiveLog(nightly_log_path()).read_state()
        state["running"] = nightly.is_running()
        return jsonify(state)

    # ------------------------------------------------------------------
    # Navidrome + sync registry
    # ------------------------------------------------------------------
    @app.route("/nd-users")
    @auth.login_required
    def nd_users():
        if not navidrome.enabled():
            return jsonify({"users": [], "enabled": False})
        try:
            token = navidrome.login()
            users = navidrome.list_users(token)
            # Which of them is the person asking: the owner field starts on
            # their own account instead of on "choose ...". Urs once picked
            # "public" by hand and his playlist ended up owned by the admin.
            me = (auth.current_user() or {}).get("username", "").strip().lower()
            default = next((u["id"] for u in users
                            if (u.get("userName") or "").strip().lower() == me),
                           None)
            return jsonify({"users": users, "enabled": True,
                            "default_owner": default})
        except Exception as e:
            return jsonify({"users": [], "enabled": True, "error": str(e)})

    @app.route("/api/sync-playlists", methods=["GET"])
    @auth.login_required
    def sync_playlists():
        user = auth.current_user()
        return jsonify({"entries": syncreg.visible_items_for(
                            user["username"], auth.is_admin()),
                        "enabled": syncreg.sync_enabled()})

    @app.route("/api/sync-playlists", methods=["PATCH"])
    @auth.login_required
    def sync_playlist_meta():
        data = request.json or {}
        url = (data.get("url") or "").strip()
        filename = (data.get("file") or "").strip()
        new_name = (data.get("name") or "").strip()
        # Owner and visibility decide who may see a playlist, so they stay with
        # the admin. The name is the owner's own business - a synced playlist
        # cannot be renamed in Navidrome, because the nightly writes the name
        # back from here, so this page is the only place it can happen.
        rights = "owner" in data or "public" in data
        if not auth.is_admin():
            if rights or not new_name:
                return jsonify({"error": "Administrators only"}), 403
            if syncreg.owner_of(url, filename) != auth.current_user()["username"]:
                return jsonify({"error": "Administrators only"}), 403

        old_name = syncreg.display_name_of(url, filename) or ""
        path = syncreg.file_path_of(url, filename)
        nd_ok, nd_msg = (True, "")

        if new_name and new_name != old_name:
            if not syncreg.set_display_name(url, filename, new_name):
                return jsonify({"error": "Entry not found"}), 404
            # The m3u8 carries the name for good; Navidrome is told directly so
            # nobody has to wait for the next scan.
            if path:
                _ensure_playlist_directive(path, new_name, replace=True)
            nd_ok, nd_msg = navidrome.rename_playlist(old_name, new_name, path)
            old_name = new_name

        if rights:
            public = bool(data.get("public", True))
            if not syncreg.set_meta(url, filename,
                                    (data.get("owner") or "").strip() or None,
                                    public):
                return jsonify({"error": "Entry not found"}), 404
            # Mirror the visibility change to Navidrome, otherwise "public"
            # would only affect who sees the playlist inside Nightshift. Owner
            # changes stay local on purpose — reassigning an existing playlist
            # to another Navidrome user is not reliable through the internal API.
            if old_name:
                nd_ok, nd_msg = navidrome.set_visibility(old_name, public, path)

        return jsonify({"ok": True, "navidrome_ok": nd_ok,
                        "navidrome": nd_msg})

    @app.route("/api/sync-playlists", methods=["DELETE"])
    @auth.login_required
    def sync_playlist_remove():
        data = request.json or {}
        url = (data.get("url") or "").strip()
        filename = (data.get("file") or "").strip()
        if not auth.is_admin():
            owner = syncreg.owner_of(url, filename)
            if owner != auth.current_user()["username"]:
                return jsonify({"error": "Administrators only"}), 403
        removed = syncreg.remove_item(url, filename)
        return jsonify({"removed": removed})

    # ------------------------------------------------------------------
    # Playlist management (admin only): every playlist in Navidrome
    # ------------------------------------------------------------------
    # Navidrome's own web UI holds an edit back for a few seconds so it can
    # be undone, and on iOS it often never sends it at all. This page talks to
    # the same API, but every change goes out the moment it is made.

    def _sync_item_for(path: str | None) -> dict | None:
        """The Nightshift sync entry behind a playlist file, if there is one."""
        if not path:
            return None
        for item in syncreg.all_sync_items():
            if syncreg.file_path_of(item.get("url") or "",
                                    item.get("file") or "") == path:
                return item
        return None

    def _playlist_row(pl: dict, synced_paths: set[str]) -> dict:
        return {
            "id": pl.get("id"),
            "name": pl.get("name") or "",
            "comment": pl.get("comment") or "",
            "ownerId": pl.get("ownerId") or "",
            "ownerName": pl.get("ownerName") or "",
            "public": bool(pl.get("public")),
            "autoImport": bool(pl.get("sync")),
            "file": os.path.basename(pl.get("path") or ""),
            "smart": bool(pl.get("rules")),
            "nightshift": (pl.get("path") or "") in synced_paths,
            "songCount": pl.get("songCount") or 0,
            "duration": pl.get("duration") or 0,
            "updatedAt": pl.get("updatedAt") or "",
        }

    def _synced_paths() -> set[str]:
        paths = set()
        for item in syncreg.all_sync_items():
            path = syncreg.file_path_of(item.get("url") or "",
                                        item.get("file") or "")
            if path:
                paths.add(path)
        return paths

    @app.route("/api/nd-playlists", methods=["GET"])
    @auth.admin_required
    def nd_playlists():
        if not navidrome.enabled():
            return jsonify({"error": "Navidrome integration is not configured"}), 400
        try:
            token = navidrome.login()
            playlists = navidrome.list_playlists(token)
            users = navidrome.list_users(token)
        except Exception as e:
            return jsonify({"error": f"Navidrome request failed: {e}"}), 502
        synced = _synced_paths()
        rows = [_playlist_row(pl, synced) for pl in playlists]
        rows.sort(key=lambda r: r["name"].casefold())
        return jsonify({"playlists": rows,
                        "users": [{"id": u["id"], "userName": u["userName"]}
                                  for u in users]})

    @app.route("/api/nd-playlists/<pid>", methods=["PATCH"])
    @auth.admin_required
    def nd_playlist_update(pid):
        data = request.json or {}
        try:
            token = navidrome.login()
            pl = navidrome.get_playlist(token, pid)
        except Exception as e:
            return jsonify({"error": f"Navidrome request failed: {e}"}), 502

        fields = {}
        if "name" in data:
            name = (data.get("name") or "").strip()
            if not name:
                return jsonify({"error": "The name must not be empty"}), 400
            if name != pl.get("name"):
                fields["name"] = name
        if "comment" in data:
            comment = (data.get("comment") or "").strip()
            if comment != (pl.get("comment") or ""):
                fields["comment"] = comment
        owner_name = None
        if "ownerId" in data and data.get("ownerId") != pl.get("ownerId"):
            users = {u["id"]: u["userName"] for u in navidrome.list_users(token)}
            if data.get("ownerId") not in users:
                return jsonify({"error": "Unknown owner"}), 400
            fields["ownerId"] = data["ownerId"]
            owner_name = users[data["ownerId"]]
        if "public" in data and bool(data["public"]) != bool(pl.get("public")):
            fields["public"] = bool(data["public"])

        if fields:
            try:
                navidrome.update_playlist(token, pid, fields)
                pl = navidrome.get_playlist(token, pid)
            except Exception as e:
                return jsonify({"error": f"Navidrome refused the change: {e}"}), 502

            # A playlist Nightshift keeps in sync has a second home in the
            # sync registry. The nightly writes the name back from there, so
            # a rename made only in Navidrome would not last.
            item = _sync_item_for(pl.get("path"))
            if item:
                url, filename = item.get("url") or "", item.get("file") or ""
                if "name" in fields:
                    syncreg.set_display_name(url, filename, fields["name"])
                    _ensure_playlist_directive(pl["path"], fields["name"],
                                               replace=True)
                if "ownerId" in fields or "public" in fields:
                    owner = item.get("owner")
                    if owner_name:
                        # The registry speaks Nightshift accounts; someone
                        # without one keeps their Navidrome name.
                        owner = next((u["username"] for u in auth.list_users()
                                      if u["username"].lower() == owner_name.lower()),
                                     owner_name)
                    syncreg.set_meta(url, filename, owner, bool(pl.get("public")))

        return jsonify({"ok": True, "changed": sorted(fields),
                        "playlist": _playlist_row(pl, _synced_paths())})

    @app.route("/api/nd-playlists/<pid>", methods=["DELETE"])
    @auth.admin_required
    def nd_playlist_delete(pid):
        data = request.json or {}
        try:
            token = navidrome.login()
            pl = navidrome.get_playlist(token, pid)
        except Exception as e:
            return jsonify({"error": f"Navidrome request failed: {e}"}), 502
        path = pl.get("path") or ""
        if _sync_item_for(path):
            return jsonify({"error": "Nightshift keeps this playlist in sync. "
                                     "Remove it on the Sync page first, otherwise "
                                     "the nightly run creates it again."}), 409
        try:
            navidrome.delete_playlist(token, pid)
        except Exception as e:
            return jsonify({"error": f"Navidrome refused to delete: {e}"}), 502

        # As long as the file is there, the next scan imports it again. It is
        # moved aside rather than deleted, into a folder Navidrome skips.
        moved = None
        root = cfg.library.music_root.rstrip("/")
        if data.get("removeFile") and path.startswith(root + "/") and os.path.isfile(path):
            bin_dir = Path(root) / ".geloeschte-playlists"
            bin_dir.mkdir(exist_ok=True)
            (bin_dir / ".ndignore").touch()
            target = bin_dir / f"{time.strftime('%Y%m%d-%H%M%S')} {os.path.basename(path)}"
            try:
                os.replace(path, target)
                moved = str(target)
            except OSError as e:
                return jsonify({"ok": True, "moved": None,
                                "error": f"Deleted in Navidrome, but the file "
                                         f"could not be moved: {e}"}), 200
        return jsonify({"ok": True, "moved": moved})

    @app.route("/api/nd-playlists/<pid>/cover")
    @auth.admin_required
    def nd_playlist_cover(pid):
        try:
            data, ctype = navidrome.playlist_cover(pid, size=160)
        except Exception:
            return Response(status=404)
        resp = Response(data, mimetype=ctype)
        # The URL carries the playlist's updatedAt, so a changed cover
        # arrives under a new address.
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp

    # ------------------------------------------------------------------
    # User management (admin only)
    # ------------------------------------------------------------------
    @app.route("/api/users", methods=["GET"])
    @auth.admin_required
    def users_list():
        users = auth.list_users()
        try:
            accounts = discover.nd_users()
        except Exception:
            accounts = []
        for u in users:
            if accounts:
                u["navidrome_effective"] = discover.nd_account(u["username"])
        return jsonify({"users": users, "navidrome_accounts": accounts})

    @app.route("/api/users/navidrome", methods=["POST"])
    @auth.admin_required
    def users_navidrome():
        data = request.json or {}
        ok, msg = auth.set_navidrome_user(data.get("username") or "",
                                          (data.get("navidrome_user") or "").strip())
        return (jsonify({"ok": True}) if ok
                else (jsonify({"error": msg}), 400))

    @app.route("/api/users", methods=["POST"])
    @auth.admin_required
    def users_create():
        data = request.json or {}
        ok, msg = auth.create_user(data.get("username"),
                                   data.get("password"),
                                   data.get("role", "user"))
        return (jsonify({"ok": True}) if ok
                else (jsonify({"error": msg}), 400))

    @app.route("/api/users", methods=["DELETE"])
    @auth.admin_required
    def users_delete():
        data = request.json or {}
        username = data.get("username") or ""
        ok, msg = auth.delete_user(username)
        if ok:
            remove_download_log(username)
        return (jsonify({"ok": True}) if ok
                else (jsonify({"error": msg}), 400))

    @app.route("/api/users/password", methods=["POST"])
    @auth.login_required
    def users_password():
        """Change own password; admins may change anyone's."""
        data = request.json or {}
        target = (data.get("username") or "").strip()
        me = auth.current_user()["username"]
        if target and target.lower() != me.lower() and not auth.is_admin():
            return jsonify({"error": "Administrators only"}), 403
        ok, msg = auth.change_password(target or me, data.get("password") or "")
        return (jsonify({"ok": True}) if ok
                else (jsonify({"error": msg}), 400))

    # ------------------------------------------------------------------
    # Config API (admin only)
    # ------------------------------------------------------------------
    SECRET_KEYS = {("navidrome", "password"), ("notifications", "ntfy_token"),
                   ("ai", "api_key")}

    @app.route("/api/config", methods=["GET"])
    @auth.admin_required
    def config_get():
        data = {}
        for section, values in cfg._data.items():
            data[section] = {}
            for key, val in values.items():
                if (section, key) in SECRET_KEYS and val:
                    data[section][key] = "__SET__"  # never ship secrets to the client
                else:
                    data[section][key] = val
        data["_env"] = {"docker": os.path.exists("/.dockerenv")}
        return jsonify(data)

    # Cookie files are the one piece of configuration nobody can type: they are
    # exported from a browser and have to land in the right place, with the
    # right name and readable by the user the container runs as. Uploading them
    # here saves a trip through the file system.
    COOKIE_TARGETS = {
        "youtube": ("downloads", "youtube_cookie_file", "yt-cookies.txt",
                    "youtube.com"),
        "soundcloud": ("downloads", "soundcloud_cookie_file", "sc-cookies.txt",
                       "soundcloud.com"),
    }

    @app.route("/api/cookies/status")
    @auth.login_required
    def cookies_status():
        """How long the cookie files are still good for.

        Everyone may ask: a warning about expiring cookies is of no use if
        only an admin ever sees it, and the answer holds no secrets - a path,
        a date and a count.
        """
        return jsonify({"cookies": cookies.all_status()})

    @app.route("/api/cookies/<kind>", methods=["POST"])
    @auth.admin_required
    def cookies_upload(kind):
        target = COOKIE_TARGETS.get(kind)
        if target is None:
            return jsonify({"error": f"Unknown cookie type: {kind}"}), 400
        section, key, filename, erwartet = target

        upload = request.files.get("file")
        if upload is None or not upload.filename:
            return jsonify({"error": "No file received"}), 400

        raw = upload.read(2 * 1024 * 1024)          # a cookie file is a few KB
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return jsonify({"error": "Not a text file"}), 400

        lines = [l for l in text.splitlines() if l.strip() and not l.startswith("#")]
        # Netscape format: seven tab-separated fields per line. Checking this
        # here turns "downloads still fail" into "wrong file, try again".
        if not lines or not all(len(l.split("\t")) == 7 for l in lines):
            return jsonify({"error": "Not a Netscape cookie file"}), 400

        directory = Path(cfg.path(f"{section}.{key}") or "").parent
        if not directory or str(directory) in (".", "/"):
            directory = Path("/config/cookies")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / filename

        if path.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            path.replace(path.with_name(f"{filename}.{stamp}.bak"))

        path.write_text(text, encoding="utf-8")
        path.chmod(0o644)
        # Same owner as everything else under /config, so the download tools
        # can read it whichever user the container was told to run as.
        try:
            reference = path.parent.stat()
            os.chown(path, reference.st_uid, reference.st_gid)
        except OSError:
            pass

        if cfg.path(f"{section}.{key}") != str(path):
            cfg.save({section: {key: str(path)}})

        # Check the new file straight away. Signing in is not the whole
        # question: a file can sign in perfectly and still be refused the
        # audio, and the user is standing right here waiting to hear it.
        checked = cookies.refresh(kind).get(kind, {})
        signed_in = checked.get("signed_in")
        media_ok = checked.get("media_ok")

        hosts = sorted({l.split("\t")[0].lstrip(".") for l in lines})
        # Saved either way - the file is valid, it just may be the wrong one.
        # Exporting the cookies of the site one happens to have open is the
        # easiest mistake to make here, and the hardest to notice later.
        passt = any(erwartet in host for host in hosts)
        return jsonify({"ok": True, "path": str(path), "cookies": len(lines),
                        "hosts": hosts[:4], "signed_in": signed_in,
                        "media_ok": media_ok,
                        "warning": None if passt else erwartet})

    @app.route("/api/config/reset", methods=["POST"])
    @auth.admin_required
    def config_reset():
        """Reset all settings to the built-in defaults."""
        import copy
        cfg.save(copy.deepcopy(DEFAULTS))
        try:
            scheduler.reschedule()
        except Exception:
            pass
        return jsonify({"ok": True})

    @app.route("/api/config", methods=["POST"])
    @auth.admin_required
    def config_post():
        updates = request.json or {}
        # never persist client-side metadata sections
        updates = {k: v for k, v in updates.items() if not k.startswith("_")}
        bad = _validate_music_root(updates)
        if bad:
            return bad
        for section, key in SECRET_KEYS:
            if updates.get(section, {}).get(key) == "__SET__":
                del updates[section][key]
        cfg.save(updates)
        try:
            scheduler.reschedule()
        except Exception:
            pass
        return jsonify({"ok": True})

    # ------------------------------------------------------------------
    # Discover: grow the library, AI playlists
    # ------------------------------------------------------------------
    class DiscoverDenied(Exception):
        def __init__(self, code: str, message: str, status: int):
            super().__init__(message)
            self.code, self.status = code, status

    @app.errorhandler(DiscoverDenied)
    def _discover_denied(e):
        return jsonify({"error": str(e), "code": e.code}), e.status

    def _discover_user() -> str:
        """Whose profile: the Navidrome account behind one's own login; an
        admin may pick any. Users only get in when an admin allowed it."""
        me = auth.current_user()["username"]
        if not auth.is_admin() and not cfg.path("discover.allow_users", False):
            raise DiscoverDenied("disabled", "Discover is turned off for users", 403)
        if auth.is_admin():
            asked = request.args.get("user")
            if not asked and request.method != "GET":
                asked = (request.get_json(silent=True) or {}).get("user")
            if asked:
                return asked
        account = discover.nd_account(me)
        if not account:
            raise DiscoverDenied("no_account", "No Navidrome account is set for this login", 409)
        return account

    def _need_db() -> None:
        # Without Navidrome's database there is no listening profile; say how
        # to set it up instead of a page of sqlite errors.
        if not discover.db_ready():
            raise DiscoverDenied("no_db", "Navidrome's database is not readable", 503)

    def _max_songs() -> int:
        if auth.is_admin():
            return 5000
        return max(1, min(int(cfg.path("discover.max_songs_user", 500) or 500), 5000))

    def _discover_ready(kind: str | None = None):
        if kind in discover.NO_AI_KINDS:
            return None
        if not aigenre.available():
            return jsonify({"error": "Claude is not set up (AI on and an API key in the settings)", "code": "noai"}), 400
        return None

    # The listening profile is cached per user and handed to the page with
    # the HTML, so the page opens complete instead of filling in (and jumping)
    # a moment later. A copy older than PROFILE_TTL is still served at once and
    # refreshed in the background for the next visit.
    PROFILE_TTL = 600
    profile_cache: dict[str, tuple[float, dict]] = {}
    profile_busy: set[str] = set()

    def _compute_profile(user: str) -> dict:
        songs = discover.library(user)
        data = {
            "user": user,
            "profile": discover.profile(songs),
            "songs": len(songs),
            "untagged": sum(1 for s in songs.values() if not s["genres"]),
        }
        profile_cache[user.lower()] = (time.time(), data)
        return data

    def _refresh_profile(user: str) -> None:
        try:
            _compute_profile(user)
        except Exception:
            pass
        finally:
            profile_busy.discard(user.lower())

    def _profile_payload(user: str) -> dict:
        hit = profile_cache.get(user.lower())
        if hit is None:
            data = _compute_profile(user)
        else:
            data = hit[1]
            if time.time() - hit[0] > PROFILE_TTL and user.lower() not in profile_busy:
                profile_busy.add(user.lower())
                start_thread(_refresh_profile, user)
        return {
            **data,
            "users": discover.nd_users() if auth.is_admin() else [user],
            "max_songs": _max_songs(),
            "ai": aigenre.available(),
            "usage_month": round(discover.usage_this_month(), 2),
            "families": [f for f, _ in discover.FAMILIES],
            "rules": discover.get_rules(user),
            "admin": auth.is_admin(),
        }

    def _warm_profiles() -> None:
        # Right after a (re)start the first visit would otherwise wait for
        # the database read - several seconds while downloads keep the disk
        # busy. Kept up every PROFILE_TTL after that: a profile is then always
        # fresh, and the database pages stay in memory instead of being read
        # back from disk (or swap) by the first visit of the morning.
        while True:
            try:
                for u in discover.nd_users():
                    _refresh_profile(u)
            except Exception:
                pass
            time.sleep(PROFILE_TTL)

    if cfg.exists:
        start_thread(_warm_profiles)

    @app.route("/discover")
    @auth.login_required
    def discover_page():
        try:
            _need_db()
            initial = _profile_payload(_discover_user())
        except DiscoverDenied as e:
            initial = {"error": str(e), "code": e.code}
        except Exception:
            initial = None  # the page asks again and shows the error
        return render_template("discover.html", initial_profile=initial)

    @app.route("/api/discover/profile")
    @auth.login_required
    def discover_profile():
        try:
            _need_db()
            return jsonify(_profile_payload(_discover_user()))
        except DiscoverDenied:
            raise
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    # Every Navidrome account has its own search, so several people can look
    # for songs at once; only the downloads queue up. The search queues what
    # it finds by itself. Drop and confirm stay for previews saved by 2.0.0.
    @app.route("/api/discover/expand", methods=["GET"])
    @auth.login_required
    def discover_expand_state():
        return jsonify(discover.expand_state(_discover_user()))

    @app.route("/api/discover/expand", methods=["POST"])
    @auth.login_required
    def discover_expand_start():
        if (err := _discover_ready()):
            return err
        data = request.get_json(silent=True) or {}
        count = max(1, min(int(data.get("count") or 0), _max_songs()))
        fams = data.get("families") or None
        if not discover.start_expand(_discover_user(), count, fams,
                                     requested_by=auth.current_user()["username"]):
            return jsonify({"error": "A search is already running", "code": "search_running"}), 409
        return jsonify({"ok": True})

    @app.route("/api/discover/expand/drop", methods=["POST"])
    @auth.login_required
    def discover_expand_drop():
        discover.drop_pick(_discover_user(), int((request.json or {}).get("index", -1)))
        return jsonify({"ok": True})

    @app.route("/api/discover/expand/confirm", methods=["POST"])
    @auth.login_required
    def discover_expand_confirm():
        account = _discover_user()
        if discover.expand_state(account).get("running"):
            return jsonify({"error": "The search is still running", "code": "search_running"}), 400
        picks = discover.confirm(account)
        if not picks:
            return jsonify({"error": "Nothing to load", "code": "no_picks"}), 400
        run_id, position = discover.queue_run(
            picks, auth.current_user()["username"], account)
        return jsonify({"run_id": run_id, "position": position, "count": len(picks)})

    @app.route("/api/discover/rules", methods=["POST"])
    @auth.login_required
    def discover_rules():
        text = discover.set_rules(_discover_user(), (request.get_json(silent=True) or {}).get("rules"))
        return jsonify({"rules": text})

    @app.route("/api/discover/run")
    @auth.login_required
    def discover_run():
        me = None if auth.is_admin() else auth.current_user()["username"]
        return jsonify({"runs": discover.run_states(me)})

    @app.route("/api/discover/playlists", methods=["GET"])
    @auth.login_required
    def discover_playlists():
        user = None if (auth.is_admin() and request.args.get("all")) else _discover_user()
        return jsonify({"playlists": discover.list_playlists(user),
                        "kinds": list(discover.KINDS), "no_ai_kinds": list(discover.NO_AI_KINDS)})

    @app.route("/api/discover/playlists", methods=["POST"])
    @auth.login_required
    def discover_playlist_create():
        data = request.json or {}
        kind = data.get("kind")
        if (err := _discover_ready(kind)):
            return err
        if kind not in discover.KINDS:
            return jsonify({"error": "Unknown playlist kind", "code": "bad_kind"}), 400
        if kind == "genre" and not data.get("genre"):
            return jsonify({"error": "Choose a genre", "code": "no_genre"}), 400
        if kind == "prompt" and not (data.get("prompt") or "").strip():
            return jsonify({"error": "Describe the playlist", "code": "no_prompt"}), 400
        p = {"kind": kind, "user": _discover_user(),
             "genre": data.get("genre") or "",
             "prompt": (data.get("prompt") or "").strip()[:300],
             "title": (data.get("title") or "").strip()[:80],
             "size": max(10, min(int(data.get("size") or 50), 300)),
             "schedule": data.get("schedule") if data.get("schedule") in ("once", "weekly", "monthly") else "once",
             # Title and description land in Navidrome: in the page's language.
             "lang": discover_text.lang_of(data.get("lang"))}
        p = discover.save_playlist(p)
        job_id, _ = new_job()
        enqueue(job_id, discover.run_playlist, p["id"], label="Playlist")
        return jsonify({"playlist": p, "job_id": job_id})

    def _own_playlist(pid):
        p = next((x for x in discover.list_playlists() if x["id"] == pid), None)
        if not p or (not auth.is_admin()
                     and p["user"].lower() != _discover_user().lower()):
            return None
        return p

    @app.route("/api/discover/playlists/<pid>", methods=["PATCH"])
    @auth.login_required
    def discover_playlist_update(pid):
        p = _own_playlist(pid)
        if not p:
            return jsonify({"error": "Not found", "code": "not_found"}), 404
        data = request.json or {}
        if data.get("schedule") in ("once", "weekly", "monthly"):
            p["schedule"] = data["schedule"]
        if "size" in data:
            p["size"] = max(10, min(int(data["size"] or 50), 300))
        return jsonify({"playlist": discover.save_playlist(p)})

    @app.route("/api/discover/playlists/<pid>/run", methods=["POST"])
    @auth.login_required
    def discover_playlist_run(pid):
        p = _own_playlist(pid)
        if not p:
            return jsonify({"error": "Not found", "code": "not_found"}), 404
        if (err := _discover_ready(p["kind"])):
            return err
        job_id, _ = new_job()
        position = enqueue(job_id, discover.run_playlist, pid, label="Playlist")
        return jsonify({"job_id": job_id, "position": position})

    @app.route("/api/discover/playlists/<pid>", methods=["DELETE"])
    @auth.login_required
    def discover_playlist_delete(pid):
        if not _own_playlist(pid):
            return jsonify({"error": "Not found", "code": "not_found"}), 404
        discover.delete_playlist(pid)
        return jsonify({"ok": True})

    @app.route("/api/discover/job/<job_id>")
    @auth.login_required
    def discover_job(job_id):
        """Poll instead of SSE: drains what a queue task emitted so far."""
        q = jobs.get(job_id)
        if q is None:
            return jsonify({"events": [], "gone": True})
        events = []
        while True:
            try:
                events.append(q.get_nowait())
            except queue.Empty:
                break
        return jsonify({"events": events})


    return app


def main():
    app = create_app()
    if cfg.beets.enabled:
        beetsconf.ensure()
    if cfg.exists:
        scheduler.start()
    from waitress import serve
    print(f"Nightshift listening on http://{cfg.server.host}:{cfg.server.port}")
    serve(app, host=cfg.server.host, port=int(cfg.server.port),
          threads=16, channel_timeout=300)


if __name__ == "__main__":
    main()
