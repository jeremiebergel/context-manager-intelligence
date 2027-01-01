"""Standalone proxy savings. Clients give us neither a session id nor an end-of-session event."""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Optional

from .stats import StatsLedger

LEDGER = "cmi_proxy_stats.jsonl"
ACTIVE = "cmi_proxy_active"


class SessionStats(StatsLedger):
    """Combine engine flushes until the last user of an evicted engine lets go of it."""

    def __init__(self, home: Path, price: Optional[float]):
        super().__init__(home / LEDGER)
        # Neither the key derived from the prompt nor a client-supplied model (possibly
        # a local path) belongs on disk. The model is fixed for the life of an engine.
        self.key = uuid.uuid4().hex
        self.live = home / ACTIVE / (self.key + ".json")
        self.row = dict(s=self.key, price=price, n=0, raw=0, out=0, cr=0.0, cc=0.0)

    def add(self, session_id, model, raw, compiled, requests, recalls=0, lexical=0, provider="",
            cost_raw=0.0, cost_cmi=0.0):
        if requests <= 0:
            return
        self.row["t"] = int(time.time())
        self.row["n"] += requests
        self.row["raw"] += raw
        self.row["out"] += compiled
        self.row["cr"] += cost_raw
        self.row["cc"] += cost_cmi
        # A concurrent CLI must see a complete previous or current snapshot. A failed
        # write must never get in the way of forwarding the compiled request.
        pending = None
        try:
            self.live.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.live.parent, delete=False) as tmp:
                pending = Path(tmp.name)
                tmp.write(json.dumps(self.row).encode())
            os.replace(pending, self.live)
        except OSError:
            if pending:
                try:
                    pending.unlink(missing_ok=True)
                except OSError:
                    pass

    def finish(self):
        if self.row["n"] and self.append(self.row):
            try:
                self.live.unlink(missing_ok=True)
            except OSError:
                pass


def _rows(home: Path):
    # Read snapshots first. If a session ends mid-read it may also appear in the
    # ledger, whose final totals take precedence. Interrupted sessions stay visible.
    live = {}
    for path in (home / ACTIVE).glob("*.json"):
        try:
            row = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(row, dict) and row.get("s") == path.stem:
            live[path.stem] = row
    for row in StatsLedger(home / LEDGER).rows():
        if isinstance(row, dict) and isinstance(row.get("s"), str):
            live.pop(row["s"], None)
            yield row
    yield from live.values()


@dataclass
class _Window:
    label: str
    requests: int = 0
    raw: int = 0
    out: int = 0
    priced: int = 0
    cost_raw: float = 0
    cost_out: float = 0

    def add(self, row):
        self.requests += row["n"]
        self.raw += row["raw"]
        self.out += row["out"]
        if all(isinstance(row.get(k), (int, float)) and math.isfinite(row[k]) and row[k] >= 0
               for k in ("price", "cr", "cc")):
            self.priced += row["n"]
            self.cost_raw += row["cr"] * row["price"] / 1e6
            self.cost_out += row["cc"] * row["price"] / 1e6

    def line(self):
        saved = 100 * (self.raw - self.out) / self.raw if self.raw else 0
        cost = "price unknown"
        if self.priced:
            cost = f"${self.cost_raw:,.2f} → ${self.cost_out:,.2f}"
            if self.priced < self.requests:
                cost += " (partial)"
        unit = "request" if self.requests == 1 else "requests"
        return (f"{self.label}: {self.requests:,} {unit}, {self.raw:,} → {self.out:,} tokens, "
                f"{saved:.1f}% saved, modelled input cost: {cost}")


def summary(home: Path, *, brief: bool = False) -> list[str]:
    now = time.time()
    local_day = date.fromtimestamp(now)
    today, week, total = _Window("Today"), _Window("Last 7 days"), _Window("All time")
    for row in _rows(home):
        if not all(isinstance(row.get(k), int) and row[k] >= 0 for k in ("t", "n", "raw", "out")):
            continue
        if not row["n"] or row["t"] > now:
            continue
        if date.fromtimestamp(row["t"]) == local_day:
            today.add(row)
        if not brief:
            if row["t"] >= now - 7 * 86400:
                week.add(row)
            total.add(row)
    return [today.line()] if brief else [today.line(), week.line(), total.line()]
