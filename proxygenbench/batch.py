"""Validate input snapshots and evaluate model-produced prediction directories."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from .benchmark import Benchmark
from .evaluation import evaluate_case
from .judge import Judge
from .media import file_digest, resolve_assets


def validate_dataset(benchmark: Benchmark, root: Path) -> dict[str, int]:
    root = Path(root)
    fixed = root / "data/benchmark.jsonl.gz"
    if fixed.is_file() and file_digest(fixed) != file_digest(benchmark.data / "benchmark.jsonl.gz"):
        raise ValueError("Dataset checklist differs from the installed benchmark version.")
    rows = [json.loads(line) for line in (root / "data/cells.jsonl").read_text().splitlines() if line.strip()]
    ids = [row["case_id"] for row in rows]
    if len(set(ids)) != len(ids) or set(ids) != set(benchmark.ids()):
        raise ValueError("Dataset case IDs do not match the installed benchmark version.")
    media = {}
    for row in rows:
        case = benchmark.get(row["case_id"])
        if row["task_caption"] != case.generation_prompt:
            raise ValueError(f"Generation prompt differs: {case.case_id}")
        for modality, asset_key in [
            ("cond_video", "proxy"), ("cond_image", "reference_images"), ("cond_audio", "reference_audio")
        ]:
            assets = case.assets[asset_key]
            expected = [assets] if asset_key == "proxy" and assets else assets or []
            if [item["path"] for item in row[modality]] != [item["path"] for item in expected]:
                raise ValueError(f"Condition order differs: {case.case_id} / {modality}")
            for asset in expected:
                relative = Path(asset["path"])
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("Unsafe media path.")
                media[asset["path"]] = asset["sha256"]
    for relative, expected_hash in media.items():
        path = root / relative
        if not path.is_file() or file_digest(path) != expected_hash:
            raise ValueError(f"Missing or changed conditioning file: {relative}")
    return {"cases": len(rows), "scenes": len({row["scene"] for row in rows}), "media_files": len(media)}


def evaluate_directory(
    benchmark: Benchmark, predictions: Path, *, assets_root: Path, out_dir: Path,
    judge: Judge, overwrite: bool = False, max_frames: int = 32, workers: int = 4,
) -> dict[str, Any]:
    predictions, out_dir = Path(predictions), Path(out_dir)
    if not predictions.is_dir():
        raise ValueError(f"Prediction directory not found: {predictions}")
    validate_dataset(benchmark, Path(assets_root))
    # Validate all conditions before making any judge requests.
    for case in benchmark.cases.values():
        resolve_assets(case.assets, assets_root=assets_root)
    expected_names = {
        name for case in benchmark.cases.values()
        for name in [case.case_id, case.legacy_case_id] if name
    }
    unknown = sorted(path.name for path in predictions.glob("*.mp4") if path.stem not in expected_names)
    if unknown:
        raise ValueError(f"Unknown prediction filenames: {unknown}")
    entries = []
    for case_id in benchmark.ids():
        case = benchmark.get(case_id)
        paths = [predictions / f"{name}.mp4" for name in [case_id, case.legacy_case_id] if name]
        present = [path for path in paths if path.is_file()]
        if len(present) > 1:
            raise ValueError(f"Both canonical and legacy predictions exist for {case_id}")
        if not present:
            entries.append({"case_id": case_id, "status": "missing_video"})
            continue
        video = present[0]
        saved = out_dir / case_id / "result.json"
        try:
            if saved.is_file() and not overwrite:
                result = json.loads(saved.read_text())
                if (result.get("case_id") != case_id
                        or result.get("candidate_sha256") != file_digest(video)
                        or result.get("judge_model") != judge.model_id
                        or result.get("benchmark_version") != case.benchmark_version):
                    raise ValueError("Saved result belongs to another video, judge, or benchmark; use --overwrite.")
            else:
                result = evaluate_case(
                    benchmark, case_id, video, judge=judge, out_dir=out_dir / case_id,
                    assets_root=assets_root, max_frames=max_frames, workers=workers,
                )
            entries.append({
                "case_id": case_id,
                "status": "complete" if result["evaluation_complete"] else "incomplete",
                **{key: result[key] for key in ["P", "C", "B", "Q", "Strict", "Joint", "coverage"]},
            })
        except Exception as exc:
            entries.append({"case_id": case_id, "status": "error", "error": str(exc)})
    complete = [row for row in entries if row["status"] == "complete"]
    report = {
        "benchmark_version": next(iter(benchmark.cases.values())).benchmark_version,
        "judge_model": judge.model_id,
        "mock": judge.model_id == "mock",
        "planned_cases": len(entries),
        "complete_cases": len(complete),
        "missing_videos": sum(row["status"] == "missing_video" for row in entries),
        "incomplete_cases": sum(row["status"] == "incomplete" for row in entries),
        "error_cases": sum(row["status"] == "error" for row in entries),
        "planned_average": {
            key: sum(float(row.get(key) or 0) for row in complete) / len(entries)
            for key in ["P", "C", "B", "Q", "Strict", "Joint"]
        },
        "cases": entries,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    columns = ["case_id", "status", "P", "C", "B", "Q", "Strict", "Joint", "coverage", "error"]
    with (out_dir / "scores.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(entries)
    return report
