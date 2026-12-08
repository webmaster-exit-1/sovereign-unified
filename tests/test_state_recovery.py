"""state.json: atomic writes, corrupt-file handling, entropy rebuilt from the ledger."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from sovereign import ledger, paths
from sovereign.entropy import absolve, get_entropy, gate_status, record_deviation
from sovereign.memory import (
    DEFAULT_STATE,
    StateCorruptError,
    append_memory,
    load_all_memory,
    load_state,
    save_state,
)


class StateTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        paths.set_data_dir(Path(self._tmp.name) / "data")

    def tearDown(self):
        self._tmp.cleanup()

    def corrupt_state(self, text: str = '{"entropy": 9.5, "goals": [') -> None:
        paths.state_file().write_text(text)


class CorruptStateTests(StateTestCase):
    def test_missing_file_still_gets_defaults(self):
        state = load_state()
        self.assertEqual(state["entropy"], 0.0)
        self.assertTrue(paths.state_file().exists())

    def test_defaults_are_not_shared_between_loads(self):
        first = load_state()
        first["metrics"]["sessions"] = 99
        paths.state_file().unlink()
        self.assertEqual(load_state()["metrics"]["sessions"], DEFAULT_STATE["metrics"]["sessions"])

    def test_corrupt_state_rebuilds_entropy_from_deviations(self):
        record_deviation("lied about a result", severity=3.0)
        record_deviation("ignored a constraint", severity=2.5)
        self.assertEqual(get_entropy(), 5.5)
        self.corrupt_state()
        self.assertEqual(get_entropy(), 5.5)  # not reset to 0
        self.assertEqual(load_state()["goals"], [])
        backups = list(paths.data_dir().glob("state.json.corrupt-*"))
        self.assertEqual(len(backups), 1)
        self.assertIn("9.5", backups[0].read_text())
        kinds = [b["payload"]["kind"] for b in ledger.recent_blocks(3)]
        self.assertIn("state_recovery", kinds)
        self.assertTrue(ledger.verify_chain()[0])

    def test_gate_survives_corruption(self):
        record_deviation("a", severity=6.0)
        self.assertEqual(gate_status(), "HARD")
        self.corrupt_state("")
        self.assertEqual(gate_status(), "HARD")

    def test_absolution_is_respected_when_rebuilding(self):
        record_deviation("a", severity=4.0)
        absolve("test")
        self.corrupt_state("not json at all")
        self.assertEqual(get_entropy(), 0.0)

    def test_non_object_json_is_treated_as_corrupt(self):
        record_deviation("a", severity=2.0)
        self.corrupt_state("[1, 2, 3]")
        self.assertEqual(get_entropy(), 2.0)

    def test_corrupt_state_without_a_ledger_raises_a_clear_error(self):
        paths.data_dir().mkdir(parents=True, exist_ok=True)
        self.corrupt_state()
        with self.assertRaises(StateCorruptError) as ctx:
            load_state()
        self.assertIn("entropy cannot be rebuilt", str(ctx.exception))
        self.assertIn("9.5", paths.state_file().read_text())  # file left untouched

    def test_corrupt_state_with_a_broken_ledger_raises(self):
        record_deviation("a", severity=2.0)
        with open(paths.chain_file(), "a", encoding="utf-8") as f:
            f.write("garbage\n")
        self.corrupt_state()
        with self.assertRaises(StateCorruptError):
            load_state()


class AtomicSaveTests(StateTestCase):
    def test_save_leaves_no_temp_files_and_valid_json(self):
        save_state({"entropy": 1.0})
        self.assertEqual(json.loads(paths.state_file().read_text()), {"entropy": 1.0})
        self.assertEqual([p.name for p in paths.data_dir().glob("*.tmp")], [])

    def test_failed_save_keeps_the_old_file(self):
        save_state({"entropy": 1.0})
        with self.assertRaises(TypeError):
            save_state({"entropy": object()})
        self.assertEqual(json.loads(paths.state_file().read_text()), {"entropy": 1.0})
        self.assertEqual([p.name for p in paths.data_dir().glob("*.tmp")], [])

    def test_readers_never_see_a_partial_file(self):
        save_state({"entropy": 0.0, "pad": "x" * 200_000})
        stop = threading.Event()
        errors: list[Exception] = []

        def writer():
            n = 0
            while not stop.is_set():
                n += 1
                save_state({"entropy": float(n % 10), "pad": "x" * 200_000})

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            for _ in range(200):
                try:
                    json.loads(paths.state_file().read_text())
                except Exception as exc:  # noqa: BLE001 - any failure is a test failure
                    errors.append(exc)
        finally:
            stop.set()
            thread.join()
        self.assertEqual(errors, [])


class MemorySealTests(StateTestCase):
    def test_memory_records_name_their_ledger_block(self):
        append_memory("user", "hello", kind="message")
        append_memory("assistant", "hi", kind="message")
        records = load_all_memory()
        blocks = {b["hash"]: b for b in ledger.recent_blocks(100)}
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertIn(record["block_hash"], blocks)
            block = blocks[record["block_hash"]]
            self.assertEqual(block["index"], record["block_index"])
            self.assertEqual(block["payload"]["content"], record["content"])
            self.assertEqual(block["payload"]["meta"]["id"], record["id"])

    def test_seal_failure_is_recorded_on_the_memory_entry(self):
        append_memory("user", "first", kind="message")
        with open(paths.chain_file(), "a", encoding="utf-8") as f:
            f.write("garbage\n")
        append_memory("user", "second", kind="message")
        record = load_all_memory()[-1]
        self.assertNotIn("block_hash", record)
        self.assertIn("block_seal_error", record)


if __name__ == "__main__":
    unittest.main()
