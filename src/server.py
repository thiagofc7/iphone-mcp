"""Servidor MCP (stdio JSON-RPC 2.0) para controle direto de iPhone fisico via WDA + devicectl."""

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
            "Inspeciona o estado do iPhone conectado (USB/CoreDevice), se o WebDriverAgent (WDA) esta ativo, "
            "app em primeiro plano, tamanho da tela, bloqueio e bateria. Nao inicia o WDA salvo se auto_start=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "auto_start": {
                    "type": "boolean",
                    "description": "Se true, inicia o WDA automaticamente caso nao esteja rodando (padrao: false).",
                }
            },
        },
    },
    {
        "name": "iphone_connect",
        "description": (
            "Conecta ao WebDriverAgent (USB usbmuxd ou Wi-Fi LAN) e, se o WDA ainda nao estiver rodando, "
            "inicia automaticamente via xcodebuild (sem precisar do servidor Appium)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_seconds": {
                    "type": "number",
                    "description": "Tempo maximo de espera pelo WDA em segundos (padrao: 40).",
                },
                "allow_build": {
                    "type": "boolean",
                    "description": "Permite recompilar o WDA se o DerivedData foi limpo (padrao: true).",
                },
            },
        },
    },
    {
        "name": "iphone_disconnect",
        "description": (
            "Encerra o processo xcodebuild do WDA iniciado por este MCP (nunca mata processos externos) "
            "e opcionalmente remove a sessao ativa."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "delete_session": {
                    "type": "boolean",
                    "description": "Remove a sessao WDA antes de encerrar (padrao: true).",
                }
            },
        },
    },
    {
        "name": "iphone_ui_tree",
        "description": (
            "Le a arvore de interface (acessibilidade/UI) da tela atual do iPhone com coordenadas de toque (cx, cy). "
            "Prefira esta ferramenta em vez de screenshots repetidos por ser muito mais rapida e economica em tokens."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Filtra elementos cujo label, name, value ou tipo contenham este texto.",
                },
                "types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Filtra por tipos XCUI (ex.: ['Button', 'StaticText', 'TextField']).",
                },
                "include_hidden": {
                    "type": "boolean",
                    "description": "Inclui elementos fora da tela ou com visible=false (padrao: false).",
                },
                "include_all": {
                    "type": "boolean",
                    "description": "Inclui containers/nos vazios sem texto (padrao: false).",
                },
                "max_elements": {
                    "type": "integer",
                    "description": "Limite maximo de elementos retornados (padrao: 120).",
                },
                "format": {
                    "type": "string",
                    "enum": ["compact", "json", "xml"],
                    "description": "Formato de retorno: compact (padrao), json ou xml bruto.",
                },
            },
        },
    },
    {
        "name": "iphone_screenshot",
        "description": (
            "Captura um print da tela atual do iPhone e devolve a imagem diretamente (JPEG redimensionado por padrao "
            "para leitura rapida, ou PNG em resolucao total se full_resolution=true)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_dimension": {
                    "type": "integer",
                    "description": "Maior dimensao em pixels ao compactar em JPEG (padrao: 800). Ignorado se full_resolution=true.",
                },
                "full_resolution": {
                    "type": "boolean",
                    "description": "Retorna PNG em resolucao nativa sem compressao (padrao: false).",
                },
                "save_path": {
                    "type": "string",
                    "description": "Caminho absoluto opcional no Mac para salvar a captura em disco.",
                },
            },
        },
    },
    {
        "name": "iphone_tap",
        "description": (
            "Toca na tela do iPhone por coordenadas (x, y) em pontos logicos OU localizando automaticamente um elemento por text. "
            "Suporta toque duplo (double_tap) e toque longo (hold_seconds)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "description": "Coordenada X em pontos logicos (ex.: 200)."},
                "y": {"type": "number", "description": "Coordenada Y em pontos logicos (ex.: 420)."},
                "text": {
                    "type": "string",
                    "description": "Alternativa a x/y: busca elemento visivel com este texto em label/name/value e toca no centro dele.",
                },
                "exact": {
                    "type": "boolean",
                    "description": "Quando usar text, exige correspondencia exata (padrao: false).",
                },
                "index": {
                    "type": "integer",
                    "description": "Qual ocorrencia tocar quando houver varios elementos com text (padrao: 0).",
                },
                "double_tap": {
                    "type": "boolean",
                    "description": "Executa toque duplo no alvo (padrao: false).",
                },
                "hold_seconds": {
                    "type": "number",
                    "description": "Se definido (> 0), segura o toque por esta duracao em segundos (long press).",
                },
            },
        },
    },
    {
        "name": "iphone_swipe",
        "description": (
            "Desliza/rola a tela do iPhone por direcao ('up' rola o conteudo para baixo, 'down' rola para cima, "
            "'left', 'right') OU por coordenadas explicitas (from_x, from_y, to_x, to_y)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "direction": {
                    "type": "string",
                    "enum": ["up", "down", "left", "right"],
                    "description": "Direcao do gesto do dedo ('up' = arrasta de baixo para cima para rolar a pagina).",
                },
                "distance": {
                    "type": "string",
                    "enum": ["short", "medium", "long"],
                    "description": "Amplitude do gesto quando usar direction (padrao: medium).",
                },
                "from_x": {"type": "number", "description": "X inicial (modo coordenadas explicitas)."},
                "from_y": {"type": "number", "description": "Y inicial (modo coordenadas explicitas)."},
                "to_x": {"type": "number", "description": "X final (modo coordenadas explicitas)."},
                "to_y": {"type": "number", "description": "Y final (modo coordenadas explicitas)."},
                "duration": {
                    "type": "number",
                    "description": "Duracao do gesto em segundos (padrao: 0.35).",
                },
            },
        },
    },
    {
        "name": "iphone_type",
        "description": (
            "Digita texto no campo focado do iPhone (opcionalmente tocando antes num campo localizado por target_text). "
            "Suporta limpar campo antes, enviar Enter (submit) e recolher teclado."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Texto a digitar."},
                "target_text": {
                    "type": "string",
                    "description": "Opcional: toca no elemento que contem este texto antes de digitar.",
                },
                "clear_first": {
                    "type": "boolean",
                    "description": "Limpa o campo focado antes de digitar (padrao: false).",
                },
                "submit": {
                    "type": "boolean",
                    "description": "Envia tecla Enter/Return ao final (padrao: false).",
                },
                "dismiss_keyboard": {
                    "type": "boolean",
                    "description": "Fecha o teclado apos digitar (padrao: false).",
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "iphone_press_button",
        "description": "Aciona botoes/comandos de sistema no iPhone: home, volumeUp, volumeDown, lock, unlock ou dismiss_keyboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "button": {
                    "type": "string",
                    "enum": ["home", "volumeUp", "volumeDown", "lock", "unlock", "dismiss_keyboard"],
                    "description": "Botao ou acao de sistema a executar.",
                },
                "duration": {
                    "type": "number",
                    "description": "Duracao opcional em segundos (para volumeUp/volumeDown).",
                },
            },
            "required": ["button"],
        },
    },
    {
        "name": "iphone_open_app",
        "description": (
            "Abre, traz para primeiro plano ou encerra um app no iPhone usando bundle_id (ex.: 'com.apple.mobilesafari') "
            "ou nome amigavel (ex.: 'WhatsApp', 'Safari', 'Ajustes'). Por padrao usa activate (preserva estado sem reiniciar)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bundle_id": {"type": "string", "description": "Bundle ID do app (ex.: com.apple.mobilesafari)."},
                "app_name": {"type": "string", "description": "Nome amigavel do app para resolver o bundle_id automaticamente."},
                "action": {
                    "type": "string",
                    "enum": ["activate", "launch", "terminate"],
                    "description": "activate (padrao, preserva estado), launch (reinicia app) ou terminate (fecha app).",
                },
            },
        },
    },
    {
        "name": "iphone_open_url",
        "description": (
            "Abre uma URL, deep link ou Atalho da Apple (ex.: 'https://...', 'shortcuts://run-shortcut?name=...') no iPhone."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL ou deep link a abrir."},
                "bundle_id": {"type": "string", "description": "Opcional: app especifico para abrir a URL."},
            },
            "required": ["url"],
        },
    },
    {
        "name": "iphone_alert",
        "description": "Inspeciona, digita em, aceita ou dispensa alertas/popups de sistema do iOS (permissoes, confirmacoes, prompts com senha/texto).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["get", "accept", "dismiss", "type"],
                    "description": "get (le texto e botoes), accept, dismiss ou type (digita text no campo do alerta).",
                },
                "button_name": {
                    "type": "string",
                    "description": "Opcional: nome exato do botao do alerta a acionar em accept/dismiss.",
                },
                "text": {
                    "type": "string",
                    "description": "Texto a digitar dentro do alerta quando action='type'.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_clipboard",
        "description": "Le (get) ou escreve (set) texto na area de transferencia (clipboard) do iPhone.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set"]},
                "text": {"type": "string", "description": "Texto a copiar para o iPhone quando action='set'."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_list_apps",
        "description": "Lista aplicativos instalados no iPhone via xcrun devicectl (funciona mesmo com WDA parado).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Filtro opcional por nome ou bundle_id."},
                "user_only": {
                    "type": "boolean",
                    "description": "Oculta daemons/apps internos nao removiveis do sistema (padrao: true).",
                },
            },
        },
    },
    {
        "name": "iphone_uninstall_app",
        "description": (
            "DESTRUTIVO: desinstala um aplicativo do iPhone pelo bundle_id via xcrun devicectl. "
            "Sempre peca confirmacao explicita ao usuario antes de chamar esta ferramenta."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bundle_id": {"type": "string", "description": "Bundle ID exato do aplicativo a remover."}
            },
            "required": ["bundle_id"],
        },
    },
    {
        "name": "iphone_airdrop_to_mac",
        "description": (
            "Com a folha de compartilhamento (ShareSheet) aberta no iPhone, envia o item via AirDrop para o MacBook "
            "e aguarda o arquivo chegar em ~/Downloads, retornando o caminho exato recebido."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_label": {
                    "type": "string",
                    "description": "Texto do destino no AirDrop (padrao: 'MacBook').",
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "Segundos maximos aguardando chegada do arquivo em ~/Downloads (padrao: 12).",
                },
            },
        },
    },
    {
        "name": "iphone_wait",
        "description": (
            "Aguarda um texto ou seletor WDA (predicate string / class chain / xpath) aparecer (present) "
            "ou desaparecer (absent) da tela sem precisar de loops manuais."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Texto visivel a aguardar em label/name/value."},
                "exact": {"type": "boolean", "description": "Exige correspondencia exata para text (padrao: false)."},
                "using": {
                    "type": "string",
                    "enum": ["predicate string", "class chain", "xpath", "accessibility id", "name", "class name"],
                    "description": "Alternativa a text: estrategia nativa do WDA.",
                },
                "value": {"type": "string", "description": "Expressao do seletor quando usar 'using'."},
                "state": {
                    "type": "string",
                    "enum": ["present", "absent"],
                    "description": "Aguardar aparecer ('present', padrao) ou sumir ('absent').",
                },
                "timeout_seconds": {"type": "number", "description": "Tempo limite em segundos (padrao: 15)."},
                "interval_seconds": {"type": "number", "description": "Intervalo entre verificacoes (padrao: 0.6)."},
            },
        },
    },
    {
        "name": "iphone_gesture",
        "description": (
            "Gestos avancados e controles nativos do iOS: pinch (zoom), rotate, two_finger_tap, "
            "scroll_to (rola ate encontrar texto/seletor), picker_select (gira roleta de data/opcao), "
            "w3c_actions (acoes W3C multi-toque) e element_screenshot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["pinch", "rotate", "two_finger_tap", "scroll_to", "picker_select", "w3c_actions", "element_screenshot"],
                },
                "scale": {"type": "number", "description": "Para pinch: >1 zoom in, <1 zoom out (ex.: 2.0 ou 0.5)."},
                "rotation": {"type": "number", "description": "Para rotate: angulo em radianos."},
                "velocity": {"type": "number", "description": "Velocidade de pinch/rotate (padrao: 1.0)."},
                "text": {"type": "string", "description": "Para scroll_to: texto a localizar rolando a tela."},
                "exact": {"type": "boolean", "description": "Para scroll_to: correspondencia exata (padrao: false)."},
                "direction": {
                    "type": "string",
                    "enum": ["up", "down", "left", "right"],
                    "description": "Para scroll_to: direcao do swipe a cada tentativa (padrao: 'up').",
                },
                "max_swipes": {"type": "integer", "description": "Para scroll_to: maximo de swipes (padrao: 8)."},
                "tap_when_found": {"type": "boolean", "description": "Para scroll_to: toca no elemento ao encontra-lo (padrao: false)."},
                "using": {
                    "type": "string",
                    "enum": ["predicate string", "class chain", "xpath", "accessibility id", "name", "class name"],
                    "description": "Seletor nativo WDA opcional (para pinch/rotate/two_finger_tap/scroll_to/element_screenshot).",
                },
                "value": {"type": "string", "description": "Valor do seletor 'using' ou valor desejado em picker_select."},
                "picker_index": {"type": "integer", "description": "Para picker_select: indice da roleta na tela (padrao: 0)."},
                "order": {"type": "string", "enum": ["next", "previous"], "description": "Para picker_select: direcao da roleta (padrao: next)."},
                "offset": {"type": "number", "description": "Para picker_select: passo entre 0.01 e 0.5 (padrao: 0.1)."},
                "max_attempts": {"type": "integer", "description": "Para picker_select: tentativas maximas ao buscar value."},
                "actions": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Para w3c_actions: array W3C WebDriver /actions (ex.: gestos multi-toque).",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_record_video",
        "description": (
            "Grava a tela do iPhone em arquivo .mp4 local no Mac via xcrun devicectl (funciona mesmo sem WDA). "
            "Use action='record' com duration_seconds para gravacao fechada, ou 'start'/'stop' para gravar enquanto opera o aparelho."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["record", "start", "stop", "status"]},
                "save_path": {
                    "type": "string",
                    "description": "Caminho .mp4 no Mac (padrao: ~/Downloads/iphone-record-<timestamp>.mp4).",
                },
                "duration_seconds": {
                    "type": "number",
                    "description": "Obrigatorio para action='record': duracao em segundos (1 a 300).",
                },
                "codec": {"type": "string", "enum": ["h264", "hevc"], "description": "Codec de video (padrao: h264)."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_device",
        "description": (
            "Controles avancados do aparelho via WDA: orientacao (retrato/paisagem), aparencia (light/dark), "
            "Siri por texto, GPS real e simulado, auditoria oficial de acessibilidade da Apple e ajustes do WDA (/appium/settings)."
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
                "mode": {"type": "string", "enum": ["light", "dark"], "description": "Para action='appearance'."},
                "text": {"type": "string", "description": "Comando de texto para action='siri'."},
                "latitude": {"type": "number", "description": "Para action='set_simulated_location'."},
                "longitude": {"type": "number", "description": "Para action='set_simulated_location'."},
                "audit_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Opcional para accessibility_audit (omitido = XCUIAccessibilityAuditTypeAll).",
                },
                "settings": {"type": "object", "description": "Dicionario de configuracoes para action='set_wda_settings'."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_dev",
        "description": (
            "Ferramentas de desenvolvimento e sistema via xcrun devicectl/WDA: instalar .app/.ipa, copiar arquivos "
            "de/para containers de apps de dev, listar/encerrar processos, resetar permissoes de app (camera/GPS/etc.) "
            "e reiniciar o iPhone (DESTRUTIVO: confirmar antes de reboot ou terminate_process)."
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
                "app_path": {"type": "string", "description": "Caminho do bundle .app/.ipa para install_app."},
                "source": {"type": "string", "description": "Origem para copy_from (no iPhone) ou copy_to (no Mac)."},
                "destination": {"type": "string", "description": "Destino para copy_from (no Mac) ou copy_to (no iPhone)."},
                "domain_type": {
                    "type": "string",
                    "enum": ["appDataContainer", "appGroupDataContainer", "temporary", "systemCrashLogs"],
                    "description": "Dominio de arquivos para copy_from/copy_to (padrao: appDataContainer).",
                },
                "domain_identifier": {
                    "type": "string",
                    "description": "Bundle ID ou identificador do dominio (obrigatorio para appDataContainer/appGroupDataContainer).",
                },
                "query": {"type": "string", "description": "Filtro para list_processes."},
                "limit": {"type": "integer", "description": "Limite de processos retornados (padrao: 80)."},
                "pid": {"type": "integer", "description": "PID do processo para terminate_process."},
                "force_kill": {"type": "boolean", "description": "Usa SIGKILL em terminate_process (padrao: false)."},
                "resource": {
                    "type": "string",
                    "description": (
                        "Para reset_app_auth (no app ativo): nome amigavel ('location', 'camera', 'photos', "
                        "'microphone', 'contacts', 'calendar', 'reminders', 'health', 'bluetooth', 'local_network', "
                        "'user_tracking', 'focus', 'homekit', 'media_library') ou numero inteiro XCUIProtectedResource."
                    ),
                },
                "style": {
                    "type": "string",
                    "enum": ["full", "userspace"],
                    "description": "Para reboot (padrao: full). Sempre peca confirmacao antes.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "iphone_wda_raw",
        "description": (
            "Rota coringa para chamar qualquer endpoint HTTP do WebDriverAgent (GET/POST/DELETE) diretamente, "
            "incluindo rotas experimentais ou seletores nativos (/element, /elements, /wda/...)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "enum": ["GET", "POST", "DELETE", "OPTIONS"]},
                "path": {"type": "string", "description": "Caminho relativo no WDA (ex.: '/wda/pressableButtons', '/element')."},
                "payload": {"type": "object", "description": "Corpo JSON opcional para POST."},
                "needs_session": {
                    "type": "boolean",
                    "description": "Prefixa automaticamente com /session/{sid} (padrao: true).",
                },
            },
            "required": ["method", "path"],
        },
    },
]


def _compress_png_to_jpeg(png_bytes: bytes, max_dimension: int = 800, quality: int = 75) -> Tuple[bytes, str]:
    """Redimensiona e converte PNG para JPEG usando o utilitario nativo /usr/bin/sips do macOS."""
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
    """Dispatcher das ferramentas MCP sobre WDAClient e devicectl."""

    def __init__(self, client: Optional[WDAClient] = None) -> None:
        self.client = client or WDAClient()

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
        raise ValueError(f"Ferramenta desconhecida: {name}")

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
                "configured_udid": self.client.udid,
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
                raise WDAError(f"Nenhum elemento visivel encontrado contendo {text!r}. Use iphone_ui_tree para inspecionar.")
            idx = int(args.get("index") or 0)
            if idx < 0 or idx >= len(matches):
                raise WDAError(f"index={idx} fora do intervalo (encontrados {len(matches)} elementos para {text!r}).")
            matched_element = matches[idx]
            tx, ty = float(matched_element["cx"]), float(matched_element["cy"])
        elif x is not None and y is not None:
            tx, ty = float(x), float(y)
        else:
            raise ValueError("Informe (x e y) OU text em iphone_tap.")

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
                raise ValueError(f"direction invalida: {direction!r}")
        else:
            for k in ("from_x", "from_y", "to_x", "to_y"):
                if args.get(k) is None:
                    raise ValueError("Informe direction OU (from_x, from_y, to_x, to_y) em iphone_swipe.")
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
            raise ValueError(f"button invalido: {btn!r}")
        return self._text({"ok": True, "button": btn})

    def _tool_open_app(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        bundle_id = str(args.get("bundle_id") or "").strip()
        app_name = str(args.get("app_name") or "").strip()
        action = str(args.get("action") or "activate").strip().lower()

        resolved = None
        if not bundle_id and app_name:
            resolved = devicectl.resolve_bundle_id(self.client.udid, app_name)
            if not resolved:
                raise WDAError(f"App {app_name!r} nao encontrado no iPhone. Use iphone_list_apps para ver os bundle_ids.")
            bundle_id = resolved["bundle_id"]
        if not bundle_id:
            raise ValueError("Informe bundle_id ou app_name em iphone_open_app.")

        if action == "activate":
            self.client.activate_app(bundle_id)
        elif action == "launch":
            self.client.launch_app(bundle_id)
        elif action == "terminate":
            terminated = self.client.terminate_app(bundle_id)
            return self._text({"ok": True, "action": "terminate", "bundle_id": bundle_id, "terminated": terminated})
        else:
            raise ValueError(f"action invalida: {action!r}")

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
            raise ValueError("url e obrigatoria em iphone_open_url.")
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
        raise ValueError(f"action invalida em iphone_alert: {action!r}")

    def _tool_clipboard(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        action = str(args.get("action") or "").strip().lower()
        if action == "get":
            return self._text({"text": self.client.get_pasteboard()})
        if action == "set":
            text = str(args.get("text") or "")
            self.client.set_pasteboard(text)
            return self._text({"ok": True, "copied_chars": len(text)})
        raise ValueError(f"action invalida em iphone_clipboard: {action!r}")

    def _tool_list_apps(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        query = args.get("query")
        user_only = bool(args.get("user_only", True))
        apps = devicectl.list_apps(self.client.udid, query=query, user_only=user_only)
        return self._text({"count": len(apps), "apps": apps})

    def _tool_uninstall_app(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        bundle_id = str(args.get("bundle_id") or "").strip()
        res = devicectl.uninstall_app(self.client.udid, bundle_id)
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
                    f"Nem {target_label!r} nem 'AirDrop' foram encontrados na tela. "
                    "Abra a folha de compartilhamento (ShareSheet) antes de chamar iphone_airdrop_to_mac."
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
                # Fallback conhecido do iPhone 16 Pro quando o card do MacBook nao expoe label completo
                self.client.tap(59, 237)
                steps.append("tapped fallback MacBook AirDrop slot at (59,237)")

        arrived = _wait_new_downloads(before, timeout=wait_seconds)

        # Fecha popup residual se permanecer aberto
        try:
            xml_after = self.client.page_source()
            if "fechar popup" in xml_after.lower():
                self.client.tap(200, 150)
                steps.append("dismissed lingering popup at (200,150)")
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
            raise ValueError(f"state invalido em iphone_wait: {state!r}")
        if not (isinstance(text, str) and text.strip()) and not (using and value):
            raise ValueError("Informe text OU (using e value) em iphone_wait.")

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
                    f"Timeout ({timeout:.1f}s) aguardando state={state!r} para {target_desc} apos {checks} verificacoes."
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
                raise ValueError("scale e obrigatorio para pinch (ex.: 2.0 zoom in, 0.5 zoom out).")
            elem_id = self._resolve_optional_element(args)
            scale = float(args["scale"])
            velocity = float(args.get("velocity") if args.get("velocity") is not None else (1.0 if scale >= 1.0 else -1.0))
            self.client.pinch(scale=scale, velocity=velocity, element_id=elem_id)
            return self._text({"ok": True, "action": "pinch", "scale": scale, "velocity": velocity, "element_id": elem_id})

        if action == "rotate":
            if args.get("rotation") is None:
                raise ValueError("rotation (em radianos) e obrigatorio para rotate.")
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
                raise WDAError("Nenhum XCUIElementTypePickerWheel encontrado na tela.")
            pidx = int(args.get("picker_index") or 0)
            if pidx < 0 or pidx >= len(wheels):
                raise WDAError(f"picker_index={pidx} fora do intervalo (encontradas {len(wheels)} roletas).")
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
                raise ValueError("Informe text OU (using e value) para scroll_to.")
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

            raise WDAError(f"Elemento com texto {text!r} nao encontrado apos {max_swipes} swipes ({direction}).")

        if action == "w3c_actions":
            w3c = args.get("actions")
            if not isinstance(w3c, list) or not w3c:
                raise ValueError("actions deve ser uma lista nao-vazia de acoes W3C.")
            self.client.perform_w3c_actions(w3c)
            return self._text({"ok": True, "action": "w3c_actions", "chains": len(w3c)})

        if action == "element_screenshot":
            elem_id = self._resolve_optional_element(args)
            if not elem_id:
                raise ValueError("Informe using e value para element_screenshot.")
            png_bytes = self.client.element_screenshot_png_bytes(elem_id)
            img_bytes, mime = _compress_png_to_jpeg(png_bytes, max_dimension=800, quality=80)
            return [
                {"type": "text", "text": json.dumps({"ok": True, "element_id": elem_id, "bytes": len(img_bytes), "mime_type": mime})},
                {"type": "image", "data": base64.b64encode(img_bytes).decode("ascii"), "mimeType": mime},
            ]

        raise ValueError(f"action invalida em iphone_gesture: {action!r}")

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
                raise ValueError("duration_seconds e obrigatorio para action='record'.")
            res = devicectl.record_screen_fixed(
                self.client.udid,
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
                    f"Ja existe uma gravacao ativa (PID {prev_pid} -> {state.get('record_path')}). Chame action='stop' antes."
                )
            os.makedirs(CACHE_DIR, exist_ok=True)
            res = devicectl.start_screen_recording(
                self.client.udid,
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

        raise ValueError(f"action invalida em iphone_record_video: {action!r}")

    def _tool_device(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        action = str(args.get("action") or "").strip().lower()

        if action == "get_orientation":
            return self._text({"orientation": self.client.get_orientation()})
        if action == "set_orientation":
            ori = str(args.get("orientation") or "").strip()
            if not ori:
                raise ValueError("orientation e obrigatoria (PORTRAIT, LANDSCAPE, etc.).")
            self.client.set_orientation(ori)
            return self._text({"ok": True, "orientation": ori})
        if action == "appearance":
            mode = str(args.get("mode") or "").strip().lower()
            self.client.set_appearance(mode)
            return self._text({"ok": True, "appearance": mode})
        if action == "siri":
            text = str(args.get("text") or "").strip()
            if not text:
                raise ValueError("text e obrigatorio para action='siri'.")
            self.client.activate_siri(text)
            return self._text({"ok": True, "siri_text": text})
        if action == "get_location":
            return self._text(self.client.get_location())
        if action == "get_simulated_location":
            return self._text(self.client.get_simulated_location())
        if action == "set_simulated_location":
            if args.get("latitude") is None or args.get("longitude") is None:
                raise ValueError("latitude e longitude sao obrigatorios para set_simulated_location.")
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
                raise ValueError("settings deve ser um objeto JSON nao-vazio.")
            updated = self.client.set_settings(settings)
            return self._text({"ok": True, "settings": updated})

        raise ValueError(f"action invalida em iphone_device: {action!r}")

    def _tool_dev(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        action = str(args.get("action") or "").strip().lower()

        if action == "install_app":
            app_path = str(args.get("app_path") or "").strip()
            if not app_path:
                raise ValueError("app_path e obrigatorio para install_app.")
            return self._text(devicectl.install_app(self.client.udid, app_path))

        if action in ("copy_from", "copy_to"):
            direction = "from" if action == "copy_from" else "to"
            source = str(args.get("source") or "").strip()
            destination = str(args.get("destination") or "").strip()
            if not source or not destination:
                raise ValueError("source e destination sao obrigatorios para copy_from/copy_to.")
            domain_type = str(args.get("domain_type") or "appDataContainer").strip()
            domain_id = str(args.get("domain_identifier") or "").strip() or None
            return self._text(
                devicectl.copy_files(
                    self.client.udid,
                    direction=direction,
                    source=source,
                    destination=destination,
                    domain_type=domain_type,
                    domain_identifier=domain_id,
                )
            )

        if action == "list_processes":
            procs = devicectl.list_processes(
                self.client.udid,
                query=args.get("query"),
                limit=int(args.get("limit") or 80),
            )
            return self._text({"count": len(procs), "processes": procs})

        if action == "terminate_process":
            if args.get("pid") is None:
                raise ValueError("pid e obrigatorio para terminate_process.")
            return self._text(
                devicectl.terminate_process(
                    self.client.udid,
                    pid=int(args["pid"]),
                    force_kill=bool(args.get("force_kill", False)),
                )
            )

        if action == "reset_app_auth":
            raw_res = str(args.get("resource") or "").strip().lower()
            if not raw_res:
                raise ValueError(f"resource e obrigatorio. Opcoes: {sorted(PROTECTED_RESOURCES.keys())}")
            if raw_res in PROTECTED_RESOURCES:
                code = PROTECTED_RESOURCES[raw_res]
            else:
                try:
                    code = int(raw_res, 0)
                except ValueError as exc:
                    raise ValueError(
                        f"resource invalido: {raw_res!r}. Use um de {sorted(PROTECTED_RESOURCES.keys())} ou inteiro."
                    ) from exc
            self.client.reset_app_auth(code)
            return self._text({"ok": True, "resource": raw_res, "code": code})

        if action == "reboot":
            style = str(args.get("style") or "full").strip().lower()
            return self._text(devicectl.reboot_device(self.client.udid, style=style))

        raise ValueError(f"action invalida em iphone_dev: {action!r}")

    def _tool_wda_raw(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        method = str(args.get("method") or "GET").strip().upper()
        path = str(args.get("path") or "").strip()
        if not path:
            raise ValueError("path e obrigatorio em iphone_wda_raw.")
        payload = args.get("payload")
        if payload is not None and not isinstance(payload, dict):
            raise ValueError("payload deve ser um objeto JSON.")
        needs_session = bool(args.get("needs_session", True))
        res = self.client.raw_request(method, path, payload=payload, needs_session=needs_session)
        return self._text({"ok": True, "method": method, "path": path, "value": res})


def dispatch_rpc_message(server: IPhoneMCPServer, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Processa uma mensagem JSON-RPC 2.0 MCP e devolve a resposta (ou None para notificacoes)."""
    method = msg.get("method")
    req_id = msg.get("id")

    # Notificacoes (sem id) nao recebem resposta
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
                "serverInfo": {"name": "iphone-control", "version": __version__},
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
                    "content": [{"type": "text", "text": f"Erro em {tool_name}: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Metodo nao suportado: {method}"},
    }


def run_stdio_server() -> None:
    """Loop principal stdio JSON-RPC 2.0 (line-delimited JSON)."""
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
