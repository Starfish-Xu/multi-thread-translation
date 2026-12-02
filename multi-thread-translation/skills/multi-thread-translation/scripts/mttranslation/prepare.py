from __future__ import annotations

import re
import time
from pathlib import Path

import pymupdf
from lxml import etree as ET

from .common import FORMAT, SKILL, TranslationError, copy_verified, digest, file_hash, json_text, log_event, read_json, relative, stage, word_estimate, write, write_json
from .pdf import PARSE_VERSION, extract, ocr_fingerprint, xml
from .quality import active_terms, read_terms


def analysis_view(parsed: dict) -> dict:
    pages = parsed["pages"]
    return {
        "page_count": len(pages), "toc": parsed["toc"],
        "summary": {
            "text_blocks": sum(p["original_text_blocks"] for p in pages),
            "source_chars": sum(p["source_chars"] for p in pages),
            "two_column_pages": sum(p["columns"] == 2 for p in pages),
            "ocr_pages": sum(p["kind"] == "ocr" for p in pages),
            "figures": len(parsed["figures"]), "tables": sum(p["tables"] for p in pages),
            "pages_needing_review": [p["page"] for p in pages if p["issues"] or p["blockers"]],
            "blocked_pages": [p["page"] for p in pages if p["blockers"]],
        },
        "pages": pages,
    }


def group_nodes(nodes: list[dict]) -> list[list[dict]]:
    groups = []
    example = False
    for node in nodes:
        title = node["tag"] in {"h1", "h2", "h3", "h4"}
        old_heading = groups and groups[-1][-1]["tag"] in {"h1", "h2", "h3", "h4"}
        if title:
            example = bool(re.match(r"^example\s+\d", node["text"], re.I))
        if groups and groups[-1][-1]["chapter"] == node["chapter"] and not title and (
            example or old_heading or 'class="formula"' in node["html"] or 'class="formula"' in groups[-1][-1]["html"]
        ):
            groups[-1].append(node)
        else:
            groups.append([node])
    return groups


def packets(nodes: list[dict], config: dict) -> list[list[dict]]:
    opts = config["translation"]
    target = opts["hard_tokens"] if opts["mode"] == "legacy" else opts["target_tokens"]
    result = []
    current = []
    length = 0
    for group in group_nodes(nodes):
        n = word_estimate("\n".join(x["text"] for x in group))
        chapter_boundary = current and current[-1]["chapter"] != group[0]["chapter"]
        good_subsection_cut = current and length >= target * 0.72 and group[0]["tag"] in {"h2", "h3", "h4"}
        soft_cap = current and length + n > target and (length >= target * 0.55 or length + n > opts["hard_tokens"])
        if chapter_boundary or good_subsection_cut and opts["mode"] == "enhanced" or soft_cap:
            result.append(current)
            current, length = [], 0
        current.extend(group)
        length += n
    if current:
        result.append(current)
    return result


def content_versions(config: dict) -> dict:
    templates = SKILL / "templates"
    return {
        "translate": file_hash(templates / "translator_task.md"),
        "repair": file_hash(templates / "repair_task.md"),
        "review": file_hash(templates / "reviewer_task.md"),
        "head": file_hash(templates / "template_head.html"),
        "target": config["translation"]["target_language"],
        "mode": config["translation"]["mode"],
        "model": config["agent"]["model"],
        "format": FORMAT,
    }


def prepare(pdf: Path, work: Path, config: dict, *, glossary: Path | None = None) -> dict:
    work.mkdir(parents=True, exist_ok=True)
    if not pdf.is_file():
        raise TranslationError(f"PDF missing: {pdf}")
    before = time.monotonic()
    with stage(work, "hash_and_archive"):
        source_hash = file_hash(pdf)
        archive = work / "source" / f"{source_hash}.pdf"
        copy_verified(pdf, archive, source_hash)
    recipe = digest(json_text({"source": source_hash, "version": PARSE_VERSION,
                                "pymupdf": pymupdf.VersionBind, "settings": config["pdf"],
                                "ocr_data": ocr_fingerprint(work, config["pdf"])}))
    raw_path = work / "cache" / recipe / "parse.json"
    cache_hit = raw_path.is_file()
    with stage(work, "pdf_parse", cached=cache_hit):
        parsed = read_json(raw_path) if cache_hit else None
        if parsed:
            assets = [figure["path"] for figure in parsed["figures"].values()]
            assets.extend(parsed.get("inline_assets", {}))
            if any(not (work / asset).is_file() for asset in assets):
                parsed = None
        if parsed is None:
            cache_hit = False
            parsed = extract(archive, work, config, materialize=True)
            write_json(raw_path, parsed)
    log_event(work, "stage", name="image_extract", seconds=0 if cache_hit else parsed["image_seconds"],
              status="ok", cached=cache_hit, count=len(parsed["figures"]))
    if not parsed["nodes"]:
        raise TranslationError("No content nodes could be recovered from the PDF. Run analyze for page diagnoses.")
    glossary_path = glossary or work / "glossary.toml"
    terms = read_terms(glossary_path) if glossary is not None or glossary_path.exists() else []
    versions = content_versions(config)
    chunks = packets(parsed["nodes"], config)
    generation = digest(json_text({"recipe": recipe, "terms": terms, "versions": versions,
                                    "config": config, "chunks": [[n["id"] for n in c] for c in chunks]}))
    base = work / "manifest" / generation
    manifest_tasks = []
    with stage(work, "workpkg", tasks=len(chunks)):
        for i, chunk in enumerate(chunks, 1):
            task_id = f"task-{i:05d}"
            section = ET.Element("section", {"data-task": task_id})
            for node in chunk:
                section.append(ET.fromstring(node["html"]))
            source = xml(section)
            text = "\n".join(n["text"] for n in chunk)
            around = {
                "before": chunks[i - 2][-1]["text"][-520:] if i > 1 else "",
                "after": chunks[i][0]["text"][:520] if i < len(chunks) else "",
            }
            selected_terms = active_terms(text, terms, config["translation"]["domain"])
            source_file = write(base / f"{task_id}.html", source)
            local_figure_ids = [n["id"] for n in chunk if n["id"] in parsed["figures"]]
            task = {
                "task_id": task_id, "rank": i, "chapter": chunk[0]["chapter"], "pages": [chunk[0]["page"], chunk[-1]["page"]],
                "source_path": relative(work, source_file), "source_hash": digest(source), "context": around,
                "source_tokens_estimated": word_estimate(text),
                "node_ids": [element.attrib["id"] for element in section.iter() if "id" in element.attrib],
                "figure_ids": local_figure_ids, "terms": selected_terms, "type": config["translation"]["domain"],
                "priority": 2 if local_figure_ids or any(n["tag"] == "table" for n in chunk) else 1,
            }
            task["translation_key"] = digest(json_text({"source": task["source_hash"], "context": around,
                "prompt": versions["translate"], "target": versions["target"], "mode": versions["mode"],
                "model": versions["model"], "format": FORMAT}))
            review_recipe = {"terms": selected_terms, "review": versions["review"], "repair": versions["repair"], "format": FORMAT}
            if local_figure_ids:
                review_recipe["figures"] = [{"sha256": parsed["figures"][id_]["sha256"],
                                             "bbox": parsed["figures"][id_]["bbox"]} for id_ in local_figure_ids]
            task["review_key"] = digest(json_text(review_recipe))
            task["cache_key"] = digest(json_text({"source": task["translation_key"], "review": task["review_key"],
                                                 "template": versions["head"]}))
            task["oversized"] = task["source_tokens_estimated"] > config["translation"]["hard_tokens"]
            manifest_tasks.append(task)
            parts = []
            for node in chunk:
                if node["tag"].startswith("h"):
                    parts.append("#" * int(node["tag"][1:]) + " " + node["text"])
                elif node["tag"] in {"figure", "table"}:
                    parts.append(node["html"])
                else:
                    parts.append(node["text"])
            write(base / f"{task_id}.md", "\n\n".join(parts) + "\n")
    run = {
        "format": FORMAT, "generation": generation, "pdf": relative(work, archive), "pdf_sha256": source_hash,
        "source_name": pdf.name, "pages": parsed["pages"], "toc": parsed["toc"], "figures": parsed["figures"],
        "inline_assets": parsed.get("inline_assets", {}),
        "tasks": manifest_tasks, "settings": config, "versions": versions, "parse_cached": cache_hit,
        "prepare_seconds": round(time.monotonic() - before, 6),
    }
    write_json(base / "manifest.json", run)
    write_json(work / "reports" / "pdf_analysis.json", analysis_view(parsed))
    return run


def verify_source(work: Path, task: dict) -> str:
    from .common import within

    source = within(work, task["source_path"])
    snippet = source.read_text(encoding="utf-8")
    if digest(snippet) != task["source_hash"]:
        raise TranslationError(f"Source hash mismatch: {task['task_id']}")
    return snippet
