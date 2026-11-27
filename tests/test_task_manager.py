from __future__ import annotations

import concurrent.futures
import json
from pathlib import Path
import time

import pymupdf as fitz
import pytest

from mttranslation.common import TranslationError, database, settings, write
from mttranslation.compiler import compile_book, verify_release
from mttranslation.prepare import prepare
from mttranslation.queue import Queue


@pytest.fixture()
def project(tmp_path):
    pdf = tmp_path / "small.pdf"
    with fitz.open() as document:
        page = document.new_page(width=420, height=630)
        page.insert_text((32, 60), "The flow sensor reports 12.5 mL.")
        document.save(pdf)
    work = tmp_path / "work"
    queue = Queue(work)
    manifest = prepare(pdf, work, settings(work))
    queue.install(manifest)
    return pdf, queue, manifest


def approved_translation(queue, manifest, job):
    original = (queue.work / manifest["tasks"][0]["source_path"]).read_text(encoding="utf-8")
    translated = original.replace("The flow sensor reports 12.5 mL.", "流量传感器报告 12.5 mL。")
    assert translated != original
    return write(Path(job["output"]), translated)


def test_claim_is_exclusive(project):
    _, queue, _ = project
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as workers:
        claims = list(workers.map(lambda _: Queue(queue.work).claim(cap=4), range(4)))
    assert len([job for job in claims if job]) == 1


def test_expired_job_cannot_commit(project):
    _, queue, manifest = project
    job = queue.claim(cap=1)
    queue.begin(job["job_id"], "worker-a")
    approved_translation(queue, manifest, job)
    with database(queue.path, immediate=True) as conn:
        conn.execute("UPDATE jobs SET deadline=? WHERE id=?", (time.time() - 1, job["job_id"]))
    assert queue.recover()["expired"] == 1
    with pytest.raises(TranslationError, match="lease"):
        queue.ingest(job["job_id"], "worker-a")
    assert queue.snapshot()["status"] == {"RETRY_WAIT": 1}
    with database(queue.path, immediate=True) as conn:
        conn.execute("UPDATE tasks SET next_at=0")
    assert queue.claim(cap=1)["job_id"] != job["job_id"]


def test_recover_output_and_independent_review(project):
    _, queue, manifest = project
    job = queue.claim(cap=1)
    queue.begin(job["job_id"], "fixture-translator")
    approved_translation(queue, manifest, job)
    replacement = Queue(queue.work)
    assert replacement.recover()["recovered_outputs"][0]["state"] == "TRANSLATED"
    assert replacement.ingest(job["job_id"], "fixture-translator")["already_ingested"]
    review = replacement.claim(cap=1)
    with pytest.raises(TranslationError, match="independent"):
        replacement.begin(review["job_id"], "fixture-translator")
    replacement.begin(review["job_id"], "fixture-reviewer")
    write(Path(review["output"]), json.dumps({"issues": [], "figures": []}))
    assert replacement.ingest(review["job_id"], "fixture-reviewer")["state"] == "QA_PASSED"
    compiled = compile_book(replacement, draft=False)
    assert compiled["checked_ids"] == 1 and compiled["missing_ids"] == 0
    assert verify_release(replacement)["valid"]
    assert compile_book(replacement, draft=False)["docx_reused"]
    assert replacement.snapshot()["status"] == {"VERIFIED": 1}


def test_repair_when_glossary_changes(project):
    pdf, queue, manifest = project
    job = queue.claim(cap=1)
    queue.begin(job["job_id"], "fixture-translator")
    approved_translation(queue, manifest, job)
    queue.ingest(job["job_id"], "fixture-translator")
    glossary = write(queue.work / "glossary.toml", '[[terms]]\nsource="flow sensor"\ntarget="流量探头"')
    advanced = prepare(pdf, queue.work, settings(queue.work), glossary=glossary)
    assert queue.install(advanced)["recheck"] == 1
    repair = queue.claim(cap=1)
    assert repair["phase"] == "repair"
    assert len(repair["repair_ids"]) == 1
    id_ = repair["repair_ids"][0]
    write(Path(repair["output"]), f'<section data-task="task-00001"><p id="{id_}" data-page="1" class="body">流量探头报告 12.5 mL。</p></section>')
    queue.begin(repair["job_id"], "fixture-repair")
    assert queue.ingest(repair["job_id"], "fixture-repair")["phase"] == "review"
