#!/usr/bin/env python3
"""
iphone-mcp — Servidor MCP nativo (zero dependencias externas) para controle direto do iPhone
via WebDriverAgent (USB usbmuxd + Wi-Fi LAN) e xcrun devicectl, sem depender do servidor Appium.
"""

from __future__ import annotations

import os
import sys

# Garante resolucao do pacote mesmo quando chamado via symlink (~/.local/bin/iphone-mcp)
ROOT_DIR = os.path.dirname(os.path.realpath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from src.server import run_stdio_server  # noqa: E402


def main() -> None:
    run_stdio_server()


if __name__ == "__main__":
    main()
