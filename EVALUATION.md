# Evaluating Your Video Generator

**Generate first, evaluate second.** ProxyGenBench supplies generation inputs and
fixed checklists, not ground-truth output videos. Use your own video generator;
the evaluator does not generate videos.

## 1. Install and Download

Requirements: Python 3.10+, `ffmpeg`, and `ffprobe`. The evaluator itself uses
the Python standard library.

```bash
git clone https://github.com/2kxx/ProxyGenBench.git
cd ProxyGenBench
pip install -e .
pip install huggingface_hub
hf download 2kxx/ProxyGenBench --repo-type dataset --local-dir dataset
python -m proxygenbench validate --dataset dataset
```

The public input release contains **50 scenes, 300 configurations, and 291
conditioning files**. Studio 3D inputs are not included in this release.
These public-release counts differ from the full benchmark reported in the paper.

## 2. Generate Videos with Your Own Model

Read `dataset/data/cells.jsonl`. Each row is an independent generation task:

| Field | Use |
| :--- | :--- |
| `case_id` | Stable identifier used for prediction filenames and evaluation. |
| `task_caption` | Complete generation prompt; pass it unchanged. |
| `cond_video` | Structural proxy video, if supplied. |
| `cond_image` | Ordered image references. |
| `cond_audio` | Ordered audio references. |
| `target_video` | Requested width, height, and duration. |

Resolve every condition's `path` relative to `dataset/`. Keep the order of
conditions: “reference image 1” means the first entry in `cond_image`, not the
first filename after sorting. Empty arrays mean that no condition of that
modality is supplied. Do not attach extra references or add a proxy to a
no-proxy configuration.

Run your own model or service and save each output as:

```text
predictions/
  pillar-crossing-identity-persistence__P0_T2.mp4
  cat-executive-list-reaction__P0_T0.mp4
  ...
```

The filename must be `<case_id>.mp4`. Legacy filenames are also accepted via
`legacy_case_id`; do not save both names for the same output. Keep generated
audio when applicable. Record your generation model/version, settings, dataset
revision, and failed or unsupported tasks. Generation implementations are
intentionally not included.

To inspect one task and its checklist:

```bash
python -m proxygenbench show \
  --case-id pillar-crossing-identity-persistence__P0_T2
```

## 3. Configure the Evaluation Judge

The **judge is separate from your video generator**. Supply an OpenAI-compatible
multimodal chat-completions endpoint that accepts images and, for audio checks,
`input_audio`.

```bash
export PROXYGENBENCH_BASE_URL="https://your-judge.example/v1"
export PROXYGENBENCH_MODEL="your-multimodal-judge"
export PROXYGENBENCH_API_KEY="your-own-key"
```

Credentials are read from your environment, never stored in benchmark files.
Evaluation sends frames and applicable reference/audio inputs to your chosen
endpoint and may incur API charges. A text-only model cannot perform this task.
If your judge does not support audio, use `--no-audio`; audio-dependent checks
will be marked unscorable rather than assigned invented scores.

## 4. Evaluate

One video:

```bash
python -m proxygenbench evaluate \
  --case-id pillar-crossing-identity-persistence__P0_T2 \
  --video predictions/pillar-crossing-identity-persistence__P0_T2.mp4 \
  --assets-root dataset \
  --out runs/pillar
```

All generated videos:

```bash
python -m proxygenbench evaluate-batch \
  --predictions predictions \
  --assets-root dataset \
  --out runs/my-model
```

Batch evaluation resumes saved case results when the video, judge model, and
benchmark version match. Use `--overwrite` to rerun, including when changing
judge configuration. `--workers` controls concurrent metric requests within
each video; videos are processed sequentially. `--max-frames` and `--max-images`
control evidence budgets. Frame selection spans the video rather than taking
only its beginning.

For a no-network pipeline test, append `--provider mock`. Mock results are
synthetic and must not be reported as benchmark performance.

## 5. Read Results

Each case produces `result.json` with atomic answers, evidence, judge model,
video hash, coverage, and **Preserve / Complete / Bind / Strict / Joint** scores.
Batch evaluation additionally produces `summary.json` and `scores.csv`.
Scores are normalized to 0–1; multiply by 100 for the paper's display scale.

```text
focus = weighted mean of applicable scored checks
P = mean(P1, P2, P3)
C = mean(C1, C2, C3)
B = mean(B1, B2)
Q = mean(applicable P, C, B)
Strict = Q × critical_exact_pass_rate²
```

The critical exact-pass rate counts critical checks attaining score 1.
Joint requires all critical checks to pass their configured thresholds.

Missing inputs, unsupported audio, invalid judge answers, and API failures are
reported explicitly. Per-case scores may cover only the scored checks: always
inspect `coverage` and `evaluation_complete`. The batch `planned_average`
uses all public configurations as its denominator; missing or incomplete
evaluations contribute zero. Its completion counts are reported alongside it.
Batch exit code 1 means the run is incomplete, not that the video model scored
poorly.

The public subset is not the full paper benchmark. Do not compare its aggregate
directly with the paper leaderboard. Record the dataset revision, judge
model/provider, evidence budgets, and coverage when reporting new results.
