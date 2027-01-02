# Nightshift

**Your music library's night shift.** A self-hosted web UI that pulls music from
Spotify, SoundCloud and YouTube into your local library — tagged, organized,
playlist-ready, and kept up to date automatically every night.

Built to sit next to [Navidrome](https://www.navidrome.org/),
[Jellyfin](https://jellyfin.org/) or any other media server that reads a plain
folder of audio files.

**New in 2.0: [Discover](#discover).** Nightshift now reads what you actually
listen to in Navidrome and grows your library from it – hundreds of new songs
split by your genres, plus playlists that refresh themselves every week or
month. The picking is done by Claude; you bring the API key.

## Screenshots

![Download page — night shift](docs/screenshots/dunkel.png)

![Discover — listening profile, rules, library growth and AI playlists](docs/screenshots/discover.png)

![Settings — day shift](docs/screenshots/hell.png)

## Features

- **Discover (optional, with Claude)** – grow the library by any number of
  songs, split by the genres you actually listen to, and let Claude build
  playlists from your Navidrome listening history – a genre top, a mood in
  your own words, a monthly mix, weekly discoveries. See [Discover](#discover)
- **Three sources, one box** – paste a Spotify, SoundCloud or YouTube link;
  Nightshift picks the right pipeline (spotDL or yt-dlp) automatically
- **Sync playlists** – mark a playlist once and the built-in nightly job keeps
  it up to date, working through large playlists across multiple nights when
  rate limits bite. Owners can rename their own on the sync page, which is the
  only place a rename survives: a media server reads the name from the m3u8,
  and the nightly writes that file again
- **Search & download** – find tracks and albums via the iTunes catalog,
  preview them, download with one click
- **Playlist files included** – m3u8 files are written automatically so your
  media server picks playlists up instantly
- **Tagging built in** – optional [beets](https://beets.io/) integration
  imports and tags new files
- **Navidrome integration (optional)** – downloaded playlists can be made
  public or assigned to a specific Navidrome user, preselected to whoever is
  signed in, and no download overwrites a playlist that belongs to somebody
  else: Spotify hands every account its own "Daily Mix 3", so the second one
  is filed as `Daily Mix 3 (2)` and still shows up under its real title
- **Playlist manager (admins)** – one page lists every playlist in Navidrome,
  with cover, owner and visibility. Change the owner, make a playlist public,
  rename it, edit its comment or delete it; each change goes out the moment it
  is made. A rename or owner change on a sync playlist is stored in the sync
  entry as well, and deleting a file-based playlist moves its m3u8 into
  `.geloeschte-playlists/` so the next scan does not bring it back
- **A second search for what spotDL cannot match** – Spotify credits people
  YouTube Music leaves out (the channel that slowed a song down, a remixer),
  and spotDL then drops the right result over its artists. Nightshift looks
  again by title, length and one shared artist and loads what that finds;
  the nightly sync does the same for the gaps in synced playlists
- **The version with the guest** – many songs exist once by the main artist alone
  and once with a guest, equally long, and spotDL tends to take the more played
  one. Nightshift checks its choice against the guests Spotify names and takes
  the matching release instead, or the solo one if that is what was asked for
- **Refused downloads are tried again** – up to `downloads.max_attempts`
  times, by turns without and with the cookie file
- **Cookie watch** – Nightshift checks whether the YouTube and SoundCloud
  cookies it was given are still signed in, warns on the start page and can
  send a push, so a dead cookie file does not cost you a night
- **Multi-user** – admin and regular accounts; only admins see settings
- **Sign in with Navidrome** (optional) – people use their Navidrome name and
  password instead of a second one for Nightshift
- **Setup wizard** – first run walks you through admin account, library path
  and options; no config file editing required
- **Native apps for iOS and Android** – same server, same API, no extra setup
- **Day & night shift** – full light/dark theme, UI in seven languages

## Apps

Nightshift's web UI works fine on a phone, but there are native clients too.
Both talk to the same API as the browser does — nothing to enable on the server,
though **1.3 or newer** is worth having: from that release the download log is
kept per user, so two people no longer watch each other's runs.

| | |
|---|---|
| [**Nightshift for iOS**](https://github.com/Jannehy/nightshift-ios) | SwiftUI, iOS 16+. Installed through AltStore or SideStore — Apple does not allow this kind of app in the App Store |
| [**Nightshift for Android**](https://github.com/Jannehy/nightshift-android) | Jetpack Compose, Android 8+. Installed from the APK on its releases page |

Both give you the download box with its live log, the iTunes search with
previews, the sync playlists, the nightly job, and the full server settings —
in German and English. Discover is web-only for now; the playlists it builds
show up in every Navidrome app anyway.

## Quick start (Docker, recommended)

```yaml
# docker-compose.yml
services:
  nightshift:
    image: ghcr.io/jannehy/nightshift:latest   # or build: .
    container_name: nightshift
    ports:
      - "8765:8765"
    volumes:
      - ./config:/config          # config, cookies, sync registry, logs
      - /path/to/your/music:/music
      # optional, for Discover: Navidrome's data folder, read-only
      # - /path/to/navidrome/data:/navidrome:ro
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=Europe/Berlin          # nightly sync runs in this timezone
    restart: unless-stopped
```

```bash
docker compose up -d
```

Open `http://your-server:8765` and follow the setup wizard.

The image bundles everything the pipelines need: **ffmpeg**, **yt-dlp**,
**deno** (required for some YouTube downloads), **spotDL** and **beets** —
one consistent toolchain, no version drift between components.

`/music` is intentionally **not** chown'd recursively on start. Make sure the
host folder is writable for the `PUID`/`PGID` you set.

**Changing the library location:** inside the container the library always
lives at `/music`. To point Nightshift at a different folder, change the
volume mapping in `docker-compose.yml` (`/your/path:/music`) and restart —
not the path in the settings page, which refers to the container's own
filesystem.

## Bare-metal install

Nightshift is a normal Python application, so running it directly works too:

```bash
# System dependencies (Debian/Ubuntu)
sudo apt install ffmpeg python3-pip

# deno – needed for some YouTube downloads
curl -fsSL https://deno.land/install.sh | sh   # ensure it ends up in PATH

git clone https://github.com/Jannehy/nightshift.git
cd nightshift
pip install -r requirements.txt

# Point Nightshift at a config location and start
export NIGHTSHIFT_CONFIG=/etc/nightshift/config.yaml
python -m nightshift
```

The setup wizard runs on first launch, same as in Docker. Nightshift ships
with a production WSGI server (waitress) built in — no extra setup needed. For a permanent
installation, wrap the last two lines in a systemd service.

> **Note:** `deno` must be reachable in the PATH of the *process running
> Nightshift* (this matters for systemd services and cron-like setups — it is
> the single most common cause of YouTube downloads failing with
> "Requested format is not available"). yt-dlp uses it to solve YouTube's JS
> challenge.

> **yt-dlp is pinned to a nightly build** in `requirements.txt`. YouTube
> changes faster than the stable channel is released: with the stable version
> current at the time of writing, every download failed with HTTP 403 or
> "Requested format is not available". If downloads start failing that way
> again, raise the pin. The same goes when only the signed-in retry gets
> nothing: the cookie file may be fine and the build too old.
>
> ```bash
> pip index versions yt-dlp --pre | head -1
> ```

## Configuration

Everything lives in one file: `config.yaml` (in Docker: `/config/config.yaml`).
The setup wizard creates it; the admin settings page edits it. See
[`config/config.example.yaml`](config/config.example.yaml) for all options
with comments.

Every value can also be overridden by environment variable:
`NIGHTSHIFT_<SECTION>_<KEY>` — e.g. `NIGHTSHIFT_SERVER_PORT=9000`.

Highlights:

| Setting | What it does |
|---|---|
| `nightly.schedule` | Cron expression for the nightly sync (default `0 23 * * *`) |
| `nightly.sync_timeout_seconds` | Hard cap per playlist so one hanging sync can't block the night (default 900) |
| `sync.enabled` | Show or hide the sync-playlist option in the UI |
| `downloads.youtube_cookie_file` | Netscape-format cookies for age-restricted YouTube content |
| `downloads.signed_in_retry` | Retry refused tracks with the cookie file, by turns with the anonymous session (default on). Off: every attempt is anonymous – for the times YouTube serves a signed-in session nothing |
| `navidrome.*` | Optional Navidrome connection for playlist visibility/ownership |
| `navidrome.login` | People may sign in with their Navidrome name and password (off by default) |
| `navidrome.login_create` | …and a Navidrome account without a Nightshift account gets one at its first sign-in (off by default) |
| `beets.enabled` | Toggle beets tagging |
| `notifications.ntfy_url` | ntfy topic for push messages, e.g. cookie warnings (empty = off) |
| `ai.*` | Claude API key and model, for missing genres and Discover (off by default) |
| `discover.*` | Navidrome database path, whether regular users may use Discover, their song limit |

### Signing in with Navidrome

With the Navidrome connection set up, *Settings → Navidrome → Sign in with the
Navidrome password* lets people use their Navidrome name and password on
Nightshift's login page and in the apps. Nightshift asks Navidrome whether the
password is right (a Subsonic `ping`, as every music client sends it) and
stores nothing.

- They get the Nightshift account of the same name, or the one an admin linked
  to their Navidrome account under *Settings → Users*. A Navidrome account
  without a Nightshift account is refused – nobody gains access they did not
  have – and so is one that two Nightshift accounts are linked to.
- With *Create missing accounts at the first sign-in* also on, such an account
  is not refused: it gets a Nightshift account of the same name, as a regular
  user, and nobody has to add people to Nightshift by hand any more. Every
  Navidrome account can then use Nightshift. The new account has no password
  of its own until an admin sets one; deleting someone in Navidrome leaves
  their Nightshift account in the list, unable to sign in. The service
  account Nightshift itself works with never gets one.
- Roles stay Nightshift's own: being an admin in Navidrome changes nothing.
- The Nightshift password keeps working.
- After five wrong passwords for an account, Navidrome is not asked about it
  again for ten minutes.

Both switches are off by default: the first makes a Navidrome password good
for one more thing, the second gives every Navidrome account access.

### How a request ended

Whoever hands over a link and leaves – an app, a script – can ask later what
came of it. `GET /api/requests` (signed in) lists the requests of the last two
weeks made through `POST /download`, newest first:

```json
{"requests": [{"job_id": "…", "url": "https://open.spotify.com/track/…",
               "state": "failed", "reason": "not_found", "arrived": 0,
               "missing_count": 1, "missing": ["Artist - Title"],
               "requested_at": 1797620000.0, "finished_at": 1797620040.0}]}
```

`state` is `queued`, `running`, `done` or `failed`. A single track that was
neither loaded nor already in the library has failed; an album or playlist
that came back short is `done` with a `missing_count`. `reason` says why:
`not_found` (no match on YouTube Music, also not by the second search),
`refused` (no audio was served), `interrupted` (Nightshift restarted
meanwhile) or `error`.

### Cookies that sign out

YouTube and SoundCloud hand out cookie files that stop working long before the
expiry dates inside them run out — the file still looks valid, the session
behind it is gone. Nightshift therefore does not trust the dates: once a day it
fetches the site with the cookie jar and looks at whether the answer still says
it is logged in.

If it is not, the start page says so — in the browser and in both apps — and,
with `notifications.ntfy_url` set, a push goes out. The reminder repeats weekly
rather than nightly, and stops on its own once a working file is in place.

New cookies go in under **Settings → Cookies**: drop the exported file on the
matching box. Nightshift checks that it really is a Netscape cookie file, keeps
a timestamped copy of the old one, and tests the new file immediately, so the
page tells you straight away whether it worked.

### Multiple artists per track in Navidrome

spotDL writes every artist of a track into the single `artist` tag and saves
the file as ID3v2.3, where the standard separator for multiple values is `/`.
A track therefore ends up tagged `21 Savage/Metro Boomin/Young Thug`.

Navidrome splits that tag only on `" / "` **with** spaces, `" feat. "`,
`" ft. "` and `"; "` — not on a bare `/`. Without help it treats the whole
string as one artist, so the library fills up with names that are really
collaborations, and no metadata agent finds a picture for them.

One line in `navidrome.toml` fixes it, for existing files as well as new ones:

```toml
Tags.Artist.Split = ["/", " / ", " feat. ", " feat ", " ft. ", " ft ", "; "]
```

The list replaces Navidrome's defaults, so it repeats them. A **full scan** is
needed afterwards (Settings → Library, or `navidrome scan --full`); nothing on
disk is touched, only how Navidrome reads the tags.

Leave `album_artist` alone: names like `Axwell /\ Ingrosso` or
`Yusuf / Cat Stevens` carry a genuine slash, and albums stay grouped correctly
because spotDL already writes a single artist there.

## Tagging and genres

Nightshift ships beets and configures it for you: on first start it writes
`config/beets/config.yaml` and `config/beets/genres.txt` if they are not there
yet. Both files are yours from that moment on — Nightshift never overwrites
them.

The configuration exists because beets **without** one is not beets without an
opinion. It falls back to `directory: ~/Music` and `copy: yes`, which makes it
copy every imported track into the container and tag the copy: the real file
never changes, and the copies are gone with the next image update. The
generated file sets `copy: no` and points beets at your library instead, so it
tags in place.

Two more settings matter, and both exist because a nightly job has no terminal:

| | |
|---|---|
| `quiet: yes` | beets must never ask a question |
| `duplicate_action: merge` | album folders grow — a track is added to an album that was imported on an earlier night. Without this, beets asks what to do with the duplicate and the run ends with an import error |

### The genre whitelist

`config/beets/genres.txt` is a plain list, one genre per line. It decides which
genres may end up in your library: the `lastgenre` plugin looks a release up on
last.fm and keeps the highest-weighted tag that appears in the list. Everything
else — "seen live", an artist's own name, someone's keyword soup — is dropped,
and a track that matches nothing keeps no genre at all. A wrong genre is worse
than none.

The same list is used for SoundCloud and YouTube downloads, where the genre
field is free text that people fill with anything. Those files do not go
through beets, so Nightshift checks the tag itself: it matches the value
against the list regardless of spacing, case and punctuation, then falls back
to the parts of a keyword list, and drops what it cannot place.

A SoundCloud or YouTube set by several artists is not an album. Each of its
tracks becomes a single of its own artist, and the set lives on as the
playlist. Before 2.2 such a set showed up as one album named after the
playlist, by "Various Artists", and Navidrome split it again by upload year.
A set by one artist stays together as that artist's album.

Edit the file to your taste — add a genre, remove one — and the change takes
effect on the next download. No restart needed.

Note that beets writes the spelling last.fm uses, title-cased, not the spelling
in your list: the whitelist decides *whether* a genre is allowed, never *how*
it is written. Nightshift corrects that after tagging, so `EDM` does not become
`Edm`.

### Turning it off

Set `beets.enabled: false` in the settings page or in `config.yaml`. Nothing
else changes; downloads keep the tags their source provided.

## Discover

The Discover tab reads what you listen to in Navidrome and turns it into new
music. It is optional and needs two things:

1. **Navidrome's database, read-only.** Play counts and listening history have
   no API, so mount Navidrome's data folder into the container:

   ```yaml
       volumes:
         - /path/to/navidrome/data:/navidrome:ro
   ```

   The path inside the container is set under *Settings → Discover*
   (default `/navidrome/navidrome.db`).
2. **A Claude API key** from [console.anthropic.com](https://console.anthropic.com),
   entered under *Settings → AI (Claude)*. Give the key a spending limit of its
   own. Without a key the page still shows your listening profile, and the two
   playlists that need no AI – *Rediscovered* and *Heavy rotation* – work.

What it does:

- **Listening profile** – plays per genre family, with the artists behind them
- **Grow the library** – pick a number (up to 5000) and Nightshift splits it by
  your genre shares: 12 % techno of 1000 songs means 120 techno songs. Deezer
  suggests related artists of your favourites and their top tracks, anything
  already in the library is dropped, and Claude picks what fits your taste.
  One click is all it takes: when the search is through, the songs go into
  the normal queue by themselves and download in packages of 40, with one
  progress bar for the whole run on the start page. Nothing is ever removed again – the
  library is meant to grow
- **AI playlists** – top of a genre, free text ("Sunday morning, calm, a bit of
  jazz"), monthly mix, weekly discoveries, rediscovered favourites, heavy
  rotation. Once, or refreshed every week or month at 06:30. They are written
  as m3u8 files, imported by Navidrome with a real description, and given to
  the listener's Navidrome account. Title and description are in the language
  the page was in when the playlist was created
- **Covers of their own** (since 2.3) – every playlist Discover makes gets a
  cover Nightshift draws itself: two strong colours, the playlist's name and
  a small Nightshift mark. A listener's playlists each take a different pair
  of colours, and a playlist keeps its pair for good. The cover is drawn again
  when the playlist is renamed in Navidrome. Upload a picture of your own in
  Navidrome and Nightshift leaves it alone from then on. Playlists from before
  2.3 get theirs with the next daily pass. Downloaded and synced playlists
  keep Navidrome's collage of album covers

  ![Covers Nightshift draws for its playlists](docs/screenshots/covers.jpg)
- **Your rules** – a short text Claude follows for every selection, e.g.
  "no carnival or schlager songs, German songs only now and then"

Costs are shown at the bottom of the page. As a rough guide with Claude Opus:
a playlist of 50 songs about $0.15–0.45, a search for 100 new library songs about
$0.10, for 2000 about $1.

**Users.** Admins can always use Discover. For regular users switch on
*Settings → Discover → Allow Discover for users* and set their song limit per
run. Each login works with the Navidrome account of the same name, or with the
one an admin picks for it under *Settings → Users*. Users only see their own
profile, rules and playlists; several people can search at the same
time, and their downloads queue up one after the other.

**Missing genres.** With a key set, the nightly run also gives every track that
last.fm left without a genre one from your whitelist, decided by Claude. A
track Claude cannot place is remembered and not asked about again.

## How the nightly sync works

Every night (schedule configurable) Nightshift:

1. Re-syncs all Spotify sync playlists via spotDL — new tracks are downloaded,
   existing ones skipped. A playlist that is registered but has lost its sync
   file is named in the log instead of being silently passed over
2. Tags new files with beets (if enabled)
3. Re-syncs all SoundCloud/YouTube sync playlists via yt-dlp and rewrites
   their m3u8 files
4. Tidies the genre tags those two sources bring along, so only genres from
   the whitelist survive, and – with Claude set up – fills in genres for tracks
   that still have none
5. Checks the cookie files and, if one has signed out, says so in the log and
   sends a push
6. Logs a per-source summary (playlists synced, new tracks) and repeats every
   error and every track it could not find, so the outcome is readable without
   scrolling back through the run

Large playlists that hit rate limits are cut off by the timeout and simply
continue the next night until they are complete.

## Intended use & legal

Nightshift is a **library manager and download orchestrator**. It coordinates
established open-source tools (spotDL, yt-dlp, beets) — it does not implement
downloading itself and it does **not** circumvent DRM: protected tracks are
skipped.

Downloading content may violate the terms of service of the respective
platforms and, depending on the content and your jurisdiction, copyright law.
**Use Nightshift only for content you have the right to download** — your own
uploads, content licensed for free use, or where your local law permits
private copies. You are responsible for how you use this software; the
authors accept no liability for misuse.

This project is not affiliated with Spotify, SoundCloud, YouTube, Apple or
Navidrome.

## License

[MIT](LICENSE)
