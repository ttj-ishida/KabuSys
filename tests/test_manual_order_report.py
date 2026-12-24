"""手動注文候補レポート（#412）のテスト。"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import duckdb
import pytest

from kabusys.data.schema import init_schema
from kabusys.operations.manual_order_report import collect_manual_order_report
from kabusys.operations.manual_order_report_format import (
    format_cli_summary,
    format_json,
    format_line_message,
    format_markdown,
    save_manual_order_report,
)
from kabusys.operations.manual_trades import ManualTradeInput, add_manual_trade

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

D_SIG = date(2026, 10, 13)  # 火曜
D_NEXT = date(2026, 10, 14)  # 水曜
GAPS = (0.05, -0.03)
NOW = datetime(2026, 10, 13, 21, 10)


def _seed(conn: duckdb.DuckDBPyConnection, sig_date: date = D_SIG) -> None:
    conn.execute(
        "INSERT INTO stocks (code, name) VALUES "
        "('72030','トヨタ自動車'),('67580','ソニーG'),('83060','三菱UFJ'),('40630','信越化学')"
    )
    conn.execute(
        "INSERT INTO signal_queue (signal_id, date, code, side, size, order_type, price, status) "
        "VALUES ('q1', ?, '72030', 'buy', 100, 'market', 3000, 'pending'),"
        "       ('q2', ?, '67580', 'buy', 200, 'market', NULL, 'pending'),"
        "       ('q3', ?, '9984', 'buy', 100, 'market', 9000, 'filled'),"
        "       ('q4', DATE '2026-10-01', '1301', 'buy', 100, 'market', 500, 'pending')",
        [sig_date, sig_date, sig_date],
    )
    conn.execute(
        "INSERT INTO signals (date, code, side, score, signal_rank) VALUES "
        "(?, '72030', 'buy', 0.8, 1), (?, '67580', 'buy', 0.7, 2),"
        "(?, '83060', 'sell', NULL, NULL), (?, '40630', 'sell', NULL, NULL)",
        [sig_date] * 4,
    )
    for d, code, close in [
        (date(2026, 10, 1), "67580", 2400),
        (sig_date, "67580", 2500),
        (sig_date, "83060", 1100),
    ]:
        conn.execute(
            "INSERT INTO prices_daily (date, code, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?, 1000)",
            [d, code, close, close, close, close],
        )
    conn.execute(
        "INSERT INTO positions (date, code, position_size, avg_price) VALUES "
        "(?, '72030', 100, 2900), (?, '40630', 400, 5000)",
        [sig_date, sig_date],
    )
    conn.execute(
        "INSERT INTO manual_action_queue (action_id, date, code, action, qty, reason) "
        "VALUES ('a1', ?, '83060', 'sell_candidate', 300, 'stop_loss')",
        [sig_date],
    )
    add_manual_trade(conn, ManualTradeInput(date(2026, 10, 1), "67580", "buy", 50, 2400))
    add_manual_trade(conn, ManualTradeInput(date(2026, 10, 1), "83060", "buy", 300, 1000))
    # 登録時刻を現実的な値に固定（シグナル生成 21:00 より前）
    conn.execute(
        "UPDATE manual_trades SET created_at = CAST(trade_date AS TIMESTAMP) + INTERVAL 9 HOUR"
    )
    conn.execute("UPDATE signal_queue SET created_at = CAST(date AS TIMESTAMP) + INTERVAL 21 HOUR")


@pytest.fixture()
def conn():
    c = init_schema(":memory:")
    _seed(c)
    _seed_supervised(c)
    yield c
    c.close()


def _seed_supervised(conn, snapshot_date: date = D_SIG, code: str = "99990") -> None:
    conn.execute(
        "INSERT INTO supervised_stocks (snapshot_date, code, name, status, designated_date)"
        " VALUES (?, ?, 'テスト', '整理銘柄', ?)",
        [snapshot_date, code, snapshot_date],
    )


def _monitoring_db(tmp_path: Path, since: str | None = None) -> Path:
    db = tmp_path / "monitoring.db"
    sc = sqlite3.connect(db)
    sc.execute("CREATE TABLE dashboard (id INTEGER PRIMARY KEY, dd_stop_blocked_since TEXT)")
    sc.execute("INSERT INTO dashboard VALUES (1, ?)", [since])
    sc.commit()
    sc.close()
    return db


_NO_JOB_RUNS = Path("__no_such_job_runs__")


def _write_batch(base: Path, run_date: date, status: str = "success") -> None:
    d = base / run_date.isoformat()
    d.mkdir(parents=True, exist_ok=True)
    for name in ("strategy_signal_job", "portfolio_construction_job"):
        (d / f"{name}.json").write_text(
            json.dumps({"job_name": name, "status": status}), encoding="utf-8"
        )


def _collect(c, phase="evening", report_date=D_SIG, **kw):
    params = dict(
        phase=phase,
        report_date=report_date,
        manual_trading_enabled=True,
        initial_cash=1_000_000,
        portfolio_value=10_000_000,
        gap_thresholds=GAPS,
        now=NOW,
        max_position_pct=0.10,
    )
    params.setdefault("job_runs_dir", _NO_JOB_RUNS)
    params.update(kw)
    return collect_manual_order_report(c, **params)


# --- 監理・整理銘柄 ---


def test_supervised_list_up_to_date_has_no_warning(conn):
    assert not [w for w in _collect(conn).warnings if "監理" in w]


def test_supervised_list_missing_or_stale_is_warned(conn):
    conn.execute("UPDATE supervised_stocks SET snapshot_date = DATE '2026-10-09'")
    assert any("2026-10-09 時点" in w for w in _collect(conn).warnings)
    conn.execute("DROP TABLE supervised_stocks")
    assert any("一覧が未取得" in w for w in _collect(conn).warnings)


def test_supervised_buy_candidate_is_warned(conn):
    _seed_supervised(conn, code="72030")
    assert any("含まれています: 72030" in w for w in _collect(conn).warnings)


# --- evening ---


def test_evening_buy_candidates(conn):
    # 未来日の終値（参照してはいけない）
    conn.execute(
        "INSERT INTO prices_daily (date, code, open, high, low, close, volume) "
        "VALUES (DATE '2026-10-20', '67580', 9999, 9999, 9999, 9999, 1000)"
    )
    r = _collect(conn)
    assert r.signal_date == D_SIG
    codes = [b.code for b in r.buy_candidates]
    assert codes == ["72030", "67580"]  # 順位順・filled/他日付は除外
    toyota, sony = r.buy_candidates
    assert toyota.name == "トヨタ自動車"
    assert toyota.size == 100
    assert toyota.ref_price == 3000
    assert toyota.amount == 300_000
    assert toyota.score == pytest.approx(0.8)
    assert toyota.rank == 1
    assert toyota.held_qty == 100  # 自動保有
    assert toyota.add_on is True
    assert toyota.buy_max_price == 3150  # 3150 以下なら買付可（+5% 超で見送り）
    assert toyota.buy_min_price == 2911  # 2910 以下は見送り → 2911 以上で買付可
    # 参考価格なし → signal_date 以前の最新終値（未来日 9999 は使わない）
    assert sony.ref_price == 2500
    assert sony.amount == 500_000
    assert sony.held_qty == 50  # 手動保有
    assert sony.add_on is True
    assert r.skipped_buys == []


def test_evening_sell_candidates(conn):
    r = _collect(conn)
    sells = {s.code: s for s in r.sell_candidates}
    assert set(sells) == {"83060", "40630"}
    assert sells["83060"].manual is True
    assert sells["83060"].manual_qty == 300
    assert sells["83060"].reason == "stop_loss"
    assert sells["83060"].name == "三菱UFJ"
    assert sells["40630"].manual is False
    assert sells["40630"].auto_qty == 400
    assert sells["40630"].reason is None


def test_evening_limits_and_utilization(conn):
    r = _collect(conn)
    # 現金 = 1,000,000 - 50*2400 - 300*1000 = 580,000
    assert r.available_cash == pytest.approx(580_000)
    # 時価 = 50*2500 + 300*1100 = 455,000
    assert r.portfolio_value == pytest.approx(1_035_000)
    assert r.max_position_amount == pytest.approx(103_500)
    assert r.total_buy_amount == pytest.approx(800_000)
    assert r.utilization == pytest.approx(800_000 / 1_035_000)


def test_non_manual_uses_settings_portfolio_value(conn):
    r = _collect(conn, manual_trading_enabled=False)
    assert r.portfolio_value == 10_000_000
    assert r.available_cash is None
    assert r.max_position_amount == pytest.approx(1_000_000)


def test_evening_stale_signal_skips_buys(conn):
    # M7: 夜に当日のシグナルがない → BUY は見送り
    r = _collect(conn, report_date=D_NEXT, now=datetime(2026, 10, 14, 21, 10))
    assert r.signal_date == D_SIG
    assert any("2026-10-13" in w for w in r.warnings)
    assert r.buy_candidates == []
    assert [b.code for b in r.skipped_buys] == ["72030", "67580"]
    assert r.status == "BUY_SKIPPED"
    assert len(r.sell_candidates) == 2


# --- I1: シグナル生成後の保有変化 ---


def test_manual_trade_after_signal_date_skips_that_buy(conn):
    add_manual_trade(conn, ManualTradeInput(D_NEXT, "72030", "buy", 100, 3010))
    r = _collect(conn, phase="morning", report_date=D_NEXT, sqlite_path=None)
    assert [b.code for b in r.buy_candidates] == ["67580"]
    assert [b.code for b in r.skipped_buys] == ["72030"]
    assert r.skipped_buys[0].skip_reason == (
        "シグナル生成後に保有が変わりました。株数を再確認してください"
    )
    md = format_markdown(r)
    assert "シグナル生成後に保有が変わりました" in md
    assert "シグナル生成後に保有が変わりました" in format_line_message(r)


def test_manual_trade_registered_after_signal_created_skips_buy(conn):
    # 約定日はシグナル日と同じだが、登録がシグナル生成（21:00）より後
    add_manual_trade(conn, ManualTradeInput(D_SIG, "67580", "buy", 10, 2500))
    conn.execute(
        "UPDATE manual_trades SET created_at = TIMESTAMP '2026-10-13 21:30:00' "
        "WHERE code = '67580' AND trade_date = DATE '2026-10-13'"
    )
    r = _collect(conn)
    assert [b.code for b in r.buy_candidates] == ["72030"]
    assert [b.code for b in r.skipped_buys] == ["67580"]


def test_add_on_uses_holdings_as_of_signal_date(conn):
    # 10/13 21:00 生成のシグナル。10/14 に手動で 6758 を 30 株買い増し → 見送り。
    # 保有表示はシグナル時点（50 株）
    add_manual_trade(conn, ManualTradeInput(D_NEXT, "67580", "buy", 30, 2500))
    r = _collect(conn, phase="morning", report_date=D_NEXT)
    sony = r.skipped_buys[0]
    assert sony.code == "67580"
    assert sony.held_qty == 50
    assert "保有 50 株 → 目標 250 株（差分 200 株を買う）" in format_markdown(r)


# --- M1: 見送り価格の丸め ---


def test_gap_bounds_rounded_to_yen(conn):
    conn.execute("UPDATE signal_queue SET price = 2345 WHERE signal_id = 'q1'")
    r = _collect(conn)
    toyota = r.buy_candidates[0]
    assert toyota.buy_max_price == 2462  # 2345*1.05=2462.25 → 2462 以下なら買付可
    assert toyota.buy_min_price == 2275  # 2345*0.97=2274.65 → 2275 以上なら買付可
    md = format_markdown(r)
    assert "2,462" in md and "2,275" in md
    assert "この価格以下なら買付可" in md and "この価格以上なら買付可" in md


# --- M2: 休場日 ---


def test_morning_on_holiday_skips_buys(conn, tmp_path):
    r = _collect(
        conn,
        phase="morning",
        report_date=date(2026, 10, 17),  # 土曜（カレンダーなし → 曜日判定）
        now=datetime(2026, 10, 17, 8, 5),
        stop_flag_path=tmp_path / "x",
    )
    assert any("本日は休場日です" in w for w in r.warnings)
    assert r.buy_candidates == []
    assert len(r.skipped_buys) == 2
    assert any("休場日" in x for x in r.buy_skip_reasons)


# --- M3: BUY 0 件でも停止条件を警告 ---


def test_stop_flag_warns_even_without_buys(conn, tmp_path):
    conn.execute("DELETE FROM signal_queue")
    flag = tmp_path / "stop.flag"
    flag.write_text("x")
    r = _collect(conn, phase="morning", report_date=D_NEXT, stop_flag_path=flag)
    assert any("停止フラグ" in w for w in r.warnings)
    assert r.status != "OK"
    assert "停止フラグ" in format_line_message(r)


def test_dd_stop_warns_even_without_buys(conn, tmp_path):
    conn.execute("DELETE FROM signal_queue")
    db = _monitoring_db(tmp_path, "2026-10-10")
    r = _collect(conn, phase="morning", report_date=D_NEXT, sqlite_path=db)
    assert any("DD 停止" in w for w in r.warnings)
    assert "DD 停止" in format_line_message(r)


# --- M4: signals に BUY があるのに signal_queue が空 ---


def test_warns_when_buy_signals_but_no_queue(conn):
    conn.execute("DELETE FROM signal_queue WHERE date = DATE '2026-10-13'")
    r = _collect(conn)
    assert r.signal_date == D_SIG
    assert any("portfolio_construction" in w for w in r.warnings)


# --- M5: 手動保有は MANUAL_TRADING_ENABLED のときだけ ---


def test_manual_holdings_ignored_when_disabled(conn):
    r = _collect(conn, manual_trading_enabled=False)
    sony = next(b for b in r.buy_candidates if b.code == "67580")
    assert sony.held_qty == 0
    assert sony.add_on is False
    toyota = next(b for b in r.buy_candidates if b.code == "72030")
    assert toyota.held_qty == 100  # 自動保有はそのまま


# --- M6: 過去日付の再生成 ---


def test_past_report_date_warns(conn):
    r = _collect(conn, now=datetime(2026, 10, 20, 9, 0))
    assert any("過去日" in w for w in r.warnings)
    assert "実行時点" in format_markdown(
        _collect(conn, phase="morning", report_date=D_NEXT, now=datetime(2026, 10, 20, 9, 0))
    )


def test_script_date_help_mentions_current_state():
    import run_manual_order_report as mod

    help_text = mod._build_parser().format_help()
    assert "実行時点" in help_text


# --- morning ---


def test_morning_picks_previous_trading_day(conn, tmp_path):
    r = _collect(conn, phase="morning", report_date=D_NEXT, stop_flag_path=tmp_path / "x.flag")
    assert r.signal_date == D_SIG
    assert [b.code for b in r.buy_candidates] == ["72030", "67580"]
    assert r.skipped_buys == []
    assert r.stop_flag is False
    assert r.data_freshness_ok is True


def test_morning_stale_signal_skips_all_buys(conn, tmp_path):
    # 10/15 の前営業日は 10/14。最新シグナルは 10/13 → 夜間バッチ欠落の疑い
    r2 = _collect(
        conn, phase="morning", report_date=date(2026, 10, 15), stop_flag_path=tmp_path / "x"
    )
    assert r2.signal_date == D_SIG
    assert r2.buy_candidates == []
    assert [b.code for b in r2.skipped_buys] == ["72030", "67580"]
    assert any("シグナル" in reason for reason in r2.buy_skip_reasons)
    assert any("古い" in w for w in r2.warnings)
    assert r2.status == "BUY_SKIPPED"
    # SELL は常に表示
    assert {s.code for s in r2.sell_candidates} == {"83060", "40630"}


def test_morning_stop_flag_skips_all_buys(conn, tmp_path):
    flag = tmp_path / "stop_requested.flag"
    flag.write_text("stop")
    r = _collect(conn, phase="morning", report_date=D_NEXT, stop_flag_path=flag)
    assert r.stop_flag is True
    assert r.buy_candidates == []
    assert len(r.skipped_buys) == 2
    assert any("停止フラグ" in reason for reason in r.buy_skip_reasons)
    assert r.status == "BUY_SKIPPED"
    assert len(r.sell_candidates) == 2


def test_morning_dd_stop_skips_buys(conn, tmp_path):
    db = _monitoring_db(tmp_path, "2026-10-10")
    r = _collect(conn, phase="morning", report_date=D_NEXT, sqlite_path=db)
    assert r.dd_stop is True
    assert r.buy_candidates == []
    assert any("DD" in reason for reason in r.buy_skip_reasons)


def test_morning_dd_unknown_when_sqlite_missing(conn, tmp_path):
    r = _collect(conn, phase="morning", report_date=D_NEXT, sqlite_path=tmp_path / "none.db")
    assert r.dd_stop is None
    assert len(r.buy_candidates) == 2  # 不明は警告のみ
    assert any("DD" in w for w in r.warnings)
    assert r.status == "WARN"


# --- テーブル欠落 ---


def test_missing_tables_read_only_file_db(tmp_path):
    path = tmp_path / "empty.duckdb"
    duckdb.connect(str(path)).close()
    ro = duckdb.connect(str(path), read_only=True)
    try:
        r = collect_manual_order_report(
            ro,
            phase="morning",
            report_date=D_NEXT,
            manual_trading_enabled=True,
            initial_cash=1_000_000,
            portfolio_value=10_000_000,
            gap_thresholds=GAPS,
            stop_flag_path=tmp_path / "x.flag",
            sqlite_path=tmp_path / "none.db",
            job_runs_dir=tmp_path / "job_runs",  # 実リポジトリの artifacts を読まない
        )
    finally:
        ro.close()
    assert r.signal_date is None
    assert r.buy_candidates == [] and r.sell_candidates == []
    assert any("signal_queue" in w for w in r.warnings)
    md = format_markdown(r)
    assert "候補なし" in md


def test_partial_tables_read_only(tmp_path):
    path = tmp_path / "partial.duckdb"
    c = duckdb.connect(str(path))
    c.execute(
        "CREATE TABLE signal_queue (signal_id VARCHAR, date DATE, code VARCHAR, side VARCHAR,"
        " size BIGINT, order_type VARCHAR, price DECIMAL(18,4), status VARCHAR,"
        " created_at TIMESTAMP)"
    )
    c.execute(
        "INSERT INTO signal_queue VALUES ('q', ?, '72030', 'buy', 100, 'market', 3000, 'pending', NULL)",
        [D_SIG],
    )
    c.close()
    ro = duckdb.connect(str(path), read_only=True)
    try:
        r = _collect(ro)
    finally:
        ro.close()
    assert [b.code for b in r.buy_candidates] == ["72030"]
    assert r.buy_candidates[0].name == "72030"  # stocks なし → コード
    assert r.buy_candidates[0].held_qty == 0
    assert any("signals" in w for w in r.warnings)


# --- フォーマット ---


def test_markdown_evening(conn):
    md = format_markdown(_collect(conn))
    assert "前日夜" in md
    assert "トヨタ自動車" in md
    assert "保有 100 株 → 目標 200 株（差分 100 株を買う）" in md
    assert "損切り" in md and "[手動保有]" in md
    assert "+5% 超" in md and "−3% 以下" in md
    assert "103,500" in md  # 1 銘柄上限


def test_markdown_morning_sections(conn, tmp_path):
    flag = tmp_path / "stop.flag"
    flag.write_text("x")
    md = format_markdown(_collect(conn, phase="morning", report_date=D_NEXT, stop_flag_path=flag))
    assert "当日朝" in md
    assert "今日注文すべき候補" in md
    assert "見送り候補" in md
    assert "停止フラグ" in md


def test_json_roundtrip(conn):
    data = json.loads(format_json(_collect(conn)))
    assert data["phase"] == "evening"
    assert data["report_date"] == "2026-10-13"
    assert data["signal_date"] == "2026-10-13"
    assert data["buy_candidates"][0]["code"] == "72030"
    assert data["sell_candidates"][0]["code"] in {"83060", "40630"}


def test_line_message_morning(conn, tmp_path):
    r = _collect(
        conn,
        phase="morning",
        report_date=D_NEXT,
        stop_flag_path=tmp_path / "x",
        sqlite_path=_monitoring_db(tmp_path),
    )
    assert r.dd_stop is False
    msg = format_line_message(r)
    assert "2026-10-14" in msg
    assert "ステータス: OK" in msg
    assert "BUY 2件" in msg
    assert "72030 トヨタ自動車  100株  300,000円 [買い増し]" in msg
    assert "SELL 2件" in msg
    assert "83060 三菱UFJ  300株 (損切り) [手動保有]" in msg
    assert "40630 信越化学  400株" in msg


def test_line_message_buy_skipped(conn, tmp_path):
    flag = tmp_path / "stop.flag"
    flag.write_text("x")
    msg = format_line_message(
        _collect(conn, phase="morning", report_date=D_NEXT, stop_flag_path=flag)
    )
    assert "ステータス: BUY 見送り" in msg
    assert "停止フラグ" in msg


def test_line_message_top10(conn, tmp_path):
    r = _collect(conn, phase="morning", report_date=D_NEXT, stop_flag_path=tmp_path / "x")
    r.buy_candidates = r.buy_candidates * 7  # 14 件
    msg = format_line_message(r)
    assert "BUY 14件" in msg
    assert "他 4 件" in msg


def test_cli_summary(conn):
    s = format_cli_summary(_collect(conn))
    assert "evening" in s or "前日夜" in s
    assert "BUY 2" in s


def test_save_paths(conn, tmp_path):
    r = _collect(conn)
    run_dir = save_manual_order_report(r, output_dir=tmp_path)
    assert run_dir == tmp_path / "2026-10-13"
    assert (run_dir / "evening.md").exists()
    assert (run_dir / "evening.json").exists()


def test_save_default_dir(conn, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run_dir = save_manual_order_report(_collect(conn))
    assert run_dir == Path("artifacts") / "manual_orders" / "2026-10-13"


# --- 共通ラベル ---


def test_sell_reason_labels_public():
    from kabusys.operations.line_reports import SELL_REASON_LABELS

    assert SELL_REASON_LABELS["stop_loss"] == "損切り"


# --- スケジューラ ---


def test_scheduler_has_manual_order_report_jobs():
    import run_scheduler

    jobs = {j.name: j for j in run_scheduler._build_job_schedule()}
    ev = jobs["manual_order_report_evening"]
    assert (ev.script, ev.args, ev.trigger_hour, ev.trigger_minute, ev.needs_exclusive_db) == (
        "run_manual_order_report.py",
        ["--phase", "evening"],
        21,
        10,
        True,
    )
    mo = jobs["manual_order_report_morning"]
    assert (mo.script, mo.args, mo.trigger_hour, mo.trigger_minute, mo.needs_exclusive_db) == (
        "run_manual_order_report.py",
        ["--phase", "morning"],
        8,
        5,
        False,
    )


def test_task_scheduler_ps1_registers_jobs():
    ps1 = (Path(__file__).resolve().parents[1] / "scripts" / "setup_task_scheduler.ps1").read_text(
        encoding="utf-8"
    )
    assert "--phase evening" in ps1 and '"21:10"' in ps1
    assert "--phase morning" in ps1 and '"08:05"' in ps1


# --- スクリプト ---


def _run_script(phase: str, report, tmp_path):
    import run_manual_order_report as mod

    notifier = MagicMock()
    with (
        patch.object(mod, "Settings") as ms,
        patch.object(mod, "duckdb") as mdb,
        patch.object(mod, "collect_manual_order_report", return_value=report) as mc,
        patch.object(mod, "save_manual_order_report", return_value=tmp_path) as msave,
        patch.object(mod, "build_notifier", return_value=notifier),
        patch.object(mod, "register_process", return_value=None),
        patch.object(mod, "log_run_start"),
        patch.object(mod, "log_run_end"),
    ):
        ms.return_value.duckdb_path = tmp_path / "x.duckdb"
        ms.return_value.sqlite_path = tmp_path / "m.db"
        mod.main(["--phase", phase, "--date", "2026-10-14"])
    return mdb, mc, msave, notifier


def test_script_morning_sends_line(conn, tmp_path):
    report = _collect(conn, phase="morning", report_date=D_NEXT, stop_flag_path=tmp_path / "x")
    mdb, mc, msave, notifier = _run_script("morning", report, tmp_path)
    mdb.connect.assert_called_once()
    assert mdb.connect.call_args.kwargs.get("read_only") is True
    assert mc.call_args.kwargs["phase"] == "morning"
    assert mc.call_args.kwargs["report_date"] == D_NEXT
    msave.assert_called_once()
    notifier.send.assert_called_once()


def test_script_evening_no_line(conn, tmp_path):
    report = _collect(conn)
    _, _, msave, notifier = _run_script("evening", report, tmp_path)
    msave.assert_called_once()
    notifier.send.assert_not_called()


def test_script_exits_1_on_error(tmp_path):
    import run_manual_order_report as mod

    with (
        patch.object(mod, "Settings"),
        patch.object(mod, "duckdb"),
        patch.object(mod, "collect_manual_order_report", side_effect=RuntimeError("boom")),
        patch.object(mod, "register_process", return_value=None),
        patch.object(mod, "log_run_start"),
        patch.object(mod, "log_run_end"),
    ):
        with pytest.raises(SystemExit) as exc:
            mod.main(["--phase", "evening"])
    assert exc.value.code == 1


def test_script_line_failure_ignored(conn, tmp_path):
    import run_manual_order_report as mod

    report = _collect(conn, phase="morning", report_date=D_NEXT, stop_flag_path=tmp_path / "x")
    with (
        patch.object(mod, "Settings"),
        patch.object(mod, "duckdb"),
        patch.object(mod, "collect_manual_order_report", return_value=report),
        patch.object(mod, "save_manual_order_report", return_value=tmp_path),
        patch.object(mod, "build_notifier", side_effect=RuntimeError("line down")),
        patch.object(mod, "register_process", return_value=None),
        patch.object(mod, "log_run_start"),
        patch.object(mod, "log_run_end"),
    ):
        mod.main(["--phase", "morning"])  # 例外・SystemExit なし


def test_task_scheduler_ps1_registers_performance_record():
    ps1 = (Path(__file__).resolve().parents[1] / "scripts" / "setup_task_scheduler.ps1").read_text(
        encoding="utf-8"
    )
    assert "run_performance_record.py" in ps1 and '"18:00"' in ps1


# --- #421: シグナル 0 件の正常日 ---

D_ZERO_MORNING = date(2026, 10, 15)  # 前営業日 10/14 のバッチは成功・シグナル 0 件
D_ZERO_EVE = date(2026, 10, 14)


def test_morning_zero_signal_day_batch_succeeded(conn, tmp_path):
    jr = tmp_path / "job_runs"
    _write_batch(jr, date(2026, 10, 14))
    r = _collect(
        conn,
        phase="morning",
        report_date=D_ZERO_MORNING,
        stop_flag_path=tmp_path / "x",
        job_runs_dir=jr,
        sqlite_path=_monitoring_db(tmp_path),
        now=datetime(2026, 10, 15, 8, 5),
    )
    assert r.signal_date == date(2026, 10, 14)
    assert r.buy_candidates == [] and r.skipped_buys == [] and r.sell_candidates == []
    assert r.buy_skip_reasons == []
    assert not any("古い" in w for w in r.warnings)
    assert r.status == "OK"
    assert any("シグナルは 0 件" in n for n in r.notes)
    assert "シグナルは 0 件" in format_markdown(r)
    assert "シグナルは 0 件" in format_line_message(r)
    assert "シグナルは 0 件" in format_cli_summary(r)


@pytest.mark.parametrize("batch_ok", [True, False])
def test_morning_no_signals_at_all(conn, tmp_path, batch_ok):
    """シグナルが 1 件も存在しない（signal_date None）場合も、前営業日のバッチ成否で判定する。"""
    jr = tmp_path / "job_runs"
    if batch_ok:
        _write_batch(jr, date(2020, 1, 6))
    r = _collect(
        conn,
        phase="morning",
        report_date=date(2020, 1, 7),  # fixture のシグナルより前の日付（シグナルなし）
        stop_flag_path=tmp_path / "x",
        job_runs_dir=jr,
        sqlite_path=_monitoring_db(tmp_path),
        now=datetime(2020, 1, 7, 8, 5),
    )
    if batch_ok:
        assert r.signal_date == date(2020, 1, 6)
        assert any("シグナルは 0 件" in n for n in r.notes)
        assert not any("シグナルがありません" in w for w in r.warnings)
    else:
        assert r.signal_date is None
        assert any("シグナルがありません" in w for w in r.warnings)
        assert r.notes == []


def test_morning_zero_signal_day_still_honours_stop_flag(conn, tmp_path):
    jr = tmp_path / "job_runs"
    _write_batch(jr, date(2026, 10, 14), status="warning")
    flag = tmp_path / "stop.flag"
    flag.write_text("x")
    r = _collect(
        conn,
        phase="morning",
        report_date=D_ZERO_MORNING,
        stop_flag_path=flag,
        job_runs_dir=jr,
        now=datetime(2026, 10, 15, 8, 5),
    )
    assert r.status == "BUY_SKIPPED"
    assert not any("古い" in x for x in r.buy_skip_reasons)
    assert r.skipped_buys == []


@pytest.mark.parametrize("variant", ["missing", "failed"])
def test_morning_stale_kept_when_batch_not_succeeded(conn, tmp_path, variant):
    jr = tmp_path / "job_runs"
    if variant == "failed":
        _write_batch(jr, date(2026, 10, 14), status="failed")
    r = _collect(
        conn,
        phase="morning",
        report_date=D_ZERO_MORNING,
        stop_flag_path=tmp_path / "x",
        job_runs_dir=jr,
    )
    assert r.signal_date == D_SIG
    assert [b.code for b in r.skipped_buys] == ["72030", "67580"]
    assert any("古い" in w for w in r.warnings)
    assert r.status == "BUY_SKIPPED"
    assert r.notes == []


def test_evening_zero_signal_day_batch_succeeded(conn, tmp_path):
    jr = tmp_path / "job_runs"
    _write_batch(jr, D_ZERO_EVE)
    r = _collect(conn, report_date=D_ZERO_EVE, job_runs_dir=jr, now=datetime(2026, 10, 14, 21, 10))
    assert r.signal_date == D_ZERO_EVE
    assert r.buy_candidates == [] and r.skipped_buys == [] and r.sell_candidates == []
    assert r.buy_skip_reasons == []
    assert not any("古い" in w for w in r.warnings)
    assert r.status == "OK"
    assert any("シグナルは 0 件" in n for n in r.notes)


@pytest.mark.parametrize("batch_ok", [True, False])
def test_evening_no_signals_at_all(conn, tmp_path, batch_ok):
    """夜でもシグナルが 1 件も無い（signal_date None）場合、当日バッチの成否で判定する。"""
    jr = tmp_path / "job_runs"
    d = date(2020, 1, 7)  # fixture のシグナルより前の日付（シグナルなし）
    if batch_ok:
        _write_batch(jr, d)
    r = _collect(conn, report_date=d, job_runs_dir=jr, now=datetime(2020, 1, 7, 21, 10))
    if batch_ok:
        assert r.signal_date == d
        assert any("シグナルは 0 件" in n for n in r.notes)
        assert not any("シグナルがありません" in w for w in r.warnings)
    else:
        assert r.signal_date is None
        assert any("シグナルがありません" in w for w in r.warnings)
        assert r.notes == []


def test_evening_stale_kept_when_batch_missing(conn, tmp_path):
    r = _collect(
        conn,
        report_date=D_ZERO_EVE,
        job_runs_dir=tmp_path / "job_runs",
        now=datetime(2026, 10, 14, 21, 10),
    )
    assert r.status == "BUY_SKIPPED"
    assert [b.code for b in r.skipped_buys] == ["72030", "67580"]


# --- #437: 株数 0 になった BUY シグナルの表示・1 銘柄上限は設定ファイルから ---


def _add_unsized_signal(conn) -> None:
    conn.execute("INSERT INTO stocks (code, name) VALUES ('4502', '武田薬品')")
    conn.execute(
        "INSERT INTO signals (date, code, side, score, signal_rank) VALUES (?, '4502', 'buy', 0.6, 3)",
        [D_SIG],
    )
    conn.execute(
        "INSERT INTO prices_daily (date, code, open, high, low, close, volume) "
        "VALUES (?, '4502', 4400, 4400, 4400, 4400, 1000)",
        [D_SIG],
    )


def test_unsized_buy_signals_listed(conn):
    _add_unsized_signal(conn)
    r = _collect(conn)
    assert [b.code for b in r.buy_candidates] == ["72030", "67580"]
    assert [b.code for b in r.unsized_buys] == ["4502"]
    u = r.unsized_buys[0]
    assert u.size == 0 and u.ref_price == 4400 and u.rank == 3 and u.amount is None
    assert u.skip_reason and "株数 0" in u.skip_reason
    # 見送り（skipped_buys）やステータスには影響しない
    assert r.skipped_buys == []
    assert r.status == "OK"
    md = format_markdown(r)
    assert "## 株数 0 の BUY シグナル（1 件）" in md
    assert "武田薬品" in md
    assert "株数 0 で見送り 1件:\n  4502 武田薬品" in format_line_message(r)
    assert "株数 0 1 件" in format_cli_summary(r)


def test_unsized_buys_cleared_on_zero_signal_day(conn, tmp_path):
    _add_unsized_signal(conn)
    _write_batch(tmp_path, D_NEXT)
    r = _collect(conn, report_date=D_NEXT, job_runs_dir=tmp_path)
    assert r.unsized_buys == []


def test_no_missing_queue_warning_when_all_buys_unsized(conn):
    conn.execute("DELETE FROM signal_queue WHERE date = DATE '2026-10-13'")
    conn.execute(
        "INSERT INTO portfolio_targets (date, code, target_weight, target_size) VALUES "
        "(?, '72030', 0.5, 0), (?, '67580', 0.5, 0)",
        [D_SIG, D_SIG],
    )
    r = _collect(conn)
    assert not any("portfolio_construction" in w for w in r.warnings)
    assert [b.code for b in r.unsized_buys] == ["72030", "67580"]


def test_max_position_pct_defaults_to_strategy_config(conn):
    with patch(
        "kabusys.operations.manual_order_report.load_portfolio_config",
        return_value={"max_position_pct": 0.34},
    ):
        r = _collect(conn, max_position_pct=None)
    assert r.max_position_pct == 0.34
    assert r.max_position_amount == pytest.approx(1_035_000 * 0.34)
