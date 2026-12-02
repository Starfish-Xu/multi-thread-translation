from __future__ import annotations

import os
import re
import statistics
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pymupdf as fitz
from lxml import etree as ET

from .common import SKILL, TranslationError, copy_verified, digest, file_hash, json_text, relative, within, write
from .layout import LABEL, URL_LABEL, bold, italic, paragraphs, tagged_formulas

CAPTION = re.compile(r"^\s*(figure|fig\.|table|plate)\s*(?:[A-Z]\.)?\d", re.I)
HEADING = re.compile(r"^\s*(chapter\s+\d+|appendix\s+[A-Z]\b|\d+\.\d+(?:\.\d+)*\s+\D|example\s+\d+|exercises\b|answers\b|index\b|glossary\b|contents\b)", re.I)
MATH_LINE = re.compile(r"^(?:[A-Za-zΑ-ω][a-zA-Zα-ω0-9₀-₉]*\s*)?(?:[=≈≤≥≠∝∫∑√±→⇌].*|[A-Za-zΑ-ω0-9() ×·*/^⁻²³]+\s*(?:=|→|⇌)\s*[^.!?,;:]{1,140})$")
PARSE_VERSION = "p5"


def resolve_tessdata(workspace: Path, options: dict) -> Path | None:
    configured = options["tessdata"]
    if configured:
        return (workspace / Path(configured).expanduser()).resolve()
    bundle = SKILL / "assets" / "tessdata"
    names = options["ocr_language"].split("+")
    if all(re.fullmatch(r"[A-Za-z0-9_]+", name) and (bundle / f"{name}.traineddata").is_file() for name in names):
        return bundle
    return None


def ocr_fingerprint(workspace: Path, options: dict) -> dict:
    directory = resolve_tessdata(workspace, options)
    if directory is None or options["ocr"] == "off":
        return {}
    return {name: file_hash(file) if file.is_file() else None for name in options["ocr_language"].split("+")
            if re.fullmatch(r"[A-Za-z0-9_]+", name) and (file := directory / f"{name}.traineddata")}


def ocr_runtime_dir(directory: Path | None, options: dict) -> Path | None:
    if directory is None or os.name != "nt" or str(directory).isascii():
        return directory
    candidates = [Path(tempfile.gettempdir()), Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()))]
    parent = next((candidate.resolve() for candidate in candidates if candidate.is_dir() and str(candidate.resolve()).isascii()), None)
    if parent is None:
        raise TranslationError("Tesseract requires an ASCII model directory on this Windows runtime")
    names = options["ocr_language"].split("+")
    if not all(re.fullmatch(r"[A-Za-z0-9_]+", name) for name in names):
        raise TranslationError("Invalid OCR language code")
    files = {name: directory / f"{name}.traineddata" for name in names}
    if any(not file.is_file() for file in files.values()):
        raise TranslationError("Tesseract language data file is missing")
    hashes = {name: file_hash(file) for name, file in files.items()}
    cache = within(parent, "mttranslation-ocr-" + digest(json_text(hashes))[:18])
    for name, file in files.items():
        copy_verified(file, cache / file.name, hashes[name])
    return cache


def document(path: Path) -> fitz.Document:
    if not path.is_file() or path.suffix.lower() != ".pdf":
        raise TranslationError(f"Expected an existing PDF: {path}")
    doc = fitz.open(path)
    if not doc.is_pdf or doc.needs_pass or not doc.page_count:
        doc.close()
        raise TranslationError("PDF is encrypted, empty, or invalid")
    return doc


def box(rect: fitz.Rect) -> list[float]:
    return [round(coord, 3) for coord in rect]


def words(node: ET._Element) -> str:
    parts = []
    for event, child in ET.iterwalk(node, events=("start", "end")):
        if event == "start":
            if child.tag == "br":
                parts.append("\n")
            if child.text:
                parts.append(child.text)
        elif child is not node and child.tail:
            parts.append(child.tail)
    return "".join(parts)


def xml(node: ET._Element) -> str:
    return ET.tostring(node, encoding="unicode", with_tail=False)


def inside(subject: fitz.Rect, area: fitz.Rect, ratio: float = 0.78) -> bool:
    denominator = subject.get_area()
    return bool(denominator and (subject & area).get_area() / denominator >= ratio)


def text_blocks(page: fitz.Page, textpage: fitz.TextPage | None = None, *, glyphs: bool = False) -> list[dict[str, Any]]:
    flags = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
    page_data = page.get_text("rawdict" if glyphs else "dict", flags=flags, textpage=textpage)
    if glyphs:
        for block in page_data["blocks"]:
            if block["type"] == 0:
                for line in block["lines"]:
                    for span in line["spans"]:
                        span["text"] = "".join(char["c"] for char in span["chars"])
    return [block for block in page_data["blocks"] if block["type"] == 0
            and any(span["text"].strip() for line in block["lines"] for span in line["spans"])]


def block_text(block: dict) -> str:
    return " ".join("".join(span["text"] for span in line["spans"]).strip() for line in block["lines"]).strip()


def column_cut(items: list[dict], width: float) -> float | None:
    if len(items) < 4:
        return None
    for fraction in (0.5, 0.47, 0.53, 0.43, 0.57):
        middle = width * fraction
        left = [item for item in items if item["rect"].x1 <= middle - 2]
        right = [item for item in items if item["rect"].x0 >= middle + 2]
        if len(left) < 2 or len(right) < 2:
            continue
        left_range = (min(x["rect"].y0 for x in left), max(x["rect"].y1 for x in left))
        right_range = (min(x["rect"].y0 for x in right), max(x["rect"].y1 for x in right))
        shared_height = min(left_range[1], right_range[1]) - max(left_range[0], right_range[0])
        if shared_height >= 10 and max(i["rect"].width for i in left) >= width * 0.13 and max(i["rect"].width for i in right) >= width * 0.13:
            return middle
    return None


def reading_order(items: list[dict], width: float) -> tuple[list[dict], bool]:
    cut = column_cut([i for i in items if i["kind"] == "text" and not CAPTION.match(i["text"])], width)
    sequence = sorted(items, key=lambda i: (round(i["rect"].y0, 1), i["rect"].x0))
    if cut is None:
        return sequence, False
    ordered = []
    band = []
    tail = []
    for item in sequence:
        rect = item["rect"]
        if item.get("at_bottom"):
            tail.append(item)
            continue
        if rect.x0 < cut < rect.x1 or item.get("title_barrier"):
            ordered.extend(sorted(band, key=lambda i: (i["rect"].x0 >= cut, i["rect"].y0, i["rect"].x0)))
            band.clear()
            ordered.append(item)
        else:
            band.append(item)
    ordered.extend(sorted(band, key=lambda i: (i["rect"].x0 >= cut, i["rect"].y0, i["rect"].x0)))
    return ordered + tail, True


def table_geometry(table: Any, page: fitz.Page) -> list[list[dict]] | None:
    occupied = set()
    rows = []
    if table.row_count < 2 or table.col_count < 2 or table.row_count * table.col_count > 15000:
        return None
    rects = [fitz.Rect(c) for row in table.rows for c in row.cells if c is not None]
    if not rects:
        return None

    def edges(values: list[float]) -> list[float]:
        grouped = []
        for value in sorted(values):
            if not grouped or value - grouped[-1] > 1.8:
                grouped.append(value)
        return grouped

    xs = edges([v for r in rects for v in (r.x0, r.x1)])
    ys = edges([v for r in rects for v in (r.y0, r.y1)])
    if len(xs) != table.col_count + 1 or len(ys) != table.row_count + 1:
        return None

    def nearest(points: list[float], value: float) -> int:
        return min(range(len(points)), key=lambda i: abs(points[i] - value))

    for row_idx, row in enumerate(table.rows):
        row_cells = []
        for cell in row.cells:
            if cell is None:
                continue
            rect = fitz.Rect(cell)
            c, c_end = nearest(xs, rect.x0), nearest(xs, rect.x1)
            r, r_end = nearest(ys, rect.y0), nearest(ys, rect.y1)
            covered = {(i, j) for i in range(r, r_end) for j in range(c, c_end)}
            if r != row_idx or not covered or occupied & covered:
                return None
            occupied |= covered
            row_cells.append({"row": r, "col": c, "rowspan": r_end - r, "colspan": c_end - c,
                              "text": page.get_textbox(rect).strip(), "rect": rect})
        rows.append(sorted(row_cells, key=lambda cell: cell["col"]))
    return rows if len(occupied) == table.row_count * table.col_count else None


def grid_boundary(drawing: dict, observed: fitz.Rect, rows: int, cols: int) -> fitz.Rect | None:
    xs, ys = set(), set()
    for item in drawing["items"]:
        if item[0] == "re":
            xs.update((round(item[1].x0, 1), round(item[1].x1, 1)))
            ys.update((round(item[1].y0, 1), round(item[1].y1, 1)))
        elif item[0] == "l" and abs(item[1].x - item[2].x) <= 0.5:
            xs.add(round(item[1].x, 1))
        elif item[0] == "l" and abs(item[1].y - item[2].y) <= 0.5:
            ys.add(round(item[1].y, 1))
        else:
            return None
    rect = fitz.Rect(drawing["rect"])
    if len(xs) == cols + 1 and len(ys) == rows + 1 and inside(observed, rect + (-1, -1, 1, 1), 0.98):
        return rect
    return None


def table_candidates(page: fitz.Page, drawings: list[dict], mode: str) -> tuple[list[dict], list[str]]:
    grid = 0
    for drawing in drawings:
        for entry in drawing["items"]:
            if entry[0] == "re":
                grid += 4
            elif entry[0] == "l" and (abs(entry[1].x - entry[2].x) < 1 or abs(entry[1].y - entry[2].y) < 1):
                grid += 1
    if mode == "off" or (mode == "auto" and grid < 5):
        return [], []
    found = []
    issues = []
    try:
        candidates = page.find_tables(paths=drawings).tables
    except (RuntimeError, ValueError, IndexError) as error:
        return [], [f"Table detection failed: {error}"]
    for table in candidates:
        rect = fitz.Rect(table.bbox)
        geometry = table_geometry(table, page)
        if geometry is None:
            issues.append(f"Unresolved table geometry at {box(rect)}")
            continue
        bounds = next((bound for drawing in drawings
                       if (bound := grid_boundary(drawing, rect, table.row_count, table.col_count)) is not None), None)
        if bounds is not None:
            rect = bounds
            for row in geometry:
                for cell in row:
                    cell_rect = cell["rect"]
                    if cell["col"] == 0:
                        cell_rect.x0 = bounds.x0
                    if cell["row"] == 0:
                        cell_rect.y0 = bounds.y0
                    if cell["col"] + cell["colspan"] == table.col_count:
                        cell_rect.x1 = bounds.x1
                    if cell["row"] + cell["rowspan"] == table.row_count:
                        cell_rect.y1 = bounds.y1
                    cell["text"] = page.get_textbox(cell_rect).strip()
        populated_cols = {c["col"] for row in geometry for c in row if c["text"]}
        if any(not row for row in geometry) or len(populated_cols) < 2:
            issues.append(f"Ambiguous table columns at {box(rect)}")
            continue
        for index in range(table.col_count):
            if not any(c["col"] <= index < c["col"] + c["colspan"] and c["text"] for row in geometry for c in row):
                issues.append(f"Check empty table column {index + 1} at {box(rect)}")
        found.append({"kind": "table", "rect": rect, "rows": geometry,
                      "cols": table.col_count, "text": "", "captions": []})
    return found, issues


def art_regions(page: fitz.Page, images: list[dict], drawings: list[dict], tables: list[dict]) -> list[dict]:
    canvas = page.rect * page.derotation_matrix
    results = []
    for item in images:
        rect = fitz.Rect(item["bbox"]) & canvas
        if not rect.is_empty and min(rect.width, rect.height) >= 3:
            results.append({"kind": "figure", "rect": rect, "source": "raster", "xref": item.get("xref", 0), "text": "", "captions": []})
    shapes = []
    for item in drawings:
        rect = fitz.Rect(item["rect"]) & canvas
        if rect.is_empty or min(rect.width, rect.height) < 2 or rect.get_area() > canvas.get_area() * 0.94:
            continue
        if any(inside(rect, table["rect"], 0.75) for table in tables):
            continue
        if any(inside(rect, image["rect"], 0.88) for image in results):
            continue
        padding = max(1.5, (item.get("width") or 0) / 2 + 1)
        shapes.append((rect + (-padding, -padding, padding, padding)) & canvas)
    groups = []
    for rect in sorted(shapes, key=lambda r: (r.y0, r.x0)):
        close = [prior for prior in groups if not ((prior + (-5, -5, 5, 5)) & rect).is_empty]
        for prior in close:
            groups.remove(prior)
            rect |= prior
        groups.append(rect)
    for rect in groups:
        if rect.width >= 15 and rect.height >= 10 and rect.get_area() >= 240:
            results.append({"kind": "figure", "rect": rect, "source": "vector", "xref": 0, "text": "", "captions": []})
    return results


def attach_captions(items: list[dict]) -> list[dict]:
    visual = [item for item in items if item["kind"] in {"figure", "table"}]
    attached = set()
    for item in items:
        if item["kind"] != "text" or not (label := CAPTION.match(item["text"])):
            continue
        kind = "table" if label.group(1).lower() == "table" else "figure"
        a = item["rect"]
        nearby = []
        for candidate in visual:
            b = candidate["rect"]
            if candidate["kind"] != kind or min(a.x1, b.x1) - max(a.x0, b.x0) <= 0:
                continue
            distance = min(abs(a.y0 - b.y1), abs(b.y0 - a.y1))
            if distance <= 82:
                nearby.append((distance, abs(a.x0 - b.x0), candidate))
        if nearby:
            chosen = min(nearby, key=lambda x: x[:2])[2]
            chosen["captions"].append(item)
            attached.add(id(item))
    return [item for item in items if id(item) not in attached]


def add_piece(node: ET._Element, value: str, tag: str | None = None) -> None:
    value = "".join(c for c in value if c in "\t\n\r" or ord(c) >= 32 and not 0xD800 <= ord(c) <= 0xDFFF and ord(c) not in (0xFFFE, 0xFFFF))
    if tag:
        ET.SubElement(node, tag).text = value
    elif len(node):
        node[-1].tail = (node[-1].tail or "") + value
    else:
        node.text = (node.text or "") + value


def set_text(node: ET._Element, value: str) -> None:
    for index, line in enumerate(value.split("\n")):
        if index:
            ET.SubElement(node, "br")
        add_piece(node, line)



def link_target(value: str) -> str | None:
    if not value or any(char.isspace() or ord(char) < 32 for char in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and not url.username and not url.password:
            return value
    except ValueError:
        pass
    return None


def format_piece(node, value: str, tags: list[tuple[str, dict]]) -> None:
    if not value:
        return
    if not tags or not value.strip():
        add_piece(node, value)
        return
    # Keep unrelated spacing outside the formatted range.
    clean = value.strip()
    start = value.index(clean)
    add_piece(node, value[:start])
    current = node
    for tag, attrs in tags:
        last = current[-1] if len(current) else None
        if last is None or last.tail or last.tag != tag or last.attrib != attrs:
            last = ET.SubElement(current, tag, **attrs)
        current = last
    add_piece(current, clean)
    add_piece(node, value[start + len(clean):])


def append_formula(node, equation: dict, page_number: int, image=None, *, display: bool = False) -> None:
    attrs = {"data-ref": f"p{page_number:06d}-{equation['ref']}", "data-formula": equation["alt"]}
    if display:
        attrs["data-display"] = "block"
    if equation["native"]:
        ET.SubElement(node, "span", {"class": "source-math", **attrs}).text = equation["native"]
    elif image is not None:
        ET.SubElement(node, "img", {"class": "source-math-image", "alt": equation["alt"],
                      **attrs, **image(equation)})
    else:
        ET.SubElement(node, "span", {"class": "formula-preview", **attrs}).text = equation["alt"]


def text_html(node: ET._Element, block: dict, *, structured: bool = True,
              links=(), image=None, page_number: int = 0) -> None:
    strip_label = node.get("data-label")
    for n, line in enumerate(block["lines"]):
        if n:
            add_piece(node, " ")
        spans = line["spans"]
        visible_spans = [span for span in spans if span["text"]]
        if not visible_spans:
            continue
        baseline = max(visible_spans, key=lambda span: (float(span["size"]), len(span["text"])))
        match = LABEL.match("".join(span["text"] for span in spans)) if n == 0 and strip_label else None
        remove = match.end() if match else 0
        for span in spans:
            if "formula" in span:
                append_formula(node, span["formula"], page_number, image)
                continue
            value = span["text"]
            if remove:
                offset = min(len(value), remove)
                value = value[offset:]
                remove -= offset
            flags = span["flags"]
            offset = span["origin"][1] - baseline["origin"][1]
            smaller = span["size"] < baseline["size"] * 0.9
            script = ("sup" if flags & fitz.TEXT_FONT_SUPERSCRIPT or smaller and offset < -1.5 else
                      "sub" if smaller and offset > 1.5 else None)
            tags = []
            if structured:
                area = fitz.Rect(span["bbox"])
                href = next((uri for rect, uri in links if inside(area, rect, .66)), None)
                if href is None and value.strip():
                    link_label = value.strip()
                    if URL_LABEL.fullmatch(link_label):
                        href = next((uri for rect, uri in links if not (area & rect).is_empty
                                     and uri.removeprefix("https://").removeprefix("http://").rstrip("/")
                                     == link_label.rstrip("/")), None)
                if href:
                    tags.append(("a", {"href": href}))
                if bold(span) and node.tag not in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                    tags.append(("strong", {}))
                if italic(span):
                    tags.append(("em", {}))
            if script:
                tags.append((script, {}))
            format_piece(node, value, tags)


def body_size(doc: fitz.Document) -> float:
    sizes = Counter()
    stride = max(1, len(doc) // 24)
    for i in range(0, len(doc), stride):
        for block in text_blocks(doc[i]):
            for line in block["lines"]:
                for span in line["spans"]:
                    sizes[round(span["size"], 1)] += len(span["text"])
    return sizes.most_common(1)[0][0] if sizes else 11.0


def raster_clip(page: fitz.Page, rect: fitz.Rect, dpi: int) -> tuple[bytes, list[int]]:
    rendering_rect = (rect * page.rotation_matrix) & page.rect
    result = page.get_pixmap(clip=rendering_rect, dpi=dpi, colorspace=fitz.csRGB, alpha=False, annots=False)
    if not result.width or not result.height:
        raise TranslationError("A figure crop was empty")
    return result.tobytes("png"), [result.width, result.height]


def classify_text(item: dict, size: float, page: fitz.Page) -> tuple[str, str]:
    text = item["text"]
    fonts = [span["size"] for line in item["block"]["lines"] for span in line["spans"] if span["text"].strip()]
    median = statistics.median(fonts) if fonts else size
    if len(text) <= 145 and (HEADING.match(text) or median >= size * 1.28):
        head = "h1" if re.match(r"^(chapter|appendix|index|glossary|contents)\b", text, re.I) or median >= size * 1.6 else "h2"
        if re.match(r"^\d+\.\d+\.\d+", text):
            head = "h3"
        return head, ""
    if len(text) <= 165 and MATH_LINE.fullmatch(text):
        return "p", "formula"
    if CAPTION.match(text):
        return "p", "unanchored-caption"
    if re.match(r"^\s*[\u2022\u25aa\u25cf]\s+", text):
        return "p", "list-item"
    if median <= size * 0.82 and item["rect"].y0 > page.rect.height * 0.78:
        return "p", "footnote"
    return "p", "body"


def extract(pdf: Path, workspace: Path, config: dict, *, materialize: bool,
            progress: Callable[[dict], None] | None = None, selected: set[int] | None = None) -> dict:
    options = config["pdf"]
    pages = []
    nodes = []
    figures = {}
    inline_assets = {}
    cut_seconds = 0.0
    tessdata = resolve_tessdata(workspace, options)
    ocr_directory_ready = False
    with document(pdf) as doc:
        toc = [{"level": l, "title": t, "page": p} for l, t, p in doc.get_toc()
               if isinstance(p, int) and 1 <= p <= len(doc)]
        size = body_size(doc)
        structured = options.get("layout", "structured") == "structured"
        equation_index = tagged_formulas(doc) if structured else {}
        marks = {entry["page"]: entry["title"] for entry in reversed(toc) if entry["level"] == 1}
        current_chapter = "Front matter"
        for page in doc:
            page_number = page.number + 1
            current_chapter = marks.get(page_number, current_chapter)
            if selected is not None and page_number not in selected:
                continue
            blocks = text_blocks(page, glyphs=page.xref in equation_index)
            images = page.get_image_info(xrefs=materialize)
            drawings = page.get_drawings()
            image_count, drawing_count = len(images), len(drawings)
            issues = []
            blockers = []
            length = sum(len(block_text(block)) for block in blocks)
            coverage = max((fitz.Rect(image["bbox"]).get_area() for image in images), default=0) / page.rect.get_area()
            kind = "native" if length else "image" if images or drawings else "blank"
            wide_raster = coverage >= 0.52
            if length < 24 and wide_raster:
                kind = "scan_candidate"
                if options["ocr"] == "auto":
                    try:
                        if not ocr_directory_ready:
                            tessdata = ocr_runtime_dir(tessdata, options)
                            ocr_directory_ready = True
                        tex = page.get_textpage_ocr(language=options["ocr_language"], dpi=options["ocr_dpi"],
                                                   full=True, tessdata=str(tessdata) if tessdata else None)
                        recognized = text_blocks(page, tex)
                        if recognized:
                            blocks = recognized
                            kind = "ocr"
                        else:
                            blockers.append("OCR returned no text for an image-dominant page")
                    except Exception as error:
                        blockers.append(f"OCR could not run: {error}")
                else:
                    blockers.append("Image-dominant page needs OCR or source confirmation")
            tables, uncertainty = table_candidates(page, drawings, options["tables"])
            issues.extend(uncertainty)
            if any("Unresolved" in issue or "failed" in issue or "Ambiguous" in issue for issue in uncertainty):
                blockers.extend(uncertainty)
            equation_bounds = []
            canvas = page.rect * page.derotation_matrix
            for item in equation_index.get(page.xref, ()):
                rect = item["rect"] * page.transformation_matrix
                if rect.is_empty or not inside(rect, canvas, .9):
                    issues.append(f"Check tagged formula bounds at {box(rect)}")
                    continue
                if any(inside(rect, table["rect"]) for table in tables):
                    blockers.append(f"Tagged formula needs review inside table at {box(rect)}")
                    continue
                if rect.width <= .8 * canvas.width and rect.height <= 145:
                    equation_bounds.append(item | {"rect": rect & canvas})
            candidate_art = [item["rect"] + (-1.5, -1.5, 1.5, 1.5) for item in equation_bounds]
            issues.extend(f"Verify formula p{page_number:06d}-{item['ref']} at {box(item['rect'])}"
                          for item in equation_bounds if not item["native"])
            if candidate_art:
                def outside_equations(rect):
                    return not any(inside(fitz.Rect(rect), area, 0.8) for area in candidate_art)

                images = [item for item in images if outside_equations(item["bbox"])]
                drawings = [item for item in drawings if outside_equations(item["rect"])]
            art = art_regions(page, images, drawings, tables)
            if kind == "ocr":
                for visual in art:
                    if visual["source"] == "raster" and visual["rect"].get_area() >= page.rect.get_area() * 0.52:
                        visual["source"] = "scan-page"
            text_items = []
            for block in blocks:
                rect = fitz.Rect(block["bbox"])
                text = block_text(block)
                fonts = [span["size"] for line in block["lines"] for span in line["spans"] if span["text"].strip()]
                representative = statistics.median(fonts) if fonts else size
                is_footer = rect.y0 >= page.rect.height * 0.83 and representative <= size * 0.9
                is_title = representative >= size * 1.45 and rect.y0 < page.rect.height * 0.2
                text_items.append({"kind": "text", "rect": rect, "block": block, "text": text,
                                   "at_bottom": is_footer, "title_barrier": is_title})
            outside = [item for item in text_items if not any(inside(item["rect"], table["rect"]) for table in tables)]
            outside_ids = {id(item) for item in outside}
            for item in text_items:
                if id(item) in outside_ids:
                    continue
                container = next(table for table in tables if inside(item["rect"], table["rect"]))
                for line in item["block"]["lines"]:
                    for span in line["spans"]:
                        if span["text"].strip() and not any(
                            inside(fitz.Rect(span["bbox"]), cell["rect"], 0.51)
                            for row in container["rows"] for cell in row
                        ):
                            blockers.append(f"Text outside assigned table cells at {box(fitz.Rect(span['bbox']))}")
            if structured:
                rebuilt, display = paragraphs([item["block"] for item in outside], equation_bounds, size)
                outside = []
                for block in rebuilt:
                    rect = fitz.Rect(block["bbox"])
                    font_sizes = [span["size"] for line in block["lines"] for span in line["spans"] if span["text"].strip()]
                    representative = statistics.median(font_sizes) if font_sizes else size
                    outside.append({"kind": "text", "rect": rect, "block": block, "text": block_text(block),
                                    "at_bottom": rect.y0 >= page.rect.height * .83 and representative <= size * .9,
                                    "title_barrier": representative >= size * 1.45 and rect.y0 < page.rect.height * .2})
                outside.extend({"kind": "equation", "rect": item["rect"], "equation": item} for item in display)
            links = []
            if structured:
                links = [(fitz.Rect(item["from"]), uri) for item in page.get_links()
                         if item.get("kind") == fitz.LINK_URI and (uri := link_target(item.get("uri", "")))]

            def materialize_formula(formula):
                nonlocal cut_seconds
                now = time.monotonic()
                rect = formula["rect"]
                raw, pixels = raster_clip(page, rect, max(220, options["dpi"]))
                sha = digest(raw)
                asset = f"assets/{sha}.png"
                if not (workspace / asset).exists():
                    write(workspace / asset, raw)
                inline_assets[asset] = sha
                cut_seconds += time.monotonic() - now
                return {"src": asset, "data-sha256": sha, "data-width-pt": str(round(rect.width, 3)),
                        "data-height-pt": str(round(rect.height, 3))}

            image_callback = materialize_formula if materialize else None
            items, columns = reading_order(attach_captions(outside + tables + art),
                                           (page.rect * page.derotation_matrix).width)
            page_nodes = []
            for index, item in enumerate(items, 1):
                id_ = f"source-p{page_number:06d}-{index:04d}"
                rect = item["rect"]
                attributes = {"id": id_, "data-page": str(page_number)}
                if item["kind"] == "text":
                    tag, css = classify_text(item, size, page)
                    if tag == "h1" and (not toc or re.match(r"^(chapter|appendix)\b", item["text"], re.I)):
                        current_chapter = marks.get(page_number, item["text"])
                    marker = LABEL.match(item["text"]) if structured and tag == "p" and css in {"body", "list-item"} else None
                    if marker and item["text"][marker.end():].strip():
                        css = "list-item"
                        attributes["data-label"] = marker["label"]
                        attributes["data-list-x"] = str(round(rect.x0, 1))
                    if css:
                        attributes["class"] = css
                    element = ET.Element(tag, attributes)
                    text_html(element, item["block"], structured=structured, links=links,
                              image=image_callback, page_number=page_number)
                    if css == "unanchored-caption":
                        issues.append(f"Caption {id_} has no confident asset association")
                elif item["kind"] == "equation":
                    element = ET.Element("p", attributes | {"class": "tagged-equation"})
                    append_formula(element, item["equation"], page_number, image_callback, display=True)
                elif item["kind"] == "table":
                    element = ET.Element("table", attributes | {"data-cols": str(item["cols"])})
                    for caption_id, caption in enumerate(item["captions"], 1):
                        sub = ET.SubElement(element, "caption", id=f"{id_}-cap{caption_id}")
                        text_html(sub, caption["block"], structured=structured, links=links)
                    for row_id, row in enumerate(item["rows"]):
                        tr = ET.SubElement(element, "tr")
                        for cell in row:
                            attrs = {"id": f"{id_}-r{row_id + 1}c{cell['col'] + 1}", "data-col": str(cell["col"])}
                            if cell["rowspan"] > 1:
                                attrs["rowspan"] = str(cell["rowspan"])
                            if cell["colspan"] > 1:
                                attrs["colspan"] = str(cell["colspan"])
                            sub = ET.SubElement(tr, "th" if row_id == 0 else "td", attrs)
                            set_text(sub, cell["text"])
                else:
                    element = ET.Element("figure", attributes)
                    fig = {"id": id_, "page": page_number, "bbox": box(rect),
                           "origin": item["source"], "xref": item["xref"], "chapter": current_chapter,
                           "neighbor_ids": [], "caption_ids": []}
                    if materialize:
                        start = time.monotonic()
                        data, pixels = raster_clip(page, rect, options["dpi"])
                        sha = digest(data)
                        asset = workspace / "assets" / (sha + ".png")
                        if not asset.exists():
                            write(asset, data)
                        fig |= {"path": relative(workspace, asset), "html_path": f"assets/{id_}.png",
                                "sha256": sha, "pixels": pixels, "dpi": options["dpi"]}
                        cut_seconds += time.monotonic() - start
                        ET.SubElement(element, "img", src=fig["html_path"], alt="")
                    for caption_id, caption in enumerate(item["captions"], 1):
                        caption_key = f"{id_}-cap{caption_id}"
                        sub = ET.SubElement(element, "figcaption", id=caption_key)
                        text_html(sub, caption["block"], structured=structured, links=links)
                        fig["caption_ids"].append(caption_key)
                    if materialize and options["translate_image_labels"] and item["source"] != "scan-page":
                        ET.SubElement(element, "p", id=f"{id_}-labels", **{"class": "image-labels"})
                    figures[id_] = fig
                page_nodes.append({"id": id_, "page": page_number, "bbox": box(rect), "chapter": current_chapter,
                                   "tag": element.tag, "html": xml(element), "text": words(element)})
            for i, node in enumerate(page_nodes):
                if node["id"] in figures:
                    figures[node["id"]]["neighbor_ids"] = [
                        other["id"] for other in page_nodes[max(0, i - 1):i + 2] if other is not node
                    ]
            nodes.extend(page_nodes)
            record = {"page": page_number, "label": page.get_label() or str(page_number), "chapter": current_chapter,
                      "kind": kind, "columns": 2 if columns else 1, "original_text_blocks": len(blocks),
                      "source_chars": sum(len(block_text(b)) for b in blocks),
                      "image_objects": image_count, "drawing_paths": drawing_count, "tables": len(tables),
                      "node_ids": [node["id"] for node in page_nodes], "issues": list(dict.fromkeys(issues)),
                      "blockers": list(dict.fromkeys(blockers))}
            pages.append(record)
            if progress:
                progress(record)
    return {"pages": pages, "toc": toc, "nodes": nodes, "figures": figures, "inline_assets": inline_assets,
            "image_seconds": round(cut_seconds, 6)}
