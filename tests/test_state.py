import tempfile
import unittest
from pathlib import Path

from stackctl.state import ProcessRecord, load_state, record_key, record_process, remove_process


class StateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = Path(self.tmp.name) / "state.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_record_load_and_remove(self) -> None:
        rec = ProcessRecord(
            project="demo",
            service="api",
            pid=1234,
            create_time=999000,
            port=8000,
            started_at=100.0,
        )
        record_process(rec, self.state_file)
        loaded = load_state(self.state_file)
        key = record_key("demo", "api")
        self.assertIn(key, loaded)
        self.assertEqual(loaded[key].pid, 1234)
        self.assertEqual(loaded[key].create_time, 999000)

        # Do not remove if a newer PID replaced it.
        self.assertFalse(remove_process("demo", "api", only_if_pid=9999, path=self.state_file))
        self.assertIn(key, load_state(self.state_file))

        self.assertTrue(remove_process("demo", "api", only_if_pid=1234, path=self.state_file))
        self.assertEqual(load_state(self.state_file), {})

    def test_corrupt_state_returns_empty(self) -> None:
        self.state_file.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(load_state(self.state_file), {})


if __name__ == "__main__":
    unittest.main()
