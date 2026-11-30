"""Atomic-answer normalization and ProxyGenBench aggregation."""

from __future__ import annotations

import math
import statistics
from typing import Any, Iterable, Mapping


FOCUS_ORDER = ("P1", "P2", "P3", "C1", "C2", "C3", "B1", "B2")
CAPABILITY_FOCUSES = {
    "P": ("P1", "P2", "P3"),
    "C": ("C1", "C2", "C3"),
    "B": ("B1", "B2"),
}


def answer_to_score(metric: Mapping[str, Any], answer: str) -> float | None:
    value = str(answer or "").strip().lower().replace("-", "_").replace(" ", "_")
    unit_type = str(metric.get("unit_type") or "")
    if unit_type == "quality_rubric":
        if value in {"0", "1", "2", "3", "4"}:
            return float(value) / 4.0
        if value in {"yes", "true", "pass"}:
            return 1.0
        if value in {"no", "false", "fail"}:
            return 0.0
        return None
    if metric.get("metric_id") == "P2.1":
        return {
            "same": 1.0,
            "mostly_same": 0.85,
            "different": 0.0,
        }.get(value)
    return {
        "yes": 1.0,
        "true": 1.0,
        "pass": 1.0,
        "no": 0.0,
        "false": 0.0,
        "fail": 0.0,
    }.get(value)


def threshold_for(metric: Mapping[str, Any]) -> float:
    rule = metric.get("pass_rule") or {}
    try:
        return float(rule.get("threshold", 0.5))
    except (TypeError, ValueError):
        return 0.5


def aggregate_metrics(
    metrics: Iterable[Mapping[str, Any]],
    results: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    metric_index = {str(metric["metric_id"]): metric for metric in metrics}
    normalized = []
    for original in results:
        result = dict(original)
        metric = metric_index[str(result["metric_id"])]
        score = result.get("score")
        if score is not None and result.get("status") == "scored":
            score = min(1.0, max(0.0, float(score)))
        else:
            score = None
        result["score"] = score
        result["passed"] = (
            score >= threshold_for(metric) if score is not None else None
        )
        result["critical"] = bool(metric.get("critical"))
        result["guardrail"] = bool(metric.get("guardrail"))
        result["weight"] = float(metric.get("weight") or 0.0)
        normalized.append(result)

    focus_scores: dict[str, float | None] = {}
    for focus in FOCUS_ORDER:
        numerator = 0.0
        denominator = 0.0
        for result in normalized:
            metric = metric_index[str(result["metric_id"])]
            if metric.get("focus") != focus:
                continue
            if metric.get("guardrail"):
                continue
            if result["score"] is None or result["status"] != "scored":
                continue
            weight = float(metric.get("weight") or 0.0)
            numerator += weight * float(result["score"])
            denominator += weight
        focus_scores[focus] = numerator / denominator if denominator else None

    capabilities = {}
    for capability, focuses in CAPABILITY_FOCUSES.items():
        values = [
            focus_scores[focus]
            for focus in focuses
            if focus_scores[focus] is not None
        ]
        capabilities[capability] = (
            statistics.fmean(values) if values else None
        )
    quality = (
        statistics.fmean(
            value for value in capabilities.values() if value is not None
        )
        if any(value is not None for value in capabilities.values())
        else None
    )

    critical = [
        result for result in normalized if result["critical"]
    ]
    critical_scored = [
        result
        for result in critical
        if result["score"] is not None and result["status"] == "scored"
    ]
    critical_rate = (
        sum(
            float(result["score"]) >= 1.0 - 1e-9
            for result in critical_scored
        )
        / len(critical_scored)
        if critical_scored
        else 1.0
    )
    strict = (
        quality * critical_rate * critical_rate
        if quality is not None
        else None
    )

    failed = (
        any(result["passed"] is False for result in critical)
        or any(
            result["guardrail"] and result["passed"] is False
            for result in normalized
        )
    )
    undetermined = any(
        result["status"] in {
            "unscorable",
            "unverifiable",
            "evaluator_error",
            "unsupported",
        }
        and result["passed"] is not True
        for result in critical
    )
    valid_state = (
        "failure" if failed else "undetermined" if undetermined else "success"
    )
    joint = (
        None
        if len(critical) < 2 or valid_state == "undetermined"
        else valid_state == "success"
    )
    return {
        "metrics": normalized,
        "focus_scores": focus_scores,
        "P": capabilities["P"],
        "C": capabilities["C"],
        "B": capabilities["B"],
        "Q": quality,
        "critical_count": len(critical),
        "critical_scored": len(critical_scored),
        "critical_pass_rate": critical_rate,
        "Strict": strict,
        "Joint": joint,
        "valid_success_state": valid_state,
    }


def result_from_judgement(
    metric: Mapping[str, Any],
    response: Mapping[str, Any],
) -> dict[str, Any]:
    answer = str(response.get("answer") or "").strip().lower()
    allowed = {str(value).strip().lower() for value in metric.get("answer_space") or []}
    score = answer_to_score(metric, answer) if not allowed or answer in allowed else None
    status = "scored" if score is not None else "unscorable"
    threshold = threshold_for(metric)
    confidence = response.get("confidence")
    review = (
        score is not None
        and (
            confidence is None
            or float(confidence) < 0.6
            or abs(score - threshold) <= 0.08
        )
    )
    return {
        "metric_id": metric["metric_id"],
        "status": status,
        "score": score,
        "passed": score >= threshold if score is not None else None,
        "confidence": confidence,
        "review_required": review,
        **dict(response),
    }
