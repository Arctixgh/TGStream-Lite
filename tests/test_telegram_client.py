import time
import unittest

from tgstream_lite.config import Settings
from tgstream_lite.telegram_client import TelegramService, _ClientSlot


class TestTelegramWorkerCooldown(unittest.TestCase):
    def test_select_slot_skips_worker_in_floodwait_cooldown(self) -> None:
        svc = TelegramService(Settings(api_id=1, api_hash="h", bot_token="t"))
        now = time.monotonic()
        w0 = _ClientSlot(index=0, client=None, load=0, flood_until=now + 60.0)  # type: ignore[arg-type]
        w1 = _ClientSlot(index=1, client=None, load=2, flood_until=0.0)  # type: ignore[arg-type]
        svc._workers = [w0, w1]

        chosen = svc._select_slot()
        self.assertEqual(chosen.index, 1)

    def test_select_slot_picks_earliest_cooldown_when_all_flooded(self) -> None:
        svc = TelegramService(Settings(api_id=1, api_hash="h", bot_token="t"))
        now = time.monotonic()
        w0 = _ClientSlot(index=0, client=None, load=0, flood_until=now + 90.0)  # type: ignore[arg-type]
        w1 = _ClientSlot(index=1, client=None, load=1, flood_until=now + 10.0)  # type: ignore[arg-type]
        svc._workers = [w0, w1]

        chosen = svc._select_slot()
        self.assertEqual(chosen.index, 1)

    def test_session_workdir_memory_mode(self) -> None:
        svc_mem = TelegramService(Settings(api_id=1, api_hash="h", bot_token="t", session_dir="memory"))
        self.assertIsNone(svc_mem._session_workdir())


if __name__ == "__main__":
    unittest.main()
