from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from proxygenbench.batch import evaluate_directory, validate_dataset
from proxygenbench.benchmark import Benchmark
from proxygenbench.cli import DEFAULT_DATA
from proxygenbench.evaluation import evaluate_case, _window
from proxygenbench.judge import MockJudge, OpenAICompatibleJudge, JudgeResponse, _sample_frames
from proxygenbench.media import Frame, VideoCache, resolve_assets
from proxygenbench.scoring import aggregate_metrics, answer_to_score, result_from_judgement


def tiny_video(path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is required")
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
        "-i", "color=c=gray:s=320x180:r=10:d=1", "-c:v", "mpeg4",
        "-pix_fmt", "yuv420p", str(path),
    ], check=True, timeout=60)


def test_public_cases_and_legacy_aliases() -> None:
    benchmark = Benchmark(DEFAULT_DATA)
    assert len(benchmark) == 300
    assert len({case.scene_id for case in benchmark.cases.values()}) == 50
    case = benchmark.get("s01_pillar_crossing__P0_T2")
    assert case.case_id == "pillar-crossing-identity-persistence__P0_T2"
    assert len(case.metrics) == 29
    assert all(case.source_group != "Native Studio 3D" for case in benchmark.cases.values())


def test_prompt_and_checklist_alignment() -> None:
    benchmark = Benchmark(DEFAULT_DATA)
    for case in benchmark.cases.values():
        metrics = benchmark.select_metrics(case)
        assert all(metric["generation_prompt"] == case.generation_prompt for metric in metrics)
        assert len({m["metric_id"] for m in metrics}) == len(metrics)
    witch = benchmark.get("witch-laboratory-follow-camera__P0_T2")
    assert "short lower garments" in witch.generation_prompt
    assert not any("leggings" in m["question"].lower() for m in witch.metrics)
    with pytest.raises(ValueError):
        benchmark.select_metrics(witch, prompt_mode="strict")


def test_missing_reference_is_not_silently_removed(tmp_path: Path) -> None:
    existing = tmp_path / "first.png"
    existing.write_bytes(b"image")
    with pytest.raises(FileNotFoundError):
        resolve_assets({"reference_images": [{"path": "first.png"}, {"path": "missing.png"}]},
                       assets_root=tmp_path)


def test_frame_budget_keeps_video_endpoints() -> None:
    frames = [Frame(str(i), float(i)) for i in range(20)]
    selected = _sample_frames(frames, 4)
    assert selected[0].time_sec == 0
    assert selected[-1].time_sec == 19
    assert len(selected) == 4


def test_full_video_question_overrides_legacy_short_window() -> None:
    assert _window({"question": "Evaluate across the entire video.", "time_scope_sec": [0, 1]}, 15) == (0, 15)
    assert _window({"question": "Inspect the opening.", "time_scope_sec": [0, 1]}, 15) == (0, 1)


def test_judge_receives_context_and_all_references(tmp_path: Path) -> None:
    images = []
    for i in range(8):
        image = tmp_path / f"{i}.jpg"
        image.write_bytes(b"image")
        images.append(str(image))
    judge = OpenAICompatibleJudge(model_id="test", base_url="https://unused.invalid",
                                  max_images=6, cache_dir=tmp_path / "cache")
    captured = []
    judge._request = lambda payload: captured.append(payload) or {
        "choices": [{"message": {"content": '{"answer":"yes","confidence":1}'}}]
    }
    frames = [Frame(images[i % 8], float(i)) for i in range(20)]
    result = judge.evaluate(
        {"metric_id": "B1.1", "question": "Correct role?", "answer_space": ["yes", "no"],
         "generation_prompt": "A wears red; B wears blue."},
        frames, frames, reference_images=images[:2],
    )
    assert result.answer == "yes"
    content = captured[0]["messages"][1]["content"]
    assert "A wears red; B wears blue." in content[0]["text"]
    assert sum(part["type"] == "image_url" for part in content) == 6
    assert any(part.get("text") == "CANDIDATE t=19.000s" for part in content)
    assert any(part.get("text") == "PROXY t=19.000s" for part in content)
    with pytest.raises(ValueError):
        judge.evaluate({"metric_id": "B1.1", "question": "?", "answer_space": ["yes", "no"]},
                       frames, frames, reference_images=images)


def test_scoring_and_strict() -> None:
    assert answer_to_score({"metric_id": "C1.1", "unit_type": "quality_rubric"}, "3") == 0.75
    assert answer_to_score({"metric_id": "P2.1"}, "mostly_same") == 0.85
    metrics = [
        {"metric_id": "P1.1", "focus": "P1", "critical": True, "weight": 1},
        {"metric_id": "P1.2", "focus": "P1", "critical": True, "weight": 1},
        {"metric_id": "C1.1", "focus": "C1", "weight": 1},
    ]
    results = [{"metric_id": m["metric_id"], "status": "scored", "score": s}
               for m, s in zip(metrics, [1, 0, 1])]
    summary = aggregate_metrics(metrics, results)
    assert summary["P"] == 0.5
    assert summary["Q"] == 0.75
    assert summary["Strict"] == 0.1875
    assert summary["Joint"] is False
    assert result_from_judgement(
        {"metric_id": "C1.1", "unit_type": "quality_rubric", "answer_space": ["0", "1", "2", "3", "4"]},
        {"answer": "yes"},
    )["status"] == "unscorable"


def test_new_video_and_cache_identity(tmp_path: Path) -> None:
    video = tmp_path / "candidate.mp4"
    tiny_video(video)
    benchmark = Benchmark(DEFAULT_DATA)
    result = evaluate_case(
        benchmark, "s01_pillar_crossing__P0_T2", video, judge=MockJudge("4"),
        out_dir=tmp_path / "run", metric_ids=["C1.3"], max_frames=2, workers=1,
    )
    assert result["evaluation_complete"]
    assert result["C"] == 1
    cache = VideoCache(video, tmp_path / "cache")
    another = tmp_path / "another.mp4"
    another.write_bytes(video.read_bytes() + b"changed")
    assert VideoCache(another, tmp_path / "cache").cache_dir != cache.cache_dir


def test_batch_missing_outputs_do_not_inflate_average(tmp_path: Path) -> None:
    benchmark = Benchmark(DEFAULT_DATA)
    case = benchmark.get("pillar-crossing-identity-persistence__P0_T2")
    benchmark.cases = {case.case_id: case}
    predictions = tmp_path / "predictions"
    predictions.mkdir()
    assets = tmp_path / "assets"
    for item in [case.assets["proxy"], *case.assets["reference_images"]]:
        path = assets / item["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"placeholder")
        from proxygenbench.media import file_digest
        item["sha256"] = file_digest(path)
    (assets / "data").mkdir()
    (assets / "data/cells.jsonl").write_text(json.dumps({
        "case_id": case.case_id, "scene": case.scene_id, "task_caption": case.generation_prompt,
        "cond_video": [case.assets["proxy"]], "cond_image": case.assets["reference_images"],
        "cond_audio": case.assets["reference_audio"],
    }) + "\n")
    summary = evaluate_directory(benchmark, predictions, assets_root=assets,
                                 out_dir=tmp_path / "out", judge=MockJudge())
    assert summary["missing_videos"] == 1
    assert summary["planned_average"]["Strict"] == 0
    assert (tmp_path / "out/scores.csv").is_file()


def test_batch_evaluation_and_resume(tmp_path: Path) -> None:
    benchmark = Benchmark(DEFAULT_DATA)
    case = benchmark.get("pillar-crossing-identity-persistence__P0_T2")
    benchmark.cases = {case.case_id: case}
    predictions = tmp_path / "predictions"
    predictions.mkdir()
    video = predictions / f"{case.case_id}.mp4"
    tiny_video(video)
    assets = tmp_path / "assets"
    from proxygenbench.media import file_digest
    for item in [case.assets["proxy"], *case.assets["reference_images"]]:
        path = assets / item["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(video.read_bytes() if item is case.assets["proxy"] else b"mock reference image")
        item["sha256"] = file_digest(path)
    (assets / "data").mkdir()
    (assets / "data/cells.jsonl").write_text(json.dumps({
        "case_id": case.case_id, "scene": case.scene_id, "task_caption": case.generation_prompt,
        "cond_video": [case.assets["proxy"]], "cond_image": case.assets["reference_images"],
        "cond_audio": case.assets["reference_audio"],
    }) + "\n")
    for _ in range(2):
        summary = evaluate_directory(
            benchmark, predictions, assets_root=assets, out_dir=tmp_path / "out",
            judge=MockJudge("4"), max_frames=2, workers=1,
        )
        assert summary["complete_cases"] == 1
        assert summary["cases"][0]["coverage"] == 1
        assert summary["mock"] is True
