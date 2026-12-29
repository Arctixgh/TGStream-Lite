import asyncio
import tempfile
import unittest
from pathlib import Path

from tgstream_lite.channel_runner import ChannelRunner, ResumeEntry, ResumeStateStore, rotate_posts_from_msg_id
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

    async def test_resume_state_rotates_first_cycle_and_persists(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = str(Path(tmpdir) / "resume_state.json")
            store = ResumeStateStore(state_file)
            store.set(-10055, 20, 42.5)

            settings = Settings(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                hls_output_dir=tmpdir,
                hls_time=2,
                hls_list_size=3,
                hls_delete_threshold=1,
            )
            ch = ChannelConfig(cid=-10055, name="ResumeTest")
            posts = [
                VideoPost(ch.cid, 10, "f1", "u1", 100, "video/mp4", "10.mp4"),
                VideoPost(ch.cid, 20, "f2", "u2", 100, "video/mp4", "20.mp4"),
                VideoPost(ch.cid, 30, "f3", "u3", 100, "video/mp4", "30.mp4"),
            ]
            played: list[tuple[int, float]] = []
            list_calls = 0
            runner: ChannelRunner

            async def list_videos(cid: int):
                nonlocal list_calls
                list_calls += 1
                if list_calls >= 2:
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
                resume_store=store,
            )

            def fake_job(post: VideoPost, start_offset_sec: float = 0.0):
                played.append((post.msg_id, start_offset_sec))
                staging = str(Path(runner.hls.output_dir) / "_staging" / f"job_{post.msg_id}")
                return _FakeJob(f"job_{post.msg_id}", staging, [("s0.ts", 2.0)], fail=False)

            runner._create_job = fake_job  # type: ignore[method-assign]
            await runner.run()

            self.assertEqual(played, [(20, 42.5), (30, 0.0), (10, 0.0)])
            reloaded = ResumeStateStore(state_file)
            self.assertEqual(reloaded.get(-10055), ResumeEntry(msg_id=10, offset_sec=2.0))
            self.assertEqual([p.msg_id for p in rotate_posts_from_msg_id(posts, 25)], [30, 10, 20])

    async def test_midstream_stall_recovers_from_elapsed_offset(self):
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
            ch = ChannelConfig(cid=-10077, name="MidstreamTest")
            posts = [VideoPost(ch.cid, 5, "f5", "u5", 100, "video/mp4", "5.mp4")]
            attempts: list[float] = []
            runner: ChannelRunner

            async def list_videos(cid: int):
                if len(attempts) >= 2:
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

            def fake_job(post: VideoPost, start_offset_sec: float = 0.0):
                attempts.append(start_offset_sec)
                staging = str(Path(runner.hls.output_dir) / "_staging" / f"job_{len(attempts)}")
                job = _FakeJob(
                    f"job_{len(attempts)}",
                    staging,
                    [("s0.ts", 2.0), ("s1.ts", 2.0)],
                    fail=False,
                )
                if len(attempts) == 1:
                    orig_next = job.next_segment

                    async def fail_after_segments():
                        seg = await orig_next()
                        if seg is None:
                            raise RuntimeError("ffmpeg stalled for >45s")
                        return seg

                    job.next_segment = fail_after_segments  # type: ignore[method-assign]
                return job

            runner._create_job = fake_job  # type: ignore[method-assign]
            await runner.run()

            self.assertEqual(attempts, [0.0, 4.0])

    async def test_request_refresh_appends_new_videos_mid_cycle(self):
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
            ch = ChannelConfig(cid=-10088, name="RefreshTest")
            initial = [VideoPost(ch.cid, 1, "f1", "u1", 100, "video/mp4", "1.mp4")]
            updated = [
                VideoPost(ch.cid, 1, "f1", "u1", 100, "video/mp4", "1.mp4"),
                VideoPost(ch.cid, 2, "f2", "u2", 100, "video/mp4", "2.mp4"),
            ]
            played: list[int] = []
            list_calls = 0
            runner: ChannelRunner

            async def list_videos(cid: int):
                nonlocal list_calls
                list_calls += 1
                if list_calls == 1:
                    return list(initial)
                if list_calls == 2:
                    return list(updated)
                runner._stop_event.set()
                return list(updated)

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
                played.append(post.msg_id)
                if post.msg_id == 1 and len(played) == 1:
                    runner.request_refresh()
                staging = str(Path(runner.hls.output_dir) / "_staging" / f"job_{post.msg_id}")
                return _FakeJob(f"job_{post.msg_id}", staging, [("s0.ts", 2.0)], fail=False)

            runner._create_job = fake_job  # type: ignore[method-assign]
            await runner.run()

            self.assertEqual(played, [1, 2])

    async def test_idle_pause_and_viewer_wakeup(self):
        from tgstream_lite.server import StreamRegistry

        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                hls_output_dir=tmpdir,
                hls_time=2,
                hls_list_size=2,
                hls_delete_threshold=1,
                idle_pause_sec=1,
            )
            ch = ChannelConfig(cid=-10066, name="IdleTest")
            registry = StreamRegistry(settings)
            registry.last_viewer_at[ch.cid] = 0.0
            posts = [VideoPost(ch.cid, 7, "f7", "u7", 100, "video/mp4", "7.mp4")]
            attempts: list[float] = []
            runner: ChannelRunner

            async def list_videos(cid: int):
                if len(attempts) >= 2:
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
                idle_pause_sec=1,
                last_viewer_fn=registry.get_last_viewer,
                viewer_event=registry.get_viewer_event(ch.cid),
            )

            def fake_job(post: VideoPost, start_offset_sec: float = 0.0):
                attempts.append(start_offset_sec)
                staging = str(Path(runner.hls.output_dir) / "_staging" / f"job_{len(attempts)}")
                job = _FakeJob(
                    f"job_{len(attempts)}",
                    staging,
                    [("s0.ts", 2.0), ("s1.ts", 2.0), ("s2.ts", 2.0)],
                    fail=False,
                )
                if len(attempts) == 1:
                    orig_next = job.next_segment
                    idx = 0

                    async def expire_viewer_after_two_segs():
                        nonlocal idx
                        seg = await orig_next()
                        idx += 1
                        if idx == 2:
                            # Simulate viewer disappearing > idle_pause_sec ago once buffer is warm
                            registry.last_viewer_at[ch.cid] = 0.0
                            runner._warmed_up_at = 0.0
                        return seg

                    job.next_segment = expire_viewer_after_two_segs  # type: ignore[method-assign]
                return job

            runner._create_job = fake_job  # type: ignore[method-assign]
            task = runner.start()
            try:
                # Pre-buffers hls_list_size (2) segments first, then pauses idle
                await asyncio.sleep(0.1)
                self.assertTrue(runner.paused_idle)
                self.assertEqual(len(runner.hls.window), 2)
                self.assertEqual(attempts, [0.0])

                # Viewer returns -> wakes up and resumes from 4.0s
                registry.touch_viewer(ch.cid)
                await asyncio.wait_for(task, timeout=2.0)
                self.assertEqual(attempts, [0.0, 4.0])
            finally:
                await runner.stop()

    async def test_shuffle_and_new_videos_mixed_into_remaining_queue(self):
        import random

        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                hls_output_dir=tmpdir,
                hls_time=2,
                hls_list_size=3,
                hls_delete_threshold=1,
                hls_mode="loop,shuffle",
                hls_loop_all=True,
                hls_shuffle=True,
            )
            ch = ChannelConfig(cid=-10044, name="ShuffleTest")
            initial = [VideoPost(ch.cid, i, f"f{i}", f"u{i}", 100, "video/mp4", f"{i}.mp4") for i in range(1, 6)]
            new_post = VideoPost(ch.cid, 99, "f99", "u99", 100, "video/mp4", "99.mp4")
            played: list[int] = []
            list_calls = 0
            runner: ChannelRunner

            async def list_videos(cid: int):
                nonlocal list_calls
                list_calls += 1
                if list_calls == 1:
                    return list(initial)
                if list_calls == 2:
                    return list(initial) + [new_post, new_post]
                runner._stop_event.set()
                return list(initial) + [new_post, new_post]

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
                played.append(post.msg_id)
                if len(played) == 1:
                    runner.request_refresh()
                staging = str(Path(runner.hls.output_dir) / "_staging" / f"job_{post.msg_id}_{len(played)}")
                return _FakeJob(f"job_{post.msg_id}_{len(played)}", staging, [("s0.ts", 2.0)], fail=False)

            runner._create_job = fake_job  # type: ignore[method-assign]
            rng_state = random.getstate()
            random.seed(42)
            try:
                await runner.run()
            finally:
                random.setstate(rng_state)

            # First cycle should play all 5 initial videos + the newly added msg_id 99 without repeating any in cycle 1
            first_cycle_played = played[:6]
            self.assertEqual(set(first_cycle_played), {1, 2, 3, 4, 5, 99})
            # With seed 42, new_post (99) is shuffled into the remaining queue rather than forced last
            self.assertNotEqual(first_cycle_played[-1], 99)

    async def test_no_loop_waits_and_plays_only_new_videos_on_refresh(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(
                api_id=1,
                api_hash="hash",
                bot_token="tok",
                hls_output_dir=tmpdir,
                hls_time=2,
                hls_list_size=3,
                hls_delete_threshold=1,
                hls_mode="none",
                hls_loop_all=False,
                hls_shuffle=False,
            )
            ch = ChannelConfig(cid=-10033, name="NoLoopTest")
            initial = [
                VideoPost(ch.cid, 1, "f1", "u1", 100, "video/mp4", "1.mp4"),
                VideoPost(ch.cid, 2, "f2", "u2", 100, "video/mp4", "2.mp4"),
            ]
            updated = initial + [VideoPost(ch.cid, 3, "f3", "u3", 100, "video/mp4", "3.mp4")]
            played: list[int] = []
            list_calls = 0

            async def list_videos(cid: int):
                nonlocal list_calls
                list_calls += 1
                if list_calls == 1:
                    return list(initial)
                return list(updated)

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
                played.append(post.msg_id)
                staging = str(Path(runner.hls.output_dir) / "_staging" / f"job_{post.msg_id}")
                return _FakeJob(f"job_{post.msg_id}", staging, [("s0.ts", 2.0)], fail=False)

            runner._create_job = fake_job  # type: ignore[method-assign]
            task = runner.start()
            try:
                await asyncio.sleep(0.1)
                self.assertEqual(played, [1, 2])

                # Trigger refresh with new video 3: should play only 3, not replay 1 or 2
                runner.request_refresh()
                await asyncio.sleep(0.1)
                self.assertEqual(played, [1, 2, 3])
            finally:
                await runner.stop()
