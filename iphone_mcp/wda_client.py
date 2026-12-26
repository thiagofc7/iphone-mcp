"""Direct HTTP client for WebDriverAgent (WDA) over native USB (usbmuxd) and Wi-Fi/LAN without Appium."""

from __future__ import annotations

import base64
import glob
import http.client
import json
import os
import plistlib
import re
import signal
import socket
import struct
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

DEFAULT_UDID = os.environ.get("IPHONE_UDID", "").strip()
DEFAULT_TEAM_ID = os.environ.get("IPHONE_TEAM_ID", "").strip()
DEFAULT_WDA_BUNDLE_ID = os.environ.get("IPHONE_WDA_BUNDLE_ID", "com.example.WebDriverAgentRunner").strip()
DEFAULT_WDA_PORT = int(os.environ.get("IPHONE_WDA_PORT", "8100"))
DEFAULT_WDA_URL = os.environ.get("IPHONE_WDA_URL", "").strip()
DEFAULT_WDA_PROJECT = os.environ.get("IPHONE_WDA_PROJECT", "").strip()

CACHE_DIR = os.path.expanduser("~/.cache/iphone-mcp")
STATE_PATH = os.path.join(CACHE_DIR, "state.json")
WDA_LOG_PATH = os.path.join(CACHE_DIR, "wda.log")
USBMUXD_SOCKET = "/var/run/usbmuxd"

SERVER_URL_RE = re.compile(r"ServerURLHere->(https?://[^\s<]+)<-ServerURLHere")


class WDAError(RuntimeError):
    """Raised on WebDriverAgent transport or execution errors."""

    def __init__(self, message: str, status_code: Optional[int] = None, wda_error: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.wda_error = wda_error


@dataclass
class TransportTarget:
    kind: str  # "usbmuxd" | "http"
    label: str
    device_id: Optional[int] = None
    host: str = "127.0.0.1"
    port: int = 8100


def _norm_udid(udid: str) -> str:
    return (udid or "").replace("-", "").strip().lower()


def _format_udid_if_needed(serial: str) -> str:
    """Format a 24-hex USB serial from usbmuxd into standard Apple UDID format (XXXXXXXX-XXXXXXXXXXXXXXXX)."""
    s = (serial or "").strip()
    if len(s) == 24 and "-" not in s and all(c in "0123456789abcdefABCDEF" for c in s):
        return f"{s[:8]}-{s[8:]}"
    return s


def _ensure_cache_dir() -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)


def _load_state() -> Dict[str, Any]:
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(updates: Dict[str, Any]) -> Dict[str, Any]:
    _ensure_cache_dir()
    state = _load_state()
    state.update(updates)
    tmp = f"{STATE_PATH}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)
    return state


def _pid_is_wda_xcodebuild(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=3.0,
            check=False,
        )
        cmd = proc.stdout.strip()
        return "xcodebuild" in cmd and "WebDriverAgent" in cmd
    except Exception:
        return False


def _usbmux_exchange(payload: Dict[str, Any], timeout: float = 3.0) -> Tuple[socket.socket, Dict[str, Any]]:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(USBMUXD_SOCKET)
    body = plistlib.dumps(payload)
    header = struct.pack("<IIII", 16 + len(body), 1, 8, 1)
    sock.sendall(header + body)

    resp_hdr = b""
    while len(resp_hdr) < 16:
        chunk = sock.recv(16 - len(resp_hdr))
        if not chunk:
            sock.close()
            raise ConnectionError("usbmuxd closed the connection while reading header")
        resp_hdr += chunk
    length, _, _, _ = struct.unpack("<IIII", resp_hdr)
    remaining = length - 16
    data = b""
    while len(data) < remaining:
        chunk = sock.recv(remaining - len(data))
        if not chunk:
            sock.close()
            raise ConnectionError("usbmuxd closed the connection while reading payload")
        data += chunk
    return sock, plistlib.loads(data)


def usbmux_list_devices() -> List[Dict[str, Any]]:
    """List USB-connected iOS devices via macOS's native `/var/run/usbmuxd` socket."""
    if not os.path.exists(USBMUXD_SOCKET):
        return []
    try:
        sock, res = _usbmux_exchange(
            {
                "MessageType": "ListDevices",
                "ClientVersionString": "iphone-mcp",
                "ProgName": "iphone-mcp",
            },
            timeout=3.0,
        )
        sock.close()
    except Exception:
        return []

    out: List[Dict[str, Any]] = []
    for item in res.get("DeviceList") or []:
        props = item.get("Properties") or {}
        out.append(
            {
                "device_id": props.get("DeviceID", item.get("DeviceID")),
                "connection_type": props.get("ConnectionType"),
                "serial": props.get("SerialNumber") or props.get("USBSerialNumber") or "",
                "product_id": props.get("ProductID"),
            }
        )
    return out


class UsbmuxHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection tunneling directly to an iPhone TCP port through `/var/run/usbmuxd`."""

    def __init__(self, device_id: int, wda_port: int = 8100, timeout: float = 15.0):
        super().__init__("127.0.0.1", wda_port, timeout=timeout)
        self._device_id = device_id
        self._wda_port = wda_port

    def connect(self) -> None:
        sock, res = _usbmux_exchange(
            {
                "MessageType": "Connect",
                "DeviceID": self._device_id,
                "PortNumber": socket.htons(self._wda_port),
                "ClientVersionString": "iphone-mcp",
                "ProgName": "iphone-mcp",
            },
            timeout=self.timeout or 10.0,
        )
        if res.get("Number") != 0:
            sock.close()
            raise ConnectionRefusedError(
                f"usbmuxd refused connection to port {self._wda_port} (code={res.get('Number')})"
            )
        sock.settimeout(self.timeout)
        self.sock = sock


def find_latest_xctestrun() -> Optional[str]:
    """Find the most recent WebDriverAgent `.xctestrun` artifact in Xcode DerivedData."""
    patterns = [
        os.path.expanduser(
            "~/Library/Developer/Xcode/DerivedData/WebDriverAgent-*/Build/Products/WebDriverAgentRunner_iphoneos*-arm64.xctestrun"
        ),
        os.path.expanduser(
            "~/Library/Developer/Xcode/DerivedData/WebDriverAgent-*/Build/Products/WebDriverAgentRunner_*.xctestrun"
        ),
    ]
    candidates: List[str] = []
    for pat in patterns:
        candidates.extend(glob.glob(pat))
    candidates = [p for p in dict.fromkeys(candidates) if os.path.isfile(p)]
    if not candidates:
        return None
    candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return candidates[0]


def find_wda_xcodeproj() -> Optional[str]:
    """Locate `WebDriverAgent.xcodeproj` for automatic rebuilding if DerivedData was cleared."""
    repo_root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    candidates = [
        DEFAULT_WDA_PROJECT,
        os.path.join(repo_root, "vendor", "WebDriverAgent", "WebDriverAgent.xcodeproj"),
        os.path.expanduser("~/WebDriverAgent/WebDriverAgent.xcodeproj"),
    ]
    for path in candidates:
        if path and os.path.isdir(path):
            return path
    return None


def _parse_server_url_from_log(log_path: str) -> Optional[str]:
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        matches = SERVER_URL_RE.findall(text)
        return matches[-1] if matches else None
    except OSError:
        return None


def _tail_file(path: str, lines: int = 25) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read().splitlines()
        return "\n".join(content[-lines:])
    except OSError:
        return ""


class WDAClient:
    """High-level WebDriverAgent client with zero external dependencies and no Appium server."""

    def __init__(
        self,
        udid: str = DEFAULT_UDID,
        port: int = DEFAULT_WDA_PORT,
        team_id: str = DEFAULT_TEAM_ID,
        wda_bundle_id: str = DEFAULT_WDA_BUNDLE_ID,
        explicit_url: str = DEFAULT_WDA_URL,
    ) -> None:
        self.udid = udid.strip()
        self.port = port
        self.team_id = team_id.strip()
        self.wda_bundle_id = wda_bundle_id.strip()
        self.explicit_url = explicit_url.strip()
        self.target: Optional[TransportTarget] = None
        self.session_id: Optional[str] = None
        self._last_status: Optional[Dict[str, Any]] = None
        self._last_ok_at: float = 0.0
        self._cached_window_size: Optional[Tuple[int, int]] = None
        self._cached_window_at: float = 0.0

    def resolve_udid(self) -> str:
        """Return configured UDID or auto-detect a single USB-connected iPhone via usbmuxd."""
        if self.udid:
            return self.udid
        usb_devs = [d for d in usbmux_list_devices() if d.get("connection_type") == "USB" and d.get("serial")]
        if len(usb_devs) == 1:
            detected = _format_udid_if_needed(str(usb_devs[0]["serial"]))
            self.udid = detected
            return detected
        state_udid = str(_load_state().get("udid") or "").strip()
        if state_udid:
            self.udid = state_udid
            return state_udid
        if len(usb_devs) > 1:
            serials = ", ".join(_format_udid_if_needed(str(d["serial"])) for d in usb_devs)
            raise WDAError(
                f"Multiple USB iPhones detected ({serials}). Set IPHONE_UDID to choose a target device."
            )
        raise WDAError(
            "IPHONE_UDID is not set and no single USB iPhone was auto-detected. "
            "Connect your iPhone over USB or export IPHONE_UDID=<device-udid>."
        )

    def _raw_http(
        self,
        target: TransportTarget,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: float = 20.0,
    ) -> Tuple[int, Dict[str, Any]]:
        if target.kind == "usbmuxd":
            assert target.device_id is not None
            conn: http.client.HTTPConnection = UsbmuxHTTPConnection(
                target.device_id, target.port, timeout=timeout
            )
        else:
            conn = http.client.HTTPConnection(target.host, target.port, timeout=timeout)

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"

        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            status_code = resp.status
        finally:
            conn.close()

        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        if status_code < 400:
            self._last_ok_at = time.monotonic()
        return status_code, parsed

    def _candidate_targets(self, extra_url: Optional[str] = None) -> List[TransportTarget]:
        targets: List[TransportTarget] = []
        seen = set()

        def add_http(url: str, label_prefix: str) -> None:
            u = urlparse(url if "://" in url else f"http://{url}")
            host = u.hostname or "127.0.0.1"
            port = u.port or self.port
            key = ("http", host, port)
            if key not in seen:
                seen.add(key)
                targets.append(
                    TransportTarget(kind="http", label=f"{label_prefix} (http://{host}:{port})", host=host, port=port)
                )

        if extra_url:
            add_http(extra_url, "discovered")
        if self.explicit_url:
            add_http(self.explicit_url, "env")

        # 1. Direct USB over /var/run/usbmuxd (lowest latency, immune to Wi-Fi IP changes)
        usb_devs = [d for d in usbmux_list_devices() if d.get("connection_type") == "USB"]
        wanted = _norm_udid(self.udid)
        if wanted:
            usb_devs.sort(key=lambda d: (0 if _norm_udid(str(d.get("serial") or "")) == wanted else 1))
        for dev in usb_devs:
            dev_id = dev.get("device_id")
            if isinstance(dev_id, int):
                key = ("usbmuxd", dev_id, self.port)
                if key not in seen:
                    seen.add(key)
                    targets.append(
                        TransportTarget(
                            kind="usbmuxd",
                            label=f"USB usbmuxd (device_id={dev_id}, port={self.port})",
                            device_id=dev_id,
                            port=self.port,
                        )
                    )

        # 2. Last known Wi-Fi IP reported by WDA
        state = _load_state()
        last_ip = state.get("last_ip")
        if isinstance(last_ip, str) and last_ip.strip():
            add_http(f"http://{last_ip.strip()}:{self.port}", "wifi-cache")

        # 3. Localhost (if an external forward/tunnel is listening on port 8100)
        add_http(f"http://127.0.0.1:{self.port}", "localhost")
        return targets

    def probe(self, extra_url: Optional[str] = None, timeout: float = 2.5) -> Optional[Dict[str, Any]]:
        """Probe USB, cached Wi-Fi IP, and localhost for a running WebDriverAgent."""
        for candidate in self._candidate_targets(extra_url=extra_url):
            try:
                code, data = self._raw_http(candidate, "GET", "/status", timeout=timeout)
            except Exception:
                continue
            val = data.get("value") if isinstance(data, dict) else None
            if code == 200 and isinstance(val, dict) and val.get("ready") is True:
                self.target = candidate
                self._last_status = data
                sid = data.get("sessionId")
                if isinstance(sid, str) and sid:
                    self.session_id = sid
                ios_ip = (val.get("ios") or {}).get("ip")
                if isinstance(ios_ip, str) and ios_ip:
                    _save_state({"last_ip": ios_ip, "last_transport": candidate.label})
                return data
        return None

    def start_wda(self, timeout_seconds: float = 40.0, allow_build: bool = True) -> Dict[str, Any]:
        """Start `WebDriverAgentRunner` on the iPhone via `xcodebuild` (no Appium server needed)."""
        existing = self.probe()
        if existing:
            return {"already_running": True, "transport": self.target.label if self.target else None, "status": existing}

        _ensure_cache_dir()
        state = _load_state()
        prev_pid = int(state.get("runner_pid") or 0)
        reused_runner = _pid_is_wda_xcodebuild(prev_pid)

        proc: Optional[subprocess.Popen] = None
        mode = "reuse-existing-runner"

        if not reused_runner:
            udid = self.resolve_udid()
            xctestrun = find_latest_xctestrun()
            if xctestrun:
                mode = "test-without-building"
                cmd = [
                    "xcodebuild",
                    "test-without-building",
                    "-xctestrun",
                    xctestrun,
                    "-destination",
                    f"id={udid}",
                ]
            elif allow_build:
                proj = find_wda_xcodeproj()
                if not proj:
                    raise WDAError(
                        "Neither a cached .xctestrun in DerivedData nor WebDriverAgent.xcodeproj was found. "
                        "Run ./scripts/setup-wda.sh or set IPHONE_WDA_PROJECT."
                    )
                mode = "build-for-testing+run"
                timeout_seconds = max(timeout_seconds, 120.0)
                cmd = [
                    "xcodebuild",
                    "build-for-testing",
                    "test-without-building",
                    "-project",
                    proj,
                    "-scheme",
                    "WebDriverAgentRunner",
                    "-destination",
                    f"id={udid}",
                    "-allowProvisioningUpdates",
                    *([f"DEVELOPMENT_TEAM={self.team_id}"] if self.team_id else []),
                    "CODE_SIGN_IDENTITY=Apple Development",
                    f"PRODUCT_BUNDLE_IDENTIFIER={self.wda_bundle_id}",
                    "GCC_TREAT_WARNINGS_AS_ERRORS=0",
                    "COMPILER_INDEX_STORE_ENABLE=NO",
                ]
            else:
                raise WDAError(
                    "WebDriverAgent is not running and no .xctestrun was found in DerivedData (allow_build=false)."
                )

            log_fh = open(WDA_LOG_PATH, "w", encoding="utf-8")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
            finally:
                log_fh.close()

            _save_state(
                {
                    "runner_pid": proc.pid,
                    "runner_started_at": int(time.time()),
                    "runner_mode": mode,
                    "udid": udid,
                }
            )

        deadline = time.time() + max(5.0, float(timeout_seconds))
        locked_seen_at: Optional[float] = None
        while time.time() < deadline:
            discovered_url = _parse_server_url_from_log(WDA_LOG_PATH)
            st = self.probe(extra_url=discovered_url, timeout=2.0)
            if st:
                return {
                    "already_running": False,
                    "mode": mode,
                    "runner_pid": proc.pid if proc else prev_pid,
                    "transport": self.target.label if self.target else None,
                    "status": st,
                }
            tail_check = _tail_file(WDA_LOG_PATH, 12)
            if "because the device is locked" in tail_check or "Unlock " in tail_check:
                if locked_seen_at is None:
                    locked_seen_at = time.time()
                elif time.time() - locked_seen_at >= 3.0:
                    self.stop_managed_wda(delete_session=False)
                    raise WDAError(
                        "iPhone is locked: unlock the device screen and retry so Xcode can start WebDriverAgentRunner."
                    )
            if proc is not None and proc.poll() is not None:
                tail = _tail_file(WDA_LOG_PATH, 30)
                raise WDAError(
                    f"xcodebuild exited prematurely (code {proc.returncode}). "
                    f"Verify the iPhone is unlocked and trusted.\nRecent log output:\n{tail}"
                )
            time.sleep(0.8)

        tail = _tail_file(WDA_LOG_PATH, 25)
        raise WDAError(
            f"Timed out ({timeout_seconds:.0f}s) waiting for WebDriverAgent to become ready.\n"
            f"Recent lines from {WDA_LOG_PATH}:\n{tail}"
        )

    def stop_managed_wda(self, delete_session: bool = True) -> Dict[str, Any]:
        """Stop the `xcodebuild` runner spawned by iphone-mcp (never kills external processes)."""
        deleted_session = False
        if delete_session and self.session_id and self.target:
            try:
                self._raw_http(self.target, "DELETE", f"/session/{self.session_id}", timeout=5.0)
                deleted_session = True
            except Exception:
                pass
            self.session_id = None

        state = _load_state()
        pid = int(state.get("runner_pid") or 0)
        stopped_pid = None
        if _pid_is_wda_xcodebuild(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except OSError:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            stopped_pid = pid
            _save_state({"runner_pid": 0})
            self.target = None

        return {
            "deleted_session": deleted_session,
            "stopped_runner_pid": stopped_pid,
            "note": (
                "Stopped iphone-mcp managed xcodebuild runner."
                if stopped_pid
                else "No managed xcodebuild runner was active."
            ),
        }

    def ensure_connected(
        self,
        auto_start: bool = True,
        allow_build: bool = True,
        force_probe: bool = False,
    ) -> Dict[str, Any]:
        """Ensure an active WDA transport and return `/status` (cached with 15s TTL to minimize round-trips)."""
        if (
            not force_probe
            and self.target is not None
            and self._last_status is not None
            and (time.monotonic() - self._last_ok_at) < 15.0
        ):
            return self._last_status

        if self.target is not None:
            try:
                code, data = self._raw_http(self.target, "GET", "/status", timeout=3.0)
                val = data.get("value") if isinstance(data, dict) else None
                if code == 200 and isinstance(val, dict) and val.get("ready") is True:
                    self._last_status = data
                    sid = data.get("sessionId")
                    if isinstance(sid, str) and sid:
                        self.session_id = sid
                    return data
            except Exception:
                self.target = None

        st = self.probe()
        if st:
            return st
        if not auto_start:
            raise WDAError(
                "WebDriverAgent is not running on the iPhone. Call iphone_connect to start it automatically."
            )
        started = self.start_wda(allow_build=allow_build)
        return started["status"]

    def ensure_session(self, auto_start: bool = True) -> str:
        """Ensure a valid WDA sessionId (reuses active sessions without relaunching the foreground app)."""
        if (
            self.session_id
            and self.target is not None
            and (time.monotonic() - self._last_ok_at) < 15.0
        ):
            return self.session_id

        st = self.ensure_connected(auto_start=auto_start)
        sid = st.get("sessionId") or self.session_id
        if isinstance(sid, str) and sid:
            self.session_id = sid
            return sid

        assert self.target is not None
        code, data = self._raw_http(
            self.target,
            "POST",
            "/session",
            payload={"capabilities": {"alwaysMatch": {}}},
            timeout=20.0,
        )
        sid = data.get("sessionId") or (data.get("value") or {}).get("sessionId")
        if code >= 400 or not sid:
            raise WDAError(f"Failed to create WDA session (HTTP {code}): {data}", status_code=code)
        self.session_id = str(sid)
        return self.session_id

    def request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        needs_session: bool = True,
        timeout: float = 25.0,
        auto_start: bool = True,
    ) -> Any:
        """Execute a WDA HTTP call with automatic transport reconnect and session recovery."""
        if needs_session:
            sid = self.ensure_session(auto_start=auto_start)
            full_path = f"/session/{sid}{path}"
        else:
            self.ensure_connected(auto_start=auto_start)
            full_path = path

        assert self.target is not None
        try:
            code, data = self._raw_http(self.target, method, full_path, payload=payload, timeout=timeout)
        except Exception:
            self.target = None
            if needs_session:
                sid = self.ensure_session(auto_start=auto_start)
                full_path = f"/session/{sid}{path}"
            else:
                self.ensure_connected(auto_start=auto_start)
            assert self.target is not None
            code, data = self._raw_http(self.target, method, full_path, payload=payload, timeout=timeout)

        val = data.get("value") if isinstance(data, dict) else None
        err_kind = val.get("error") if isinstance(val, dict) else None
        if needs_session and (code == 404 or err_kind == "invalid session id"):
            self.session_id = None
            assert self.target is not None
            c2, d2 = self._raw_http(
                self.target,
                "POST",
                "/session",
                payload={"capabilities": {"alwaysMatch": {}}},
                timeout=20.0,
            )
            new_sid = d2.get("sessionId") or (d2.get("value") or {}).get("sessionId")
            if c2 >= 400 or not new_sid:
                raise WDAError(f"Failed to recreate WDA session (HTTP {c2}): {d2}", status_code=c2)
            self.session_id = str(new_sid)
            code, data = self._raw_http(
                self.target, method, f"/session/{self.session_id}{path}", payload=payload, timeout=timeout
            )
            val = data.get("value") if isinstance(data, dict) else None
            err_kind = val.get("error") if isinstance(val, dict) else None

        if code >= 400 or err_kind:
            msg = (
                val.get("message")
                if isinstance(val, dict) and val.get("message")
                else f"WDA HTTP {code} error on {method} {path}: {data}"
            )
            raise WDAError(str(msg), status_code=code, wda_error=str(err_kind) if err_kind else None)
        return val

    # --- High-level operations ---

    def active_app_info(self) -> Dict[str, Any]:
        return self.request("GET", "/wda/activeAppInfo", needs_session=False) or {}

    def screen_info(self) -> Dict[str, Any]:
        return self.request("GET", "/wda/screen", needs_session=False) or {}

    def window_size(self, use_cache: bool = True) -> Tuple[int, int]:
        if use_cache and self._cached_window_size and (time.monotonic() - self._cached_window_at) < 30.0:
            return self._cached_window_size
        info = self.screen_info()
        scr = info.get("screenSize") or {}
        w, h = int(scr.get("width") or 0), int(scr.get("height") or 0)
        if w and h:
            self._cached_window_size = (w, h)
            self._cached_window_at = time.monotonic()
            return w, h
        win = self.request("GET", "/window/size", needs_session=True) or {}
        res = (int(win.get("width") or 402), int(win.get("height") or 874))
        self._cached_window_size = res
        self._cached_window_at = time.monotonic()
        return res

    def is_locked(self) -> bool:
        return bool(self.request("GET", "/wda/locked", needs_session=False))

    def battery_info(self) -> Dict[str, Any]:
        return self.request("GET", "/wda/batteryInfo", needs_session=True) or {}

    def page_source(self) -> str:
        val = self.request("GET", "/source?format=xml", needs_session=False, timeout=25.0)
        if not isinstance(val, str):
            raise WDAError(f"Unexpected /source response type: {type(val).__name__}")
        return val

    def screenshot_png_bytes(self) -> bytes:
        b64 = self.request("GET", "/screenshot", needs_session=False, timeout=20.0)
        if not isinstance(b64, str):
            raise WDAError("WDA did not return a base64-encoded screenshot")
        return base64.b64decode(b64)

    def tap(self, x: float, y: float) -> None:
        self.request("POST", "/wda/tap", {"x": float(x), "y": float(y)}, needs_session=True)

    def double_tap(self, x: float, y: float) -> None:
        self.request("POST", "/wda/doubleTap", {"x": float(x), "y": float(y)}, needs_session=True)

    def touch_and_hold(self, x: float, y: float, duration: float = 1.0) -> None:
        self.request(
            "POST",
            "/wda/touchAndHold",
            {"x": float(x), "y": float(y), "duration": max(0.2, float(duration))},
            needs_session=True,
        )

    def drag(self, from_x: float, from_y: float, to_x: float, to_y: float, duration: float = 0.35) -> None:
        self.request(
            "POST",
            "/wda/dragfromtoforduration",
            {
                "fromX": float(from_x),
                "fromY": float(from_y),
                "toX": float(to_x),
                "toY": float(to_y),
                "duration": max(0.05, float(duration)),
            },
            needs_session=True,
        )

    def type_keys(self, text: str, frequency: Optional[int] = None) -> None:
        payload: Dict[str, Any] = {"value": list(text)}
        if frequency is not None:
            payload["frequency"] = int(frequency)
        self.request("POST", "/wda/keys", payload, needs_session=True, timeout=30.0)

    def clear_active_element(self) -> bool:
        try:
            active = self.request("GET", "/element/active", needs_session=True, timeout=8.0) or {}
            elem_id = active.get("ELEMENT") or active.get("element-6066-11e4-a52e-4f735466cecf")
            if elem_id:
                self.request("POST", f"/element/{elem_id}/clear", {}, needs_session=True, timeout=10.0)
                return True
        except WDAError:
            pass
        return False

    def dismiss_keyboard(self) -> None:
        self.request("POST", "/wda/keyboard/dismiss", {}, needs_session=True)

    def homescreen(self) -> None:
        self.request("POST", "/wda/homescreen", {}, needs_session=False)

    def press_button(self, name: str, duration: Optional[float] = None) -> None:
        payload: Dict[str, Any] = {"name": name}
        if duration is not None:
            payload["duration"] = float(duration)
        self.request("POST", "/wda/pressButton", payload, needs_session=True)

    def lock(self) -> None:
        self.request("POST", "/wda/lock", {}, needs_session=False)

    def unlock(self) -> None:
        self.request("POST", "/wda/unlock", {}, needs_session=False)

    def activate_app(self, bundle_id: str) -> None:
        self.request("POST", "/wda/apps/activate", {"bundleId": bundle_id}, needs_session=True)

    def launch_app(self, bundle_id: str) -> None:
        self.request("POST", "/wda/apps/launch", {"bundleId": bundle_id}, needs_session=True)

    def terminate_app(self, bundle_id: str) -> bool:
        return bool(self.request("POST", "/wda/apps/terminate", {"bundleId": bundle_id}, needs_session=True))

    def open_url(self, url: str, bundle_id: Optional[str] = None) -> None:
        payload: Dict[str, Any] = {"url": url}
        if bundle_id:
            payload["bundleId"] = bundle_id
        self.request("POST", "/url", payload, needs_session=True)

    def get_alert_text(self) -> Optional[str]:
        try:
            val = self.request("GET", "/alert/text", needs_session=False, timeout=8.0)
            return str(val) if val is not None else None
        except WDAError:
            return None

    def get_alert_buttons(self) -> List[str]:
        try:
            val = self.request("GET", "/wda/alert/buttons", needs_session=True, timeout=8.0)
            return list(val) if isinstance(val, list) else []
        except WDAError:
            return []

    def accept_alert(self, name: Optional[str] = None) -> None:
        payload: Dict[str, Any] = {}
        if name:
            payload["name"] = name
        self.request("POST", "/alert/accept", payload, needs_session=True)

    def dismiss_alert(self, name: Optional[str] = None) -> None:
        payload: Dict[str, Any] = {}
        if name:
            payload["name"] = name
        self.request("POST", "/alert/dismiss", payload, needs_session=True)

    def get_pasteboard(self) -> str:
        b64 = self.request("POST", "/wda/getPasteboard", {"contentType": "plaintext"}, needs_session=False)
        if not isinstance(b64, str) or not b64:
            return ""
        return base64.b64decode(b64).decode("utf-8", errors="replace")

    def set_pasteboard(self, text: str) -> None:
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        self.request(
            "POST",
            "/wda/setPasteboard",
            {"contentType": "plaintext", "content": b64},
            needs_session=False,
        )

    def set_alert_text(self, text: str) -> None:
        self.request("POST", "/alert/text", {"value": text}, needs_session=True)

    # --- Native WDA element locators ---

    def find_element(self, using: str, value: str) -> str:
        res = self.request("POST", "/element", {"using": using, "value": value}, needs_session=True)
        if isinstance(res, dict):
            elem_id = res.get("ELEMENT") or res.get("element-6066-11e4-a52e-4f735466cecf")
            if elem_id:
                return str(elem_id)
        raise WDAError(f"Element not found ({using}={value!r})")

    def find_elements(self, using: str, value: str) -> List[str]:
        res = self.request("POST", "/elements", {"using": using, "value": value}, needs_session=True)
        ids: List[str] = []
        if isinstance(res, list):
            for item in res:
                if isinstance(item, dict):
                    eid = item.get("ELEMENT") or item.get("element-6066-11e4-a52e-4f735466cecf")
                    if eid:
                        ids.append(str(eid))
        return ids

    def element_screenshot_png_bytes(self, element_id: str) -> bytes:
        b64 = self.request("GET", f"/element/{element_id}/screenshot", needs_session=True)
        if not isinstance(b64, str):
            raise WDAError("WDA did not return a base64-encoded element screenshot")
        return base64.b64decode(b64)

    # --- Advanced gestures ---

    def pinch(self, scale: float, velocity: float = 1.0, element_id: Optional[str] = None) -> None:
        path = f"/wda/element/{element_id}/pinch" if element_id else "/wda/pinch"
        self.request("POST", path, {"scale": float(scale), "velocity": float(velocity)}, needs_session=True)

    def rotate(self, rotation: float, velocity: float = 1.0, element_id: Optional[str] = None) -> None:
        path = f"/wda/element/{element_id}/rotate" if element_id else "/wda/rotate"
        self.request("POST", path, {"rotation": float(rotation), "velocity": float(velocity)}, needs_session=True)

    def two_finger_tap(self, element_id: Optional[str] = None) -> None:
        path = f"/wda/element/{element_id}/twoFingerTap" if element_id else "/wda/twoFingerTap"
        self.request("POST", path, {}, needs_session=True)

    def scroll_to_element(self, element_id: str) -> None:
        self.request("POST", f"/wda/element/{element_id}/scrollTo", {}, needs_session=True, timeout=30.0)

    def select_picker_wheel(
        self,
        element_id: str,
        *,
        order: str = "next",
        offset: float = 0.1,
        value: Optional[str] = None,
        max_attempts: Optional[int] = None,
    ) -> None:
        payload: Dict[str, Any] = {"order": order.lower(), "offset": float(offset)}
        if value is not None:
            payload["value"] = str(value)
        if max_attempts is not None:
            payload["maxAttempts"] = int(max_attempts)
        self.request("POST", f"/wda/pickerwheel/{element_id}/select", payload, needs_session=True, timeout=30.0)

    def perform_w3c_actions(self, actions: List[Dict[str, Any]]) -> None:
        self.request("POST", "/actions", {"actions": actions}, needs_session=True, timeout=30.0)

    # --- Device controls, orientation, appearance, Siri, GPS, accessibility, settings ---

    def get_orientation(self) -> str:
        return str(self.request("GET", "/orientation", needs_session=True) or "")

    def set_orientation(self, orientation: str) -> None:
        self.request("POST", "/orientation", {"orientation": orientation}, needs_session=True)
        self._cached_window_size = None

    def set_appearance(self, name: str) -> None:
        norm = name.strip().lower()
        if norm not in ("light", "dark"):
            raise WDAError("appearance must be 'light' or 'dark'")
        self.request("POST", "/wda/device/appearance", {"name": norm}, needs_session=False)

    def activate_siri(self, text: str) -> None:
        self.request("POST", "/wda/siri/activate", {"text": text}, needs_session=True, timeout=25.0)

    def get_location(self) -> Dict[str, Any]:
        return self.request("GET", "/wda/device/location", needs_session=False) or {}

    def get_simulated_location(self) -> Dict[str, Any]:
        return self.request("GET", "/wda/simulatedLocation", needs_session=False) or {}

    def set_simulated_location(self, latitude: float, longitude: float) -> None:
        self.request(
            "POST",
            "/wda/simulatedLocation",
            {"latitude": float(latitude), "longitude": float(longitude)},
            needs_session=False,
        )

    def clear_simulated_location(self) -> None:
        self.request("DELETE", "/wda/simulatedLocation", needs_session=False)

    def perform_accessibility_audit(self, audit_types: Optional[List[str]] = None) -> List[Any]:
        payload: Dict[str, Any] = {}
        if audit_types:
            payload["auditTypes"] = list(audit_types)
        res = self.request("POST", "/wda/performAccessibilityAudit", payload, needs_session=True, timeout=30.0)
        return res if isinstance(res, list) else []

    def reset_app_auth(self, resource: int) -> None:
        self.request("POST", "/wda/resetAppAuth", {"resource": int(resource)}, needs_session=True)

    def get_settings(self) -> Dict[str, Any]:
        return self.request("GET", "/appium/settings", needs_session=True) or {}

    def set_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        return self.request("POST", "/appium/settings", {"settings": settings}, needs_session=True) or {}

    def raw_request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        needs_session: bool = True,
        timeout: float = 25.0,
    ) -> Any:
        norm_method = method.strip().upper()
        if norm_method not in ("GET", "POST", "DELETE", "OPTIONS"):
            raise WDAError(f"Invalid HTTP method: {method!r}")
        norm_path = path if path.startswith("/") else f"/{path}"
        return self.request(norm_method, norm_path, payload=payload, needs_session=needs_session, timeout=timeout)
