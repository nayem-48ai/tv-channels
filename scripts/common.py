"""Shared helpers for the wala-playlist-pusher pipeline.

Only the Python standard library is required.  Everything is intentionally
defensive: network/DNS/WAF problems raise controlled errors that callers can
log and continue from (the committed seed sources are the safety net).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Iterable

DEFAULT_UA = (
    "Mozilla/5.0 (Linux; Android 13; TV) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 "
    "wala-playlist-pusher/1.0 (+https://github.com/nayem-48ai/tv-channels)"
)

_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)="([^"]*)"')
_KV_RE = re.compile(r"([A-Za-z0-9_-]+)=([^\s]+)")


def configure_logging(name: str = "wala") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%SZ")
    )
    handler.formatter.converter = time.gmtime
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_write_text(path: str, text: str) -> None:
    """Write text via a temp file + os.replace so readers never see a partial file."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_json(path: str, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


class FetchResult:
    def __init__(self, url: str, ok: bool, data: bytes = b"", status: int | None = None,
                 error: str = "", headers: dict[str, str] | None = None, attempts: int = 0):
        self.url = url
        self.ok = ok
        self.data = data
        self.status = status
        self.error = error
        self.headers = headers or {}
        self.attempts = attempts

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "ok": self.ok,
            "status": self.status,
            "attempts": self.attempts,
            "bytes": len(self.data),
            "sha256": sha256_bytes(self.data) if self.data else None,
            "etag": self.headers.get("ETag"),
            "last_modified": self.headers.get("Last-Modified"),
            "error": self.error or None,
        }


def fetch_bytes(
    url: str,
    *,
    timeout: float = 20.0,
    retries: int = 3,
    user_agent: str = DEFAULT_UA,
    extra_headers: dict[str, str] | None = None,
    max_bytes: int = 80 * 1024 * 1024,
    logger: logging.Logger | None = None,
) -> FetchResult:
    """GET a URL with retries/backoff, gzip support and a hard size cap."""
    log = logger or configure_logging()
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,bn;q=0.8",
        "Connection": "close",
    }
    if extra_headers:
        headers.update(extra_headers)
    ctx = ssl.create_default_context()
    last_error = ""
    last_status: int | None = None
    final_headers: dict[str, str] = {}
    attempts = 0

    for attempt in range(1, retries + 1):
        attempts = attempt
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=ctx) as response:
                last_status = getattr(response, "status", None)
                final_headers = {k.lower(): v for k, v in response.headers.items()}
                raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    return FetchResult(url, False, status=last_status,
                                       error=f"response exceeded {max_bytes} bytes",
                                       headers=final_headers, attempts=attempts)
                if final_headers.get("content-encoding", "").lower() == "gzip":
                    try:
                        raw = gzip.decompress(raw)
                    except OSError as exc:
                        return FetchResult(url, False, status=last_status,
                                           error=f"gzip decompress failed: {exc}",
                                           headers=final_headers, attempts=attempts)
                log.info("GET %s -> %s (%d bytes)", url, last_status, len(raw))
                return FetchResult(url, True, raw, last_status, "", final_headers, attempts)
        except urllib.error.HTTPError as exc:
            last_status = exc.code
            last_error = f"HTTP {exc.code} {exc.reason}"
            # 4xx (except 429) will not heal on retry.
            if 400 <= exc.code < 500 and exc.code != 429:
                break
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < retries:
            backoff = min(2 ** (attempt - 1), 8)
            log.warning("Attempt %d/%d failed for %s (%s); retrying in %ss",
                        attempt, retries, url, last_error, backoff)
            time.sleep(backoff)

    log.error("Fetch failed: %s (%s)", url, last_error)
    return FetchResult(url, False, status=last_status, error=last_error,
                       headers=final_headers, attempts=attempts)


def discover_urls(html: bytes, base_url: str) -> dict[str, list[str]]:
    """Pull APK + playlist URLs out of an HTML page (absolute or relative)."""
    text = html.decode("utf-8", errors="replace")
    candidates = re.findall(r'''(?:href|src)\s*=\s*["']([^"']+)["']''', text, flags=re.I)
    candidates += re.findall(r'''["']([^"']+\.(?:apk|m3u|m3u8|txt)(?:\?[^"']*)?)["']''', text, flags=re.I)
    apks: list[str] = []
    playlists: list[str] = []
    for raw in candidates:
        url = urllib.parse.urljoin(base_url, raw.strip())
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            continue
        path = parsed.path.lower()
        if path.endswith(".apk"):
            if url not in apks:
                apks.append(url)
        elif path.endswith((".m3u", ".m3u8", ".txt")):
            if url not in playlists:
                playlists.append(url)
    return {"apks": apks, "playlists": playlists}


def normalize_url(value: str) -> str:
    value = value.strip().strip('"').strip("'")
    return value.split("#EXTVLCOPT", 1)[0].strip()


def valid_stream_url(value: str) -> bool:
    if not value or any(ch.isspace() for ch in value):
        return False
    parsed = urllib.parse.urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def normalize_name(value: str) -> str:
    value = value.strip()
    value = re.sub(r"\s+", " ", value)
    return value.casefold()


def slug_id(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    return slug or "channel"


def _attr_map(extinf: str) -> tuple[dict[str, str], str]:
    attrs: dict[str, str] = {}
    for key, val in _ATTR_RE.findall(extinf):
        attrs[key.lower()] = val.strip()
    remainder = _ATTR_RE.sub(" ", extinf)
    name = ""
    if "," in remainder:
        name = remainder.rsplit(",", 1)[1].strip()
    else:
        name = remainder.replace("#EXTINF:-1", "").strip().strip(":")
    return attrs, name


def _backup_keys(attrs: dict[str, str]) -> list[str]:
    keys = [k for k in attrs if re.fullmatch(r"x-backup\d*", k)]

    def order(k: str) -> int:
        m = re.search(r"(\d+)$", k)
        return int(m.group(1)) if m else 0

    return sorted(keys, key=order)


def parse_m3u(text: str, source: str = "inline") -> list[dict[str, Any]]:
    """Parse an extended M3U (or the WalaTV .txt variant) into raw channels.

    Supports tvg-logo/tvg-id/tvg-name, group-title, x-cat, x-web, x-backup*,
    x-link-labels, x-referer, x-origin, #EXTGRP and #EXTVLCOPT header lines.
    """
    channels: list[dict[str, Any]] = []
    pending_attrs: dict[str, str] = {}
    pending_name = ""
    pending_headers: dict[str, str] = {}
    pending_group = ""

    def flush(url: str) -> None:
        nonlocal pending_attrs, pending_name, pending_headers, pending_group
        url = normalize_url(url)
        if not valid_stream_url(url):
            pending_attrs, pending_name, pending_headers, pending_group = {}, "", {}, ""
            return
        attrs = dict(pending_attrs)
        group = pending_group or attrs.get("group-title", "") or "Uncategorized"
        labels = [x.strip() for x in attrs.get("x-link-labels", "").split(",") if x.strip()]
        streams: list[dict[str, Any]] = [{
            "label": labels[0] if labels else "Primary",
            "url": url,
            "headers": dict(pending_headers),
        }]
        for idx, key in enumerate(_backup_keys(attrs), start=1):
            backup = normalize_url(attrs[key])
            if not valid_stream_url(backup):
                continue
            streams.append({
                "label": labels[idx] if idx < len(labels) else f"Link {idx + 1}",
                "url": backup,
                "headers": dict(pending_headers),
            })
        name = pending_name or attrs.get("tvg-name") or f"Channel {len(channels) + 1}"
        channels.append({
            "name": name.strip(),
            "group": group.strip(),
            "category": attrs.get("x-cat", "int").strip() or "int",
            "logo": attrs.get("tvg-logo", "").strip(),
            "tvg_id": attrs.get("tvg-id", "").strip(),
            "web_only": attrs.get("x-web", "") in ("1", "true", "yes"),
            "referer": attrs.get("x-referer", "").strip() or pending_headers.get("Referer", ""),
            "origin": attrs.get("x-origin", "").strip() or pending_headers.get("Origin", ""),
            "streams": streams,
            "source": source,
        })
        pending_attrs, pending_name, pending_headers, pending_group = {}, "", {}, ""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#EXTM3U") or line.startswith("#EXT-X-"):
            continue
        if line.startswith("#EXTINF"):
            pending_attrs, pending_name = _attr_map(line)
            continue
        if line.startswith("#EXTGRP:"):
            pending_group = line.split(":", 1)[1].strip()
            continue
        if line.startswith("#EXTVLCOPT:"):
            option = line.split(":", 1)[1].strip()
            for key, val in _KV_RE.findall(option):
                k = key.lower()
                if k in ("http-referrer", "referer"):
                    pending_headers["Referer"] = val
                elif k in ("http-origin", "origin"):
                    pending_headers["Origin"] = val
                elif k in ("http-user-agent", "user-agent"):
                    pending_headers["User-Agent"] = val
            continue
        if line.startswith("#"):
            # Playlist-level comments / KODIPROP entries: ignore.
            continue
        flush(line)
    return channels


def parse_txt_channels(text: str, source: str = "inline") -> list[dict[str, Any]]:
    """Parse a simple pipe/tab separated fallback list.

    Accepted columns (first two required, rest optional, in order):
        name | group | category | primary_url | backup urls (comma sep)
        | logo | referer | origin
    """
    channels: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in (line.split("|") if "|" in line else line.split("\t"))]
        if len(parts) < 4:
            continue
        name, group, category, primary = parts[0], parts[1], parts[2], parts[3]
        backups = [b.strip() for b in (parts[4].split(",") if len(parts) > 4 else []) if b.strip()]
        logo = parts[5] if len(parts) > 5 else ""
        referer = parts[6] if len(parts) > 6 else ""
        origin = parts[7] if len(parts) > 7 else ""
        urls = [primary] + backups
        streams = []
        for idx, url in enumerate(urls):
            url = normalize_url(url)
            if not valid_stream_url(url):
                continue
            streams.append({
                "label": "Primary" if idx == 0 else f"Link {idx + 1}",
                "url": url,
                "headers": {"Referer": referer, "Origin": origin} if (referer or origin) else {},
            })
        if streams:
            channels.append({
                "name": name,
                "group": group or "Uncategorized",
                "category": category or "int",
                "logo": logo,
                "tvg_id": "",
                "web_only": False,
                "referer": referer,
                "origin": origin,
                "streams": streams,
                "source": source,
            })
    return channels


def read_text_file(path: str) -> str:
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        return fh.read()


def iter_source_files(directories: Iterable[str]) -> Iterable[str]:
    extensions = (".m3u", ".m3u8", ".txt")
    for directory in directories:
        if not os.path.isdir(directory):
            continue
        for root, _dirs, files in os.walk(directory):
            for filename in sorted(files):
                if filename.lower().endswith(extensions):
                    yield os.path.join(root, filename)
