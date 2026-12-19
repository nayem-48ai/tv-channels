# WalaTV App Analysis

**Package:** `com.walatv.app`  
**Version:** 1.40.0 (v97)  
**Source:** https://walatv.top/  
**Download:** https://walatv.top/WalaTV.apk (8.8 MB) / WalaTV-Lite.apk (6.3 MB)

---

## App Architecture

### Technology Stack
- **Language:** Kotlin (primary), some Java
- **Min SDK:** 24 (Android 7.0 Nougat)
- **Target SDK:** 36 (Android 14)
- **Compile SDK:** 36
- **Build System:** Gradle (standard Android app)
- **Architecture:** MVVM-like with Kotlin coroutines, Flow, Room/SharedPreferences for storage
- **UI Framework:** Android native (Leanback for TV, standard Views for phone)
- **Media Player:** ExoPlayer (androidx.media3)

### Project Structure
```
com.walatv.app/
├── data/
│   ├── Activation.kt       # Premium/license logic
│   ├── AdChecker.kt        # Ad config fetching
│   ├── Channel.kt          # Channel data model
│   ├── ChannelStore.kt     # In-memory channel cache
│   ├── DirectLinkAds.kt    # Direct ad URLs
│   ├── Prefs.kt            # SharedPreferences wrapper
│   └── ...
├── ui/
│   ├── MainActivity.kt     # Channel list, home screen
│   ├── PlayerActivity.kt   # Full-screen player
│   ├── SettingsActivity.kt # Settings UI
│   ├── PremiumDialog.kt    # Premium purchase UI
│   ├── ChannelAdapter.kt   # Channel list adapter
│   ├── CategoryAdapter.kt  # Category tabs
│   ├── PlayerChannelAdapter.kt
│   └── ...
├── player/
│   ├── PlayerHolder.kt
│   └── ...
├── AdChecker.kt
├── App.kt
└── ...
```

---

## UI / User Experience

### Main Screens
1. **Splash Screen** (`SplashActivity`) — Brief logo, license check
2. **Main Activity** (`MainActivity`) — Channel list with categories
   - **Categories tabs:** All, Bangla, Sports, News, Movies, Kids, Bangladesh, etc.
   - **Channel grid:** Logo, name, group, signal quality indicator
   - **Top bar:** Search, Refresh, Settings, Live Events
   - **Bottom bar:** Favorites, Recents, All Apps (if enabled)
3. **Player Activity** (`PlayerActivity`) — Full-screen player
   - Portrait/Landscape modes
   - Quality selector (auto/HD/SD)
   - Channel switcher (swipe/buttons)
   - Sleep timer
   - Aspect ratio, subtitle, audio track
3. **Player Activity** (`PlayerActivity`) — Full-screen player
   - Portrait/Landscape modes
   - Quality selector (auto/HD/SD)
   - Channel switcher (swipe/buttons)
   - Sleep timer
   - Aspect ratio, subtitle, audio track
4. **Settings Activity** (`SettingsActivity`) — Multi-screen
   - General: Theme, Language, Auto-fastest link, Auto-resume
   - Channels: Hidden channels, Custom playlists (up to 5 M3U)
   - Player: Quality, Aspect ratio, Sound normalize
   - Premium: License key entry, My Key
   - About: Version, Open source licenses
5. **Premium Dialog** — License key entry, purchase via Telegram bot
5. **TV Ad Activity** (`TvAdActivity`) — Full-screen banner ad on launch
5. **Event/Schedule Screen** — Program guide (EPG) for channels

### Visual Design
- **Theme:** Light/Dark/Auto (system), custom accent colors
- **Icons:** Vector drawables, Material Design style
- **Typography:** Roboto/Google Sans, scalable
- **Animations:** Shared element transitions, smooth list scrolling

---

## Functioning / Core Logic

### Channel Loading & Playback
1. **On Launch:**
   - `MainActivity.onCreate` → `maybeFetchEvents()` → fetches channel list from `https://walatv.pages.dev/channels.m3u` (or CDN mirrors)
   - Parses M3U into `Channel` objects with: name, URL, logo, group, backups, link labels
   - Stores in `ChannelStore` (in-memory), persists link indices & speed data in SharedPrefs (`walatv.xml`)

2. **Auto-Fastest Link Selection** (`auto_fastest` pref):
   - Tracks playback start time per link (`spd_<channel>`)
   - On channel switch, picks fastest responding link from backups
   - Can cause black screen / audio-only if fastest link is audio-only or broken

3. **Last Channel Resume:**
   - `last_channel_id` saved on channel change (`setLastChannelId`)
   - `maybeResumeLastChannel()` runs on app start (if `recreatedFromSavedState` or `phoneAutoResume`)
   - Skips if channel is hidden

5. **Playback Pipeline:**
   - `PlayerActivity` → `PlayerHolder` → `ExoPlayer` (Media3)
   - `DefaultLoadControl`, `DefaultRenderersFactory`
   - Supports HLS (m3u8), DASH, progressive MP4
   - DRM: Widevine (ClearKey) via `ExoMediaDrm`

### Ad System
- **Banner Ad:** `adHomeBanner` in MainActivity (home screen top)
- **Interstitial Ad:** `TvAdActivity` full-screen on launch (delayed)
- **Ad Config:** Fetched from `https://walatv.top/ad-config.json` / `https://trendnestbd.com/wp-json/walatv/v1/ad` / `https://walatv.pages.dev/ad.json`
  - Returns `direct_ad_url` for banner
  - `enabled` flag controls ad display
- **Premium Override:** `isConfirmedPaid()` → `plan == "paid"` in `walatv_activation.xml` → disables all ads

### Premium / License System
- **Activation File:** `walatv_activation.xml` (SharedPreferences, private)
  - `plan`: "free" | "paid"
  - `activated`, `registered`, `confirmed`, `deactivated` (booleans)
  - `license_key`, `license` (string)
  - `activated_at`, `install_time` (timestamps)
  - `source`: "free" | "paid" | "grandfather"
- **License Check:** `syncLicenseAsync()` → `https://walatv-keys.mhsakil10.workers.dev/license/check` + `/activate` + `/report`
- **Premium Check:** `Activation.isConfirmedPaid(context)` → `plan == "paid"`
- **Free Key:** 1 device, ads on; Paid key: up to 3 devices, ads off
- **Key Format:** `WT-XXXX-XXXX` (32-char hex)

### Settings & Preferences
**Storage:** Three SharedPreferences files
- `walatv.xml` — Main settings (600+ keys)
- `walatv_activation.xml` — License/premium state
- `ad_config.xml` — Ad config cache

**Key Settings:**
| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `auto_fastest` | bool | true | Auto-switch to fastest link |
| `phoneAutoResume` | bool | false | Resume last channel on phone |
| `quality_mode_ch_<ch>` | int | -1 | Per-channel quality override |
| `auto_license_key` | string | "" | Auto-apply license key |
| `hidden_channels` | string set | ∅ | Hidden channel names |
| `custom_playlists` | JSON array | [] | Up to 5 custom M3U URLs |
| `theme_mode` | string | "auto" | light/dark/auto |
| `language` | string | "en" | UI language |
| `quality_mode` | string | "auto" | Default stream quality |

---

## Build & Release

### Build Process
```bash
# Standard Gradle build
./gradlew assembleRelease
# or
./gradlew bundleRelease  # for Play Store
```

### APK Details
| Property | Value |
|----------|-------|
| Package | `com.walatv.app` |
| Version Code | 97 |
| Version Name | 1.40.0 |
| Min SDK | 24 (Android 7.0) |
| Target SDK | 36 (Android 14) |
| ABI | arm64-v8a, armeabi-v7a, x86, x86_64 |
| Permissions | Internet, Network State, Wake Lock, Request Install Packages, Receive Boot, Record Audio, Camera, Bluetooth, etc. |
| Native Libs | `libffmpegJNI.so` (arm64-v8a, armeabi-v7a, x86, x86_64) |
| Signing | Release keystore (Play Store) |

### Release Channels
- **Official:** https://walatv.top/ (direct APK download)
- **Play Store:** Not published (sideload only)
- **Updates:** In-app check → `Updates.check()` → GitHub Releases / custom endpoint
- **Version Check:** `Updates.check()` → compares `versionCode` with remote JSON

---

## Features Summary

| Feature | Status | Notes |
|---------|--------|-------|
| Live TV (600+ channels) | ✅ | M3U-based, multiple backups per channel |
| Categories (Bangla, Sports, News, Movies, Kids) | ✅ | Grouped by `group-title` |
| Multiple links per channel | ✅ | `x-backup`, `x-backup2`, `x-backup3` |
| Auto-fastest link selection | ✅ | Configurable (`auto_fastest`) |
| EPG / Program guide | ✅ | `TvSupportKt`, event adapter |
| Picture-in-Picture | ❌ | Not implemented |
| Chromecast | ❌ | Not implemented |
| DVR / Recording | ❌ | Not implemented |
| Parental controls | ❌ | Not implemented |
| Multi-language UI | ✅ | English, Bengali (partial) |
| Custom M3U playlists | ✅ | Up to 5, via Settings |
| Channel hiding | ✅ | Long-press → Hide, Settings → Hidden Channels |
| Sleep timer | ✅ | 10-180 min, broadcast receiver |
| Sleep timer persistence | ✅ | Survives app restart |
| Multi-link labels | ✅ | `x-link-labels` (HD, Link 2, Link 3...) |
| Channel search | ✅ | Top bar search icon |
| Favorites | ✅ | Star icon, separate tab |
| Recent channels | ✅ | Horizontal carousel on home |
| Auto-resume last channel | ✅ | Configurable (`phoneAutoResume`, TV always) |
| Premium/Ad-free | ✅ | One-time paid key (100 BDT lifetime) |
| License sync | ✅ | Background sync, Telegram bot for purchase |
| Multi-device license | ✅ | Free: 1 device, Paid: 3 devices |
| Custom M3U playlists | ✅ | Up to 5, merged into main list |
| Channel hiding | ✅ | Long-press → Hide |
| Per-channel quality | ✅ | Settings → Quality per channel |
| Aspect ratio control | ✅ | Fit, Stretch, Zoom, Crop |
| Audio track selection | ✅ | Multiple audio streams |
| Subtitle support | ✅ | Embedded + external (SRT) |
| Sound normalize | ✅ | Volume normalization |
| Aspect ratio per channel | ❌ | Global only |
| External player support | ❌ | Internal ExoPlayer only |

---

## Known Issues / Limitations

| Issue | Severity | Workaround |
|-------|----------|------------|
| Black screen / audio-only on some channels | Medium | Disable `auto_fastest`, manually select working link |
| Auto-resume plays random channel on launch | Medium | Clear `last_channel_id` in prefs, disable `auto_fastest` |
| Ads on launch (interstitial) | Low | Premium key, or disable `ad_enabled` in prefs |
| Promo channel at position 1 | Low | Hide via Settings → Hidden Channels |
| Black screen with audio only (codec) | High | Link uses unsupported codec (HEVC/VP9), try backup link |
| Lag on channel switch | Medium | Disable `auto_fastest`, reduce quality |
| No PiP / background audio | Medium | Keep app foreground |
| No EPG persistence | Low | Re-fetches on each launch |
| License check fails offline | Medium | Requires internet for license validation |
| No backup/restore of settings | Low | Manual prefs backup |

---

## Files of Interest (for Modding)

| File | Purpose |
|------|---------|
| `assets/channels.m3u` | Embedded fallback channel list (601 entries) |
| `walatv.xml` | Main prefs (SharedPrefs) |
| `walatv_activation.xml` | Premium/license state |
| `ad_config.xml` | Ad config cache |
| `classes4.dex` | Contains `Prefs`, `Activation`, `MainActivity`, `PlayerActivity` logic |
| `res/xml/remote_key_service.xml` | Accessibility service config |

---

## Extracted Channel List

Full channel list saved to: **`/root/walatv_channels.m3u`** (213 KB, 601 channels)

---

*Generated from APK analysis (v1.40.0, build 97) — TV is disconnected, analysis from downloaded APK only.*