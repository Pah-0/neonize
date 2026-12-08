import os
import platform
import re

import pytest

from neonize.download import (
    __WEBPRS_VERSION__,
    find_webp_rs,
    webp_rs_asset_name,
    webp_rs_path,
)
from neonize.utils import sticker as sticker_mod
from neonize.utils.ffmpeg import (
    _webp_rs_encode_with,
    _webp_rs_probe_with,
    _webp_rs_set_exif,
    _webp_rs_wanted,
)
from neonize.utils.platform import arch_normalizer
from neonize.utils.sticker import (
    FINAL_STICKER_LIMIT,
    MAX_STICKER_SIZE,
    WWEBP_RS_STICKER_BUDGET,
    _max_sticker_size,
)


def test_arch_normalizer():
    assert arch_normalizer("aarch64") == "arm64"
    assert arch_normalizer("x86_64") == "amd64"


def test_webp_rs_asset_name_shape(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    assert webp_rs_asset_name() == "wwebp-rs-linux-amd64"


def test_webp_rs_path_is_versioned():
    path = webp_rs_path()
    assert path.name.startswith(f"wwebp-rs-{__WEBPRS_VERSION__}-")
    assert webp_rs_path(versioned=False).name == webp_rs_asset_name()


def test_find_webp_rs_env_override(tmp_path, monkeypatch):
    exe = tmp_path / "webp-rs"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setenv("NEONIZE_WWEBP_RS_PATH", str(exe))
    assert find_webp_rs() == exe


def test_find_webp_rs_env_override_must_be_executable(tmp_path, monkeypatch):
    exe = tmp_path / "webp-rs"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o644)
    monkeypatch.setenv("NEONIZE_WWEBP_RS_PATH", str(exe))
    monkeypatch.delenv("WEBP_RS_PATH", raising=False)
    found = find_webp_rs()
    # Falls through to package/PATH candidates (usually none in CI).
    assert found != exe
    assert found is None or re.match(r"wwebp-rs(-.*)?$", found.name)


def test_webp_rs_asset_name_386_and_arm(monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    for machine, expected in (("i686", "wwebp-rs-linux-386"), ("armv7l", "wwebp-rs-linux-arm")):
        monkeypatch.setattr(platform, "machine", lambda m=machine: m)
        assert webp_rs_asset_name() == expected


def test_webp_rs_wanted_gate():
    # Animated encodes (libwebp_anim mode or plain animated video)
    # take the parallel path; explicit still encodes do not.
    assert _webp_rs_wanted(animated_gif=True, animated=False)
    assert _webp_rs_wanted(animated_gif=False, animated=True)
    assert _webp_rs_wanted(animated_gif=True, animated=True)
    assert not _webp_rs_wanted(animated_gif=False, animated=False)


def _fake_binary(tmp_path, body):
    exe = tmp_path / "wwebp-rs-fake"
    exe.write_text("#!/bin/sh\n" + body)
    exe.chmod(0o755)
    return exe


def test_wwebp_rs_sticker_budget(monkeypatch):
    # M2-NOTES budget layers: final limit 950,000 minus the ~398 B
    # lossless EXIF record. The runtime helper re-checks after a
    # first-use download, so it rises above the import-time tiers.
    assert FINAL_STICKER_LIMIT == 950_000
    assert WWEBP_RS_STICKER_BUDGET == 949_602
    assert MAX_STICKER_SIZE in (949_602, 512_000)
    # wwebp-rs set-exif is the only lossless EXIF writer now.
    assert not hasattr(sticker_mod, "WEBPMUX_IS_AVAILABLE")
    assert not hasattr(sticker_mod, "webpmux_is_installed")

    monkeypatch.setattr(sticker_mod, "_ensure_webp_rs", lambda: "/fake/wwebp-rs")
    assert _max_sticker_size() == 949_602

    monkeypatch.setattr(sticker_mod, "_ensure_webp_rs", lambda: None)
    assert _max_sticker_size() == 512_000


@pytest.mark.skipif(os.name == "nt", reason="fake binary is a shell script")
def test_webp_rs_encode_with_fake_binary(tmp_path):
    log = tmp_path / "calls.log"
    exe = _fake_binary(
        tmp_path,
        f"echo \"$@\" >> {log}\nprintf 'RIFF....WEBPfake-sticker'\n",
    )
    out = _webp_rs_encode_with(
        str(exe),
        "input.mp4",
        quality=75,
        min_quality=30,
        compression_level=4,
        enforce_not_broken=False,
        enforce_full_duration=True,
        max_bytes=512000,
        max_seconds=10,
        exif=b"exif-bytes",
    )
    assert out is not None and out.startswith(b"RIFF")
    calls = log.read_text()
    assert "encode" in calls
    assert "--enforce-full-duration" in calls
    assert "--exif" in calls


@pytest.mark.skipif(os.name == "nt", reason="fake binary is a shell script")
def test_webp_rs_encode_fallbacks(tmp_path):
    log = tmp_path / "calls.log"
    exe = _fake_binary(tmp_path, f"echo called >> {log}\nexit 3\n")
    kwargs = dict(
        quality=75,
        min_quality=30,
        enforce_not_broken=True,
        enforce_full_duration=False,
        max_bytes=512000,
        max_seconds=10,
    )
    # Nonzero exit -> caller falls back to ffmpeg.
    assert _webp_rs_encode_with(str(exe), "in.mp4", compression_level=4, **kwargs) is None
    # compression_level != 4 -> binary is not even invoked.
    log.unlink(missing_ok=True)
    assert _webp_rs_encode_with(str(exe), "in.mp4", compression_level=6, **kwargs) is None
    assert not log.exists()


@pytest.mark.skipif(os.name == "nt", reason="fake binary is a shell script")
def test_webp_rs_set_exif_fake_binary(tmp_path):
    # Fake set-exif: concatenate input + exif into the output file.
    body = (
        'while [ $# -gt 0 ]; do case "$1" in '
        "--input) IN=$2; shift 2;; "
        "--exif-file) EX=$2; shift 2;; "
        "--output) OUT=$2; shift 2;; "
        "*) shift;; esac; done\n"
        'cat "$IN" "$EX" > "$OUT"\n'
    )
    exe = _fake_binary(tmp_path, body)
    assert _webp_rs_set_exif(str(exe), b"RIFFdata", b"EXIF") == b"RIFFdataEXIF"
    bad = _fake_binary(tmp_path, "exit 2\n")
    assert _webp_rs_set_exif(str(bad), b"RIFFdata", b"EXIF") is None


@pytest.mark.skipif(os.name == "nt", reason="fake binary is a shell script")
def test_webp_rs_probe_with_fake_binary(tmp_path):
    exe = _fake_binary(tmp_path, "printf '{\"duration\": 4.5}'\n")
    assert _webp_rs_probe_with(str(exe), "in.mp4") == 4.5
    bad = _fake_binary(tmp_path, "echo nope >&2\nexit 1\n")
    assert _webp_rs_probe_with(str(bad), "in.mp4") is None
