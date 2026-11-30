"""Evaluate one previously unseen candidate video against fixed case prompts."""

from __future__ import annotations

import json
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable

from .benchmark import Benchmark, BenchmarkCase
from .judge import Judge
from .media import VideoCache, resolve_assets
from .scoring import aggregate_metrics, result_from_judgement


def _window(metric: dict[str, Any], duration: float) -> tuple[float, float]:
    question = str(metric.get("question") or "").lower()
    if any(phrase in question for phrase in ["entire video", "full video", "throughout the video"]):
        return 0.0, duration
    scope = metric.get("time_scope_sec")
    if isinstance(scope, list) and len(scope) >= 2:
        return float(scope[0]), float(scope[1])
    if isinstance(scope, dict):
        start = scope.get("start")
        end = scope.get("end")
        if start is not None and end is not None:
            return float(start), float(end)
    return 0.0, duration


def evaluate_case(
    benchmark: Benchmark,
    case_id: str,
    video: str | Path,
    *,
    judge: Judge,
    out_dir: str | Path,
    assets_root: str | Path | None = None,
    proxy_override: str | Path | None = None,
    metric_ids: Iterable[str] | None = None,
    prompt_mode: str = "fixed",
    max_frames: int = 32,
    workers: int = 4,
) -> dict[str, Any]:
    case = benchmark.get(case_id)
    if max_frames < 1 or workers < 1:
        raise ValueError("max_frames and workers must be positive.")
    metrics = benchmark.select_metrics(
        case,
        metric_ids=metric_ids,
        prompt_mode=prompt_mode,
    )
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)
    candidate = VideoCache(video, output / "cache" / "candidate")
    candidate_meta = candidate.probe()
    duration = float(candidate_meta["duration_sec"] or case.duration_sec or 1.0)
    assets = resolve_assets(
        case.assets,
        assets_root=assets_root,
        proxy_override=proxy_override,
    )
    proxy = VideoCache(assets["proxy"], output / "cache" / "proxy") if assets["proxy"] else None
    candidate_audio = candidate.audio_wav()

    def run(metric: dict[str, Any]) -> dict[str, Any]:
        start, end = _window(metric, duration)
        metric_frames = max(
            1,
            min(
                max_frames,
                int(math.ceil(max(0.01, end - start) * 1.0)) + 1,
            ),
        )
        try:
            candidate_frames = candidate.frames(
                start,
                end,
                metric_frames,
                tag=f"candidate_{metric['metric_id']}",
            )
            proxy_frames = (
                proxy.frames(
                    start,
                    end,
                    metric_frames,
                    tag=f"proxy_{metric['metric_id']}",
                )
                if proxy
                else []
            )
            evidence = set(metric.get("evidence_requirements") or [])
            if proxy is None and metric.get("focus", "").startswith("P"):
                return result_from_judgement(
                    metric,
                    {
                        "answer": "",
                        "confidence": None,
                        "observed_evidence": "",
                        "review_note": (
                            "Proxy video is required for Preserve metrics; "
                            "provide --assets-root or --proxy."
                        ),
                    },
                )
            if "reference_image" in evidence and not assets["reference_images"]:
                return result_from_judgement(
                    metric,
                    {
                        "answer": "",
                        "confidence": None,
                        "observed_evidence": "",
                        "review_note": (
                            "This metric requires a reference image, but none "
                            "was found in --assets-root."
                        ),
                    },
                )
            audio_metric = metric["metric_id"] in {"B2.2", "B2.3", "B2.4"}
            if audio_metric and not getattr(judge, "supports_audio", False):
                return result_from_judgement(
                    metric,
                    {
                        "answer": "",
                        "confidence": None,
                        "observed_evidence": "",
                        "review_note": (
                            "The selected local judge does not consume audio; "
                            "audio-event metrics are reported as unscorable."
                        ),
                    },
                )
            if audio_metric and not candidate_audio:
                return result_from_judgement(
                    metric,
                    {
                        "answer": "",
                        "confidence": None,
                        "observed_evidence": "",
                        "review_note": (
                            "This metric requires candidate audio, but the "
                            "video has no readable audio stream."
                        ),
                    },
                )
            if metric["metric_id"] == "B2.3" and not assets["reference_audio"]:
                return result_from_judgement(
                    metric,
                    {
                        "answer": "",
                        "confidence": None,
                        "observed_evidence": "",
                        "review_note": (
                            "B2.3 requires a reference voice/source audio file "
                            "in --assets-root."
                        ),
                    },
                )
            response = judge.evaluate(
                metric,
                candidate_frames,
                proxy_frames,
                reference_images=assets["reference_images"],
                candidate_video=str(video),
                proxy_video=assets["proxy"],
                candidate_audio=candidate_audio,
                reference_audio=assets["reference_audio"],
            )
            result = result_from_judgement(metric, response.as_dict())
            result["judge_model"] = judge.model_id
            result["prompt_hash"] = case.prompt_hash(metric["metric_id"])
            result["frame_times"] = [frame.time_sec for frame in candidate_frames]
            return result
        except Exception as exc:  # noqa: BLE001
            return result_from_judgement(
                metric,
                {
                    "answer": "",
                    "confidence": None,
                    "observed_evidence": "",
                    "review_note": f"evaluation error: {exc}",
                },
            )

    if workers > 1 and len(metrics) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(metrics))) as pool:
            results = list(pool.map(run, metrics))
    else:
        results = [run(metric) for metric in metrics]
    summary = aggregate_metrics(metrics, results)
    scored_count = sum(row["status"] == "scored" for row in results)
    payload = {
        "benchmark_version": case.benchmark_version,
        "case_id": case.case_id,
        "scene_id": case.scene_id,
        "variant_label": case.variant_label,
        "video": str(Path(video).resolve()),
        "judge_model": judge.model_id,
        "prompt_mode": prompt_mode,
        "metric_count": len(metrics),
        "scored_count": scored_count,
        "coverage": scored_count / len(metrics) if metrics else 0,
        "evaluation_complete": scored_count == len(metrics),
        "candidate_sha256": candidate_meta["path_hash"],
        **summary,
    }
    (output / "result.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload
