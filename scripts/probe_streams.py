#!/usr/bin/env python3
"""Probe every extracted stream URL so healthy links can be listed first.

The app's "auto-fastest" logic silently skips dead links; plain M3U clients
(Seeme, VLC, ...) usually try the first link.  This script therefore checks
each unique URL with a tiny ranged GET, in parallel, and writes a health map
that build_playlists.py uses to sort streams: working first (fastest first),
unknown next, definitively dead last.  No URL is ever removed.
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from common import (  # noqa: E402
    DEFAULT_UA,
    atomic_write_json,
    configure_logging,
    utc_now_iso,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Health-probe extracted stream URLs")
    parser.add_argument("--input", default="artifacts/extracted_channels.json")
    parser.add_argument("--out", default="artifacts/stream_health.json")
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=6.0)
    return parser.parse_args()


def probe(url: str, headers: dict[str, str], timeout: float, log: Any) -> dict[str, Any]:
    request_headers = {"User-Agent": DEFAULT_UA, "Range": "bytes=0-0", "Connection": "close"}
    for key, value in (headers or {}).items():
        if str(value).strip():
            request_headers[str(key)] = str(value).strip()
    request = urllib.request.Request(url, headers=request_headers, method="GET")
    ctx = ssl.create_default_context()
    started = time.monotonic()
    result: dict[str, Any] = {"status": None, "ok": False, "bytes": 0, "ms": 0, "error": ""}
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=ctx) as response:
            data = response.read(4096)
            status = int(response.status)
            result.update({
                "status": status,
                "ok": 200 <= status < 300 and len(data) > 0,
                "bytes": len(data),
            })
    except urllib.error.HTTPError as exc:
        result["status"] = int(exc.code)
        # Some servers answer 206 only for range requests; a non-2xx is dead.
        result["error"] = f"HTTP {exc.code}"
    except Exception as exc:  # DNS, timeout, TLS, connection refused, ...
        result["error"] = f"{type(exc).__name__}: {exc}"[:200]
    result["ms"] = int((time.monotonic() - started) * 1000)
    return result


def main() -> int:
    args = parse_args()
    log = configure_logging("probe_streams")

    try:
        with open(args.input, "r", encoding="utf-8") as fh:
            extracted = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        log.error("PROBE GUARDRAIL: cannot read %s (%s); health map not written", args.input, exc)
        return 0  # soft-fail: builder treats a missing map as "no reordering"

    targets: dict[str, dict[str, str]] = {}
    for channel in extracted.get("channels") or []:
        for stream in channel.get("streams") or []:
            url = str(stream.get("url") or "").strip()
            if url and url not in targets:
                targets[url] = dict(stream.get("headers") or {})

    log.info("Probing %d unique stream URL(s) with %d workers (timeout %.1fs)",
             len(targets), max(1, args.workers), args.timeout)
    entries: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(probe, url, hdrs, args.timeout, log): url
                   for url, hdrs in targets.items()}
        for future in as_completed(futures):
            url = futures[future]
            try:
                entries[url] = future.result()
            except Exception as exc:  # never let one bad URL kill the run
                entries[url] = {"status": None, "ok": False, "bytes": 0, "ms": 0,
                                "error": f"probe error: {exc}"[:200]}

    ok = sum(1 for e in entries.values() if e.get("ok"))
    payload = {
        "probed_at": utc_now_iso(),
        "checked": len(entries),
        "healthy": ok,
        "unhealthy": len(entries) - ok,
        "entries": entries,
    }
    atomic_write_json(args.out, payload)
    log.info("Probe done: %d healthy / %d unhealthy -> %s", ok, len(entries) - ok, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
