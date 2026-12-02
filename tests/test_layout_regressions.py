from pathlib import Path

import pymupdf as fitz
from docx import Document
from docx.oxml.ns import qn
import pytest

from mttranslation.common import TranslationError, settings, write
from mttranslation.compiler import compile_book, verify_release
from mttranslation.pdf import extract
from mttranslation.quality import check, strict
from mttranslation.prepare import prepare
from mttranslation.queue import Queue


def add_tagged_formulas(pdf, page, formulas):
    tree = pdf.get_new_xref()
    elements = []
    for mcid, (box, alt) in enumerate(formulas, 1):
        xref = pdf.get_new_xref()
        bbox = " ".join(str(round(value, 3)) for value in fitz.Rect(box) * ~page.transformation_matrix)
        pdf.update_object(xref, f"<< /S /Figure /P {tree} 0 R /Pg {page.xref} 0 R /K {mcid} "
                               f"/Alt ({alt}) /A << /O /Layout /Placement /Block /BBox [{bbox}] >> >>")
        elements.append(f"{xref} 0 R")
    pdf.update_object(tree, "<< /Type /StructTreeRoot /K [" + " ".join(elements) + "] >>")
    pdf.xref_set_key(pdf.pdf_catalog(), "StructTreeRoot", f"{tree} 0 R")


def tagged_pdf(path):
    uri = "https://example.org/details/books/principles-data-science"
    with fitz.open() as pdf:
        page = pdf.new_page(width=500, height=620)
        page.insert_text((72, 42), "Analysis", fontsize=20, fontname="hebo")
        a = 72 + fitz.get_text_length("2. Compare ", fontsize=10)
        b = a + 11
        page.insert_text((72, 80), "2. Compare ", fontsize=10)
        page.insert_text((b, 80), " and the observed value.", fontsize=10)
        page.draw_line((a+2, 78), (a+8, 73))
        page.insert_text((72, 100), "3. Calculate the error:", fontsize=10)
        page.draw_line((215, 122), (250, 122))
        page.draw_rect((216, 112, 222, 118))
        page.insert_text((72, 148), "Important", fontsize=10, fontname="hebo")
        page.insert_text((72, 170), uri, fontsize=10)
        page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(72, 157, 370, 177), "uri": uri})
        add_tagged_formulas(pdf, page, [
            ((a, 70, b, 82), "y hat sub i"),
            ((212, 107, 258, 132), "the fraction with numerator alpha and denominator theta"),
        ])
        pdf.save(path)


def test_tagged_vector_formulas_and_native_lists(tmp_path):
    path = tmp_path / "source.pdf"
    tagged_pdf(path)
    work = tmp_path / "work"
    config = settings(work)
    manifest = prepare(path, work, config)
    task = manifest["tasks"][0]
    source = (work / task["source_path"]).read_text(encoding="utf-8")
    assert 'data-label="2."' in source
    section = strict(source)
    numbered = section.find('p[@data-label="2."]')
    formula = numbered.find('span[@class="source-math"]')
    assert formula.get("data-ref") == "p000001-m1"
    assert "and the observed" in formula.tail
    fallback = section.find('.//img[@class="source-math-image"]')
    assert fallback.getparent().get("class") == "tagged-equation"
    assert fallback.get("src") in manifest["inline_assets"]
    assert section.find(".//a").get("href").startswith("https://example.org")
    assert section.find(".//strong").text == "Important"

    target = source.replace("Analysis", "分析").replace("Compare", "比较")
    target = target.replace("and the observed value.", "与实际值。")
    target = target.replace("Calculate the error:", "计算误差。").replace("Important", "重点")
    assert check(source, target, [])["ok"]
    changed = target.replace("ŷ_i", "y_i")
    assert any(issue["code"] == "formula" for issue in check(source, changed, [])["issues"])

    queue = Queue(work)
    queue.install(manifest)
    translator = queue.claim(cap=1)
    assert translator["images"]
    queue.begin(translator["job_id"], "translator")
    write(Path(translator["output"]), target)
    assert queue.ingest(translator["job_id"], "translator")["phase"] == "review"
    review = queue.claim(cap=1)
    queue.begin(review["job_id"], "reviewer")
    write(Path(review["output"]), '{"issues":[],"figures":[]}')
    assert queue.ingest(review["job_id"], "reviewer")["state"] == "QA_PASSED"
    result = compile_book(queue, draft=False)
    assert result["structured_formulas"] == result["formula_images"] == 1
    assert verify_release(queue)["valid"]
    assert compile_book(queue, draft=False)["docx_reused"]
    docx = Path(result["docx"])
    assert (docx.parent / fallback.get("src")).is_file()
    document = Document(docx)
    paragraph = next(para for para in document.paragraphs if para._p.find(qn("m:oMath")) is not None)
    assert paragraph._p.pPr.numPr.numId.val
    assert paragraph._p.find(qn("m:oMath")).find(".//" + qn("m:acc")) is not None
    assert next(para for para in document.paragraphs if para.hyperlinks).hyperlinks[0].url.startswith("https://")
    document.styles["Heading 1"].element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsiaTheme"), "majorEastAsia")
    document.save(docx)
    with pytest.raises(TranslationError, match="heading font"):
        verify_release(queue)


def test_legacy_extract_stays_available(tmp_path):
    path = tmp_path / "source.pdf"
    tagged_pdf(path)
    config = settings(tmp_path)
    config["pdf"]["layout"] = "legacy"
    output = extract(path, tmp_path, config, materialize=False)
    assert not output["inline_assets"]
    assert "data-ref=" not in "".join(node["html"] for node in output["nodes"])


def test_punctuation_only_translation_is_rejected():
    source = '<section data-task="t"><p id="p">in the data.</p></section>'
    result = check(source, '<section data-task="t"><p id="p">。</p></section>', [])
    assert not result["ok"] and result["issues"][0]["id"] == "p"
