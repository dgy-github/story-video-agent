"""Real MP4 operations backed by the optional imageio-ffmpeg binary."""
from __future__ import annotations
import subprocess
import tempfile
from pathlib import Path
import imageio_ffmpeg


class FFmpegMediaProcessor:
    def __init__(self, work_dir: Path | None = None):
        self.work_dir = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="story-video-"))
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

    def _run(self, args: list[str]) -> Path:
        output = self.work_dir / f"out_{len(list(self.work_dir.glob('out_*.mp4')))}.mp4"
        cmd = [self.ffmpeg, "-y", *args, str(output)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise RuntimeError(f"ffmpeg_failed:{result.stderr[-300:]}")
        return output

    def generate_color(self, color: str, duration: float = 1.0, *, size: str = "160x120", fps: int = 8) -> Path:
        if duration <= 0 or fps < 1 or "x" not in size:
            raise ValueError("invalid synthetic video parameters")
        return self._run(["-f", "lavfi", "-i", f"color=c={color}:s={size}:r={fps}", "-t", str(duration), "-pix_fmt", "yuv420p"])

    def crop(self, source: Path, start: float, end: float) -> Path:
        if end <= start or start < 0:
            raise ValueError("invalid crop range")
        return self._run(["-ss", str(start), "-to", str(end), "-i", str(source), "-c", "copy"])

    def concatenate(self, parts: list[Path]) -> Path:
        if not parts:
            raise ValueError("parts required")
        manifest = self.work_dir / "concat.txt"
        manifest.write_text("\n".join(f"file '{p.as_posix().replace(chr(39), chr(39)*2)}'" for p in parts), encoding="utf-8")
        return self._run(["-f", "concat", "-safe", "0", "-i", str(manifest), "-c", "copy"])

    def process_artifact(self, store, source_ref: str, *, start: float, end: float,
                         supplement_colors: list[str] | None = None) -> str:
        source = self.work_dir / "source.mp4"
        source.write_bytes(store.get(source_ref))
        cropped = self.crop(source, start, end)
        parts = [cropped]
        for color in supplement_colors or []:
            parts.append(self.generate_color(color, 0.5))
        joined = self.concatenate(parts)
        return store.put(joined.read_bytes())
