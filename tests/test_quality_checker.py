from __future__ import annotations

import pytest

from mttranslation.common import TranslationError
from mttranslation.quality import check, parse_review, quantities, repairs, strict

ID = "source-p000001-0001"
SOURCE = f'<section data-task="task-00001"><p id="{ID}">Keep T &lt; 299 K and read 12.5 mL.</p></section>'
TARGET = f'<section data-task="task-00001"><p id="{ID}">保持 T &lt; 299 K，并读取 12.5 mL。</p></section>'


def test_aligned_numeric_and_entity():
    assert check(SOURCE, TARGET, [])["ok"]
    assert not check(SOURCE, TARGET.replace("12.5", "12.6"), [])["ok"]
    assert not check(SOURCE, TARGET.replace("299 K", "299 °C"), [])["ok"]
    assert not check(SOURCE, TARGET.replace("&lt;", "&gt;"), [])["ok"]
    assert not check(SOURCE, TARGET.replace("</p>", ""), [])["ok"]
    assert not check(SOURCE, TARGET.replace("<p ", "<script ").replace("</p>", "</script>"), [])["ok"]


def test_quantity_equivalence_preserves_unit():
    assert quantities("1,230 mL") == quantities("1230 ml")
    assert quantities("1.2 × 10^-3 mL") == quantities("1.2e-3 mL")
    assert quantities("-2.50 K") == quantities("−2.5 K")
    assert quantities("3.2 kg/m3") != quantities("3.2 kg")
    assert quantities("12.5 mL 12.5 mL") != quantities("12.5 mL")


def test_unclosed_and_external_entities_fail():
    with pytest.raises(TranslationError):
        strict('<section><p>broken</section>')
    with pytest.raises(TranslationError):
        strict('<!DOCTYPE section SYSTEM "file:///x"><section/>')
    assert strict("<p>x&nbsp;y</p>").text == "x\u00a0y"


def test_review_has_every_image_and_source_id():
    task = {"node_ids": [ID], "figure_ids": [ID]}
    with pytest.raises(TranslationError):
        parse_review('{"figures":[],"issues":[]}', task)
    with pytest.raises(TranslationError):
        parse_review('{"figures":[],"issues":[{"id":"other","severity":"error","detail":"location"}]}', task)
    assert parse_review(f'{{"figures":[{{"id":"{ID}","status":"pass","detail":"clear"}}],"issues":[]}}', task)["figures"][0]["status"] == "pass"


def test_repair_subset_isolated():
    other = "source-p000001-0002"
    full = f'<section data-task="task-00001"><p id="{ID}">old.</p><p id="{other}">原段落。</p></section>'
    update = f'<section data-task="task-00001"><p id="{ID}">新段落。</p></section>'
    assert repairs(full, update, "task-00001", [ID]).endswith(f'<p id="{other}">原段落。</p></section>')
    with pytest.raises(TranslationError):
        repairs(full, update, "task-00001", [other])
