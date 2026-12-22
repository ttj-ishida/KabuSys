"""監理・整理銘柄の一覧の取得と BUY 除外のテスト。"""

from __future__ import annotations

from datetime import date

import duckdb
import pytest

from kabusys.data import supervised_stocks as ss
from kabusys.data.schema import init_schema
from kabusys.strategy.signal_generator import generate_signals

D = date(2026, 12, 21)

_HEADER = (
    "<tr><th>指定年月日</th><th>銘柄名</th><th>コード</th>"
    "<th>市場区分<sup>（注）</sup></th><th>詳細</th><th>備考</th></tr>"
)


def _row(day: str, name: str, code: str, note: str = "") -> str:
    # 実際のページと同じ構造（2026-12-21 時点）
    return f"""
      <tr>
        <td class="a-center w-space">{day}</td>
        <td class="a-left">{name}

</td>
        <td class="a-center">{code}</td>
        <td class="a-center">プライム</td>
        <td class="a-center"><a href="/x.pdf" rel="external"><img src="/i.png" alt="PDF"></a></td>
        <td class="a-left">{note}</td>
      </tr>"""


def _table(*rows: str) -> str:
    return f'<table class="fixedhead"><tbody>{_HEADER}{"".join(rows)}</tbody></table>'


def _page(confirming: str, reviewing: str, delisting: str) -> str:
    return f"""<html><body>
    <h1 class="headline-title"><span>監理・整理銘柄一覧</span></h1>
    <h2><span>現在の指定状況</span></h2>
    <div><h3 class="subhead-title-mu"><span>監理銘柄（確認中）</span></h3></div>{confirming}
    <div><h3 class="subhead-title"><span>監理銘柄（審査中）</span></h3></div>{reviewing}
    <div><h3 class="subhead-title"><span>整理銘柄</span></h3></div>{delisting}
    </body></html>"""


PAGE = _page(
    _table(
        _row("2026/11/20", "（株）ワコム", "6727"),
        _row(
            "2026/04/01",
            "夢みつけ隊（株）",
            "2673",
            '<div><p class="component-text">超過計画開示会社<br>（2027年3月31日）</p></div>',
        ),
    ),
    _table(_row("2026/10/01", "（株）アドバンスクリエイト", "130A")),
    _table(_row("2026/12/15", "サークレイス（株）", "5029")),
)


@pytest.fixture()
def conn():
    c = init_schema(":memory:")
    yield c
    c.close()


def test_parse_reads_all_sections_with_db_codes():
    stocks = ss.parse_supervision_html(PAGE)
    assert [(s.code, s.status) for s in stocks] == [
        ("67270", "監理銘柄（確認中）"),
        ("26730", "監理銘柄（確認中）"),
        ("130A0", "監理銘柄（審査中）"),
        ("50290", "整理銘柄"),
    ]
    assert stocks[0].name == "（株）ワコム"
    assert stocks[0].designated_date == date(2026, 11, 20)


def test_parse_accepts_section_without_rows():
    page = _page(_table(_row("2026/11/20", "ワコム", "6727")), "<p>該当なし</p>", _table())
    assert [s.code for s in ss.parse_supervision_html(page)] == ["67270"]


@pytest.mark.parametrize(
    "page",
    [
        "<html><body>メンテナンス中</body></html>",
        PAGE.replace("<span>整理銘柄</span>", "<span>上場廃止予定</span>"),
        PAGE.replace("<th>コード</th>", "<th>証券番号</th>"),
        PAGE.replace("6727", "―"),
        _page(_table(), _table(), _table()),
    ],
)
def test_parse_rejects_unexpected_page(page):
    with pytest.raises(ValueError):
        ss.parse_supervision_html(page)


def test_save_replaces_same_day_and_load_ignores_future(conn):
    stocks = ss.parse_supervision_html(PAGE)
    ss.save_supervised_stocks(conn, D, stocks)
    ss.save_supervised_stocks(conn, D, stocks[:1])
    ss.save_supervised_stocks(conn, date(2026, 12, 22), stocks)
    assert ss.load_supervised_codes(conn, D) == (D, frozenset({"67270"}))
    assert ss.load_supervised_codes(conn, date(2026, 12, 20)) == (None, frozenset())


def test_refresh_creates_table_in_existing_db(monkeypatch):
    monkeypatch.setattr(ss, "fetch_supervision_html", lambda: PAGE)
    c = duckdb.connect()
    codes, warning = ss.refresh_supervised_codes(c, D)
    assert codes == {"67270", "26730", "130A0", "50290"}
    assert warning is None
    assert ss.load_supervised_codes(c, D)[0] == D


def test_refresh_failure_falls_back_to_saved_list(conn, monkeypatch):
    def _fail() -> str:
        raise OSError("timeout")

    monkeypatch.setattr(ss, "fetch_supervision_html", _fail)
    codes, warning = ss.refresh_supervised_codes(conn, D)
    assert codes == frozenset()
    assert warning is not None and "除外していません" in warning

    ss.save_supervised_stocks(conn, date(2026, 12, 18), ss.parse_supervision_html(PAGE))
    codes, warning = ss.refresh_supervised_codes(conn, D)
    assert "67270" in codes
    assert warning is not None and "2026-12-18" in warning


def test_generate_signals_excludes_only_given_codes_from_buy(conn):
    conn.executemany(
        "INSERT INTO features (date, code, momentum_20, momentum_60, ma200_dev)"
        " VALUES (?, ?, 3.0, 3.0, 3.0)",
        [(D, "67270"), (D, "72030")],
    )

    def _buys() -> list[str]:
        rows = conn.execute("SELECT code FROM signals WHERE side = 'buy' ORDER BY code").fetchall()
        return [r[0] for r in rows]

    generate_signals(conn, D, threshold=0.5)
    assert _buys() == ["67270", "72030"]
    generate_signals(conn, D, threshold=0.5, buy_excluded_codes=frozenset({"67270"}))
    assert _buys() == ["72030"]


def test_generate_signals_still_sells_excluded_holding(conn):
    conn.execute(
        "INSERT INTO positions (date, code, position_size, avg_price) VALUES (?, '67270', 100, 1000)",
        [D],
    )
    conn.execute(
        "INSERT INTO prices_daily (date, code, open, high, low, close, volume)"
        " VALUES (?, '67270', 800, 800, 800, 800, 1000)",
        [D],
    )
    generate_signals(conn, D, buy_excluded_codes=frozenset({"67270"}))
    assert conn.execute("SELECT code, side FROM signals").fetchall() == [("67270", "sell")]
