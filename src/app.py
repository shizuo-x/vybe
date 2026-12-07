"""VYBE — turn a Spotify link into audio files, straight to your device.

Nothing is stored server-side. A job downloads one track at a time into a
throwaway temp file, hands it to the client, and deletes it. Peak disk usage is a
single track regardless of playlist length.

Security model (public deployment):
  * The server never holds Spotify credentials. The browser sends the user's own
    Client ID/Secret with each request; the server uses them once and forgets.
  * No cross-request state keyed by user: every request carries its own auth.
  * Per-IP concurrency caps + a global slot semaphore keep one visitor from
    exhausting the box or the shared YouTube IP budget.
"""

import os
import re
import sys
import json
import time
import uuid
import shutil
import zipfile
import logging
import tempfile
import threading
import unicodedata
from collections import defaultdict, deque

import yt_dlp
from thefuzz import fuzz
from ytmusicapi import YTMusic
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials

from flask import Flask, render_template, jsonify, request, Response, abort, stream_with_context
from flask_socketio import SocketIO

from zipstream import ZipStream


APP_NAME = "VYBE"
MAX_TRACKS_PER_JOB = 500
# Donations. A PayPal *Client ID* is a public identifier (PayPal's docs and every
# site embedding the JS SDK expose it), so it is safe to ship. It is not a secret;
# the matching secret is never used here and never leaves PayPal.
# Set PAYPAL_DONATE_CLIENT_ID to render the donate button; empty hides it entirely.
PAYPAL_CLIENT_ID = os.environ.get("PAYPAL_DONATE_CLIENT_ID", "")
# Optional: a plain paypal.me-style link, used if no client id is configured.
DONATE_URL = os.environ.get("DONATE_URL", "")
MIN_AUDIO_BYTES = 60 * 1024

# Error text that means the candidate URL is dead -- move to the next candidate
# instead of burning every format/client combination on it.
PERMANENT_ERRORS = (
    "video unavailable",
    "this video is unavailable",
    "private video",
    "video has been removed",
    "does not exist",
    "is not available in your country",
    "members-only",
    "confirm your age",
    "account associated with this video has been terminated",
    "who has blocked it",
    "copyright",
    "no video formats found",
)

# Format ladder. Plain 'bestaudio' alone fails on uploads that only expose muxed
# streams, which is the single most common cause of a failed download.
FORMAT_LADDER = (
    "bestaudio[ext=m4a]/bestaudio/best",
    "bestaudio/best",
    "best/bestvideo+bestaudio",
)

# Player clients. 'web' gets rate limited and can return no audio-only formats;
# android_vr and mweb carry muxed streams that always exist.
CLIENT_LADDER = ("default", "android_vr", "mweb")

DONE_STATUSES = {"Processing Complete", "File Already Exists"}
FAILED_STATUSES = {"Download Failed", "No Link Found", "Search Failed", "Stopped"}

# Output formats. Note on FLAC: YouTube serves no lossless source (best is opus
# ~134k / m4a ~130k), so FLAC is a lossless *container* around a lossy original.
# It avoids any further generation loss and is the best available; it is not
# bit-perfect to the studio master. The UI says so rather than implying otherwise.
FORMATS = {
    "mp3": {"ext": ".mp3", "mime": "audio/mpeg", "label": "mp3"},
    "flac": {"ext": ".flac", "mime": "audio/flac", "label": "flac"},
}
DEFAULT_FORMAT = "mp3"


def _norm_format(value):
    v = (value or "").strip().lower()
    return v if v in FORMATS else DEFAULT_FORMAT


# --------------------------------------------------------------------- helpers

def _norm(text):
    """Normalise for fuzzy comparison."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def safe_filename(text, limit=180):
    """Filesystem-safe name that keeps unicode letters and emoji."""
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", str(text or ""))
    text = re.sub(r"\s+", " ", text).strip(" .")
    if len(text) > limit:
        text = text[:limit].rstrip(" .")
    return text or "track"


def _is_permanent(message):
    low = (message or "").lower()
    return any(frag in low for frag in PERMANENT_ERRORS)


# ---------------------------------------------------------------- rate limiting

class _Limiter:
    """Per-IP sliding window plus a global concurrency ceiling."""

    def __init__(self, per_ip_jobs=2, window=600, max_jobs=25):
        self.per_ip_jobs = per_ip_jobs
        self.window = window
        self._hits = defaultdict(deque)
        self._lock = threading.RLock()
        self._slots = threading.BoundedSemaphore(max_jobs)

    def allow(self, ip):
        now = time.time()
        with self._lock:
            q = self._hits[ip]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.per_ip_jobs:
                return False, int(self.window - (now - q[0]))
            q.append(now)
            return True, 0

    def acquire_slot(self, timeout=0):
        return self._slots.acquire(blocking=bool(timeout), timeout=timeout or None)

    def release_slot(self):
        try:
            self._slots.release()
        except ValueError:
            pass


# ------------------------------------------------------------------ job objects

class Job:
    """One link -> many tracks, streaming, with nothing retained on disk.

    Disk high-water mark is one track: each track is fetched to a temp file,
    streamed or zipped to the client, then deleted before the next begins.
    """

    def __init__(self, job_id, link, creds, workdir, codec="mp3", lossless=None):
        self.id = job_id
        self.link = link
        self.creds = creds
        self.workdir = workdir
        self.codec = _norm_format(codec)
        self.lossless = lossless
        self.lossless_strict = False
        self.created = time.time()
        self.status = "reading"
        self.error = None
        self.tracks = []
        self.lock = threading.RLock()
        self.cancel = False
        self.started_at = None
        self.finished_at = None
        # Integer index of the track currently being fetched (for single-file pulls)
        self.active = False
        self.zip_name = "vybe"

    # -- state -------------------------------------------------------------

    def snapshot(self):
        with self.lock:
            return {
                "id": self.id,
                "status": self.status,
                "error": self.error,
                "format": self.codec,
                "lossless": bool(self.lossless and self.lossless.available()),
                "total": len(self.tracks),
                "done": sum(1 for t in self.tracks if t.get("Status") in DONE_STATUSES),
                "failed": sum(1 for t in self.tracks if t.get("Status") in FAILED_STATUSES),
                "tracks": [
                    {
                        "i": n,
                        "title": t.get("Title"),
                        "artist": t.get("Artist"),
                        "duration_ms": t.get("DurationMs") or 0,
                        "status": t.get("Status"),
                        "progress": t.get("Progress") or 0,
                        "isrc": t.get("Isrc") or "",
                        "trueLossless": bool(t.get("TrueLossless")),
                        "losslessError": t.get("LosslessError") or "",
                    }
                    for n, t in enumerate(self.tracks)
                ],
            }

    def mark(self, index, **kw):
        with self.lock:
            if 0 <= index < len(self.tracks):
                self.tracks[index].update(kw)


class Vybe:
    def __init__(self):
        logging.basicConfig(
            level=logging.WARNING,
            format="%(asctime)s %(message)s",
            datefmt="%d/%m/%Y %H:%M:%S",
            handlers=[logging.StreamHandler(sys.stdout)],
        )
        self.logger = logging.getLogger()
        self.logger.warning("-" * 46)
        self.logger.warning(f"{APP_NAME} {os.environ.get('RELEASE_VERSION', 'dev')}")
        self.logger.warning("-" * 46)

        self.work_root = os.environ.get("WORK_DIR", tempfile.gettempdir())
        os.makedirs(self.work_root, exist_ok=True)
        self.job_ttl = int(os.environ.get("JOB_TTL", "1800"))       # 30 min
        self.max_candidates = int(os.environ.get("MAX_CANDIDATES", "5"))
        self.thread_limit = max(1, int(os.environ.get("THREAD_LIMIT", "2")))
        self.limiter = _Limiter(
            per_ip_jobs=int(os.environ.get("PER_IP_JOBS", "2")),
            max_jobs=int(os.environ.get("MAX_JOBS", "25")),
        )
        self._jobs = {}
        self._jobs_lock = threading.RLock()
        self._ytmusic_local = threading.local()
        self.config_dir = os.environ.get("CONFIG_DIR", "config")
        os.makedirs(self.config_dir, exist_ok=True)
        cookie_path = os.path.join(self.config_dir, "cookies.txt")
        self.cookies_path = cookie_path if os.path.exists(cookie_path) else None

    # -- spotify -----------------------------------------------------------

    def _spotify(self, creds):
        client_id = (creds or {}).get("client_id") or os.environ.get("SPOTIFY_CLIENT_ID")
        client_secret = (creds or {}).get("client_secret") or os.environ.get("SPOTIFY_CLIENT_SECRET")
        if not client_id or not client_secret:
            raise ValueError(
                "No Spotify credentials. Add your own Client ID and Secret in settings "
                "(free from developer.spotify.com)."
            )
        return spotipy.Spotify(auth_manager=SpotifyClientCredentials(
            client_id=client_id, client_secret=client_secret))

    @staticmethod
    def _track_row(name, artists, duration_ms, folder, isrc=None):
        return {
            "Artist": ", ".join(artists),
            "Title": name,
            "DurationMs": duration_ms or 0,
            "Folder": folder,
            "Isrc": isrc or "",
            "Status": "Queued",
            "Progress": 0,
        }

    def resolve(self, link, creds):
        """Expand a Spotify URL into a flat track list."""
        sp = self._spotify(creds)
        out = []

        if "/track/" in link or link.startswith("spotify:track:"):
            t = sp.track(link)
            return [self._track_row(t["name"], [a["name"] for a in t["artists"]],
                                    t.get("duration_ms"), "",
                                    (t.get("external_ids") or {}).get("isrc"))]

        if "/album/" in link or link.startswith("spotify:album:"):
            meta = sp.album(link)
            folder = meta.get("name", "")
            results = sp.album_tracks(link, limit=50)
            items = list(results.get("items") or [])
            while results.get("next"):
                results = sp.next(results)
                items.extend(results.get("items") or [])
            seen = set()
            for it in items:
                names = [a["name"] for a in it.get("artists") or []]
                key = (it["name"], tuple(names))
                if key in seen:
                    continue
                seen.add(key)
                out.append(self._track_row(it["name"], names, it.get("duration_ms"), folder,
                                           (it.get("external_ids") or {}).get("isrc")))
            return out

        if "/artist/" in link or link.startswith("spotify:artist:"):
            meta = sp.artist(link)
            folder = meta.get("name", "")
            albums = []
            offset = 0
            while True:
                page = sp.artist_albums(link, include_groups="album,single", limit=50, offset=offset)
                albums.extend(page.get("items") or [])
                if not page.get("next"):
                    break
                offset += 50
            seen = set()
            for al in albums:
                try:
                    tr = sp.album_tracks(al["id"], limit=50)
                    items = list(tr.get("items") or [])
                    while tr.get("next"):
                        tr = sp.next(tr)
                        items.extend(tr.get("items") or [])
                except Exception as e:
                    self.logger.warning(f"album {al.get('name')} skipped: {e}")
                    continue
                for it in items:
                    names = [a["name"] for a in it.get("artists") or []]
                    key = (it["name"], tuple(names))
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append(self._track_row(it["name"], names, it.get("duration_ms"), folder,
                                           (it.get("external_ids") or {}).get("isrc")))
            return out

        # playlist (also the fallback for spotify:playlist: URLs)
        meta = sp.playlist(link, fields="name,tracks(total)")
        folder = meta.get("name", "")
        fields = "items(track(name,artists(name),duration_ms,external_ids)),next"
        page = sp.playlist_items(link, fields=fields, limit=100)
        seen = set()
        while True:
            for it in page.get("items") or []:
                tr = it.get("track")
                if not tr:
                    continue
                names = [a["name"] for a in tr.get("artists") or []]
                key = (tr["name"], tuple(names))
                if key in seen:
                    continue
                seen.add(key)
                out.append(self._track_row(tr["name"], names, tr.get("duration_ms"), folder,
                                           (tr.get("external_ids") or {}).get("isrc")))
            if not page.get("next"):
                break
            page = sp.next(page)
        return out

    # -- youtube -----------------------------------------------------------

    def _ytmusic(self):
        client = getattr(self._ytmusic_local, "client", None)
        if client is None:
            client = YTMusic()
            self._ytmusic_local.client = client
        return client

    def _score(self, item, c_title, c_artist, duration_s):
        n_title = _norm(item.get("title") or "")
        n_artists = " ".join(_norm(a.get("name")) for a in (item.get("artists") or []) if a.get("name"))
        score = 0
        if c_title and c_title in n_title:
            score += 60
        else:
            score += int(fuzz.token_set_ratio(c_title, n_title) * 0.6)

        if c_artist and c_artist in n_artists:
            score += 35
        elif c_artist:
            score += int(fuzz.token_set_ratio(c_artist, n_artists) * 0.3)

        dur = item.get("duration_seconds")
        if duration_s and dur:
            delta = abs(int(dur) - int(duration_s))
            if delta <= 3:
                score += 45
            elif delta <= 10:
                score += 25
            elif delta <= 20:
                score += 5
            elif delta > 90:
                score -= 45

        for bad in ("cover", "remix", "8d", "slowed", "reverb", "nightcore",
                    "karaoke", "instrumental", "ringtone", "sped up"):
            if bad in n_title and bad not in c_title:
                score -= 30
        for good in ("official audio", "official video", "lyric", "audio"):
            if good in n_title:
                score += 8
        return score

    def candidates(self, track):
        title = track["Title"]
        artist = track["Artist"]
        c_title = safe_filename(title).lower()
        c_artist = safe_filename(artist).lower()
        duration_s = int((track.get("DurationMs") or 0) / 1000) or None

        scored = {}
        for query, filt in (
            (f"{artist} {title}", "songs"),
            (f"{title} {artist}", "videos"),
            (f"{title} {artist}", None),
        ):
            try:
                kw = {"query": query, "limit": 8}
                if filt:
                    kw["filter"] = filt
                results = self._ytmusic().search(**kw) or []
            except Exception as e:
                self.logger.warning(f"search '{query}' failed: {e}")
                continue
            for it in results:
                vid = it.get("videoId")
                if vid and vid not in scored:
                    scored[vid] = self._score(it, c_title, c_artist, duration_s)

        ranked = sorted(scored.items(), key=lambda kv: kv[1], reverse=True)
        return [f"https://www.youtube.com/watch?v={v}" for v, _ in ranked[: self.max_candidates]]

    # -- fetch one track ---------------------------------------------------

    def _ydl_opts(self, out_stem, fmt, client, home, temp_dir, hook, codec="mp3"):
        if codec == "flac":
            # 'flac' as preferredcodec makes yt-dlp decode the lossy source and
            # re-encode losslessly; -compression_level 5 is the speed/size knee.
            audio_pp = {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "flac",
                "preferredquality": "0",
                "nopostoverwrites": False,
            }
        else:
            audio_pp = {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            }
        opts = {
            "logger": self.logger,
            "ffmpeg_location": "/usr/bin/ffmpeg",
            "format": fmt,
            "outtmpl": f"{out_stem}.%(ext)s",
            "paths": {"home": home, "temp": temp_dir},
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,          # a watch?v=X&list=RD URL must not expand
            "writethumbnail": True,
            "updatetime": False,
            "retries": 6,
            "fragment_retries": 6,
            "socket_timeout": 30,
            "ignoreerrors": False,
            "progress_hooks": [hook],
            "postprocessors": [
                audio_pp,
                {"key": "EmbedThumbnail"},
                {"key": "FFmpegMetadata"},
            ],
        }
        if codec == "flac":
            opts["postprocessor_args"] = {"extractaudio": ["-compression_level", "5"]}
        if client != "default":
            opts["extractor_args"] = {"youtube": {"player_client": [client]}}
        if self.cookies_path:
            opts["cookiefile"] = self.cookies_path
        return opts

    def fetch_track(self, track, out_dir, on_progress=None, codec="mp3", lossless=None,
                    strict_lossless=False):
        """Download one track into out_dir. Returns path or raises RuntimeError.

        For codec='flac' this prefers a *real* lossless source (Qobuz, via the
        visitor's own account, matched by ISRC). It never invents FLAC from a
        lossy stream: if no lossless source is usable it raises, unless the
        caller explicitly allowed a transcoded fallback.
        """
        codec = _norm_format(codec)
        want_ext = FORMATS[codec]["ext"]
        stem = safe_filename(f"{track['Title']} - {track['Artist']}")

        # --- real lossless first -------------------------------------------
        if codec == "flac" and lossless is not None and getattr(lossless, "available", lambda: False)():
            try:
                path, quality = lossless.download_track(
                    out_dir,
                    isrc=track.get("Isrc") or None,
                    title=track["Title"],
                    artist=track["Artist"],
                )
                if on_progress:
                    on_progress(100)
                track["TrueLossless"] = True
                track["LosslessQuality"] = quality
                return path
            except Exception as e:
                track["LosslessError"] = str(e)[:200]
                self.logger.warning(f"lossless unavailable ({track['Title']}): {e}")

        # Strict mode: no lossless source means fail the track rather than
        # quietly handing back a lossy-derived file labelled .flac.
        if codec == "flac" and strict_lossless:
            raise RuntimeError(
                track.get("LosslessError")
                or "no lossless source available and strict lossless is on"
            )

        try:
            urls = self.candidates(track)
        except Exception as e:
            raise RuntimeError(f"search failed: {e}")
        if not urls:
            raise RuntimeError("no YouTube match found")

        last = "unknown error"
        for url in urls:
            dead_url = False
            for client in CLIENT_LADDER:
                for fmt in FORMAT_LADDER:
                    if dead_url:
                        break
                    tmp_home = tempfile.mkdtemp(prefix="vybe-", dir=out_dir)

                    def hook(d):
                        if on_progress:
                            total = d.get("total_bytes") or d.get("total_bytes_estimate")
                            got = d.get("downloaded_bytes")
                            if d.get("status") == "downloading" and total and got:
                                on_progress(round(100.0 * got / total, 1))
                            elif d.get("status") == "finished":
                                on_progress(100)

                    try:
                        opts = self._ydl_opts(stem, fmt, client, tmp_home, tmp_home, hook, codec)
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            ydl.download([url])
                        made = [f for f in os.listdir(tmp_home)
                                if f.endswith(want_ext) and not f.endswith(".part")]
                        made = [f for f in made
                                if os.path.getsize(os.path.join(tmp_home, f)) >= MIN_AUDIO_BYTES]
                        if made:
                            src = os.path.join(tmp_home, made[0])
                            dst = os.path.join(out_dir, made[0])
                            shutil.move(src, dst)
                            shutil.rmtree(tmp_home, ignore_errors=True)
                            return dst
                        last = "downloader finished but produced no audio"
                    except Exception as e:
                        last = (str(e).splitlines() or [""])[0][:180]
                        if on_progress:
                            on_progress(0)
                        # A dead URL must abandon every client/format, not just
                        # the current inner loop -- this flag is what does that.
                        if _is_permanent(last):
                            dead_url = True
                            break
                    finally:
                        shutil.rmtree(tmp_home, ignore_errors=True)
        raise RuntimeError(last or "download failed")

    # -- jobs --------------------------------------------------------------

    def new_job(self, link, creds, ip, codec="mp3", lossless_creds=None, strict=False):
        allowed, wait = self.limiter.allow(ip)
        if not allowed:
            return None, f"Too many jobs from your address. Try again in {wait}s."

        # Global ceiling: without this, N visitors each under their per-IP cap can
        # still add up to more ffmpeg/yt-dlp processes than the box can serve.
        if not self.limiter.acquire_slot():
            return None, "The server is busy right now. Try again in a moment."

        job_id = uuid.uuid4().hex[:14]
        workdir = os.path.join(self.work_root, "vybe-jobs", job_id)
        os.makedirs(workdir, exist_ok=True)
        lossless = None
        if codec == "flac" and lossless_creds:
            from lossless import Qobuz
            lossless = Qobuz(
                email=lossless_creds.get("email"),
                password=lossless_creds.get("password"),
                quality=int(lossless_creds.get("quality") or 6),
            )
        job = Job(job_id, link, creds, workdir, codec, lossless)
        job.lossless_strict = bool(strict)
        with self._jobs_lock:
            self._jobs[job_id] = job
        threading.Thread(target=self._resolve_job, args=(job,), daemon=True).start()
        return job, None

    def _resolve_job(self, job):
        try:
            tracks = self.resolve(job.link, job.creds)
            if not tracks:
                job.status = "failed"
                job.error = "No tracks found for that link."
                return
            if len(tracks) > MAX_TRACKS_PER_JOB:
                tracks = tracks[:MAX_TRACKS_PER_JOB]
                job.error = f"Limited to the first {MAX_TRACKS_PER_JOB} tracks."
            with job.lock:
                job.tracks = tracks
                # Name the download after the playlist/album it came from.
                folder = (tracks[0].get("Folder") or "").strip()
                job.zip_name = safe_filename(folder) if folder else "vybe"
            job.status = "ready"
        except Exception as e:
            self.logger.warning(f"resolve failed: {e}")
            job.status = "failed"
            job.error = str(e)[:300]

    def get_job(self, job_id):
        with self._jobs_lock:
            return self._jobs.get(job_id)

    def drop_job(self, job_id):
        with self._jobs_lock:
            job = self._jobs.pop(job_id, None)
        if job:
            shutil.rmtree(job.workdir, ignore_errors=True)
            self.limiter.release_slot()

    def sweep(self):
        cutoff = time.time() - self.job_ttl
        with self._jobs_lock:
            stale = [jid for jid, j in self._jobs.items()
                     if j.created < cutoff and not j.active]
        for jid in stale:
            self.drop_job(jid)

    # -- single track stream ----------------------------------------------

    def serve_track(self, job, index):
        """Yield one finished mp3, then delete it. Peak disk: one track."""
        if not (0 <= index < len(job.tracks)):
            abort(404)
        track = job.tracks[index]
        job.active = True
        tmp_dir = tempfile.mkdtemp(prefix="vybe-stream-", dir=job.workdir)
        try:
            job.mark(index, Status="Downloading", Progress=0)
            path = self.fetch_track(
                track, tmp_dir,
                on_progress=lambda p: job.mark(index, Progress=p, Status=f"{p:g}% Downloaded"),
                codec=job.codec,
                lossless=job.lossless,
                strict_lossless=job.lossless_strict,
            )
            size = os.path.getsize(path)
            job.mark(index, Status="Processing Complete", Progress=100)
            name = os.path.basename(path)

            def generate():
                try:
                    with open(path, "rb") as fh:
                        while True:
                            chunk = fh.read(64 * 1024)
                            if not chunk:
                                break
                            yield chunk
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    job.active = False

            resp = Response(stream_with_context(generate()),
                            mimetype=FORMATS[job.codec]["mime"])
            resp.headers["Content-Length"] = str(size)
            resp.headers["Content-Disposition"] = f'attachment; filename="{name}"'
            resp.headers["X-Accel-Buffering"] = "no"
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except Exception as e:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            job.active = False
            msg = str(e)[:200]
            job.mark(index, Status="Download Failed", Progress=0, Error=msg)
            self.logger.warning(f"track failed ({track.get('Title')}): {msg}")
            return jsonify({"status": "error", "error": msg}), 502

    # -- whole job as streaming zip ---------------------------------------

    def serve_zip(self, job):
        """Stream a zip, downloading -> appending -> deleting one track at a time.

        Peak disk is one track, peak memory is one 1 MiB chunk. The central
        directory is emitted at the very end, so the archive is valid while the
        body is still being produced.
        """
        job.active = True
        used = {}

        def generate():
            zs = ZipStream()
            try:
                for i, track in enumerate(list(job.tracks)):
                    if job.cancel:
                        break
                    tmp_dir = tempfile.mkdtemp(prefix="vybe-zip-", dir=job.workdir)
                    try:
                        job.mark(i, Status="Downloading", Progress=0)
                        path = self.fetch_track(
                            track, tmp_dir,
                            on_progress=lambda p, _i=i: job.mark(
                                _i, Progress=p, Status=f"{p:g}% Downloaded"),
                            codec=job.codec,
                            lossless=job.lossless,
                            strict_lossless=job.lossless_strict,
                        )
                        arc = os.path.basename(path)
                        # Two Spotify entries can collapse to one filename.
                        if arc in used:
                            used[arc] += 1
                            stem, ext = os.path.splitext(arc)
                            arc = f"{stem} ({used[arc]}){ext}"
                        else:
                            used[arc] = 1
                        for chunk in zs.add_file(path, arc):
                            yield chunk
                        job.mark(i, Status="Processing Complete", Progress=100)
                    except Exception as e:
                        job.mark(i, Status="Download Failed", Progress=0,
                                 Error=str(e)[:200])
                        self.logger.warning(f"zip: track {i} failed: {e}")
                    finally:
                        # Delete before fetching the next one: disk stays at 1 track.
                        shutil.rmtree(tmp_dir, ignore_errors=True)

                for chunk in zs.close():
                    yield chunk
            finally:
                job.active = False

        resp = Response(stream_with_context(generate()), mimetype="application/zip")
        name = safe_filename(job.zip_name or "vybe")
        resp.headers["Content-Disposition"] = f'attachment; filename="{name}.zip"'
        resp.headers["X-Accel-Buffering"] = "no"
        resp.headers["Cache-Control"] = "no-store"
        return resp


# ------------------------------------------------------------------ flask app

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
socketio = SocketIO(app, cors_allowed_origins="*")

vybe = Vybe()


def _client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "?"


def _creds_from(payload):
    return {
        "client_id": (payload.get("client_id") or "").strip(),
        "client_secret": (payload.get("client_secret") or "").strip(),
    }


def _looks_spotify(link):
    return ("open.spotify.com/" in link) or link.startswith("spotify:")


@app.route("/")
def home():
    return render_template("base.html", donate_url=DONATE_URL,
                           paypal_client_id=PAYPAL_CLIENT_ID)


@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "app": APP_NAME})


@app.route("/api/resolve", methods=["POST"])
def api_resolve():
    payload = request.get_json(silent=True) or {}
    link = (payload.get("link") or "").strip()
    if not _looks_spotify(link):
        return jsonify({"status": "error", "error": "Paste a Spotify link."}), 400
    qobuz = {
        "email": (payload.get("qobuz_email") or "").strip(),
        "password": payload.get("qobuz_password") or "",
        "quality": payload.get("qobuz_quality") or 6,
    }
    job, err = vybe.new_job(link, _creds_from(payload), _client_ip(),
                            _norm_format(payload.get("format")), qobuz,
                            bool(payload.get("lossless_strict")))
    if err:
        return jsonify({"status": "error", "error": err}), 429
    return jsonify({"status": "ok", "id": job.id})


@app.route("/api/job/<job_id>")
def api_job(job_id):
    job = vybe.get_job(job_id)
    if not job:
        return jsonify({"status": "error", "error": "Unknown or expired job."}), 404
    return jsonify(job.snapshot())


@app.route("/api/job/<job_id>/track/<int:index>")
def api_track(job_id, index):
    job = vybe.get_job(job_id)
    if not job:
        abort(404)
    return vybe.serve_track(job, index)


@app.route("/api/job/<job_id>/zip")
def api_zip(job_id):
    job = vybe.get_job(job_id)
    if not job:
        abort(404)
    return vybe.serve_zip(job)


@app.route("/api/job/<job_id>/cancel", methods=["POST"])
def api_cancel(job_id):
    job = vybe.get_job(job_id)
    if not job:
        return jsonify({"status": "error"}), 404
    job.cancel = True
    vybe.drop_job(job_id)
    return jsonify({"status": "ok"})


def _sweeper():
    while True:
        try:
            vybe.sweep()
        except Exception as e:
            vybe.logger.error(f"sweep failed: {e}")
        time.sleep(120)


threading.Thread(target=_sweeper, daemon=True).start()


if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000, allow_unsafe_werkzeug=True)
