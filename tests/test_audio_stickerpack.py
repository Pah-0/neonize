import asyncio
import hashlib
import io
from types import SimpleNamespace

import pytest
from PIL import Image

import neonize.aioze.client as aioze_client_mod
import neonize.client as client_mod
from neonize.aioze.client import NewAClient
from neonize.client import NewClient

FAKE_OGG = b"OggS" + b"\x00" * 100
FAKE_WAVEFORM = bytes([50] * 64)


def _webp_bytes(color=(255, 0, 0, 255)):
    buf = io.BytesIO()
    Image.new("RGBA", (512, 512), color).save(buf, format="WEBP")
    return buf.getvalue()


def _fake_upload(binary, media_type=None):
    return SimpleNamespace(
        url="https://example.invalid/media",
        FileSHA256=hashlib.sha256(binary).digest(),
        DirectPath="/media/path",
        FileEncSHA256=b"e" * 32,
        FileLength=len(binary),
        MediaKey=b"k" * 32,
    )


async def _fake_upload_async(binary, media_type=None):
    return _fake_upload(binary, media_type)


def _bare_sync_client(monkeypatch):
    captured = {"zip": {}, "prepared_audios": []}
    client = NewClient.__new__(NewClient)
    client.upload = _fake_upload

    def fake_prepare(audio, max_seconds=10.0, max_bytes=None):
        captured["prepared_audios"].append(audio)
        return FAKE_OGG, FAKE_WAVEFORM, 3

    client._prepare_sticker_audio = fake_prepare

    def fake_zip(zip_dict):
        captured["zip"].update(zip_dict)
        return b"PK\x03\x04fake-zip"

    monkeypatch.setattr(client_mod, "prepare_zip_file_content", fake_zip)
    return client, captured


def _bare_async_client(monkeypatch):
    captured = {"zip": {}, "prepared_audios": []}
    client = NewAClient.__new__(NewAClient)
    client.upload = _fake_upload_async

    async def fake_prepare(audio, max_seconds=10.0, max_bytes=None):
        captured["prepared_audios"].append(audio)
        return FAKE_OGG, FAKE_WAVEFORM, 3

    client._prepare_sticker_audio = fake_prepare

    def fake_zip(zip_dict):
        captured["zip"].update(zip_dict)
        return b"PK\x03\x04fake-zip"

    monkeypatch.setattr(aioze_client_mod, "prepare_zip_file_content", fake_zip)
    return client, captured


def test_audio_pack_wraps_and_bundles_sound(monkeypatch):
    client, captured = _bare_sync_client(monkeypatch)
    stickers = [[_webp_bytes(), False], [_webp_bytes((0, 0, 255, 255)), False]]

    msg = client._process_single_audio_pack(stickers, [b"raw-audio", None], "Pack")

    assert msg.HasField("audioStickerPackMessage")
    pack = msg.audioStickerPackMessage.message.stickerPackMessage
    assert pack.name == "Pack"
    assert len(pack.stickers) == 2

    audio = pack.stickers[0].audio
    assert pack.stickers[0].HasField("audio")
    assert audio.fileName.endswith(".opus")
    assert audio.fileSHA256 == hashlib.sha256(FAKE_OGG).digest()
    assert audio.mimetype == "audio/ogg; codecs=opus"
    assert audio.waveform == FAKE_WAVEFORM
    assert captured["zip"][audio.fileName] == FAKE_OGG

    # Silent sticker carries no sound, and only the sounding sticker's
    # audio was prepared.
    assert not pack.stickers[1].HasField("audio")
    assert captured["prepared_audios"] == [b"raw-audio"]

    # Pack ZIP: 2 webp stickers + 1 opus sound + tray icon, and the
    # advertised pack size accounts for the sound bytes.
    assert len(captured["zip"]) == 4
    assert pack.stickerPackSize == sum(len(v) for v in captured["zip"].values())


def test_plain_pack_unchanged(monkeypatch):
    # Regression guard: the pre-existing pack path must not wrap in
    # audioStickerPackMessage, attach sounds, or bundle audio files.
    client, captured = _bare_sync_client(monkeypatch)
    stickers = [[_webp_bytes(), False], [_webp_bytes(), False]]

    msg = client._process_single_pack(stickers, "Pack")

    assert msg.HasField("stickerPackMessage")
    assert not msg.HasField("audioStickerPackMessage")
    pack = msg.stickerPackMessage
    assert all(not sticker.HasField("audio") for sticker in pack.stickers)
    assert not any(name.endswith(".opus") for name in captured["zip"])
    assert captured["prepared_audios"] == []


def test_build_audio_pack_validation(monkeypatch):
    client, _captured = _bare_sync_client(monkeypatch)

    with pytest.raises(ValueError, match="aligned by index"):
        client.build_audio_stickerpack_message([b"one-file"], [])
    with pytest.raises(ValueError, match="aligned by index"):
        client.build_audio_stickerpack_message([b"one-file"], None)
    with pytest.raises(ValueError, match="audio_max_seconds"):
        client.build_audio_stickerpack_message([b"one-file"], [b"sound"], audio_max_seconds=11)
    with pytest.raises(ValueError, match="audio_max_seconds"):
        client.build_audio_stickerpack_message([b"one-file"], [b"sound"], audio_max_seconds=0)


def test_prepare_sticker_audio_size_limit(monkeypatch):
    class FakeFFmpeg:
        def __init__(self, data):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def trim_audio(self, duration):
            return b"x" * 300_000

        def waveform(self, duration):
            return b"w" * 64, 1

    monkeypatch.setattr(client_mod, "FFmpeg", FakeFFmpeg)
    client = NewClient.__new__(NewClient)

    with pytest.raises(ValueError, match="256-byte|262144"):
        client._prepare_sticker_audio(b"raw", 10.0, max_bytes=256 * 1024)

    # Without a limit (how single audio stickers call it) oversized audio
    # is not newly rejected.
    ogg, _waveform, seconds = client._prepare_sticker_audio(b"raw", 10.0)
    assert len(ogg) == 300_000
    assert seconds == 1


def test_async_audio_pack_wraps_and_bundles_sound(monkeypatch):
    client, captured = _bare_async_client(monkeypatch)
    stickers = [[_webp_bytes(), False]]

    msg = asyncio.run(client._process_single_audio_pack(stickers, [b"raw-audio"], "Pack"))

    assert msg.HasField("audioStickerPackMessage")
    pack = msg.audioStickerPackMessage.message.stickerPackMessage
    assert pack.stickers[0].HasField("audio")
    assert captured["zip"][pack.stickers[0].audio.fileName] == FAKE_OGG


def test_async_build_audio_pack_validation(monkeypatch):
    client, _captured = _bare_async_client(monkeypatch)

    with pytest.raises(ValueError, match="aligned by index"):
        asyncio.run(client.build_audio_stickerpack_message([b"one-file"], []))
