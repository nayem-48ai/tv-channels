#!/usr/bin/env python3
"""Build the distributable playlist artifacts from extracted raw channels.

Writes only to --dist, and only when extraction produced at least one valid
channel AND the deterministic content hash changed.  This is the single guard
that protects the last-known-good playlist from WAF/geo-block/obfuscation
failures upstream.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    atomic_write_json,
    atomic_write_text,
    configure_logging,
    normalize_name,
    normalize_url,
    parse_m3u,
    sha256_bytes,
    sha256_file,
    slug_id,
    utc_now_iso,
    valid_stream_url,
)

SCHEMA_VERSION = 1
DIST_FILES = ("channels.json", "playlist.m3u", "channels.txt", "manifest.json")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build dist/ playlist artifacts")
    parser.add_argument("--input", default="artifacts/extracted_channels.json")
    parser.add_argument("--dist", default="dist")
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    parser.add_argument("--universe-file", default="sources/walatv_channels.m3u",
                        help="committed WalaTV list defining which channels to publish")
    parser.add_argument("--extra-universe-file", action="append", default=[],
                        help="text file(s) of extra channel names to include in the universe (one per line)")
    parser.add_argument("--stream-health", default="",
                        help="JSON from probe_streams.py; healthy links are listed first")
    parser.add_argument("--all-channels", action="store_true",
                        help="publish every channel from every source (not just WalaTV channels)")
    return parser.parse_args()


def load_stream_health(path: str, log: Any) -> dict[str, dict[str, Any]]:
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        entries = data.get("entries") or {}
        log.info("Stream health map: %d healthy / %d checked from %s",
                 sum(1 for e in entries.values() if e.get("ok")), len(entries), path)
        return entries
    except (OSError, json.JSONDecodeError, AttributeError) as exc:
        log.warning("Cannot read stream health map %s (%s); keeping source order", path, exc)
        return {}


def order_streams(streams: list[dict[str, Any]], health: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Working links first (fastest first), unknown next, dead links last.

    Every URL stays in the playlist — only the order changes.  Unprobed URLs
    are treated as unknown so a failed probe never silently drops a server.
    """
    indexed = list(enumerate(streams))

    def rank(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
        index, stream = item
        record = health.get(stream["url"])
        if record is None:
            return (1, 0, index)  # unknown: keep original position within tier
        if record.get("ok"):
            return (0, int(record.get("ms") or 0), index)
        if record.get("status") is not None:
            return (2, int(record["status"]), index)  # real HTTP error: last
        return (1, 0, index)  # DNS/timeout from the CI region: keep position

    return [stream for _index, stream in sorted(indexed, key=rank)]


def canonical_name(value: str) -> str:
    """Fold fallback-list server variants like 'Jamuna TV (S2)' into the channel."""
    name = normalize_name(value)
    return re.sub(r"\s*\(s\d+\)\s*$", "", name).strip()


def wala_universe(path: str, log: Any) -> set[str]:
    """Names in the embedded WalaTV list = the app's own channel universe.

    Remote fallback lists (iptv-org, combined, toffee) are used to add servers
    to these channels, not to add unrelated channels that WalaTV never shipped.
    """
    if not path or not os.path.isfile(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        log.warning("Cannot read universe file %s: %s", path, exc)
        return set()
    names = {canonical_name(ch["name"]) for ch in parse_m3u(text, source="universe")}
    log.info("WalaTV universe: %d channel name(s) from %s", len(names), path)
    return names


def extra_universe_names(paths: list[str], log: Any) -> set[str]:
    """Load extra channel names (e.g. WalaTV ToffeeLinks-only channels) into the universe."""
    names: set[str] = set()
    for path in paths or []:
        if not path or not os.path.isfile(path):
            if path:
                log.warning("Extra universe file not found: %s", path)
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    clean = line.strip()
                    if not clean or clean.startswith("#"):
                        continue
                    names.add(canonical_name(clean))
        except OSError as exc:
            log.warning("Cannot read extra universe file %s: %s", path, exc)
    if names:
        log.info("Extra universe: %d channel name(s) from %s", len(names), paths)
    return names


def emit_output(path: str, values: dict[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={value}\n")


def merge_channels(raw: list[dict[str, Any]], log: Any,
                   universe: set[str] | None = None,
                   health: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Merge every source into one entry per channel name.

    Keying on the normalized name (not name+group) is deliberate: the same
    WalaTV channel appears under "News" in the embedded list, under "Bangla"
    in the fallback list and under "Live Action" in the toffee list.  All of
    those servers belong to one channel, so they must be merged into it.
    """
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    first_seen_index: dict[str, int] = {}
    skipped = 0

    for idx, item in enumerate(raw):
        name = str(item.get("name") or "").strip()
        group = str(item.get("group") or "Uncategorized").strip() or "Uncategorized"
        if not name:
            continue
        key = canonical_name(name)
        if universe is not None and key not in universe:
            skipped += 1
            continue
        streams = item.get("streams") or []
        cleaned: list[dict[str, Any]] = []
        for stream in streams:
            url = normalize_url(str(stream.get("url") or ""))
            if not valid_stream_url(url):
                log.warning("Dropping invalid stream URL for %s: %r", name, url[:120])
                continue
            headers = {}
            for k, v in (stream.get("headers") or {}).items():
                if str(v).strip():
                    headers[str(k)] = str(v).strip()
            cleaned.append({"label": str(stream.get("label") or "Primary").strip(),
                            "url": url, "headers": headers})
        if not cleaned:
            continue

        category = str(item.get("category") or "int").strip() or "int"
        logo = str(item.get("logo") or "").strip()
        web_only = bool(item.get("web_only"))
        referer = str(item.get("referer") or "").strip()
        origin = str(item.get("origin") or "").strip()

        if key not in merged:
            order.append(key)
            first_seen_index[key] = idx
            merged[key] = {
                "name": name, "group": group, "category": category,
                "logo": logo, "web_only": web_only,
                "referer": referer, "origin": origin,
                "streams": cleaned, "seen": [],
            }
            continue

        target = merged[key]
        if not target["logo"] and logo:
            target["logo"] = logo
        if category and category != "int":
            target["category"] = category
        target["web_only"] = target["web_only"] or web_only
        target["referer"] = target["referer"] or referer
        target["origin"] = target["origin"] or origin
        known = {s["url"] for s in target["streams"]}
        for stream in cleaned:
            if stream["url"] not in known:
                known.add(stream["url"])
                target["streams"].append(stream)

    result: list[dict[str, Any]] = []
    for key in order:
        ch = merged[key]
        referer, origin = ch["referer"], ch["origin"]
        for stream in ch["streams"]:
            if referer:
                stream["headers"]["Referer"] = referer
            if origin:
                stream["headers"]["Origin"] = origin
        if health:
            ch["streams"] = order_streams(ch["streams"], health)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
        ch["id"] = f"{slug_id(ch['name'])}-{digest}"
        result.append(ch)

    # Preserve original M3U order (first-seen index) instead of alphabetical sorting
    result.sort(key=lambda c: first_seen_index.get(canonical_name(c["name"]), 999999))
    log.info("Deduplicated %d raw channel(s) -> %d unique WalaTV channel(s) "
             "(%d non-Wala entries ignored; preserving M3U order)", len(raw), len(result), skipped)
    return result


def build_categories(channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts = Counter(ch["group"] for ch in channels)
    return [
        {"id": slug_id(group), "name": group, "count": count}
        for group, count in sorted(counts.items(), key=lambda kv: normalize_name(kv[0]))
    ]


def build_payload(channels: list[dict[str, Any]], generated_at: str) -> tuple[dict[str, Any], str]:
    categories = build_categories(channels)
    public_channels = [
        {
            "id": ch["id"],
            "name": ch["name"],
            "group": ch["group"],
            "category": ch["category"],
            "logo": ch["logo"],
            "web_only": ch["web_only"],
            "streams": ch["streams"],
        }
        for ch in channels
    ]
    canonical = json.dumps(
        {"categories": categories, "channels": public_channels},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    etag_hash = sha256_bytes(canonical)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "etag_hash": etag_hash,
        "count": len(public_channels),
        "categories": categories,
        "channels": public_channels,
    }, etag_hash


def attr(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', "&quot;").replace("\n", " ")


def build_m3u(channels: list[dict[str, Any]]) -> str:
    lines = ["#EXTM3U"]
    for ch in channels:
        parts = [
            "#EXTINF:-1",
            f'tvg-id="{attr(ch["id"])}"',
            f'tvg-logo="{attr(ch["logo"])}"',
            f'group-title="{attr(ch["group"])}"',
            f'x-cat="{attr(ch["category"])}"',
        ]
        if ch["web_only"]:
            parts.append('x-web="1"')
        if ch["referer"]:
            parts.append(f'x-referer="{attr(ch["referer"])}"')
        if ch["origin"]:
            parts.append(f'x-origin="{attr(ch["origin"])}"')
        for idx, stream in enumerate(ch["streams"][1:], start=1):
            key = "x-backup" if idx == 1 else f"x-backup{idx}"
            parts.append(f'{key}="{attr(stream["url"])}"')
        labels = ",".join(s["label"] for s in ch["streams"])
        if labels:
            parts.append(f'x-link-labels="{attr(labels)}"')
        lines.append(" ".join(parts) + f",{ch['name']}")
        lines.append(ch["streams"][0]["url"])
    return "\n".join(lines) + "\n"


def build_txt(channels: list[dict[str, Any]]) -> str:
    lines = [
        "# WalaTV channel list - name | group | category | primary URL | backup URLs | logo | web_only | referer | origin",
        f"# Generated by wala-playlist-pusher ({len(channels)} channels)",
    ]
    for ch in channels:
        streams = ch["streams"]
        backups = ",".join(s["url"] for s in streams[1:])
        lines.append(" | ".join([
            ch["name"], ch["group"], ch["category"], streams[0]["url"], backups,
            ch["logo"], "1" if ch["web_only"] else "0", ch["referer"], ch["origin"],
        ]))
    return "\n".join(lines) + "\n"


def dist_is_valid(dist: str) -> bool:
    return all(os.path.isfile(os.path.join(dist, name)) and
               os.path.getsize(os.path.join(dist, name)) > 0 for name in DIST_FILES)


def main() -> int:
    args = parse_args()
    log = configure_logging("build_playlists")
    dist = os.path.abspath(args.dist)
    os.makedirs(dist, exist_ok=True)

    outputs = {"changed": "false", "channel_count": "0", "etag_hash": "", "status": "error"}
    try:
        with open(args.input, "r", encoding="utf-8") as fh:
            extracted = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        log.error("BUILD GUARDRAIL: cannot read extracted channels (%s); dist/ preserved", exc)
        emit_output(args.github_output, outputs)
        return 0

    raw = extracted.get("channels") or []
    universe = None if args.all_channels else wala_universe(args.universe_file, log)
    if universe is not None:
        universe |= extra_universe_names(args.extra_universe_file, log)
        hardcoded_names = {
            canonical_name(str(item.get("name") or ""))
            for item in raw
            if str(item.get("source") or "").startswith(
                ("apk_hardcoded_new:", "apk_hardcoded_combined:")
            )
            and str(item.get("name") or "").strip()
        }
        if hardcoded_names:
            log.info("Hardcoded APK universe: %d channel name(s)", len(hardcoded_names))
            universe |= hardcoded_names
    health = load_stream_health(args.stream_health, log)
    channels = merge_channels(raw, log, universe, health)

    if not channels:
        log.error("BUILD GUARDRAIL: 0 valid channels after parsing/validation. "
                  "No dist/* file was modified; last known good playlist preserved.")
        emit_output(args.github_output, outputs)
        return 0

    generated_at = utc_now_iso()
    payload, etag_hash = build_payload(channels, generated_at)

    previous: dict[str, Any] = {}
    manifest_path = os.path.join(dist, "manifest.json")
    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as fh:
                previous = json.load(fh)
        except (json.JSONDecodeError, OSError):
            previous = {}

    outputs["channel_count"] = str(len(channels))
    outputs["etag_hash"] = etag_hash

    if previous.get("etag_hash") == etag_hash and dist_is_valid(dist):
        log.info("No content change (etag %s). dist/ preserved, no commit needed.", etag_hash[:16])
        outputs["status"] = "unchanged"
        emit_output(args.github_output, outputs)
        return 0

    channels_json = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    m3u_text = build_m3u(channels)
    txt_text = build_txt(channels)

    raw_urls = list(dict.fromkeys(s["url"] for ch in channels for s in ch["streams"]))
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": generated_at,
        "etag_hash": etag_hash,
        "sha256": sha256_bytes(channels_json.encode("utf-8")),
        "channel_count": len(channels),
        "raw_urls": raw_urls,
        "files": {
            "channels.json": sha256_bytes(channels_json.encode("utf-8")),
            "playlist.m3u": sha256_bytes(m3u_text.encode("utf-8")),
            "channels.txt": sha256_bytes(txt_text.encode("utf-8")),
        },
        "source_count": len(extracted.get("sources_used") or []),
    }
    manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    atomic_write_text(os.path.join(dist, "channels.json"), channels_json)
    atomic_write_text(os.path.join(dist, "playlist.m3u"), m3u_text)
    atomic_write_text(os.path.join(dist, "channels.txt"), txt_text)
    atomic_write_text(manifest_path, manifest_text)

    log.info("Built %d channels, %d streams, %d categories (etag %s)",
             len(channels), len(raw_urls), len(payload["categories"]), etag_hash[:16])
    outputs["changed"] = "true"
    outputs["status"] = "updated"
    emit_output(args.github_output, outputs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
