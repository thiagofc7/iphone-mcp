"""Stdio JSON-RPC 2.0 MCP server for controlling a physical iPhone directly via WDA + xcrun devicectl."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from . import devicectl
from .ui_tree import find_elements_by_text, format_ui_tree_compact, parse_ui_tree
from .wda_client import (
    CACHE_DIR,
    WDAClient,
    WDAError,
    _load_state,
    _pid_is_wda_xcodebuild,
    _save_state,
    usbmux_list_devices,
)

SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}
DOWNLOADS_DIR = os.path.expanduser("~/Downloads")
RECORD_LOG_PATH = os.path.join(CACHE_DIR, "screen_record.log")

PROTECTED_RESOURCES: Dict[str, int] = {
    "contacts": 1,
    "calendar": 2,
    "reminders": 3,
    "photos": 4,
    "microphone": 5,
    "camera": 6,
    "media_library": 7,
    "homekit": 8,
    "focus": 9,
    "bluetooth": -0x40000000,
    "keyboard_network": -0x40000001,
    "location": -0x40000002,
    "health": -0x40000003,
    "user_tracking": -0x40000004,
    "local_network": -0x40000005,
}


TOOLS: List[Dict[str, Any]] = [
    {
        "name": "iphone_status",
        "description": (
            "Inspect connected physical iPhones (USB usbmuxd / CoreDevice), WebDriverAgent (WDA) state, "
            "foreground app, logical screen size, lock state, and battery. Does not start WDA unless auto_start=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "auto_start": {
                    "type": "boolean",
                    "description": "If true, automatically starts WDA if it is not running (default: false).",
                }
            },
        },
    },
    {
        "name": "iphone_connect",
        "description": (
            "Connect to WebDriverAgent over direct USB (usbmuxd) or Wi-Fi LAN, launching WebDriverAgentRunner "
            "via xcodebuild automatically if not already running (no Appium server required)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_seconds": {
                    "type": "number",
                    "description": "Maximum seconds to wait for WDA readiness (default: 40).",
                },
                "allow_build": {
                    "type": "boolean",
                    "description": "Allow rebuilding WDA from source if DerivedData was cleared (default: true).",
                },
            },
        },
    },
    {
        "name": "iphone_disconnect",
        "description": (
            "Stop the xcodebuild WDA runner spawned by iphone-mcp (never kills external processes) "
            "and optionally delete the active WDA session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "delete_session": {
                    "type": "boolean",
                    "description": "Delete the active WDA session before stopping (default: true).",
                }
            },
        },
    },
    {
        "name": "iphone_ui_tree",
        "description": (
            "Read the current iPhone screen accessibility/UI tree with ready-to-tap logical coordinates (cx, cy). "
            "Prefer this over repeated screenshots: it is significantly faster and far more token-efficient."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Filter elements whose label, name, value, or type contains this substring.",
                },
                "types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Filter by XCUI element types (e.g. ['Button', 'StaticText', 'TextField']).",
                },
                "include_hidden": {
                    "type": "boolean",
                    "description": "Include off-screen or visible=false elements (default: false).",
                },
                "include_all": {
                    "type": "boolean",
                    "description": "Include empty layout containers without text (default: false).",
                },
                "max_elements": {
                    "type": "integer",
                    "description": "Maximum number of elements to return (default: 120).",
                },
                "format": {
                    "type": "string",
                    "enum": ["compact", "json", "xml"],
                    "description": "Output format: compact (default), json, or raw xml.",
                },
            },
        },
    },
    {
        "name": "iphone_screenshot",
        "description": (
            "Capture the current iPhone screen and return the image directly (resized JPEG by default for fast "
            "multimodal token usage, or full-resolution native PNG when full_resolution=true)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_dimension": {
                    "type": "integer",
                    "description": "Max pixel dimension when compressing to JPEG (default: 800). Ignored if full_resolution=true.",
                },
                "full_resolution": {
                    "type": "boolean",
                    "description": "Return native full-resolution PNG without compression (default: false).",
                },
                "save_path": {
                    "type": "string",
                    "description": "Optional local file path on macOS to also save the screenshot to disk.",
                },
            },
        },
    },
    {
        "name": "iphone_tap",
        "description": (
            "Tap the iPhone screen by logical point coordinates (x, y) OR automatically by matching visible element text. "
            "Supports double_tap and long press (hold_seconds)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "description": "Logical X coordinate in points (e.g. 200)."},
                "y": {"type": "number", "description": "Logical Y coordinate in points (e.g. 420)."},
                "text": {
                    "type": "string",
                    "description": "Alternative to x/y: find visible element matching this label/name/value and tap its center.",
                },
                "exact": {
                    "type": "boolean",
                    "description": "Require exact text match when using text (default: false).",
                },
                "index": {
                    "type": "integer",
                    "description": "Zero-based match index when multiple elements match text (default: 0).",
                },
                "double_tap": {
                    "type": "boolean",
                    "description": "Perform a double tap at the target (default: false).",
                },
                "hold_seconds": {
                    "type": "number",
                    "description": "If > 0, perform a touch-and-hold (long press) for this duration in seconds.",
                },
            },
        },
    },
    {
        "name": "iphone_swipe",
        "description": (
            "Swipe or scroll the iPhone screen by direction ('up' scrolls content down, 'down' scrolls up, "
            "'left', 'right') OR by explicit coordinates (from_x, from_y, to_x, to_y)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "direction": {
                    "type": "string",
                    "enum": ["up", "down", "left", "right"],
                    "description": "Finger drag direction ('up' drags bottom-to-top to scroll content down).",
                },
                "distance": {
                    "type": "string",
                    "enum": ["short", "medium", "long"],
                    "description": "Swipe amplitude when using direction (default: medium).",
                },
                "from_x": {"type": "number", "description": "Start X coordinate (explicit mode)."},
                "from_y": {"type": "number", "description": "Start Y coordinate (explicit mode)."},
                "to_x": {"type": "number", "description": "End X coordinate (explicit mode)."},
                "to_y": {"type": "number", "description": "End Y coordinate (explicit mode)."},
                "duration": {
                    "type": "number",
                    "description": "Swipe duration in seconds (default: 0.35).",
                },
            },
        },
    },
    {
        "name": "iphone_type",
        "description": (
            "Type text into the focused iOS input field (optionally tapping an element matched by target_text first). "
            "Supports clearing the field, pressing Enter/Return (submit), and dismissing the keyboard."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to type."},
                "target_text": {
                    "type": "string",
                    "description": "Optional: tap the visible element containing this text before typing.",
                },
                "clear_first": {
                    "type": "boolean",
                    "description": "Clear the active input field before typing (default: false).",
                },
                "submit": {
                    "type": "boolean",
                    "description": "Append Return/Enter key after typing (default: false).",
                },
                "dismiss_keyboard": {
                    "type": "boolean",
                    "description": "Dismiss the on-screen keyboard after typing (default: false).",
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "iphone_press_button",
        "description": "Trigger hardware or system actions on the iPhone: home, volumeUp, volumeDown, lock, unlock, or dismiss_keyboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "button": {
                    "type": "string",
                    "enum": ["home", "volumeUp", "volumeDown", "lock", "unlock", "dismiss_keyboard"],
                    "description": "Hardware button or system action to trigger.",
                },
                "duration": {
                    "type": "number",
                    "description": "Optional press duration in seconds (for volumeUp/volumeDown).",
                },
            },
            "required": ["button"],
        },
    },
    {
        "name": "iphone_open_app",
        "description": (
            "Open, foreground, relaunch, or terminate an iOS app by bundle_id (e.g. 'com.apple.mobilesafari') "
            "or friendly app_name (e.g. 'WhatsApp', 'Safari', 'Settings'). Defaults to activate (preserves state)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bundle_id": {"type": "string", "description": "iOS app Bundle ID (e.g. com.apple.mobilesafari)."},
                "app_name": {"type": "string", "description": "Friendly app name automatically resolved to bundle_id."},
                "action": {
                    "type": "string",
                    "enum": ["activate", "launch", "terminate"],
                    "description": "activate (default, preserves state), launch (cold restart), or terminate (force-close).",
                },
            },
        },
    },
    {
        "name": "iphone_open_url",
        "description": (
            "Open a URL, Universal Link, custom deep link, or Apple Shortcut "
            "(e.g. 'https://...', 'shortcuts://run-shortcut?name=...') on the iPhone."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL or deep link to open."},
                "bundle_id": {"type": "string", "description": "Optional target app bundle_id to handle the URL."},
            },
            "required": ["url"],
        },
    },
    {
        "name": "iphone_alert",
        "description": "Inspect, type into, accept, or dismiss iOS system alerts and permission prompts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["get", "accept", "dismiss", "type"],
                    "description": "get (read text & buttons), accept, dismiss, or type (fill alert prompt field).",
                },
                "button_name": {
                    "type": "string",
                    "description": "Optional exact alert button title to press on accept/dismiss.",
                },
                "text": {
                    "type": "string",
                    "description": "Text to enter into the alert prompt when action='type'.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_clipboard",
        "description": "Read (get) or write (set) plain text on the iPhone pasteboard (clipboard).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set"]},
                "text": {"type": "string", "description": "Text to copy to the iPhone clipboard when action='set'."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_list_apps",
        "description": "List apps installed on the iPhone via xcrun devicectl (works even when WDA is stopped).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional substring filter by app name or bundle_id."},
                "user_only": {
                    "type": "boolean",
                    "description": "Hide non-removable internal system daemons/apps (default: true).",
                },
            },
        },
    },
    {
        "name": "iphone_uninstall_app",
        "description": (
            "DESTRUCTIVE: uninstall an app from the iPhone by bundle_id via xcrun devicectl. "
            "Always confirm explicitly with the user before invoking."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bundle_id": {"type": "string", "description": "Exact Bundle ID of the app to uninstall."}
            },
            "required": ["bundle_id"],
        },
    },
    {
        "name": "iphone_airdrop_to_mac",
        "description": (
            "With an iOS Share Sheet open on the iPhone, send the item via AirDrop to this Mac "
            "and wait for the received file in ~/Downloads, returning the exact downloaded path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_label": {
                    "type": "string",
                    "description": "AirDrop recipient label to tap (default: 'MacBook').",
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "Maximum seconds to wait for the file to finish arriving in ~/Downloads (default: 12).",
                },
            },
        },
    },
    {
        "name": "iphone_wait",
        "description": (
            "Wait until visible text or a native WDA selector (predicate string / class chain / xpath) becomes "
            "present or absent on screen without manual polling loops."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Visible text to wait for in label/name/value."},
                "exact": {"type": "boolean", "description": "Require exact text match (default: false)."},
                "using": {
                    "type": "string",
                    "enum": ["predicate string", "class chain", "xpath", "accessibility id", "name", "class name"],
                    "description": "Alternative to text: native WDA locator strategy.",
                },
                "value": {"type": "string", "description": "Locator expression when using 'using'."},
                "state": {
                    "type": "string",
                    "enum": ["present", "absent"],
                    "description": "Wait for element to appear ('present', default) or disappear ('absent').",
                },
                "timeout_seconds": {"type": "number", "description": "Maximum wait duration in seconds (default: 15)."},
                "interval_seconds": {"type": "number", "description": "Polling interval in seconds (default: 0.6)."},
            },
        },
    },
    {
        "name": "iphone_gesture",
        "description": (
            "Advanced iOS gestures and native controls: pinch (zoom), rotate, two_finger_tap, "
            "scroll_to (scroll until text/selector is found), picker_select (spin date/option wheels), "
            "w3c_actions (multi-touch W3C WebDriver actions), and element_screenshot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["pinch", "rotate", "two_finger_tap", "scroll_to", "picker_select", "w3c_actions", "element_screenshot"],
                },
                "scale": {"type": "number", "description": "For pinch: >1 zooms in, <1 zooms out (e.g. 2.0 or 0.5)."},
                "rotation": {"type": "number", "description": "For rotate: angle in radians."},
                "velocity": {"type": "number", "description": "Gesture velocity for pinch/rotate (default: 1.0)."},
                "text": {"type": "string", "description": "For scroll_to: text to find while scrolling."},
                "exact": {"type": "boolean", "description": "For scroll_to: require exact match (default: false)."},
                "direction": {
                    "type": "string",
                    "enum": ["up", "down", "left", "right"],
                    "description": "For scroll_to: swipe direction per step (default: 'up').",
                },
                "max_swipes": {"type": "integer", "description": "For scroll_to: max swipe attempts (default: 8)."},
                "tap_when_found": {"type": "boolean", "description": "For scroll_to: tap the element once found (default: false)."},
                "using": {
                    "type": "string",
                    "enum": ["predicate string", "class chain", "xpath", "accessibility id", "name", "class name"],
                    "description": "Optional native WDA locator strategy (for pinch/rotate/two_finger_tap/scroll_to/element_screenshot).",
                },
                "value": {"type": "string", "description": "Locator value for 'using' or target value for picker_select."},
                "picker_index": {"type": "integer", "description": "For picker_select: picker wheel index on screen (default: 0)."},
                "order": {"type": "string", "enum": ["next", "previous"], "description": "For picker_select: wheel step direction (default: next)."},
                "offset": {"type": "number", "description": "For picker_select: step fraction between 0.01 and 0.5 (default: 0.1)."},
                "max_attempts": {"type": "integer", "description": "For picker_select: maximum turns while searching for value."},
                "actions": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "For w3c_actions: W3C WebDriver /actions payload (e.g. multi-touch gestures).",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_record_video",
        "description": (
            "Record the physical iPhone screen directly to a local .mp4 file on macOS via xcrun devicectl "
            "(works even without WDA). Use action='record' with duration_seconds, or 'start'/'stop' to record while automating."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["record", "start", "stop", "status"]},
                "save_path": {
                    "type": "string",
                    "description": "Local .mp4 path on macOS (default: ~/Downloads/iphone-record-<timestamp>.mp4).",
                },
                "duration_seconds": {
                    "type": "number",
                    "description": "Required for action='record': duration in seconds (1 to 300).",
                },
                "codec": {"type": "string", "enum": ["h264", "hevc"], "description": "Video codec (default: h264)."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_device",
        "description": (
            "Advanced device controls via WDA: screen orientation, light/dark appearance, Siri text commands, "
            "real & simulated GPS coordinates, Apple official Accessibility Audit, and WDA /appium/settings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "get_orientation",
                        "set_orientation",
                        "appearance",
                        "siri",
                        "get_location",
                        "get_simulated_location",
                        "set_simulated_location",
                        "clear_simulated_location",
                        "accessibility_audit",
                        "get_wda_settings",
                        "set_wda_settings",
                    ],
                },
                "orientation": {
                    "type": "string",
                    "enum": [
                        "PORTRAIT",
                        "LANDSCAPE",
                        "UIA_DEVICE_ORIENTATION_LANDSCAPERIGHT",
                        "UIA_DEVICE_ORIENTATION_PORTRAIT_UPSIDEDOWN",
                    ],
                },
                "mode": {"type": "string", "enum": ["light", "dark"], "description": "For action='appearance'."},
                "text": {"type": "string", "description": "Text prompt for action='siri'."},
                "latitude": {"type": "number", "description": "Latitude for action='set_simulated_location'."},
                "longitude": {"type": "number", "description": "Longitude for action='set_simulated_location'."},
                "audit_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional audit categories for accessibility_audit (default: XCUIAccessibilityAuditTypeAll).",
                },
                "settings": {"type": "object", "description": "Key-value dictionary for action='set_wda_settings'."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_dev",
        "description": (
            "iOS developer & system utilities via xcrun devicectl/WDA: install .app/.ipa bundles, copy files "
            "from/to app containers, list/terminate processes, reset app privacy permissions (camera/location/etc.), "
            "and reboot the device (DESTRUCTIVE: confirm before reboot or terminate_process)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "install_app",
                        "copy_from",
                        "copy_to",
                        "list_processes",
                        "terminate_process",
                        "reset_app_auth",
                        "reboot",
                    ],
                },
                "app_path": {"type": "string", "description": "Path to .app or .ipa bundle for install_app."},
                "source": {"type": "string", "description": "Source path for copy_from (on iPhone) or copy_to (on macOS)."},
                "destination": {"type": "string", "description": "Destination path for copy_from (on macOS) or copy_to (on iPhone)."},
                "domain_type": {
                    "type": "string",
                    "enum": ["appDataContainer", "appGroupDataContainer", "temporary", "systemCrashLogs"],
                    "description": "Container domain for copy_from/copy_to (default: appDataContainer).",
                },
                "domain_identifier": {
                    "type": "string",
                    "description": "App Bundle ID or group identifier (required for appDataContainer/appGroupDataContainer).",
                },
                "query": {"type": "string", "description": "Optional filter string for list_processes."},
                "limit": {"type": "integer", "description": "Max processes returned (default: 80)."},
                "pid": {"type": "integer", "description": "Target PID for terminate_process."},
                "force_kill": {"type": "boolean", "description": "Send SIGKILL on terminate_process (default: false)."},
                "resource": {
                    "type": "string",
                    "description": (
                        "For reset_app_auth (active app): friendly name ('location', 'camera', 'photos', "
                        "'microphone', 'contacts', 'calendar', 'reminders', 'health', 'bluetooth', 'local_network', "
                        "'user_tracking', 'focus', 'homekit', 'media_library') or raw XCUIProtectedResource integer."
                    ),
                },
                "style": {
                    "type": "string",
                    "enum": ["full", "userspace"],
                    "description": "Reboot mode (default: full). Always ask confirmation before invoking.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_wda_raw",
        "description": (
            "Escape hatch to invoke any WebDriverAgent HTTP endpoint directly (GET/POST/DELETE), "
            "including experimental routes or native locators (/element, /elements, /wda/...)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "enum": ["GET", "POST", "DELETE", "OPTIONS"]},
                "path": {"type": "string", "description": "Relative WDA path (e.g. '/wda/pressableButtons', '/element')."},
                "payload": {"type": "object", "description": "Optional JSON payload for POST."},
                "needs_session": {
                    "type": "boolean",
                    "description": "Automatically prefix path with /session/{sid} (default: true).",
                },
            },
            "required": ["method", "path"],
        },
    },
]


def _compress_png_to_jpeg(png_bytes: bytes, max_dimension: int = 800, quality: int = 75) -> Tuple[bytes, str]:
    """Resize and compress PNG bytes to JPEG using macOS native `/usr/bin/sips` (zero pip deps)."""
    if not os.path.exists("/usr/bin/sips"):
        return png_bytes, "image/png"
    fd_in, path_in = tempfile.mkstemp(prefix="iphone_shot_", suffix=".png")
    fd_out, path_out = tempfile.mkstemp(prefix="iphone_shot_", suffix=".jpg")
    os.close(fd_in)
    os.close(fd_out)
    try:
        with open(path_in, "wb") as fh:
            fh.write(png_bytes)
        cmd = [
            "/usr/bin/sips",
            "-Z",
            str(max(200, int(max_dimension))),
            "-s",
            "format",
            "jpeg",
            "-s",
            "formatOptions",
            str(max(30, min(95, int(quality)))),
            path_in,
            "--out",
            path_out,
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10.0, check=False)
        if proc.returncode == 0 and os.path.exists(path_out) and os.path.getsize(path_out) > 0:
            with open(path_out, "rb") as fh:
                return fh.read(), "image/jpeg"
        return png_bytes, "image/png"
    finally:
        for p in (path_in, path_out):
            try:
                os.unlink(p)
            except OSError:
                pass


def _snapshot_downloads() -> Dict[str, Tuple[int, float]]:
    snap: Dict[str, Tuple[int, float]] = {}
    if not os.path.isdir(DOWNLOADS_DIR):
        return snap
    for name in os.listdir(DOWNLOADS_DIR):
        if name.startswith("."):
            continue
        full = os.path.join(DOWNLOADS_DIR, name)
        try:
            st = os.stat(full)
            snap[full] = (st.st_size, st.st_mtime)
        except OSError:
            pass
    return snap


def _wait_new_downloads(before: Dict[str, Tuple[int, float]], timeout: float = 12.0) -> List[str]:
    deadline = time.time() + max(2.0, float(timeout))
    stable_hits: Dict[str, Tuple[int, int]] = {}
    while time.time() < deadline:
        now = _snapshot_downloads()
        candidates: List[str] = []
        for path, (size, mtime) in now.items():
            if path.endswith((".download", ".crdownload", ".part")):
                continue
            prev = before.get(path)
            if prev is None or prev[1] != mtime:
                if size > 0:
                    prev_size, count = stable_hits.get(path, (-1, 0))
                    if prev_size == size:
                        stable_hits[path] = (size, count + 1)
                        if count + 1 >= 2:
                            candidates.append(path)
                    else:
                        stable_hits[path] = (size, 1)
        if candidates:
            return sorted(candidates)
        time.sleep(0.5)
    return []


class IPhoneMCPServer:
    """MCP tool dispatcher backed by WDAClient and xcrun devicectl."""

    def __init__(self, client: Optional[WDAClient] = None) -> None:
        self.client = client or WDAClient()

    def _device_udid(self) -> str:
        if hasattr(self.client, "resolve_udid"):
            return self.client.resolve_udid()
        udid = getattr(self.client, "udid", "")
        if not udid:
            raise WDAError("IPHONE_UDID is not configured.")
        return str(udid)

    def _text(self, data: Any) -> List[Dict[str, Any]]:
        if isinstance(data, str):
            text = data
        else:
            text = json.dumps(data, ensure_ascii=False, indent=2)
        return [{"type": "text", "text": text}]

    def handle_call(self, name: str, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        if name == "iphone_status":
            return self._tool_status(args)
        if name == "iphone_connect":
            return self._tool_connect(args)
        if name == "iphone_disconnect":
            return self._tool_disconnect(args)
        if name == "iphone_ui_tree":
            return self._tool_ui_tree(args)
        if name == "iphone_screenshot":
            return self._tool_screenshot(args)
        if name == "iphone_tap":
            return self._tool_tap(args)
        if name == "iphone_swipe":
            return self._tool_swipe(args)
        if name == "iphone_type":
            return self._tool_type(args)
        if name == "iphone_press_button":
            return self._tool_press_button(args)
        if name == "iphone_open_app":
            return self._tool_open_app(args)
        if name == "iphone_open_url":
            return self._tool_open_url(args)
        if name == "iphone_alert":
            return self._tool_alert(args)
        if name == "iphone_clipboard":
            return self._tool_clipboard(args)
        if name == "iphone_list_apps":
            return self._tool_list_apps(args)
        if name == "iphone_uninstall_app":
            return self._tool_uninstall_app(args)
        if name == "iphone_airdrop_to_mac":
            return self._tool_airdrop_to_mac(args)
        if name == "iphone_wait":
            return self._tool_wait(args)
        if name == "iphone_gesture":
            return self._tool_gesture(args)
        if name == "iphone_record_video":
            return self._tool_record_video(args)
        if name == "iphone_device":
            return self._tool_device(args)
        if name == "iphone_dev":
            return self._tool_dev(args)
        if name == "iphone_wda_raw":
            return self._tool_wda_raw(args)
        raise ValueError(f"Unknown tool: {name}")

    def _tool_status(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        auto_start = bool(args.get("auto_start", False))
        usb_devices = usbmux_list_devices()
        try:
            core_devices = devicectl.list_devices(physical_only=True)
        except Exception as exc:
            core_devices = [{"error": str(exc)}]

        state = _load_state()
        managed_pid = int(state.get("runner_pid") or 0)
        managed_alive = _pid_is_wda_xcodebuild(managed_pid)

        wda_info: Dict[str, Any] = {"running": False}
        try:
            st = self.client.ensure_connected(auto_start=auto_start, force_probe=True)
            val = st.get("value") or {}
            wda_info = {
                "running": True,
                "transport": self.client.target.label if self.client.target else None,
                "session_id": self.client.session_id,
                "wda_version": (val.get("build") or {}).get("version"),
                "ios_version": (val.get("os") or {}).get("version"),
                "ios_ip": (val.get("ios") or {}).get("ip"),
                "active_app": self.client.active_app_info().get("bundleId"),
                "screen": self.client.screen_info().get("screenSize"),
                "locked": self.client.is_locked(),
                "battery": self.client.battery_info(),
            }
        except WDAError as exc:
            wda_info["detail"] = str(exc)

        return self._text(
            {
                "configured_udid": self.client.udid or "(auto-detect)",
                "usb_devices": usb_devices,
                "coredevice_physical": core_devices,
                "managed_wda_runner": {"pid": managed_pid if managed_alive else None, "alive": managed_alive},
                "wda": wda_info,
            }
        )

    def _tool_connect(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        timeout = float(args.get("timeout_seconds") or 40.0)
        allow_build = bool(args.get("allow_build", True))
        started = self.client.start_wda(timeout_seconds=timeout, allow_build=allow_build)
        sid = self.client.ensure_session(auto_start=False)
        active = self.client.active_app_info()
        w, h = self.client.window_size()
        return self._text(
            {
                "connected": True,
                "already_running": started.get("already_running"),
                "mode": started.get("mode", "existing"),
                "transport": started.get("transport"),
                "session_id": sid,
                "active_app": active.get("bundleId"),
                "screen": {"width": w, "height": h},
            }
        )

    def _tool_disconnect(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        delete_session = bool(args.get("delete_session", True))
        res = self.client.stop_managed_wda(delete_session=delete_session)
        return self._text(res)

    def _tool_ui_tree(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        xml_source = self.client.page_source()
        fmt = str(args.get("format") or "compact").lower()
        if fmt == "xml":
            return self._text(xml_source)

        parsed = parse_ui_tree(
            xml_source,
            include_hidden=bool(args.get("include_hidden", False)),
            include_all=bool(args.get("include_all", False)),
            query=args.get("query"),
            types=args.get("types"),
            max_elements=int(args.get("max_elements") or 120),
            screen_size=None,
        )
        scr = parsed.get("screen") or {}
        if not scr.get("width") or not scr.get("height"):
            w, h = self.client.window_size()
            parsed = parse_ui_tree(
                xml_source,
                include_hidden=bool(args.get("include_hidden", False)),
                include_all=bool(args.get("include_all", False)),
                query=args.get("query"),
                types=args.get("types"),
                max_elements=int(args.get("max_elements") or 120),
                screen_size=(w, h),
            )
        if fmt == "json":
            return self._text(parsed)
        return self._text(format_ui_tree_compact(parsed))

    def _tool_screenshot(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        png_bytes = self.client.screenshot_png_bytes()
        full_res = bool(args.get("full_resolution", False))
        max_dim = int(args.get("max_dimension") or 800)
        save_path = args.get("save_path")

        if full_res:
            img_bytes, mime = png_bytes, "image/png"
        else:
            img_bytes, mime = _compress_png_to_jpeg(png_bytes, max_dimension=max_dim, quality=75)

        saved_to = None
        if isinstance(save_path, str) and save_path.strip():
            expanded = os.path.abspath(os.path.expanduser(save_path.strip()))
            os.makedirs(os.path.dirname(expanded), exist_ok=True)
            with open(expanded, "wb") as fh:
                fh.write(png_bytes if expanded.lower().endswith(".png") else img_bytes)
            saved_to = expanded

        w, h = self.client.window_size()
        meta = {
            "logical_screen_points": {"width": w, "height": h},
            "mime_type": mime,
            "bytes": len(img_bytes),
        }
        if saved_to:
            meta["saved_path"] = saved_to

        return [
            {"type": "text", "text": json.dumps(meta, ensure_ascii=False)},
            {
                "type": "image",
                "data": base64.b64encode(img_bytes).decode("ascii"),
                "mimeType": mime,
            },
        ]

    def _tool_tap(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        text = args.get("text")
        x = args.get("x")
        y = args.get("y")
        matched_element = None

        if isinstance(text, str) and text.strip():
            xml_source = self.client.page_source()
            w, h = self.client.window_size()
            matches = find_elements_by_text(
                xml_source,
                text,
                exact=bool(args.get("exact", False)),
                screen_size=(w, h),
            )
            if not matches:
                raise WDAError(f"No visible element found matching {text!r}. Use iphone_ui_tree to inspect the screen.")
            idx = int(args.get("index") or 0)
            if idx < 0 or idx >= len(matches):
                raise WDAError(f"index={idx} out of range (found {len(matches)} elements matching {text!r}).")
            matched_element = matches[idx]
            tx, ty = float(matched_element["cx"]), float(matched_element["cy"])
        elif x is not None and y is not None:
            tx, ty = float(x), float(y)
        else:
            raise ValueError("Provide either (x and y) OR text to iphone_tap.")

        hold_seconds = args.get("hold_seconds")
        double_tap = bool(args.get("double_tap", False))
        if hold_seconds is not None and float(hold_seconds) > 0:
            self.client.touch_and_hold(tx, ty, duration=float(hold_seconds))
            gesture = f"touch_and_hold({float(hold_seconds):.2f}s)"
        elif double_tap:
            self.client.double_tap(tx, ty)
            gesture = "double_tap"
        else:
            self.client.tap(tx, ty)
            gesture = "tap"

        result: Dict[str, Any] = {"ok": True, "gesture": gesture, "x": int(round(tx)), "y": int(round(ty))}
        if matched_element:
            result["matched_element"] = {
                "type": matched_element.get("type"),
                "label": matched_element.get("label"),
                "name": matched_element.get("name"),
                "rect": matched_element.get("rect"),
            }
        return self._text(result)

    def _tool_swipe(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        duration = float(args.get("duration") or 0.35)
        direction = args.get("direction")

        if isinstance(direction, str) and direction.strip():
            w, h = self.client.window_size()
            dist = str(args.get("distance") or "medium").lower()
            frac = {"short": 0.25, "medium": 0.50, "long": 0.72}.get(dist, 0.50)
            cx, cy = w / 2.0, h / 2.0
            dy = (h * frac) / 2.0
            dx = (w * frac) / 2.0
            d = direction.strip().lower()
            if d == "up":
                fx, fy, tx, ty = cx, min(h - 60, cy + dy), cx, max(90, cy - dy)
            elif d == "down":
                fx, fy, tx, ty = cx, max(120, cy - dy), cx, min(h - 60, cy + dy)
            elif d == "left":
                fx, fy, tx, ty = min(w - 20, cx + dx), cy, max(20, cx - dx), cy
            elif d == "right":
                fx, fy, tx, ty = max(20, cx - dx), cy, min(w - 20, cx + dx), cy
            else:
                raise ValueError(f"Invalid direction: {direction!r}")
        else:
            for k in ("from_x", "from_y", "to_x", "to_y"):
                if args.get(k) is None:
                    raise ValueError("Provide direction OR (from_x, from_y, to_x, to_y) to iphone_swipe.")
            fx, fy = float(args["from_x"]), float(args["from_y"])
            tx, ty = float(args["to_x"]), float(args["to_y"])

        self.client.drag(fx, fy, tx, ty, duration=duration)
        return self._text(
            {
                "ok": True,
                "from": {"x": int(round(fx)), "y": int(round(fy))},
                "to": {"x": int(round(tx)), "y": int(round(ty))},
                "duration": duration,
            }
        )

    def _tool_type(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        text = str(args.get("text") or "")
        target_text = args.get("target_text")
        tapped = None
        if isinstance(target_text, str) and target_text.strip():
            tap_res = self._tool_tap({"text": target_text})
            tapped = json.loads(tap_res[0]["text"])
            time.sleep(0.35)

        cleared = False
        if bool(args.get("clear_first", False)):
            cleared = self.client.clear_active_element()

        to_send = text + ("\n" if bool(args.get("submit", False)) else "")
        if to_send:
            self.client.type_keys(to_send)

        dismissed = False
        if bool(args.get("dismiss_keyboard", False)):
            try:
                self.client.dismiss_keyboard()
                dismissed = True
            except WDAError:
                pass

        return self._text(
            {
                "ok": True,
                "typed_chars": len(text),
                "submitted": bool(args.get("submit", False)),
                "cleared_first": cleared,
                "dismissed_keyboard": dismissed,
                "tapped_target": tapped,
            }
        )

    def _tool_press_button(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        btn = str(args.get("button") or "").strip()
        duration = args.get("duration")
        if btn == "home":
            self.client.homescreen()
        elif btn == "lock":
            self.client.lock()
        elif btn == "unlock":
            self.client.unlock()
        elif btn == "dismiss_keyboard":
            self.client.dismiss_keyboard()
        elif btn in ("volumeUp", "volumeDown"):
            self.client.press_button(btn, duration=float(duration) if duration is not None else None)
        else:
            raise ValueError(f"Invalid button: {btn!r}")
        return self._text({"ok": True, "button": btn})

    def _tool_open_app(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        bundle_id = str(args.get("bundle_id") or "").strip()
        app_name = str(args.get("app_name") or "").strip()
        action = str(args.get("action") or "activate").strip().lower()

        resolved = None
        if not bundle_id and app_name:
            resolved = devicectl.resolve_bundle_id(self._device_udid(), app_name)
            if not resolved:
                raise WDAError(f"App {app_name!r} not found on device. Use iphone_list_apps to inspect bundle IDs.")
            bundle_id = resolved["bundle_id"]
        if not bundle_id:
            raise ValueError("Provide bundle_id or app_name to iphone_open_app.")

        if action == "activate":
            self.client.activate_app(bundle_id)
        elif action == "launch":
            self.client.launch_app(bundle_id)
        elif action == "terminate":
            terminated = self.client.terminate_app(bundle_id)
            return self._text({"ok": True, "action": "terminate", "bundle_id": bundle_id, "terminated": terminated})
        else:
            raise ValueError(f"Invalid action: {action!r}")

        return self._text(
            {
                "ok": True,
                "action": action,
                "bundle_id": bundle_id,
                "resolved_name": resolved["name"] if resolved else None,
            }
        )

    def _tool_open_url(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        url = str(args.get("url") or "").strip()
        if not url:
            raise ValueError("url is required for iphone_open_url.")
        bundle_id = str(args.get("bundle_id") or "").strip() or None
        self.client.open_url(url, bundle_id=bundle_id)
        return self._text({"ok": True, "url": url, "bundle_id": bundle_id})

    def _tool_alert(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        action = str(args.get("action") or "get").strip().lower()
        button_name = str(args.get("button_name") or "").strip() or None
        if action == "get":
            text = self.client.get_alert_text()
            buttons = self.client.get_alert_buttons() if text is not None else []
            return self._text({"present": text is not None, "text": text, "buttons": buttons})
        if action == "accept":
            self.client.accept_alert(name=button_name)
            return self._text({"ok": True, "action": "accept", "button_name": button_name})
        if action == "dismiss":
            self.client.dismiss_alert(name=button_name)
            return self._text({"ok": True, "action": "dismiss", "button_name": button_name})
        if action == "type":
            text = str(args.get("text") or "")
            self.client.set_alert_text(text)
            return self._text({"ok": True, "action": "type", "typed_chars": len(text)})
        raise ValueError(f"Invalid action for iphone_alert: {action!r}")

    def _tool_clipboard(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        action = str(args.get("action") or "").strip().lower()
        if action == "get":
            return self._text({"text": self.client.get_pasteboard()})
        if action == "set":
            text = str(args.get("text") or "")
            self.client.set_pasteboard(text)
            return self._text({"ok": True, "copied_chars": len(text)})
        raise ValueError(f"Invalid action for iphone_clipboard: {action!r}")

    def _tool_list_apps(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        query = args.get("query")
        user_only = bool(args.get("user_only", True))
        apps = devicectl.list_apps(self._device_udid(), query=query, user_only=user_only)
        return self._text({"count": len(apps), "apps": apps})

    def _tool_uninstall_app(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        bundle_id = str(args.get("bundle_id") or "").strip()
        res = devicectl.uninstall_app(self._device_udid(), bundle_id)
        return self._text(res)

    def _tool_airdrop_to_mac(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        target_label = str(args.get("target_label") or "MacBook").strip()
        wait_seconds = float(args.get("wait_seconds") or 12.0)

        before = _snapshot_downloads()
        xml_source = self.client.page_source()
        w, h = self.client.window_size()
        steps: List[str] = []

        mac_hits = find_elements_by_text(xml_source, target_label, screen_size=(w, h))
        if mac_hits:
            el = mac_hits[0]
            self.client.tap(el["cx"], el["cy"])
            steps.append(f"tapped {el.get('label') or el.get('name') or target_label} at ({el['cx']},{el['cy']})")
        else:
            airdrop_hits = find_elements_by_text(xml_source, "AirDrop", screen_size=(w, h))
            if not airdrop_hits:
                raise WDAError(
                    f"Neither {target_label!r} nor 'AirDrop' was found on screen. "
                    "Open the iOS Share Sheet before calling iphone_airdrop_to_mac."
                )
            ad = airdrop_hits[0]
            self.client.tap(ad["cx"], ad["cy"])
            steps.append(f"tapped AirDrop at ({ad['cx']},{ad['cy']})")
            time.sleep(2.0)

            xml2 = self.client.page_source()
            mac_hits2 = find_elements_by_text(xml2, target_label, screen_size=(w, h))
            if mac_hits2:
                el2 = mac_hits2[0]
                self.client.tap(el2["cx"], el2["cy"])
                steps.append(f"tapped {el2.get('label') or target_label} at ({el2['cx']},{el2['cy']})")
            else:
                self.client.tap(59, 237)
                steps.append("tapped fallback AirDrop target slot at (59,237)")

        arrived = _wait_new_downloads(before, timeout=wait_seconds)

        # Dismiss lingering share popover if still open
        try:
            xml_after = self.client.page_source().lower()
            if "dismiss popup" in xml_after or "fechar popup" in xml_after:
                self.client.tap(200, 150)
                steps.append("dismissed lingering popover at (200,150)")
        except WDAError:
            pass

        return self._text(
            {
                "ok": len(arrived) > 0,
                "steps": steps,
                "downloaded_files": arrived,
                "downloads_dir": DOWNLOADS_DIR,
            }
        )

    def _tool_wait(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        text = args.get("text")
        using = args.get("using")
        value = args.get("value")
        exact = bool(args.get("exact", False))
        state = str(args.get("state") or "present").strip().lower()
        timeout = max(0.5, float(args.get("timeout_seconds") or 15.0))
        interval = max(0.2, float(args.get("interval_seconds") or 0.6))

        if state not in ("present", "absent"):
            raise ValueError(f"Invalid state in iphone_wait: {state!r}")
        if not (isinstance(text, str) and text.strip()) and not (using and value):
            raise ValueError("Provide text OR (using and value) to iphone_wait.")

        start = time.time()
        deadline = start + timeout
        checks = 0
        last_match: Optional[Dict[str, Any]] = None

        while True:
            checks += 1
            found = False
            if isinstance(text, str) and text.strip():
                xml_source = self.client.page_source()
                w, h = self.client.window_size()
                hits = find_elements_by_text(xml_source, text, exact=exact, screen_size=(w, h))
                if hits:
                    found = True
                    last_match = hits[0]
            else:
                ids = self.client.find_elements(str(using), str(value))
                if ids:
                    found = True
                    last_match = {"element_id": ids[0], "matches": len(ids)}

            if (state == "present" and found) or (state == "absent" and not found):
                return self._text(
                    {
                        "ok": True,
                        "state": state,
                        "elapsed_seconds": round(time.time() - start, 2),
                        "checks": checks,
                        "match": last_match if state == "present" else None,
                    }
                )
            if time.time() >= deadline:
                target_desc = repr(text) if text else f"{using}={value!r}"
                raise WDAError(
                    f"Timed out ({timeout:.1f}s) waiting for state={state!r} on {target_desc} after {checks} checks."
                )
            time.sleep(interval)

    def _resolve_optional_element(self, args: Dict[str, Any]) -> Optional[str]:
        using = args.get("using")
        value = args.get("value")
        if using and value:
            return self.client.find_element(str(using), str(value))
        return None

    def _tool_gesture(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        action = str(args.get("action") or "").strip().lower()

        if action == "pinch":
            if args.get("scale") is None:
                raise ValueError("scale is required for pinch (e.g. 2.0 zoom in, 0.5 zoom out).")
            elem_id = self._resolve_optional_element(args)
            scale = float(args["scale"])
            velocity = float(args.get("velocity") if args.get("velocity") is not None else (1.0 if scale >= 1.0 else -1.0))
            self.client.pinch(scale=scale, velocity=velocity, element_id=elem_id)
            return self._text({"ok": True, "action": "pinch", "scale": scale, "velocity": velocity, "element_id": elem_id})

        if action == "rotate":
            if args.get("rotation") is None:
                raise ValueError("rotation (in radians) is required for rotate.")
            elem_id = self._resolve_optional_element(args)
            rotation = float(args["rotation"])
            velocity = float(args.get("velocity") if args.get("velocity") is not None else 1.0)
            self.client.rotate(rotation=rotation, velocity=velocity, element_id=elem_id)
            return self._text({"ok": True, "action": "rotate", "rotation": rotation, "velocity": velocity, "element_id": elem_id})

        if action == "two_finger_tap":
            elem_id = self._resolve_optional_element(args)
            self.client.two_finger_tap(element_id=elem_id)
            return self._text({"ok": True, "action": "two_finger_tap", "element_id": elem_id})

        if action == "picker_select":
            wheels = self.client.find_elements("class name", "XCUIElementTypePickerWheel")
            if not wheels:
                raise WDAError("No XCUIElementTypePickerWheel found on screen.")
            pidx = int(args.get("picker_index") or 0)
            if pidx < 0 or pidx >= len(wheels):
                raise WDAError(f"picker_index={pidx} out of range (found {len(wheels)} picker wheels).")
            wheel_id = wheels[pidx]
            order = str(args.get("order") or "next").lower()
            offset = float(args.get("offset") or 0.1)
            val = args.get("value")
            max_attempts = args.get("max_attempts")
            self.client.select_picker_wheel(
                wheel_id,
                order=order,
                offset=offset,
                value=str(val) if val is not None else None,
                max_attempts=int(max_attempts) if max_attempts is not None else None,
            )
            return self._text({"ok": True, "action": "picker_select", "picker_index": pidx, "order": order, "value": val})

        if action == "scroll_to":
            text = args.get("text")
            using = args.get("using")
            value = args.get("value")
            if using and value and not text:
                elem_id = self.client.find_element(str(using), str(value))
                self.client.scroll_to_element(elem_id)
                return self._text({"ok": True, "action": "scroll_to", "mode": "native_wda", "element_id": elem_id})

            if not isinstance(text, str) or not text.strip():
                raise ValueError("Provide text OR (using and value) for scroll_to.")
            exact = bool(args.get("exact", False))
            direction = str(args.get("direction") or "up").strip().lower()
            max_swipes = max(1, min(30, int(args.get("max_swipes") or 8)))
            tap_when_found = bool(args.get("tap_when_found", False))
            w, h = self.client.window_size()

            for step in range(max_swipes + 1):
                xml_source = self.client.page_source()
                hits = find_elements_by_text(xml_source, text, exact=exact, screen_size=(w, h))
                if hits:
                    el = hits[0]
                    tapped = False
                    if tap_when_found:
                        self.client.tap(el["cx"], el["cy"])
                        tapped = True
                    return self._text(
                        {
                            "ok": True,
                            "action": "scroll_to",
                            "swipes_done": step,
                            "tapped": tapped,
                            "element": el,
                        }
                    )
                if step < max_swipes:
                    self._tool_swipe({"direction": direction, "distance": "medium", "duration": 0.35})
                    time.sleep(0.6)

            raise WDAError(f"Element matching {text!r} not found after {max_swipes} swipes ({direction}).")

        if action == "w3c_actions":
            w3c = args.get("actions")
            if not isinstance(w3c, list) or not w3c:
                raise ValueError("actions must be a non-empty list of W3C action chains.")
            self.client.perform_w3c_actions(w3c)
            return self._text({"ok": True, "action": "w3c_actions", "chains": len(w3c)})

        if action == "element_screenshot":
            elem_id = self._resolve_optional_element(args)
            if not elem_id:
                raise ValueError("Provide using and value for element_screenshot.")
            png_bytes = self.client.element_screenshot_png_bytes(elem_id)
            img_bytes, mime = _compress_png_to_jpeg(png_bytes, max_dimension=800, quality=80)
            return [
                {"type": "text", "text": json.dumps({"ok": True, "element_id": elem_id, "bytes": len(img_bytes), "mime_type": mime})},
                {"type": "image", "data": base64.b64encode(img_bytes).decode("ascii"), "mimeType": mime},
            ]

        raise ValueError(f"Invalid action in iphone_gesture: {action!r}")

    def _tool_record_video(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        action = str(args.get("action") or "").strip().lower()
        codec = str(args.get("codec") or "h264").strip().lower()
        default_name = f"iphone-record-{time.strftime('%Y%m%d-%H%M%S')}.mp4"
        save_path = str(args.get("save_path") or os.path.join(DOWNLOADS_DIR, default_name)).strip()

        if action == "status":
            state = _load_state()
            pid = int(state.get("record_pid") or 0)
            alive = devicectl._pid_is_devicectl_record(pid)
            return self._text(
                {
                    "recording": alive,
                    "pid": pid if alive else None,
                    "path": state.get("record_path") if alive else None,
                }
            )

        if action == "record":
            if args.get("duration_seconds") is None:
                raise ValueError("duration_seconds is required for action='record'.")
            res = devicectl.record_screen_fixed(
                self._device_udid(),
                destination=save_path,
                duration_seconds=float(args["duration_seconds"]),
                codec=codec,
            )
            return self._text(res)

        if action == "start":
            state = _load_state()
            prev_pid = int(state.get("record_pid") or 0)
            if devicectl._pid_is_devicectl_record(prev_pid):
                raise devicectl.DeviceCtlError(
                    f"A screen recording is already active (PID {prev_pid} -> {state.get('record_path')}). Call action='stop' first."
                )
            os.makedirs(CACHE_DIR, exist_ok=True)
            res = devicectl.start_screen_recording(
                self._device_udid(),
                destination=save_path,
                codec=codec,
                log_path=RECORD_LOG_PATH,
            )
            _save_state({"record_pid": res["pid"], "record_path": res["path"]})
            return self._text(res)

        if action == "stop":
            state = _load_state()
            pid = int(state.get("record_pid") or 0)
            path = str(state.get("record_path") or "")
            res = devicectl.stop_screen_recording(pid, path)
            _save_state({"record_pid": 0})
            return self._text(res)

        raise ValueError(f"Invalid action in iphone_record_video: {action!r}")

    def _tool_device(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        action = str(args.get("action") or "").strip().lower()

        if action == "get_orientation":
            return self._text({"orientation": self.client.get_orientation()})
        if action == "set_orientation":
            ori = str(args.get("orientation") or "").strip()
            if not ori:
                raise ValueError("orientation is required (PORTRAIT, LANDSCAPE, etc.).")
            self.client.set_orientation(ori)
            return self._text({"ok": True, "orientation": ori})
        if action == "appearance":
            mode = str(args.get("mode") or "").strip().lower()
            self.client.set_appearance(mode)
            return self._text({"ok": True, "appearance": mode})
        if action == "siri":
            text = str(args.get("text") or "").strip()
            if not text:
                raise ValueError("text is required for action='siri'.")
            self.client.activate_siri(text)
            return self._text({"ok": True, "siri_text": text})
        if action == "get_location":
            return self._text(self.client.get_location())
        if action == "get_simulated_location":
            return self._text(self.client.get_simulated_location())
        if action == "set_simulated_location":
            if args.get("latitude") is None or args.get("longitude") is None:
                raise ValueError("latitude and longitude are required for set_simulated_location.")
            lat, lon = float(args["latitude"]), float(args["longitude"])
            self.client.set_simulated_location(lat, lon)
            return self._text({"ok": True, "simulated_location": {"latitude": lat, "longitude": lon}})
        if action == "clear_simulated_location":
            self.client.clear_simulated_location()
            return self._text({"ok": True, "simulated_location_cleared": True})
        if action == "accessibility_audit":
            audit_types = args.get("audit_types")
            issues = self.client.perform_accessibility_audit(audit_types=audit_types)
            return self._text({"issues_count": len(issues), "issues": issues})
        if action == "get_wda_settings":
            return self._text(self.client.get_settings())
        if action == "set_wda_settings":
            settings = args.get("settings")
            if not isinstance(settings, dict) or not settings:
                raise ValueError("settings must be a non-empty JSON object.")
            updated = self.client.set_settings(settings)
            return self._text({"ok": True, "settings": updated})

        raise ValueError(f"Invalid action in iphone_device: {action!r}")

    def _tool_dev(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        action = str(args.get("action") or "").strip().lower()

        if action == "install_app":
            app_path = str(args.get("app_path") or "").strip()
            if not app_path:
                raise ValueError("app_path is required for install_app.")
            return self._text(devicectl.install_app(self._device_udid(), app_path))

        if action in ("copy_from", "copy_to"):
            direction = "from" if action == "copy_from" else "to"
            source = str(args.get("source") or "").strip()
            destination = str(args.get("destination") or "").strip()
            if not source or not destination:
                raise ValueError("source and destination are required for copy_from/copy_to.")
            domain_type = str(args.get("domain_type") or "appDataContainer").strip()
            domain_id = str(args.get("domain_identifier") or "").strip() or None
            return self._text(
                devicectl.copy_files(
                    self._device_udid(),
                    direction=direction,
                    source=source,
                    destination=destination,
                    domain_type=domain_type,
                    domain_identifier=domain_id,
                )
            )

        if action == "list_processes":
            procs = devicectl.list_processes(
                self._device_udid(),
                query=args.get("query"),
                limit=int(args.get("limit") or 80),
            )
            return self._text({"count": len(procs), "processes": procs})

        if action == "terminate_process":
            if args.get("pid") is None:
                raise ValueError("pid is required for terminate_process.")
            return self._text(
                devicectl.terminate_process(
                    self._device_udid(),
                    pid=int(args["pid"]),
                    force_kill=bool(args.get("force_kill", False)),
                )
            )

        if action == "reset_app_auth":
            raw_res = str(args.get("resource") or "").strip().lower()
            if not raw_res:
                raise ValueError(f"resource is required. Valid options: {sorted(PROTECTED_RESOURCES.keys())}")
            if raw_res in PROTECTED_RESOURCES:
                code = PROTECTED_RESOURCES[raw_res]
            else:
                try:
                    code = int(raw_res, 0)
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid resource: {raw_res!r}. Use one of {sorted(PROTECTED_RESOURCES.keys())} or an integer."
                    ) from exc
            self.client.reset_app_auth(code)
            return self._text({"ok": True, "resource": raw_res, "code": code})

        if action == "reboot":
            style = str(args.get("style") or "full").strip().lower()
            return self._text(devicectl.reboot_device(self._device_udid(), style=style))

        raise ValueError(f"Invalid action in iphone_dev: {action!r}")

    def _tool_wda_raw(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        method = str(args.get("method") or "GET").strip().upper()
        path = str(args.get("path") or "").strip()
        if not path:
            raise ValueError("path is required for iphone_wda_raw.")
        payload = args.get("payload")
        if payload is not None and not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object.")
        needs_session = bool(args.get("needs_session", True))
        res = self.client.raw_request(method, path, payload=payload, needs_session=needs_session)
        return self._text({"ok": True, "method": method, "path": path, "value": res})


def dispatch_rpc_message(server: IPhoneMCPServer, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Process a single MCP JSON-RPC 2.0 message and return a response dict (or None for notifications)."""
    method = msg.get("method")
    req_id = msg.get("id")

    if req_id is None:
        return None

    if method == "initialize":
        params = msg.get("params") or {}
        client_ver = str(params.get("protocolVersion") or "2024-11-05")
        negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "iphone-mcp", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}
    if method == "tools/call":
        params = msg.get("params") or {}
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_args, dict):
            tool_args = {}
        try:
            content = server.handle_call(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": content, "isError": False},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error in {tool_name}: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Unsupported method: {method}"},
    }


def run_stdio_server() -> None:
    """Main line-delimited JSON-RPC 2.0 stdio loop."""
    server = IPhoneMCPServer()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        resp = dispatch_rpc_message(server, msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
