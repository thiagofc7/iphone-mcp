#!/usr/bin/env bash
# First-time guided setup for Appium WebDriverAgent + iphone-mcp on macOS.
# Usage:
#   IPHONE_TEAM_ID=YOUR_TEAM_ID IPHONE_WDA_BUNDLE_ID=com.yourname.WebDriverAgentRunner ./scripts/setup-wda.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WDA_DIR="${IPHONE_WDA_DIR:-$REPO_ROOT/vendor/WebDriverAgent}"
TEAM_ID="${IPHONE_TEAM_ID:-}"
BUNDLE_ID="${IPHONE_WDA_BUNDLE_ID:-}"
UDID="${IPHONE_UDID:-}"

if ! command -v xcrun >/dev/null 2>&1; then
  echo "Error: Xcode Command Line Tools (xcrun) are required on macOS." >&2
  exit 1
fi

# 1. Detect connected physical iPhone if IPHONE_UDID is not set
if [ -z "$UDID" ]; then
  echo "Detecting connected physical iPhone via xcrun devicectl..."
  TMP_JSON="$(mktemp /tmp/iphone_mcp_devs.XXXXXX.json)"
  trap 'rm -f "$TMP_JSON"' EXIT
  xcrun devicectl list devices --json-output "$TMP_JSON" >/dev/null
  UDID="$(python3 - "$TMP_JSON" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
devs = [d for d in (data.get("result") or {}).get("devices") or [] if (d.get("hardwareProperties") or {}).get("reality") == "physical"]
if len(devs) == 1:
    print((devs[0].get("hardwareProperties") or {}).get("udid") or "")
elif len(devs) > 1:
    print("MULTIPLE", file=sys.stderr)
    for d in devs:
        hw = d.get("hardwareProperties") or {}
        props = d.get("deviceProperties") or {}
        print(f"  - {props.get('name')} ({hw.get('udid')})", file=sys.stderr)
PY
)"
  if [ -z "$UDID" ]; then
    echo "Could not auto-select a single physical iPhone. Plug in your unlocked iPhone via USB or set IPHONE_UDID=<udid>." >&2
    exit 1
  fi
  echo "Detected iPhone UDID: $UDID"
fi

# 2. Clone official Appium WebDriverAgent (BSD-3-Clause) if missing
if [ ! -d "$WDA_DIR/WebDriverAgent.xcodeproj" ]; then
  echo "Cloning Appium WebDriverAgent into $WDA_DIR..."
  mkdir -p "$(dirname "$WDA_DIR")"
  git clone --depth 1 https://github.com/appium/WebDriverAgent.git "$WDA_DIR"
fi

if [ -z "$TEAM_ID" ]; then
  read -r -p "Enter your Apple Development Team ID (10 chars, from Xcode > Settings > Accounts): " TEAM_ID
fi
if [ -z "$BUNDLE_ID" ]; then
  read -r -p "Enter a unique WDA Bundle ID [com.example.WebDriverAgentRunner]: " BUNDLE_ID
  BUNDLE_ID="${BUNDLE_ID:-com.example.WebDriverAgentRunner}"
fi

echo "Building WebDriverAgentRunner for device $UDID (unlock your iPhone if prompted)..."
xcodebuild build-for-testing \
  -project "$WDA_DIR/WebDriverAgent.xcodeproj" \
  -scheme WebDriverAgentRunner \
  -destination "id=$UDID" \
  -allowProvisioningUpdates \
  "DEVELOPMENT_TEAM=$TEAM_ID" \
  "CODE_SIGN_IDENTITY=Apple Development" \
  "PRODUCT_BUNDLE_IDENTIFIER=$BUNDLE_ID" \
  GCC_TREAT_WARNINGS_AS_ERRORS=0 \
  COMPILER_INDEX_STORE_ENABLE=NO

cat <<EOF

Done! WebDriverAgent is built and cached in DerivedData.
Note: On your iPhone, if this is your first time signing with a free Apple ID, trust the developer profile in:
  Settings -> General -> VPN & Device Management

Add this MCP server to Claude Code, Cursor, Codex, or OpenCode:

{
  "mcpServers": {
    "iphone": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/thiagofc7/iphone-mcp", "iphone-mcp"],
      "env": {
        "IPHONE_UDID": "${UDID}",
        "IPHONE_TEAM_ID": "${TEAM_ID}",
        "IPHONE_WDA_BUNDLE_ID": "${BUNDLE_ID}"
      }
    }
  }
}
EOF
