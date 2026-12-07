# VYBE

Paste a Spotify link, get the audio files. Straight to your device.

Nothing is stored on the server — no library, no user files, no Spotify keys. A
job downloads one track at a time into scratch space, hands it to your browser,
and deletes it. Peak disk usage is a single track no matter how long the playlist.

![status](https://img.shields.io/badge/self--hosted-yes-black)

---

## Credits

VYBE is **based on [SpotTube](https://github.com/TheWicklowWolf/SpotTube)** by
[TheWicklowWolf](https://github.com/TheWicklowWolf) — the Spotify→YouTube
downloader this started life as. The track-matching approach, the yt-dlp pipeline
and the original UI concept are his work; the MIT licence is inherited from it.

It also stands on:

- **[yt-dlp](https://github.com/yt-dlp/yt-dlp)** — the downloader engine
- **[ytmusicapi](https://github.com/sigma67/ytmusicapi)** — YouTube Music search
- **[Spotipy](https://github.com/spotipy-dev/spotipy)** — Spotify metadata
- **[TheFuzz](https://github.com/seatgeek/thefuzz)** — track-name matching

What this project changed: the server no longer keeps a library, downloads stream
to the client, Spotify credentials are bring-your-own and browser-side, and the
UI was rebuilt as a minimal monospace ledger with multiple pastel themes.

---

## Why it works when other downloaders fail

Three failures account for nearly all "it found the link but won't download" cases,
and each is handled explicitly:

1. **`bestaudio` often doesn't exist.** Many uploads expose only muxed streams, so
   a single format selector resolves to nothing. VYBE walks a ladder of format
   selectors and player clients until one works.
2. **The right video isn't always first.** Candidates are ranked on title, artist
   and **duration** (±3 s is decisive), with penalties for covers, 8D, slowed and
   karaoke versions. If the top result fails, the next candidate is tried.
3. **One transient error kills the track.** Retries, socket timeouts and
   fragment retries are configured; a dead URL is abandoned for the next candidate
   instead of burning every combination on it.

A failed thumbnail embed never discards good audio.

---

## Quick start

```bash
git clone https://github.com/shizuo-x/vybe.git
cd vybe
docker compose up -d --build
```

Open <http://localhost:8099>.

### You need your own Spotify credentials

VYBE ships with **no** Spotify keys. Create a free app:

1. Go to <https://developer.spotify.com/dashboard>
2. **Create app** — any name; redirect URI can be `http://localhost`
3. Copy the **Client ID** and **Client Secret**
4. Paste them into VYBE's settings (gear icon, top right)

They are stored in your browser's `localStorage` and sent only with your own
requests. The server holds them in memory for the length of one request and
never writes them to disk.

---

## Running behind Caddy

Caddyfile:

```caddy
vybe.example.com {
    encode zstd gzip
    reverse_proxy 127.0.0.1:8099 {
        # Do not buffer the streaming zip: it must reach the client as it is built.
        flush_interval -1
    }
}
```

The app also sets `X-Accel-Buffering: no` and `Cache-Control: no-store` on
download responses.

The compose file runs the container with `read_only: true` and `/tmp` on a
2 GB tmpfs, so downloaded audio never touches the host disk — it lives in RAM and
is deleted as it streams out.

### Bare metal (no Docker)

```bash
python -m pip install -r requirements.txt
cd src && WORK_DIR=/tmp/vybe CONFIG_DIR=../config \
  gunicorn app:app -c gunicorn.conf.py
```

Requires `ffmpeg` and (for YouTube's JS challenges) `deno` on `PATH`.

---

## Audio format

Pick **mp3** or **flac** in settings (stored per browser).

A word on FLAC, because it is easy to oversell: **YouTube has no lossless source.**
The best stream it offers is opus ~134 kbps or m4a ~130 kbps. Choosing FLAC in VYBE
decodes that and re-encodes losslessly to 24-bit FLAC, so the file is lossless *from
that point on* — no further generation loss, and it survives editing/transcoding
better than an mp3. It is **not** bit-perfect to the studio master, because that
master never reaches YouTube.

Practically: FLAC-from-YouTube is ~5x larger (≈32 MB per track vs ≈6 MB) and takes
longer to produce.

### Want *real* lossless?

YouTube cannot supply it. For genuine CD or Hi-Res FLAC, add **your own Qobuz
account** in settings. VYBE then:

- reads each track's **ISRC** from Spotify (so a recording is identified exactly,
  not guessed from a title search),
- finds that ISRC on Qobuz,
- downloads at your account's quality — 16/44.1 by default, or Hi-Res if your plan
  includes it.

If a track is not on Qobuz and **strict lossless** is enabled, the track fails
rather than silently handing back a lossy-derived file named `.flac`. Rows that
came from a real lossless source are marked `·LL`.

Deliberately rejected: bundling an account of mine. That would mean other people's
traffic running through one subscription, which breaks every provider's terms and
gets the account closed. Bring-your-own is the only sustainable version of this.

**Terms of service:** downloading from Qobuz with an account you pay for is for
your own use. Reselling or redistributing the output, or pooling one account
across strangers, is against their terms. That risk sits with whoever runs the
deployment.

## Configuration

All optional — the defaults are sensible.

| Variable | Default | Meaning |
| --- | --- | --- |
| `WORK_DIR` | `/tmp/vybe` | Scratch directory. Use a tmpfs to keep it off disk. |
| `CONFIG_DIR` | `config` | Drop a `cookies.txt` here if YouTube asks for one. |
| `JOB_TTL` | `1800` | Seconds before an idle job is reaped. |
| `PER_IP_JOBS` | `2` | Jobs allowed per IP per 10 min. |
| `MAX_JOBS` | `25` | Global concurrent job ceiling. |
| `MAX_CANDIDATES` | `5` | YouTube results tried per track. |
| `THREAD_LIMIT` | `2` | Parallel metadata fetches. |
| `DONATE_URL` | *(empty)* | Payment link for the footer donate button. Hidden when unset. |

---

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/resolve` | `{link, client_id, client_secret}` → `{id}` |
| `GET` | `/api/job/<id>` | Job snapshot: tracks, statuses, per-track progress |
| `GET` | `/api/job/<id>/track/<n>` | Stream one finished mp3 (then it's deleted) |
| `GET` | `/api/job/<id>/zip` | Stream the whole job as a zip |
| `POST` | `/api/job/<id>/cancel` | Abandon a job |
| `GET` | `/api/health` | Liveness |

---

## Tests

```bash
python -m pytest tests/ -q
```

48 tests. Two groups worth knowing about:

- **`test_contrast.py`** parses the stylesheet and asserts WCAG ratios for every
  theme pair — including secondary text *on the progress fill*, a combination that
  is easy to get wrong and impossible to spot by eye.
- **`test_app.py`** asserts the no-persistence guarantee: no credentials reach
  disk, and dropping a job removes its directory.

---

## Legal

VYBE is a tool. Downloading copyrighted material you do not have the right to
download may be illegal where you live. Use it for content you own or that is
freely licensed. You are responsible for how you run it.

## Licence

MIT, inherited from SpotTube. See [LICENSE](LICENSE).
