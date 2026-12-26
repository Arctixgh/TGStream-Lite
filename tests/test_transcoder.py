import asyncio
import unittest

from tgstream_lite.config import Settings
from tgstream_lite.transcoder import HLSSegmentJob


def _make_job(audio_mode: str = "auto", video_mode: str = "auto") -> HLSSegmentJob:
    settings = Settings(hls_audio_mode=audio_mode, hls_video_mode=video_mode)

    async def dummy_stream(start: int, end: int):
        if False:
            yield b""

    return HLSSegmentJob(
        cid=-1001,
        msg_id=1,
        job_id="test_job",
        staging_dir="hls/_staging",
        settings=settings,
        local_port=8080,
        stream_range_fn=dummy_stream,
        file_size=1024,
        mime_type="video/mp4",
        register_source_fn=lambda *_: None,
        unregister_source_fn=lambda *_: None,
    )


class TestMultiAudioTranscoder(unittest.TestCase):
    def test_auto_mode_mixed_audio_tracks(self) -> None:
        job = _make_job(audio_mode="auto")
        transcode_video, audio_flags = job._decide_modes("h264", "yuv420p", ["aac", "ac3", "opus"])
        self.assertFalse(transcode_video)
        self.assertEqual(audio_flags, [False, True, True])
        self.assertEqual(
            job._build_audio_args(audio_flags),
            [
                "-c:a:0", "copy",
                "-c:a:1", "aac", "-b:a:1", "128k", "-ac:a:1", "2", "-ar:a:1", "48000",
                "-c:a:2", "aac", "-b:a:2", "128k", "-ac:a:2", "2", "-ar:a:2", "48000",
            ],
        )

    def test_auto_mode_all_aac_copies_all(self) -> None:
        job = _make_job(audio_mode="auto")
        _, audio_flags = job._decide_modes("h264", "yuv420p", ["aac", "aac"])
        self.assertEqual(audio_flags, [False, False])
        self.assertEqual(job._build_audio_args(audio_flags), ["-c:a", "copy"])

    def test_aac_mode_transcodes_all_tracks(self) -> None:
        job = _make_job(audio_mode="aac")
        _, audio_flags = job._decide_modes("h264", "yuv420p", ["aac", "mp3"])
        self.assertEqual(audio_flags, [True, True])
        self.assertEqual(
            job._build_audio_args(audio_flags),
            ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000"],
        )

    def test_silent_video_has_empty_audio_flags(self) -> None:
        job = _make_job(audio_mode="auto")
        _, audio_flags = job._decide_modes("h264", "yuv420p", [])
        self.assertEqual(audio_flags, [])
        self.assertEqual(job._build_audio_args(audio_flags), ["-c:a", "copy"])


if __name__ == "__main__":
    unittest.main()
