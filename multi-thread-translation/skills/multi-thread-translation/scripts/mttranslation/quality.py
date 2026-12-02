from __future__ import annotations

import html
import json
import re
import tomllib
import unicodedata
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path

from lxml import etree as ET

from .common import TranslationError, file_hash, read_json, within
from .pdf import link_target, words

ENTITY = re.compile(r"&([A-Za-z][A-Za-z0-9]+);")
VALUE = re.compile(
    r"(?<![A-Za-z0-9_])([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[+-]?\.\d+)"
    r"(?:\s*(?:[eE]([+-]?\d+)|[×x·]\s*10\s*(?:\^\s*)?([+-]?\d+)))?"
    r"(?:\s*(%|°[CF]|(?:mL|ml|µL|μL|mmol|mol|[kMGT]?Hz|MPa|kPa|Pa|mAh|kWh|kJ|J|mV|V|mA|A|kg|mg|g|km|cm|mm|µm|μm|nm|mL|L|m|ps|ms|s|min|h|K|N|W|Ω)"
    r"(?:[²³23])?(?:[/·](?:m|s|mol|kg|cm|L)\d*)?)(?![A-Za-z]))?"
)
MATH_TOKEN = re.compile(r"[\u0370-\u03ff]|(?:<=|>=|!=|≤|≥|≠|≈|≡|±|⇌|→|←|∫|∑|√|∞|∂|∇|≪|≫|<|>)"
                        r"|(?<![A-Za-z])(?:[A-Z][a-z]?\d+)+(?:[A-Z][a-z]?\d*)*(?![A-Za-z])")
LEAF = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "caption", "figcaption", "td", "th", "li"}
FENCED = re.compile(r"^\s*[\x60]{3}(?:html|json|xml)?[ \t]*\r?\n(.*?)\r?\n[\x60]{3}\s*$", re.S | re.I)


def unfence(value: str) -> str:
    value = value.lstrip("\ufeff").strip()
    wrapped = FENCED.fullmatch(value)
    return wrapped.group(1).strip() if wrapped else value


def strict(value: str) -> ET._Element:
    value = unfence(value)
    if len(value) > 24_000_000 or re.search(r"<\s*!|<\s*\?", value):
        raise TranslationError("Fragment contains unsupported declarations or is too large")

    def replace(match: re.Match) -> str:
        key = match[1]
        if key in {"amp", "lt", "gt", "quot", "apos"}:
            return match[0]
        if key + ";" not in html.entities.html5:
            return match[0]
        return "".join(f"&#{ord(ch)};" for ch in html.entities.html5[key + ";"])

    parser = ET.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, recover=False)
    try:
        return ET.fromstring(ENTITY.sub(replace, value).encode("utf-8"), parser)
    except (ET.XMLSyntaxError, UnicodeError) as error:
        raise TranslationError(f"Invalid HTML fragment: {error}") from error


def number_text(element: ET._Element) -> str:
    text = []
    if element.text:
        text.append(element.text)
    for child in element:
        if child.tag == "sup":
            previous = "".join(text).rstrip()
            part = number_text(child)
            text.append(("^" if re.search(r"(?:[×x·]\s*10|[A-Za-z0-9])$", previous) else "") + part)
        elif child.tag == "br":
            text.append(" ")
        else:
            text.append(number_text(child))
        text.append(child.tail or "")
    return "".join(text)


def quantities(text: str) -> Counter:
    clean = unicodedata.normalize("NFKC", text).translate(str.maketrans("−–＋", "--+"))
    result = Counter()
    for found in VALUE.finditer(clean):
        try:
            value = Decimal(found[1].replace(",", ""))
            exponent = int(found[2] or found[3] or 0)
            if abs(exponent) > 100000:
                raise ValueError
        except (InvalidOperation, ValueError):
            result[found[0]] += 1
            continue
        sign, digits, offset = value.as_tuple()
        significant = list(digits)
        while len(significant) > 1 and significant[-1] == 0:
            significant.pop()
            offset += 1
        key = (sign if value else 0, tuple(significant), offset + exponent if value else 0,
               (found[4] or "").replace("μ", "µ").replace("ml", "mL"))
        result[key] += 1
    return result


def formula_signature(text: str) -> tuple[str, ...]:
    return tuple(MATH_TOKEN.findall(unicodedata.normalize("NFC", text)))


def read_terms(path: Path) -> list[dict]:
    if not path.is_file():
        raise TranslationError(f"Glossary does not exist: {path}")
    data = read_json(path) if path.suffix.lower() == ".json" else tomllib.loads(path.read_text(encoding="utf-8-sig"))
    terms = data if isinstance(data, list) else data.get("terms")
    if not isinstance(terms, list):
        raise TranslationError("Glossary requires a terms list")
    result = []
    for term in terms:
        if not isinstance(term, dict) or not all(isinstance(term.get(k), str) and term[k].strip() for k in ("source", "target")):
            raise TranslationError("Every glossary term needs nonempty source and target")
        forbidden = term.get("forbidden", [])
        if not isinstance(forbidden, list) or not all(isinstance(item, str) and item.strip() for item in forbidden):
            raise TranslationError(f"Invalid forbidden translations for {term['source']}")
        if not all(isinstance(term.get(k, ""), str) for k in ("domain", "context", "origin")):
            raise TranslationError(f"Invalid glossary scope for {term['source']}")
        if not isinstance(term.get("approved", True), bool):
            raise TranslationError("Glossary approved must be boolean")
        result.append({"source": term["source"].strip(), "target": term["target"].strip(),
                       "domain": term.get("domain", "").strip(), "context": term.get("context", "").strip(),
                       "origin": term.get("origin", "").strip(), "approved": term.get("approved", True),
                       "forbidden": forbidden})
    return result


def match_term(text: str, term: str) -> bool:
    return bool(re.search(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", text, re.I))


def active_terms(text: str, terms: list[dict], domain: str) -> list[dict]:
    selected = [term for term in terms if term["domain"].casefold() in {"", domain.casefold()} and match_term(text, term["source"])]
    return sorted(selected, key=lambda term: (-len(term["source"]), term["source"].casefold(), term["target"]))


def effective_terms(text: str, terms: list[dict]) -> list[dict]:
    hits = [term for term in terms if term["approved"] and match_term(text, term["source"]) and
            (not term["context"] or term["context"].casefold() in text.casefold())]
    selected = []
    for term in hits:
        similar = [other for other in hits if other["source"].casefold() == term["source"].casefold()]
        specificity = max((bool(t["context"]), bool(t["domain"])) for t in similar)
        preferred = [t for t in similar if (bool(t["context"]), bool(t["domain"])) == specificity]
        if term in preferred and len({t["target"] for t in preferred}) == 1:
            selected.append(term)
    return selected


def check(source: str, target: str, terms: list[dict], *, allow_legacy_punctuation: bool = False) -> dict:
    try:
        a, b = strict(source), strict(target)
    except TranslationError as error:
        return {"ok": False, "issues": [{"id": None, "code": "html", "message": str(error)}], "warnings": [], "visible_chars": 0}
    issues = []
    warnings = []

    def issue(id_: str | None, code: str, message: str) -> None:
        issues.append({"id": id_, "code": code, "message": message})

    a_ids = [element.attrib["id"] for element in a.iter() if "id" in element.attrib]
    b_ids = [element.attrib["id"] for element in b.iter() if "id" in element.attrib]
    if a_ids != b_ids or len(set(b_ids)) != len(b_ids):
        missing = sorted(set(a_ids) - set(b_ids))
        extra = sorted(set(b_ids) - set(a_ids))
        issue(None, "coverage", f"Alignment changed. Missing={missing[:12]}, extra={extra[:12]}")
    aa, bb = list(a.iter()), list(b.iter())
    if len(aa) != len(bb) or any((x.tag, x.attrib, len(x)) != (y.tag, y.attrib, len(y)) for x, y in zip(aa, bb)):
        issue(None, "structure", "HTML tags, order, or protected attributes differ from source")
    else:
        for orig, translated in zip(aa, bb):
            identifier = orig.get("id")
            if translated.tag not in LEAF | {"sup", "sub", "br", "strong", "em", "a", "span"}:
                if (translated.text or "").strip() or any((c.tail or "").strip() for c in translated):
                    issue(identifier, "structure", "Text outside aligned translatable nodes")
            if orig.tag in {"sup", "sub"} and words(orig).strip() != words(translated).strip():
                leaf = orig.getparent()
                while leaf is not None and not leaf.get("id"):
                    leaf = leaf.getparent()
                issue(leaf.get("id") if leaf is not None else None, "formula", "Subscript or superscript content changed")
            if orig.get("class") == "source-math" and words(orig) != words(translated):
                paragraph = next((parent for parent in orig.iterancestors() if parent.get("id")), None)
                issue(paragraph.get("id") if paragraph is not None else None, "formula",
                      f"Formula content changed: {orig.get('data-ref')}")
            if orig.tag == "a":
                label = words(orig).strip()
                uri = orig.get("href", "")
                if not link_target(uri):
                    issue(identifier, "link", "Invalid source hyperlink")
                elif label in {uri, uri.removeprefix("https://").removeprefix("http://")} and label != words(translated).strip():
                    paragraph = next((parent for parent in orig.iterancestors() if parent.get("id")), None)
                    issue(paragraph.get("id") if paragraph is not None else None, "link", "Visible source URL changed")
            if orig.tag in {"strong", "em", "a"} and words(orig).strip() and not words(translated).strip():
                paragraph = next((parent for parent in orig.iterancestors() if parent.get("id")), None)
                issue(paragraph.get("id") if paragraph is not None else None, "coverage", "Styled source text became empty")
            if orig.tag not in LEAF or not identifier:
                continue
            left, right = words(orig).strip(), words(translated).strip()
            if not left and orig.get("class") != "image-labels" and right:
                issue(identifier, "coverage", "A source-empty cell gained text")
            if left and not right:
                issue(identifier, "coverage", "Nonempty source node became empty")
            elif (not allow_legacy_punctuation and any(char.isalnum() for char in left)
                  and not any(char.isalnum() for char in right)):
                issue(identifier, "coverage", "Source wording was reduced to punctuation")
            if orig.get("class") == "image-labels":
                continue
            if quantities(number_text(orig)) != quantities(number_text(translated)):
                issue(identifier, "number", "Numeric values, units, or multiplicities differ")
            if formula_signature(left) != formula_signature(right) or (
                orig.get("class") == "formula" and re.sub(r"\s+", "", left) != re.sub(r"\s+", "", right)
            ):
                issue(identifier, "formula", "Protected expression or relation symbols changed")
            for term in effective_terms(left, terms):
                if term["target"].casefold() not in right.casefold():
                    issue(identifier, "glossary", f"Expected {term['source']} → {term['target']}")
                for forbidden in term["forbidden"]:
                    if forbidden.casefold() in right.casefold():
                        issue(identifier, "glossary", f"Forbidden term for {term['source']}: {forbidden}")
            if left == right and orig.get("class") != "formula" and len(re.findall(r"[a-zA-Z]{2,}", left)) >= 5:
                warnings.append({"id": identifier, "code": "unchanged_text", "message": "Review unchanged source wording"})
    return {"ok": not issues, "issues": issues, "warnings": warnings,
            "visible_chars": sum(len(words(node).strip()) for node in b.iter() if node.tag in LEAF and node.get("id")),
            "aligned_ids": len(b_ids)}


def check_images(work: Path, figures: dict, ids: list[str]) -> None:
    for id_ in ids:
        fig = figures[id_]
        path = within(work, fig["path"])
        if not path.is_file() or file_hash(path) != fig["sha256"]:
            raise TranslationError(f"Missing or damaged figure: {id_}")
        if fig["bbox"][2] <= fig["bbox"][0] or fig["bbox"][3] <= fig["bbox"][1] or min(fig["pixels"]) < 2:
            raise TranslationError(f"Invalid figure geometry: {id_}")


def parse_review(value: str, task: dict) -> dict:
    try:
        result = json.loads(unfence(value))
    except json.JSONDecodeError as error:
        raise TranslationError(f"Reviewer did not return JSON: {error}") from error
    if not isinstance(result, dict) or not isinstance(result.get("issues"), list) or not isinstance(result.get("figures"), list):
        raise TranslationError("Reviewer must return issues and figures arrays")
    for issue in result["issues"]:
        if not isinstance(issue, dict) or issue.get("id") not in task["node_ids"] or issue.get("severity") not in {"error", "warning"}:
            raise TranslationError("Reviewer supplied an unknown ID or severity")
        if not isinstance(issue.get("detail"), str) or not issue["detail"].strip():
            raise TranslationError("Reviewer issue has no locating detail")
    figure_ids = []
    for figure in result["figures"]:
        if not isinstance(figure, dict) or figure.get("id") not in task["figure_ids"]:
            raise TranslationError("Reviewer supplied an unknown figure ID")
        if figure.get("status") not in {"pass", "fail", "unresolved"} or not isinstance(figure.get("detail"), str):
            raise TranslationError("Reviewer image check needs status and detail")
        figure_ids.append(figure["id"])
    if sorted(figure_ids) != sorted(task["figure_ids"]):
        raise TranslationError("Reviewer did not assess every figure occurrence")
    return result


def repairs(original: str, candidate: str, task_id: str, expected: list[str]) -> str:
    root, replacement = strict(original), strict(candidate)
    if replacement.tag != "section" or replacement.attrib != {"data-task": task_id} or (replacement.text or "").strip():
        raise TranslationError("Repair output must use the original section wrapper")
    received = [node.get("id") for node in replacement]
    if sorted(x or "" for x in received) != sorted(expected):
        raise TranslationError("Repair must contain exactly the requested IDs")
    for element in list(replacement):
        id_ = element.get("id")
        found = next((node for node in root.iter() if node.get("id") == id_), None)
        if found is None or found.getparent() is None or (element.tail or "").strip():
            raise TranslationError(f"Cannot apply repair ID: {id_}")
        element.tail = found.tail
        found.getparent().replace(found, element)
    return ET.tostring(root, encoding="unicode")
