"""Small ffmpeg-backed media cache used by the public evaluator."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence


def _require(binary: str) -> str:
    path = shutil.which(binary)
    if not path:
        raise RuntimeError(f"{binary} is required but was not found on PATH")
    return path


def file_digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


@dataclass(frozen=True)
class Frame:
    path: str
    time_sec: float


class VideoCache:
    def __init__(self, path: str | Path, cache_dir: str | Path):
        self.path = Path(path)
        if not self.path.is_file():
            raise FileNotFoundError(f"video not found: {self.path}")
        self.cache_dir = Path(cache_dir) / file_digest(self.path)[:20]
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def probe(self) -> dict[str, Any]:
        target = self.cache_dir / "probe.json"
        if target.is_file():
            return json.loads(target.read_text(encoding="utf-8"))
        command = [
            _require("ffprobe"),
            "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,width,height,avg_frame_rate",
            "-of", "json",
            str(self.path),
        ]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
        if completed.returncode != 0:
            raise RuntimeError(f"ffprobe failed: {completed.stderr.strip()}")
        payload = json.loads(completed.stdout or "{}")
        duration = float((payload.get("format") or {}).get("duration") or 0.0)
        streams = payload.get("streams") or []
        video_stream = next(
            (row for row in streams if row.get("codec_type") == "video"), {}
        )
        audio_stream = next(
            (row for row in streams if row.get("codec_type") == "audio"), None
        )
        output = {
            "duration_sec": duration,
            "width": int(video_stream.get("width") or 0),
            "height": int(video_stream.get("height") or 0),
            "has_audio": audio_stream is not None,
            "path_hash": file_digest(self.path),
        }
        target.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
        return output

    def frames(
        self,
        start: float,
        end: float,
        count: int,
        *,
        max_side: int = 640,
        tag: str = "",
    ) -> list[Frame]:
        meta = self.probe()
        duration = float(meta["duration_sec"] or end or 1.0)
        start = max(0.0, min(float(start), duration))
        end = max(start + 0.05, min(float(end), duration))
        count = max(1, int(count))
        span = end - start
        key = hashlib.sha256(
            json.dumps(
                {
                    "video": meta["path_hash"],
                    "start": round(start, 3),
                    "end": round(end, 3),
                    "count": count,
                    "max_side": max_side,
                    "tag": tag,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:20]
        target = self.cache_dir / "frames" / key
        index = target / "index.json"
        if index.is_file():
            return [Frame(**row) for row in json.loads(index.read_text())]
        target.mkdir(parents=True, exist_ok=True)
        fps = max(0.05, count / max(span, 1e-6))
        command = [
            _require("ffmpeg"),
            "-nostdin", "-v", "error", "-y",
            "-ss", f"{start:.3f}",
            "-t", f"{span:.3f}",
            "-i", str(self.path),
            "-vf", f"fps={fps:.8f},scale='min({max_side},iw)':-2",
            "-q:v", "3",
            str(target / "frame_%04d.jpg"),
        ]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=180)
        if completed.returncode != 0:
            raise RuntimeError(f"ffmpeg frame extraction failed: {completed.stderr.strip()}")
        files = sorted(target.glob("frame_*.jpg"))
        if not files:
            raise RuntimeError("ffmpeg produced no frames")
        if len(files) > count:
            keep = {
                round(index * (len(files) - 1) / max(count - 1, 1))
                for index in range(count)
            }
            files = [path for index, path in enumerate(files) if index in keep]
        times = (
            [start] if len(files) == 1
            else [start + span * index / (len(files) - 1) for index in range(len(files))]
        )
        rows = [
            {"path": str(path), "time_sec": round(time_sec, 3)}
            for path, time_sec in zip(files, times)
        ]
        index.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
        return [Frame(**row) for row in rows]

    def audio_wav(self, *, sample_rate: int = 16000) -> str | None:
        if not self.probe()["has_audio"]:
            return None
        target = self.cache_dir / "audio" / f"track_{sample_rate}.wav"
        if target.is_file():
            return str(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        command = [
            _require("ffmpeg"),
            "-nostdin", "-v", "error", "-y",
            "-i", str(self.path),
            "-vn", "-ac", "1", "-ar", str(sample_rate),
            str(target),
        ]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=180)
        if completed.returncode != 0 or not target.is_file():
            return None
        return str(target)


def resolve_assets(
    case_assets: dict[str, Any],
    *,
    assets_root: str | Path | None = None,
    proxy_override: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(assets_root) if assets_root else None
    proxy_asset = case_assets.get("proxy") or {}
    proxy_path = Path(proxy_override) if proxy_override else (
        root / proxy_asset["path"]
        if root and proxy_asset.get("path") else None
    )
    if proxy_path is not None and not proxy_path.is_file():
        raise FileNotFoundError(f"Missing proxy: {proxy_path}")
    images = []
    for asset in case_assets.get("reference_images") or []:
        path = root / asset["path"] if root else None
        if path is not None:
            if not path.is_file():
                raise FileNotFoundError(f"Missing reference image: {path}")
            images.append(str(path))
    audio = []
    for asset in case_assets.get("reference_audio") or []:
        path = root / asset["path"] if root else None
        if path is not None:
            if not path.is_file():
                raise FileNotFoundError(f"Missing reference audio: {path}")
            audio.append(str(path))
    return {
        "proxy": str(proxy_path) if proxy_path and proxy_path.is_file() else None,
        "reference_images": images,
        "reference_audio": audio,
    }
