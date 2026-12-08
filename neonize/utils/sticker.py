import asyncio
import json
import os
import tempfile
import threading
import uuid
from io import BytesIO

import magic
from PIL import Image, ImageSequence

from ..exc import ConvertStickerError
from .calc import auto_sticker, original_sticker
from .ffmpeg import AFFmpeg, FFmpeg, _ensure_webp_rs, _webp_rs_set_exif
from .iofile import (
    TemporaryFile,
    get_bytes_from_name_or_url,
    get_bytes_from_name_or_url_async,
)
from .platform import is_executable_installed


def add_exif(name: str = "", packname: str = "") -> bytes:
    """
    Adds EXIF metadata to a sticker pack.

    :param name: Name of the sticker pack, defaults to an empty string.
    :type name: str, optional
    :param packname: Publisher of the sticker pack, defaults to an empty string.
    :type packname: str, optional
    :return: Byte array containing the EXIF metadata.
    :rtype: bytes
    """
    json_data = {
        "sticker-pack-id": "com.snowcorp.stickerly.android.stickercontentprovider b5e7275f-f1de-4137-961f-57becfad34f2",
        "sticker-pack-name": name,
        "sticker-pack-publisher": packname,
        "android-app-store-link": "https://play.google.com/store/apps/details?id=com.marsvard.stickermakerforwhatsapp",
        "ios-app-store-link": "https://itunes.apple.com/app/sticker-maker-studio/id1443326857",
    }

    exif_attr = bytes.fromhex("49 49 2A 00 08 00 00 00 01 00 41 57 07 00 00 00 00 00 16 00 00 00")
    json_buffer = json.dumps(json_data).encode("utf-8")
    exif = exif_attr + json_buffer
    exif_length = len(json_buffer)
    exif = exif[:14] + exif_length.to_bytes(4, "little") + exif[18:]
    return exif


def webpmux_is_installed():
    return is_executable_installed("webpmux")


def _webp_rs_present() -> bool:
    """An already-present wwebp-rs binary, without downloading one."""
    try:
        from ..download import find_webp_rs

        return find_webp_rs() is not None
    except Exception:  # noqa: BLE001
        return False


# At import time we only look (never download): if neither exif
# writer is present, encodes stay within the conservative cap.
WWEBP_RS_IS_AVAILABLE = _webp_rs_present()
WEBPMUX_IS_AVAILABLE = webpmux_is_installed()
MAX_STICKER_SIZE = 712000 if (WEBPMUX_IS_AVAILABLE or WWEBP_RS_IS_AVAILABLE) else 512000


def _write_exif_webp_rs(sticker: bytes, exif: bytes) -> bytes | None:
    """Embed EXIF via wwebp-rs `set-exif` (downloads the binary if
    needed); None when unavailable so callers use webpmux/PIL."""
    binary = _ensure_webp_rs()
    return _webp_rs_set_exif(binary, sticker, exif) if binary else None


async def aio_convert_to_sticker(
    file: bytes,
    name="",
    packname="",
    enforce_not_broken=False,
    animated_gif=False,
    is_webm=False,
    quality=75,
    compression_level=4,
    enforce_full_duration=False,
    min_quality=30,
    trim: float = 0,
):
    async with AFFmpeg(file) as ffmpeg:
        sticker = await ffmpeg.cv_to_webp(
            enforce_not_broken=enforce_not_broken,
            animated_gif=animated_gif,
            max_sticker_size=MAX_STICKER_SIZE,
            is_webm=is_webm,
            quality=quality,
            compression_level=compression_level,
            enforce_full_duration=enforce_full_duration,
            min_quality=min_quality,
            trim=trim,
            exif=add_exif(name, packname),
        )
        saved_exif = getattr(ffmpeg, "exif_embedded", False)
    if saved_exif:
        return sticker, True
    # Encode went through ffmpeg (or wwebp-rs without exif): write
    # the EXIF with wwebp-rs set-exif when available, else webpmux.
    buf = await asyncio.to_thread(
        _write_exif_webp_rs, sticker, add_exif(name=name, packname=packname)
    )
    if buf is not None:
        return buf, True
    if not WEBPMUX_IS_AVAILABLE:
        return sticker, False

    exif_filename = TemporaryFile(prefix=None, touch=False).__enter__()
    with open(exif_filename.path, "wb") as file:
        file.write(add_exif(name=name, packname=packname))
    temp = tempfile.gettempdir() + "/" + f"{uuid.uuid4()}" + ".webp"
    async with AFFmpeg(sticker) as ffmpeg:
        cmd = [
            "webpmux",
            "-set",
            "exif",
            f"{exif_filename.path}",
            ffmpeg.filepath,
            "-o",
            temp,
        ]
        await ffmpeg.call(cmd)
    exif_filename.__exit__(None, None, None)
    with open(temp, "rb") as file:
        buf = file.read()
    os.remove(temp)
    return buf, True


async def aio_add_exif_to_sticker(sticker, name, packname):
    buf = await asyncio.to_thread(
        _write_exif_webp_rs, sticker, add_exif(name=name, packname=packname)
    )
    if buf is not None:
        return buf
    if not WEBPMUX_IS_AVAILABLE:
        return None
    exif_filename = TemporaryFile(prefix=None, touch=False).__enter__()
    with open(exif_filename.path, "wb") as file:
        file.write(add_exif(name=name, packname=packname))
    temp = tempfile.gettempdir() + "/" + f"{uuid.uuid4()}" + ".webp"
    async with AFFmpeg(sticker) as ffmpeg:
        cmd = [
            "webpmux",
            "-set",
            "exif",
            f"{exif_filename.path}",
            ffmpeg.filepath,
            "-o",
            temp,
        ]
        await ffmpeg.call(cmd)
    exif_filename.__exit__(None, None, None)
    with open(temp, "rb") as file:
        buf = file.read()
    os.remove(temp)
    return buf


def convert_to_sticker(
    file: bytes,
    name="",
    packname="",
    enforce_not_broken=False,
    animated_gif=False,
    is_webm=False,
    quality=75,
    compression_level=4,
    enforce_full_duration=False,
    min_quality=30,
    trim: float = 0,
):
    with FFmpeg(file) as ffmpeg:
        sticker = ffmpeg.cv_to_webp(
            enforce_not_broken=enforce_not_broken,
            animated_gif=animated_gif,
            max_sticker_size=MAX_STICKER_SIZE,
            is_webm=is_webm,
            quality=quality,
            compression_level=compression_level,
            enforce_full_duration=enforce_full_duration,
            min_quality=min_quality,
            trim=trim,
            exif=add_exif(name, packname),
        )
        saved_exif = getattr(ffmpeg, "exif_embedded", False)
    if saved_exif:
        return sticker, True
    # Encode went through ffmpeg (or wwebp-rs without exif): write
    # the EXIF with wwebp-rs set-exif when available, else webpmux.
    buf = _write_exif_webp_rs(sticker, add_exif(name=name, packname=packname))
    if buf is not None:
        return buf, True
    if not WEBPMUX_IS_AVAILABLE:
        return sticker, False

    exif_filename = TemporaryFile(prefix=None, touch=False).__enter__()
    with open(exif_filename.path, "wb") as file:
        file.write(add_exif(name=name, packname=packname))
    temp = tempfile.gettempdir() + "/" + f"{uuid.uuid4()}" + ".webp"
    with FFmpeg(sticker) as ffmpeg:
        cmd = [
            "webpmux",
            "-set",
            "exif",
            f"{exif_filename.path}",
            ffmpeg.filepath,
            "-o",
            temp,
        ]
        ffmpeg.call(cmd)
    exif_filename.__exit__(None, None, None)
    with open(temp, "rb") as file:
        buf = file.read()
    os.remove(temp)
    return buf, True


def add_exif_to_sticker(sticker, name, packname):
    buf = _write_exif_webp_rs(sticker, add_exif(name=name, packname=packname))
    if buf is not None:
        return buf
    if not WEBPMUX_IS_AVAILABLE:
        return None
    exif_filename = TemporaryFile(prefix=None, touch=False).__enter__()
    with open(exif_filename.path, "wb") as file:
        file.write(add_exif(name=name, packname=packname))
    temp = tempfile.gettempdir() + "/" + f"{uuid.uuid4()}" + ".webp"
    with FFmpeg(sticker) as ffmpeg:
        cmd = [
            "webpmux",
            "-set",
            "exif",
            f"{exif_filename.path}",
            ffmpeg.filepath,
            "-o",
            temp,
        ]
        ffmpeg.call(cmd)
    exif_filename.__exit__(None, None, None)
    with open(temp, "rb") as file:
        buf = file.read()
    os.remove(temp)
    return buf


astick_sem = asyncio.Semaphore(20)


async def aio_convert_to_webp(
    sticker,
    name,
    packname,
    crop=False,
    passthrough=True,
    transparent=False,
    quality=75,
    compression_level=4,
    enforce_full_duration=False,
    min_quality=30,
    trim: float = 0,
):
    sticker = await get_bytes_from_name_or_url_async(sticker)
    animated = is_webm = is_image = saved_exif = stk = False
    mime = magic.from_buffer(sticker, mime=True)
    if mime == "image/webp":
        io_save = BytesIO(sticker)
        img = Image.open(io_save)
        if len(ImageSequence.all_frames(img)) < 2:
            is_image = True
    elif passthrough:
        raise ConvertStickerError("File is not a webp, which is required for passthrough.")
    elif mime == "video/webm":
        is_webm = True
    elif (mime := mime.split("/"))[0] == "image":
        is_image = True
    animated = not is_image
    if passthrough:
        return sticker, animated
    if is_image:
        io_save = BytesIO(sticker)
        stk = auto_sticker(io_save) if crop else original_sticker(io_save)
        io_save = BytesIO()
        # io_save.seek(0)
    else:
        animated = True
        async with astick_sem:
            sticker, saved_exif = await aio_convert_to_sticker(
                sticker,
                name,
                packname,
                enforce_not_broken=True,
                animated_gif=transparent,
                is_webm=is_webm,
                quality=quality,
                compression_level=compression_level,
                enforce_full_duration=enforce_full_duration,
                min_quality=min_quality,
                trim=trim,
            )
        if saved_exif:
            io_save = BytesIO(sticker)
        else:
            stk = Image.open(BytesIO(sticker))
            io_save = BytesIO()
    if not saved_exif:
        stk.save(
            io_save,
            format="webp",
            exif=add_exif(name, packname),
            save_all=True,
            loop=0,
        )
    return io_save.getvalue(), animated


stick_sem = threading.Semaphore(20)


def convert_to_webp(
    sticker,
    name,
    packname,
    crop=False,
    passthrough=True,
    transparent=False,
    quality=75,
    compression_level=4,
    enforce_full_duration=False,
    min_quality=30,
    trim: float = 0,
):
    sticker = get_bytes_from_name_or_url(sticker)
    animated = is_webm = is_image = saved_exif = stk = False
    mime = magic.from_buffer(sticker, mime=True)
    if mime == "image/webp":
        io_save = BytesIO(sticker)
        img = Image.open(io_save)
        if len(ImageSequence.all_frames(img)) < 2:
            is_image = True
    elif passthrough:
        raise ConvertStickerError("File is not a webp, which is required for passthrough.")
    elif mime == "video/webm":
        is_webm = True
    elif (mime := mime.split("/"))[0] == "image":
        is_image = True
    animated = not is_image
    if passthrough:
        return sticker, animated
    if is_image:
        io_save = BytesIO(sticker)
        stk = auto_sticker(io_save) if crop else original_sticker(io_save)
        io_save = BytesIO()
        # io_save.seek(0)
    else:
        animated = True
        with stick_sem:
            sticker, saved_exif = convert_to_sticker(
                sticker,
                name,
                packname,
                enforce_not_broken=True,
                animated_gif=transparent,
                is_webm=is_webm,
                quality=quality,
                compression_level=compression_level,
                enforce_full_duration=enforce_full_duration,
                min_quality=min_quality,
                trim=trim,
            )
        if saved_exif:
            io_save = BytesIO(sticker)
        else:
            stk = Image.open(BytesIO(sticker))
            io_save = BytesIO()
    if not saved_exif:
        stk.save(
            io_save,
            format="webp",
            exif=add_exif(name, packname),
            save_all=True,
            loop=0,
        )
    return io_save.getvalue(), animated


def webp_duration(data: bytes) -> float:
    """Total animation length in seconds of an animated WebP, summed from the
    ANMF frame chunks. Returns 0.0 for static WebP or non-WebP data."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return 0.0
    total_ms = 0
    pos, end = 12, len(data)
    while pos + 8 <= end:
        tag = data[pos : pos + 4]
        size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        body = pos + 8
        if tag == b"ANMF" and size >= 16 and body + 16 <= end:
            total_ms += int.from_bytes(data[body + 12 : body + 15], "little")
        pos = body + size + (size & 1)
    return total_ms / 1000
