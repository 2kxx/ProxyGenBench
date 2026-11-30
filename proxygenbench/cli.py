"""Command-line evaluation of user-generated videos."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

from .batch import evaluate_directory, validate_dataset
from .benchmark import Benchmark
from .evaluation import evaluate_case
from .judge import build_judge

DEFAULT_DATA = Path(__file__).resolve().parent / "data"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="proxygenbench")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list public benchmark cases")
    show = commands.add_parser("show", help="show a case's generation inputs and checklist")
    show.add_argument("--case-id", required=True)
    validate = commands.add_parser("validate", help="check downloaded dataset and media hashes")
    validate.add_argument("--dataset", type=Path, required=True)
    for name, help_text in [
        ("evaluate", "evaluate one generated video"),
        ("evaluate-batch", "evaluate <case_id>.mp4 files in a prediction directory"),
    ]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--assets-root", type=Path, required=True)
        command.add_argument("--out", type=Path, required=True)
        if name == "evaluate":
            command.add_argument("--case-id", required=True)
            command.add_argument("--video", type=Path, required=True)
            command.add_argument("--metric", action="append")
        else:
            command.add_argument("--predictions", type=Path, required=True)
            command.add_argument("--overwrite", action="store_true", help="rerun previously saved case results")
        command.add_argument("--provider", choices=["openai", "mock"], default="openai")
        command.add_argument("--base-url")
        command.add_argument("--model")
        command.add_argument("--max-frames", type=int, default=32)
        command.add_argument("--max-images", type=int, default=32)
        command.add_argument("--workers", type=int, default=4)
        command.add_argument("--mock-answer", default="yes")
        command.add_argument("--no-audio", action="store_true", help="judge endpoint cannot consume audio")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        benchmark = Benchmark(args.data)
        if args.command == "list":
            for case_id in benchmark.ids():
                case = benchmark.get(case_id)
                print(f"{case_id}\t{case.source_group}\t{len(case.metrics)} checks")
            return 0
        if args.command == "show":
            case = benchmark.get(args.case_id)
            print(json.dumps(case.__dict__, ensure_ascii=False, indent=2))
            return 0
        if args.command == "validate":
            print(json.dumps(validate_dataset(benchmark, args.dataset), indent=2))
            return 0
        if min(args.max_frames, args.max_images, args.workers) < 1:
            raise ValueError("Frame/image budgets and workers must be positive.")
        judge = build_judge(
            args.provider, base_url=args.base_url, model_id=args.model,
            max_images=args.max_images, mock_answer=args.mock_answer,
        )
        judge.supports_audio = not args.no_audio
        if args.command == "evaluate-batch":
            report = evaluate_directory(
                benchmark, args.predictions, assets_root=args.assets_root,
                out_dir=args.out, judge=judge, overwrite=args.overwrite,
                max_frames=args.max_frames, workers=args.workers,
            )
            print(json.dumps(report, indent=2))
            return 0 if report["complete_cases"] == report["planned_cases"] else 1
        result = evaluate_case(
            benchmark, args.case_id, args.video, judge=judge, out_dir=args.out,
            assets_root=args.assets_root, metric_ids=args.metric,
            max_frames=args.max_frames, workers=args.workers,
        )
        fields = ["case_id", "P", "C", "B", "Q", "Strict", "Joint", "scored_count", "metric_count"]
        print(json.dumps({key: result[key] for key in fields}, indent=2))
        return 0 if result["scored_count"] == result["metric_count"] else 1
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
