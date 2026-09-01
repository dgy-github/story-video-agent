import tempfile
import unittest
from pathlib import Path
from story_video_agent.media_ffmpeg import FFmpegMediaProcessor
from story_video_agent.execution import ArtifactStore

class FFmpegMediaTests(unittest.TestCase):
    def test_real_mp4_generate_crop_and_concat(self):
        with tempfile.TemporaryDirectory() as root:
            media = FFmpegMediaProcessor(Path(root))
            first = media.generate_color("red", 1.0)
            second = media.generate_color("blue", 1.0)
            cropped = media.crop(first, 0.2, 0.8)
            joined = media.concatenate([cropped, second])
            self.assertGreater(joined.stat().st_size, 500)
            self.assertIn(b"ftyp", joined.read_bytes()[:64])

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
