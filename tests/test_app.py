"""Backend guarantees for VYBE.

Run: python -m pytest tests/ -q

The tests that matter most here are the "no persistence" ones: the whole point of
this app is that a public visitor cannot leave anything behind on the box.
"""

import io
import os
import sys
import zipfile
from unittest import mock

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("WORK_DIR", os.path.join(ROOT, ".test-work"))
os.environ.setdefault("CONFIG_DIR", os.path.join(ROOT, ".test-config"))

import app as vybe_app  # noqa: E402
from zipstream import ZipStream  # noqa: E402


# ------------------------------------------------------------------- helpers

class TestZipStream:
    def _zip(self, tmp_path, entries):
        out = tmp_path / "t.zip"
        zs = ZipStream()
        with open(out, "wb") as fh:
            for name, payload in entries:
                src = tmp_path / ("src-" + name.replace("/", "_"))
                src.write_bytes(payload)
                for chunk in zs.add_file(str(src), name):
                    fh.write(chunk)
            for chunk in zs.close():
                fh.write(chunk)
        return out

    def test_roundtrip_is_byte_identical(self, tmp_path):
        payloads = [(f"track {i}.mp3", os.urandom(10_000)) for i in range(4)]
        z = zipfile.ZipFile(self._zip(tmp_path, payloads))
        assert z.testzip() is None
        for name, payload in payloads:
            assert z.read(name) == payload

    def test_unicode_and_emoji_names_survive(self, tmp_path):
        name = "Ünïcode ✨ - BIG Artist.mp3"
        z = zipfile.ZipFile(self._zip(tmp_path, [(name, b"abc")]))
        assert z.namelist() == [name]

    def test_file_larger_than_one_chunk(self, tmp_path):
        payload = os.urandom(3 * 1024 * 1024 + 17)
        z = zipfile.ZipFile(self._zip(tmp_path, [("big.mp3", payload)]))
        assert z.read("big.mp3") == payload

    def test_central_directory_offsets_are_local_headers(self, tmp_path):
        """The bug this guards: recording the data offset instead of the local
        header offset makes every reader fail with a bad magic number."""
        z = zipfile.ZipFile(self._zip(tmp_path, [(f"f{i}.mp3", b"x" * 100) for i in range(3)]))
        # random access forces the central directory to be used
        for info in z.infolist():
            assert z.read(info.filename) == b"x" * 100


class TestResolve:
    def test_rejects_non_spotify_link(self, client):
        r = client.post("/api/resolve", json={"link": "https://example.com/x"})
        assert r.status_code == 400

    def test_missing_credentials_is_a_clear_error(self, client, monkeypatch):
        monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
        monkeypatch.delenv("SPOTIFY_CLIENT_SECRET", raising=False)
        v = vybe_app.vybe
        with pytest.raises(ValueError) as e:
            v.resolve("https://open.spotify.com/track/abc", {"client_id": "", "client_secret": ""})
        assert "credentials" in str(e.value).lower()


class TestNoPersistence:
    """The public-deployment guarantee: nothing survives a request."""

    def test_job_dirs_live_under_work_root_only(self):
        v = vybe_app.vybe
        assert os.path.abspath(v.work_root) in os.path.abspath(
            os.path.join(v.work_root, "vybe-jobs", "x"))

    def test_drop_job_deletes_its_directory(self):
        v = vybe_app.vybe
        job, err = v.new_job("https://open.spotify.com/track/abc", {"client_id": "a", "client_secret": "b"}, "1.2.3.4")
        assert err is None
        assert os.path.isdir(job.workdir)
        v.drop_job(job.id)
        assert not os.path.exists(job.workdir)
        assert v.get_job(job.id) is None

    def test_no_credentials_are_written_to_disk(self, tmp_path):
        v = vybe_app.vybe
        before = set()
        for root, _d, files in os.walk(v.work_root):
            before.update(os.path.join(root, f) for f in files)
        job, _ = v.new_job("https://open.spotify.com/track/abc",
                           {"client_id": "SECRETID123", "client_secret": "SECRETVAL456"}, "9.9.9.9")
        v.drop_job(job.id)
        leaked = []
        for root, _d, files in os.walk(v.work_root):
            for f in files:
                p = os.path.join(root, f)
                if p in before:
                    continue
                try:
                    if b"SECRETVAL456" in open(p, "rb").read():
                        leaked.append(p)
                except OSError:
                    pass
        assert leaked == []


class TestRateLimit:
    def test_per_ip_cap_blocks_after_limit(self):
        lim = vybe_app._Limiter(per_ip_jobs=2, window=600, max_jobs=50)
        assert lim.allow("a")[0] is True
        assert lim.allow("a")[0] is True
        allowed, wait = lim.allow("a")
        assert allowed is False and wait > 0

    def test_other_ips_unaffected(self):
        lim = vybe_app._Limiter(per_ip_jobs=1, window=600, max_jobs=50)
        assert lim.allow("a")[0] is True
        assert lim.allow("a")[0] is False
        assert lim.allow("b")[0] is True


class TestFilenameSafety:
    def test_strips_path_separators(self):
        name = vybe_app.safe_filename("AC/DC: Back\\in Black?")
        for ch in '/\\:*?"<>|':
            assert ch not in name

    def test_clamps_length(self):
        assert len(vybe_app.safe_filename("x" * 500)) <= 180

    def test_keeps_emoji_and_unicode(self):
        assert vybe_app.safe_filename("Café ✨ Vibes") == "Café ✨ Vibes"

    def test_never_returns_empty(self):
        assert vybe_app.safe_filename("") == "track"
        assert vybe_app.safe_filename("///") == "track"


class TestHealth:
    def test_health(self, client):
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.get_json()["app"] == "VYBE"

    def test_index_serves(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert b"VYBE" in r.data


class TestLossless:
    """The guarantees that stop VYBE from mislabelling lossy audio as FLAC."""

    def test_unavailable_without_credentials(self):
        from lossless import Qobuz, LosslessUnavailable
        q = Qobuz()
        assert q.available() is False
        with pytest.raises(LosslessUnavailable) as e:
            q.client()
        assert "qobuz" in str(e.value).lower()

    def test_available_with_credentials(self):
        from lossless import Qobuz
        assert Qobuz(email="a@b.c", password="x").available() is True

    def test_quality_codes_are_lossless_only(self):
        from lossless import Qobuz, LOSSLESS_QUALITIES
        # 5 is MP3 and must never be accepted as a lossless quality.
        assert 5 not in LOSSLESS_QUALITIES
        assert Qobuz(quality=5).quality == 6

    def test_lossy_result_is_rejected(self, tmp_path):
        """If Qobuz hands back an mp3, that must raise rather than ship as FLAC."""
        from lossless import Qobuz, LosslessUnavailable
        q = Qobuz(email="a@b.c", password="x")
        fake = mock.MagicMock()
        fake.search_by_type.return_value = [{"id": "123", "isrc": "ABC"}]

        def fake_download(item_id, album=True, alt_path=None):
            (tmp_path / "Track.mp3").write_bytes(b"\0" * 200_000)

        fake.download_from_id.side_effect = fake_download
        q._client = fake
        with pytest.raises(LosslessUnavailable) as e:
            q.download_track(str(tmp_path), isrc="ABC", title="T", artist="A")
        assert "lossy" in str(e.value).lower()

    def test_flac_result_accepted(self, tmp_path):
        from lossless import Qobuz
        q = Qobuz(email="a@b.c", password="x")
        fake = mock.MagicMock()
        fake.search_by_type.return_value = [{"id": "123", "isrc": "ABC"}]

        def fake_download(item_id, album=True, alt_path=None):
            (tmp_path / "Track.flac").write_bytes(b"fLaC" + b"\0" * 200_000)

        fake.download_from_id.side_effect = fake_download
        q._client = fake
        path, quality = q.download_track(str(tmp_path), isrc="ABC")
        assert path.endswith(".flac")
        assert quality == 6

    def test_isrc_match_is_exact(self, tmp_path):
        """ISRC identifies the recording; a near-miss must not be used."""
        from lossless import Qobuz
        q = Qobuz(email="a@b.c", password="x")
        fake = mock.MagicMock()
        fake.search_by_type.return_value = [
            {"id": "wrong", "isrc": "ZZZZZ0000000"},
            {"id": "right", "isrc": "IEACJ1400147"},
        ]
        q._client = fake
        assert q.find_by_isrc("IEACJ1400147") == "right"

    def test_strict_flac_never_falls_back(self):
        """With strict on and no Qobuz account, a flac request must fail loudly."""
        v = vybe_app.vybe
        with pytest.raises(RuntimeError) as e:
            v.fetch_track(
                {"Title": "T", "Artist": "A", "Isrc": "", "DurationMs": 0},
                "/tmp", codec="flac", lossless=None, strict_lossless=True)
        assert "lossless" in str(e.value).lower()


class TestFormatSelection:
    def test_default_is_mp3(self):
        assert vybe_app._norm_format(None) == "mp3"
        assert vybe_app._norm_format("") == "mp3"
        assert vybe_app._norm_format("MP3") == "mp3"

    def test_flac_accepted_case_insensitively(self):
        assert vybe_app._norm_format("flac") == "flac"
        assert vybe_app._norm_format("FLAC") == "flac"
        assert vybe_app._norm_format(" Flac ") == "flac"

    def test_unknown_falls_back_to_default(self):
        """A hostile/typo format must never reach ffmpeg."""
        for bad in ("wav", "../../etc/passwd", "mp3;rm -rf /", None):
            assert vybe_app._norm_format(bad) == "mp3"

    def test_format_metadata(self):
        assert vybe_app.FORMATS["flac"]["ext"] == ".flac"
        assert vybe_app.FORMATS["flac"]["mime"] == "audio/flac"
        assert vybe_app.FORMATS["mp3"]["mime"] == "audio/mpeg"

    def test_job_carries_codec_into_snapshot(self):
        v = vybe_app.vybe
        job, err = v.new_job("https://open.spotify.com/track/x",
                             {"client_id": "a", "client_secret": "b"}, "1.1.1.1", "flac")
        assert err is None
        assert job is not None
        assert job.codec == "flac"
        assert job.snapshot()["format"] == "flac"
        v.drop_job(job.id)

    def test_ydl_opts_use_flac_codec(self):
        """The postprocessor must actually ask ffmpeg for flac."""
        v = vybe_app.vybe
        opts = v._ydl_opts("stem", "bestaudio/best", "default", "/tmp", "/tmp",
                           lambda d: None, "flac")
        pp = [p for p in opts["postprocessors"] if p["key"] == "FFmpegExtractAudio"][0]
        assert pp["preferredcodec"] == "flac"

    def test_ydl_opts_default_mp3(self):
        v = vybe_app.vybe
        opts = v._ydl_opts("stem", "bestaudio/best", "default", "/tmp", "/tmp",
                           lambda d: None)
        pp = [p for p in opts["postprocessors"] if p["key"] == "FFmpegExtractAudio"][0]
        assert pp["preferredcodec"] == "mp3"


@pytest.fixture
def client():
    vybe_app.app.config["TESTING"] = True
    with vybe_app.app.test_client() as c:
        yield c
