import array
import asyncio
import json
import logging
import math
import os
import shlex
import shutil
import subprocess
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import Enum

from .iofile import (
    URL_MATCH,
    TemporaryFile,
    get_bytes_from_name_or_url,
    get_bytes_from_name_or_url_async,
)

log = logging.getLogger(__name__)


# -- Startup diagnostic ------------------------------------------------------

_ffmpeg_checked = False


def check_ffmpeg_available() -> bool:
    """Check whether ``ffmpeg`` and ``ffprobe`` are on the system PATH.

    Returns *True* if both binaries are found, *False* otherwise.  The check
    is performed only once per process; subsequent calls return the cached
    result.

    A warning is logged when the tools are missing so that users see a clear
    message before a media operation fails with an obscure ``FileNotFoundError``.
    """
    global _ffmpeg_checked  # noqa: PLW0603
    if _ffmpeg_checked:
        return True
    _ffmpeg_checked = True

    ffmpeg_found = shutil.which("ffmpeg") is not None
    ffprobe_found = shutil.which("ffprobe") is not None
    if not (ffmpeg_found and ffprobe_found):
        missing = []
        if not ffmpeg_found:
            missing.append("ffmpeg")
        if not ffprobe_found:
            missing.append("ffprobe")
        log.warning(
            "neonize: %s not found on PATH -- media operations "
            "(stickers, voice notes, video, thumbnails) will fail.  "
            "Install FFmpeg: https://ffmpeg.org/download.html",
            " and ".join(missing),
        )
        return False
    return True


# -- webp-rs (parallel sticker encoder) -------------------------------------
#
# When a wwebp-rs binary is available (downloaded release asset, see
# neonize/download.py, or NEONIZE_WWEBP_RS_PATH), animated sticker
# encodes go through it: it decodes once, encodes timeline chunks on
# all cores with libwebp, and sews them back -- output equivalent to
# the ffmpeg pipeline below. Any failure (binary missing,
# unsupported params, nonzero exit) falls back to the ffmpeg path
# unchanged.


def _webp_rs_wanted(animated_gif: bool, animated: bool) -> bool:
    """Whether an encode should try wwebp-rs first.

    Animated encodes (``animated_gif`` libwebp_anim mode, plus every
    video/gif/webm encode -- the sticker pipeline only reaches
    ``cv_to_webp`` for non-still inputs there) take the parallel
    path. Explicit ``animated=False`` still encodes keep the exact
    ffmpeg rendering. The encoder itself downgrades single-frame
    inputs to a still WebP, so widening the gate cannot turn a
    still into an animation.
    """
    return animated_gif or animated


def _ensure_webp_rs() -> str | None:
    try:
        from ..download import ensure_webp_rs
    except Exception:
        return None
    try:
        found = ensure_webp_rs()
    except Exception as e:  # noqa: BLE001 - fallback is the point
        log.warning("wwebp-rs: unavailable (%s); using ffmpeg path", e)
        return None
    return str(found) if found else None


def _webp_rs_encode_with(
    binary: str,
    filepath: str,
    *,
    quality: int,
    min_quality: int,
    compression_level: int,
    enforce_not_broken: bool,
    enforce_full_duration: bool,
    max_bytes: int,
    max_seconds: float,
    exif: bytes | None = None,
) -> bytes | None:
    """Encode ``filepath`` via webp-rs; None means caller falls back.

    ``exif`` (raw EXIF bytes as built by sticker.add_exif) is
    embedded losslessly by webp-rs, with its record size reserved
    from ``max_bytes`` so the final file still fits.
    """
    if compression_level != 4:
        # webpx's AnimationEncoder always uses libwebp's default
        # method (4); preserve exact rendering for other levels.
        return None
    cmd = [
        binary,
        "encode",
        "--input",
        str(filepath),
        "--output",
        "-",
        "--quality",
        str(quality),
        "--min-quality",
        str(min_quality),
        "--max-bytes",
        str(max_bytes),
        "--max-seconds",
        f"{max_seconds:g}",
        # Infinite loop (WebP ANIM loop_count=0), matching the
        # ffmpeg fallback's explicit "-loop 0". Passed explicitly
        # rather than relying on the binary's CLI default.
        "--loop",
        "0",
    ]
    if enforce_full_duration:
        cmd.append("--enforce-full-duration")
    elif enforce_not_broken:
        cmd.append("--enforce-not-broken")
    exif_path = None
    try:
        if exif is not None:
            tmp = tempfile.NamedTemporaryFile(suffix=".exif", delete=False)
            try:
                tmp.write(exif)
            finally:
                tmp.close()
            exif_path = tmp.name
            cmd += ["--exif", exif_path]
        # Generous cap (full-duration ladder is ~10 encodes); a hang
        # must fall back to ffmpeg instead of wedging the caller.
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
    except Exception as e:  # noqa: BLE001
        log.warning("wwebp-rs: failed to run (%s); using ffmpeg path", e)
        return None
    finally:
        if exif_path:
            os.unlink(exif_path)
    if proc.returncode != 0:
        log.warning(
            "wwebp-rs: exit %s (%s); using ffmpeg path",
            proc.returncode,
            proc.stderr.decode(errors="replace").strip().splitlines()[-1:] if proc.stderr else "",
        )
        return None
    if not proc.stdout.startswith(b"RIFF"):
        log.warning("wwebp-rs: unexpected output; using ffmpeg path")
        return None
    return proc.stdout


def _webp_rs_probe_with(binary: str, filepath: str) -> float | None:
    """Duration via `webp-rs probe` (libav), or None if unavailable."""
    try:
        proc = subprocess.run(
            [binary, "probe", "--input", str(filepath)],
            capture_output=True,
            timeout=30,
        )
    except Exception:  # noqa: BLE001
        return None
    if proc.returncode != 0:
        return None
    try:
        duration = float(json.loads(proc.stdout.decode())["duration"])
    except Exception:  # noqa: BLE001
        return None
    return duration if duration > 0 else None


def _webp_rs_probe(filepath: str) -> float | None:
    binary = _ensure_webp_rs()
    return _webp_rs_probe_with(binary, filepath) if binary else None


def _webp_rs_set_exif(binary: str, data: bytes, exif: bytes) -> bytes | None:
    """Embed raw EXIF ``exif`` into WebP ``data`` via `wwebp-rs set-exif`.

    Lossless chunk rewrite (no re-encode); this replaces the old
    webpmux subprocess as the sticker EXIF writer. None on any
    failure; callers fall back to the client-side PIL EXIF save.
    """
    paths: list[str] = []
    try:
        with tempfile.NamedTemporaryFile(suffix=".webp", delete=False) as inp:
            inp.write(data)
            paths.append(inp.name)
        with tempfile.NamedTemporaryFile(suffix=".exif", delete=False) as exf:
            exf.write(exif)
            paths.append(exf.name)
        out_path = paths[0] + ".out.webp"
        paths.append(out_path)
        proc = subprocess.run(
            [
                binary,
                "set-exif",
                "--input",
                paths[0],
                "--exif-file",
                paths[1],
                "--output",
                out_path,
            ],
            capture_output=True,
            timeout=120,
        )
        if proc.returncode != 0:
            log.warning(
                "wwebp-rs: set-exif exit %s; using fallback exif writer",
                proc.returncode,
            )
            return None
        with open(out_path, "rb") as file:
            out = file.read()
    except Exception as e:  # noqa: BLE001
        log.warning("wwebp-rs: set-exif failed (%s); using fallback", e)
        return None
    finally:
        for path in paths:
            try:
                os.unlink(path)
            except OSError:
                pass
    return out if out.startswith(b"RIFF") else None


class ImageFormat(Enum):
    """
    Enumeration for image formats.

    Attributes:
        JPG (str): JPEG format identifier.
        PNG (str): PNG format identifier.
    """

    JPG = "mjpeg"
    PNG = "apng"


@dataclass
class Stream:
    """
    Data class representing a stream in multimedia.

    Attributes:
        index (int): Index of the stream.
        codec_type (str): Type of codec used in the stream.
        avg_frame_rate (str): Average frame rate of the stream.
        codec_tag_string (str): Codec tag string.
        start_pts (int): Starting presentation timestamp.
        tags (dict): Tags associated with the stream.
        extradata_size (int): Size of the extra data.
        start_time (str): Start time of the stream.
        disposition (dict): Disposition of the stream.
        codec_tag (str): Codec tag.
        time_base (str): Time base.
        codec_long_name (str): Long name of the codec.
        codec_name (str): Name of the codec.
        r_frame_rate (str): Real frame rate.
        closed_captions (Optional[int]): Closed captions (Video field).
        color_range (Optional[str]): Color range.
        display_aspect_ratio (Optional[str]): Display aspect ratio.
        color_transfer (Optional[str]): Color transfer.
        is_avc (Optional[str]): AVC flag.
        color_primaries (Optional[str]): Color primaries.
        film_grain (Optional[int]): Film grain.
        color_space (Optional[str]): Color space.
        refs (Optional[int]): Number of reference frames.
        level (Optional[int]): Codec level.
        nal_length_size (Optional[str]): NAL length size.
        chroma_location (Optional[str]): Chroma location.
        has_b_frames (Optional[int]): B-frames flag.
        pix_fmt (Optional[str]): Pixel format.
        sample_aspect_ratio (Optional[str]): Sample aspect ratio.
        bits_per_raw_sample (Optional[str]): Bits per raw sample.
        profile (Optional[str]): Codec profile.
        field_order (Optional[str]): Field order.
        width (Optional[int]): Width of the video frame.
        height (Optional[int]): Height of the video frame.
        coded_width (Optional[int]): Coded width of the video frame.
        coded_height (Optional[int]): Coded height of the video frame.
        bits_per_sample (Optional[int]): Bits per sample (Audio field).
        sample_fmt (Optional[str]): Sample format.
        channel_layout (Optional[str]): Channel layout.
        initial_padding (Optional[int]): Initial padding.
        channels (Optional[int]): Number of channels.
        sample_rate (Optional[str]): Sample rate.
    """

    index: int
    codec_type: str
    avg_frame_rate: str
    codec_tag_string: str
    start_pts: int
    tags: dict
    extradata_size: int
    start_time: str
    disposition: dict
    codec_tag: str
    time_base: str
    codec_long_name: str
    codec_name: str
    r_frame_rate: str
    closed_captions: int | None = None
    color_range: str | None = None
    display_aspect_ratio: str | None = None
    color_transfer: str | None = None
    is_avc: str | None = None
    color_primaries: str | None = None
    film_grain: int | None = None
    color_space: str | None = None
    refs: int | None = None
    level: int | None = None
    nal_length_size: str | None = None
    chroma_location: str | None = None
    has_b_frames: int | None = None
    pix_fmt: str | None = None
    sample_aspect_ratio: str | None = None
    bits_per_raw_sample: str | None = None
    profile: str | None = None
    field_order: str | None = None
    width: int | None = None
    height: int | None = None
    coded_width: int | None = None
    coded_height: int | None = None
    bits_per_sample: int | None = None
    sample_fmt: str | None = None
    channel_layout: str | None = None
    initial_padding: int | None = None
    channels: int | None = None
    sample_rate: str | None = None


@dataclass
class Format:
    """
    Data class representing the format of multimedia content.

    Attributes:
        filename (str): Name of the file.
        nb_streams (int): Number of streams in the file.
        nb_programs (int): Number of programs in the file.
        format_name (str): Name of the format.
        format_long_name (str): Long name of the format.
        start_time (float): Start time of the format.
        duration (float): Duration of the content.
        size (int): Size of the file in bytes.
        probe_score (int): Probe score of the file.
        tags (dict): Tags associated with the format.
    """

    filename: str
    nb_streams: int
    nb_programs: int
    format_name: str
    format_long_name: str
    start_time: float
    duration: float
    size: int
    probe_score: int
    tags: dict

    def __post_init__(self):
        for k, field in self.__class__.__dataclass_fields__.items():
            try:
                setattr(self, k, field.type(getattr(self, k)))
            except Exception as e:
                log.warning(f"{k} field: {e}")


@dataclass
class FFProbeInfo:
    """
    Data class representing FFProbe information for a media file.

    Attributes:
        format (Format): The format information of the media file.
        streams (List[Stream]): List of streams in the media file.
    """

    format: Format
    streams: list[Stream]


class AFFmpeg:
    exif_embedded = False

    def __init__(self, data: bytes | str, prefix: str | None = None) -> None:
        """
        Initializes the FFmpeg class. If the data is a URL, it retrieves the data from the URL
        and writes it to a temporary file. If the data is a string that is not a URL, it treats
        the string as a filename. If the data is bytes, it writes the bytes to a temporary file.

        :param data: The input data. This can be a URL, a filename, or bytes.
        :type data: bytes | str
        :param prefix: The prefix for the temporary file, if one is created. If None, no prefix is used.
        :type prefix: Optional[str], optional
        """
        self.__file_data = data
        self.prefix = prefix

    async def __aenter__(self):
        if isinstance(self.__file_data, str):
            if URL_MATCH.match(self.__file_data):
                self.filename = TemporaryFile(prefix=self.prefix, touch=False).__enter__()
                with open(self.filename.path, "wb") as file:
                    file.write(await get_bytes_from_name_or_url_async(self.__file_data))
            else:
                self.filename = self.__file_data
        else:
            self.filename = TemporaryFile(prefix=self.prefix, touch=False).__enter__()
            with open(self.filename.path, "wb") as file:
                file.write(self.__file_data)
        return self

    async def __aexit__(self, *args, **kwargs):
        if not isinstance(self.filename, str):
            self.filename.__exit__(None, None, None)

    @property
    def filepath(self):
        if isinstance(self.filename, str):
            return self.filename
        return self.filename.path.__str__()

    async def cv_to_webp(
        self,
        animated: bool = True,
        enforce_not_broken: bool = False,
        animated_gif: bool = False,
        max_sticker_size: int = 0,
        is_webm: bool = False,
        quality: int = 75,
        compression_level: int = 4,
        enforce_full_duration: bool = False,
        min_quality: int = 30,
        trim: float = 0,
        exif: bytes | None = None,
    ) -> bytes:
        """
        Converts the input media to a 512x512 webp sticker using ffmpeg.

        Animated output is limited to 10 seconds. Longer sources are cut to 10
        seconds, and shorter sources are kept whole unless ``trim`` says otherwise.

        Size handling has three modes:

        * Default (both flags False): a single encode at ``quality``. The result may
        exceed the WhatsApp size limit.
        * ``enforce_not_broken=True``: a single encode where ffmpeg stops writing at
        the size limit (``-fs``). The file is always small enough, but animations
        can be cut off before the end.
        * ``enforce_full_duration=True``: never lets ffmpeg truncate the file. It
        encodes the full allowed duration (after ``trim``, if set) and shrinks the
        file to fit by lowering quality (down to ``min_quality``), then fps, then
        content scale. If no combination fits, it falls back to the
        ``enforce_not_broken`` behaviour (size-limited, possibly truncated) by
        calling itself with ``enforce_full_duration=False`` and
        ``enforce_not_broken=True``. Takes precedence over ``enforce_not_broken``.

        :param animated: If True, only the first 10 seconds of the input are converted.
            Forced to False for sources shorter than 10 seconds (unless
            ``enforce_full_duration`` is set and the source is long enough to trim),
            defaults to True.
        :type animated: bool, optional
        :param enforce_not_broken: Constrain the output to the size limit by letting
            ffmpeg stop at ``max_sticker_size`` bytes. May truncate animations,
            defaults to False.
        :type enforce_not_broken: bool, optional
        :param animated_gif: Use the ``libwebp_anim`` encoder so transparent or GIF-like
            media is processed properly, defaults to False.
        :type animated_gif: bool, optional
        :param max_sticker_size: Maximum output size in bytes. 0 means the default
            of 512000 (500 KB), defaults to 0.
        :type max_sticker_size: int, optional
        :param is_webm: The input is a webm file. Selects the libvpx or libvpx-vp9
            decoder based on the stream codec so transparency is preserved,
            defaults to False.
        :type is_webm: bool, optional
        :param quality: Starting webp quality (``-q:v``), 0-100. Used by
            ``enforce_not_broken`` and ``enforce_full_duration``, defaults to 75.
        :type quality: int, optional
        :param compression_level: webp compression level, 1-6. Higher is smaller but
            slower, defaults to 4.
        :type compression_level: int, optional
        :param enforce_full_duration: Keep the full allowed duration (10 seconds, or
            the whole clip if it is shorter, or ``trim`` if set) by reducing quality,
            fps and scale instead of cutting the animation. See above for the
            fallback, defaults to False.
        :type enforce_full_duration: bool, optional
        :param min_quality: Lowest quality tried before fps and scale are reduced.
            Only used with ``enforce_full_duration``. If it is higher than
            ``quality``, ``quality`` is used instead, defaults to 30.
        :type min_quality: int, optional
        :param trim: Only convert the first ``trim`` seconds of the input. Values
            above the 10 second maximum are clamped to 10. Ignored if it is not
            shorter than the source. 0 (or a negative value) means no trim,
            defaults to 0.
        :type trim: float, optional
        :param exif: Optional raw EXIF bytes to embed losslessly (webp-rs
            path only; reserved from the size budget). Defaults to None.
        :type exif: bytes, optional
        :return: The converted webp file as bytes.
        :rtype: bytes
        """
        MAX_STICKER_FILESIZE = max_sticker_size or 512000
        MAX_SECONDS = 10
        requested_animated = animated  # kept for the fallback call
        trim_seconds = min(trim, MAX_SECONDS) if trim > 0 else 0

        # Duration via webp-rs probe when this encode will go through
        # webp-rs anyway -- avoids an ffprobe subprocess on that path.
        # extract_info (ffprobe) is fetched lazily only for the
        # ffmpeg fallback below.
        info = None
        source_duration = None
        if _webp_rs_wanted(animated_gif, requested_animated):
            source_duration = await asyncio.to_thread(_webp_rs_probe, self.filepath)
        if source_duration is None:
            info = await self.extract_info()
            source_duration = float(info.format.duration or 0)
        duration = int(source_duration) or 1
        if duration > MAX_SECONDS and animated:
            duration = MAX_SECONDS
        elif duration < MAX_SECONDS:
            animated = False
        if enforce_full_duration and source_duration > MAX_SECONDS:
            animated = True  # always trim long sources to 10s
            duration = MAX_SECONDS

        clip_seconds: float = MAX_SECONDS  # value passed to ffmpeg's -t
        if trim_seconds and (not source_duration or trim_seconds < source_duration):
            animated = True  # makes sure -t is applied, even for short sources
            clip_seconds = trim_seconds
            duration = max(1, int(trim_seconds))  # used for the bitrate hint

        decoder: list[str] = []
        if is_webm and info is not None:
            codec = info.streams[0].codec_name
            decoder = ["-c:v", "libvpx-vp9" if codec == "vp9" else "libvpx"]

        if _webp_rs_wanted(animated_gif, requested_animated):
            binary = await asyncio.to_thread(_ensure_webp_rs)
            if binary:
                encoded = await asyncio.to_thread(
                    _webp_rs_encode_with,
                    binary,
                    self.filepath,
                    quality=quality,
                    min_quality=min_quality,
                    compression_level=compression_level,
                    enforce_not_broken=enforce_not_broken,
                    enforce_full_duration=enforce_full_duration,
                    max_bytes=MAX_STICKER_FILESIZE,
                    max_seconds=clip_seconds,
                    exif=exif,
                )
                if encoded is not None:
                    self.exif_embedded = exif is not None
                    return encoded

        if info is None:
            info = await self.extract_info()
            if is_webm:
                codec = info.streams[0].codec_name
                decoder = ["-c:v", "libvpx-vp9" if codec == "vp9" else "libvpx"]

        # libwebp encoding is single-threaded, but decoding and the
        # scale/pad filters parallelize: hand ffmpeg every core for
        # those stages (the ladder probes above parallelize the rest).
        threads = str(os.cpu_count() or 1)

        def build_cmd(out: str, q: int, fps: int, size: int, limit: bool) -> list[str]:
            cmd = [
                "ffmpeg",
                "-filter_threads",
                threads,
                *decoder,
                "-threads",
                threads,
                "-i",
                self.filepath,
            ]
            if animated:
                cmd += ["-ss", "00:00:00.0", "-t", f"{clip_seconds:g}"]
            cmd += [
                "-vcodec",
                "libwebp_anim" if animated_gif else "libwebp",
                "-vf",
                (
                    f"scale='if(gt(iw,ih),{size},-1)':'if(gt(iw,ih),-1,{size})',fps={fps}, "
                    "pad=512:512:-1:-1:color=white@0.0, split [a][b]; [a] "
                    "palettegen=reserve_transparent=on:transparency_color=ffffff [p]; [b][p] paletteuse"
                ),
            ]
            if limit or enforce_full_duration:
                cmd += [
                    "-loop",
                    "0",
                    "-preset",
                    "picture",
                    "-q:v",
                    str(q),
                    "-compression_level",
                    str(compression_level),
                ]
            if limit:  # ffmpeg truncates at the size limit
                cmd += [
                    "-fs",
                    str(MAX_STICKER_FILESIZE),
                    "-b:v",
                    f"{MAX_STICKER_FILESIZE // duration}k",
                ]
            cmd += ["-threads", threads]
            cmd.append(out)
            return cmd

        async def encode(q: int, fps: int, size: int, limit: bool = False) -> bytes:
            temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.webp")
            try:
                await self.call(build_cmd(temp, q, fps, size, limit))
                with open(temp, "rb") as file:
                    return file.read()
            finally:
                if os.path.exists(temp):
                    os.remove(temp)

        if not enforce_full_duration:
            return await encode(quality, 15, 512, limit=enforce_not_broken)

        # (fps, content size). The canvas stays 512x512 because of the pad filter.
        ladder = [(15, 512), (12, 512), (10, 512), (10, 448), (8, 384)]
        min_q = min(min_quality, quality)

        # Ladder probes are independent ffmpeg subprocesses (the libwebp
        # encoder itself is single-threaded). Probe the first step alone
        # (the common case fits there, so nothing is wasted); only when
        # it does not fit, run the remaining probes concurrently --
        # capped at the CPU count -- and walk them in ladder order, so
        # the selected buffer is identical to the sequential version.
        semaphore = asyncio.Semaphore(os.cpu_count() or 1)

        async def probe(q: int, fps: int, size: int) -> bytes:
            async with semaphore:
                return await encode(q, fps, size)

        first = await encode(quality, *ladder[0])
        if len(first) <= MAX_STICKER_FILESIZE:
            return first

        jobs: list[tuple[int, int, int]] = []
        keys: list[tuple[int, str]] = []
        if min_q != quality:
            jobs.append((min_q, *ladder[0]))
            keys.append((0, "floor"))
        for i, (fps, size) in enumerate(ladder[1:], start=1):
            jobs.append((quality, fps, size))
            keys.append((i, "quality"))
            if min_q != quality:
                jobs.append((min_q, fps, size))
                keys.append((i, "floor"))
        probed = dict(zip(keys, await asyncio.gather(*(probe(*job) for job in jobs))))

        for i, (fps, size) in enumerate(ladder):
            buf = first if i == 0 else probed[(i, "quality")]
            if len(buf) <= MAX_STICKER_FILESIZE:
                return buf
            if min_q == quality:
                continue
            floor = probed[(i, "floor")]
            if len(floor) > MAX_STICKER_FILESIZE:
                continue  # go to the next fps/scale step

            # Fits at min_q but not at `quality`: search for the highest quality that fits.
            best, lo, hi = floor, min_q, quality
            while hi - lo > 4:
                mid = (lo + hi) // 2
                buf = await encode(mid, fps, size)
                if len(buf) <= MAX_STICKER_FILESIZE:
                    best, lo = buf, mid
                else:
                    hi = mid
            return best

        # Nothing fit with the full duration: fall back to a size-limited (possibly truncated) encode.
        return await self.cv_to_webp(
            animated=requested_animated,
            enforce_not_broken=True,
            animated_gif=animated_gif,
            max_sticker_size=max_sticker_size,
            is_webm=is_webm,
            quality=quality,
            compression_level=compression_level,
            enforce_full_duration=False,
            trim=trim,
            exif=exif,
        )

    async def call(self, cmd: list[str]):
        cmd_str = shlex.join(cmd) if any(" " in part for part in cmd) else " ".join(cmd)
        popen = await asyncio.create_subprocess_shell(
            cmd_str if os.name == "nt" else shlex.join(cmd),
            stderr=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            # shell=True if os.name == "nt" else False,
        )
        stdout, stderr = await popen.communicate()  # type: ignore
        if popen.returncode != 0:
            raise RuntimeError(
                # type: ignore
                f"stderr: {stderr} Return code: {popen.returncode}"
            )
        return stdout

    async def gif_to_mp4(self) -> bytes:
        """
        This function convertes a gif to mp4 format.
        """
        temp = tempfile.gettempdir() + "/" + uuid.uuid4().__str__() + ".mp4"
        await self.call(
            [
                "ffmpeg",
                "-i",
                self.filepath,
                "-movflags",
                "faststart",
                "-pix_fmt",
                "yuv420p",
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-crf",
                "17",
                temp,
            ]
        )
        with open(temp, "rb") as file:
            buf = file.read()
        os.remove(temp)
        return buf

    async def to_mp3(self) -> bytes:
        temp = tempfile.gettempdir() + "/" + uuid.uuid4().__str__() + ".mp3"
        await self.call(
            [
                "ffmpeg",
                "-i",
                self.filepath,
                "-vn",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-b:a",
                "192k",
                temp,
            ]
        )
        with open(temp, "rb") as file:
            buf = file.read()
        os.remove(temp)
        return buf

    async def to_jpeg(self) -> bytes:
        """Converts the first frame of the input image/video to JPEG bytes."""
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.jpg")
        try:
            await self.call(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    self.filepath,
                    "-frames:v",
                    "1",
                    "-q:v",
                    "3",
                    temp,
                ]
            )
            with open(temp, "rb") as file:
                return file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)

    async def to_png(self) -> bytes:
        """Converts the first frame of the input image/video to PNG bytes."""
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.png")
        try:
            await self.call(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    self.filepath,
                    "-frames:v",
                    "1",
                    temp,
                ]
            )
            with open(temp, "rb") as file:
                return file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)

    async def to_mp4_reencode(self) -> bytes:
        """Converts/re-encodes video to H.264 with AAC copy and faststart."""
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.mp4")
        await self.call(
            [
                "ffmpeg",
                "-fflags",
                "+genpts+igndts",
                "-err_detect",
                "ignore_err",
                "-max_error_rate",
                "1.0",
                "-i",
                self.filepath,
                "-map",
                "0:v",
                "-map",
                "0:a?",
                "-c:v",
                "libx264",
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                temp,
                "-y",
            ]
        )
        try:
            with open(temp, "rb") as file:
                buf = file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)
        return buf

    async def to_mp4_copy(self) -> bytes:
        """Remuxes video to MP4 container using stream copy and faststart (no re-encoding)."""
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.mp4")
        await self.call(
            [
                "ffmpeg",
                "-fflags",
                "+genpts+igndts",
                "-err_detect",
                "ignore_err",
                "-max_error_rate",
                "1.0",
                "-i",
                self.filepath,
                "-map",
                "0:v",
                "-map",
                "0:a?",
                "-c:v",
                "copy",
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                temp,
                "-y",
            ]
        )
        try:
            with open(temp, "rb") as file:
                buf = file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)
        return buf

    async def extract_thumbnail(
        self,
        format: ImageFormat = ImageFormat.JPG,
        size: tuple[int, int] | int | None = 200,
    ) -> bytes:
        """
        Extracts a thumbnail from a video file.

        :param format: The format of the output thumbnail, defaults to ImageFormat.JPG
        :type format: ImageFormat, optional
        :param size: The size of the output thumbnail. If an integer is provided, the thumbnail will be scaled
                     while maintaining the aspect ratio. If a tuple of two integers is provided, it will be used
                     as the exact dimensions for the thumbnail, defaults to 200
        :type size: Optional[Tuple[int, int]  |  int], optional
        :return: The bytes representing the thumbnail image.
        :rtype: bytes
        """
        extra = []
        if isinstance(size, int):
            for stream in (await self.extract_info()).streams:
                if stream.codec_type == "video":
                    extra.extend(
                        [
                            "-vf",
                            "scale='if(gt(iw,ih),%i,-1)':'if(gt(iw,ih),-1,%i)'" % (size, size),
                        ]
                    )
        elif isinstance(size, tuple):
            extra.extend(["-s", "x".join(map(str, size))])
        return await self.call(
            [
                "ffmpeg",
                "-i",
                self.filepath,
                "-vframes",
                "1",
                "-an",
                *extra,
                "-f",
                format.value,
                "-",
            ]
        )

    async def trim_audio(self, duration: float) -> bytes:
        """
        Trim audio to the given duration and encode as Ogg/Opus
        (the format WhatsApp uses for audio messages).

        :param duration: Duration in seconds to trim to. Fractions are allowed
            (for example ``2.5``). Must be greater than 0.
        :type duration: float
        :return: The trimmed audio as Ogg/Opus bytes.
        :rtype: bytes
        """
        if duration <= 0:
            raise ValueError("duration must be greater than 0")
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.ogg")
        try:
            await self.call(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    self.filepath,
                    "-t",
                    f"{duration:.3f}",
                    "-vn",  # drop any cover art / video stream
                    "-map_metadata",
                    "-1",  # strip tags
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "64k",
                    "-ar",
                    "48000",  # Opus native rate
                    "-ac",
                    "1",  # mono, like voice notes
                    "-application",
                    "voip",
                    "-f",
                    "ogg",
                    temp,
                ]
            )
            with open(temp, "rb") as file:
                return file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)

    async def waveform(self, duration: int, n: int = 64) -> tuple[bytes, int]:
        """
        Compute a WhatsApp-style waveform (n values, 0-100) and the real
        length in whole seconds for the first `duration` seconds of the audio.
        """
        # -t 0 makes ffmpeg produce no samples at all (e.g. a sub-second
        # sticker truncated to int(0.5) == 0), which must not fail the send
        duration = max(1, duration)
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.pcm")
        try:
            await self.call(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    self.filepath,
                    "-t",
                    str(duration),
                    "-vn",
                    "-f",
                    "s16le",  # raw 16-bit PCM
                    "-ac",
                    "1",
                    "-ar",
                    "8000",  # low rate is plenty for a waveform
                    temp,
                ]
            )
            with open(temp, "rb") as file:
                pcm = file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)

        samples = array.array("h")
        samples.frombytes(pcm[: len(pcm) // 2 * 2])
        if not samples:
            # Nothing decoded (silent/short/corrupt input): the waveform is
            # cosmetic metadata, so report a flat one instead of failing
            return bytes(n), duration

        seconds = min(duration, max(1, round(len(samples) / 8000)))
        if len(samples) < n:
            return bytes(n), seconds

        step = len(samples) // n
        rms = [
            math.sqrt(sum(x * x for x in samples[i * step : (i + 1) * step]) / step)
            for i in range(n)
        ]
        peak = max(rms) or 1
        return bytes(int(r / peak * 100) for r in rms), seconds

    @staticmethod
    def _webp_duration(path: str) -> float:
        total_ms = 0
        try:
            with open(path, "rb") as f:
                head = f.read(12)
                if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WEBP":
                    return 0.0
                while True:
                    hdr = f.read(8)
                    if len(hdr) < 8:
                        break
                    tag = hdr[:4]
                    size = int.from_bytes(hdr[4:], "little")
                    pad = size & 1
                    if tag == b"ANMF" and size >= 15:
                        f.seek(12, 1)
                        frame_ms = int.from_bytes(f.read(3), "little")
                        if frame_ms == 0:
                            frame_ms = 100
                        total_ms += frame_ms
                        f.seek(size - 15 + pad, 1)
                    else:
                        f.seek(size + pad, 1)
        except OSError:
            return 0.0
        return total_ms / 1000

    async def extract_info(self) -> FFProbeInfo:
        """
        Extracts media file information using ffprobe tool.

        This method uses ffprobe, a tool from the FFmpeg package, to extract
        information about a media file. It returns the information in the form of
        an FFProbeInfo object, which contains the format and streams of the media file.

        :return: An FFProbeInfo object containing the format and streams of the media file.
        :rtype: FFProbeInfo
        """
        data = json.loads(
            await self.call(
                [
                    "ffprobe",
                    "-i",
                    self.filepath,
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                ]
            )
        )
        streams: list[dict] = data["streams"]
        format: dict = data["format"]
        fmt = Format(**{i: format.get(i, None) for i, _ in Format.__dataclass_fields__.items()})
        try:
            has_duration = float(fmt.duration or 0) > 0
        except (TypeError, ValueError):
            has_duration = False
        if not has_duration:
            webp_seconds = self._webp_duration(self.filepath)
            if webp_seconds > 0:
                fmt = replace(fmt, duration=webp_seconds)
        return FFProbeInfo(
            format=fmt,
            streams=[
                Stream(
                    **{
                        field: data.get(field, None)
                        for field, _ in Stream.__dataclass_fields__.items()
                    }
                )
                for data in streams
            ],
        )


class FFmpeg:
    exif_embedded = False

    def __init__(self, data: bytes | str, prefix: str | None = None) -> None:
        """
        Initializes the FFmpeg class. If the data is a URL, it retrieves the data from the URL
        and writes it to a temporary file. If the data is a string that is not a URL, it treats
        the string as a filename. If the data is bytes, it writes the bytes to a temporary file.

        :param data: The input data. This can be a URL, a filename, or bytes.
        :type data: bytes | str
        :param prefix: The prefix for the temporary file, if one is created. If None, no prefix is used.
        :type prefix: Optional[str], optional
        """
        if isinstance(data, str):
            if URL_MATCH.match(data):
                self.filename = TemporaryFile(prefix=prefix, touch=False).__enter__()
                with open(self.filename.path, "wb") as file:
                    file.write(get_bytes_from_name_or_url(data))
            else:
                self.filename = data
        else:
            self.filename = TemporaryFile(prefix=prefix, touch=False).__enter__()
            with open(self.filename.path, "wb") as file:
                file.write(data)

    def __enter__(self):
        return self

    def __exit__(self, *ex):
        if not isinstance(self.filename, str):
            self.filename.__exit__(None, None, None)

    @property
    def filepath(self):
        if isinstance(self.filename, str):
            return self.filename
        return self.filename.path.__str__()

    def cv_to_webp(
        self,
        animated: bool = True,
        enforce_not_broken: bool = False,
        animated_gif: bool = False,
        max_sticker_size: int = 0,
        is_webm: bool = False,
        quality: int = 75,
        compression_level: int = 4,
        enforce_full_duration: bool = False,
        min_quality: int = 30,
        trim: float = 0,
        exif: bytes | None = None,
    ) -> bytes:
        """
        Converts the input media to a 512x512 webp sticker using ffmpeg.

        Animated output is limited to 10 seconds. Longer sources are cut to 10
        seconds, and shorter sources are kept whole unless ``trim`` says otherwise.

        Size handling has three modes:

        * Default (both flags False): a single encode at ``quality``. The result may
        exceed the WhatsApp size limit.
        * ``enforce_not_broken=True``: a single encode where ffmpeg stops writing at
        the size limit (``-fs``). The file is always small enough, but animations
        can be cut off before the end.
        * ``enforce_full_duration=True``: never lets ffmpeg truncate the file. It
        encodes the full allowed duration (after ``trim``, if set) and shrinks the
        file to fit by lowering quality (down to ``min_quality``), then fps, then
        content scale. If no combination fits, it falls back to the
        ``enforce_not_broken`` behaviour (size-limited, possibly truncated) by
        calling itself with ``enforce_full_duration=False`` and
        ``enforce_not_broken=True``. Takes precedence over ``enforce_not_broken``.

        :param animated: If True, only the first 10 seconds of the input are converted.
            Forced to False for sources shorter than 10 seconds (unless
            ``enforce_full_duration`` is set and the source is long enough to trim),
            defaults to True.
        :type animated: bool, optional
        :param enforce_not_broken: Constrain the output to the size limit by letting
            ffmpeg stop at ``max_sticker_size`` bytes. May truncate animations,
            defaults to False.
        :type enforce_not_broken: bool, optional
        :param animated_gif: Use the ``libwebp_anim`` encoder so transparent or GIF-like
            media is processed properly, defaults to False.
        :type animated_gif: bool, optional
        :param max_sticker_size: Maximum output size in bytes. 0 means the default
            of 512000 (500 KB), defaults to 0.
        :type max_sticker_size: int, optional
        :param is_webm: The input is a webm file. Selects the libvpx or libvpx-vp9
            decoder based on the stream codec so transparency is preserved,
            defaults to False.
        :type is_webm: bool, optional
        :param quality: Starting webp quality (``-q:v``), 0-100. Used by
            ``enforce_not_broken`` and ``enforce_full_duration``, defaults to 75.
        :type quality: int, optional
        :param compression_level: webp compression level, 1-6. Higher is smaller but
            slower, defaults to 4.
        :type compression_level: int, optional
        :param enforce_full_duration: Keep the full allowed duration (10 seconds, or
            the whole clip if it is shorter, or ``trim`` if set) by reducing quality,
            fps and scale instead of cutting the animation. See above for the
            fallback, defaults to False.
        :type enforce_full_duration: bool, optional
        :param min_quality: Lowest quality tried before fps and scale are reduced.
            Only used with ``enforce_full_duration``. If it is higher than
            ``quality``, ``quality`` is used instead, defaults to 30.
        :type min_quality: int, optional
        :param trim: Only convert the first ``trim`` seconds of the input. Values
            above the 10 second maximum are clamped to 10. Ignored if it is not
            shorter than the source. 0 (or a negative value) means no trim,
            defaults to 0.
        :type trim: float, optional
        :param exif: Optional raw EXIF bytes to embed losslessly (webp-rs
            path only; reserved from the size budget). Defaults to None.
        :type exif: bytes, optional
        :return: The converted webp file as bytes.
        :rtype: bytes
        """
        MAX_STICKER_FILESIZE = max_sticker_size or 512000
        MAX_SECONDS = 10
        requested_animated = animated
        trim_seconds = min(trim, MAX_SECONDS) if trim > 0 else 0

        # Duration via webp-rs probe when this encode will go through
        # webp-rs anyway -- avoids an ffprobe subprocess on that path.
        # extract_info (ffprobe) is fetched lazily only for the
        # ffmpeg fallback below.
        info = None
        source_duration = None
        if _webp_rs_wanted(animated_gif, requested_animated):
            source_duration = _webp_rs_probe(self.filepath)
        if source_duration is None:
            info = self.extract_info()
            source_duration = float(info.format.duration or 0)
        duration = int(source_duration) or 1
        if duration > MAX_SECONDS and animated:
            duration = MAX_SECONDS
        elif duration < MAX_SECONDS:
            animated = False
        if enforce_full_duration and source_duration > MAX_SECONDS:
            animated = True
            duration = MAX_SECONDS

        clip_seconds = MAX_SECONDS
        if trim_seconds and (not source_duration or trim_seconds < source_duration):
            animated = True
            clip_seconds = trim_seconds
            duration = max(1, int(trim_seconds))

        decoder = []
        if is_webm and info is not None:
            codec = info.streams[0].codec_name
            decoder = ["-c:v", "libvpx-vp9" if codec == "vp9" else "libvpx"]

        if _webp_rs_wanted(animated_gif, requested_animated):
            binary = _ensure_webp_rs()
            if binary:
                encoded = _webp_rs_encode_with(
                    binary,
                    self.filepath,
                    quality=quality,
                    min_quality=min_quality,
                    compression_level=compression_level,
                    enforce_not_broken=enforce_not_broken,
                    enforce_full_duration=enforce_full_duration,
                    max_bytes=MAX_STICKER_FILESIZE,
                    max_seconds=clip_seconds,
                    exif=exif,
                )
                if encoded is not None:
                    self.exif_embedded = exif is not None
                    return encoded

        if info is None:
            info = self.extract_info()
            if is_webm:
                codec = info.streams[0].codec_name
                decoder = ["-c:v", "libvpx-vp9" if codec == "vp9" else "libvpx"]

        # libwebp encoding is single-threaded, but decoding and the
        # scale/pad filters parallelize: hand ffmpeg every core for
        # those stages (the ladder probes above parallelize the rest).
        threads = str(os.cpu_count() or 1)

        def build_cmd(out, q, fps, size, limit):
            cmd = [
                "ffmpeg",
                "-filter_threads",
                threads,
                *decoder,
                "-threads",
                threads,
                "-i",
                self.filepath,
            ]
            if animated:
                cmd += ["-ss", "00:00:00.0", "-t", f"{clip_seconds:g}"]
            cmd += [
                "-vcodec",
                "libwebp_anim" if animated_gif else "libwebp",
                "-vf",
                (
                    f"scale='if(gt(iw,ih),{size},-1)':'if(gt(iw,ih),-1,{size})',fps={fps}, "
                    "pad=512:512:-1:-1:color=white@0.0, split [a][b]; [a] "
                    "palettegen=reserve_transparent=on:transparency_color=ffffff [p]; [b][p] paletteuse"
                ),
            ]
            if limit or enforce_full_duration:
                cmd += [
                    "-loop",
                    "0",
                    "-preset",
                    "picture",
                    "-q:v",
                    str(q),
                    "-compression_level",
                    str(compression_level),
                ]
            if limit:
                cmd += [
                    "-fs",
                    str(MAX_STICKER_FILESIZE),
                    "-b:v",
                    f"{MAX_STICKER_FILESIZE // duration}k",
                ]
            cmd += ["-threads", threads]
            cmd.append(out)
            return cmd

        def encode(q, fps, size, limit=False):
            temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.webp")
            try:
                self.call(build_cmd(temp, q, fps, size, limit))
                with open(temp, "rb") as file:
                    return file.read()
            finally:
                if os.path.exists(temp):
                    os.remove(temp)

        if not enforce_full_duration:
            return encode(quality, 15, 512, limit=enforce_not_broken)

        ladder = [(15, 512), (12, 512), (10, 512), (10, 448), (8, 384)]
        min_q = min(min_quality, quality)

        # Ladder probes are independent ffmpeg subprocesses (the libwebp
        # encoder itself is single-threaded). Probe the first step alone
        # (the common case fits there, so nothing is wasted); only when
        # it does not fit, run the remaining probes concurrently --
        # capped at the CPU count -- and walk them in ladder order, so
        # the selected buffer is identical to the sequential version.
        first = encode(quality, *ladder[0])
        if len(first) <= MAX_STICKER_FILESIZE:
            return first

        def probe_many(jobs):
            with ThreadPoolExecutor(max_workers=os.cpu_count() or 1) as ex:
                return list(ex.map(lambda a: encode(*a), jobs))

        jobs = []
        keys = []
        if min_q != quality:
            jobs.append((min_q, *ladder[0]))
            keys.append((0, "floor"))
        for i, (fps, size) in enumerate(ladder[1:], start=1):
            jobs.append((quality, fps, size))
            keys.append((i, "quality"))
            if min_q != quality:
                jobs.append((min_q, fps, size))
                keys.append((i, "floor"))
        probed = dict(zip(keys, probe_many(jobs)))

        for i, (fps, size) in enumerate(ladder):
            buf = first if i == 0 else probed[(i, "quality")]
            if len(buf) <= MAX_STICKER_FILESIZE:
                return buf
            if min_q == quality:
                continue
            floor = probed[(i, "floor")]
            if len(floor) > MAX_STICKER_FILESIZE:
                continue

            best, lo, hi = floor, min_q, quality
            while hi - lo > 4:
                mid = (lo + hi) // 2
                buf = encode(mid, fps, size)
                if len(buf) <= MAX_STICKER_FILESIZE:
                    best, lo = buf, mid
                else:
                    hi = mid
            return best

        return self.cv_to_webp(
            animated=requested_animated,
            enforce_not_broken=True,
            animated_gif=animated_gif,
            max_sticker_size=max_sticker_size,
            is_webm=is_webm,
            quality=quality,
            compression_level=compression_level,
            enforce_full_duration=False,
            trim=trim,
            exif=exif,
        )

    def call(self, cmd: list[str]):
        popen = subprocess.Popen(
            cmd,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        out = popen.stdout.read()  # type: ignore
        popen.wait(10)
        if popen.returncode != 0:
            raise RuntimeError(
                # type: ignore
                f"stderr: {popen.stderr.read().decode()} Return code: {popen.returncode}"
            )
        return out

    def gif_to_mp4(self) -> bytes:
        """
        This function convertes a gif to mp4 format.
        """
        temp = tempfile.gettempdir() + "/" + uuid.uuid4().__str__() + ".mp4"
        self.call(
            [
                "ffmpeg",
                "-i",
                self.filepath,
                "-movflags",
                "faststart",
                "-pix_fmt",
                "yuv420p",
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-crf",
                "17",
                temp,
            ]
        )
        with open(temp, "rb") as file:
            buf = file.read()
        os.remove(temp)
        return buf

    def to_mp4_copy(self) -> bytes:
        """Remuxes video to MP4 container using stream copy and faststart (no re-encoding)."""
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.mp4")
        self.call(
            [
                "ffmpeg",
                "-fflags",
                "+genpts+igndts",
                "-err_detect",
                "ignore_err",
                "-max_error_rate",
                "1.0",
                "-i",
                self.filepath,
                "-map",
                "0:v",
                "-map",
                "0:a?",
                "-c:v",
                "copy",
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                temp,
                "-y",
            ]
        )
        try:
            with open(temp, "rb") as file:
                buf = file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)
        return buf

    def to_mp4_reencode(self) -> bytes:
        """Converts/re-encodes video to H.264 with AAC copy and faststart."""
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.mp4")
        self.call(
            [
                "ffmpeg",
                "-fflags",
                "+genpts+igndts",
                "-err_detect",
                "ignore_err",
                "-max_error_rate",
                "1.0",
                "-i",
                self.filepath,
                "-map",
                "0:v",
                "-map",
                "0:a?",
                "-c:v",
                "libx264",
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                temp,
                "-y",
            ]
        )
        try:
            with open(temp, "rb") as file:
                buf = file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)
        return buf

    def to_mp3(self) -> bytes:
        temp = tempfile.gettempdir() + "/" + uuid.uuid4().__str__() + ".mp3"
        self.call(
            [
                "ffmpeg",
                "-i",
                self.filepath,
                "-vn",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-b:a",
                "192k",
                temp,
            ]
        )
        with open(temp, "rb") as file:
            buf = file.read()
        os.remove(temp)
        return buf

    def to_jpeg(self) -> bytes:
        """Converts the first frame of the input image/video to JPEG bytes."""
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.jpg")
        try:
            self.call(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    self.filepath,
                    "-frames:v",
                    "1",
                    "-q:v",
                    "3",
                    temp,
                ]
            )
            with open(temp, "rb") as file:
                return file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)

    def to_png(self) -> bytes:
        """Converts the first frame of the input image/video to PNG bytes."""
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.png")
        try:
            self.call(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    self.filepath,
                    "-frames:v",
                    "1",
                    temp,
                ]
            )
            with open(temp, "rb") as file:
                return file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)

    def extract_thumbnail(
        self,
        format: ImageFormat = ImageFormat.JPG,
        size: tuple[int, int] | int | None = 200,
    ) -> bytes:
        """
        Extracts a thumbnail from a video file.

        :param format: The format of the output thumbnail, defaults to ImageFormat.JPG
        :type format: ImageFormat, optional
        :param size: The size of the output thumbnail. If an integer is provided, the thumbnail will be scaled
                     while maintaining the aspect ratio. If a tuple of two integers is provided, it will be used
                     as the exact dimensions for the thumbnail, defaults to 200
        :type size: Optional[Tuple[int, int]  |  int], optional
        :return: The bytes representing the thumbnail image.
        :rtype: bytes
        """
        extra = []
        if isinstance(size, int):
            for stream in self.extract_info().streams:
                if stream.codec_type == "video":
                    extra.extend(
                        [
                            "-vf",
                            "scale='if(gt(iw,ih),%i,-1)':'if(gt(iw,ih),-1,%i)'" % (size, size),
                        ]
                    )
        elif isinstance(size, tuple):
            extra.extend(["-s", "x".join(map(str, size))])
        return self.call(
            [
                "ffmpeg",
                "-i",
                self.filepath,
                "-vframes",
                "1",
                "-an",
                *extra,
                "-f",
                format.value,
                "-",
            ]
        )

    def trim_audio(self, duration: float) -> bytes:
        """
        Trim audio to specified duration in seconds.

        :param duration: Duration in seconds to trim to.
        :type duration: float
        :return: Trimmed audio bytes in original format.
        :rtype: bytes
        """
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.mp3")
        self.call(
            [
                "ffmpeg",
                "-y",
                "-i",
                self.filepath,
                "-t",
                f"{duration:.3f}",
                "-vn",  # drop any cover art / video stream
                "-map_metadata",
                "-1",  # strip tags
                "-c:a",
                "libopus",
                "-b:a",
                "64k",
                "-ar",
                "48000",  # Opus native rate
                "-ac",
                "1",  # mono, like voice notes
                "-application",
                "voip",
                "-f",
                "ogg",
                temp,
            ]
        )
        try:
            with open(temp, "rb") as file:
                buf = file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)
        return buf

    def waveform(self, duration: int, n: int = 64) -> tuple[bytes, int]:
        # -t 0 makes ffmpeg produce no samples at all (e.g. a sub-second
        # sticker truncated to int(0.5) == 0), which must not fail the send
        duration = max(1, duration)
        temp = os.path.join(tempfile.gettempdir(), f"{uuid.uuid4()}.pcm")
        try:
            self.call(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    self.filepath,
                    "-t",
                    str(duration),
                    "-vn",
                    "-f",
                    "s16le",
                    "-ac",
                    "1",
                    "-ar",
                    "8000",
                    temp,
                ]
            )
            with open(temp, "rb") as file:
                pcm = file.read()
        finally:
            if os.path.exists(temp):
                os.remove(temp)

        samples = array.array("h")
        samples.frombytes(pcm[: len(pcm) // 2 * 2])
        if not samples:
            # Nothing decoded (silent/short/corrupt input): the waveform is
            # cosmetic metadata, so report a flat one instead of failing
            return bytes(n), duration

        seconds = min(duration, max(1, round(len(samples) / 8000)))
        if len(samples) < n:
            return bytes(n), seconds

        step = len(samples) // n
        rms = [
            math.sqrt(sum(x * x for x in samples[i * step : (i + 1) * step]) / step)
            for i in range(n)
        ]
        peak = max(rms) or 1
        return bytes(int(r / peak * 100) for r in rms), seconds

    @staticmethod
    def _webp_duration(path: str) -> float:
        total_ms = 0
        try:
            with open(path, "rb") as f:
                head = f.read(12)
                if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WEBP":
                    return 0.0
                while True:
                    hdr = f.read(8)
                    if len(hdr) < 8:
                        break
                    tag = hdr[:4]
                    size = int.from_bytes(hdr[4:], "little")
                    pad = size & 1
                    if tag == b"ANMF" and size >= 15:
                        f.seek(12, 1)
                        frame_ms = int.from_bytes(f.read(3), "little")
                        if frame_ms == 0:
                            frame_ms = 100
                        total_ms += frame_ms
                        f.seek(size - 15 + pad, 1)
                    else:
                        f.seek(size + pad, 1)
        except OSError:
            return 0.0
        return total_ms / 1000

    def extract_info(self) -> FFProbeInfo:
        """
        Extracts media file information using ffprobe tool.

        This method uses ffprobe, a tool from the FFmpeg package, to extract
        information about a media file. It returns the information in the form of
        an FFProbeInfo object, which contains the format and streams of the media file.

        :return: An FFProbeInfo object containing the format and streams of the media file.
        :rtype: FFProbeInfo
        """
        data = json.loads(
            self.call(
                [
                    "ffprobe",
                    "-i",
                    self.filepath,
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                ]
            )
        )
        streams: list[dict] = data["streams"]
        format: dict = data["format"]
        fmt = Format(**{i: format.get(i, None) for i, _ in Format.__dataclass_fields__.items()})
        try:
            has_duration = float(fmt.duration or 0) > 0
        except (TypeError, ValueError):
            has_duration = False
        if not has_duration:
            webp_seconds = self._webp_duration(self.filepath)
            if webp_seconds > 0:
                fmt = replace(fmt, duration=webp_seconds)
        return FFProbeInfo(
            format=fmt,
            streams=[
                Stream(
                    **{
                        field: data.get(field, None)
                        for field, _ in Stream.__dataclass_fields__.items()
                    }
                )
                for data in streams
            ],
        )
