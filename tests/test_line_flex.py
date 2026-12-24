"""tests/test_line_flex.py — 銘柄コードのリンク化（Flex Message 変換）のテスト"""

from __future__ import annotations

import pytest

from kabusys.operations.line_flex import build_flex_message, yahoo_finance_url
from kabusys.operations.line_reports import (
    format_evening_message,
    format_position_reconciliation_message,
    format_signal_queue_message,
    format_weekly_message,
)


def _links(message: str) -> list[str]:
    flex = build_flex_message(message)
    assert flex is not None
    return [
        c["action"]["uri"].rsplit("/", 1)[1]
        for c in flex["contents"]["body"]["contents"]
        if "action" in c
    ]


@pytest.mark.parametrize(
    ("code", "expected"),
    [("7203", "7203"), ("72030", "7203"), ("130A", "130A"), ("130A0", "130A"), ("25935", "25935")],
)
def test_yahoo_finance_url(code, expected):
    assert yahoo_finance_url(code) == f"https://finance.yahoo.co.jp/quote/{expected}.T"


def test_evening_message_links_buy_and_sell():
    msg = format_evening_message(
        inserted=0,
        report_date="2026-12-24",
        buy_signals=[{"code": "72030", "name": "トヨタ", "size": 100}],
        sell_signals=[{"code": "130A0", "name": "ベリタス", "qty": 200}],
    )
    assert _links(msg) == ["7203.T", "130A.T"]
    flex = build_flex_message(msg)
    assert flex["altText"] == msg
    components = flex["contents"]["body"]["contents"]
    assert {"type": "separator", "margin": "md"} in components
    row = next(c for c in components if "action" in c)
    assert [s["text"] for s in row["contents"]] == ["72030", " トヨタ  100株"]


def test_other_reports_are_linked():
    queue = format_signal_queue_message(
        status="READY",
        buy_count=1,
        sell_count=0,
        signals=[{"code": "67580", "side": "buy", "target_size": 100}],
        report_date="2026-12-24",
    )
    assert _links(queue) == ["6758.T"]
    recon = format_position_reconciliation_message(
        status="DISCREPANCY",
        total_count=1,
        mismatch_count=1,
        positions=[{"code": "83060", "status": "MISMATCH", "broker_qty": 1, "local_qty": 2}],
        report_date="2026-12-24",
    )
    assert _links(recon) == ["8306.T"]


def test_skip_reason_line_is_linked():
    assert _links("BUY 見送り 1件:\n  45020 武田薬品: 決算が近い") == ["4502.T"]


def test_message_without_stock_line_stays_text():
    assert (
        build_flex_message(
            format_weekly_message(summary={}, from_date="2026-12-21", to_date="2026-12-25")
        )
        is None
    )


def test_oversized_message_stays_text():
    assert build_flex_message("\n".join(["  72030 トヨタ自動車"] * 200)) is None


def test_alt_text_is_limited():
    flex = build_flex_message("  72030 トヨタ\n" + "あ" * 1000)
    assert len(flex["altText"]) == 400
