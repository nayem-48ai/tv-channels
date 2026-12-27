# wala-playlist-pusher

Automated playlist pipeline for **Seeme** and other IPTV clients that consume
WalaTV (`com.walatv.app`, <https://walatv.top/>) channel lists.

A GitHub Actions workflow runs **every 6 hours** (and on manual dispatch),
discovers the latest release/APK and fallback playlists, extracts and normalizes
channels, and pushes fresh artifacts to this repository. Seeme only ever needs a
stable `raw.githubusercontent.com` URL — no manual list updates.

This repo is **public**; raw URLs work anonymously.

Every run (scheduled or manual) performs the **whole** loop, unattended:
download the newest WalaTV APK(s) → extract all channels and every server →
health-probe and order the servers (working first, all kept) → publish the
playlists → patch/inject premium into every APK → sign and upload the patched
APKs to the GitHub Release `v<version>-<code>`. The patch and release steps are
required: if they fail, the workflow fails loudly instead of silently skipping
them.

## Consume these URLs in Seeme

**Use these exact raw URLs (this repository):**

| Format | Raw URL |
|---|---|
| JSON (recommended, structured + headers) | `https://raw.githubusercontent.com/nayem-48ai/tv-channels/main/dist/channels.json` |
| M3U (standard players) | `https://raw.githubusercontent.com/nayem-48ai/tv-channels/main/dist/playlist.m3u` |
| TXT (human readable, pipe-separated) | `https://raw.githubusercontent.com/nayem-48ai/tv-channels/main/dist/channels.txt` |
| Manifest (hashes + metadata) | `https://raw.githubusercontent.com/nayem-48ai/tv-channels/main/dist/manifest.json` |

In **Seeme**: *Settings → Custom playlists → Add M3U/URL* and paste the M3U
URL above (or point your JSON-aware client at `channels.json`). Add up to five
custom playlists if you also keep personal lists.

> Tip: append a cache-buster for clients that cache aggressively, e.g.
> `.../dist/playlist.m3u?ts=1745000000`. Raw URLs honor standard
> `Cache-Control`/ETag headers; a query string forces a fresh fetch.

## Download and save locally, then verify

```bash
BASE="https://raw.githubusercontent.com/nayem-48ai/tv-channels/main/dist"

# Download all three formats
curl -fsSL "$BASE/channels.json" -o channels.json
curl -fsSL "$BASE/playlist.m3u" -o playlist.m3u
curl -fsSL "$BASE/channels.txt"  -o channels.txt
curl -fsSL "$BASE/manifest.json" -o manifest.json

# Verify integrity against the published SHA-256 values
sha256sum channels.json playlist.m3u channels.txt

# Compare with the manifest using Python (works on phone/termux too)
python3 - <<'PY'
import hashlib, json
m = json.load(open("manifest.json"))
for name, expected in m["files"].items():
    got = hashlib.sha256(open(name, "rb").read()).hexdigest()
    print(f"{name}: {'OK' if got == expected else 'MISMATCH'}  {got}")
print("channels:", m["channel_count"], "etag:", m["etag_hash"])
PY

# Check ETag / freshness without downloading the body
curl -sI "$BASE/manifest.json" | grep -iE 'etag|last-modified|cache-control'
```

On Android/Termux, the same commands work once `curl` and `python3` are
installed (`pkg install curl python`). Save the files to e.g.
`/sdcard/Download/seeme/` and select the local M3U in Seeme's custom playlist
settings if you prefer offline copies.

## Artifact schema

`dist/channels.json`:

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-19T06:00:00Z",
  "etag_hash": "<sha256 of canonical channel data>",
  "count": 601,
  "categories": [{ "id": "news", "name": "News", "count": 59 }],
  "channels": [{
    "id": "somoy-tv-a1b2c3d4",
    "name": "Somoy TV",
    "group": "News",
    "category": "bd",
    "logo": "https://.../somoy_news.png",
    "web_only": false,
    "streams": [
      { "label": "HD",   "url": "https://.../index.m3u8", "headers": {"Referer": "..."} },
      { "label": "Link 2", "url": "https://.../backup.m3u8", "headers": {} }
    ]
  }]
}
```

`dist/manifest.json` contains `sha256`, `updated_at`, `channel_count`,
`raw_urls`, per-file hashes and the `etag_hash` used for change detection.

## How the pipeline works

1. **`scripts/fetch_source.py`** — GETs `https://walatv.top/` with a TV-like
   User-Agent, retries + exponential backoff, timeouts, a hard byte cap and
   conditional `If-None-Match` requests. Discovers APK and playlist links,
   downloads APKs **only** to `artifacts/` (never committed; gitignored), and
   SHA-256 logs everything into `artifacts/source_meta.json`. For WalaTV 1.43+
   it extracts the current list-session HMAC key from the freshly downloaded
   APK DEX (`PlaylistRepository.appListKey`), mints a signed token via
   `/api/list-session?d=<uuid>&v=100`, and downloads the full live
   `channels.m3u?t=<token>` (currently 606 channels) into `artifacts/remote/`.
   It also fetches every fallback playlist the app uses: the curated WalaTV
   endpoints, the two GitHub fallback lists embedded in the DEX
   (`shakil951/PlaylistCheck` `combined_playlist.m3u` and `srhady/toffee-bd`
   `toffee_playlist.m3u`), and the app's `DEFAULT_SOURCES` (iptv-org `bd`, `in`,
   `sports`). Host prefixes keep same-named files from different hosts from
   overwriting each other.
2. **`scripts/extract_channels.py`** — parses committed seed sources in
   `sources/`, downloaded M3U/TXT files, and the APK itself. Besides zip/asset
   parsing, `scripts/wala_hardcoded.py` traces `ToffeeLinks.<clinit>` from each
   fresh APK DEX to discover the hardcoded `NewSpec` channels (12 entries,
   10 not in the curated list), `SlugTarget` backup-link injections (62), and
   combined-playlist aliases, then merges those links onto the matching
   channels and adds the new ones automatically every run. The legacy
   `sources/wala_app_extra.m3u` still reproduces the 16 hardcoded `EXTRA_BD`
   extras from older APKs (`PlaylistRepository.EXTRA_BD`).
3. **`scripts/probe_streams.py`** — checks every unique stream URL with a tiny
   ranged GET (parallel, short timeout) and writes `artifacts/stream_health.json`.
   This replaces the app's "auto-fastest" behaviour for plain M3U clients:
   working links are listed first, dead ones last, and nothing is removed.
4. **`scripts/build_playlists.py`** — validates URLs, keeps WalaTV's own
   channel universe (the names in `sources/walatv_channels.m3u`) and merges
   **all** servers for each channel by normalized name (the same channel can
   appear under `News`, `Bangla` and `Live Action` in different sources).
   Fallback lists therefore add servers, not unrelated channels. It re-applies
   `Referer`/`Origin` headers to every stream, sorts servers by the health map
   (`--stream-health`), then writes `channels.json`, `playlist.m3u`,
   `channels.txt` and `manifest.json`. Use `--all-channels` to
   publish every channel from every source instead.

**Guardrail:** if extraction yields 0 channels or a source is blocked
(WAF/geo-block/obfuscation), the builder logs the failure and **does not touch
`dist/`** — the last known good playlist is preserved. The workflow only
commits when the deterministic `etag_hash` changes, so a blocked run produces
no noisy empty commits.


### Run locally

```bash
python3 -m pip install -r requirements.txt   # optional; stdlib is enough
python3 scripts/fetch_source.py --artifacts artifacts --seed-dir sources
python3 scripts/extract_channels.py --artifacts artifacts --seed-dir sources
python3 scripts/build_playlists.py --input artifacts/extracted_channels.json --dist dist
```

To force a full network refresh without APK analysis, add `--skip-apk` to the
fetch step and `--no-apk` to the extract step.

## Legal and reliability notes

- These streams are discovered from publicly reachable metadata for personal
  use. Redistribution of third-party broadcast content may be restricted by
  local law and provider terms; check your jurisdiction and respect copyright.
  This project only republishes URLs/metadata, not media bytes.
- **Expiring tokens:** several upstream URLs contain `token=`, `e=<unix>` or
  signed paths (e.g. `*.streamlock.net`, `gpcdn.net`). They expire. The pipeline
  keeps multiple `x-backup*` links per channel; a client with "auto fastest"
  should fall back to a working link. Expect periodic churn — that is why the
  job runs every 6 hours.
- **Geo-blocks:** BDIX-only hosts (e.g. `bdix.sm-iptv.xyz`) work from Bangladesh
  but may fail from GitHub's US-based runners. The fetch step soft-fails and the
  committed seed list plus non-geo-blocked mirrors keep the playlist usable.
- **HTTP vs HTTPS:** some legacy links are plain `http://`. They are preserved
  for compatibility but are insecure and can be stripped by ISPs/CGNAT, and
  HTTPS-only apps may refuse them. Prefer the first `https://` stream and treat
  `http://` entries as last-resort backups. Authentication headers (`Referer`,
  `Origin`) are embedded in the JSON/M3U output where the player supports them.
- **Offline license checks:** the WalaTV app itself may require internet for
  license validation; that is unrelated to these playlists. Seeme does not need
  a WalaTV license to open the URLs.

## Repository layout

```
.github/workflows/sync-playlists.yml   # cron + workflow_dispatch pipeline
scripts/fetch_source.py                # discovery/download + SHA-256 logging
scripts/extract_channels.py            # M3U/TXT + APK asset extraction
scripts/build_playlists.py             # dedupe/validate/build (dist guardrail)
scripts/common.py                      # shared parsing and HTTP helpers
sources/walatv_channels.m3u            # committed 601-channel seed/fallback
sources/WALA_TV_ANALYSIS.md            # app/format reference guide
dist/                                  # generated artifacts consumed by Seeme
releases/                              # patched APKs (WalaTV.apk, WalaTV-Lite.apk) released here
```
