"""Ledger of every stage run: product, stage, harness, model, tokens, cost, time, outcome, commit."""
import json
import threading
import uuid
from pathlib import Path

from .util import now_iso

_lock = threading.Lock()


class Ledger:
    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "ledger.jsonl"
        self.routing_path = self.dir / "routing_changes.jsonl"

    @staticmethod
    def new_id():
        return uuid.uuid4().hex[:12]

    def add(self, row):
        row = {"ts": now_iso(), **row}
        row.setdefault("id", self.new_id())
        with _lock, open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, default=str) + "\n")
        return row["id"]

    def set_commit(self, row_id, sha):
        with _lock:
            rows = self.rows()
            for r in rows:
                if r.get("id") == row_id:
                    r["commit"] = sha
            self.path.write_text("".join(json.dumps(r, default=str) + "\n" for r in rows), encoding="utf-8")

    def routing_change(self, row):
        with _lock, open(self.routing_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_iso(), **row}) + "\n")

    def rows(self):
        if not self.path.exists():
            return []
        return [json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip()]
