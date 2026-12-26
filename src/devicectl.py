"""Wrapper seguro para comandos `xcrun devicectl` no macOS (sem dependencias externas)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional


class DeviceCtlError(RuntimeError):
    """Erro ao executar xcrun devicectl."""


def _run_devicectl_json(args: List[str], timeout: float = 25.0) -> Dict[str, Any]:
    fd, tmp_path = tempfile.mkstemp(prefix="iphone_mcp_", suffix=".json")
    os.close(fd)
    try:
        cmd = ["xcrun", "devicectl", *args, "--json-output", tmp_path]
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
            with open(tmp_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        else:
            data = {}
        if proc.returncode != 0:
            err = (
                (data.get("error") or {}).get("localizedDescription")
                or proc.stderr.strip()
                or proc.stdout.strip()
                or f"devicectl falhou com codigo {proc.returncode}"
            )
            raise DeviceCtlError(err)
        return data
    except subprocess.TimeoutExpired as exc:
        raise DeviceCtlError(f"Timeout ({timeout}s) executando xcrun devicectl {' '.join(args)}") from exc
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def list_devices(physical_only: bool = True) -> List[Dict[str, Any]]:
    """Lista dispositivos Apple visiveis via CoreDevice."""
    data = _run_devicectl_json(["list", "devices"], timeout=15.0)
    raw_devices = (data.get("result") or {}).get("devices") or []
    out: List[Dict[str, Any]] = []
    for dev in raw_devices:
        hw = dev.get("hardwareProperties") or {}
        if physical_only and hw.get("reality") != "physical":
            continue
        props = dev.get("deviceProperties") or {}
        conn = dev.get("connectionProperties") or {}
        out.append(
            {
                "name": props.get("name"),
                "udid": hw.get("udid"),
                "identifier": dev.get("identifier"),
                "model": hw.get("marketingName") or hw.get("productType"),
                "platform": hw.get("platform"),
                "os_version": props.get("osVersionNumber"),
                "reality": hw.get("reality"),
                "transport": conn.get("transportType"),
                "tunnel_state": conn.get("tunnelState"),
                "pairing_state": conn.get("pairingState"),
            }
        )
    return out


def list_apps(
    udid: str,
    query: Optional[str] = None,
    user_only: bool = True,
) -> List[Dict[str, Any]]:
    """Lista aplicativos instalados no dispositivo iOS via xcrun devicectl."""
    data = _run_devicectl_json(
        ["device", "info", "apps", "--include-removable-apps", "--include-default-apps", "--device", udid],
        timeout=25.0,
    )
    raw_apps = (data.get("result") or {}).get("apps") or []
    q = (query or "").strip().lower()
    out: List[Dict[str, Any]] = []
    for app in raw_apps:
        bundle_id = str(app.get("bundleIdentifier") or "")
        name = str(app.get("name") or "")
        is_hidden = bool(app.get("hidden"))
        is_internal = bool(app.get("internalApp") or app.get("internal"))
        is_removable = app.get("removable")
        if user_only:
            if is_hidden or is_internal:
                continue
            if bundle_id.startswith("com.apple.") and is_removable is False:
                continue
        if q and q not in bundle_id.lower() and q not in name.lower():
            continue
        out.append(
            {
                "name": name,
                "bundle_id": bundle_id,
                "version": app.get("version") or app.get("bundleVersion"),
                "removable": is_removable,
                "developer": bool(app.get("builtByDeveloper")),
            }
        )
    out.sort(key=lambda item: (item["name"].lower(), item["bundle_id"].lower()))
    return out


def resolve_bundle_id(udid: str, app_query: str) -> Optional[Dict[str, Any]]:
    """Resolve um nome amigavel (ex.: 'WhatsApp', 'Safari', 'Ajustes') para bundle_id."""
    q = app_query.strip().lower()
    if not q:
        return None
    apps = list_apps(udid, query=None, user_only=False)
    # 1. Exact bundle_id match
    for app in apps:
        if app["bundle_id"].lower() == q:
            return app
    # 2. Exact display name match
    for app in apps:
        if app["name"].lower() == q:
            return app
    # 3. Prefix match on display name
    for app in apps:
        if app["name"].lower().startswith(q):
            return app
    # 4. Substring match on display name or bundle_id
    for app in apps:
        if q in app["name"].lower() or q in app["bundle_id"].lower():
            return app
    return None


def uninstall_app(udid: str, bundle_id: str) -> Dict[str, Any]:
    """Desinstala um app do dispositivo pelo bundleIdentifier."""
    if not bundle_id or "." not in bundle_id:
        raise DeviceCtlError(f"bundle_id invalido: {bundle_id!r}")
    data = _run_devicectl_json(
        ["device", "uninstall", "app", "--device", udid, bundle_id],
        timeout=30.0,
    )
    return {"uninstalled": bundle_id, "result": data.get("result") or {}}


def install_app(udid: str, app_path: str) -> Dict[str, Any]:
    """Instala um bundle .app ou .ipa no dispositivo via xcrun devicectl."""
    expanded = os.path.abspath(os.path.expanduser(app_path))
    if not os.path.exists(expanded):
        raise DeviceCtlError(f"Arquivo/bundle nao encontrado: {expanded}")
    data = _run_devicectl_json(
        ["device", "install", "app", "--device", udid, expanded],
        timeout=120.0,
    )
    return {"installed": expanded, "result": data.get("result") or {}}


def copy_files(
    udid: str,
    direction: str,
    source: str,
    destination: str,
    domain_type: str = "appDataContainer",
    domain_identifier: Optional[str] = None,
) -> Dict[str, Any]:
    """Copia arquivos de ('from') ou para ('to') um dominio/container do iPhone via xcrun devicectl."""
    d = direction.strip().lower()
    if d not in ("from", "to"):
        raise DeviceCtlError(f"direction invalida: {direction!r} (use 'from' ou 'to')")
    valid_domains = {"temporary", "appDataContainer", "appGroupDataContainer", "systemCrashLogs"}
    if domain_type not in valid_domains:
        raise DeviceCtlError(f"domain_type invalido: {domain_type!r} (validos: {sorted(valid_domains)})")

    src = os.path.abspath(os.path.expanduser(source)) if d == "to" else source
    dst = os.path.abspath(os.path.expanduser(destination)) if d == "from" else destination
    if d == "from":
        parent = os.path.dirname(dst)
        if parent:
            os.makedirs(parent, exist_ok=True)

    args = [
        "device",
        "copy",
        d,
        "--device",
        udid,
        "--source",
        src,
        "--destination",
        dst,
        "--domain-type",
        domain_type,
    ]
    if domain_identifier:
        args.extend(["--domain-identifier", domain_identifier])

    data = _run_devicectl_json(args, timeout=60.0)
    return {
        "ok": True,
        "direction": d,
        "source": src,
        "destination": dst,
        "domain_type": domain_type,
        "domain_identifier": domain_identifier,
        "result": data.get("result") or {},
    }


def list_processes(udid: str, query: Optional[str] = None, limit: int = 80) -> List[Dict[str, Any]]:
    """Lista processos em execucao no dispositivo via xcrun devicectl."""
    args = ["device", "info", "processes", "--device", udid]
    if query and query.strip():
        args.extend(["--search", query.strip()])
    data = _run_devicectl_json(args, timeout=20.0)
    raw = (data.get("result") or {}).get("runningProcesses") or []
    out: List[Dict[str, Any]] = []
    for p in raw[: max(1, int(limit))]:
        out.append(
            {
                "pid": p.get("processIdentifier"),
                "executable": p.get("executable"),
            }
        )
    return out


def terminate_process(udid: str, pid: int, force_kill: bool = False) -> Dict[str, Any]:
    """Encerra um processo especifico no iPhone pelo PID."""
    args = ["device", "process", "terminate", "--device", udid, "--pid", str(int(pid))]
    if force_kill:
        args.append("--kill")
    data = _run_devicectl_json(args, timeout=20.0)
    return {"terminated_pid": int(pid), "force_kill": force_kill, "result": data.get("result") or {}}


def reboot_device(udid: str, style: str = "full") -> Dict[str, Any]:
    """Reinicia o dispositivo iOS ('full' ou 'userspace')."""
    if style not in ("full", "userspace"):
        raise DeviceCtlError(f"style invalido: {style!r} (use 'full' ou 'userspace')")
    data = _run_devicectl_json(["device", "reboot", "--device", udid, "--style", style], timeout=30.0)
    return {"reboot_requested": True, "style": style, "result": data.get("result") or {}}


def _pid_is_devicectl_record(pid: int) -> bool:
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
        return "devicectl" in cmd and "screen-record" in cmd
    except Exception:
        return False


def record_screen_fixed(
    udid: str,
    destination: str,
    duration_seconds: float,
    codec: str = "h264",
) -> Dict[str, Any]:
    """Grava a tela do iPhone por uma duracao fixa em .mp4 via xcrun devicectl."""
    dst = os.path.abspath(os.path.expanduser(destination))
    if not dst.lower().endswith(".mp4"):
        dst += ".mp4"
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    dur = max(1.0, min(300.0, float(duration_seconds)))
    if codec not in ("h264", "hevc"):
        raise DeviceCtlError(f"codec invalido: {codec!r} (use 'h264' ou 'hevc')")

    cmd = [
        "xcrun",
        "devicectl",
        "device",
        "capture",
        "screen-record",
        "--device",
        udid,
        "--destination",
        dst,
        "--codec",
        codec,
        "--duration",
        str(dur),
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=dur + 30.0,
        check=False,
    )
    if proc.returncode != 0 or not os.path.exists(dst):
        raise DeviceCtlError(proc.stderr.strip() or proc.stdout.strip() or f"Falha na gravacao (codigo {proc.returncode})")
    return {
        "ok": True,
        "path": dst,
        "duration_seconds": dur,
        "codec": codec,
        "bytes": os.path.getsize(dst),
    }


def start_screen_recording(udid: str, destination: str, codec: str = "h264", log_path: Optional[str] = None) -> Dict[str, Any]:
    """Inicia gravacao continua da tela em background; encerre com stop_screen_recording()."""
    dst = os.path.abspath(os.path.expanduser(destination))
    if not dst.lower().endswith(".mp4"):
        dst += ".mp4"
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if codec not in ("h264", "hevc"):
        raise DeviceCtlError(f"codec invalido: {codec!r} (use 'h264' ou 'hevc')")

    cmd = [
        "xcrun",
        "devicectl",
        "device",
        "capture",
        "screen-record",
        "--device",
        udid,
        "--destination",
        dst,
        "--codec",
        codec,
    ]
    out_file = open(log_path, "w", encoding="utf-8") if log_path else subprocess.DEVNULL
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=out_file,
            stderr=subprocess.STDOUT if log_path else subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        if log_path and hasattr(out_file, "close"):
            out_file.close()

    time.sleep(0.8)
    if proc.poll() is not None:
        detail = ""
        if log_path and os.path.exists(log_path):
            detail = open(log_path, "r", encoding="utf-8", errors="replace").read().strip()
        raise DeviceCtlError(f"devicectl screen-record falhou ao iniciar (codigo {proc.returncode}): {detail}")

    return {"recording": True, "pid": proc.pid, "path": dst, "codec": codec}


def stop_screen_recording(pid: int, destination: str) -> Dict[str, Any]:
    """Envia SIGINT para finalizar a gravacao e aguarda o .mp4 fechar corretamente."""
    if not _pid_is_devicectl_record(pid):
        exists = bool(destination and os.path.exists(destination))
        return {
            "stopped": False,
            "note": "Nenhuma gravacao ativa encontrada para o PID registrado.",
            "path": destination if exists else None,
            "bytes": os.path.getsize(destination) if exists else 0,
        }

    try:
        os.kill(pid, signal.SIGINT)
    except OSError as exc:
        raise DeviceCtlError(f"Nao foi possivel interromper gravacao PID {pid}: {exc}") from exc

    deadline = time.time() + 15.0
    while time.time() < deadline:
        if not _pid_is_devicectl_record(pid):
            break
        time.sleep(0.3)

    if _pid_is_devicectl_record(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    exists = bool(destination and os.path.exists(destination))
    return {
        "stopped": True,
        "pid": pid,
        "path": destination if exists else None,
        "bytes": os.path.getsize(destination) if exists else 0,
    }
