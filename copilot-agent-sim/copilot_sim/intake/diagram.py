"""Read architecture inputs into a common shape: a node/edge graph (when the format has structure),
free text (notes, labels), and images (for a vision model)."""
from __future__ import annotations

import base64
import html
import io
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
TEXT_EXT = {".md", ".txt", ".mmd", ".mermaid", ".json", ".yaml", ".yml"}


@dataclass
class Node:
    id: str
    label: str
    shape: str = ""
    parent: str | None = None


@dataclass
class Edge:
    source: str
    target: str
    label: str = ""


@dataclass
class Graph:
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    title: str = ""

    def label(self, node_id: str) -> str:
        return next((n.label for n in self.nodes if n.id == node_id), node_id)

    def to_text(self) -> str:
        lines = [f"Nodes ({len(self.nodes)}):"] + [f"  - {n.label}" + (f" [{n.shape}]" if n.shape else "") for n in self.nodes if n.label]
        lines.append(f"Edges ({len(self.edges)}):")
        lines += [f"  - {self.label(e.source)} -> {self.label(e.target)}" + (f" : {e.label}" if e.label else "") for e in self.edges]
        return "\n".join(lines)


@dataclass
class IntakeInput:
    files: list[Path]
    graphs: list[Graph] = field(default_factory=list)
    texts: list[tuple[str, str]] = field(default_factory=list)        # (file name, text)
    images: list[tuple[str, str, bytes]] = field(default_factory=list)  # (file name, mime, bytes)
    notes: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def has_structure(self) -> bool:
        return any(g.nodes for g in self.graphs)


def read_inputs(paths: list[str | Path], notes: str = "") -> IntakeInput:
    inp = IntakeInput(files=[Path(p) for p in paths], notes=notes or "")
    for p in inp.files:
        if not p.exists():
            raise FileNotFoundError(p)
        ext = p.suffix.lower()
        data = p.read_bytes()
        try:
            if ext in (".drawio", ".xml") or (ext == ".svg" and b"mxfile" in data):
                inp.graphs.append(read_drawio(_svg_embedded_mxfile(data) if ext == ".svg" else data, p.name))
            elif ext == ".vsdx":
                inp.graphs.append(read_vsdx(data, p.name))
            elif ext in (".mmd", ".mermaid") or (ext in (".md", ".txt") and re.search(r"^\s*(flowchart|graph)\s+(TD|TB|LR|RL|BT)", data.decode("utf-8", "replace"), re.M)):
                text = data.decode("utf-8", "replace")
                inp.graphs.append(read_mermaid(text, p.name))
                inp.texts.append((p.name, text))
            elif ext in IMAGE_EXT:
                inp.images.append((p.name, _mime(ext), data))
            elif ext == ".pdf":
                _read_pdf(data, p.name, inp)
            elif ext == ".svg":
                text = _svg_text(data)
                inp.texts.append((p.name, text))
                tg = read_text_graph(text, p.name)
                if tg.edges:
                    inp.graphs.append(tg)
            elif ext == ".docx":
                from ..blueprint.parsers import extract_text
                text = extract_text(p.name, data) or ""
                inp.texts.append((p.name, text))
                tg = read_text_graph(text, p.name)
                if tg.edges:
                    inp.graphs.append(tg)
                _docx_images(data, p.name, inp)
            elif ext in TEXT_EXT:
                text = data.decode("utf-8", "replace")
                inp.texts.append((p.name, text))
                tg = read_text_graph(text, p.name)
                if tg.edges:
                    inp.graphs.append(tg)
            else:
                inp.warnings.append(f"{p.name}: unsupported input type {ext}; ignored")
        except Exception as e:  # noqa: BLE001 - one bad file should not sink the intake
            inp.warnings.append(f"{p.name}: could not be read ({type(e).__name__}: {e})")
    if notes:
        tg = read_text_graph(notes, "notes")
        if tg.edges:
            inp.graphs.append(tg)
    return inp


def _mime(ext: str) -> str:
    return {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}.get(ext, "application/octet-stream")


# --------------------------------------------------------------------------- draw.io

def read_drawio(data: bytes, name: str = "") -> Graph:
    root = ET.fromstring(data.decode("utf-8", "replace"))
    graph = Graph(title=name)
    models: list[ET.Element] = []
    if root.tag == "mxGraphModel":
        models.append(root)
    for diagram in root.iter("diagram"):
        child = next((c for c in diagram if c.tag == "mxGraphModel"), None)
        if child is not None:
            models.append(child)
        elif diagram.text and diagram.text.strip():
            models.append(ET.fromstring(_inflate(diagram.text.strip())))
    for model in models:
        for cell in model.iter("mxCell"):
            cid = cell.get("id")
            if not cid:
                continue
            value = _clean(cell.get("value") or "")
            style = cell.get("style") or ""
            if cell.get("vertex") == "1":
                if value or "image" in style:
                    graph.nodes.append(Node(cid, value, _shape(style), cell.get("parent")))
            elif cell.get("edge") == "1":
                graph.edges.append(Edge(cell.get("source") or "", cell.get("target") or "", value))
        # Edge labels are often separate cells whose parent is the edge.
        for cell in model.iter("mxCell"):
            if cell.get("vertex") == "1" and cell.get("parent") and cell.get("value"):
                parent = cell.get("parent")
                for e in graph.edges:
                    if parent and parent == _edge_id(model, e):
                        e.label = (e.label + " " + _clean(cell.get("value"))).strip()
    edge_parents = {c.get("id") for c in models[0].iter("mxCell") if c.get("edge") == "1"} if models else set()
    graph.nodes = [n for n in graph.nodes if n.parent not in edge_parents]
    graph.edges = [e for e in graph.edges if e.source and e.target]
    return graph


def _edge_id(model: ET.Element, edge: Edge) -> str | None:
    for c in model.iter("mxCell"):
        if c.get("edge") == "1" and (c.get("source") or "") == edge.source and (c.get("target") or "") == edge.target:
            return c.get("id")
    return None


def _inflate(text: str) -> str:
    raw = base64.b64decode(text)
    try:
        inflated = zlib.decompress(raw, -15)
    except zlib.error:
        inflated = zlib.decompress(raw)
    return urllib.parse.unquote(inflated.decode("utf-8", "replace"))


def _clean(value: str) -> str:
    value = html.unescape(value)
    value = re.sub(r"<br\s*/?>", " ", value, flags=re.I)
    value = re.sub(r"<[^>]+>", "", value)
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def _shape(style: str) -> str:
    m = re.search(r"shape=([a-zA-Z0-9_.]+)", style)
    if m:
        return m.group(1).split(".")[-1]
    for key in ("ellipse", "rhombus", "cylinder", "cloud", "hexagon", "swimlane", "image", "actor"):
        if key in style:
            return key
    return ""


# --------------------------------------------------------------------------- Visio

def read_vsdx(data: bytes, name: str = "") -> Graph:
    graph = Graph(title=name)
    ns = {"v": "http://schemas.microsoft.com/office/visio/2012/main"}
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        pages = sorted(n for n in zf.namelist() if re.match(r"visio/pages/page\d+\.xml$", n))
        for page in pages:
            root = ET.fromstring(zf.read(page))
            connectors: dict[str, dict[str, str]] = {}
            shapes: dict[str, Node] = {}
            for shape in root.iter(f"{{{ns['v']}}}Shape"):
                sid = shape.get("ID") or ""
                text = " ".join(t.strip() for t in shape.itertext() if t and t.strip())
                is_connector = (shape.get("NameU") or "").lower().startswith(("dynamic connector", "connector")) or shape.find(f"{{{ns['v']}}}Section[@N='Geometry']") is None and not text
                if is_connector:
                    connectors[sid] = {"label": text}
                elif text:
                    shapes[sid] = Node(f"{page}:{sid}", re.sub(r"\s+", " ", text), (shape.get("NameU") or "").lower())
            for connect in root.iter(f"{{{ns['v']}}}Connect"):
                conn, to_sheet, cell = connect.get("FromSheet"), connect.get("ToSheet"), connect.get("FromCell") or ""
                if conn in connectors:
                    connectors[conn]["begin" if cell.startswith("Begin") else "end"] = to_sheet
            graph.nodes.extend(shapes.values())
            for c in connectors.values():
                if c.get("begin") in shapes and c.get("end") in shapes:
                    graph.edges.append(Edge(f"{page}:{c['begin']}", f"{page}:{c['end']}", c.get("label", "")))
    return graph


# --------------------------------------------------------------------------- Mermaid

_MM_NODE = re.compile(r"([A-Za-z0-9_]+)\s*(?:\[\(([^)]*)\)\]|\(\(([^)]*)\)\)|\[\[([^\]]*)\]\]|\[/([^/\]]*)/\]|\[\\([^\\\]]*)\\\]|\{\{([^}]*)\}\}|\[([^\]]*)\]|\(([^)]*)\)|\{([^}]*)\}|>([^\]]*)\])?")
_MM_EDGE = re.compile(r"^\s*(.+?)\s*(-->|---|-\.->|==>|--\s*([^-]*?)\s*-->|-->\s*\|([^|]*)\|)\s*(.+?)\s*;?\s*$")


def read_mermaid(text: str, name: str = "") -> Graph:
    graph = Graph(title=name)
    nodes: dict[str, Node] = {}

    def node(token: str) -> str | None:
        token = token.strip()
        m = _MM_NODE.match(token)
        if not m:
            return None
        nid = m.group(1)
        label = next((g for g in m.groups()[1:] if g), None)
        if nid not in nodes:
            nodes[nid] = Node(nid, (label or nid).strip().strip('"'))
        elif label:
            nodes[nid].label = label.strip().strip('"')
        return nid
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("%%") or re.match(r"^(flowchart|graph|subgraph|end|classDef|class|style|linkStyle|click)\b", line):
            continue
        m = _MM_EDGE.match(line)
        if m:
            left, arrow, label_a, label_b, right = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
            edge_label = (label_a or label_b or "").strip()
            inline = re.match(r"^\|([^|]*)\|\s*(.+)$", right)
            if inline:
                edge_label, right = inline.group(1).strip(), inline.group(2)
            for l_tok in re.split(r"\s*&\s*", left):
                for r_tok in re.split(r"\s*&\s*", right):
                    s, t = node(l_tok), node(r_tok)
                    if s and t:
                        graph.edges.append(Edge(s, t, edge_label))
        else:
            node(line)
    graph.nodes = list(nodes.values())
    return graph


# --------------------------------------------------------------------------- PDF / SVG / DOCX helpers

def _read_pdf(data: bytes, name: str, inp: IntakeInput) -> None:
    text = ""
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        text = "\n".join((page.extract_text() or "") for page in reader.pages[:20])
    except Exception as e:  # noqa: BLE001
        inp.warnings.append(f"{name}: text extraction failed ({e})")
    if text.strip():
        inp.texts.append((name, text))
    try:
        import pymupdf
        doc = pymupdf.open(stream=data, filetype="pdf")
        for i, page in enumerate(doc):
            if i >= 6:
                inp.warnings.append(f"{name}: only the first 6 pages were rendered for the vision model")
                break
            pix = page.get_pixmap(dpi=110)
            inp.images.append((f"{name}#page{i + 1}", "image/png", pix.tobytes("png")))
    except ImportError:
        inp.warnings.append(f"{name}: pymupdf not installed; PDF pages were not rendered for the vision model (pip install pymupdf)")
    except Exception as e:  # noqa: BLE001
        inp.warnings.append(f"{name}: page rendering failed ({e})")


def _svg_text(data: bytes) -> str:
    try:
        root = ET.fromstring(data)
        return "\n".join(t.strip() for t in root.itertext() if t and t.strip())
    except ET.ParseError:
        return data.decode("utf-8", "replace")


def _docx_images(data: bytes, name: str, inp: IntakeInput) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for n in zf.namelist():
            if n.startswith("word/media/") and Path(n).suffix.lower() in IMAGE_EXT:
                inp.images.append((f"{name}:{Path(n).name}", _mime(Path(n).suffix.lower()), zf.read(n)))


# --------------------------------------------------------------------------- plain-text arrow notation

_ARROW_SPLIT = re.compile(r"\s*(?:-->|->|→|==>|=>|—>|⟶)\s*")
_OP_LABEL = re.compile(r"^(?P<node>.*?)\s*(?::\s*(?P<l1>(?:GET|POST|PUT|PATCH|DELETE)\b.*|/\S.*)|\[(?P<l2>[^\]]+)\]|\((?P<l3>(?:GET|POST|PUT|PATCH|DELETE)\b[^)]*)\))\s*$", re.I)
_CALLS = re.compile(r"^(?P<src>.+?)\s+(?:calls|invokes|queries|reads from|writes to|posts to|uses|triggers)\s+(?P<dst>.+?)\s*\.?\s*$", re.I)
_BULLET = re.compile(r"^\s*(?:[-*•]\s*|\d+[.)]\s*)")


def read_text_graph(text: str, name: str = "") -> Graph:
    """Parse arrow notation from notes: `Agent -> Workday API: GET /api/employee`, `Topic X calls Flow Y (POST /case)`."""
    graph = Graph(title=name)
    nodes: dict[str, Node] = {}

    def node(label: str) -> str:
        raw = re.sub(r"\s+", " ", label).strip().strip('"\'`*')
        # Merge "Agent (GPT-4.1)" with "Agent", but keep "Topic: X" distinct from "Flow: X".
        key = re.sub(r"\s*\([^)]*\)|\s*\[[^\]]*\]", "", raw).strip().lower() or raw.lower()
        if key not in nodes:
            nodes[key] = Node(key, raw)
        elif len(raw) > len(nodes[key].label):
            nodes[key].label = raw          # keep the most descriptive spelling (e.g. with the model name)
        return key

    def split_label(part: str) -> tuple[str, str]:
        m = _OP_LABEL.match(part)
        if m:
            return m.group("node"), next(m.group(k) for k in ("l1", "l2", "l3") if m.group(k))
        return part, ""
    for raw_line in text.splitlines():
        line = _BULLET.sub("", raw_line).strip()
        if not line or re.match(r"^(flowchart|graph|subgraph)\b", line) or ("<" in line and ">" in line and "->" not in line):
            continue
        parts = [p for p in _ARROW_SPLIT.split(line) if p.strip()] if _ARROW_SPLIT.search(line) else []
        if len(parts) < 2:
            m = _CALLS.match(line)
            if not m:
                continue
            parts = [m.group("src"), m.group("dst")]
        last, label = split_label(parts[-1])
        parts[-1] = last
        ids = [node(p) for p in parts if p.strip()]
        for i, (a, b) in enumerate(zip(ids, ids[1:])):
            graph.edges.append(Edge(a, b, label if i == len(ids) - 2 else ""))
    graph.nodes = list(nodes.values())
    return graph


def _svg_embedded_mxfile(data: bytes) -> bytes:
    """draw.io SVG exports keep the diagram in the root <svg content="..."> attribute."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return data
    content = root.get("content")
    if content and "mxfile" in content:
        return html.unescape(content).encode()
    return data


def image_data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def graph_json(graph: Graph) -> dict[str, Any]:
    return {"title": graph.title, "nodes": [{"id": n.id, "label": n.label, "shape": n.shape} for n in graph.nodes],
            "edges": [{"from": graph.label(e.source), "to": graph.label(e.target), "label": e.label} for e in graph.edges]}


def dumps_graph(graph: Graph) -> str:
    return json.dumps(graph_json(graph), indent=1, ensure_ascii=False)
