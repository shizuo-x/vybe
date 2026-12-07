"""Lossless resolution via a user-supplied Qobuz account.

Why this module exists
----------------------
YouTube has no lossless source: the best it serves is opus ~134k. Choosing "flac"
against YouTube can only ever *re-wrap lossy audio*. That is not a real FLAC.

Genuine lossless requires a lossless provider. This module pulls from Qobuz using
the **visitor's own subscription**, matched by ISRC rather than by fuzzy title
search, so the right recording is chosen exactly.

Design rules this file obeys
----------------------------
1. No account is bundled. Qobuz email/password (or a token) come from the caller
   and are never written to disk.
2. If no Qobuz credentials are supplied, this module declines rather than
   silently falling back to a lossy source and calling it FLAC.
3. Only 16/44.1 ("6") or better is acceptable. A 320k mp3 is a hard failure here,
   because shipping it as FLAC would be a lie.
"""

import os
import glob
import logging

# Qobuz quality ids (verified against qobuz_dl/core.py QUALITIES).
QUALITY_CD = 6       # 16 bit / 44.1 kHz  -- real CD-quality lossless
QUALITY_HIRES = 7    # 24 bit / <96 kHz
QUALITY_MAX = 27     # 24 bit / >96 kHz
LOSSLESS_QUALITIES = {QUALITY_CD, QUALITY_HIRES, QUALITY_MAX}

DEFAULT_QUALITY = QUALITY_CD


class LosslessUnavailable(RuntimeError):
    """No lossless source could be used for this request."""


def _log():
    return logging.getLogger("vybe.lossless")


class Qobuz:
    """Thin wrapper around qobuz-dl used as a library."""

    def __init__(self, email=None, password=None, app_id=None, secret=None,
                 quality=DEFAULT_QUALITY):
        self.email = email
        self.password = password
        self.app_id = app_id
        self.secret = secret
        self.quality = quality if quality in LOSSLESS_QUALITIES else DEFAULT_QUALITY
        self._client = None

    # -- auth -------------------------------------------------------------

    def available(self):
        """True when the caller supplied enough to authenticate."""
        return bool((self.email and self.password) or (self.app_id and self.secret))

    def client(self):
        """Build an authenticated QobuzDL, or raise LosslessUnavailable."""
        if self._client is not None:
            return self._client
        if not self.available():
            raise LosslessUnavailable(
                "Qobuz account required for real FLAC. Add your Qobuz email and "
                "password in settings — a YouTube source cannot give lossless audio."
            )
        try:
            from qobuz_dl.core import QobuzDL
        except ImportError as e:  # pragma: no cover - dependency missing
            raise LosslessUnavailable(f"qobuz-dl not installed: {e}") from e

        cli = QobuzDL(
            directory=".",
            quality=self.quality,
            embed_art=True,
            no_m3u_for_playlists=True,
            ignore_singles_eps=False,
        )
        # get_tokens sets self.app_id (str) and self.secrets (list of strings).
        cli.get_tokens()
        try:
            cli.initialize_client(self.email, self.password, cli.app_id, cli.secrets)
        except Exception as e:
            raise LosslessUnavailable(f"Qobuz login failed: {e}") from e
        self._client = cli
        return cli

    # -- search -----------------------------------------------------------

    def find_by_isrc(self, isrc):
        """Return a Qobuz track id for an ISRC, or None."""
        if not isrc:
            return None
        cli = self.client()
        try:
            results = cli.search_by_type(f'"{isrc}"', "track", limit=5) or []
        except TypeError:
            # older signature without limit
            results = cli.search_by_type(f'"{isrc}"', "track") or []
        except Exception as e:
            _log().warning(f"isrc search failed for {isrc}: {e}")
            return None

        for item in results:
            # Only trust an exact ISRC hit: ISRC uniquely identifies the recording.
            if (item.get("isrc") or "").upper() == isrc.upper():
                return item.get("id") or (item.get("maximum_bit_depth") and item.get("id"))
        # Some payloads omit isrc on the search row; accept a single confident hit.
        if len(results) == 1 and results[0].get("id"):
            return results[0]["id"]
        return None

    def find_by_text(self, title, artist):
        """Fallback: title + artist search, best-effort."""
        cli = self.client()
        query = f"{artist} {title}".strip()
        try:
            results = cli.search_by_type(query, "track", limit=5) or []
        except Exception as e:
            _log().warning(f"text search failed for {query}: {e}")
            return None
        return results[0].get("id") if results else None

    # -- download ---------------------------------------------------------

    def download_track(self, out_dir, isrc=None, title=None, artist=None):
        """Download one lossless track into out_dir. Returns (path, quality_id).

        Raises LosslessUnavailable if only a lossy copy could be obtained -- this
        module must never hand back an mp3 dressed up as FLAC.
        """
        cli = self.client()
        track_id = self.find_by_isrc(isrc) if isrc else None
        if not track_id:
            track_id = self.find_by_text(title or "", artist or "")
        if not track_id:
            raise LosslessUnavailable("this track is not available on Qobuz")

        before = set(glob.glob(os.path.join(out_dir, "**", "*"), recursive=True))
        try:
            cli.directory = out_dir
            # album=False => treat item_id as a single track, not a release.
            cli.download_from_id(track_id, album=False)
        except Exception as e:
            raise LosslessUnavailable(f"Qobuz download failed: {e}") from e

        after = set(glob.glob(os.path.join(out_dir, "**", "*"), recursive=True))
        new = [p for p in (after - before)
               if os.path.isfile(p) and not p.endswith((".part", ".tmp"))]
        flacs = [p for p in new if p.lower().endswith(".flac")]
        if not flacs:
            # A 320k mp3 means the account had no lossless entitlement. Refuse it.
            raise LosslessUnavailable(
                "Qobuz returned a lossy file — your account may not include "
                "lossless streaming."
            )
        return flacs[0], self.quality
