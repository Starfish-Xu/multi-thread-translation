from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SKILL = Path(__file__).resolve().parents[2]
DEFAULTS = SKILL / "templates" / "config.toml"
FORMAT = 1


class TranslationError(Exception):
    pass


def digest(value: bytes | str) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".writing-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def write_json(path: Path, value: Any) -> Path:
    return write(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def within(root: Path, relative: str | Path) -> Path:
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root.resolve()):
        raise TranslationError(f"Path outside workspace: {relative}")
    return candidate


def relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def copy_verified(source: Path, target: Path, expected: str) -> None:
    if target.exists():
        if file_hash(target) == expected:
            return
        raise TranslationError(f"Archived input failed its hash check: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as origin, tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as destination:
        temporary = Path(destination.name)
        try:
            hash_state = hashlib.sha256()
            while chunk := origin.read(1024 * 1024):
                hash_state.update(chunk)
                destination.write(chunk)
            destination.close()
            if hash_state.hexdigest() != expected:
                raise TranslationError("PDF changed while it was being archived")
            os.replace(temporary, target)
        finally:
            destination.close()
            temporary.unlink(missing_ok=True)


def settings(work: Path, config: Path | None = None) -> dict[str, Any]:
    default = tomllib.loads(DEFAULTS.read_text(encoding="utf-8"))
    chosen = config or work / "config.toml"
    if chosen.is_file():
        overrides = tomllib.loads(chosen.read_text(encoding="utf-8-sig"))
        for key, value in overrides.items():
            if key not in default or not isinstance(value, dict):
                raise TranslationError(f"Unknown config section: {key}")
            extra = sorted(value.keys() - default[key].keys())
            if extra:
                raise TranslationError(f"Unknown config field in {key}: {', '.join(extra)}")
            default[key].update(value)
    elif config is not None:
        raise TranslationError(f"Config file does not exist: {config}")
    agent = default["agent"]
    content = default["translation"]
    pdf = default["pdf"]
    if not 1 <= agent["min_concurrency"] <= agent["default_concurrency"] <= agent["max_concurrency"] <= 64:
        raise TranslationError("Invalid agent concurrency range")
    if not 1 <= agent["global_concurrency"] <= 128:
        raise TranslationError("Invalid global concurrency")
    if not 1 <= agent["attempts"] <= 12 or not 10 <= agent["timeout_seconds"] <= 86400:
        raise TranslationError("Invalid agent attempt or timeout setting")
    if not 0 <= agent["platform_cap"] <= 64 or not 1 <= agent["review_rounds"] <= 12 or not 30 <= agent["lease_seconds"] <= 43200:
        raise TranslationError("Invalid platform cap, review rounds, or lease duration")
    if agent["adapter"] not in {"native", "codex-cli", "claude-cli"}:
        raise TranslationError("Unknown agent adapter")
    if not 64 <= content["target_tokens"] <= 50000 or content["hard_tokens"] < content["target_tokens"]:
        raise TranslationError("Invalid translation token budget")
    if not 72 <= pdf["dpi"] <= 600 or not 72 <= pdf["ocr_dpi"] <= 600:
        raise TranslationError("Invalid PDF render or OCR DPI")
    if pdf["tables"] not in {"auto", "all", "off"} or pdf["ocr"] not in {"auto", "off"}:
        raise TranslationError("Unsupported PDF strategy")
    if pdf["layout"] not in {"structured", "legacy"}:
        raise TranslationError("Unsupported PDF layout strategy")
    if content["mode"] not in {"enhanced", "legacy"} or not content["target_language"].strip():
        raise TranslationError("Invalid translation mode or target language")
    return default


def word_estimate(text: str) -> int:
    words = len(re.findall(r"[A-Za-z0-9]+", text))
    non_ascii = sum(ord(character) > 127 and not character.isspace() for character in text)
    return max(1, round(len(text) / 4.2), round(words * 1.27 + non_ascii * 0.85))


def log_event(work: Path, event: str, **values: Any) -> None:
    path = work / "logs" / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = json_text({"event": event, "ts": time.time(), **values}) + "\n"
    logger = logging.getLogger("mttranslation")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = logging.FileHandler(path, encoding="utf-8")
    try:
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.info(record.rstrip("\n"))
    finally:
        logger.removeHandler(handler)
        handler.close()


@contextmanager
def stage(work: Path, name: str, **values: Any) -> Iterator[None]:
    started = time.monotonic()
    wall_started = time.time()
    try:
        yield
    except BaseException as error:
        log_event(work, "stage", name=name, started=wall_started,
                  seconds=round(time.monotonic() - started, 6), status="failed",
                  error=type(error).__name__, **values)
        raise
    else:
        log_event(work, "stage", name=name, started=wall_started,
                  seconds=round(time.monotonic() - started, 6), status="ok", **values)


@contextmanager
def database(path: Path, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=20, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=20000")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        if immediate:
            connection.execute("BEGIN IMMEDIATE")
        yield connection
        if immediate:
            connection.commit()
    except BaseException:
        if immediate:
            connection.rollback()
        raise
    finally:
        connection.close()
