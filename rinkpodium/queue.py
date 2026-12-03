"""Durable filesystem queue used between the timing side and the podium.

The queue is intentionally file-based: the timing process can publish a
calibration update or medal request and return immediately even when the
independent podium receiver is not running.  Messages are atomically renamed
through ``pending -> processing -> done/dead``.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any


class FileQueue:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.pending = self.root / "pending"
        self.processing = self.root / "processing"
        self.done = self.root / "done"
        self.dead = self.root / "dead"
        for directory in (self.pending, self.processing, self.done, self.dead):
            directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, path)
        except BaseException:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
            raise

    def publish(self, message: dict[str, Any], message_id: str | None = None) -> str:
        message_id = message_id or str(message.get("id") or f"MSG-{uuid.uuid4().hex}")
        message = dict(message)
        message["id"] = message_id
        self._atomic_write_json(self.pending / f"{message_id}.json", message)
        return message_id

    def claim(self) -> dict[str, Any] | None:
        for path in sorted(self.pending.glob("*.json")):
            processing_path = self.processing / path.name
            try:
                os.rename(path, processing_path)
            except FileNotFoundError:
                continue
            try:
                with processing_path.open("r", encoding="utf-8") as handle:
                    return json.load(handle)
            except (json.JSONDecodeError, OSError):
                dead_path = self.dead / path.name
                try:
                    os.replace(processing_path, dead_path)
                except OSError:
                    pass
                continue
        return None

    def _move(self, message_id: str, destination: Path) -> None:
        source = self.processing / f"{message_id}.json"
        destination.mkdir(parents=True, exist_ok=True)
        target = destination / f"{message_id}.json"
        try:
            os.replace(source, target)
        except FileNotFoundError:
            # A duplicate consumer/cleanup may already have moved it.
            pass

    def complete(self, message_id: str) -> None:
        self._move(message_id, self.done)

    def fail(self, message_id: str) -> None:
        self._move(message_id, self.dead)

    def recover_processing(self) -> int:
        """Return messages left in ``processing`` by a crashed consumer to pending."""
        recovered = 0
        for path in list(self.processing.glob("*.json")):
            target = self.pending / path.name
            try:
                os.replace(path, target)
                recovered += 1
            except OSError:
                continue
        return recovered

    def pending_count(self) -> int:
        return len(list(self.pending.glob("*.json")))

    def list_pending_ids(self) -> list[str]:
        return sorted(path.stem for path in self.pending.glob("*.json"))
