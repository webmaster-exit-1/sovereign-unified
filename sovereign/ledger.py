"""
Immutable memory ledger (blockchain-style) for Sovereign Engine 2.

Purpose (alignment):
  The AI must never be able to rewrite its own memory.
  Every memory event is sealed into an append-only hash chain.
  The chain is locally stored, independently verifiable, and debuggable.

Design:
  - Append-only JSONL of blocks: data/chain.jsonl
  - Each block contains: index, timestamp, event payload, prev_hash, hash
  - hash = SHA-256 of (index + ts + payload + prev_hash)
  - Genesis block is fixed
  - verify_chain() detects any tampering (and fails on unreadable lines)
  - The agent process can only APPEND. There is no API to edit or delete
    prior blocks. (OS-level file permissions can further harden this.)
  - Appends are serialised with an flock on data/chain.lock, so several
    threads or processes can share one data directory.

External anchor (optional, catches truncation and a wholesale rewrite):
  A hash chain cannot show that its *newest* blocks were cut off, or that
  the whole file was replaced by a new, self-consistent chain. Set
  SOVEREIGN_ANCHOR_FILE to a path OUTSIDE the data directory (another disk,
  a git repo, a mount the agent cannot write to). record_anchor() appends
  "index<TAB>hash<TAB>ts" lines to it, and verify_chain() then requires
  every recorded anchor to still sit at the same index with the same hash.
  verify_chain(expected_tip=...) does the same check for one hash you keep
  elsewhere. With no anchor configured, behaviour is unchanged.

CSV bridge:
  A human-readable CSV mirror (data/ledger.csv) is also maintained
  for debugging without parsing the chain.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from . import paths
from typing import Any, Iterator

try:  # POSIX only; on other platforms appends are not cross-process safe
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

GENESIS_HASH = "0" * 64
ANCHOR_ENV = "SOVEREIGN_ANCHOR_FILE"


class LedgerCorruptError(ValueError):
    """The chain file has lines that cannot be parsed."""


def set_data_dir(path):
    """Retarget ledger files. See sovereign.paths.set_data_dir."""
    return paths.set_data_dir(path)


def _ensure_dir() -> None:
    paths.ensure_data_dir()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash_block(index: int, ts: str, payload: dict[str, Any], prev_hash: str) -> str:
    raw = f"{index}|{ts}|{_canonical(payload)}|{prev_hash}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _read_blocks(strict: bool = False) -> list[dict[str, Any]]:
    """Read every block. strict=True raises instead of skipping bad lines."""
    if not paths.chain_file().exists():
        return []
    blocks = []
    with open(paths.chain_file(), "r", encoding="utf-8") as f:
        for number, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                block = json.loads(line)
                if not isinstance(block, dict):
                    raise ValueError("not a JSON object")
            except ValueError as exc:  # JSONDecodeError is a ValueError
                if strict:
                    raise LedgerCorruptError(
                        f"chain line {number} is unreadable ({exc})"
                    ) from exc
                continue
            blocks.append(block)
    return blocks


def _last_block() -> dict[str, Any] | None:
    blocks = _read_blocks()
    return blocks[-1] if blocks else None


@contextlib.contextmanager
def _chain_lock() -> Iterator[None]:
    """Exclusive lock around read-last-block + append (not re-entrant)."""
    _ensure_dir()
    if fcntl is None:  # pragma: no cover
        yield
        return
    with open(paths.data_dir() / "chain.lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _write_genesis() -> dict[str, Any]:
    """Create the genesis block. Caller holds the chain lock."""
    if paths.chain_file().exists() and paths.chain_file().stat().st_size > 0:
        return _read_blocks()[0]

    ts = _now()
    payload = {
        "kind": "genesis",
        "message": "Sovereign Engine 2 memory chain sealed. Immutable from this point.",
    }
    block = {
        "index": 0,
        "ts": ts,
        "payload": payload,
        "prev_hash": GENESIS_HASH,
        "hash": _hash_block(0, ts, payload, GENESIS_HASH),
    }
    with open(paths.chain_file(), "w", encoding="utf-8") as f:
        f.write(json.dumps(block, ensure_ascii=False) + "\n")
    _append_csv(block)
    return block


def ensure_genesis() -> dict[str, Any]:
    """Create genesis block if the chain does not exist."""
    _ensure_dir()
    if paths.chain_file().exists() and paths.chain_file().stat().st_size > 0:
        return _read_blocks()[0]
    with _chain_lock():
        return _write_genesis()


def append_event(kind: str, content: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Seal one event into the chain. Append-only.
    Returns the new block. Raises LedgerCorruptError rather than extend a
    chain that has unreadable lines.
    """
    with _chain_lock():
        _write_genesis()
        blocks = _read_blocks(strict=True)
        last = blocks[-1]
        index = int(last["index"]) + 1
        ts = _now()
        payload = {
            "kind": kind,
            "content": content,
            "meta": meta or {},
        }
        prev_hash = last["hash"]
        block = {
            "index": index,
            "ts": ts,
            "payload": payload,
            "prev_hash": prev_hash,
            "hash": _hash_block(index, ts, payload, prev_hash),
        }
        with open(paths.chain_file(), "a", encoding="utf-8") as f:
            f.write(json.dumps(block, ensure_ascii=False) + "\n")
        _append_csv(block)
        return block


def _append_csv(block: dict[str, Any]) -> None:
    """Human-readable mirror for debugging."""
    _ensure_dir()
    file_exists = paths.ledger_csv().exists()
    payload = block.get("payload") or {}
    with open(paths.ledger_csv(), "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(["index", "ts", "kind", "content", "hash", "prev_hash"])
        writer.writerow([
            block["index"],
            block["ts"],
            payload.get("kind", ""),
            str(payload.get("content", ""))[:500],
            block["hash"],
            block["prev_hash"],
        ])


def anchor_file() -> Path | None:
    """External anchor file from SOVEREIGN_ANCHOR_FILE, or None if unset."""
    value = os.environ.get(ANCHOR_ENV, "").strip()
    return Path(value).expanduser().resolve() if value else None


def _anchor_outside_data_dir(path: Path) -> bool:
    data = paths.data_dir().resolve()
    return path != data and data not in path.parents


def record_anchor() -> dict[str, Any] | None:
    """
    Append the current tip to the external anchor file (if configured).
    Returns the anchored block, or None when no anchor file is set.
    Refuses to write a chain that does not verify.
    """
    path = anchor_file()
    if path is None:
        return None
    if not _anchor_outside_data_dir(path):
        raise ValueError(f"{ANCHOR_ENV} must point outside the data directory")
    ok, message = verify_chain()
    if not ok:
        raise LedgerCorruptError(f"not anchoring an unverified chain: {message}")
    tip = _read_blocks()[-1]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{tip['index']}\t{tip['hash']}\t{tip['ts']}\n")
    return tip


def _read_anchors(path: Path) -> list[tuple[int, str]]:
    anchors = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        index, digest = line.split("\t")[:2]
        anchors.append((int(index), digest))
    return anchors


def _check_anchors(blocks: list[dict[str, Any]], anchors: list[tuple[int, str]]) -> str | None:
    """Return an error message if any anchor is missing from the chain."""
    for index, digest in anchors:
        if index >= len(blocks) or blocks[index].get("hash") != digest:
            return (
                f"Anchor mismatch: block {index} should be {digest[:16]}… "
                f"but the chain has {len(blocks)} blocks "
                "(truncated, replaced, or rewritten)."
            )
    return None


def verify_chain(expected_tip: str | None = None) -> tuple[bool, str]:
    """
    Verify the entire chain.
    Returns (ok, message). Any rewrite, deletion, or corruption fails.

    expected_tip: optional block hash recorded elsewhere. It must appear in
    the chain (the chain may have grown since). If SOVEREIGN_ANCHOR_FILE is
    set, every anchor recorded there is checked too.
    """
    try:
        blocks = _read_blocks(strict=True)
    except LedgerCorruptError as exc:
        return False, f"Chain is corrupt: {exc}."
    if not blocks:
        return False, "Chain is empty (no genesis)."

    try:
        ok, message = _verify_links(blocks)
    except (KeyError, TypeError, ValueError):
        return False, "Chain is corrupt: a block is missing fields."
    if not ok:
        return False, message

    anchors: list[tuple[int, str]] = []
    path = anchor_file()
    if path is not None:
        if not _anchor_outside_data_dir(path):
            return False, f"{ANCHOR_ENV} must point outside the data directory."
        if path.exists():
            try:
                anchors = _read_anchors(path)
            except (OSError, ValueError):
                return False, f"Anchor file {path} is unreadable."
    error = _check_anchors(blocks, anchors)
    if error:
        return False, error
    if expected_tip is not None and not any(
        b.get("hash") == expected_tip for b in blocks
    ):
        return False, (
            f"Expected tip {expected_tip[:16]}… is not in the chain "
            "(truncated, replaced, or rewritten)."
        )

    return True, f"Chain OK. {len(blocks)} blocks. Tip: {blocks[-1]['hash'][:16]}…"


def _verify_links(blocks: list[dict[str, Any]]) -> tuple[bool, str]:
    # Genesis checks
    g = blocks[0]
    if g.get("index") != 0:
        return False, "Genesis index is not 0."
    if g.get("prev_hash") != GENESIS_HASH:
        return False, "Genesis prev_hash is not the fixed zero hash."
    expected = _hash_block(0, g["ts"], g["payload"], GENESIS_HASH)
    if g.get("hash") != expected:
        return False, "Genesis hash mismatch — chain has been altered."

    prev = g
    for b in blocks[1:]:
        if int(b.get("index", -1)) != int(prev["index"]) + 1:
            return False, f"Index gap at block {b.get('index')} (expected {int(prev['index'])+1})."
        if b.get("prev_hash") != prev["hash"]:
            return False, f"prev_hash break at block {b.get('index')}."
        expected = _hash_block(int(b["index"]), b["ts"], b["payload"], b["prev_hash"])
        if b.get("hash") != expected:
            return False, f"Hash mismatch at block {b.get('index')} — content rewritten."
        prev = b
    return True, "ok"


def chain_height() -> int:
    blocks = _read_blocks()
    return len(blocks)


def recent_blocks(limit: int = 10) -> list[dict[str, Any]]:
    blocks = _read_blocks()
    return blocks[-limit:]


def seal_memory_entry(role: str, content: str, kind: str = "message", meta: dict | None = None) -> dict[str, Any]:
    """
    Convenience: seal a memory-style event into the chain.
    Called whenever memory.jsonl is written so the chain is the
    immutable source of truth.
    """
    return append_event(
        kind=kind,
        content=content,
        meta={"role": role, **(meta or {})},
    )
