"""Deterministic timestamps and links for a demo trace."""

from datetime import datetime, timedelta
import json


class Journal:
    def __init__(self, scenario_id, timing):
        self.trace_id = f"sj-{scenario_id}"
        # The memory library interprets date-like numeric strings as sensitive identifiers.
        self.session_id = f"demo-{scenario_id}"
        self.now = datetime.fromisoformat("2026-11-28T10:00:00+08:00")
        self.timing = timing
        self.records = []

    def clock(self):
        return self.now

    def record(self, step, outcome, summary, *, parent=None, turn=None, kind="step",
               duration=None, **fields):
        row = {
            "ts": self.now.isoformat(),
            "trace_id": self.trace_id,
            "request_id": f"{self.trace_id}-r{len(self.records) + 1:02d}",
            "parent_request_id": parent["request_id"] if parent is not None else None,
            "session_id": self.session_id,
            "step": step,
            "kind": kind,
            "outcome": outcome,
            "summary": summary,
            **fields,
        }
        if turn is not None:
            row["turn"] = turn
        self.records.append(row)
        self.now += timedelta(milliseconds=self.timing["step"] if duration is None else duration)
        return row


def jsonl(records):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records)
