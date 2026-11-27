from pathlib import Path

import pymupdf as fitz
from fixtures.generate import capacity
from PIL import Image

from mttranslation.common import file_hash, settings
from mttranslation.pdf import extract
from mttranslation.prepare import analysis_view, prepare


def test_two_columns_follow_reading_order(sample_pdf, tmp_path):
    source = extract(sample_pdf, tmp_path, settings(tmp_path), materialize=False)
    assert len(source["pages"]) == 3
    assert len(source["toc"]) == 3
    assert source["pages"][0]["columns"] == 2
    text = [record["text"] for record in source["nodes"] if record["page"] == 1]
    assert text[1].startswith("Calibrate")
    assert text[2].startswith("Keep the inlet")
    assert text[3].startswith("Record the volume")
    assert text[4].startswith("A wet inlet")
    assert text[-1].startswith("Note.")


def test_table_and_images_have_exact_geometry(sample_pdf, tmp_path):
    cfg = settings(tmp_path)
    result = prepare(sample_pdf, tmp_path, cfg)
    assert [p["tables"] for p in result["pages"]] == [0, 1, 0]
    assert not any(page["blockers"] for page in result["pages"])
    assert {fig["origin"] for fig in result["figures"].values()} == {"raster", "vector"}
    assert len(result["figures"]) == 2
    for fig in result["figures"].values():
        assert fig["caption_ids"]
        assert file_hash(tmp_path / fig["path"]) == fig["sha256"]
        with Image.open(tmp_path / fig["path"]) as image:
            assert image.size == tuple(fig["pixels"])
    task = result["tasks"][1]
    markup = (tmp_path / task["source_path"]).read_text(encoding="utf-8")
    assert "12.5 mL" in markup and "299 K" in markup
    assert markup.count("12.5 mL") == 2
    assert 'class="formula"' in markup
    assert prepare(sample_pdf, tmp_path, cfg)["parse_cached"] is True


def test_scan_page_needs_recognition(tmp_path):
    image = tmp_path / "scan.png"
    Image.new("RGB", (300, 500), "white").save(image)
    file = tmp_path / "scan.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=300, height=500)
        page.insert_image(page.rect, filename=image)
        pdf.save(file)
    config = settings(tmp_path)
    config["pdf"]["ocr"] = "off"
    analyzed = analysis_view(extract(file, tmp_path, config, materialize=False))
    assert analyzed["summary"]["blocked_pages"] == [1]
    assert analyzed["pages"][0]["kind"] == "scan_candidate"


def test_capacity_large_pdf(tmp_path):
    file = capacity(tmp_path / "large.pdf")
    cfg = settings(tmp_path)
    parsed = prepare(file, tmp_path / "job", cfg)
    assert len(parsed["pages"]) == 1003
    assert parsed["pages"][0]["page"] == 1
    assert parsed["pages"][-1]["page"] == 1003
    assert sum(len(task["node_ids"]) for task in parsed["tasks"]) == 1003
    assert len({id_ for task in parsed["tasks"] for id_ in task["node_ids"]}) == 1003


def test_legacy_source_work_package(sample_pdf, tmp_path):
    config = settings(tmp_path)
    config["translation"]["mode"] = "legacy"
    result = prepare(sample_pdf, tmp_path, config)
    assert result["settings"]["translation"]["mode"] == "legacy"
    assert len(result["tasks"]) == 3
    for task in result["tasks"]:
        path = tmp_path / Path(task["source_path"]).with_suffix(".md")
        assert path.is_file() and path.read_text(encoding="utf-8").startswith("# ")
