import asyncio
import json
import threading
from io import BytesIO

import magic
from PIL import Image, ImageSequence

from ..exc import ConvertStickerError
from .calc import auto_sticker, original_sticker
from .ffmpeg import AFFmpeg, FFmpeg, _ensure_webp_rs, _webp_rs_set_exif
from .iofile import (
    get_bytes_from_name_or_url,
    get_bytes_from_name_or_url_async,
)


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


def _webp_rs_present() -> bool:
    """An already-present wwebp-rs binary, without downloading one."""
    try:
        from ..download import find_webp_rs

        return find_webp_rs() is not None
    except Exception:  # noqa: BLE001
        return False


# Size budgets (see wwebp-rs M2-NOTES "Budget layers"): the final
# WhatsApp limit treated by neon_bot is 950,000 B. Lossless EXIF
# insertion through wwebp-rs (encode-time embed, which reserves
# the actual EXIF record from the budget, or a set-exif post-pass)
# costs ~398 B for default names, so with wwebp-rs available the
# encode budget is final_limit - 398 = 949,602 B. Without the
# binary, EXIF goes through PIL re-encode in the client, whose
# output size is uncontrolled, hence the conservative 512,000 B.
# (webpmux used to be the lossless writer here; wwebp-rs set-exif
# replaces it, so no system webp tools are needed any more.)
FINAL_STICKER_LIMIT = 950_000
WWEBP_RS_STICKER_BUDGET = FINAL_STICKER_LIMIT - 398
# At import time we only look (never download).
WWEBP_RS_IS_AVAILABLE = _webp_rs_present()
MAX_STICKER_SIZE = WWEBP_RS_STICKER_BUDGET if WWEBP_RS_IS_AVAILABLE else 512000


def _max_sticker_size() -> int:
    """Runtime budget: wwebp-rs may only become available after
    this process imported the module (first-use download), so
    re-check via the cached ensure result instead of relying on
    the import-time snapshot alone."""
    if _ensure_webp_rs():
        return WWEBP_RS_STICKER_BUDGET
    return 512000


def _write_exif_webp_rs(sticker: bytes, exif: bytes) -> bytes | None:
    """Embed EXIF via wwebp-rs `set-exif` (downloads the binary if
    needed); None when unavailable so callers fall back to the
    client-side PIL EXIF save (or no EXIF for passthrough)."""
    binary = _ensure_webp_rs()
    return _webp_rs_set_exif(binary, sticker, exif) if binary else None


def _save_sticker_with_exif_checked(stk, exif: bytes, limit: int = FINAL_STICKER_LIMIT) -> BytesIO:
    """PIL EXIF re-encode with a hard size post-check.

    Used only when wwebp-rs could not embed EXIF, so PIL
    re-encodes the sticker with the EXIF block attached.
    PIL's WebP output size is uncontrolled (the reason the
    no-binary encode budget is conservative), so try qualities
    high-to-low and then truncate frames until the result fits
    the final WhatsApp limit. Per-frame durations are preserved
    from the source frames. Raises ConvertStickerError when
    even a single low-quality frame does not fit.
    """
    # Capture source bytes first: iterating replaces stk.fp.
    # Per-frame durations are not reliably exposed via frame.info
    # (Pillow's WebP reader lags them by a frame), so parse the
    # ANMF headers from the source bytes when available instead.
    # Callers pass images opened from BytesIO.
    fp = getattr(stk, "fp", None)
    parsed = _webp_frame_durations(fp.getvalue()) if isinstance(fp, BytesIO) else []
    frames = [frame.copy() for frame in ImageSequence.Iterator(stk)]
    if not frames:
        frames = [stk.copy()]
    if len(parsed) == len(frames):
        durations = parsed
    else:
        durations = [100] * len(frames)
    for frame, duration in zip(frames, durations):
        frame.info["duration"] = duration
    count = len(frames)
    while True:
        for quality in (80, 65, 50, 35, 20):
            buf = BytesIO()
            frames[0].save(
                buf,
                format="webp",
                exif=exif,
                save_all=True,
                append_images=frames[1:count],
                duration=durations[:count],
                loop=0,
                quality=quality,
            )
            if len(buf.getvalue()) <= limit:
                return buf
        if count == 1:
            raise ConvertStickerError(
                f"sticker does not fit the {limit}-byte limit even as a "
                "single low-quality frame (PIL EXIF fallback path)"
            )
        count = max(1, count // 2)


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
    max_sticker_size = await asyncio.to_thread(_max_sticker_size)
    async with AFFmpeg(file) as ffmpeg:
        sticker = await ffmpeg.cv_to_webp(
            enforce_not_broken=enforce_not_broken,
            animated_gif=animated_gif,
            max_sticker_size=max_sticker_size,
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
    # the EXIF with wwebp-rs set-exif when available.
    buf = await asyncio.to_thread(
        _write_exif_webp_rs, sticker, add_exif(name=name, packname=packname)
    )
    if buf is not None:
        return buf, True
    return sticker, False


async def aio_add_exif_to_sticker(sticker, name, packname):
    return await asyncio.to_thread(
        _write_exif_webp_rs, sticker, add_exif(name=name, packname=packname)
    )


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
            max_sticker_size=_max_sticker_size(),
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
    # the EXIF with wwebp-rs set-exif when available.
    buf = _write_exif_webp_rs(sticker, add_exif(name=name, packname=packname))
    if buf is not None:
        return buf, True
    return sticker, False


def add_exif_to_sticker(sticker, name, packname):
    return _write_exif_webp_rs(sticker, add_exif(name=name, packname=packname))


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
        io_save = _save_sticker_with_exif_checked(stk, add_exif(name, packname))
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
        io_save = _save_sticker_with_exif_checked(stk, add_exif(name, packname))
    return io_save.getvalue(), animated


def _webp_frame_durations(data: bytes) -> list[int]:
    """Per-frame ANMF durations (ms) of an animated WebP, in order."""
    durations: list[int] = []
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return durations
    pos, end = 12, len(data)
    while pos + 8 <= end:
        tag = data[pos : pos + 4]
        size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        body = pos + 8
        if tag == b"ANMF" and size >= 16 and body + 16 <= end:
            durations.append(int.from_bytes(data[body + 12 : body + 15], "little"))
        pos = body + size + (size & 1)
    return durations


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
