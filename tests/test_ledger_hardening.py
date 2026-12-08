"""Ledger: unreadable lines, truncation / forged-genesis anchors, concurrent writes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from sovereign import ledger, paths
from sovereign.ledger import (
    ANCHOR_ENV,
    GENESIS_HASH,
    LedgerCorruptError,
    append_event,
    ensure_genesis,
    record_anchor,
    verify_chain,
)


REPO_ROOT = Path(__file__).resolve().parent.parent
_WORKER = (
    "import sys\n"
    "from sovereign import paths\n"
    "from sovereign.ledger import append_event\n"
    "paths.set_data_dir(sys.argv[1])\n"
    "for i in range(int(sys.argv[3])):\n"
    "    append_event('test', f'{sys.argv[2]}-{i}')\n"
)


def _run_workers(data_dir: Path, workers: int, count: int) -> list[int]:
    """Start writers as separate interpreters (no fork inside a threaded test run)."""
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    procs = [
        subprocess.Popen([sys.executable, "-c", _WORKER, str(data_dir), str(n), str(count)], env=env)
        for n in range(workers)
    ]
    return [p.wait(timeout=60) for p in procs]


class LedgerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        paths.set_data_dir(self.root / "data")
        self.anchor = self.root / "outside" / "anchor.log"
        env = mock.patch.dict(os.environ, {ANCHOR_ENV: str(self.anchor)})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def fill(self, count: int = 5) -> None:
        ensure_genesis()
        for i in range(count):
            append_event("test", f"event-{i}")

    def rewrite_lines(self, edit) -> None:
        lines = paths.chain_file().read_text().splitlines()
        paths.chain_file().write_text("\n".join(edit(lines)) + "\n")


class UnreadableLineTests(LedgerTestCase):
    def test_garbled_line_fails_verification_instead_of_being_skipped(self):
        self.fill()
        self.rewrite_lines(lambda lines: lines[:2] + [lines[2][:30]] + lines[3:])
        ok, message = verify_chain()
        self.assertFalse(ok)
        self.assertIn("unreadable", message)

    def test_garbled_last_line_is_not_hidden(self):
        self.fill()
        with open(paths.chain_file(), "a", encoding="utf-8") as f:
            f.write('{"index": 99, "ts"\n')
        self.assertFalse(verify_chain()[0])

    def test_append_refuses_to_extend_a_corrupt_chain(self):
        self.fill()
        with open(paths.chain_file(), "a", encoding="utf-8") as f:
            f.write("not json\n")
        with self.assertRaises(LedgerCorruptError):
            append_event("test", "after damage")

    def test_block_missing_fields_fails_cleanly(self):
        self.fill(2)
        self.rewrite_lines(lambda lines: lines[:1] + ['{"index": 1}'])
        self.assertFalse(verify_chain()[0])


class AnchorTests(LedgerTestCase):
    def test_clean_chain_verifies_with_and_without_anchor(self):
        self.fill()
        self.assertTrue(verify_chain()[0])  # anchor file does not exist yet
        record_anchor()
        self.assertTrue(verify_chain()[0])
        append_event("test", "grown after anchor")  # growth is fine
        self.assertTrue(verify_chain()[0])

    def test_tail_truncation_is_detected_with_anchor(self):
        self.fill()
        record_anchor()
        self.rewrite_lines(lambda lines: lines[:-2])
        ok, message = verify_chain()
        self.assertFalse(ok)
        self.assertIn("Anchor mismatch", message)

    def test_truncation_to_genesis_is_detected_with_anchor(self):
        self.fill()
        record_anchor()
        self.rewrite_lines(lambda lines: lines[:1])
        self.assertFalse(verify_chain()[0])

    def test_forged_genesis_is_detected_with_anchor(self):
        self.fill()
        record_anchor()
        ts = "2020-01-01T00:00:00+00:00"
        payload = {"kind": "genesis", "message": "forged"}
        forged = {
            "index": 0,
            "ts": ts,
            "payload": payload,
            "prev_hash": GENESIS_HASH,
            "hash": ledger._hash_block(0, ts, payload, GENESIS_HASH),
        }
        paths.chain_file().write_text(json.dumps(forged) + "\n")
        self.assertTrue(ledger._verify_links(ledger._read_blocks())[0])  # self-consistent
        self.assertFalse(verify_chain()[0])

    def test_without_anchor_truncation_is_still_invisible(self):
        """Documented limit: no anchor, no truncation detection."""
        with mock.patch.dict(os.environ):
            os.environ.pop(ANCHOR_ENV)
            self.fill()
            self.rewrite_lines(lambda lines: lines[:-2])
            self.assertTrue(verify_chain()[0])

    def test_expected_tip_argument(self):
        self.fill()
        tip = ledger._read_blocks()[-1]["hash"]
        self.assertTrue(verify_chain(expected_tip=tip)[0])
        self.rewrite_lines(lambda lines: lines[:-1])
        self.assertFalse(verify_chain(expected_tip=tip)[0])
        self.assertFalse(verify_chain(expected_tip="f" * 64)[0])

    def test_anchor_inside_data_dir_is_rejected(self):
        self.fill()
        inside = paths.data_dir() / "anchor.log"
        with mock.patch.dict(os.environ, {ANCHOR_ENV: str(inside)}):
            self.assertFalse(verify_chain()[0])
            with self.assertRaises(ValueError):
                record_anchor()

    def test_record_anchor_is_a_noop_when_unset(self):
        self.fill(1)
        with mock.patch.dict(os.environ):
            os.environ.pop(ANCHOR_ENV)
            self.assertIsNone(record_anchor())

    def test_record_anchor_refuses_a_broken_chain(self):
        self.fill()
        self.rewrite_lines(lambda lines: lines[:2] + ["junk"] + lines[3:])
        with self.assertRaises(LedgerCorruptError):
            record_anchor()


class ConcurrentWriteTests(LedgerTestCase):
    def test_threads_keep_the_chain_intact(self):
        ensure_genesis()
        threads = [
            threading.Thread(target=lambda n=n: [append_event("t", f"{n}-{i}") for i in range(30)])
            for n in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok, message = verify_chain()
        self.assertTrue(ok, message)
        self.assertEqual(ledger.chain_height(), 1 + 4 * 30)

    def test_processes_keep_the_chain_intact(self):
        self.assertEqual(_run_workers(paths.data_dir(), 4, 30), [0, 0, 0, 0])
        ok, message = verify_chain()
        self.assertTrue(ok, message)
        self.assertEqual(ledger.chain_height(), 1 + 4 * 30)

    def test_first_writers_create_one_genesis(self):
        self.assertEqual(_run_workers(paths.data_dir(), 6, 1), [0] * 6)
        blocks = ledger._read_blocks(strict=True)
        self.assertEqual(sum(1 for b in blocks if b["index"] == 0), 1)
        self.assertTrue(verify_chain()[0])


if __name__ == "__main__":
    unittest.main()
