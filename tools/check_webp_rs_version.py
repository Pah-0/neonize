#!/usr/bin/env python3
"""Check neonize's pinned wwebp-rs version against Pah-0/wwebp-rs.

``__WEBPRS_VERSION__`` in ``neonize/download.py`` is bumped by
hand; this script queries the GitHub API and reports drift:

    python3 tools/check_webp_rs_version.py [--allow-stale]

Exit codes: 0 = pinned version is the latest release (or
``--allow-stale`` was given and the pinned release exists),
1 = pinned release missing or stale, 2 = network/API error.
"""

import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.github.com/repos/Pah-0/wwebp-rs"


def pinned_version() -> str:
    text = (Path(__file__).parent.parent / "neonize" / "download.py").read_text()
    match = re.search(r'__WEBPRS_VERSION__\s*=\s*"([^"]+)"', text)
    if not match:
        sys.exit("could not find __WEBPRS_VERSION__ in neonize/download.py")
    return match.group(1)


def get_json(url: str):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "neonize-version-check",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def latest_via_redirect() -> str | None:
    """Latest tag via the web redirect (no API rate limit)."""
    req = urllib.request.Request(
        "https://github.com/Pah-0/wwebp-rs/releases/latest",
        headers={"User-Agent": "neonize-version-check"},
        method="HEAD",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        match = re.search(r"/releases/tag/(wwebp-rs-v[^/]+)", resp.geturl())
    return match.group(1) if match else None


def main() -> int:
    allow_stale = "--allow-stale" in sys.argv
    pin = pinned_version()
    want = f"wwebp-rs-v{pin}"
    try:
        latest = get_json(f"{API}/releases/latest")["tag_name"]
    except Exception as exc:  # noqa: BLE001 - fall back to the redirect
        try:
            latest = latest_via_redirect()
        except Exception:  # noqa: BLE001
            latest = None
        if latest is None:
            print(f"error: cannot query latest wwebp-rs release: {exc}", file=sys.stderr)
            return 2
    if latest == want:
        print(f"ok: __WEBPRS_VERSION__={pin} matches latest release {latest}")
        return 0
    try:
        exists = get_json(f"{API}/releases/tags/{want}").get("tag_name") == want
    except Exception:  # noqa: BLE001 - API may be rate-limited; try the web URL
        try:
            req = urllib.request.Request(
                f"https://github.com/Pah-0/wwebp-rs/releases/tag/{want}",
                headers={"User-Agent": "neonize-version-check"},
                method="HEAD",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                exists = resp.status == 200
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                print(f"error: cannot check pinned release {want}: {exc}", file=sys.stderr)
                return 2
            exists = False
        except Exception as exc:  # noqa: BLE001
            print(f"error: cannot check pinned release {want}: {exc}", file=sys.stderr)
            return 2
    if not exists:
        print(f"error: pinned release {want} not found", file=sys.stderr)
        return 1
    latest_ver = latest.removeprefix("wwebp-rs-v")
    msg = f"warning: pinned wwebp-rs {pin} exists but latest is {latest_ver}"
    if allow_stale:
        print(msg, file=sys.stderr)
        return 0
    print(
        f"{msg}\nrun with --allow-stale to accept, or bump "
        f"__WEBPRS_VERSION__ in neonize/download.py to {latest_ver}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
