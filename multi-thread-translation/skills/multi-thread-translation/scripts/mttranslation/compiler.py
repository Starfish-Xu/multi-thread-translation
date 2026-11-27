from __future__ import annotations

import base64
import hashlib
import html
import io
import os
import posixpath
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import pymupdf
from bs4 import BeautifulSoup
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt
from lxml import etree as ET

from .common import SKILL, TranslationError, copy_verified, database, digest, file_hash, json_text, read_json, relative, stage, within, write, write_json
from .pdf import words, xml
from .prepare import verify_source
from .quality import LEAF, check, check_images, strict
from .queue import ACCEPTED, Queue

COMPILER = "word-2"
NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}


def bookmark_name(id_: str) -> str:
    return "src_" + digest(id_)[:31]


def clean_text(text: str) -> str:
    return " ".join(text.split())


def markup_text(node: ET._Element, para, flags=None) -> None:
    active = flags or {}
    def run_text(value: str | None) -> None:
        if not value:
            return
        run = para.add_run(value)
        if active.get("bold"):
            run.bold = True
        if active.get("italic"):
            run.italic = True
        if active.get("sub"):
            run.font.subscript = True
        if active.get("sup"):
            run.font.superscript = True

    run_text(node.text)
    for child in node:
        if child.tag == "br":
            para.add_run().add_break()
        else:
            mapping = {"strong": "bold", "em": "italic", "sub": "sub", "sup": "sup"}
            child_flags = active | ({mapping[child.tag]: True} if child.tag in mapping else {})
            markup_text(child, para, child_flags)
        run_text(child.tail)


def add_math(node: ET._Element, para) -> None:
    math = OxmlElement("m:oMath")
    def mrun(value: str) -> ET._Element:
        run = OxmlElement("m:r")
        text = OxmlElement("m:t")
        text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        text.text = value
        run.append(text)
        return run

    if node.text:
        math.append(mrun(node.text))
    for child in node:
        if child.tag in {"sub", "sup"} and len(math):
            tag = "sub" if child.tag == "sub" else "sup"
            script = OxmlElement("m:sSub" if tag == "sub" else "m:sSup")
            base = OxmlElement("m:e")
            base.append(math[-1])
            shifted = OxmlElement(f"m:{tag}")
            shifted.append(mrun(words(child)))
            script.extend((base, shifted))
            math.append(script)
        else:
            math.append(mrun(words(child)))
        if child.tail:
            math.append(mrun(child.tail))
    para._p.append(math)


class Writer:
    def __init__(self, work: Path, manifest: dict, title: str, draft: bool):
        self.work = work
        self.figures = manifest["figures"]
        self.doc = Document()
        self.doc.core_properties.title = title
        self.doc.core_properties.subject = manifest["source_name"]
        self.expected = {}
        self.index = 0
        normal = self.doc.styles["Normal"]
        normal.font.name = "Aptos"
        normal.font.size = Pt(10.5)
        normal.paragraph_format.line_spacing = 1.22
        normal.paragraph_format.space_after = Pt(6)
        for style_name in ("Normal", "Caption", "Title", "List Bullet", *(f"Heading {n}" for n in range(1, 7))):
            style = self.doc.styles[style_name]
            properties = style.element.get_or_add_rPr()
            family = properties.find(qn("w:rFonts"))
            if family is None:
                family = OxmlElement("w:rFonts")
                properties.append(family)
            family.set(qn("w:eastAsia"), manifest["settings"]["output"]["cjk_font"])
        section = self.doc.sections[0]
        footer = section.footer.paragraphs[0]
        footer.alignment = 2
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), "PAGE")
        footer._p.append(field)
        if draft:
            self.doc.add_paragraph("阶段性草稿 · 存在未完成或待核对内容", "Title")

    def anchor(self, id_: str | None, para, kind: str, **meta) -> None:
        if not id_:
            return
        name = bookmark_name(id_)
        if name in self.expected:
            raise TranslationError(f"Duplicate anchor {id_}")
        self.index += 1
        start = OxmlElement("w:bookmarkStart")
        start.set(qn("w:name"), name)
        start.set(qn("w:id"), str(self.index))
        end = OxmlElement("w:bookmarkEnd")
        end.set(qn("w:id"), str(self.index))
        at = int(para._p.pPr is not None)
        para._p.insert(at, start)
        para._p.append(end)
        self.expected[name] = {"id": id_, "kind": kind, **meta}

    def paragraph(self, node: ET._Element, para=None):
        expected = words(node)
        level = int(node.tag[1:]) if re.fullmatch(r"h[1-6]", node.tag) else 0
        css = node.get("class", "")
        is_math = css == "formula"
        style = f"Heading {level}" if level else "Caption" if node.tag in {"caption", "figcaption"} else (
            "List Bullet" if css == "list-item" else None
        )
        if para is None:
            para = self.doc.add_paragraph(style=style)
        if css == "footnote":
            para.paragraph_format.space_before = Pt(4)
            para.paragraph_format.left_indent = Inches(0.17)
        if css == "list-item" and not len(node):
            expected = re.sub(r"^[\u2022\u25aa\u25cf]\s*", "", expected)
            para.add_run(expected)
        elif is_math:
            add_math(node, para)
        else:
            markup_text(node, para)
        self.anchor(node.get("id"), para, "math" if is_math else "text", text=clean_text(expected), level=level)
        return para

    def figure(self, node: ET._Element) -> None:
        figure = self.figures[node.get("id")]
        path = within(self.work, figure["path"])
        para = self.doc.add_paragraph()
        para.alignment = 1
        para.paragraph_format.keep_with_next = len(node) > 1
        a, b = figure["pixels"]
        width = min(6.15, 7.6 * a / b, max(0.5, a / figure["dpi"]))
        para.add_run().add_picture(str(path), width=Inches(width))
        self.anchor(node.get("id"), para, "figure", sha256=figure["sha256"])
        for child in node:
            if child.tag in {"figcaption", "p"}:
                self.paragraph(child)

    def table(self, node: ET._Element) -> None:
        for caption in node.findall("caption"):
            para = self.paragraph(caption)
            para.paragraph_format.keep_with_next = True
        rows = node.findall("tr")
        cols = int(node.attrib["data-cols"])
        table = self.doc.add_table(rows=len(rows), cols=cols)
        table.style = "Table Grid"
        if rows:
            header = OxmlElement("w:tblHeader")
            table.rows[0]._tr.get_or_add_trPr().append(header)
        layout = []
        for i, row in enumerate(rows):
            for cell in row:
                col = int(cell.get("data-col", "0"))
                row_span, col_span = int(cell.get("rowspan", "1")), int(cell.get("colspan", "1"))
                layout.append([i, col, row_span, col_span])
                item = table.cell(i, col)
                if row_span > 1 or col_span > 1:
                    item = item.merge(table.cell(i + row_span - 1, col + col_span - 1))
                para = self.paragraph(cell, item.paragraphs[0])
                if cell.tag == "th":
                    for run in para.runs:
                        run.bold = True
        self.anchor(node.get("id"), table.cell(0, 0).paragraphs[0], "table",
                    rows=len(rows), columns=cols, layout=layout)

    def add(self, section: ET._Element) -> None:
        for node in section:
            if node.tag == "table":
                self.table(node)
            elif node.tag == "figure":
                self.figure(node)
            elif node.tag in LEAF:
                self.paragraph(node)
            else:
                raise TranslationError(f"Unsupported translated node: {node.tag}")


def xml_text(para: ET._Element) -> str:
    parts = []
    for node in para.iter():
        if node.tag in {qn("w:t"), qn("m:t")}:
            parts.append(node.text or "")
        elif node.tag in {qn("w:br"), qn("w:tab")}:
            parts.append(" ")
    return clean_text("".join(parts))


def table_shape(table: ET._Element) -> tuple[int, int, list]:
    rows = table.findall("w:tr", NS)
    cols = len(table.findall("w:tblGrid/w:gridCol", NS))
    layout = []
    continuations = {}
    for i, row in enumerate(rows):
        col = 0
        upcoming = {}
        for cell in row.findall("w:tc", NS):
            span = cell.find("w:tcPr/w:gridSpan", NS)
            width = int(span.get(qn("w:val"))) if span is not None else 1
            merge = cell.find("w:tcPr/w:vMerge", NS)
            if merge is not None and merge.get(qn("w:val")) != "restart":
                entry = continuations.get(col)
                if entry is None or entry[3] != width:
                    raise TranslationError("DOCX contains an invalid vertical table merge")
                entry[2] += 1
                upcoming[col] = entry
            else:
                entry = [i, col, 1, width]
                layout.append(entry)
                if merge is not None:
                    upcoming[col] = entry
            col += width
        if col != cols:
            raise TranslationError("DOCX table row grid width differs")
        continuations = upcoming
    return len(rows), cols, layout


def verify_docx(path: Path, expected: dict, expected_order: list[str] | None = None) -> dict:
    parser = ET.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    with ZipFile(path) as package:
        damaged = package.testzip()
        if damaged:
            raise TranslationError(f"DOCX failed ZIP integrity: {damaged}")
        root = ET.fromstring(package.read("word/document.xml"), parser)
        footer_parts = [n for n in package.namelist() if re.fullmatch(r"word/footer\d+\.xml", n)]
        if not any(b'w:instr="PAGE"' in package.read(part) for part in footer_parts):
            raise TranslationError("DOCX is missing the page numbering field")
        rels = ET.fromstring(package.read("word/_rels/document.xml.rels"), parser)
        targets = {rel.get("Id"): rel.get("Target") for rel in rels if rel.get("TargetMode") != "External"}
        anchors = {}
        order = []
        ends = {}
        for end in root.findall(".//w:bookmarkEnd", NS):
            identifier = end.get(qn("w:id"))
            ends[identifier] = ends.get(identifier, 0) + 1
        for element in root.findall(".//w:bookmarkStart", NS):
            name = element.get(qn("w:name"))
            if name in anchors or ends.get(element.get(qn("w:id"))) != 1:
                raise TranslationError(f"Duplicate or unclosed DOCX bookmark: {name}")
            anchors[name] = element
            order.append(name)
        missing = sorted(set(expected) - set(anchors))
        extra = sorted(set(anchors) - set(expected))
        if missing or extra:
            raise TranslationError(f"DOCX alignment failed, missing={len(missing)}, extra={len(extra)}")
        if expected_order is not None and order != expected_order:
            raise TranslationError("DOCX source anchor order differs from the release")
        media_hashes = {}
        shape_counts = {"text": 0, "math": 0, "table": 0, "figure": 0}
        for name in order:
            data = expected[name]
            anchor = anchors[name]
            para = anchor.getparent()
            kind = data["kind"]
            shape_counts[kind] += 1
            if kind in {"text", "math"}:
                if xml_text(para) != data["text"]:
                    raise TranslationError(f"DOCX text differs at {data['id']}")
                if kind == "math" and para.find("m:oMath", NS) is None:
                    raise TranslationError(f"Native Word expression missing at {data['id']}")
                if data["level"]:
                    style = para.find("w:pPr/w:pStyle", NS)
                    if style is None or style.get(qn("w:val")) != f"Heading{data['level']}":
                        raise TranslationError(f"DOCX heading style differs at {data['id']}")
            elif kind == "figure":
                blip = para.find(".//a:blip", NS)
                target = targets.get(blip.get(qn("r:embed"))) if blip is not None else None
                if target is None:
                    raise TranslationError(f"DOCX figure relation missing at {data['id']}")
                media = posixpath.normpath(posixpath.join("word", target))
                if not media.startswith("word/media/"):
                    raise TranslationError("Invalid DOCX image relationship target")
                if media not in media_hashes:
                    media_hashes[media] = hashlib.sha256(package.read(media)).hexdigest()
                if media_hashes[media] != data["sha256"]:
                    raise TranslationError(f"Wrong image at {data['id']}")
            else:
                table = next((node for node in para.iterancestors(qn("w:tbl"))), None)
                if table is None or table_shape(table) != (data["rows"], data["columns"], data["layout"]):
                    raise TranslationError(f"DOCX table structure differs at {data['id']}")
        actual_tables = len(root.findall(".//w:tbl", NS))
        actual_images = len(root.findall(".//a:blip", NS))
        if actual_tables != shape_counts["table"] or actual_images != shape_counts["figure"]:
            raise TranslationError("DOCX has unanchored tables or images")
    return {"valid": True, "docx": str(path), "bytes": path.stat().st_size,
            "checked_ids": len(anchors), "missing_ids": 0, "counts": shape_counts,
            "image_media_parts": len(media_hashes), "sha256": file_hash(path)}


def html_book(parts: list[ET._Element], title: str, *, draft: bool, language: str) -> str:
    template = (SKILL / "templates" / "template_head.html").read_text(encoding="utf-8")
    code = "zh-CN" if language in {"简体中文", "zh", "zh-CN"} else language if re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]+)*", language) else "und"
    template = template.replace('lang="zh-CN"', 'lang="' + code + '"').replace("{{TITLE}}", html.escape(title))
    coverage = '<p class="draft">阶段性草稿 · 存在未完成或待核对内容</p>\n' if draft else ""
    return template + coverage + "\n".join(xml(part) for part in parts) + "\n</body>\n</html>\n"


def compile_book(queue: Queue, *, draft: bool, pdf: bool = False) -> dict:
    work = queue.work
    manifest = queue.manifest()
    snapshot = queue.snapshot(detail=True)
    if snapshot["generation"] != manifest["generation"]:
        raise TranslationError("Workspace changed while taking a compilation snapshot")
    pending = [row["id"] for row in snapshot["tasks"] if row["status"] not in ACCEPTED]
    blockers = [page["page"] for page in manifest["pages"] if page["blockers"]]
    if (pending or blockers) and not draft:
        raise TranslationError(f"Final delivery requires accepted tasks and resolved source pages. Tasks={pending[:10]}, pages={blockers[:12]}")
    usable = [row for row in snapshot["tasks"] if row["status"] in ACCEPTED]
    if not usable:
        raise TranslationError("No quality-passed fragments are available")
    template = SKILL / "templates" / "template_head.html"
    out_options = manifest["settings"]["output"]
    key = digest(json_text({"generation": manifest["generation"], "fragments": [row["artifact_sha"] for row in usable],
                            "draft": draft, "template": file_hash(template), "compiler": COMPILER, "output": out_options}))
    release_dir = work / "output" / (("draft-" if draft else "") + key[:18])
    release_dir.mkdir(parents=True, exist_ok=True)
    title = out_options["title"] or Path(manifest["source_name"]).stem
    docx = release_dir / "translation.docx"
    html_path = release_dir / "translation.html"
    bundle = release_dir / "release.json"
    parts = []
    ids = []
    with stage(work, "html_merge", tasks=len(usable)):
        for record in usable:
            path = within(work, record["artifact"])
            if file_hash(path) != record["artifact_sha"]:
                raise TranslationError(f"Accepted fragment changed on disk: {record['id']}")
            text = path.read_text(encoding="utf-8")
            task = manifest["tasks"][record["rank"] - 1]
            if not check(verify_source(work, task), text, task["terms"])["ok"]:
                raise TranslationError(f"Accepted fragment did not pass final rule checks: {record['id']}")
            check_images(work, manifest["figures"], task["figure_ids"])
            ids.extend(task["figure_ids"])
            parts.append(strict(text))
        for id_ in ids:
            info = manifest["figures"][id_]
            copy_verified(within(work, info["path"]), within(release_dir, info.get("html_path", info["path"])), info["sha256"])
        document = html_book(parts, title, draft=draft, language=manifest["settings"]["translation"]["target_language"])
        parsed = BeautifulSoup(document, "lxml")
        if len(parsed.select("section[data-task]")) != len(usable):
            raise TranslationError("Merged HTML lost sections")
        write(html_path, document)
    reused = False
    with stage(work, "docx_compile", tasks=len(usable)):
        if bundle.is_file() and docx.is_file():
            previous = read_json(bundle)
            if previous.get("key") == key and previous.get("output_hash") == file_hash(docx):
                expected = previous["anchors"]
                expected_order = previous["anchor_order"]
                reused = True
        if not reused:
            writer = Writer(work, manifest, title, draft)
            for part in parts:
                writer.add(part)
            buffer = io.BytesIO()
            writer.doc.save(buffer)
            write(docx, buffer.getvalue())
            expected = writer.expected
            expected_order = [element.get(qn("w:name")) for element in writer.doc.element.iter(qn("w:bookmarkStart"))]
    with stage(work, "docx_verify"):
        try:
            result = verify_docx(docx, expected, expected_order)
        except (BadZipFile, KeyError, ET.XMLSyntaxError) as error:
            raise TranslationError(f"DOCX verification failed: {error}") from error
        expected_ids = {id_ for row in usable for id_ in manifest["tasks"][row["rank"] - 1]["node_ids"]}
        covered = {node["id"] for node in expected.values()}
        if covered != expected_ids:
            raise TranslationError(f"DOCX compiler failed source coverage: {len(expected_ids - covered)} IDs")
    result |= {"status": "DRAFT" if draft else "VERIFIED", "html": str(html_path), "merged_tasks": len(parts),
               "total_tasks": snapshot["total"], "source_pages": len(manifest["pages"]), "blocked_pages": blockers,
               "docx_reused": reused, "source_structure_notes": [p["page"] for p in manifest["pages"] if p["issues"]]}
    if pdf:
        try:
            with stage(work, "pdf_export"):
                result["pdf"] = export_pdf(docx, release_dir)
        except (TranslationError, OSError) as error:
            result["pdf_error"] = str(error)
    write_json(bundle, {"key": key, "generation": manifest["generation"], "anchors": expected, "anchor_order": expected_order,
                        "output_hash": result["sha256"], "result": result,
                        "sources": {n["id"]: n["artifact_sha"] for n in usable}})
    if not draft:
        with database(queue.path, immediate=True) as conn:
            if queue.manifest(conn)["generation"] != manifest["generation"]:
                raise TranslationError("Workspace revision changed during compilation")
            current = {r["id"]: r["artifact_sha"] for r in conn.execute("SELECT id,artifact_sha FROM tasks WHERE enabled=1")}
            if current != {r["id"]: r["artifact_sha"] for r in usable}:
                raise TranslationError("Accepted fragments changed during compilation")
            conn.execute("UPDATE tasks SET status='COMPILED' WHERE enabled=1 AND phase='done'")
            conn.execute("INSERT OR REPLACE INTO project VALUES ('release',?)", (relative(work, bundle),))
            conn.execute("UPDATE tasks SET status='VERIFIED' WHERE enabled=1 AND status='COMPILED'")
    write_json(work / "reports" / ("draft_verification.json" if draft else "docx_verification.json"), result)
    return result


def export_pdf(docx: Path, out: Path) -> dict:
    target = out / "translation.pdf"
    temporary = out / f"translation-render-{uuid.uuid4().hex}.pdf"
    app = shutil.which("soffice") or shutil.which("libreoffice")
    try:
        if app:
            job = subprocess.run([app, "--headless", "--convert-to", "pdf", "--outdir", str(out), str(docx)],
                                 timeout=160, capture_output=True, check=False)
            generated = out / (docx.stem + ".pdf")
            if job.returncode or not generated.is_file():
                raise TranslationError("LibreOffice did not produce a PDF")
            os.replace(generated, temporary)
        elif os.name == "nt" and (shell := shutil.which("pwsh") or shutil.which("powershell.exe")):
            program = """
$ErrorActionPreference = 'Stop'
$app = New-Object -ComObject Word.Application
$doc = $null
try {
  $app.Visible = $false
  $app.DisplayAlerts = 0
  $app.AutomationSecurity = 3
  $doc = $app.Documents.Open($env:MTT_EXPORT_SOURCE, $false, $true)
  $doc.ExportAsFixedFormat($env:MTT_EXPORT_TARGET, 17)
} finally {
  if ($doc) { $doc.Close($false) }
  $app.Quit($false)
}
"""
            cmd = base64.b64encode(program.encode("utf-16-le")).decode("ascii")
            envir = dict(os.environ, MTT_EXPORT_SOURCE=str(docx), MTT_EXPORT_TARGET=str(temporary))
            job = subprocess.run([shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", cmd],
                                 timeout=160, env=envir, capture_output=True, check=False)
            if job.returncode or not temporary.is_file():
                diagnostic = job.stderr.decode("utf-8", errors="replace").strip()[-800:]
                raise TranslationError("Word did not produce a PDF" + (f": {diagnostic}" if diagnostic else ""))
        else:
            raise TranslationError("PDF export requires Word automation or LibreOffice")
        with pymupdf.open(temporary) as rendered:
            if not len(rendered):
                raise TranslationError("Rendered PDF contains no pages")
            blank = [page.number + 1 for page in rendered if not re.search(r"[^\d\s]", page.get_text())
                     and not page.get_image_info() and not page.get_drawings()]
            info = {"path": str(target), "page_count": len(rendered), "possible_blank_pages": blank}
        os.replace(temporary, target)
        return info
    except subprocess.TimeoutExpired as error:
        raise TranslationError("PDF renderer timed out") from error
    finally:
        temporary.unlink(missing_ok=True)


def verify_release(queue: Queue, path: Path | None = None) -> dict:
    with database(queue.path) as conn:
        selected = conn.execute("SELECT value FROM project WHERE key='release'").fetchone()
        if selected is None:
            raise TranslationError("No verified release for this workspace")
        manifest = queue.manifest(conn)
    release = within(queue.work, selected[0])
    record = read_json(release)
    if record["generation"] != manifest["generation"]:
        raise TranslationError("The verified release belongs to an older workspace revision")
    expected_docx = path or release.parent / "translation.docx"
    result = verify_docx(expected_docx, record["anchors"], record.get("anchor_order"))
    if result["sha256"] != record["output_hash"]:
        result["file_modified_since_release"] = True
    return result
