import asyncio
import tempfile
import unittest
from pathlib import Path

from tgstream_lite.channel_runner import ChannelRunner
from tgstream_lite.config import ChannelConfig, Settings
from tgstream_lite.telegram_client import VideoPost
from tgstream_lite.transcoder import SegmentItem


class _FakeJob:
    def __init__(self, job_id: str, staging_dir: str, segments: list[tuple[str, float]], fail: bool = False):
        self.job_id = job_id
        self.staging_dir = staging_dir
        self._segments = segments
        self._fail = fail
        self._idx = 0
        self.stopped = False

    def start(self) -> None:
        Path(self.staging_dir).mkdir(parents=True, exist_ok=True)

    async def next_segment(self):
        await asyncio.sleep(0)
        if self._fail:
            raise RuntimeError("corrupt video stream")
        if self._idx >= len(self._segments):
            return None
        name, dur = self._segments[self._idx]
        self._idx += 1
        p = Path(self.staging_dir) / name
        p.write_bytes(b"\x47" + b"\x00" * 187)
        return SegmentItem(path=str(p), duration=dur)

    async def stop(self) -> None:
        self.stopped = True


class TestChannelRunner(unittest.IsolatedAsyncioTestCase):
    async def test_skips_failed_video_and_loops(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                hls_output_dir=tmpdir,
                hls_time=2,
                hls_list_size=4,
                hls_delete_threshold=1,
            )
            ch = ChannelConfig(cid=-10010, name="Movies")
            posts = [
                VideoPost(-10010, 1, "f1", "u1", 100, "video/mp4", "bad.mp4"),
                VideoPost(-10010, 2, "f2", "u2", 100, "video/mp4", "good.mp4"),
            ]

            played_msg_ids: list[int] = []
            list_calls = 0

            async def list_videos(cid: int):
                nonlocal list_calls
                list_calls += 1
                if list_calls >= 3:
                    runner._stop_event.set()
                return posts

            runner = ChannelRunner(
                channel=ch,
                settings=settings,
                local_port=8080,
                list_videos_fn=list_videos,
                stream_range_fn=lambda *a: None,
                register_source_fn=lambda *a: None,
                unregister_source_fn=lambda *a: None,
                pace_realtime=False,
                empty_retry_delay=0.05,
            )

            def fake_create_job(post: VideoPost):
                played_msg_ids.append(post.msg_id)
                staging = str(Path(runner.hls.output_dir) / "_staging" / f"job_{post.msg_id}")
                if post.msg_id == 1:
                    return _FakeJob(f"j{post.msg_id}", staging, [], fail=True)
                return _FakeJob(f"j{post.msg_id}", staging, [("s0.ts", 2.0)], fail=False)

            runner._create_job = fake_create_job  # type: ignore[method-assign]
            await runner.run()

            # Should have attempted bad (1), succeeded good (2), and looped to attempt 1 & 2 again
            self.assertIn(1, played_msg_ids)
            self.assertGreaterEqual(played_msg_ids.count(2), 2)

    async def test_multiple_independent_channels(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                hls_output_dir=tmpdir,
                hls_time=2,
                hls_list_size=3,
                hls_delete_threshold=1,
            )
            channels = [ChannelConfig(cid=-1001 - i, name=f"Ch{i}") for i in range(4)]
            runners: list[ChannelRunner] = []

            for ch in channels:
                calls = 0

                async def make_lister(cid: int, _ch=ch):
                    nonlocal calls
                    calls += 1
                    if calls >= 2:
                        # Stop after first full cycle
                        for r in runners:
                            if r.channel.cid == cid:
                                r._stop_event.set()
                    return [VideoPost(cid, 10, "f", "u", 100, "video/mp4", "v.mp4")]

                r = ChannelRunner(
                    channel=ch,
                    settings=settings,
                    local_port=8080,
                    list_videos_fn=make_lister,
                    stream_range_fn=lambda *a: None,
                    register_source_fn=lambda *a: None,
                    unregister_source_fn=lambda *a: None,
                    pace_realtime=False,
                    empty_retry_delay=0.05,
                )

                def _job(post: VideoPost, _r=r):
                    staging = str(Path(_r.hls.output_dir) / "_staging" / f"j_{post.cid}")
                    return _FakeJob(f"j_{post.cid}", staging, [("a.ts", 2.0)], fail=False)

                r._create_job = _job  # type: ignore[method-assign]
                runners.append(r)

            await asyncio.gather(*(r.run() for r in runners))
            for ch in channels:
                self.assertFalse(Path(tmpdir, str(ch.cid)).exists())

    async def test_graceful_stop_cleans_hls_and_staging(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                hls_output_dir=tmpdir,
                hls_time=2,
                hls_list_size=3,
                hls_delete_threshold=1,
            )
            ch = ChannelConfig(cid=-10099, name="StopTest")

            async def list_videos(cid: int):
                return [VideoPost(cid, 1, "f", "u", 100, "video/mp4", "v.mp4")]

            runner = ChannelRunner(
                channel=ch,
                settings=settings,
                local_port=8080,
                list_videos_fn=list_videos,
                stream_range_fn=lambda *a: None,
                register_source_fn=lambda *a: None,
                unregister_source_fn=lambda *a: None,
                pace_realtime=False,
                empty_retry_delay=0.05,
            )

            def fake_job(post: VideoPost):
                staging = str(Path(runner.hls.output_dir) / "_staging" / "job_stop")
                return _FakeJob("job_stop", staging, [("s0.ts", 2.0), ("s1.ts", 2.0)], fail=False)

            runner._create_job = fake_job  # type: ignore[method-assign]
            runner.start()
            await asyncio.sleep(0.05)
            await runner.stop()
            self.assertFalse(Path(tmpdir, str(ch.cid)).exists())
