"""Savings visible from a separate proxy CLI process, using only synthetic requests."""
import gc
import json
import time

import pytest

from cmi import cost_guard, proxy, service
from cmi.proxy_stats import ACTIVE, LEDGER, SessionStats, summary
from cmi.stats import StatsLedger


def ask(sessions, prompt="private question", followup=False):
    msgs = [{"role": "user", "content": prompt}]
    if followup:
        msgs += [{"role": "assistant", "content": "private answer"}, {"role": "user", "content": "continue"}]
    return proxy.compile_request(sessions, "/v1/messages", {"messages": msgs, "model": "private/path/to/model"})


def test_session_is_counted_live_then_once_on_eviction(tmp_path, capsys):
    sessions = proxy.Sessions(str(tmp_path), capacity=1)
    ask(sessions)
    ask(sessions, followup=True)  # adopts the first engine, also fires its end-of-turn hook
    ledger = tmp_path / "cmi_proxy_stats.jsonl"
    assert not (tmp_path / "cmi_stats.jsonl").exists()
    assert not ledger.exists()
    for _ in range(2):
        proxy.main(["stats", "--home", str(tmp_path)])
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 3 and all("2 requests" in line for line in lines)
        assert all("price unknown" in line for line in lines)
    ask(sessions, "a different question")
    gc.collect()
    first = ledger.read_bytes()
    row, = StatsLedger(ledger).rows()
    assert row["n"] == 2 and row["raw"] == row["out"] > 0
    sessions.close()
    sessions.close()
    gc.collect()
    assert ledger.read_bytes().startswith(first)
    assert [r["n"] for r in StatsLedger(ledger).rows()] == [2, 1]
    assert b"private" not in ledger.read_bytes() and b"question" not in ledger.read_bytes()


def test_status_reads_the_same_home_without_service_changes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(service, "status", lambda port: [f"port {port}"])
    sessions = proxy.Sessions(str(tmp_path))
    ask(sessions)
    with pytest.raises(SystemExit) as exit_info:
        proxy.main(["status", "--port", "9000", "--home", str(tmp_path)])
    assert exit_info.value.code == 0
    status, summary = capsys.readouterr().out.splitlines()
    assert status == "port 9000"
    assert "1 request" in summary and "saved" in summary
    sessions.close()


def test_local_day_rolling_week_and_all_time(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CMI_HOME", str(tmp_path))
    now = time.mktime((2026, 4, 12, 12, 0, 0, 0, 0, -1))
    monkeypatch.setattr(time, "time", lambda: now)
    proxy.main(["stats"])
    assert all("0 requests" in s for s in capsys.readouterr().out.splitlines())
    assert not list(tmp_path.iterdir())
    rows = [{"t": int(now - age), "s": str(i), "raw": 100, "out": 75, "n": n,
             "cr": 1_000_000, "cc": 500_000, "price": price}
            for i, (age, n, price) in enumerate([(12 * 3600, 1, 2), (12 * 3600 + 1, 2, None),
                                                  (7 * 86400 + 1, 4, 2)])]
    ledger = tmp_path / "cmi_proxy_stats.jsonl"
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows) + 'null\n{"t":', encoding="utf-8")
    proxy.main(["stats"])
    today, week, total = capsys.readouterr().out.splitlines()
    assert "Today" in today and "1 request" in today and "100 → 75" in today
    assert "25.0%" in today and "$2.00 → $1.00" in today
    assert "7 days" in week and "3 requests" in week and "partial" in week
    assert "All time" in total and "7 requests" in total and "$4.00 → $2.00" in total


def test_bad_input_and_unwritable_home_do_not_change_forwarding(tmp_path):
    home = tmp_path / "file"
    home.write_text("leave alone", encoding="utf-8")
    sessions = proxy.Sessions(str(home))
    body = {"messages": []}
    assert proxy.compile_request(sessions, "/v1/messages", body)[0] is body
    out, stats = ask(sessions)
    assert out["messages"][0]["content"] == "private question"
    assert not stats["changed"] and home.read_text(encoding="utf-8") == "leave alone"


def test_priced_snapshot_and_final_row_overlap(tmp_path, monkeypatch):
    monkeypatch.setattr(cost_guard, "cache_ratios", lambda *a: (1.0, 1.0, 2.0))
    sessions = proxy.Sessions(str(tmp_path))
    ask(sessions)
    path, = (tmp_path / ACTIVE).glob("*.json")
    live = path.read_bytes()
    assert json.loads(live)["price"] == 2.0
    assert b"private" not in live
    ask(sessions, followup=True)
    sessions.close()
    gc.collect()
    assert not path.exists()
    path.write_bytes(live)  # report started while the completed row was being appended
    assert all("2 requests" in line and "price unknown" not in line for line in summary(tmp_path))


def test_failed_append_keeps_the_snapshot_and_zero_requests_write_nothing(tmp_path):
    stats = SessionStats(tmp_path, price=None)
    stats.add("", "", 0, 0, 0)
    assert not list(tmp_path.iterdir())
    stats.add("", "", 12, 6, 1)
    (tmp_path / LEDGER).mkdir()
    stats.finish()
    assert all("12 → 6" in line and "50.0% saved" in line for line in summary(tmp_path))
