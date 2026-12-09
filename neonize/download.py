import hashlib
import os
import platform
import shutil
from pathlib import Path

import requests
from tqdm import tqdm

from .utils.platform import arch_normalizer, generated_name

__GONEONIZE_VERSION__ = "0.3.13.10"
__GIT_RELEASE_URL__ = "https://github.com/Pah-0/neonize"
# webp-rs (parallel sticker encoder) ships as a release asset of this
# repo under its own tag, next to the goneonize library assets.
__WEBPRS_VERSION__ = "0.1.3"
__WEBPRS_RELEASE_URL__ = "https://github.com/Pah-0/wwebp-rs"


class UnsupportedPlatform(Exception):
    pass


def library_path(versioned: bool = True) -> Path:
    """Where the goneonize shared library lives.

    Downloaded libraries carry their version in the file name, so upgrading
    neonize with pip never picks up a library left behind by an older version
    (pip doesn't know about files downloaded at runtime and leaves them in
    place). The unversioned name is the library bundled into wheels and local
    builds, next to a ``.version`` marker naming its version.
    """
    name = Path(generated_name())
    if not versioned:
        return Path(__file__).parent / name.name
    return Path(__file__).parent / f"{name.stem}-{__GONEONIZE_VERSION__}{name.suffix}"


def __download(url: str, fname: str, chunk_size=1024):
    resp = requests.get(url, stream=True, timeout=30)
    if resp.status_code != 200:
        resp.close()
        raise UnsupportedPlatform(generated_name())
    total = int(resp.headers.get("content-length", 0))
    with (
        open(fname, "wb") as file,
        tqdm(
            desc=Path(fname).name,
            total=total,
            unit="iB",
            unit_scale=True,
            unit_divisor=1024,
        ) as bar,
    ):
        for data in resp.iter_content(chunk_size=chunk_size):
            size = file.write(data)
            bar.update(size)
        bar.n = total
    bar.close()


def download() -> Path:
    """Download this version's library and return its path.

    The file is written under a temporary name and renamed into place, so a
    library that is already loaded is never overwritten.
    """
    dest = library_path()
    part = dest.with_name(dest.name + ".part")
    try:
        __download(
            f"{__GIT_RELEASE_URL__}/releases/download/{__GONEONIZE_VERSION__}/{generated_name()}",
            str(part),
        )
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)
    return dest


# wwebp-rs release assets use {386, arm, amd64, arm64, riscv64}; the
# shared arch_normalizer only maps aarch64/x86_64, so map the machine
# strings 32-bit platforms report onto the asset names here.
_WEBP_RS_ARCH = {
    "i386": "386",
    "i486": "386",
    "i586": "386",
    "i686": "386",
    "x86": "386",
    "arm": "arm",
    "armv6l": "arm",
    "armv7l": "arm",
    "armv8l": "arm",
    "armhf": "arm",
}


def _webp_rs_os_arch() -> tuple[str, str, str]:
    os_name = platform.system().lower()
    if os_name == "linux" and "android" in os.popen("uname -a").read().lower():
        os_name = "android"
    machine = platform.machine().lower()
    arch = _WEBP_RS_ARCH.get(machine) or arch_normalizer(machine)
    ext = ".exe" if os_name == "windows" else ""
    return os_name, arch, ext


def webp_rs_asset_name() -> str:
    """Release asset name, e.g. ``wwebp-rs-linux-amd64``."""
    os_name, arch, ext = _webp_rs_os_arch()
    return f"wwebp-rs-{os_name}-{arch}{ext}"


def webp_rs_path(versioned: bool = True) -> Path:
    """Where the webp-rs binary lives (mirrors :func:`library_path`)."""
    os_name, arch, ext = _webp_rs_os_arch()
    if not versioned:
        return Path(__file__).parent / webp_rs_asset_name()
    return Path(__file__).parent / f"wwebp-rs-{__WEBPRS_VERSION__}-{os_name}-{arch}{ext}"


def find_webp_rs() -> Path | None:
    """Locate an existing webp-rs binary without downloading.

    Order: ``NEONIZE_WWEBP_RS_PATH`` env override (legacy ``NEONIZE_WEBP_RS_PATH`` also accepted),
    the versioned download cache, a bundled unversioned binary next
    to this package, then ``wwebp-rs`` on PATH.
    """
    candidates: list[Path] = []
    for var in ("NEONIZE_WWEBP_RS_PATH", "WWEBP_RS_PATH", "NEONIZE_WEBP_RS_PATH", "WEBP_RS_PATH"):
        if os.environ.get(var):
            candidates.append(Path(os.environ[var]))
    candidates += [webp_rs_path(), webp_rs_path(versioned=False)]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    on_path = shutil.which("wwebp-rs") or shutil.which("webp-rs")
    return Path(on_path) if on_path else None


_wwebp_rs_cache: Path | None = None
_wwebp_rs_tried = False


def ensure_webp_rs() -> Path | None:
    """Find webp-rs, downloading it once if necessary.

    Returns None when unavailable (e.g. no release asset for this
    platform yet) -- callers fall back to the ffmpeg path.
    """
    global _wwebp_rs_cache, _wwebp_rs_tried
    if _wwebp_rs_tried:
        return _wwebp_rs_cache
    _wwebp_rs_tried = True
    _wwebp_rs_cache = find_webp_rs()
    if _wwebp_rs_cache is None:
        try:
            _wwebp_rs_cache = download_webp_rs()
        except Exception:
            _wwebp_rs_cache = None
    return _wwebp_rs_cache


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _expected_webp_rs_checksum() -> str | None:
    """Expected SHA-256 of this platform's asset from its
    ``.sha256`` release sidecar, or None when the release has
    no sidecar (pre-0.1.3 releases) or it cannot be fetched.
    A present-but-mismatching checksum is always fatal in
    :func:`download_webp_rs`; a missing one is accepted for
    backward compatibility with older pinned releases."""
    url = (
        f"{__WEBPRS_RELEASE_URL__}/releases/download/"
        f"wwebp-rs-v{__WEBPRS_VERSION__}/{webp_rs_asset_name()}.sha256"
    )
    try:
        resp = requests.get(url, timeout=30)
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return None
    parts = resp.text.split()
    return parts[0].lower() if parts else None


def download_webp_rs() -> Path:
    """Download the webp-rs release asset and return its path.

    The download is verified against the release's ``.sha256``
    sidecar when one exists; a mismatch deletes the file and
    raises, which ``ensure_webp_rs`` turns into the ffmpeg
    fallback. (Already-downloaded cache files are trusted as
    local FS state and not re-verified on every startup.)
    """
    dest = webp_rs_path()
    part = dest.with_name(dest.name + ".part")
    try:
        __download(
            f"{__WEBPRS_RELEASE_URL__}/releases/download/"
            f"wwebp-rs-v{__WEBPRS_VERSION__}/{webp_rs_asset_name()}",
            str(part),
        )
        os.replace(part, dest)
        os.chmod(dest, 0o755)
        expected = _expected_webp_rs_checksum()
        if expected is not None and _sha256_file(dest) != expected:
            dest.unlink(missing_ok=True)
            raise RuntimeError(
                f"wwebp-rs checksum mismatch for {webp_rs_asset_name()} "
                f"(expected sha256 {expected}); refusing downloaded binary"
            )
    finally:
        part.unlink(missing_ok=True)
    return dest


if __name__ == "__main__":
    download()
