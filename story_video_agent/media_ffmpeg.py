"""Real MP4 operations backed by the optional imageio-ffmpeg binary."""
from __future__ import annotations
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path
import imageio_ffmpeg


class FFmpegMediaProcessor:
    _SIZE_RE = re.compile(r"^[1-9][0-9]{0,4}x[1-9][0-9]{0,4}$", re.ASCII)
    _COLOR_RE = re.compile(r"^[A-Za-z0-9#.,()_ -]{1,64}$", re.ASCII)

    def __init__(self, work_dir: Path | None = None, *, timeout_seconds: float = 60.0):
        self.work_dir = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="story-video-"))
        self.work_dir.mkdir(parents=True, exist_ok=True)
        if (not isinstance(timeout_seconds, (int, float))
                or isinstance(timeout_seconds, bool)
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be a finite positive number")
        self.timeout_seconds = float(timeout_seconds)
        self.ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

    def _run(self, args: list[str]) -> Path:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=self.work_dir, prefix=".ffmpeg-", suffix=".mp4",
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        output = self.work_dir / temporary.name.lstrip(".")
        try:
            cmd = [self.ffmpeg, "-y", "-nostdin", *args, str(temporary)]
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=self.timeout_seconds,
                )
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("ffmpeg_timeout") from exc
            if result.returncode:
                raise RuntimeError(f"ffmpeg_failed:{result.stderr[-300:]}")
            # The hidden temporary keeps a failed/crashed encode from looking
            # like a completed media path. Publication is visible only after
            # ffmpeg exits successfully.
            os.replace(temporary, output)
            temporary = None
            self._fsync_directory()
            return output
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass

    def _fsync_directory(self) -> None:
        """Persist output directory metadata where the platform allows it."""

        if os.name == "nt":
            return
        try:
            descriptor = os.open(self.work_dir, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)

    def generate_color(self, color: str, duration: float = 1.0, *, size: str = "160x120", fps: int = 8) -> Path:
        if (not isinstance(color, str) or not self._COLOR_RE.fullmatch(color)
                or not isinstance(duration, (int, float)) or isinstance(duration, bool)
                or not math.isfinite(duration) or duration <= 0
                or not isinstance(fps, int) or isinstance(fps, bool) or fps < 1
                or not isinstance(size, str) or not self._SIZE_RE.fullmatch(size)):
            raise ValueError("invalid synthetic video parameters")
        return self._run(["-f", "lavfi", "-i", f"color=c={color}:s={size}:r={fps}", "-t", str(duration), "-pix_fmt", "yuv420p"])

    def crop(self, source: Path, start: float, end: float) -> Path:
        try:
            source_path = Path(source)
        except TypeError as exc:
            raise ValueError("invalid crop source") from exc
        if (not source_path.is_file()
                or not isinstance(start, (int, float)) or isinstance(start, bool)
                or not isinstance(end, (int, float)) or isinstance(end, bool)
                or not math.isfinite(start) or not math.isfinite(end)
                or end <= start or start < 0):
            raise ValueError("invalid crop range")
        return self._run(["-ss", str(start), "-i", str(source_path), "-t", str(end - start), "-c", "copy"])

    @staticmethod
    def _concat_path(path: Path) -> str:
        try:
            path = Path(path)
        except TypeError as exc:
            raise ValueError("concat parts must be existing local files") from exc
        if not path.is_file():
            raise ValueError("concat parts must be existing local files")
        value = path.resolve().as_posix()
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("concat paths cannot contain control characters")
        # ffconcat uses an av_get_token-style quoted path.  This is the form
        # documented by FFmpeg for embedded single quotes (close quote,
        # escaped quote, reopen quote), rather than shell-style doubling.
        escaped = value.replace("\\", "\\\\").replace("'", r"'\''")
        return f"file '{escaped}'"

    def concatenate(self, parts: list[Path]) -> Path:
        if isinstance(parts, (str, bytes)):
            raise ValueError("parts required")
        try:
            parts = list(parts)
        except TypeError as exc:
            raise ValueError("parts required") from exc
        if not parts:
            raise ValueError("parts required")
        descriptor, manifest_name = tempfile.mkstemp(
            dir=self.work_dir, prefix=".concat-", suffix=".txt",
        )
        os.close(descriptor)
        manifest = Path(manifest_name)
        try:
            lines = ["ffconcat version 1.0"] + [self._concat_path(part) for part in parts]
            manifest.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            return self._run(["-f", "concat", "-safe", "0", "-i", str(manifest), "-c", "copy"])
        finally:
            try:
                manifest.unlink()
            except FileNotFoundError:
                pass

    def process_artifact(self, store, source_ref: str, *, start: float, end: float,
                         supplement_colors: list[str] | None = None) -> str:
        if supplement_colors is None:
            colors: list[str] = []
        elif isinstance(supplement_colors, (str, bytes)):
            raise ValueError("supplement_colors must be a list of color strings")
        else:
            try:
                colors = list(supplement_colors)
            except TypeError as exc:
                raise ValueError("supplement_colors must be a list of color strings") from exc
        descriptor, source_name = tempfile.mkstemp(
            dir=self.work_dir, prefix=".source-", suffix=".mp4",
        )
        os.close(descriptor)
        source = Path(source_name)
        try:
            source.write_bytes(store.get(source_ref))
            cropped = self.crop(source, start, end)
            parts = [cropped]
            for color in colors:
                parts.append(self.generate_color(color, 0.5))
            joined = self.concatenate(parts)
            return store.put(joined.read_bytes())
        finally:
            try:
                source.unlink()
            except FileNotFoundError:
                pass
