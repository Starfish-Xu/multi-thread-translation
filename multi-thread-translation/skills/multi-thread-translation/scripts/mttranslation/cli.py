from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from zipfile import BadZipFile

from lxml import etree as ET

from . import __version__
from .common import DEFAULTS, SKILL, TranslationError, log_event, settings, stage, write, write_json
from .compiler import compile_book, verify_release
from .pdf import extract
from .prepare import analysis_view, prepare
from .queue import Queue
from .reporting import benchmark, performance, sample_args
from .scheduler import run_queue


def path(text: str) -> Path:
    return Path(text).expanduser().resolve()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="mtt", description="多线程翻译 · 大型 PDF 的译文控制面")
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument("--work", type=path, help="Project artifact root")
    root.add_argument("--config", type=path, help="Optional TOML overrides")
    cmds = root.add_subparsers(dest="command", required=True)
    cmds.add_parser("env", help="Inspect dependencies and platform commands")
    cmds.add_parser("init-config", help="Copy defaults into the project")
    a = cmds.add_parser("analyze", help="Read a PDF and report layout and source coverage")
    a.add_argument("pdf", type=path)
    a = cmds.add_parser("prepare", help="Archive PDF, build work packages and synchronize the queue")
    a.add_argument("pdf", type=path)
    a.add_argument("--glossary", type=path)
    a.add_argument("--mode", choices=["legacy", "enhanced"])
    a.add_argument("--model")
    a = cmds.add_parser("claim", help="Reserve ready work packages for host-native agents")
    a.add_argument("--slots", type=int, required=True)
    a.add_argument("--count", type=int, default=1)
    a.add_argument("--phase", choices=["translate", "review", "repair"])
    a = cmds.add_parser("begin", help="Bind a reserved job to a real agent")
    a.add_argument("job")
    a.add_argument("--agent", required=True)
    a = cmds.add_parser("ingest", help="Validate a job's dedicated result")
    a.add_argument("job")
    a.add_argument("--agent", required=True)
    a = cmds.add_parser("fail", help="Record a native agent failure")
    a.add_argument("job")
    a.add_argument("--code", default="agent")
    a.add_argument("--detail", required=True)
    a = cmds.add_parser("recover", help="Ingest completed output and resolve expired leases")
    a.add_argument("--retry-quarantined", action="store_true")
    a = cmds.add_parser("status", help="Read current task states")
    a.add_argument("--detail", action="store_true")
    a = cmds.add_parser("run", help="Process persistent jobs with a headless CLI")
    a.add_argument("--backend", choices=["codex-cli", "claude-cli"])
    a.add_argument("--concurrency", type=int)
    a.add_argument("--fixed", action="store_true")
    a.add_argument("--max-jobs", type=int)
    a = cmds.add_parser("compile", help="Merge HTML and build a verified editable DOCX")
    a.add_argument("--draft", action="store_true")
    a.add_argument("--pdf", action="store_true")
    a = cmds.add_parser("verify", help="Check a DOCX against its release record")
    a.add_argument("--docx", type=path)
    cmds.add_parser("report", help="Measure actual job events and stage times")
    a = cmds.add_parser("benchmark", help="Run a real provider benchmark across concurrency levels")
    a.add_argument("--sample", required=True, action="append", help="NAME=PDF")
    a.add_argument("--counts", type=int, nargs="+", default=[4, 8, 10, 12, 16])
    a.add_argument("--repeats", type=int, default=3)
    a.add_argument("--backend", choices=["codex-cli", "claude-cli"], default="codex-cli")
    a.add_argument("--model")
    return root


def environment() -> dict:
    return {"skill_version": __version__, "python": sys.version.split()[0], "interpreter": sys.executable,
            "sqlite": sqlite3.sqlite_version,
            "packages": {name: importlib.metadata.version(name) for name in
                         ("PyMuPDF", "Pillow", "beautifulsoup4", "lxml", "python-docx")},
            "bundled_ocr_languages": sorted(p.stem for p in (SKILL / "assets" / "tessdata").glob("*.traineddata")),
            "executables": {name: shutil.which(name) for name in ("codex", "claude", "workbuddy", "tesseract", "soffice", "powershell.exe", "uv")},
            "adapters": {"native": "host dispatch and explicit ingestion",
                         "codex-cli": "requires successful real probe and configured model",
                         "claude-cli": "requires successful real probe and configured model"}}


def dispatch(args) -> dict:
    cmd, work = args.command, args.work
    if cmd == "env":
        return environment()
    if work is None:
        raise TranslationError("Provide a project directory with --work")
    if cmd == "init-config":
        config = work / "config.toml"
        if config.exists():
            raise TranslationError(f"Project config already exists: {config}")
        write(config, DEFAULTS.read_bytes())
        return {"config": str(config)}
    config = settings(work, args.config)
    if cmd == "analyze":
        with stage(work, "pdf_analyze"):
            result = analysis_view(extract(args.pdf, work, config, materialize=False))
            out = write_json(work / "reports" / "pdf_analysis.json", result)
        return {"report": str(out), "page_count": result["page_count"], **result["summary"]}
    if cmd == "benchmark":
        if args.model:
            config["agent"]["model"] = args.model
        result = benchmark(work, sample_args(args.sample), config, backend=args.backend, counts=args.counts, repeats=args.repeats)
        return {key: result[key] for key in ("root", "csv", "chart", "recommended_levels", "provider_probe")}
    queue = Queue(work)
    if cmd == "prepare":
        if args.mode:
            config["translation"]["mode"] = args.mode
        if args.model:
            config["agent"]["model"] = args.model
        manifest = prepare(args.pdf, work, config, glossary=args.glossary)
        change = queue.install(manifest)
        return {"project": str(work), "generation": manifest["generation"], "pages": len(manifest["pages"]),
                "tasks": len(manifest["tasks"]), "figures": len(manifest["figures"]),
                "parse_cached": manifest["parse_cached"], "queue": change,
                "blocked_pages": [page["page"] for page in manifest["pages"] if page["blockers"]],
                "oversized_tasks": [task["task_id"] for task in manifest["tasks"] if task["oversized"]]}
    if cmd == "claim":
        if not 1 <= args.count <= args.slots:
            raise TranslationError("Claim count must be positive and no higher than the host's slots")
        jobs = []
        for _ in range(args.count):
            job = queue.claim(cap=args.slots, phase=args.phase)
            if job is None:
                break
            jobs.append(job)
        return {"jobs": jobs}
    if cmd == "begin":
        queue.begin(args.job, args.agent)
        return {"job": args.job, "state": "RUNNING"}
    if cmd == "ingest":
        return queue.ingest(args.job, args.agent)
    if cmd == "fail":
        return queue.fail(args.job, args.code, args.detail)
    if cmd == "recover":
        return queue.recover(retry_quarantined=args.retry_quarantined)
    if cmd == "status":
        return queue.snapshot(detail=args.detail)
    if cmd == "run":
        selected = args.backend or queue.manifest()["settings"]["agent"]["adapter"]
        if selected == "native":
            raise TranslationError("Native mode uses claim, begin, ingest and the host's real Agent dispatch")
        return asyncio.run(run_queue(queue, backend=selected, concurrency=args.concurrency, fixed=args.fixed, max_jobs=args.max_jobs))
    if cmd == "compile":
        return compile_book(queue, draft=args.draft, pdf=args.pdf,
                            output_settings=config["output"] if args.config else None)
    if cmd == "verify":
        return verify_release(queue, args.docx)
    return performance(queue)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    args = parser().parse_args()
    started = time.monotonic()
    try:
        result = dispatch(args)
    except KeyboardInterrupt:
        print("Interrupted. Task state and artifacts can be recovered.", file=sys.stderr)
        return 130
    except (TranslationError, ValueError, OSError, sqlite3.Error, ET.XMLSyntaxError, BadZipFile, KeyError, TypeError) as error:
        print(json.dumps({"error": str(error), "command": args.command}, ensure_ascii=False), file=sys.stderr)
        return 1
    if args.work is not None:
        log_event(args.work, "command", command=args.command, seconds=round(time.monotonic() - started, 6))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
