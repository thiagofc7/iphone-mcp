# iphone-mcp

[![CI](https://github.com/thiagofc7/iphone-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/thiagofc7/iphone-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](https://www.python.org/)
[![Dependencies: Zero](https://img.shields.io/badge/Dependencies-Zero-brightgreen.svg)](#why-iphone-mcp)
[![MCP Tools: 22](https://img.shields.io/badge/MCP%20Tools-22-purple.svg)](#all-22-tools)

**Give Claude Code, Cursor, Codex, OpenCode, or any MCP agent hands on your real physical iPhone over USB — zero Appium server, zero `iproxy`, zero Python dependencies.**

`iphone-mcp` talks directly to macOS's native `/var/run/usbmuxd` Unix socket + WebDriverAgent (WDA) + `xcrun devicectl`, auto-starts WDA on demand, and strips verbose iOS accessibility XML into compact tap coordinates so AI agents navigate real apps fast without burning tokens.

<p align="center">
  <img src="./docs/demo.gif" alt="iphone-mcp controlling a physical iPhone over direct USB usbmuxd" width="100%" />
</p>
<p align="center"><sub><a href="https://github.com/thiagofc7/iphone-mcp/releases/tag/v1.2.0">Download full 1080p MP4 demo (Release v1.2.0)</a></sub></p>

---

## Why `iphone-mcp`?

| | `iphone-mcp` | Appium + MCP wrappers |
| :--- | :--- | :--- |
| **Runtime dependencies** | **Zero** (Python 3.9+ stdlib only) | Node.js, Appium server, XCUITest driver, `iproxy` |
| **USB transport** | **Direct `/var/run/usbmuxd` socket** (ms latency, immune to Wi-Fi IP shifts) | External `iproxy` tunnel or Wi-Fi polling |
| **WDA lifecycle** | Auto-starts cached `.xctestrun` on demand & cleanly stops its own runner | Manual Appium server management |
| **Token efficiency** | Compact UI tree (`tap=(cx,cy)`) + native `/usr/bin/sips` JPEG screenshots (~50 KB) | Raw 50 KB+ XML dumps & 3 MB retina PNGs |
| **Extra native controls** | 22 tools incl. MP4 screen recording, AirDrop to Mac, Siri, GPS spoofing, Apple Accessibility Audit, app container file copy | Basic tap/screenshot subset |

---

## Architecture

```text
  Claude Code / Cursor / Codex / OpenCode / Antigravity
                        │  MCP (JSON-RPC 2.0 over stdio)
                        ▼
               ┌─────────────────┐
               │   iphone-mcp    │  Pure Python 3 stdlib (0 deps)
               └───────┬─────────┘
         ┌─────────────┴─────────────┐
         ▼                           ▼
  /var/run/usbmuxd (USB)        xcrun devicectl
  or Wi-Fi LAN :8100            (apps, MP4 recording,
         │                       .ipa install, files,
         ▼                       processes, reboot)
  WebDriverAgentRunner
  on physical iPhone
```

---

## Quick Start

### 1. One-time WebDriverAgent setup (macOS + Xcode)

Plug in your unlocked iPhone via USB and run the guided setup script (auto-detects your iPhone UDID, clones [Appium WebDriverAgent](https://github.com/appium/WebDriverAgent), and builds/caches `.xctestrun` in DerivedData):

```bash
git clone https://github.com/thiagofc7/iphone-mcp.git
cd iphone-mcp
chmod +x scripts/setup-wda.sh
./scripts/setup-wda.sh
```

> **First time signing with a free Apple ID?** On your iPhone go to **Settings → General → VPN & Device Management** and trust your developer certificate once.

### 2. Connect to your MCP client (zero install via `uvx`)

#### Claude Code
```bash
claude mcp add iphone -- uvx --from git+https://github.com/thiagofc7/iphone-mcp iphone-mcp
```

#### Cursor / Codex / OpenCode / Claude Desktop (`mcp.json`)
```json
{
  "mcpServers": {
    "iphone": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/thiagofc7/iphone-mcp", "iphone-mcp"]
    }
  }
}
```

> If only one physical iPhone is plugged in via USB, `iphone-mcp` **auto-detects its UDID** via `/var/run/usbmuxd` — no environment variables needed!

Or install permanently with `pip`:
```bash
pip install git+https://github.com/thiagofc7/iphone-mcp
iphone-mcp
```

---

## Environment Variables (Optional)

| Variable | Description | Default |
| :--- | :--- | :--- |
| `IPHONE_UDID` | Target iPhone UDID (optional when a single USB iPhone is connected) | Auto-detected |
| `IPHONE_TEAM_ID` | 10-char Apple Development Team ID (needed only for automatic WDA rebuilds) | `""` |
| `IPHONE_WDA_BUNDLE_ID` | Signed WebDriverAgentRunner bundle ID | `com.example.WebDriverAgentRunner` |
| `IPHONE_WDA_PROJECT` | Custom path to `WebDriverAgent.xcodeproj` | `./vendor/WebDriverAgent/...` |
| `IPHONE_WDA_PORT` | WDA TCP port on device | `8100` |
| `IPHONE_WDA_URL` | Force an explicit WDA HTTP URL (e.g. `http://192.168.1.50:8100`) | `""` |

---

## All 22 Tools

| Category | Tool | What it does |
| :--- | :--- | :--- |
| **Connection** | `iphone_status` | USB/CoreDevice devices, WDA readiness, foreground app, screen size, lock state, battery |
| | `iphone_connect` | Connects over USB/Wi-Fi and auto-starts WDA via `xcodebuild` if stopped |
| | `iphone_disconnect` | Stops only the `xcodebuild` runner spawned by `iphone-mcp` |
| **Inspection** | `iphone_ui_tree` | Compact accessibility tree with ready-to-tap `(cx, cy)` coordinates (`compact`, `json`, `xml`) |
| | `iphone_screenshot` | Fast compressed JPEG screenshot (~50 KB via `/usr/bin/sips`) or full-res PNG |
| | `iphone_wait` | Wait for visible text or WDA selector (`predicate string`, `class chain`, `xpath`) to appear/disappear |
| **Interaction** | `iphone_tap` | Tap by `(x, y)` or visible `text`, with `double_tap` and `hold_seconds` (long press) |
| | `iphone_swipe` | Directional scroll (`up`/`down`/`left`/`right`) or explicit drag coordinates |
| | `iphone_type` | Type into focused field (or tap `target_text` first), clear, submit, dismiss keyboard |
| | `iphone_gesture` | `pinch`, `rotate`, `two_finger_tap`, `scroll_to`, `picker_select`, `w3c_actions`, `element_screenshot` |
| | `iphone_press_button` | `home`, `volumeUp`, `volumeDown`, `lock`, `unlock`, `dismiss_keyboard` |
| **Apps & System** | `iphone_open_app` | Activate (preserve state), cold launch, or terminate by `bundle_id` or friendly `app_name` |
| | `iphone_open_url` | Open URLs, deep links, or Apple Shortcuts (`shortcuts://run-shortcut?name=...`) |
| | `iphone_alert` | Read, type into, accept, or dismiss iOS system alerts & permission prompts |
| | `iphone_clipboard` | Get or set the iPhone clipboard |
| | `iphone_list_apps` | List installed apps via `xcrun devicectl` (works even with WDA stopped) |
| | `iphone_uninstall_app` | Uninstall an app by `bundle_id` (destructive — prompt user first) |
| **Media & Transfer** | `iphone_record_video` | Capture iPhone screen directly to `.mp4` (`record`, `start`, `stop`, `status`) |
| | `iphone_airdrop_to_mac` | Send active Share Sheet item via AirDrop to Mac and return the received `~/Downloads` path |
| **Device & Dev** | `iphone_device` | Orientation, light/dark mode, Siri text, real & simulated GPS, Apple Accessibility Audit, WDA settings |
| | `iphone_dev` | Install `.app`/`.ipa`, copy app container files, list/kill processes, reset privacy auth, reboot |
| **Escape Hatch** | `iphone_wda_raw` | Raw `GET`/`POST`/`DELETE` passthrough to any WebDriverAgent endpoint |

---

## Token-Efficient UI Tree Example

Instead of flooding your LLM context with a 60 KB raw XML dump, `iphone_ui_tree` outputs:

```text
App: com.apple.mobilesafari | Screen: 402x874 pt | Elements: 3 (from 11 XML nodes)
[0] Button | label='Back' | tap=(38,84) | box=[16,62 44x44]
[1] StaticText | label='Order Summary' | name='title' | tap=(201,84) | box=[96,72 210x24]
[2] TextField | label='Address' | value='example.com' | tap=(201,790) | box=[24,768 354x44]
```

Then the agent can simply call `iphone_tap(text="Back")` or `iphone_tap(x=38, y=84)`.

---

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
```

Record a 15-second demo clip/GIF directly from your connected iPhone:
```bash
./scripts/record-demo.sh 15 ./demo
```

## License

MIT — see [LICENSE](./LICENSE).
