#!/usr/bin/env python3
"""Discover and download WalaTV release/APK + fallback playlist sources.

Design notes
------------
* Nothing large is ever written outside --artifacts (which is gitignored).
* Network failures are *soft*: they are recorded in source_meta.json and the
  pipeline continues with the committed seed sources in sources/.
* Every downloaded byte is SHA-256 logged, and conditional ETag requests are
  used when a previous metadata file is present.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.parse
import uuid
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    DEFAULT_UA,
    atomic_write_json,
    configure_logging,
    discover_urls,
    fetch_bytes,
    sha256_file,
    utc_now_iso,
)
from wala_hardcoded import extract_app_list_key  # noqa: E402

SITE = "https://walatv.top/"
# Well-known endpoints observed in the app (see sources/WALA_TV_ANALYSIS.md).
KNOWN_APKS = [
    "https://walatv.top/WalaTV.apk",
    "https://walatv.top/WalaTV-Lite.apk",
]
KNOWN_PLAYLISTS = [
    # Curated WalaTV playlists (the app tries these first, in this order).
    "https://walatv.pages.dev/channels.m3u",
    "https://walatv.top/channels.m3u",
    "https://walatv.pages.dev/channels.txt",
    "https://walatv.top/channels.txt",
    # Fallback playlists hardcoded in the app's DEX (PlaylistRepository).
    # These are the sources that supply the extra "X"/backup servers for
    # channels such as Somoy TV alongside the embedded assets/channels.m3u.
    "https://raw.githubusercontent.com/shakil951/PlaylistCheck/refs/heads/main/combined_playlist.m3u",
    "https://raw.githubusercontent.com/srhady/toffee-bd/refs/heads/main/toffee_playlist.m3u",
    # DEFAULT_SOURCES from the app (used when the curated list is unavailable).
    "https://iptv-org.github.io/iptv/countries/bd.m3u",
    "https://iptv-org.github.io/iptv/countries/in.m3u",
    "https://iptv-org.github.io/iptv/categories/sports.m3u",
]
VERSION_ENDPOINTS = [
    "https://walatv.top/version.json",
    "https://walatv.top/update.json",
    "https://walatv.pages.dev/version.json",
]
# WalaTV 1.43.0+ gates the curated channels.m3u behind a signed session token.
# PlaylistRepository.fetchListToken() signs "<installId>.<versionCode>.<epochSec>"
# with HmacSHA256(appListKey) before calling /api/list-session?d=<installId>&v=<versionCode>.
WALATV_LIST_KEY = "walatv-list-key-v1-rotate-per-release"
WALATV_LIST_VERSION = 100
WALATV_APP_UA = "WalaTV/1.3"
WALATV_CURATED_HOSTS = [
    "https://walatv.pages.dev",
    "https://walatv.top",
]
WALATV_CURATED_NAME = "walatv_curated__channels.m3u"


def fetch_walatv_session_token(
    timeout: float, retries: int, log: Any, list_key: str = WALATV_LIST_KEY
) -> str | None:
    """Mint a short-lived list token the same way WalaTV's app does."""
    install_id = str(uuid.uuid4())
    ts = int(time.time())
    message = f"{install_id}.{WALATV_LIST_VERSION}.{ts}"
    signature = hmac.new(
        (list_key or WALATV_LIST_KEY).encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    url = (
        "https://walatv.top/api/list-session"
        f"?d={urllib.parse.quote(install_id)}&v={WALATV_LIST_VERSION}"
    )
    result = fetch_bytes(
        url,
        timeout=min(timeout, 12.0),
        retries=max(1, retries),
        user_agent=WALATV_APP_UA,
        extra_headers={"X-Wala-Ts": str(ts), "X-Wala-Sig": signature},
        max_bytes=1_000_000,
        logger=log,
    )
    if not result.ok:
        log.warning("WalaTV session token request failed: %s", result.error)
        return None
    try:
        payload = json.loads(result.data.decode("utf-8", "replace"))
        token = str(payload.get("token") or "").strip()
    except (json.JSONDecodeError, AttributeError) as exc:
        log.warning("WalaTV session token response was not JSON: %s", exc)
        return None
    if not token:
        log.warning("WalaTV session token response had no token")
        return None
    return token


def fetch_walatv_curated(
    artifacts: str, remote_dir: str, timeout: float, retries: int,
    max_bytes: int, log: Any, list_key: str = WALATV_LIST_KEY
) -> dict[str, Any] | None:
    """Fetch the full live WalaTV curated playlist using the signed token flow."""
    token = fetch_walatv_session_token(timeout, retries, log, list_key)
    if not token:
        return None
    for host in WALATV_CURATED_HOSTS:
        url = f"{host}/channels.m3u?t={token}"
        result = fetch_bytes(
            url,
            timeout=min(timeout, 25.0),
            retries=max(1, retries),
            user_agent=WALATV_APP_UA,
            max_bytes=max_bytes,
            logger=log,
        )
        if not result.ok:
            log.warning("WalaTV curated playlist failed at %s: %s", host, result.error)
            continue
        text = result.data.decode("utf-8", "replace")
        if "#EXTINF" not in text or text.lstrip().lower().startswith("<!doctype"):
            log.warning("WalaTV curated playlist at %s is not an M3U", host)
            continue
        dest = os.path.join(remote_dir, WALATV_CURATED_NAME)
        with open(dest, "wb") as fh:
            fh.write(result.data)
        entry = result.as_dict()
        entry["path"] = os.path.relpath(dest, artifacts)
        entry["auth"] = "session-token"
        entry["channel_lines"] = text.count("#EXTINF")
        log.info(
            "Saved signed WalaTV curated playlist %s (%d channels, sha256=%s)",
            dest, entry["channel_lines"], (entry.get("sha256") or "")[:12],
        )
        return entry
    return None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch WalaTV sources into artifacts/")
    parser.add_argument("--artifacts", default="artifacts", help="temp output directory (gitignored)")
    parser.add_argument("--seed-dir", default="sources", help="committed seed sources")
    parser.add_argument("--site", default=SITE, help="official website URL")
    parser.add_argument("--timeout", type=float, default=20.0, help="per-request timeout (seconds)")
    parser.add_argument("--retries", type=int, default=3, help="per-request retry count")
    parser.add_argument("--max-bytes", type=int, default=80 * 1024 * 1024,
                        help="max bytes per download (default 80 MiB)")
    parser.add_argument("--user-agent", default=DEFAULT_UA)
    parser.add_argument("--skip-apk", action="store_true",
                        help="skip APK download (useful for metadata-only runs)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    log = configure_logging("fetch_source")
    artifacts = os.path.abspath(args.artifacts)
    apk_dir = os.path.join(artifacts, "apks")
    remote_dir = os.path.join(artifacts, "remote")
    os.makedirs(apk_dir, exist_ok=True)
    os.makedirs(remote_dir, exist_ok=True)

    meta_path = os.path.join(artifacts, "source_meta.json")
    previous: dict[str, Any] = {}
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                previous = json.load(fh)
        except (json.JSONDecodeError, OSError):
            previous = {}

    meta: dict[str, Any] = {
        "generated_at": utc_now_iso(),
        "site": args.site,
        "user_agent": args.user_agent,
        "apks": [],
        "playlists": [],
        "version_info": None,
        "errors": [],
        "seed_sources": [],
    }

    # 1) Homepage -> discover APK / playlist links.
    log.info("Discovering sources from %s", args.site)
    homepage = fetch_bytes(args.site, timeout=args.timeout, retries=args.retries,
                           user_agent=args.user_agent, max_bytes=args.max_bytes, logger=log)
    meta["homepage"] = homepage.as_dict()
    discovered = {"apks": [], "playlists": []}
    if homepage.ok:
        discovered = discover_urls(homepage.data, args.site)
        with open(os.path.join(artifacts, "homepage.html"), "wb") as fh:
            fh.write(homepage.data)
        log.info("Discovered %d APK(s), %d playlist(s) in homepage",
                 len(discovered["apks"]), len(discovered["playlists"]))
    else:
        meta["errors"].append(f"homepage: {homepage.error}")

    apk_urls = list(dict.fromkeys(KNOWN_APKS + discovered["apks"]))
    playlist_urls = list(dict.fromkeys(KNOWN_PLAYLISTS + discovered["playlists"]))

    # 2) Version metadata (informational only).
    for endpoint in VERSION_ENDPOINTS:
        result = fetch_bytes(endpoint, timeout=min(args.timeout, 12.0), retries=2,
                             user_agent=args.user_agent, max_bytes=1_000_000, logger=log)
        if result.ok:
            try:
                meta["version_info"] = json.loads(result.data.decode("utf-8", "replace"))
                meta["version_info_source"] = endpoint
                break
            except json.JSONDecodeError:
                meta["version_info"] = result.data[:2000].decode("utf-8", "replace")
                meta["version_info_source"] = endpoint
                break

    # The version endpoint is authoritative about the current APK location.
    version_apk = None
    if isinstance(meta.get("version_info"), dict):
        version_apk = meta["version_info"].get("apkUrl")
    if version_apk and isinstance(version_apk, str) and version_apk.startswith(("http://", "https://")):
        apk_urls.insert(0, version_apk)
        log.info("Version endpoint points to APK: %s", version_apk)

    # 3) Download APKs to artifacts only (never into the repo tree).
    if args.skip_apk:
        log.info("APK download skipped (--skip-apk)")
    else:
        for url in apk_urls[:6]:  # bound work on hostile/misparsed pages
            parsed_url = urllib.parse.urlparse(url)
            basename = os.path.basename(parsed_url.path)
            host = re.sub(r"[^A-Za-z0-9-]", "_", parsed_url.netloc)
            name = re.sub(r"[^A-Za-z0-9._-]", "_", f"{host}_{basename}") or "release.apk"
            dest = os.path.join(apk_dir, name)
            etag = None
            prior = next((a for a in previous.get("apks", []) if a.get("url") == url), None)
            if prior and prior.get("ok") and os.path.isfile(dest):
                etag = (prior.get("etag") or "").strip() or None
            headers = {"If-None-Match": etag} if etag else None
            result = fetch_bytes(url, timeout=args.timeout, retries=args.retries,
                                 user_agent=args.user_agent, extra_headers=headers,
                                 max_bytes=args.max_bytes, logger=log)
            if result.ok and result.data[:2] == b"PK":
                with open(dest, "wb") as fh:
                    fh.write(result.data)
                entry = result.as_dict()
                entry["path"] = os.path.relpath(dest, artifacts)
                entry["disk_sha256"] = sha256_file(dest)
                meta["apks"].append(entry)
                log.info("Saved APK %s sha256=%s", dest, entry["disk_sha256"])
            elif result.ok:
                msg = f"{url}: downloaded data is not a ZIP/APK (bad signature)"
                log.warning(msg)
                meta["errors"].append(msg)
            else:
                meta["errors"].append(f"{url}: {result.error}")

    # 3b) Resolve the signing key dynamically from the freshly downloaded APK DEX
    # so future WalaTV key rotations keep working without code changes, then
    # fetch the signed live curated playlist.
    list_key = WALATV_LIST_KEY
    list_key_source = "embedded-default"
    for apk_entry in meta["apks"]:
        apk_path = os.path.join(artifacts, apk_entry.get("path") or "")
        if apk_entry.get("path") and os.path.isfile(apk_path):
            extracted_key = extract_app_list_key(apk_path)
            if extracted_key:
                list_key = extracted_key
                list_key_source = "apk-dex"
                log.info("Using WalaTV list-session key extracted from %s", apk_entry["path"])
                break
    meta["wala_list_key_source"] = list_key_source

    curated_entry = fetch_walatv_curated(
        artifacts, remote_dir, args.timeout, args.retries, args.max_bytes, log, list_key
    )
    if curated_entry:
        meta["playlists"].append(curated_entry)
    else:
        meta["errors"].append(
            "WalaTV signed curated playlist unavailable; using plain/fallback sources and seeds"
        )

    # 4) Download fallback playlists (M3U/TXT) into artifacts/remote.
    for url in playlist_urls[:16]:
        parsed = urllib.parse.urlparse(url)
        name = os.path.basename(parsed.path)
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "remote_playlist.m3u"
        if not name.lower().endswith((".m3u", ".m3u8", ".txt")):
            name += ".m3u"
        # Prefix the host so two hosts serving channels.m3u never overwrite
        # each other in artifacts/remote (we want every server, not just one).
        host = re.sub(r"[^A-Za-z0-9_-]", "_", parsed.netloc)
        name = f"{host}__{name}"
        dest = os.path.join(remote_dir, name)
        prior = next((p for p in previous.get("playlists", []) if p.get("url") == url), None)
        etag = (prior.get("etag") or "").strip() if prior else ""
        result = fetch_bytes(url, timeout=min(args.timeout, 25.0), retries=args.retries,
                             user_agent=args.user_agent,
                             extra_headers={"If-None-Match": etag} if etag else None,
                             max_bytes=args.max_bytes, logger=log)
        if result.ok:
            head = result.data[:512].lstrip().lower()
            if head.startswith((b"<!doctype", b"<html")):
                msg = f"{url}: response looks like HTML, not a playlist (SPA catch-all)"
                log.warning(msg)
                meta["errors"].append(msg)
                continue
            with open(dest, "wb") as fh:
                fh.write(result.data)
            entry = result.as_dict()
            entry["path"] = os.path.relpath(dest, artifacts)
            meta["playlists"].append(entry)
            log.info("Saved playlist %s sha256=%s", dest, entry["sha256"])
        else:
            meta["errors"].append(f"{url}: {result.error}")

    # 5) Record committed seed sources so the extract step always has a fallback.
    if os.path.isdir(args.seed_dir):
        for root, _dirs, files in os.walk(args.seed_dir):
            for filename in sorted(files):
                if filename.lower().endswith((".m3u", ".m3u8", ".txt")):
                    path = os.path.join(root, filename)
                    meta["seed_sources"].append({
                        "path": os.path.relpath(path),
                        "sha256": sha256_file(path),
                        "bytes": os.path.getsize(path),
                    })

    atomic_write_json(meta_path, meta)
    ok_apk = sum(1 for a in meta["apks"] if a.get("ok"))
    ok_pl = sum(1 for p in meta["playlists"] if p.get("ok"))
    log.info("Fetch summary: %d APK(s), %d playlist(s), %d seed source(s), %d warning(s)",
             ok_apk, ok_pl, len(meta["seed_sources"]), len(meta["errors"]))
    if not ok_apk and not ok_pl:
        log.warning("No remote sources downloaded; extractor will rely on committed seed sources.")
    return 0  # soft-fail by design: downstream steps use seeds/fallbacks


if __name__ == "__main__":
    raise SystemExit(main())
