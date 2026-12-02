from __future__ import annotations

import re

from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT

THEME_SLOTS = ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme", "csTheme")
CJK_LANG = {"简体中文": "zh-CN", "中文": "zh-CN", "chinese": "zh-CN",
            "simplified chinese": "zh-CN", "zh": "zh-CN", "zh-cn": "zh-CN",
            "繁體中文": "zh-TW", "zh-tw": "zh-TW", "日本語": "ja-JP", "ja": "ja-JP",
            "ja-jp": "ja-JP", "한국어": "ko-KR", "ko-kr": "ko-KR"}


def element(tag, **attrs):
    node = OxmlElement(f"w:{tag}")
    for name, value in attrs.items():
        node.set(qn(f"w:{name}"), str(value))
    return node


def configure_fonts(document, cjk_font: str, language: str) -> None:
    cjk_locale = CJK_LANG.get(language.casefold().strip())
    styles = document.styles
    if "Hyperlink" not in styles:
        hyperlink = styles.add_style("Hyperlink", WD_STYLE_TYPE.CHARACTER)
        hyperlink.font.underline = True
    names = ["Normal", "Caption", "Title", "List Bullet", "List Number", "Hyperlink"]
    names.extend(f"Heading {n}" for n in range(1, 10))
    properties = [styles[name].element.get_or_add_rPr() for name in names]
    defaults = styles.element.find("/".join(qn(f"w:{tag}") for tag in ("docDefaults", "rPrDefault", "rPr")))
    if defaults is not None:
        properties.append(defaults)
    for style in properties:
        fonts = style.get_or_add_rFonts()
        for slot in THEME_SLOTS:
            fonts.attrib.pop(qn(f"w:{slot}"), None)
        for slot, family in {"ascii": "Aptos", "hAnsi": "Aptos", "eastAsia": cjk_font, "cs": "Aptos"}.items():
            fonts.set(qn(f"w:{slot}"), family)
        if cjk_locale:
            lang = style.find(qn("w:lang"))
            if lang is None:
                lang = element("lang")
                style.append(lang)
            lang.set(qn("w:eastAsia"), cjk_locale)
            if style is defaults:
                lang.set(qn("w:val"), cjk_locale)
    if cjk_locale:
        theme = document.settings.element.find(qn("w:themeFontLang"))
        if theme is not None:
            theme.set(qn("w:eastAsia"), cjk_locale)
        document.core_properties.language = cjk_locale
    for n in range(1, 10):
        styles[f"Heading {n}"].font.bold = True


def add_hyperlink(para, uri: str, text: str, *, bold: bool, italic: bool) -> None:
    # Space-free display labels can wrap while the relationship stores the exact URI.
    if re.fullmatch(r"(?:https?://|www\.)?\S+\.[A-Za-z]{2,}(?:[/#?]\S*)?", text) and len(text) >= 24:
        text = re.sub(r"([/\-.?&=])(?=[A-Za-z0-9])", lambda match: match[1] + "\u200b", text)
    link = element("hyperlink")
    link.set(qn("r:id"), para.part.relate_to(uri, RT.HYPERLINK, is_external=True))
    run = para.add_run(text, style="Hyperlink")
    if bold:
        run.bold = True
    if italic:
        run.italic = True
    link.append(run._r)
    para._p.append(link)


def clean_word_text(text: str) -> str:
    return text.replace("\u200b", "")


def roman_number(word: str) -> int:
    total = previous = 0
    for character in reversed(word.lower()):
        value = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}[character]
        total += value if value >= previous else -value
        previous = value
    return total


class Numbering:
    def __init__(self, document):
        self.root = document.part.numbering_part.element
        self.formats = {}
        self.indents = []
        self.active = {}

    def end(self):
        self.indents.clear()
        self.active.clear()

    def add(self, paragraph, label: str, left: float) -> None:
        if len(label) == 1:
            fmt, number, marker = "bullet", 1, label
        else:
            value, end = label[:-1], label[-1]
            if value.isascii() and value.isdigit():
                fmt, number = "decimal", int(value)
            elif len(value) == 1 and value.isascii() and value.isalpha():
                fmt = "upperLetter" if value.isupper() else "lowerLetter"
                number = ord(value.lower()) - ord("a") + 1
            elif re.fullmatch(r"[IVXLCDMivxlcdm]+", value):
                fmt = "upperRoman" if value.isupper() else "lowerRoman"
                number = roman_number(value)
            else:
                raise ValueError(f"Unsupported list label {label!r}")
            marker = end
        if not any(abs(indent - left) <= 4 for indent in self.indents):
            self.indents.append(left)
        level = min(8, sum(indent < left - 4 for indent in self.indents))
        key = (fmt, marker, level)
        for opened in [opened for opened in self.active if opened[2] > level]:
            del self.active[opened]
        prior = self.active.get(key)
        if prior and (fmt == "bullet" or prior[0] + 1 == number):
            num_id = prior[1]
        else:
            abstract_id = self._format(key)
            num = self.root.add_num(abstract_id)
            num.add_lvlOverride(ilvl=level).add_startOverride(number)
            num_id = num.numId
        self.active[key] = number, num_id
        number_properties = paragraph._p.get_or_add_pPr().get_or_add_numPr()
        number_properties.get_or_add_ilvl().val = level
        number_properties.get_or_add_numId().val = num_id

    def _format(self, key):
        if key in self.formats:
            return self.formats[key]
        fmt, marker, level = key
        existing = [int(node.get(qn("w:abstractNumId"))) for node in self.root.findall(qn("w:abstractNum"))]
        ident = max(existing, default=-1) + 1
        abstract = element("abstractNum", abstractNumId=ident)
        abstract.append(element("multiLevelType", val="multilevel" if level else "singleLevel"))
        definition = element("lvl", ilvl=level)
        definition.extend((element("start", val=1), element("numFmt", val=fmt),
                           element("lvlText", val=marker if fmt == "bullet" else f"%{level+1}{marker}"),
                           element("lvlJc", val="left")))
        indent = 420 + level * 360
        pap = element("pPr")
        tabs = element("tabs")
        tabs.append(element("tab", val="num", pos=indent))
        pap.extend((tabs, element("ind", left=indent, hanging=340)))
        definition.append(pap)
        abstract.append(definition)
        first_number = self.root.find(qn("w:num"))
        self.root.insert(self.root.index(first_number) if first_number is not None else len(self.root), abstract)
        self.formats[key] = ident
        return ident


def structure(node):
    return [node.tag, sorted([key, val] for key, val in node.attrib.items()),
            node.text if node.tag == qn("m:t") else None, [structure(child) for child in node]]


def paragraph_layout(para):
    layout = []
    for node in para:
        if node.tag in {qn("m:oMath"), qn("m:oMathPara")}:
            layout.append(["math", structure(node)])
        elif node.tag == qn("w:hyperlink"):
            layout.append(["link", node.get(qn("r:id")), paragraph_layout(node)])
        elif node.tag == qn("w:r"):
            for drawing in node.iter(qn("a:blip")):
                layout.append(["image", drawing.get(qn("r:embed"))])
            plain = "".join(child.text or "" for child in node.iter(qn("w:t")))
            if plain:
                props = node.find(qn("w:rPr"))
                styles = {}
                if props is not None:
                    styles = {tag: entry.get(qn("w:val"), "1") for tag in ("b", "i", "vertAlign")
                              if (entry := props.find(qn(f"w:{tag}"))) is not None}
                layout.append(["text", clean_word_text(plain), styles])
    return layout


def numbering_style(paragraph, num_root):
    props = paragraph.find(f"{qn('w:pPr')}/{qn('w:numPr')}")
    if props is None:
        return None
    identifier = props.find(qn("w:numId"))
    level = props.find(qn("w:ilvl"))
    if identifier is None or level is None:
        return None
    num_id, depth = identifier.get(qn("w:val")), level.get(qn("w:val"))
    num = next((n for n in num_root.findall(qn("w:num")) if n.get(qn("w:numId")) == num_id), None)
    if num is None:
        return None
    abstract_id = num.find(qn("w:abstractNumId")).get(qn("w:val"))
    abstract = next((node for node in num_root.findall(qn("w:abstractNum"))
                     if node.get(qn("w:abstractNumId")) == abstract_id), None)
    if abstract is None:
        return None
    profile = next((node for node in abstract.findall(qn("w:lvl")) if node.get(qn("w:ilvl")) == depth), None)
    return [structure(num), structure(profile)] if profile is not None else None
