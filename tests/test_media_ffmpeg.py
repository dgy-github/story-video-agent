import math
import shutil
import tempfile
import threading
from types import SimpleNamespace
import unittest
from pathlib import Path
from subprocess import TimeoutExpired
from unittest import mock

import story_video_agent.media_ffmpeg as media_module
from story_video_agent.media_ffmpeg import FFmpegMediaProcessor
from story_video_agent.execution import ArtifactStore

class FFmpegMediaTests(unittest.TestCase):
    def test_synthetic_inputs_and_timeout_are_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            for value in (0, -1, math.inf, math.nan, True, "1"):
                with self.subTest(timeout=value), self.assertRaises(ValueError):
                    FFmpegMediaProcessor(Path(root), timeout_seconds=value)
            media = FFmpegMediaProcessor(Path(root))
            invalid = (
                (("red;evil",), {}), (("red\n",), {}),
                (("red",), {"duration": 0}), (("red",), {"duration": math.inf}),
                (("red",), {"fps": 0}), (("red",), {"fps": True}),
                (("red",), {"size": "160x120:evil"}),
            )
            for args, kwargs in invalid:
                with self.subTest(args=args, kwargs=kwargs), self.assertRaises(ValueError):
                    media.generate_color(*args, **kwargs)
            with self.assertRaises(ValueError):
                media.concatenate(None)
            with self.assertRaises(ValueError):
                media.process_artifact(object(), "not-a-ref", start=0, end=1,
                                       supplement_colors="red")

    def test_encode_failure_and_timeout_remove_hidden_partial_outputs(self):
        with tempfile.TemporaryDirectory() as root:
            media = FFmpegMediaProcessor(Path(root))
            with mock.patch.object(media_module.subprocess, "run",
                                   side_effect=TimeoutExpired(["ffmpeg"], 1)):
                with self.assertRaisesRegex(TimeoutError, "ffmpeg_timeout"):
                    media._run(["-f", "lavfi"])
            self.assertEqual(list(Path(root).glob(".ffmpeg-*.mp4")), [])

            def failed(*_args, **_kwargs):
                return SimpleNamespace(returncode=1, stderr="bad")

            with mock.patch.object(media_module.subprocess, "run", side_effect=failed):
                with self.assertRaisesRegex(RuntimeError, "ffmpeg_failed:bad"):
                    media._run(["-f", "lavfi"])
            self.assertEqual(list(Path(root).glob(".ffmpeg-*.mp4")), [])

    def test_concurrent_encodes_get_distinct_published_paths(self):
        with tempfile.TemporaryDirectory() as root:
            media = FFmpegMediaProcessor(Path(root))

            def fake_run(command, **_kwargs):
                Path(command[-1]).write_bytes(b"fake-mp4")
                return SimpleNamespace(returncode=0, stderr="")

            results: list[Path] = []
            errors: list[Exception] = []

            def encode() -> None:
                try:
                    results.append(media._run(["-f", "lavfi"]))
                except Exception as exc:  # pragma: no cover - surfaced below
                    errors.append(exc)

            with mock.patch.object(media_module.subprocess, "run", side_effect=fake_run):
                workers = [threading.Thread(target=encode) for _ in range(2)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(timeout=5)
            self.assertEqual(errors, [])
            self.assertEqual(len({path.name for path in results}), 2)
            self.assertTrue(all(path.is_file() for path in results))
            self.assertEqual(list(Path(root).glob(".ffmpeg-*.mp4")), [])

    def test_real_mp4_generate_crop_and_concat(self):
        with tempfile.TemporaryDirectory() as root:
            media = FFmpegMediaProcessor(Path(root))
            first = media.generate_color("red", 1.0)
            second = media.generate_color("blue", 1.0)
            cropped = media.crop(first, 0.2, 0.8)
            joined = media.concatenate([cropped, second])
            self.assertGreater(joined.stat().st_size, 500)
            self.assertIn(b"ftyp", joined.read_bytes()[:64])

    def test_concat_escapes_special_local_filenames_and_cleans_manifest(self):
        with tempfile.TemporaryDirectory(prefix="ffmpeg quote ' ") as root:
            root_path = Path(root)
            media = FFmpegMediaProcessor(root_path)
            first = media.generate_color("red", 0.5)
            second = media.generate_color("blue", 0.5)
            quoted = root_path / "clip 'quoted'.mp4"
            shutil.copyfile(first, quoted)
            joined = media.concatenate([quoted, second])
            self.assertGreater(joined.stat().st_size, 500)
            self.assertIn(b"ftyp", joined.read_bytes()[:64])
            self.assertEqual(list(root_path.glob(".concat-*.txt")), [])

    def test_concurrent_concat_uses_isolated_manifests(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            media = FFmpegMediaProcessor(root_path)
            first = media.generate_color("red", 0.3)
            second = media.generate_color("green", 0.3)
            third = media.generate_color("blue", 0.3)
            start = threading.Barrier(2)
            results: list[Path] = []
            errors: list[Exception] = []

            def concatenate(parts: list[Path]) -> None:
                try:
                    start.wait(timeout=5)
                    results.append(media.concatenate(parts))
                except Exception as exc:  # pragma: no cover - surfaced below
                    errors.append(exc)

            workers = [
                threading.Thread(target=concatenate, args=([first, second],)),
                threading.Thread(target=concatenate, args=([second, third],)),
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=10)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(errors, [])
            self.assertEqual(len({path.name for path in results}), 2)
            self.assertTrue(all(b"ftyp" in path.read_bytes()[:64] for path in results))
            self.assertEqual(list(root_path.glob(".concat-*.txt")), [])

    def test_real_media_round_trip_through_artifact_store(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            media = FFmpegMediaProcessor(root_path / "work")
            store = ArtifactStore(root_path / "artifacts")
            source_ref = store.put(media.generate_color("green", 1.0).read_bytes())
            result_ref = media.process_artifact(store, source_ref, start=0.1, end=0.8,
                                                supplement_colors=["black"])
            content = store.get(result_ref)
            self.assertIn(b"ftyp", content[:64])
            self.assertNotEqual(source_ref, result_ref)

if __name__ == "__main__": unittest.main()
