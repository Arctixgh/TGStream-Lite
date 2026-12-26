import os
import tempfile
import unittest
from pathlib import Path

from tgstream_lite.hls import HLSStreamSession


def _make_dummy_ts(path: str, pts_val: int = 90000) -> None:
    """Create a minimal 188-byte MPEG-TS packet with a PES header containing a PTS."""
    pkt = bytearray(188)
    pkt[0] = 0x47
    pkt[1] = 0x41  # PUSI=1, PID=0x0100
    pkt[2] = 0x00
    pkt[3] = 0x10  # payload only
    # PES header: 00 00 01 E0 (video stream), len=0, flags1=0x80, flags2=0x80 (PTS only), hdr_len=5
    pkt[4:13] = bytes([0x00, 0x00, 0x01, 0xE0, 0x00, 0x00, 0x80, 0x80, 0x05])
    # Encode 33-bit PTS
    pkt[13] = 0x21 | (((pts_val >> 30) & 0x07) << 1)
    pkt[14] = (pts_val >> 22) & 0xFF
    pkt[15] = 0x01 | (((pts_val >> 15) & 0x7F) << 1)
    pkt[16] = (pts_val >> 7) & 0xFF
    pkt[17] = 0x01 | ((pts_val & 0x7F) << 1)
    Path(path).write_bytes(bytes(pkt))


class TestHLSAndCleanup(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_window_evicts_and_deletes_expired_segments(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            session = HLSStreamSession(
                cid=-1001,
                output_root=tmpdir,
                hls_time=2,
                list_size=3,
                delete_threshold=1,
                pace_realtime=False,
            )
            await session.start()
            staging = os.path.join(session.output_dir, "_staging")

            for i in range(6):
                src = os.path.join(staging, f"seg_{i:06d}.ts")
                _make_dummy_ts(src, pts_val=(i + 1) * 90000)
                ok = await session.publish_segment(src, duration=2.0, job_id="job1")
                self.assertTrue(ok)

            # Window holds 3 segments (3, 4, 5), grace holds 1 segment (2), 0 and 1 deleted
            self.assertEqual(len(session.window), 3)
            self.assertEqual(session.media_sequence, 3)
            self.assertFalse(os.path.exists(os.path.join(session.output_dir, "segment_000000.ts")))
            self.assertFalse(os.path.exists(os.path.join(session.output_dir, "segment_000001.ts")))
            self.assertTrue(os.path.exists(os.path.join(session.output_dir, "segment_000002.ts")))
            self.assertTrue(os.path.exists(os.path.join(session.output_dir, "segment_000005.ts")))
            self.assertTrue(os.path.isfile(session.playlist_path))
            self.assertIn("#EXT-X-MEDIA-SEQUENCE:3", session.latest_playlist)

            await session.stop()
            self.assertFalse(os.path.exists(session.output_dir))

    async def test_start_cleans_leftover_staging_and_segments(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ch_dir = os.path.join(tmpdir, "-1002")
            os.makedirs(os.path.join(ch_dir, "_staging"), exist_ok=True)
            stale_file = os.path.join(ch_dir, "_staging", "stale.ts")
            Path(stale_file).write_bytes(b"stale")

            session = HLSStreamSession(cid=-1002, output_root=tmpdir, pace_realtime=False)
            await session.start()
            self.assertFalse(os.path.exists(stale_file))
            await session.stop()
