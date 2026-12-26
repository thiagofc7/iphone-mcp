"""Parser compacto da arvore XML do WebDriverAgent para consumo eficiente por agentes de IA."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Sequence, Tuple

INTERACTIVE_TYPES = {
    "Button",
    "TextField",
    "SecureTextField",
    "SearchField",
    "Switch",
    "Slider",
    "Link",
    "Tab",
    "Cell",
    "TextView",
    "PickerWheel",
    "SegmentedControl",
    "CheckBox",
    "PopUpButton",
    "MenuItem",
    "Key",
}

NOISE_TYPES = {
    "Application",
    "Window",
    "ScrollView",
    "CollectionView",
    "Table",
    "NavigationBar",
    "TabBar",
    "Toolbar",
    "StatusBar",
    "WebView",
}


def _strip_type(tag: str) -> str:
    prefix = "XCUIElementType"
    if tag.startswith(prefix):
        return tag[len(prefix) :]
    return tag


def _to_int(value: Optional[str], default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _to_bool(value: Optional[str]) -> bool:
    return str(value or "").lower() == "true"


def parse_ui_tree(
    xml_source: str,
    *,
    include_hidden: bool = False,
    include_all: bool = False,
    query: Optional[str] = None,
    types: Optional[Sequence[str]] = None,
    max_elements: int = 120,
    screen_size: Optional[Tuple[int, int]] = None,
) -> Dict[str, Any]:
    """Converte o XML bruto do WDA em uma lista limpa e acionavel de elementos com centros (cx, cy)."""
    root = ET.fromstring(xml_source)
    app_bundle = ""
    app_name = ""
    root_w = screen_size[0] if screen_size else 0
    root_h = screen_size[1] if screen_size else 0

    for node in root.iter():
        if _strip_type(node.tag) == "Application":
            app_bundle = node.attrib.get("bundleId") or app_bundle
            app_name = node.attrib.get("name") or node.attrib.get("label") or app_name
            if not root_w:
                root_w = _to_int(node.attrib.get("width"))
            if not root_h:
                root_h = _to_int(node.attrib.get("height"))
            break

    q = (query or "").strip().lower()
    allowed_types = {t.strip().lower().replace("xcuielementtype", "") for t in (types or []) if t.strip()}

    total_nodes = 0
    elements: List[Dict[str, Any]] = []
    seen_signatures = set()

    for node in root.iter():
        total_nodes += 1
        elem_type = _strip_type(node.tag)
        if elem_type in ("AppiumAUT", "Application", "Window"):
            continue

        visible = _to_bool(node.attrib.get("visible"))
        if not include_hidden and not visible:
            continue

        x = _to_int(node.attrib.get("x"))
        y = _to_int(node.attrib.get("y"))
        w = _to_int(node.attrib.get("width"))
        h = _to_int(node.attrib.get("height"))
        if w <= 0 or h <= 0:
            continue

        # Ignora elementos completamente fora da tela quando a dimensao e conhecida
        if not include_hidden and root_w > 0 and root_h > 0:
            if x + w <= 0 or y + h <= 0 or x >= root_w or y >= root_h:
                continue

        label = (node.attrib.get("label") or "").strip()
        name = (node.attrib.get("name") or "").strip()
        value = (node.attrib.get("value") or "").strip()
        enabled = _to_bool(node.attrib.get("enabled"))
        accessible = _to_bool(node.attrib.get("accessible"))
        has_text = bool(label or name or value)

        if not include_all:
            if elem_type in NOISE_TYPES and not (label or value):
                continue
            if elem_type == "Other" and not (label or value) and not accessible:
                continue
            if not has_text and elem_type not in INTERACTIVE_TYPES:
                continue

        if allowed_types and elem_type.lower() not in allowed_types:
            continue

        if q:
            haystack = " ".join((label, name, value, elem_type)).lower()
            if q not in haystack:
                continue

        cx = x + w // 2
        cy = y + h // 2
        if root_w > 0:
            cx = max(1, min(root_w - 1, cx))
        if root_h > 0:
            cy = max(1, min(root_h - 1, cy))

        # Evita duplicatas exatas na mesma caixa e texto (comum em wrappers SwiftUI/UIKit)
        sig = (elem_type, label, name, value, x, y, w, h)
        if sig in seen_signatures:
            continue
        seen_signatures.add(sig)

        item: Dict[str, Any] = {
            "index": len(elements),
            "type": elem_type,
            "cx": cx,
            "cy": cy,
            "rect": {"x": x, "y": y, "w": w, "h": h},
            "enabled": enabled,
            "visible": visible,
        }
        if label:
            item["label"] = label
        if name and name != label:
            item["name"] = name
        if value and value != label:
            item["value"] = value

        elements.append(item)
        if len(elements) >= max(1, max_elements):
            break

    return {
        "app_name": app_name,
        "bundle_id": app_bundle,
        "screen": {"width": root_w, "height": root_h},
        "total_xml_nodes": total_nodes,
        "count": len(elements),
        "elements": elements,
    }


def format_ui_tree_compact(parsed: Dict[str, Any]) -> str:
    """Formata a arvore parseada em texto ultra-enxuto com coordenadas prontas para toque."""
    scr = parsed.get("screen") or {}
    header_parts = []
    if parsed.get("bundle_id"):
        header_parts.append(f"App: {parsed['bundle_id']}")
    elif parsed.get("app_name"):
        header_parts.append(f"App: {parsed['app_name']}")
    if scr.get("width") and scr.get("height"):
        header_parts.append(f"Tela: {scr['width']}x{scr['height']} pt")
    header_parts.append(f"Elementos: {parsed.get('count', 0)} (de {parsed.get('total_xml_nodes', 0)} nos)")

    lines = [" | ".join(header_parts)]
    for el in parsed.get("elements") or []:
        parts = [f"[{el['index']}] {el['type']}"]
        if el.get("label"):
            parts.append(f"label={el['label']!r}")
        if el.get("name"):
            parts.append(f"name={el['name']!r}")
        if el.get("value"):
            parts.append(f"value={el['value']!r}")
        if not el.get("enabled", True):
            parts.append("disabled")
        r = el["rect"]
        parts.append(f"tap=({el['cx']},{el['cy']})")
        parts.append(f"box=[{r['x']},{r['y']} {r['w']}x{r['h']}]")
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def find_elements_by_text(
    xml_source: str,
    text: str,
    *,
    exact: bool = False,
    include_hidden: bool = False,
    screen_size: Optional[Tuple[int, int]] = None,
) -> List[Dict[str, Any]]:
    """Encontra elementos por texto (label, name ou value), priorizando correspondencia exata e interativos."""
    parsed = parse_ui_tree(
        xml_source,
        include_hidden=include_hidden,
        include_all=True,
        max_elements=1000,
        screen_size=screen_size,
    )
    needle = text.strip().lower()
    if not needle:
        return []

    scored: List[Tuple[int, Dict[str, Any]]] = []
    for el in parsed["elements"]:
        fields = [
            (el.get("label") or "").strip().lower(),
            (el.get("name") or "").strip().lower(),
            (el.get("value") or "").strip().lower(),
        ]
        exact_hit = any(f == needle for f in fields if f)
        sub_hit = any(needle in f for f in fields if f)
        if exact and not exact_hit:
            continue
        if not exact and not sub_hit:
            continue

        score = 0
        if exact_hit:
            score += 100
        if el["type"] in INTERACTIVE_TYPES:
            score += 30
        if el.get("enabled"):
            score += 10
        if el.get("visible"):
            score += 10
        scored.append((score, el))

    scored.sort(key=lambda pair: (-pair[0], pair[1]["rect"]["y"], pair[1]["rect"]["x"]))
    return [pair[1] for pair in scored]
