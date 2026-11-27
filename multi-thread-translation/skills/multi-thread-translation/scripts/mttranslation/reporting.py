from __future__ import annotations

import asyncio
import copy
import csv
import io
import json
import re
import statistics
import time
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .common import TranslationError, log_event, write, write_json
from .compiler import compile_book
from .prepare import prepare
from .queue import ACCEPTED, Queue
from .scheduler import run_queue


def performance(queue: Queue) -> dict:
    state = queue.snapshot(detail=True)
    jobs = state["jobs"]
    completed = [job for job in jobs if job["finished"] is not None]
    started = [job for job in completed if job["started"] is not None]
    accepted = [job for job in completed if job["status"] == "SUCCEEDED" and job["phase"] == "review" and job["chars"]]
    elapsed = [job["finished"] - job["started"] for job in started]
    queue_wait = [job["started"] - job["claimed"] for job in started]
    endpoints = sorted([(job["started"], 1) for job in started] + [(job["finished"], -1) for job in started])
    concurrent = peak = 0
    for _, change in endpoints:
        concurrent += change
        peak = max(peak, concurrent)
    wall = max((job["finished"] for job in completed), default=0) - min((job["claimed"] for job in completed), default=0)
    errors = {}
    tokens = {}
    reported_usage = 0
    for job in completed:
        if job["error"]:
            classification = json.loads(job["error"])["code"]
            errors[classification] = errors.get(classification, 0) + 1
        if job["usage"]:
            usage = json.loads(job["usage"])
            if usage:
                reported_usage += 1
                for key, value in usage.items():
                    tokens[key] = tokens.get(key, 0) + value
    events = []
    path = queue.work / "logs" / "events.jsonl"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("event") == "stage":
                events.append(event)
    steps = {}
    for event in events:
        key = event["name"]
        steps[key] = round(steps.get(key, 0) + event.get("seconds", 0), 6)
    output_chars = sum(job["chars"] for job in accepted)
    instances = {}
    for job in completed:
        key = (job["task_id"], job["phase"])
        instances[key] = instances.get(key, 0) + 1
    avg = lambda numbers: round(statistics.mean(numbers), 6) if numbers else None
    result = {"tasks": state["total"], "states": state["status"], "attempts": len(completed),
              "retries": sum(n - 1 for n in instances.values()), "errors": errors,
              "failure_rate": round(sum(errors.values()) / len(completed), 6) if completed else None,
              "verified_fragments": len(accepted), "output_chars": output_chars, "active_peak": peak,
              "wall_execution_s": round(wall, 6), "accepted_chars_s": round(output_chars / wall, 6) if wall and output_chars else None,
              "agent_wait_average_s": avg(queue_wait), "agent_execution_average_s": avg(elapsed),
              "agent_execution_p95_s": round(sorted(elapsed)[min(len(elapsed) - 1, int(len(elapsed) * 0.95))], 6) if elapsed else None,
              "token_usage": tokens if reported_usage else None, "jobs_with_usage": reported_usage,
              "stage_wall_seconds_sum": steps}
    write_json(queue.work / "reports" / "performance.json", result)
    return result


def chart(rows: list[dict], output: Path) -> Path | None:
    good = [row for row in rows if row["status"] == "verified" and row["accepted_chars_s"] is not None]
    if not good:
        return None
    image = Image.new("RGB", (1000, 620), "#f8fafc")
    ink = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=15)
    title = ImageFont.load_default(size=25)
    ink.text((70, 37), "Accepted characters per second", fill="#182132", font=title)
    left, top, right, bottom = 106, 105, 927, 505
    ymax = max(row["accepted_chars_s"] for row in good) * 1.15
    xs = sorted(set(row["requested"] for row in good))
    for index in range(6):
        y = bottom - (bottom - top) * index / 5
        ink.line((left, y, right, y), fill="#d9e2eb", width=1)
        ink.text((25, y - 9), f"{ymax * index / 5:.1f}", fill="#52606e", font=font)
    for x in xs:
        coordinate = left + (right - left) * (x - xs[0]) / max(1, xs[-1] - xs[0])
        ink.text((coordinate - 8, bottom + 16), str(x), fill="#52606e", font=font)
    ink.text((423, bottom + 48), "Requested concurrency", fill="#182132", font=font)
    for n, sample in enumerate(sorted(set(row["sample"] for row in good))):
        color = ["#117767", "#315ac7", "#ad482e", "#7743a6"][n % 4]
        points = []
        for x in xs:
            values = [row["accepted_chars_s"] for row in good if row["sample"] == sample and row["requested"] == x]
            if values:
                cx = left + (right - left) * (x - xs[0]) / max(1, xs[-1] - xs[0])
                cy = bottom - (bottom - top) * statistics.median(values) / ymax
                points.append((cx, cy))
        if len(points) > 1:
            ink.line(points, fill=color, width=4)
        for x, y in points:
            ink.ellipse((x - 5, y - 5, x + 5, y + 5), fill=color)
        ink.text((70 + n * 200, 583), sample, fill=color, font=font)
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return write(output, buffer.getvalue())


def benchmark(work: Path, samples: list[tuple[str, Path]], config: dict, *, backend: str, counts: list[int], repeats: int) -> dict:
    if backend not in {"codex-cli", "claude-cli"}:
        raise TranslationError("Automated benchmarks require a real CLI provider")
    if repeats < 3:
        raise TranslationError("Use at least three repetitions for selected configurations")
    if not counts or min(counts) < 1:
        raise TranslationError("Choose positive benchmark concurrency values")
    ceiling = min(config["agent"]["max_concurrency"], config["agent"]["platform_cap"] or config["agent"]["max_concurrency"])
    root = work / "benchmarks" / uuid.uuid4().hex[:10]
    rows = []
    options = copy.deepcopy(config)
    options["agent"]["adaptive"] = False

    def run_one(sample: str, source: Path, n: int, repetition: int, *, probe: bool = False) -> dict:
        key = {"sample": sample, "requested": n, "repeat": repetition, "status": "not_run", "active_peak": None,
               "source_sha256": None, "elapsed_s": None, "accepted_chars_s": None, "retries": None,
               "failure_rate": None, "token_usage": None, "error": None, "workspace": None}
        if n > ceiling:
            return key | {"status": "unsupported", "error": f"Configured provider ceiling is {ceiling}"}
        project = root / f"{sample}-{n}-{repetition}"
        key["workspace"] = str(project)
        start = time.monotonic()
        try:
            queue = Queue(project)
            manifest = prepare(source, project, options)
            queue.install(manifest)
            key["source_sha256"] = manifest["pdf_sha256"]
            run = asyncio.run(run_queue(queue, backend=backend, concurrency=n, fixed=True, max_jobs=2 if probe else None))
            measures = performance(queue)
            key.update({field: measures[field] for field in ("active_peak", "accepted_chars_s", "retries", "failure_rate", "token_usage")})
            if probe:
                valid = run["responses_ingested"] > 0
                key["status"] = "probe_passed" if valid else "probe_failed"
            elif sum(measures["states"].get(state, 0) for state in ACCEPTED) == measures["tasks"]:
                compile_book(queue, draft=False)
                key["status"] = "verified"
            else:
                key["status"] = "incomplete"
            key["error"] = run["stop_reason"] or (measures["errors"] if measures["errors"] else None)
        except (OSError, ValueError, TranslationError) as error:
            key |= {"status": "failed", "error": str(error)}
        key["elapsed_s"] = round(time.monotonic() - start, 6)
        return key

    probe = run_one(samples[0][0], samples[0][1], 1, 0, probe=True)
    picks = {}
    if probe["status"] == "probe_passed":
        for sample, source in samples:
            screen = [run_one(sample, source, n, 1) for n in dict.fromkeys(counts)]
            rows.extend(screen)
            good = sorted((r for r in screen if r["status"] == "verified" and r["accepted_chars_s"]),
                          key=lambda r: r["accepted_chars_s"], reverse=True)[:2]
            for repetition in range(2, repeats + 2):
                for entry in (good if repetition % 2 else reversed(good)):
                    rows.append(run_one(sample, source, entry["requested"], repetition))
            stable = []
            for entry in good:
                results = [row["accepted_chars_s"] for row in rows if row["sample"] == sample and
                           row["requested"] == entry["requested"] and row["status"] == "verified" and row["repeat"] > 1]
                if len(results) >= repeats:
                    stable.append((entry["requested"], statistics.median(results)))
            if stable:
                best_rate = max(rate for _, rate in stable)
                picks[sample] = [n for n, rate in stable if rate >= best_rate * 0.95]
    else:
        for sample, _ in samples:
            rows.extend({"sample": sample, "requested": n, "repeat": 1, "status": "blocked",
                         "error": "Provider did not return valid single-task output"} for n in dict.fromkeys(counts))
    fields = ["sample", "requested", "repeat", "status", "active_peak", "source_sha256", "elapsed_s",
              "accepted_chars_s", "retries", "failure_rate", "token_usage", "error", "workspace"]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    for row in rows:
        writer.writerow({key: json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value for key, value in row.items()})
    csv_path = write(root / "concurrency_comparison.csv", "\ufeff" + buffer.getvalue())
    picture = chart(rows, root / "concurrency_curve.png")
    report = {"root": str(root), "provider_probe": probe, "observations": rows, "recommended_levels": picks,
              "csv": str(csv_path), "chart": str(picture) if picture else None}
    write_json(root / "benchmark.json", report)
    lines = ["# 并发实测", "", f"- 首次真实调用状态 {probe['status']}", f"- 执行适配器 {backend}",
             f"- 固定模型 {config['agent']['model']}", f"- 有效档位 {json.dumps(picks, ensure_ascii=False)}", "",
             "CSV 仅记录实际观测，受限与失败档保留原因。", ""]
    write(root / "performance_analysis.md", "\n".join(lines))
    return report


def sample_args(items: list[str]) -> list[tuple[str, Path]]:
    result = []
    for item in items:
        name, separator, path = item.partition("=")
        if not separator or not re.fullmatch(r"[A-Za-z0-9_-]{1,25}", name):
            raise TranslationError("Specify benchmark samples as NAME=PDF")
        result.append((name, Path(path).expanduser().resolve()))
    if len({name for name, _ in result}) != len(result):
        raise TranslationError("Benchmark sample names must be unique")
    return result
