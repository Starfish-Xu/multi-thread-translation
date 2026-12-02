from __future__ import annotations

import re

from docx.oxml import OxmlElement

VARIABLE = re.compile(r"([A-Za-zΑ-Ωα-ω])(?: (hat|bar))?(?: sub ([A-Za-z0-9]+))?")
MAE = re.compile(
    r"1 over ([A-Za-z]) the sum from ([A-Za-z]) equals 1 to \1 of the absolute value of "
    r"([A-Za-z] sub \2) minus ([A-Za-z] hat sub \2)"
)
MATH_ALT = re.compile(
    r"\b(fraction with numerator|sum (?:from|over)|square root of|absolute value of)\b"
    r"|^[\w ]{1,24}\s(?:equals|plus|minus|times|over)\s[\w ]{1,24}$",
    re.IGNORECASE,
)


def formula_label(alt: str) -> str | None:
    if match := VARIABLE.fullmatch(alt):
        base, accent, sub = match.groups()
        return base + {None: "", "hat": "\u0302", "bar": "\u0304"}[accent] + ("_" + sub if sub else "")
    if match := MAE.fullmatch(alt):
        limit, index, left, right = match.groups()
        return f"1/{limit} ∑({index}=1…{limit}) |{formula_label(left)} − {formula_label(right)}|"
    return None


def math_el(tag, *children):
    element = OxmlElement(f"m:{tag}")
    element.extend(children)
    return element


def math_run(text):
    token = math_el("t")
    token.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    token.text = text
    return math_el("r", token)


def math_property(tag, value):
    element = math_el(tag)
    element.set("{http://schemas.openxmlformats.org/officeDocument/2006/math}val", value)
    return element


def variable(match):
    base, accent, sub = match.groups()
    result = math_run(base)
    if accent:
        mark = "\u0302" if accent == "hat" else "\u0304"
        result = math_el("acc", math_el("accPr", math_property("chr", mark)), math_el("e", result))
    if sub:
        result = math_el("sSub", math_el("e", result), math_el("sub", math_run(sub)))
    return result


def native_formula(alt: str):
    if match := VARIABLE.fullmatch(alt):
        return math_el("oMath", variable(match))
    if match := MAE.fullmatch(alt):
        n, i, left, right = match.groups()
        fraction = math_el("f", math_el("num", math_run("1")), math_el("den", math_run(n)))
        delim = math_el(
            "d", math_el("dPr", math_property("begChr", "|"), math_property("endChr", "|")),
            math_el("e", variable(VARIABLE.fullmatch(left)), math_run("−"), variable(VARIABLE.fullmatch(right))),
        )
        total = math_el(
            "nary", math_el("naryPr", math_property("chr", "∑"), math_property("limLoc", "subSup")),
            math_el("sub", math_run(f"{i}=1")), math_el("sup", math_run(n)), math_el("e", delim),
        )
        return math_el("oMath", fraction, total)
    return None
