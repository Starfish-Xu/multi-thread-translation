from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from lxml import etree as ET

from .common import SKILL, TranslationError, database, digest, file_hash, json_text, log_event, read_json, relative, stage, within, write, write_json
from .pdf import document
from .prepare import verify_source
from .quality import check, check_images, parse_review, repairs, strict, unfence

SCHEMA = """
CREATE TABLE IF NOT EXISTS project(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, enabled INTEGER NOT NULL, rank INTEGER NOT NULL, priority INTEGER NOT NULL,
  translation_key TEXT NOT NULL, review_key TEXT NOT NULL, cache_key TEXT NOT NULL,
  phase TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL DEFAULT 0, job_id TEXT, artifact TEXT, artifact_sha TEXT,
  authors TEXT NOT NULL DEFAULT '[]', findings TEXT NOT NULL DEFAULT '[]', rounds INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL, generation TEXT NOT NULL, phase TEXT NOT NULL,
  status TEXT NOT NULL, claimed REAL NOT NULL, started REAL, deadline REAL NOT NULL,
  finished REAL, agent_ref TEXT, adapter TEXT, error TEXT, usage TEXT, chars INTEGER,
  release_refs TEXT
);
CREATE INDEX IF NOT EXISTS queue_ready ON tasks(enabled,status,next_at,priority,rank);
CREATE INDEX IF NOT EXISTS jobs_recent ON jobs(claimed);
"""

ACTIVE = ("CLAIMED", "RUNNING")
READY = ("PENDING", "TRANSLATED", "RETRY_WAIT")
ACCEPTED = ("QA_PASSED", "COMPILED", "VERIFIED")
FINISHED = ("SUCCEEDED", "FAILED", "EXPIRED", "CANCELLED")


def budget_path() -> Path:
    root = os.environ.get("MTT_STATE_ROOT") or os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME")
    base = Path(root).expanduser() if root else Path.home() / ".local" / "state"
    return base.resolve() / "multi-thread-translation" / "workers.sqlite3"


class Queue:
    def __init__(self, work: Path):
        self.work = work.resolve()
        self.path = self.work / "state" / "tasks.sqlite3"
        self.budget_path = budget_path()
        self._cached_manifest = None
        with database(self.path) as conn:
            conn.executescript(SCHEMA)

    def _budget(self, job: str | None, deadline: float = 0, cap: int | None = None) -> bool:
        with database(self.budget_path, immediate=True) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS slots(id TEXT PRIMARY KEY, deadline REAL NOT NULL)")
            conn.execute("DELETE FROM slots WHERE deadline <= ?", (time.time(),))
            if job is None:
                return False
            if cap is None:
                conn.execute("DELETE FROM slots WHERE id=?", (job,))
                return True
            n = conn.execute("SELECT count(*) FROM slots").fetchone()[0]
            if n >= cap:
                return False
            conn.execute("INSERT INTO slots VALUES (?,?)", (job, deadline))
            return True

    def manifest(self, conn=None) -> dict:
        if conn is None:
            with database(self.path) as opened:
                return self.manifest(opened)
        row = conn.execute("SELECT value FROM project WHERE key='generation'").fetchone()
        if row is None:
            raise TranslationError("Prepare a PDF in this workspace first")
        if self._cached_manifest is not None and self._cached_manifest["generation"] == row[0]:
            return self._cached_manifest
        file = within(self.work, Path("manifest") / row[0] / "manifest.json")
        manifest = read_json(file)
        if manifest["generation"] != row[0]:
            raise TranslationError("Workspace manifest generation does not match the queue")
        self._cached_manifest = manifest
        return manifest

    def install(self, manifest: dict) -> dict:
        self.expire()
        summary = {"reused": 0, "recheck": 0, "pending": 0}
        with database(self.path, immediate=True) as conn:
            if conn.execute("SELECT 1 FROM tasks WHERE enabled=1 AND status IN ('CLAIMED','RUNNING')").fetchone():
                raise TranslationError("Active jobs hold leases. Finish or recover them before replacing the manifest.")
            old = {row["id"]: row for row in conn.execute("SELECT * FROM tasks")}
            generation = conn.execute("SELECT value FROM project WHERE key='generation'").fetchone()
            previous = self.manifest(conn) if generation else None
            old_tasks = {}
            if previous and previous["pdf_sha256"] == manifest["pdf_sha256"] and all(
                previous["versions"].get(key) == manifest["versions"].get(key) for key in ("target", "mode", "model", "format")
            ):
                old_tasks = {item["task_id"]: item for item in previous["tasks"]}
            conn.execute("UPDATE tasks SET enabled=0")
            for new in manifest["tasks"]:
                id_ = new["task_id"]
                row = old.get(id_)
                base = (new["rank"], new["priority"], new["translation_key"], new["review_key"], new["cache_key"])
                compatible = row is not None and row["translation_key"] == new["translation_key"]
                old_task = old_tasks.get(id_)
                unchanged = (
                    row is not None and row["enabled"] and row["status"] in ACCEPTED and old_task is not None
                    and all(old_task.get(key) == new.get(key) for key in ("source_hash", "context", "type"))
                )
                if unchanged and not compatible and row["artifact"]:
                    artifact = within(self.work, row["artifact"])
                    if artifact.is_file() and file_hash(artifact) == row["artifact_sha"]:
                        check_result = check(verify_source(self.work, new), artifact.read_text(encoding="utf-8"), new["terms"])
                        compatible = check_result["ok"]
                valid = False
                if compatible and row["artifact"]:
                    path = within(self.work, row["artifact"])
                    valid = path.is_file() and file_hash(path) == row["artifact_sha"]
                if compatible and row["review_key"] == new["review_key"] and (valid or not row["artifact"]):
                    status = "QA_PASSED" if row["cache_key"] != new["cache_key"] and row["status"] in ACCEPTED else row["status"]
                    conn.execute("""UPDATE tasks SET enabled=1, rank=?, priority=?, translation_key=?, review_key=?,
                                  cache_key=?, status=? WHERE id=?""", (*base, status, id_))
                    summary["reused" if valid else "pending"] += 1
                    continue
                if compatible and valid:
                    source = verify_source(self.work, new)
                    candidate = within(self.work, row["artifact"]).read_text(encoding="utf-8")
                    result = check(source, candidate, new["terms"])
                    phase = "review" if result["ok"] else "repair"
                    preserved = (phase, "TRANSLATED", row["artifact"], row["artifact_sha"], row["authors"],
                                 json_text(result["issues"]), 0)
                    summary["recheck"] += 1
                else:
                    preserved = ("translate", "PENDING", None, None, "[]", "[]", 0)
                    summary["pending"] += 1
                conn.execute("""INSERT INTO tasks(id,enabled,rank,priority,translation_key,review_key,cache_key,phase,
                              status,artifact,artifact_sha,authors,findings,rounds)
                              VALUES (?,1,?,?,?,?,?,?,?,?,?,?,?,?)
                              ON CONFLICT(id) DO UPDATE SET enabled=1, rank=excluded.rank, priority=excluded.priority,
                                translation_key=excluded.translation_key, review_key=excluded.review_key, cache_key=excluded.cache_key,
                                phase=excluded.phase, status=excluded.status, artifact=excluded.artifact,
                                artifact_sha=excluded.artifact_sha, authors=excluded.authors, findings=excluded.findings,
                                rounds=excluded.rounds, attempts=0, next_at=0, job_id=NULL""", (id_, *base, *preserved))
            conn.execute("INSERT OR REPLACE INTO project VALUES ('generation',?)", (manifest["generation"],))
        return summary

    def _finish_failure(self, conn, task, job, code: str, detail: str, options: dict, *, expire: bool = False) -> dict:
        attempts = task["attempts"]
        retry = attempts < options["attempts"] and code != "cancelled"
        next_at = time.time() + min(30, 2 ** max(0, attempts - 1)) if retry else 0
        state = "RETRY_WAIT" if retry else "CANCELLED" if code == "cancelled" else "QUARANTINED"
        conn.execute("UPDATE tasks SET status=?, next_at=?, job_id=NULL WHERE id=? AND job_id=?",
                     (state, next_at, task["id"], job["id"]))
        conn.execute("UPDATE jobs SET status=?, finished=?, error=? WHERE id=?",
                     ("EXPIRED" if expire else "CANCELLED" if code == "cancelled" else "FAILED",
                      time.time(), json_text({"code": code, "detail": detail[:1800]}), job["id"]))
        return {"job": job["id"], "task": task["id"], "state": state, "code": code, "detail": detail[:1800]}

    def expire(self) -> int:
        released = []
        with database(self.path, immediate=True) as conn:
            if not conn.execute("SELECT 1 FROM project WHERE key='generation'").fetchone():
                return 0
            rows = conn.execute("""SELECT j.* FROM jobs j JOIN tasks t ON t.job_id=j.id
                                    WHERE t.status IN ('CLAIMED','RUNNING') AND j.deadline<=?""",
                                (time.time(),)).fetchall()
            if not rows:
                return 0
            options = self.manifest(conn)["settings"]["agent"]
            for job in rows:
                task = conn.execute("SELECT * FROM tasks WHERE id=?", (job["task_id"],)).fetchone()
                self._finish_failure(conn, task, job, "expired", "Job lease expired", options, expire=True)
                released.append(job["id"])
        for job in released:
            self._budget(job)
            log_event(self.work, "job_expired", job=job)
        return len(released)

    def recover(self, *, retry_quarantined: bool = False) -> dict:
        recovered = []
        with database(self.path) as conn:
            jobs = conn.execute("""SELECT j.* FROM jobs j JOIN tasks t ON t.job_id=j.id WHERE
                                   t.status IN ('CLAIMED','RUNNING') AND j.adapter='native' AND j.agent_ref IS NOT NULL
                                   """).fetchall()
        for job in jobs:
            output = self.output_path(job["id"], job["phase"])
            if output.is_file() and output.stat().st_mtime <= job["deadline"]:
                recovered.append(self.ingest(job["id"], job["agent_ref"]))
        count = self.expire()
        manual = 0
        if retry_quarantined:
            with database(self.path, immediate=True) as conn:
                manual = conn.execute("""UPDATE tasks SET status='PENDING',attempts=0,next_at=0,rounds=0
                                         WHERE enabled=1 AND status IN ('QUARANTINED','CANCELLED','FAILED')""").rowcount
        return {"recovered_outputs": recovered, "expired": count, "requeued": manual}

    def task_dir(self, job: str) -> Path:
        if len(job) != 32 or any(c not in "0123456789abcdef" for c in job):
            raise TranslationError("Invalid Job ID")
        return within(self.work, Path("jobs") / job)

    def output_path(self, job: str, phase: str) -> Path:
        return within(self.task_dir(job), "result.json" if phase == "review" else "result.html")

    def claim(self, *, cap: int, phase: str | None = None, adapter: str = "native") -> dict | None:
        job_id = uuid.uuid4().hex
        reserved = False
        self.expire()
        try:
            with database(self.path, immediate=True) as conn:
                manifest = self.manifest(conn)
                options = manifest["settings"]["agent"]
                ceiling = min(options["max_concurrency"], options["platform_cap"] or options["max_concurrency"])
                if not 1 <= cap <= ceiling:
                    raise TranslationError("Claim concurrency must be within the project's configured range")
                active = conn.execute("SELECT count(*) FROM tasks WHERE enabled=1 AND status IN ('CLAIMED','RUNNING')").fetchone()[0]
                if active >= cap:
                    return None
                params = [time.time()]
                phase_filter = ""
                if phase:
                    phase_filter = " AND phase=?"
                    params.append(phase)
                task = conn.execute("""SELECT * FROM tasks WHERE enabled=1 AND status IN ('PENDING','TRANSLATED','RETRY_WAIT')
                    AND phase != 'done' AND next_at <= ?""" + phase_filter + """
                    ORDER BY CASE phase WHEN 'repair' THEN 0 WHEN 'review' THEN 1 ELSE 2 END, priority DESC, rank LIMIT 1""",
                    params).fetchone()
                if task is None:
                    return None
                timestamp = time.time()
                deadline = timestamp + max(options["lease_seconds"], options["timeout_seconds"] + 25)
                reserved = self._budget(job_id, deadline, options["global_concurrency"])
                if not reserved:
                    return None
                conn.execute("UPDATE tasks SET status='CLAIMED',attempts=attempts+1,job_id=? WHERE id=?", (job_id, task["id"]))
                conn.execute("""INSERT INTO jobs(id,task_id,generation,phase,status,claimed,deadline,adapter)
                                VALUES (?,?,?,?,'CLAIMED',?,?,?)""",
                             (job_id, task["id"], manifest["generation"], task["phase"], timestamp, deadline, adapter))
                contract = self._contract(manifest, task, job_id, deadline)
        except BaseException:
            if reserved:
                self._budget(job_id)
            raise
        log_event(self.work, "job_claimed", job=job_id, task=contract["task_id"], role=contract["phase"])
        return contract

    def _contract(self, manifest: dict, row, job_id: str, deadline: float) -> dict:
        task = manifest["tasks"][row["rank"] - 1]
        phase = row["phase"]
        source = verify_source(self.work, task)
        target = ""
        if row["artifact"]:
            path = within(self.work, row["artifact"])
            if not path.is_file() or file_hash(path) != row["artifact_sha"]:
                raise TranslationError(f"Accepted fragment changed on disk: {row['id']}")
            target = path.read_text(encoding="utf-8")
        source_ids = []
        issues = json.loads(row["findings"])
        if phase == "repair":
            source_ids = self._repair_ids(source, issues)
            source = self._select(source, source_ids)
            target = self._select(target, source_ids)
        local_figures = [manifest["figures"][i] for i in task["figure_ids"]]
        if phase == "repair":
            local_figures = [fig for fig in local_figures if any(id_ == fig["id"] or id_.startswith(fig["id"] + "-") for id_ in source_ids)]
        template = (SKILL / "templates" / f"{'translator' if phase == 'translate' else 'reviewer' if phase == 'review' else 'repair'}_task.md").read_text(encoding="utf-8")
        fields = {
            "LANGUAGE": manifest["settings"]["translation"]["target_language"],
            "TASK": task["task_id"],
            "TERMS": json_text(task["terms"]),
            "CONTEXT": json_text(task["context"]),
            "SOURCE": source,
            "TARGET": target,
            "FINDINGS": json_text(issues),
            "IDS": json_text(source_ids),
            "FIGURES": json_text([{k: f[k] for k in ("id", "page", "bbox", "caption_ids", "pixels")} for f in local_figures]),
        }
        import re

        request = re.sub(r"\{\{([A-Z]+)\}\}", lambda match: fields[match[1]], template)
        path = self.task_dir(job_id)
        paths = [str(within(self.work, f["path"])) for f in local_figures]
        if phase == "review" and local_figures:
            previews = []
            with document(within(self.work, manifest["pdf"])) as source_pdf:
                for page_no in sorted({f["page"] for f in local_figures}):
                    preview = self.work / "previews" / manifest["pdf_sha256"] / f"p{page_no:06d}.jpg"
                    if not preview.is_file():
                        pixels = source_pdf[page_no - 1].get_pixmap(dpi=115, alpha=False, annots=False)
                        write(preview, pixels.tobytes("jpeg", jpg_quality=86))
                    paths.append(str(preview))
                    previews.append(page_no)
            request += "\n\n裁图之后的附件是对应的原始整页预览，页码顺序为 " + json_text(previews) + "。用整页确认裁切边缘及图注归属。\n"
        math_assets = []
        for image in strict(source).iter("img"):
            if image.get("class") == "source-math-image":
                source_path = image.get("src", "")
                sha = image.get("data-sha256")
                file = within(self.work, source_path)
                if not sha or manifest.get("inline_assets", {}).get(source_path) != sha or not file.is_file() or file_hash(file) != sha:
                    raise TranslationError(f"Missing or damaged formula image: {image.get('data-ref')}")
                paths.append(str(file))
                math_assets.append(image.get("data-ref"))
        if math_assets:
            request += "\n\n最后一组附件是按以下顺序排列的原公式裁图。" + json_text(math_assets) + "。核对行内或独立位置，保留引用。\n"
        prompt_file = write(path / "task.md", request)
        output_file = self.output_path(job_id, phase)
        contract = {"job_id": job_id, "task_id": task["task_id"], "phase": phase, "deadline": deadline,
                    "prompt": str(prompt_file), "output": str(output_file), "images": paths,
                    "source_hash": task["source_hash"], "repair_ids": source_ids,
                    "exclude_agents": json.loads(row["authors"]) if phase == "review" else []}
        write_json(path / "contract.json", contract)
        return contract

    def _repair_ids(self, fragment: str, issues: list[dict]) -> list[str]:
        root = strict(fragment)
        found = {issue.get("id") for issue in issues if issue.get("id")}
        all_ids = []
        for node in root.iter():
            id_ = node.get("id")
            if id_ in found and not any(parent.get("id") in found for parent in node.iterancestors()):
                all_ids.append(id_)
        if not all_ids or not found <= {node.get("id") for node in root.iter()}:
            raise TranslationError("No aligned source IDs for local repair")
        return all_ids

    def _select(self, fragment: str, ids: list[str]) -> str:
        root = strict(fragment)
        selected = ET.Element(root.tag, root.attrib)
        for node in list(root.iter()):
            if node.get("id") in ids:
                node.tail = None
                selected.append(node)
        return ET.tostring(selected, encoding="unicode")

    def begin(self, job_id: str, agent_ref: str) -> None:
        if not agent_ref.strip() or len(agent_ref) > 220:
            raise TranslationError("An observed Agent or execution ID is required")
        with database(self.path, immediate=True) as conn:
            job, task, _ = self._current(conn, job_id)
            if job["phase"] == "review" and agent_ref in json.loads(task["authors"]):
                raise TranslationError("Reviewer must use an independent Agent context")
            if job["started"] is not None and job["agent_ref"] != agent_ref:
                raise TranslationError("Job has already started with another Agent")
            now = time.time()
            conn.execute("UPDATE jobs SET status='RUNNING',started=COALESCE(started,?),agent_ref=? WHERE id=?", (now, agent_ref, job_id))
            conn.execute("UPDATE tasks SET status='RUNNING' WHERE id=?", (task["id"],))
        log_event(self.work, "job_started", job=job_id, agent=agent_ref)

    def _current(self, conn, job_id: str, *, finished_output: bool = False):
        self.task_dir(job_id)
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job is None:
            raise TranslationError(f"Unknown Job ID: {job_id}")
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (job["task_id"],)).fetchone()
        manifest = self.manifest(conn)
        if task is None or task["job_id"] != job_id or task["status"] not in ACTIVE or job["generation"] != manifest["generation"]:
            raise TranslationError(f"Job {job_id} no longer owns the current task lease")
        if time.time() >= job["deadline"]:
            output = self.output_path(job_id, job["phase"])
            recoverable = finished_output and job["adapter"] == "native" and job["agent_ref"] and output.is_file()
            if not recoverable or not job["claimed"] - 1 <= output.stat().st_mtime <= job["deadline"]:
                raise TranslationError(f"Job {job_id} no longer owns the current task lease")
        return job, task, manifest

    def fail(self, job_id: str, code: str, detail: str) -> dict:
        with database(self.path, immediate=True) as conn:
            job, task, manifest = self._current(conn, job_id)
            outcome = self._finish_failure(conn, task, job, code, detail, manifest["settings"]["agent"])
        self._budget(job_id)
        log_event(self.work, "job_failed", **outcome)
        return outcome

    def ingest(self, job_id: str, agent_ref: str, usage: dict | None = None) -> dict:
        self.task_dir(job_id)
        with database(self.path, immediate=True) as conn:
            existing = conn.execute("SELECT status, task_id FROM jobs WHERE id=?", (job_id,)).fetchone()
            if existing and existing["status"] == "SUCCEEDED":
                return {"job": job_id, "task": existing["task_id"], "already_ingested": True}
            job, row, manifest = self._current(conn, job_id, finished_output=True)
            if not agent_ref.strip() or job["agent_ref"] and job["agent_ref"] != agent_ref:
                raise TranslationError("Agent identity does not match the active Job")
            if job["phase"] == "review" and agent_ref in json.loads(row["authors"]):
                raise TranslationError("Reviewer must use an independent Agent context")
            task = manifest["tasks"][row["rank"] - 1]
            try:
                with stage(self.work, "html_check" if job["phase"] != "review" else "semantic_check", job=job_id):
                    result = self._ingest(manifest, task, job, row, agent_ref)
            except (TranslationError, OSError, UnicodeError, ValueError) as error:
                result = self._finish_failure(conn, row, job, "artifact", str(error), manifest["settings"]["agent"])
            else:
                conn.execute("""UPDATE tasks SET status=?,phase=?,attempts=0,next_at=0,job_id=NULL,
                             artifact=?,artifact_sha=?,authors=?,findings=?,rounds=? WHERE id=? AND job_id=?""",
                             (result["state"], result["phase"], result["artifact"], result["artifact_sha"],
                              json_text(result["authors"]), json_text(result["findings"]), result["rounds"], row["id"], job_id))
                conn.execute("""UPDATE jobs SET status='SUCCEEDED',agent_ref=?,finished=?,chars=?,usage=?,
                              release_refs=? WHERE id=?""",
                             (agent_ref, time.time(), result["chars"], json_text(usage) if usage else None,
                              json_text({"state": result["state"], "artifact": result["artifact"]}), job_id))
                result = {k: result[k] for k in ("state", "phase", "chars", "findings")}
                result |= {"job": job_id, "task": row["id"]}
        self._budget(job_id)
        log_event(self.work, "job_ingested", **result)
        return result

    def _ingest(self, manifest: dict, task: dict, job, row, agent_ref: str) -> dict:
        phase = job["phase"]
        path = self.output_path(job["id"], phase)
        if not path.is_file():
            raise TranslationError("Expected output file is missing")
        raw = path.read_text(encoding="utf-8-sig")
        src = verify_source(self.work, task)
        artifact, artifact_sha = row["artifact"], row["artifact_sha"]
        authors, rounds = json.loads(row["authors"]), row["rounds"]
        max_rounds = manifest["settings"]["agent"]["review_rounds"]
        next_phase, state, chars = "review", "TRANSLATED", 0
        findings = []
        if phase == "review":
            candidate = within(self.work, artifact)
            if not candidate.is_file() or file_hash(candidate) != artifact_sha:
                raise TranslationError("Candidate changed since translation")
            check_images(self.work, manifest["figures"], task["figure_ids"])
            rules = check(src, candidate.read_text(encoding="utf-8"), task["terms"])
            review = parse_review(raw, task)
            write_json(path.with_name("review.json"), review)
            findings = rules["issues"] + [i for i in review["issues"] if i["severity"] == "error"]
            failures = [fig for fig in review["figures"] if fig["status"] != "pass"]
            if failures:
                return {"state": "QUARANTINED", "phase": "review", "artifact": artifact, "artifact_sha": artifact_sha,
                        "authors": authors, "findings": findings + failures, "rounds": rounds, "chars": 0}
            if findings:
                self._repair_ids(src, findings)
                next_phase, state = "repair", "TRANSLATED" if rounds < max_rounds else "QUARANTINED"
            else:
                next_phase, state, chars = "done", "QA_PASSED", rules["visible_chars"]
        else:
            candidate = unfence(raw)
            if phase == "repair":
                saved = within(self.work, artifact)
                if file_hash(saved) != artifact_sha:
                    raise TranslationError("Candidate changed since repair was assigned")
                contract = read_json(path.with_name("contract.json"))
                candidate = repairs(saved.read_text(encoding="utf-8"), raw, task["task_id"], contract["repair_ids"])
                rounds += 1
            strict(candidate)
            rules = check(src, candidate, task["terms"])
            write_json(path.with_name("rules.json"), rules)
            findings = rules["issues"]
            if findings:
                if any(not issue.get("id") for issue in findings):
                    raise TranslationError("Fragment failed alignment or structure checks")
                self._repair_ids(src, findings)
                next_phase, state = "repair", "TRANSLATED" if rounds < max_rounds else "QUARANTINED"
            elif rules["warnings"]:
                findings = rules["warnings"]
            saved = write(path.with_name("accepted.html"), candidate)
            artifact, artifact_sha = relative(self.work, saved), digest(candidate)
            authors = sorted(set(authors + [agent_ref]))
            if rules["ok"]:
                chars = rules["visible_chars"]
        return {"state": state, "phase": next_phase, "artifact": artifact, "artifact_sha": artifact_sha, "authors": authors,
                "findings": findings, "rounds": rounds, "chars": chars}

    def snapshot(self, *, detail: bool = False) -> dict:
        with database(self.path) as conn:
            manifest = self.manifest(conn)
            group = {row["status"]: row["count"] for row in conn.execute(
                "SELECT status,count(*) AS count FROM tasks WHERE enabled=1 GROUP BY status"
            )}
            future = conn.execute("SELECT min(next_at) FROM tasks WHERE enabled=1 AND status='RETRY_WAIT'").fetchone()[0]
            if detail:
                tasks = [dict(row) for row in conn.execute("SELECT * FROM tasks WHERE enabled=1 ORDER BY rank")]
                jobs = [dict(row) for row in conn.execute("SELECT * FROM jobs WHERE generation=? ORDER BY claimed", (manifest["generation"],))]
            else:
                tasks = None
                jobs = conn.execute("SELECT count(*) FROM jobs WHERE generation=?", (manifest["generation"],)).fetchone()[0]
        return {"generation": manifest["generation"], "total": sum(group.values()), "status": group,
                "next_retry": future, "tasks": tasks, "jobs": jobs}
