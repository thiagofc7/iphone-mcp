#!/usr/bin/env bash
# Record a crisp 15-second iPhone screen capture + optional optimized GIF/MP4 for README & social demos.
# Usage: ./scripts/record-demo.sh [duration_seconds=15] [output_dir=./demo]
set -euo pipefail

DURATION="${1:-15}"
OUT_DIR="${2:-./demo}"
UDID="${IPHONE_UDID:-}"
mkdir -p "$OUT_DIR"

if [ -z "$UDID" ]; then
  TMP_JSON="$(mktemp /tmp/iphone_mcp_rec.XXXXXX.json)"
  trap 'rm -f "$TMP_JSON"' EXIT
  xcrun devicectl list devices --json-output "$TMP_JSON" >/dev/null
  UDID="$(python3 - "$TMP_JSON" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
devs = [d for d in (data.get("result") or {}).get("devices") or [] if (d.get("hardwareProperties") or {}).get("reality") == "physical"]
if len(devs) == 1:
    print((devs[0].get("hardwareProperties") or {}).get("udid") or "")
PY
)"
fi

if [ -z "$UDID" ]; then
  echo "Set IPHONE_UDID=<your-device-udid> or connect a single physical iPhone via USB." >&2
  exit 1
fi

RAW_MP4="$OUT_DIR/iphone-raw.mp4"
WEB_MP4="$OUT_DIR/iphone-demo.mp4"
DEMO_GIF="$OUT_DIR/iphone-demo.gif"

echo "Recording iPhone ($UDID) for ${DURATION}s -> $RAW_MP4..."
xcrun devicectl device capture screen-record \
  --device "$UDID" \
  --destination "$RAW_MP4" \
  --codec h264 \
  --duration "$DURATION"

if command -v ffmpeg >/dev/null 2>&1; then
  echo "Encoding social-ready H.264 MP4 -> $WEB_MP4..."
  ffmpeg -y -i "$RAW_MP4" \
    -vf "scale=720:-2:flags=lanczos" \
    -c:v libx264 -pix_fmt yuv420p -crf 20 -movflags +faststart -an \
    "$WEB_MP4" >/dev/null 2>&1

  echo "Generating crisp README GIF -> $DEMO_GIF..."
  ffmpeg -y -i "$RAW_MP4" \
    -vf "fps=12,scale=360:-1:flags=lanczos,split[s0][s1];[s0]palettegen=max_colors=128[p];[s1][p]paletteuse=dither=bayer" \
    "$DEMO_GIF" >/dev/null 2>&1
  echo "Ready: $WEB_MP4 and $DEMO_GIF"
else
  echo "Recorded $RAW_MP4 (install ffmpeg to auto-generate compressed MP4 & GIF)."
fi
