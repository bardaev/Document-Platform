"""XML/SVG/HTML active-content and XXE checks (D-016: defusedxml).

DTD/entities/external references are forbidden (XXE, billion laughs). SVG
script/event handlers/foreignObject/external hrefs are flagged; unsanitizable
SVG is blocked before any rasterization. Inspection is bounded by size.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

MAX_XML_INSPECT_BYTES = 10 * 1024 * 1024
_SVG_EVENT_ATTR = re.compile(r"^on", re.IGNORECASE)
_EXTERNAL_REF = re.compile(r"(https?:)?//", re.IGNORECASE)


@dataclass
class XmlVerdict:
    flags: list[str] = field(default_factory=list)
    block: bool = False
    suspicious: bool = False


def check_xml(path: Path, format_key: str) -> XmlVerdict:
    verdict = XmlVerdict()
    size = path.stat().st_size
    if size > MAX_XML_INSPECT_BYTES:
        verdict.flags.append("xml_too_large_to_inspect")
        verdict.suspicious = True
        return verdict
    data = path.read_bytes()  # bounded by MAX_XML_INSPECT_BYTES (10 MiB cap)
    try:
        root = DefusedET.fromstring(
            data, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except DefusedXmlException:
        verdict.flags.append("xxe_or_entity_expansion")
        verdict.block = True
        return verdict
    except Exception:
        verdict.flags.append("malformed_xml")
        verdict.suspicious = True
        return verdict
    if format_key == "svg":
        _inspect_svg(root, verdict)
    elif format_key == "html":
        for element in root.iter():
            tag = _local(element.tag)
            if tag in ("script", "iframe", "object", "embed"):
                verdict.flags.append(f"active_html:{tag}")
                verdict.suspicious = True
    return verdict


def _local(tag: object) -> str:
    text = str(tag)
    return text.rsplit("}", 1)[-1].lower()


def _inspect_svg(root: Element, verdict: XmlVerdict) -> None:
    for element in root.iter():
        tag = _local(element.tag)
        if tag in ("script", "foreignobject"):
            verdict.flags.append(f"svg_active:{tag}")
            verdict.block = True
        for name, value in element.attrib.items():
            attr = _local(name)
            if _SVG_EVENT_ATTR.match(attr):
                verdict.flags.append("svg_event_handler")
                verdict.block = True
            if attr in ("href", "src") and _EXTERNAL_REF.search(str(value)):
                verdict.flags.append("svg_external_reference")
                verdict.suspicious = True
        if tag == "image":
            href = element.attrib.get("{http://www.w3.org/1999/xlink}href")
            if href is None:
                href = element.attrib.get("href", "")
            if str(href).strip().lower().startswith("data:"):
                continue
            if _EXTERNAL_REF.search(str(href)):
                verdict.flags.append("svg_external_image")
                verdict.suspicious = True
