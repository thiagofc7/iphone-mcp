# iphone-mcp

Zero-dependency Python 3 **Model Context Protocol (MCP)** server for controlling a physical iPhone directly via **WebDriverAgent (WDA)** and `xcrun devicectl` on macOS — **no Appium server and no `iproxy` required**.

## Highlights
- **Direct USB (`usbmuxd`) & Wi-Fi Transport:** Connects directly to port `8100` over `/var/run/usbmuxd` Unix socket (millisecond latency, immune to IP changes) with automatic Wi-Fi/LAN fallback.
- **On-Demand WDA Launch:** Automatically boots `WebDriverAgentRunner` via `xcodebuild test-without-building` (reusing DerivedData `.xctestrun`) or rebuilds from source when needed.
- **Token-Efficient Output for AI Agents:**
  - `iphone_ui_tree` strips verbose WDA XML down to visible/interactive elements with ready-to-use `tap=(cx,cy)` coordinates.
  - `iphone_screenshot` compresses screenshots via `/usr/bin/sips` (lightweight JPEG by default, optional full PNG).
- **22 Built-In MCP Tools:** Status, connect/disconnect, UI tree, screenshots, tap/swipe/gesture, typing, alerts, clipboard, open app/URL/Shortcuts, list/uninstall apps, screen recording (MP4), AirDrop/devicectl helpers, and raw WDA passthrough.

## Prerequisites
- macOS with Xcode & `xcrun devicectl`
- Python 3.9+ (stdlib only — zero `pip` packages required)
- [Appium WebDriverAgent](https://github.com/appium/WebDriverAgent) signed once with your Apple Developer account (`vendor/WebDriverAgent` or `IPHONE_WDA_PROJECT`)

## Configuration (Environment Variables)
- `IPHONE_UDID` — Target iPhone UDID (`xcrun devicectl list devices`)
- `IPHONE_TEAM_ID` — Apple Development Team ID (for automatic WDA rebuilds)
- `IPHONE_WDA_BUNDLE_ID` — Custom WDA Runner bundle ID (e.g. `com.yourname.WebDriverAgentRunner`)
- `IPHONE_WDA_PROJECT` — Optional path to `WebDriverAgent.xcodeproj` (defaults to `./vendor/WebDriverAgent/WebDriverAgent.xcodeproj` or `~/WebDriverAgent/WebDriverAgent.xcodeproj`)
- `IPHONE_WDA_PORT` — WDA port (default: `8100`)
- `IPHONE_WDA_URL` — Optional explicit WDA URL (e.g. `http://192.168.1.50:8100`)

## MCP Client Configuration Example
```json
{
  "mcpServers": {
    "iphone-control": {
      "command": "python3",
      "args": ["-B", "-OO", "/path/to/iphone-mcp/iphone_mcp.py"],
      "env": {
        "IPHONE_UDID": "YOUR-IPHONE-UDID",
        "IPHONE_TEAM_ID": "YOUR-APPLE-TEAM-ID",
        "IPHONE_WDA_BUNDLE_ID": "com.yourname.WebDriverAgentRunner"
      }
    }
  }
}
```

## Tests
```bash
python3 -m unittest discover -s tests -v
```

## License
MIT — see [LICENSE](./LICENSE).
