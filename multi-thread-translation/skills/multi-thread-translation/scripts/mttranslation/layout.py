from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

import pymupdf as fitz

from .maths import MATH_ALT, formula_label

LABEL = re.compile(r"^\s*(?P<label>[•▪●◦○‣]|(?:[0-9]{1,3}|[a-zA-Z]|[ivxlcdmIVXLCDM]{2,6})[.)])(?:\s+|$)")
FONT_BOLD = re.compile(r"bold|semibold|demi|black|heavy", re.IGNORECASE)
FONT_ITALIC = re.compile(r"italic|oblique", re.IGNORECASE)
URL_LABEL = re.compile(r"(?:https?://)?[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}(?:[/#?]\S*)?")
END_OF_SENTENCE = re.compile(r'[.!?。！？]["”’)]*$')


def bold(span: dict) -> bool:
    return bool(span["flags"] & fitz.TEXT_FONT_BOLD or FONT_BOLD.search(span.get("font", "")))


def italic(span: dict) -> bool:
    return bool(span["flags"] & fitz.TEXT_FONT_ITALIC or FONT_ITALIC.search(span.get("font", "")))


def tagged_formulas(doc: fitz.Document) -> dict[int, list[dict]]:
    """Read formula evidence from marked PDF objects once, indexed by page xref."""
    if doc.xref_get_key(doc.pdf_catalog(), "StructTreeRoot")[0] == "null":
        return {}
    found = defaultdict(list)
    for xref in range(1, doc.xref_length()):
        try:
            _, role = doc.xref_get_key(xref, "S")
            if role not in {"/Formula", "/Figure"}:
                continue
            alt_kind, alt = doc.xref_get_key(xref, "Alt")
            if alt_kind != "string":
                alt_kind, alt = doc.xref_get_key(xref, "ActualText")
            if alt_kind != "string":
                continue
            alt = " ".join(alt.split())
            native = formula_label(alt)
            if role != "/Formula" and native is None and not MATH_ALT.search(alt):
                continue
            page_kind, page = doc.xref_get_key(xref, "Pg")
            box_kind, box = doc.xref_get_key(xref, "A/BBox")
            if page_kind != "xref" or box_kind != "array":
                continue
            rect = fitz.Rect([float(value) for value in box.strip("[]").split()])
            if rect.is_empty or rect.is_infinite:
                continue
            mcid_kind, mcid = doc.xref_get_key(xref, "K")
            rid = f"m{mcid}" if mcid_kind == "int" else f"x{xref}"
            found[int(page.split()[0])].append(
                {"alt": alt, "native": native, "rect": rect, "ref": rid, "xref": xref}
            )
        except (RuntimeError, TypeError, ValueError):
            continue
    return dict(found)


@dataclass
class Line:
    spans: list[dict]
    rect: fitz.Rect
    baseline: float
    size: float
    block: int
    horizontal: bool

    @property
    def text(self) -> str:
        return "".join(span["text"] for span in self.spans if "formula" not in span).strip()

    @property
    def has_formula(self) -> bool:
        return any("formula" in span for span in self.spans)

    def join(self, other: Line) -> None:
        self.rect |= other.rect
        self.spans.extend(other.spans)
        self.spans.sort(key=lambda span: span["bbox"][0])


def _lines(blocks: list[dict]) -> list[Line]:
    result = []
    for index, block in enumerate(blocks):
        for line in block["lines"]:
            spans = [dict(span) for span in line["spans"] if span["text"]]
            visible = [span for span in spans if span["text"].strip()]
            if not visible:
                continue
            typical = max(visible, key=lambda span: (span["size"], len(span["text"])))
            direction = line.get("dir", (1, 0))
            result.append(Line(spans, fitz.Rect(line["bbox"]), typical["origin"][1],
                               typical["size"], index, direction[0] >= .99))
    return result


def _fit_formula(formula: dict, lines: list[Line]) -> tuple[Line | None, bool]:
    rect = formula["rect"]
    choices = []
    covered = False
    for line in lines:
        if not line.horizontal or not .3 * line.size <= rect.height <= 3.1 * line.size:
            continue
        overlap_y = min(line.rect.y1, rect.y1) - max(line.rect.y0, rect.y0)
        if overlap_y < .46 * min(rect.height, line.rect.height):
            continue
        distance = min(abs(rect.x0 - line.rect.x1), abs(line.rect.x0 - rect.x1))
        overlap_x = min(line.rect.x1, rect.x1) - max(line.rect.x0, rect.x0)
        if overlap_x > max(1.2, .40 * rect.width):
            # Text extraction can bridge vector formulas with synthetic spaces.
            # Only non-space glyph geometry can show that the formula is already text.
            chars = [char for span in line.spans for char in span.get("chars", ()) if not char["c"].isspace()]
            if not chars:
                covered = True
                continue
            if any(rect.x0 + .3 <= (char["bbox"][0] + char["bbox"][2]) / 2 <= rect.x1 - .3 for char in chars):
                covered = True
                continue
            distance = 0
        if distance <= max(2, .38 * line.size):
            center = (rect.y0 + rect.y1) / 2
            score = abs(center - (line.baseline - .32 * line.size)) / line.size + distance / line.size
            choices.append((score, line))
    if covered:
        return None, True
    return (min(choices, key=lambda item: item[0])[1] if choices else None), False


def _put_formula(line: Line, formula: dict) -> None:
    rect = formula["rect"]
    mid = (rect.x0 + rect.x1) / 2
    pieces = []
    for span in line.spans:
        chars = span.get("chars")
        if not chars or not span["bbox"][0] < mid < span["bbox"][2]:
            pieces.append(span)
            continue
        for before in (True, False):
            chosen = [
                char for char in chars
                if ((char["bbox"][0] + char["bbox"][2]) / 2 < mid) == before
            ]
            if not chosen:
                continue
            bounds = fitz.Rect()
            for char in chosen:
                bounds |= fitz.Rect(char["bbox"])
            value = "".join(char["c"] for char in chosen)
            pieces.append(span | {"chars": chosen, "text": value, "bbox": tuple(bounds)})
    pieces.append({"formula": formula, "text": "", "bbox": tuple(rect), "size": line.size})
    line.spans = sorted(pieces, key=lambda span: span["bbox"][0])
    line.rect |= rect


def _coalesce(lines: list[Line]) -> list[Line]:
    ordered = sorted(lines, key=lambda line: (round(line.baseline, 1), line.rect.x0))
    rows = []
    for line in ordered:
        # Treat only nearby pieces on the same baseline as a single line.
        matched = False
        for prior in reversed(rows):
            if line.baseline - prior.baseline > 1.9:
                break
            gap = max(line.rect.x0 - prior.rect.x1, prior.rect.x0 - line.rect.x1)
            related = prior.block == line.block or prior.has_formula or line.has_formula
            prior_marker = LABEL.fullmatch(prior.text)
            if (line.horizontal and prior.horizontal and -.2 <= gap <= .62 * min(prior.size, line.size)
                    and (related or prior_marker)):
                prior.join(line)
                matched = True
                break
        if not matched:
            rows.append(line)
    return rows


def _continues(previous: list[Line], line: Line, body_size: float) -> bool:
    first, last = previous[0], previous[-1]
    gap = line.baseline - last.baseline
    if not last.horizontal or not line.horizontal or not .35 * last.size < gap <= 1.62 * last.size:
        return False
    if LABEL.match(line.text):
        return False
    if abs(last.size - line.size) > max(1, .16 * last.size):
        return False
    if match := LABEL.match(first.text):
        visible = [span for span in first.spans if span["text"].strip()]
        marker = match["label"]
        if len(visible) > 1 and visible[0]["text"].strip() == marker:
            content_x = visible[1]["bbox"][0]
        else:
            content_x = first.rect.x0 + first.size * (.43 * len(marker) + .45)
        return abs(line.rect.x0 - content_x) <= max(4.5, first.size * .45)
    if URL_LABEL.fullmatch(line.text) and END_OF_SENTENCE.search(last.text):
        return False
    if first.block == line.block:
        return min(first.rect.x1, line.rect.x1) > max(first.rect.x0, line.rect.x0)
    # Headings often have a separate PDF block for each centered line.
    centered = abs((first.rect.x0 + first.rect.x1) - (line.rect.x0 + line.rect.x1)) <= 9
    same_left = abs(first.rect.x0 - line.rect.x0) <= 3
    if not END_OF_SENTENCE.search(last.text) and (centered or same_left) and re.match(r"^[a-z]", line.text):
        return True
    left = next((span for span in first.spans if span["text"].strip()), None)
    right = next((span for span in line.spans if span["text"].strip()), None)
    return bool(
        first.size >= 1.32 * body_size and (centered or same_left) and left and right
        and bold(left) and bold(right) and not END_OF_SENTENCE.search(last.text)
    )


def paragraphs(blocks: list[dict], equations: list[dict], body_size: float) -> tuple[list[dict], list[dict]]:
    lines = _lines(blocks)
    display = []
    for formula in equations:
        line, already_text = _fit_formula(formula, lines)
        if already_text:
            continue
        if line is None:
            display.append(formula)
            continue
        _put_formula(line, formula)
    rows = _coalesce(lines)
    grouped = []
    for line in rows:
        # Use the closest matching previous row. Consecutive rows of two columns
        # can interleave in PDF order, so an unrelated column is not a barrier.
        group = next((group for group in reversed(grouped[-8:])
                      if _continues(group, line, body_size)), None)
        if group is None:
            grouped.append([line])
        else:
            group.append(line)
    output = []
    for group in grouped:
        rect = fitz.Rect()
        for line in group:
            rect |= line.rect
        output.append({"bbox": tuple(rect), "lines": [
            {"bbox": tuple(line.rect), "spans": line.spans} for line in group
        ]})
    return output, display
