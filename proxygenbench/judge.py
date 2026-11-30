"""Provider-neutral judge clients for fixed-checklist evaluation."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from .media import Frame


SYSTEM_PROMPT = (
    "You are a strict visual evidence judge for a video-generation benchmark. "
    "Use only the supplied candidate video frames, candidate audio, proxy frames, "
    "and reference media as evidence. The written generation prompt is context, "
    "not evidence that a requirement was satisfied. "
    "Return one JSON object with keys in this order: observed_evidence, "
    "supporting_timestamps, answer, confidence, review_note. "
    "observed_evidence must briefly name the concrete visible or audible cues. "
    "answer must be one of the question's allowed answers. confidence is [0,1]. "
    "Never answer yes without concrete evidence. Missing required content is a "
    "definite no. Do not assume yes is expected."
)


@dataclass
class JudgeResponse:
    answer: str
    confidence: float | None = None
    observed_evidence: str = ""
    supporting_timestamps: list[float] = field(default_factory=list)
    review_note: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "answer": self.answer,
            "confidence": self.confidence,
            "observed_evidence": self.observed_evidence,
            "supporting_timestamps": self.supporting_timestamps,
            "review_note": self.review_note,
        }


class Judge(Protocol):
    model_id: str

    def evaluate(
        self,
        metric: Mapping[str, Any],
        candidate_frames: Sequence[Frame],
        proxy_frames: Sequence[Frame],
        *,
        reference_images: Sequence[str] = (),
        candidate_video: str | None = None,
        proxy_video: str | None = None,
        candidate_audio: str | None = None,
        reference_audio: Sequence[str] = (),
    ) -> JudgeResponse:
        ...


def build_question_prompt(
    metric: Mapping[str, Any],
    candidate_frames: Sequence[Frame],
    proxy_frames: Sequence[Frame],
    *,
    references: Sequence[str],
) -> str:
    rubric = metric.get("rubric")
    rubric_text = ""
    if rubric:
        rubric_text = json.dumps(rubric, ensure_ascii=False, sort_keys=True)
    return (
        f"GENERATION PROMPT (CONTEXT, NOT EVIDENCE)\n"
        f"{metric.get('generation_prompt', '')}\n\n"
        f"QUESTION\n{metric['question']}\n\n"
        f"ALLOWED ANSWERS\n{json.dumps(metric['answer_space'])}\n\n"
        f"RUBRIC\n{rubric_text or 'Use the question and allowed answers directly.'}\n\n"
        "EVIDENCE ORDER\n"
        f"The user message contains {len(candidate_frames)} CANDIDATE frames, "
        f"{len(proxy_frames)} PROXY frames, and {len(references)} reference images. "
        "Candidate frames are labeled with timestamps. PROXY is the structural "
        "reference, not ground-truth appearance. Reference images define only the "
        "attributes named by the question.\n\n"
        "Return the required JSON object now."
    )


class MockJudge:
    """Deterministic test client; not used for benchmark numbers."""

    model_id = "mock"
    supports_audio = True

    def __init__(self, answer: str = "yes", confidence: float = 0.99):
        self.answer = answer
        self.confidence = confidence

    def evaluate(
        self,
        metric: Mapping[str, Any],
        candidate_frames: Sequence[Frame],
        proxy_frames: Sequence[Frame],
        *,
        reference_images: Sequence[str] = (),
        candidate_video: str | None = None,
        proxy_video: str | None = None,
        candidate_audio: str | None = None,
        reference_audio: Sequence[str] = (),
    ) -> JudgeResponse:
        _ = (
            candidate_frames,
            proxy_frames,
            reference_images,
            candidate_video,
            proxy_video,
            candidate_audio,
            reference_audio,
        )
        answer = self.answer
        if answer not in metric["answer_space"]:
            answer = metric["answer_space"][0]
        return JudgeResponse(
            answer=str(answer),
            confidence=self.confidence,
            observed_evidence="mock judge response",
            raw={"mock": True},
        )


def _data_uri(path: str, *, max_bytes: int = 9_000_000) -> str | None:
    source = Path(path)
    if not source.is_file() or source.stat().st_size > max_bytes:
        return None
    media_type = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(source.suffix.lower(), "application/octet-stream")
    data = base64.b64encode(source.read_bytes()).decode("ascii")
    return f"data:{media_type};base64,{data}"


def _audio_part(path: str, *, max_bytes: int = 8_000_000) -> dict[str, Any] | None:
    source = Path(path)
    if not source.is_file() or source.stat().st_size > max_bytes:
        return None
    data = base64.b64encode(source.read_bytes()).decode("ascii")
    return {
        "type": "input_audio",
        "input_audio": {
            "data": data,
            "format": source.suffix.lstrip(".").lower() or "wav",
        },
    }


def _parse_json_object(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        parsed = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _message_text(payload: Mapping[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        return ""
    content = (choices[0].get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, Mapping)
        )
    return ""


def _sample_frames(frames: Sequence[Frame], count: int) -> list[Frame]:
    if count <= 0:
        return []
    if len(frames) <= count:
        return list(frames)
    indices = [round(i * (len(frames) - 1) / max(1, count - 1)) for i in range(count)]
    return [frames[i] for i in indices]


class OpenAICompatibleJudge:
    """OpenAI-compatible chat-completions client.

    Base URL, model, and key are supplied by the caller or environment. No
    provider endpoint is embedded in the source.
    """

    supports_audio = True

    def __init__(
        self,
        *,
        model_id: str,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 180.0,
        max_retries: int = 3,
        max_images: int = 32,
        cache_dir: str | Path | None = None,
    ):
        self.model_id = model_id
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = float(timeout)
        self.max_retries = int(max_retries)
        self.max_images = int(max_images)
        self.cache_dir = Path(
            cache_dir
            or os.environ.get("PROXYGENBENCH_JUDGE_CACHE")
            or Path.home() / ".cache" / "proxygenbench"
        )
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        key = hashlib.sha256(
            (self.base_url + "\n" + self.model_id + "\n").encode("utf-8") + encoded
        ).hexdigest()
        cached = self.cache_dir / f"{key}.json"
        if cached.is_file():
            try:
                return json.loads(cached.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=encoded,
            headers=headers,
            method="POST",
        )
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    result = json.loads(response.read().decode("utf-8"))
                cached.write_text(
                    json.dumps(result, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                return result
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")[:1000]
                last_error = RuntimeError(f"HTTP {exc.code}: {body}")
                if exc.code < 500 and exc.code not in {408, 409, 425, 429}:
                    break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
            time.sleep(min(30.0, (2 ** attempt) + random.random()))
        raise RuntimeError(f"judge request failed: {last_error}")

    def evaluate(
        self,
        metric: Mapping[str, Any],
        candidate_frames: Sequence[Frame],
        proxy_frames: Sequence[Frame],
        *,
        reference_images: Sequence[str] = (),
        candidate_video: str | None = None,
        proxy_video: str | None = None,
        candidate_audio: str | None = None,
        reference_audio: Sequence[str] = (),
    ) -> JudgeResponse:
        budget = max(2, self.max_images)
        frame_budget = budget - len(reference_images)
        minimum = min(2, len(candidate_frames)) + min(2, len(proxy_frames))
        if frame_budget < max(1, minimum):
            raise ValueError("Image budget is too small for references and full-span video evidence.")
        candidate_budget = frame_budget // 2 if proxy_frames else frame_budget
        proxy_budget = frame_budget - candidate_budget
        candidate = _sample_frames(candidate_frames, candidate_budget)
        proxy = _sample_frames(proxy_frames, proxy_budget)
        prompt = build_question_prompt(
            metric,
            candidate,
            proxy,
            references=reference_images,
        )
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for frame in candidate:
            uri = _data_uri(frame.path)
            if uri:
                content.extend(
                    [
                        {"type": "text", "text": f"CANDIDATE t={frame.time_sec:.3f}s"},
                        {"type": "image_url", "image_url": {"url": uri}},
                    ]
                )
            else:
                raise ValueError("Candidate frame is unreadable or exceeds the image size limit.")
        for frame in proxy:
            uri = _data_uri(frame.path)
            if uri:
                content.extend(
                    [
                        {"type": "text", "text": f"PROXY t={frame.time_sec:.3f}s"},
                        {"type": "image_url", "image_url": {"url": uri}},
                    ]
                )
            else:
                raise ValueError("Proxy frame is unreadable or exceeds the image size limit.")
        for index, path in enumerate(reference_images):
            uri = _data_uri(path)
            if uri:
                content.extend(
                    [
                        {"type": "text", "text": f"REFERENCE IMAGE #{index + 1}"},
                        {"type": "image_url", "image_url": {"url": uri}},
                    ]
                )
            else:
                raise ValueError(f"Reference image #{index + 1} is unreadable or too large.")
        audio_metric = metric["metric_id"] in {"B2.2", "B2.3", "B2.4"}
        if audio_metric and candidate_audio:
            part = _audio_part(candidate_audio)
            if part is None:
                raise ValueError("Candidate audio is unreadable or exceeds the audio size limit.")
            content.extend(
                [{"type": "text", "text": "CANDIDATE AUDIO"}, part]
            )
        for index, path in enumerate(reference_audio if audio_metric else ()):
            part = _audio_part(path)
            if part:
                content.extend(
                    [
                        {"type": "text", "text": f"REFERENCE AUDIO #{index + 1}"},
                        part,
                    ]
                )
            else:
                raise ValueError(f"Reference audio #{index + 1} is unreadable or too large.")
        payload = {
            "model": self.model_id,
            "temperature": 0,
            "max_tokens": 1024,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        raw = self._request(payload)
        text = _message_text(raw)
        parsed = _parse_json_object(text)
        answer = str(parsed.get("answer") or "").strip().lower()
        confidence = parsed.get("confidence")
        try:
            confidence = float(confidence) if confidence is not None else None
        except (TypeError, ValueError):
            confidence = None
        timestamps = []
        for value in parsed.get("supporting_timestamps") or []:
            try:
                timestamps.append(float(value))
            except (TypeError, ValueError):
                continue
        return JudgeResponse(
            answer=answer,
            confidence=confidence,
            observed_evidence=str(parsed.get("observed_evidence") or ""),
            supporting_timestamps=timestamps,
            review_note=str(parsed.get("review_note") or ""),
            raw={"text": text, "parsed": parsed},
        )




def build_judge(
    provider: str,
    *,
    base_url: str | None = None,
    model_id: str | None = None,
    api_key: str | None = None,
    max_images: int = 32,
    mock_answer: str = "yes",
    cache_dir: str | Path | None = None,
) -> Judge:
    if provider == "mock":
        return MockJudge(answer=mock_answer)
    if provider != "openai":
        raise ValueError(f"unknown provider: {provider}")
    resolved_base = base_url or os.environ.get("PROXYGENBENCH_BASE_URL")
    resolved_model = model_id or os.environ.get("PROXYGENBENCH_MODEL")
    resolved_key = api_key or os.environ.get("PROXYGENBENCH_API_KEY")
    if not resolved_base:
        raise ValueError(
            "set --base-url or PROXYGENBENCH_BASE_URL for an "
            "OpenAI-compatible endpoint"
        )
    if not resolved_model:
        raise ValueError("set --model or PROXYGENBENCH_MODEL")
    return OpenAICompatibleJudge(
        base_url=resolved_base,
        model_id=resolved_model,
        api_key=resolved_key,
        max_images=max_images,
        cache_dir=cache_dir,
    )
