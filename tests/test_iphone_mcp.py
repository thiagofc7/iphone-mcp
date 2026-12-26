"""Unit and JSON-RPC protocol tests for iphone-mcp."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from iphone_mcp.server import IPhoneMCPServer, TOOLS, dispatch_rpc_message  # noqa: E402
from iphone_mcp.ui_tree import find_elements_by_text, format_ui_tree_compact, parse_ui_tree  # noqa: E402
from iphone_mcp.wda_client import WDAClient, _format_udid_if_needed  # noqa: E402

SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<AppiumAUT>
  <XCUIElementTypeApplication type="XCUIElementTypeApplication" name="Safari" label="Safari" bundleId="com.apple.mobilesafari" enabled="true" visible="true" x="0" y="0" width="402" height="874">
    <XCUIElementTypeWindow enabled="true" visible="true" x="0" y="0" width="402" height="874">
      <XCUIElementTypeOther name="SafariWindow?View=Narrow&amp;UUID=123" enabled="true" visible="true" accessible="false" x="0" y="0" width="402" height="874">
        <XCUIElementTypeWebView name="WebView" enabled="true" visible="true" accessible="false" x="0" y="0" width="402" height="874"/>
        <XCUIElementTypeButton name="Back" label="Back" enabled="true" visible="true" accessible="true" x="16" y="62" width="44" height="44"/>
        <XCUIElementTypeStaticText name="title" label="Order Summary" enabled="true" visible="true" accessible="true" x="96" y="72" width="210" height="24"/>
        <XCUIElementTypeTextField name="Address" label="Address" value="example.com" enabled="true" visible="true" accessible="true" x="24" y="768" width="354" height="44"/>
        <XCUIElementTypeButton name="HiddenBtn" label="HiddenBtn" enabled="true" visible="false" accessible="true" x="10" y="10" width="40" height="40"/>
        <XCUIElementTypeButton name="OffscreenBtn" label="OffscreenBtn" enabled="true" visible="true" accessible="true" x="500" y="10" width="40" height="40"/>
      </XCUIElementTypeOther>
    </XCUIElementTypeWindow>
  </XCUIElementTypeApplication>
</AppiumAUT>
"""


class FakeWDAClient:
    udid = "00000000-0000000000000001"
    session_id = "TEST-SID-1"
    target = type("T", (), {"label": "USB usbmuxd (mock)"})()

    def __init__(self) -> None:
        self.calls = []

    def page_source(self) -> str:
        return SAMPLE_XML

    def window_size(self):
        return (402, 874)

    def active_app_info(self):
        return {"bundleId": "com.apple.mobilesafari"}

    def tap(self, x: float, y: float) -> None:
        self.calls.append(("tap", x, y))

    def double_tap(self, x: float, y: float) -> None:
        self.calls.append(("double_tap", x, y))

    def touch_and_hold(self, x: float, y: float, duration: float = 1.0) -> None:
        self.calls.append(("touch_and_hold", x, y, duration))

    def drag(self, fx: float, fy: float, tx: float, ty: float, duration: float = 0.35) -> None:
        self.calls.append(("drag", fx, fy, tx, ty, duration))

    def type_keys(self, text: str) -> None:
        self.calls.append(("type_keys", text))

    def clear_active_element(self) -> bool:
        self.calls.append(("clear",))
        return True

    def dismiss_keyboard(self) -> None:
        self.calls.append(("dismiss_keyboard",))

    def homescreen(self) -> None:
        self.calls.append(("homescreen",))

    def activate_app(self, bundle_id: str) -> None:
        self.calls.append(("activate_app", bundle_id))

    def open_url(self, url: str, bundle_id=None) -> None:
        self.calls.append(("open_url", url, bundle_id))

    def get_pasteboard(self) -> str:
        return "clipboard-sample"

    def set_pasteboard(self, text: str) -> None:
        self.calls.append(("set_pasteboard", text))

    def screenshot_png_bytes(self) -> bytes:
        return base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
        )

    def set_alert_text(self, text: str) -> None:
        self.calls.append(("set_alert_text", text))

    def find_element(self, using: str, value: str) -> str:
        self.calls.append(("find_element", using, value))
        return "ELEM-1"

    def find_elements(self, using: str, value: str):
        self.calls.append(("find_elements", using, value))
        return ["WHEEL-1"]

    def pinch(self, scale: float, velocity: float = 1.0, element_id=None) -> None:
        self.calls.append(("pinch", scale, velocity, element_id))

    def rotate(self, rotation: float, velocity: float = 1.0, element_id=None) -> None:
        self.calls.append(("rotate", rotation, velocity, element_id))

    def two_finger_tap(self, element_id=None) -> None:
        self.calls.append(("two_finger_tap", element_id))

    def select_picker_wheel(self, element_id: str, **kwargs) -> None:
        self.calls.append(("select_picker_wheel", element_id, kwargs))

    def perform_w3c_actions(self, actions) -> None:
        self.calls.append(("perform_w3c_actions", len(actions)))

    def get_orientation(self) -> str:
        return "PORTRAIT"

    def set_orientation(self, ori: str) -> None:
        self.calls.append(("set_orientation", ori))

    def set_appearance(self, name: str) -> None:
        self.calls.append(("set_appearance", name))

    def activate_siri(self, text: str) -> None:
        self.calls.append(("activate_siri", text))

    def set_simulated_location(self, lat: float, lon: float) -> None:
        self.calls.append(("set_simulated_location", lat, lon))

    def perform_accessibility_audit(self, audit_types=None):
        return [{"issue": "demo"}]

    def reset_app_auth(self, resource: int) -> None:
        self.calls.append(("reset_app_auth", resource))

    def get_settings(self):
        return {"snapshotMaxDepth": 50}

    def set_settings(self, settings):
        self.calls.append(("set_settings", settings))
        return settings

    def raw_request(self, method: str, path: str, payload=None, needs_session=True):
        self.calls.append(("raw_request", method, path, payload, needs_session))
        return {"pong": True}


class UITreeTests(unittest.TestCase):
    def test_parse_filters_hidden_and_offscreen(self) -> None:
        parsed = parse_ui_tree(SAMPLE_XML)
        self.assertEqual(parsed["bundle_id"], "com.apple.mobilesafari")
        self.assertEqual(parsed["screen"], {"width": 402, "height": 874})
        labels = [el.get("label") for el in parsed["elements"]]
        self.assertEqual(labels, ["Back", "Order Summary", "Address"])
        # Center of Back button: x=16, w=44 -> 38; y=62, h=44 -> 84
        self.assertEqual((parsed["elements"][0]["cx"], parsed["elements"][0]["cy"]), (38, 84))

    def test_compact_format_contains_tap_coords(self) -> None:
        text = format_ui_tree_compact(parse_ui_tree(SAMPLE_XML))
        self.assertIn("App: com.apple.mobilesafari", text)
        self.assertIn("Screen: 402x874 pt", text)
        self.assertIn("tap=(38,84)", text)
        self.assertIn("Order Summary", text)

    def test_find_elements_by_text_prioritizes_exact_and_interactive(self) -> None:
        hits = find_elements_by_text(SAMPLE_XML, "back")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["type"], "Button")
        self.assertEqual((hits[0]["cx"], hits[0]["cy"]), (38, 84))

    def test_udid_auto_format_and_detection(self) -> None:
        self.assertEqual(_format_udid_if_needed("000011112222333344445555"), "00001111-2222333344445555")
        client = WDAClient(udid="")
        with patch(
            "iphone_mcp.wda_client.usbmux_list_devices",
            return_value=[{"device_id": 7, "connection_type": "USB", "serial": "000011112222333344445555"}],
        ):
            self.assertEqual(client.resolve_udid(), "00001111-2222333344445555")


class MCPProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeWDAClient()
        self.server = IPhoneMCPServer(client=self.fake)

    def test_initialize_and_tools_list(self) -> None:
        init = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        )
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(init["result"]["serverInfo"]["name"], "iphone-mcp")

        listed = dispatch_rpc_message(self.server, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertEqual(len(names), len(TOOLS))
        self.assertEqual(len(names), 22)
        self.assertIn("iphone_ui_tree", names)
        self.assertIn("iphone_tap", names)
        self.assertIn("iphone_airdrop_to_mac", names)

    def test_tap_by_text_resolves_center(self) -> None:
        resp = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "iphone_tap", "arguments": {"text": "Back"}}},
        )
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(self.fake.calls, [("tap", 38.0, 84.0)])

    def test_swipe_up_computes_vertical_drag(self) -> None:
        resp = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "iphone_swipe", "arguments": {"direction": "up"}}},
        )
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(self.fake.calls[0][0], "drag")
        _, fx, fy, tx, ty, _ = self.fake.calls[0]
        self.assertEqual(fx, tx)
        self.assertGreater(fy, ty)

    def test_type_and_clipboard_and_screenshot(self) -> None:
        r_type = dispatch_rpc_message(
            self.server,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "iphone_type", "arguments": {"text": "hello", "submit": True, "clear_first": True}},
            },
        )
        self.assertFalse(r_type["result"]["isError"])
        self.assertIn(("clear",), self.fake.calls)
        self.assertIn(("type_keys", "hello\n"), self.fake.calls)

        r_shot = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "iphone_screenshot", "arguments": {"full_resolution": True}}},
        )
        self.assertFalse(r_shot["result"]["isError"])
        types = [c["type"] for c in r_shot["result"]["content"]]
        self.assertEqual(types, ["text", "image"])

    def test_stdio_module_entrypoint_smoke(self) -> None:
        req = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            + "\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "iphone_mcp"],
            cwd=ROOT,
            input=req,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=True,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["id"], 1)
        self.assertEqual(lines[1]["id"], 2)
        self.assertEqual(len(lines[1]["result"]["tools"]), 22)

    def test_wait_gesture_device_dev_alert_type_and_raw(self) -> None:
        r_wait = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "iphone_wait", "arguments": {"text": "Back", "timeout_seconds": 2}}},
        )
        self.assertFalse(r_wait["result"]["isError"])

        r_alert = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "iphone_alert", "arguments": {"action": "type", "text": "1234"}}},
        )
        self.assertFalse(r_alert["result"]["isError"])
        self.assertIn(("set_alert_text", "1234"), self.fake.calls)

        r_pinch = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "iphone_gesture", "arguments": {"action": "pinch", "scale": 2.0}}},
        )
        self.assertFalse(r_pinch["result"]["isError"])
        self.assertIn(("pinch", 2.0, 1.0, None), self.fake.calls)

        r_picker = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "iphone_gesture", "arguments": {"action": "picker_select", "order": "next", "value": "2026"}}},
        )
        self.assertFalse(r_picker["result"]["isError"])

        r_scroll = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "iphone_gesture", "arguments": {"action": "scroll_to", "text": "Back", "tap_when_found": True}}},
        )
        self.assertFalse(r_scroll["result"]["isError"])
        self.assertIn(("tap", 38.0, 84.0), self.fake.calls)

        r_dev_app = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "iphone_device", "arguments": {"action": "appearance", "mode": "dark"}}},
        )
        self.assertFalse(r_dev_app["result"]["isError"])
        self.assertIn(("set_appearance", "dark"), self.fake.calls)

        r_loc = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "iphone_device", "arguments": {"action": "set_simulated_location", "latitude": 37.7749, "longitude": -122.4194}}},
        )
        self.assertFalse(r_loc["result"]["isError"])
        self.assertIn(("set_simulated_location", 37.7749, -122.4194), self.fake.calls)

        r_auth = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": {"name": "iphone_dev", "arguments": {"action": "reset_app_auth", "resource": "location"}}},
        )
        self.assertFalse(r_auth["result"]["isError"])
        self.assertIn(("reset_app_auth", -0x40000002), self.fake.calls)

        r_raw = dispatch_rpc_message(
            self.server,
            {"jsonrpc": "2.0", "id": 18, "method": "tools/call", "params": {"name": "iphone_wda_raw", "arguments": {"method": "GET", "path": "/wda/pressableButtons", "needs_session": False}}},
        )
        self.assertFalse(r_raw["result"]["isError"])
        self.assertIn(("raw_request", "GET", "/wda/pressableButtons", None, False), self.fake.calls)


if __name__ == "__main__":
    unittest.main()
