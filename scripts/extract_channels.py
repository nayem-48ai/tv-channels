#!/usr/bin/env python3
"""Merge all available channel sources into one normalized raw channel list.

Sources, in priority order:
  1. committed seed files in sources/          (always present, offline-safe)
  2. playlists downloaded by fetch_source.py   (artifacts/remote/)
  3. playlists/configs embedded in an APK      (zip parsing, apktool, jadx)

APK analysis is best-effort and sandboxed: it only ever reads files inside the
artifacts temp directory, uses timeouts, and never executes APK code.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    atomic_write_json,
    configure_logging,
    iter_source_files,
    normalize_name,
    parse_m3u,
    parse_txt_channels,
    read_text_file,
    utc_now_iso,
)
from wala_hardcoded import extract_toffee_hardcoded  # noqa: E402

URL_IN_BYTES = re.compile(rb"https?://[^\x00-\x20\"'<>\\\]]{8,500}")
TOFFEE_SLUG_RE = re.compile(r"/cdn/live/([a-z0-9_]+)/")


def _canonical_name(value: str) -> str:
    name = normalize_name(value)
    return re.sub(r"\s*\(s\d+\)\s*$", "", name).strip()


def _load_remote_playlists(artifacts: str, filename_part: str, log: Any) -> list[dict[str, Any]]:
    remote_dir = os.path.join(artifacts, "remote")
    channels: list[dict[str, Any]] = []
    if not os.path.isdir(remote_dir):
        return channels
    for name in sorted(os.listdir(remote_dir)):
        if filename_part not in name or not name.lower().endswith((".m3u", ".m3u8")):
            continue
        path = os.path.join(remote_dir, name)
        try:
            text = read_text_file(path)
        except OSError as exc:
            log.warning("Cannot read remote playlist %s: %s", path, exc)
            continue
        if "#EXTINF" in text:
            channels.extend(parse_m3u(text, source=os.path.relpath(path)))
    return channels


def apk_hardcoded_channels(apk_path: str, artifacts: str, log: Any) -> list[dict[str, Any]]:
    """Build channel records from hardcoded ToffeeLinks metadata in the APK DEX.

    This mirrors WalaTV 1.43+ behavior:
      * NewSpec entries become new channels when their toffee slug exists in the
        freshly downloaded toffee_playlist.m3u.
      * SlugTarget entries inject/attach the matching toffee stream link (and its
        label) onto the named existing channel.
      * combined_aliases attach combined_playlist.m3u streams to alias targets.
    """
    meta = extract_toffee_hardcoded(apk_path)
    new_specs = meta.get("new_specs") or []
    slug_targets = meta.get("slug_targets") or []
    aliases = meta.get("combined_aliases") or {}
    if not (new_specs or slug_targets or aliases):
        return []

    toffee_channels = _load_remote_playlists(artifacts, "toffee_playlist.m3u", log)
    by_slug: dict[str, dict[str, Any]] = {}
    for ch in toffee_channels:
        for src in ch.get("streams") or []:
            match = TOFFEE_SLUG_RE.search(str(src.get("url") or ""))
            if match:
                by_slug.setdefault(match.group(1), ch)
                break

    apk_name = os.path.basename(apk_path)
    out: list[dict[str, Any]] = []
    emitted_new = 0
    emitted_injected = 0

    for spec in new_specs:
        slug = str(spec.get("slug") or "")
        src_ch = by_slug.get(slug)
        if not src_ch:
            continue
        out.append({
            "name": str(spec.get("name") or src_ch["name"]).strip(),
            "group": str(spec.get("group") or src_ch.get("group") or "Uncategorized").strip(),
            "category": str(spec.get("source") or src_ch.get("category") or "int").strip(),
            "logo": src_ch.get("logo") or "",
            "tvg_id": "",
            "web_only": False,
            "referer": src_ch.get("referer") or "",
            "origin": src_ch.get("origin") or "",
            "streams": [dict(s) for s in src_ch.get("streams") or []],
            "source": f"apk_hardcoded_new:{apk_name}",
        })
        emitted_new += 1

    for target in slug_targets:
        slug = str(target.get("slug") or "")
        src_ch = by_slug.get(slug)
        channel_name = str(target.get("channel") or "").strip()
        if not src_ch or not channel_name:
            continue
        label = str(target.get("label") or "").strip()
        streams = []
        for idx, src in enumerate(src_ch.get("streams") or []):
            stream_copy = dict(src)
            if idx == 0:
                stream_copy["label"] = label or stream_copy.get("label") or "Primary"
            streams.append(stream_copy)
        if not streams:
            continue
        out.append({
            "name": channel_name,
            "group": str(src_ch.get("group") or "Uncategorized").strip(),
            "category": str(src_ch.get("category") or "int").strip(),
            "logo": src_ch.get("logo") or "",
            "tvg_id": "",
            "web_only": False,
            "referer": src_ch.get("referer") or "",
            "origin": src_ch.get("origin") or "",
            "streams": streams,
            "source": f"apk_hardcoded_slug:{apk_name}",
        })
        emitted_injected += 1

    if aliases:
        combined = _load_remote_playlists(artifacts, "combined_playlist.m3u", log)
        by_name: dict[str, dict[str, Any]] = {}
        for ch in combined:
            key = _canonical_name(str(ch.get("name") or ""))
            if key:
                by_name.setdefault(key, ch)
        for alias_src, alias_dst in aliases.items():
            src_ch = by_name.get(_canonical_name(str(alias_src)))
            dst_name = str(alias_dst or "").strip()
            if not src_ch or not dst_name or str(alias_src).strip() == dst_name:
                continue
            out.append({
                "name": dst_name,
                "group": str(src_ch.get("group") or "Uncategorized").strip(),
                "category": str(src_ch.get("category") or "int").strip(),
                "logo": src_ch.get("logo") or "",
                "tvg_id": "",
                "web_only": False,
                "referer": src_ch.get("referer") or "",
                "origin": src_ch.get("origin") or "",
                "streams": [dict(s) for s in src_ch.get("streams") or []],
                "source": f"apk_hardcoded_combined:{apk_name}",
            })
            emitted_injected += 1

    log.info(
        "APK hardcoded ToffeeLinks %s: %d NewSpec, %d SlugTarget, %d alias(es) -> "
        "emitted %d new-channel + %d injected-link record(s) (%d toffee slug(s) matched)",
        apk_name, len(new_specs), len(slug_targets), len(aliases),
        emitted_new, emitted_injected, len(by_slug),
    )
    return out


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Extract/normalize channels from all sources")
    parser.add_argument("--artifacts", default="artifacts", help="temp directory from fetch_source.py")
    parser.add_argument("--seed-dir", default="sources", help="committed fallback sources")
    parser.add_argument("--out", default=None, help="output JSON (default: artifacts/extracted_channels.json)")
    parser.add_argument("--apk-timeout", type=int, default=120, help="timeout per external APK tool (seconds)")
    parser.add_argument("--no-apk", action="store_true", help="skip APK inspection entirely")
    return parser.parse_args()


def parse_source_file(path: str, log: Any) -> list[dict[str, Any]]:
    try:
        text = read_text_file(path)
    except OSError as exc:
        log.warning("Cannot read %s: %s", path, exc)
        return []
    if "#EXTINF" in text:
        channels = parse_m3u(text, source=os.path.relpath(path))
    else:
        channels = parse_txt_channels(text, source=os.path.relpath(path))
    log.info("Parsed %d channel(s) from %s", len(channels), path)
    return channels


def zip_apk_playlists(apk: str, dest_dir: str, log: Any) -> list[dict[str, Any]]:
    """Read M3U/TXT-like assets straight out of the APK zip container."""
    found: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(apk) as zf:
            for info in zf.infolist():
                name = info.filename.lower()
                if info.is_dir() or info.file_size > 8 * 1024 * 1024:
                    continue
                interesting = name.endswith((".m3u", ".m3u8", ".txt")) or (
                    "channel" in name and name.endswith((".json", ".xml"))
                )
                if not interesting:
                    continue
                try:
                    raw = zf.read(info)
                except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
                    log.warning("Skipping APK entry %s: %s", info.filename, exc)
                    continue
                text = raw.decode("utf-8", "replace")
                if "#EXTINF" not in text:
                    continue
                out = os.path.join(dest_dir, "apk_" + os.path.basename(info.filename).replace("/", "_"))
                with open(out, "w", encoding="utf-8") as fh:
                    fh.write(text)
                found.extend(parse_source_file(out, log))
    except (zipfile.BadZipFile, OSError) as exc:
        log.warning("APK zip inspection failed for %s: %s", apk, exc)
    return found


def apktool_playlists(apk: str, dest_dir: str, timeout: int, log: Any) -> list[dict[str, Any]]:
    binary = shutil.which("apktool")
    if not binary:
        log.info("apktool not installed; skipping deep resource decode")
        return []
    out = os.path.join(dest_dir, "apktool_out")
    try:
        subprocess.run([binary, "d", "-f", "-o", out, apk], timeout=timeout,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("apktool failed: %s", exc)
        return []
    found: list[dict[str, Any]] = []
    for path in iter_source_files([out]):
        found.extend(parse_source_file(path, log))
    return found


def jadx_playlists(apk: str, dest_dir: str, timeout: int, log: Any) -> tuple[list[dict[str, Any]], list[str]]:
    binary = shutil.which("jadx")
    if not binary:
        log.info("jadx not installed; skipping DEX decompilation")
        return [], []
    out = os.path.join(dest_dir, "jadx_out")
    try:
        subprocess.run([binary, "-d", out, apk], timeout=timeout,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("jadx failed: %s", exc)
        return [], []
    found: list[dict[str, Any]] = []
    recovered: list[str] = []
    for root, _dirs, files in os.walk(out):
        for filename in files:
            path = os.path.join(root, filename)
            if filename.lower().endswith((".m3u", ".m3u8", ".txt")):
                found.extend(parse_source_file(path, log))
            elif filename.lower().endswith((".java", ".kt", ".smali", ".xml")):
                try:
                    with open(path, "rb") as fh:
                        data = fh.read(4 * 1024 * 1024)
                except OSError:
                    continue
                for match in URL_IN_BYTES.finditer(data):
                    url = match.group(0).decode("ascii", "ignore")
                    if url.lower().endswith((".m3u8", ".m3u")) and url not in recovered:
                        recovered.append(url)
    return found, recovered


def scan_apk_strings(apk: str, log: Any) -> list[str]:
    """Cheap best-effort URL recovery from DEX/resources without decompiling."""
    recovered: list[str] = []
    try:
        with zipfile.ZipFile(apk) as zf:
            for info in zf.infolist():
                if info.is_dir() or info.file_size > 12 * 1024 * 1024:
                    continue
                if not info.filename.lower().endswith((".dex", ".arsc", ".xml", ".properties")):
                    continue
                data = zf.read(info)
                for match in URL_IN_BYTES.finditer(data):
                    url = match.group(0).decode("ascii", "ignore")
                    if url.lower().endswith((".m3u8", ".m3u")) and url not in recovered:
                        recovered.append(url)
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        log.warning("APK string scan failed: %s", exc)
    log.info("Recovered %d playlist URL(s) from APK strings", len(recovered))
    return recovered


def main() -> int:
    args = parse_args()
    log = configure_logging("extract_channels")
    artifacts = os.path.abspath(args.artifacts)
    out = args.out or os.path.join(artifacts, "extracted_channels.json")
    out_dir = os.path.dirname(out)
    os.makedirs(out_dir, exist_ok=True)
    remote_dir = os.path.join(artifacts, "remote")
    apk_dir = os.path.join(artifacts, "apks")

    channels: list[dict[str, Any]] = []
    sources_used: list[str] = []
    apk_report: list[dict[str, Any]] = []
    recovered_urls: list[str] = []

    for path in iter_source_files([args.seed_dir, remote_dir]):
        sources_used.append(os.path.relpath(path))
        channels.extend(parse_source_file(path, log))

    if not args.no_apk and os.path.isdir(apk_dir):
        for apk in sorted(os.listdir(apk_dir)):
            if not apk.lower().endswith(".apk"):
                continue
            apk_path = os.path.join(apk_dir, apk)
            log.info("Inspecting APK %s (%d bytes)", apk, os.path.getsize(apk_path))
            before = len(channels)
            channels.extend(zip_apk_playlists(apk_path, artifacts, log))
            channels.extend(apktool_playlists(apk_path, artifacts, args.apk_timeout, log))
            extra, urls = jadx_playlists(apk_path, artifacts, args.apk_timeout, log)
            channels.extend(extra)
            channels.extend(apk_hardcoded_channels(apk_path, artifacts, log))
            recovered_urls.extend(u for u in urls if u not in recovered_urls)
            recovered_urls.extend(u for u in scan_apk_strings(apk_path, log) if u not in recovered_urls)
            apk_report.append({
                "apk": apk,
                "channels_recovered": len(channels) - before,
                "urls_recovered": len(recovered_urls),
            })
    elif args.no_apk:
        log.info("APK inspection disabled (--no-apk)")

    payload = {
        "extracted_at": utc_now_iso(),
        "sources_used": sources_used,
        "apk_report": apk_report,
        "recovered_urls": recovered_urls[:200],
        "channel_count": len(channels),
        "channels": channels,
    }
    atomic_write_json(out, payload)

    if channels:
        log.info("Extraction OK: %d raw channels from %d source file(s) -> %s",
                 len(channels), len(sources_used), out)
    else:
        log.error("EXTRACTION GUARDRAIL: 0 channels extracted. Possible WAF/geo-block/APK "
                  "obfuscation. Existing dist/* files will be preserved by build_playlists.py.")
    return 0  # build_playlists.py is the single write guardrail for dist/


if __name__ == "__main__":
    raise SystemExit(main())
