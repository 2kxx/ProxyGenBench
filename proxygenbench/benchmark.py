"""Benchmark manifest loading and fixed prompt selection."""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BenchmarkCase:
    case_id: str
    scene_id: str
    variant_label: str
    duration_sec: float
    generation_prompt: str
    assets: dict[str, Any]
    metrics: tuple[dict[str, Any], ...]
    benchmark_version: str
    legacy_case_id: str = ""
    source_group: str = ""

    def metric(self, metric_id: str) -> dict[str, Any]:
        for metric in self.metrics:
            if metric["metric_id"] == metric_id:
                return metric
        raise KeyError(f"{self.case_id} has no metric {metric_id}")

    def prompt_hash(self, metric_id: str) -> str:
        return sha256_text(str(self.metric(metric_id)["question"]))


class Benchmark:
    """Read the gzipped JSONL manifest as a case lookup."""

    def __init__(self, data: Path):
        self.data = Path(data)
        self.cases: dict[str, BenchmarkCase] = {}
        with gzip.open(self.data / "benchmark.jsonl.gz", "rt", encoding="utf-8") as handle:
            for line in handle:
                payload = json.loads(line)
                case = BenchmarkCase(
                    case_id=str(payload["case_id"]),
                    scene_id=str(payload.get("scene_id") or ""),
                    variant_label=str(payload.get("variant_label") or ""),
                    duration_sec=float(payload.get("duration_sec") or 0.0),
                    generation_prompt=str(payload.get("generation_prompt") or ""),
                    assets=dict(payload.get("assets") or {}),
                    metrics=tuple(payload.get("metrics") or ()),
                    benchmark_version=str(
                        payload.get("benchmark_version") or ""),
                    legacy_case_id=str(payload.get("legacy_case_id") or ""),
                    source_group=str(payload.get("source_group") or ""),
                )
                if case.case_id in self.cases:
                    raise ValueError(f"duplicate case id: {case.case_id}")
                self.cases[case.case_id] = case
        self.aliases = {
            case.legacy_case_id: case.case_id
            for case in self.cases.values() if case.legacy_case_id
        }

    def __len__(self) -> int:
        return len(self.cases)

    def ids(self) -> list[str]:
        return sorted(self.cases)

    def get(self, case_id: str) -> BenchmarkCase:
        case_id = self.aliases.get(case_id, case_id)
        try:
            return self.cases[case_id]
        except KeyError:
            raise KeyError(f"unknown case id: {case_id}") from None

    def iter_metrics(self) -> Iterable[tuple[BenchmarkCase, dict[str, Any]]]:
        for case in self.cases.values():
            for metric in case.metrics:
                yield case, metric

    def select_metrics(
        self,
        case: BenchmarkCase,
        *,
        metric_ids: Iterable[str] | None = None,
        prompt_mode: str = "fixed",
    ) -> list[dict[str, Any]]:
        wanted = set(metric_ids or ())
        output = []
        for original in case.metrics:
            if wanted and original["metric_id"] not in wanted:
                continue
            metric = dict(original)
            if prompt_mode != "fixed":
                raise ValueError("The public benchmark uses fixed questions.")
            metric["generation_prompt"] = case.generation_prompt
            output.append(metric)
        missing = wanted - {metric["metric_id"] for metric in output}
        if missing:
            raise KeyError(
                f"{case.case_id} has no requested metrics: {sorted(missing)}"
            )
        return output
