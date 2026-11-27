from io import BytesIO
from pathlib import Path

import pytest
from docx import Document

from mttranslation.common import TranslationError, write
from mttranslation.compiler import Writer, verify_docx
from mttranslation.quality import strict


def sample(tmp_path: Path):
    manifest = {"figures": {}, "source_name": "source.pdf", "settings": {"output": {"cjk_font": "Microsoft YaHei"}}}
    writer = Writer(tmp_path, manifest, "样本", False)
    writer.add(strict(
        '<section data-task="a">'
        '<h1 id="source-p000001-0001">控制台</h1>'
        '<p id="source-p000001-0002" class="formula">V = 12.5</p>'
        '<table id="source-p000001-0003" data-cols="2">'
        '<caption id="source-p000001-0003-cap1">控制量</caption>'
        '<tr><th id="source-p000001-0003-r1c1" data-col="0" colspan="2">参数</th></tr>'
        '<tr><td id="source-p000001-0003-r2c1" data-col="0" rowspan="2">体积</td>'
        '<td id="source-p000001-0003-r2c2" data-col="1">12.5 mL</td></tr>'
        '<tr><td id="source-p000001-0003-r3c2" data-col="1">13.5 mL</td></tr>'
        '</table></section>'
    ))
    raw = BytesIO()
    writer.doc.save(raw)
    return write(tmp_path / "sample.docx", raw.getvalue()), writer.expected


def test_native_word_table_formula_and_text(tmp_path):
    file, expected = sample(tmp_path)
    result = verify_docx(file, expected)
    assert result["checked_ids"] == 8
    assert result["counts"]["table"] == 1 and result["counts"]["math"] == 1
    opened = Document(file)
    assert opened.tables[0].cell(1, 1).text == "12.5 mL"


def test_docx_verification_detects_edited_text(tmp_path):
    file, expected = sample(tmp_path)
    document = Document(file)
    paragraph = document.paragraphs[0]
    paragraph.runs[0].text = "误改后的标题"
    document.save(file)
    with pytest.raises(TranslationError, match="text differs"):
        verify_docx(file, expected)
