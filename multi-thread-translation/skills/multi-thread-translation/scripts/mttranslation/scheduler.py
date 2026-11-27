from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from pathlib import Path

from .common import TranslationError, log_event, write, write_json
from .queue import Queue

RETRY_SIGNAL = {"limit", "timeout", "transport"}


def classify(text: str) -> str:
    value = text.lower()
    if re.search(r"rate[ -]limit|too many requests|usage limit|\b429\b|quota exceeded", value):
        return "limit"
    if re.search(r"timed out|timeout|deadline exceeded", value):
        return "timeout"
    if re.search(r"stream disconnected|connection|network|websocket|transport|status 5\d\d", value):
        return "transport"
    if re.search(r"\b401\b|\b403\b|log[ -]?in|authenticat", value):
        return "auth"
    return "provider"


def redacted(text: str) -> str:
    return re.sub(r"(?i)(bearer\s+\S+|sk-[a-z0-9_-]{12,}|eyJ[a-z0-9_.-]{20,})", "[redacted]", text)


def event_records(data: bytes) -> list[dict]:
    records = []
    for line in data.decode("utf-8", "replace").splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and isinstance(value.get("type"), str):
            records.append(value)
    return records


def actual_usage(data: dict | None) -> dict:
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if key in {
        "input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens",
        "cache_read_input_tokens", "cache_creation_input_tokens"
    } and type(value) is int and value >= 0}


class Provider:
    def __init__(self, queue: Queue, name: str):
        self.queue = queue
        self.name = name
        self.options = queue.manifest()["settings"]["agent"]
        self.model = self.options["model"].strip()
        self.exe = shutil.which("codex" if name == "codex-cli" else "claude")
        if not self.exe:
            raise TranslationError(f"The {name} executable is unavailable")
        if not self.model:
            raise TranslationError("Set [agent].model to a model supported by this CLI and rerun prepare")

    def command(self, job: dict, raw: Path) -> list[str]:
        if self.name == "codex-cli":
            return [self.exe, "-a", "never", "exec", "--json", "--ephemeral", "--ignore-user-config",
                    "--skip-git-repo-check", "--sandbox", "read-only", "--color", "never", "--disable", "shell_tool",
                    "--disable", "apps", "--disable", "plugins", "--disable", "memories", "--model", self.model,
                    "--cd", str(raw.parent), "--output-last-message", str(raw),
                    *["--image=" + path for path in job["images"]], "-"]
        if job["images"]:
            raise TranslationError("Claude CLI image attachment capability is unverified. Use host-native dispatch for image jobs.")
        return [self.exe, "-p", "--output-format", "stream-json", "--verbose", "--model", self.model, "--tools", ""]

    async def run(self, job: dict) -> dict:
        job_id = job["job_id"]
        folder = self.queue.task_dir(job_id)
        raw = folder / "provider-output.txt"
        agent = f"{self.name}/{job_id}"
        process = None
        reader = None
        at = time.monotonic()
        try:
            cmd = self.command(job, raw)
            self.queue.begin(job_id, agent)
            process = await asyncio.create_subprocess_exec(*cmd, cwd=folder, stdin=asyncio.subprocess.PIPE,
                                                           stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                           limit=2 * 1024 * 1024)
            reader = asyncio.create_task(process.communicate(Path(job["prompt"]).read_bytes()))
            try:
                stdout, stderr = await asyncio.wait_for(asyncio.shield(reader), timeout=self.options["timeout_seconds"])
            except TimeoutError:
                if process.returncode is None:
                    process.kill()
                stdout, stderr = await reader
                trace = event_records(stdout)
                self._trace(folder, trace, stderr, process.returncode, time.monotonic() - at)
                return self.queue.fail(job_id, "timeout", f"{self.name} exceeded its job deadline")
            trace = event_records(stdout)
            self._trace(folder, trace, stderr, process.returncode, time.monotonic() - at)
            if self.name == "codex-cli":
                completed = next((e for e in reversed(trace) if e["type"] == "turn.completed"), None)
                result = raw.read_text(encoding="utf-8-sig").strip() if raw.is_file() else ""
            else:
                completed = next((e for e in reversed(trace) if e["type"] == "result" and e.get("subtype") == "success"
                                  and not e.get("is_error")), None)
                result = str(completed.get("result", "")).strip() if completed else ""
            if process.returncode != 0 or not completed or not result:
                errors = [e.get("message") or e.get("error") for e in trace if e["type"] in {"error", "turn.failed"}]
                detail = redacted(stderr.decode("utf-8", "replace")[-1100:] + "\n" + str(errors)[:350])
                return self.queue.fail(job_id, classify(detail), detail or "CLI had no successful terminal output")
            write(Path(job["output"]), result)
            return self.queue.ingest(job_id, agent, actual_usage(completed.get("usage")))
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                process.kill()
            if reader is not None:
                await reader
            self.queue.fail(job_id, "interrupted", "Local scheduler was interrupted")
            raise
        except (OSError, TranslationError, UnicodeError, ValueError) as error:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            return self.queue.fail(job_id, "execution", str(error))

    def _trace(self, path: Path, records: list[dict], stderr: bytes, exit_code: int | None, elapsed: float) -> None:
        events = [{"type": row["type"], "usage": actual_usage(row.get("usage")),
                   "subtype": row.get("subtype")} for row in records]
        write_json(path / "provider.json", {"adapter": self.name, "events": events, "exit_code": exit_code,
                   "seconds": round(elapsed, 6), "stderr": redacted(stderr.decode("utf-8", "replace")[-2500:])})


class AIMD:
    def __init__(self, cap: int, minimum: int, maximum: int):
        self.cap = cap
        self.minimum = min(minimum, cap)
        self.maximum = maximum
        self.last_rate = None
        self.last_cap = None
        self.cooldown = 0
        self.started = time.monotonic()
        self.jobs = 0
        self.score = 0

    def observe(self, result: dict, *, backlog: bool) -> int:
        now = time.monotonic()
        signal = result.get("code")
        if signal in RETRY_SIGNAL:
            self.cap = max(self.minimum, self.cap // 2)
            self.started, self.score, self.jobs = now, 0, 0
            self.cooldown = 1
            return self.cap
        self.jobs += 1
        self.score += max(0, result.get("chars", 0))
        if self.jobs < max(4, self.cap * 2) or not backlog or not self.score:
            return self.cap
        rate = self.score / max(0.01, now - self.started)
        if self.last_rate is not None and self.last_cap is not None and self.cap > self.last_cap and rate < self.last_rate * 0.95:
            self.cap = self.last_cap
            self.cooldown = 2
        elif self.cooldown:
            self.cooldown -= 1
        else:
            self.last_rate, self.last_cap = rate, self.cap
            self.cap = min(self.maximum, self.cap + 1)
        self.started, self.score, self.jobs = now, 0, 0
        return self.cap


async def run_queue(queue: Queue, *, backend: str, concurrency: int | None = None, fixed: bool = False,
                    max_jobs: int | None = None) -> dict:
    provider = Provider(queue, backend)
    options = provider.options
    ceiling = min(options["max_concurrency"], options["platform_cap"] or options["max_concurrency"])
    if concurrency is not None and not 1 <= concurrency <= ceiling:
        raise TranslationError(f"Requested concurrency exceeds configured platform ceiling ({ceiling})")
    requested = concurrency or min(ceiling, options["default_concurrency"] if options["platform_cap"] else 1)
    adaptive = options["adaptive"] and not fixed
    controller = AIMD(requested, options["min_concurrency"], ceiling)
    slots = asyncio.Semaphore(ceiling)
    running = {}
    launched, valid, unsuccessful = 0, 0, 0
    peak = 0
    start = time.monotonic()
    stop_reason = None

    async def execute(job: dict) -> dict:
        async with slots:
            return await provider.run(job)

    try:
        while True:
            while stop_reason is None and len(running) < controller.cap and (max_jobs is None or launched < max_jobs):
                job = queue.claim(cap=controller.cap, adapter=backend)
                if job is None:
                    break
                future = asyncio.create_task(execute(job))
                running[future] = job
                launched += 1
                peak = max(peak, len(running))
            if not running:
                if stop_reason or (max_jobs is not None and launched >= max_jobs):
                    break
                snapshot = queue.snapshot()
                if snapshot["next_retry"] is None:
                    break
                delay = max(0.0, snapshot["next_retry"] - time.time())
                if delay < 0.01:
                    break
                await asyncio.sleep(min(delay + 0.01, 5))
                continue
            finished, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for future in finished:
                running.pop(future)
                result = future.result()
                if result.get("code"):
                    unsuccessful += 1
                else:
                    valid += 1
                if result.get("code") == "auth" or (not valid and unsuccessful >= 3 and result.get("code") in RETRY_SIGNAL):
                    stop_reason = result["code"]
                if adaptive:
                    old = controller.cap
                    new = controller.observe(result, backlog=any(
                        value for state, value in queue.snapshot()["status"].items() if state in {"PENDING", "TRANSLATED", "RETRY_WAIT"}
                    ))
                    if new != old:
                        log_event(queue.work, "concurrency_change", before=old, after=new, code=result.get("code"))
    finally:
        for future in running:
            future.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
    result = {"backend": backend, "requested": requested, "peak_running": peak,
              "launched": launched, "responses_ingested": valid, "failures": unsuccessful,
              "seconds": round(time.monotonic() - start, 6), "stop_reason": stop_reason,
              "state": queue.snapshot()["status"]}
    log_event(queue.work, "scheduler", **result)
    return result
