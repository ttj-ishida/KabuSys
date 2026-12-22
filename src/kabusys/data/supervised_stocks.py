"""東証の監理銘柄・整理銘柄の一覧を取得し、BUY 除外に使う。

JPX の「監理・整理銘柄一覧（現在の指定状況）」ページを日次で取得し、取得日ごとの
スナップショットとして supervised_stocks に保存する。

設計方針:
  - ページには現在の指定状況しか載らないため、取得日（snapshot_date）を残し、
    過去日の判定に後日の一覧を混ぜない（ルックアヘッド防止）
  - ページ構成が変わって読めなくなった場合は「0 件」とせず例外にする
    （監理銘柄が黙って BUY 候補に戻るのを防ぐ）
  - 取得に失敗した場合は、保存済みの最新の一覧を使い、警告を返す
"""

from __future__ import annotations

import logging
import re
import urllib.request
from datetime import date, datetime
from html.parser import HTMLParser
from typing import NamedTuple

import duckdb

from kabusys.data.schema import SUPERVISED_STOCKS_DDL
from kabusys.utils.http import SSRFBlockRedirectHandler

logger = logging.getLogger(__name__)

JPX_SUPERVISION_URL = "https://www.jpx.co.jp/listing/market-alerts/supervision/index.html"
MAX_RESPONSE_BYTES = 5 * 1024 * 1024

# ページの見出し（この 3 つがそろっていなければ、ページ構成が変わったとみなす）
SECTIONS = ("監理銘柄（確認中）", "監理銘柄（審査中）", "整理銘柄")

_COL_DATE = "指定年月日"
_COL_NAME = "銘柄名"
_COL_CODE = "コード"
_CODE_PATTERN = re.compile(r"[0-9][0-9A-Z]{3}[0-9]?")


class SupervisedStock(NamedTuple):
    """監理銘柄・整理銘柄の 1 件。code は DB と同じ 5 桁。"""

    code: str
    name: str
    status: str
    designated_date: date


class _SupervisionParser(HTMLParser):
    """見出しごとの表を [(見出し, セルの文字列リスト), ...] として集める。"""

    def __init__(self) -> None:
        super().__init__()
        self.sections: set[str] = set()
        self.rows: list[tuple[str, list[str]]] = []
        self._section: str | None = None
        self._heading: list[str] | None = None
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("h1", "h2", "h3", "h4"):
            self._heading = []
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("h1", "h2", "h3", "h4") and self._heading is not None:
            text = "".join(self._heading).strip()
            self._section = text if text in SECTIONS else None
            if self._section:
                self.sections.add(self._section)
            self._heading = None
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._section and self._row:
                self.rows.append((self._section, self._row))
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._heading is not None:
            self._heading.append(data)
        elif self._cell is not None:
            self._cell.append(data)


def parse_supervision_html(html: str) -> list[SupervisedStock]:
    """一覧ページの HTML を読む。想定した構成でなければ ValueError を送出する。"""
    parser = _SupervisionParser()
    parser.feed(html)
    parser.close()

    missing = [s for s in SECTIONS if s not in parser.sections]
    if missing:
        raise ValueError(f"監理・整理銘柄一覧に見出しがありません: {', '.join(missing)}")

    stocks: list[SupervisedStock] = []
    columns: dict[str, tuple[int, int, int]] = {}
    for section, cells in parser.rows:
        if _COL_CODE in cells:
            try:
                columns[section] = (
                    cells.index(_COL_DATE),
                    cells.index(_COL_NAME),
                    cells.index(_COL_CODE),
                )
            except ValueError:
                raise ValueError(f"監理・整理銘柄一覧の列名が想定と異なります: {cells}") from None
            continue
        if section not in columns:
            raise ValueError(f"監理・整理銘柄一覧の列名を読み取れません: {section}")
        i_date, i_name, i_code = columns[section]
        if len(cells) <= max(i_date, i_name, i_code):
            raise ValueError(f"監理・整理銘柄一覧の行を読み取れません: {cells}")
        code = cells[i_code]
        if not _CODE_PATTERN.fullmatch(code):
            raise ValueError(f"監理・整理銘柄一覧の銘柄コードを読み取れません: {cells}")
        stocks.append(
            SupervisedStock(
                code=code if len(code) == 5 else f"{code}0",
                name=" ".join(cells[i_name].split()),
                status=section,
                designated_date=datetime.strptime(cells[i_date], "%Y/%m/%d").date(),
            )
        )
    if not stocks:
        raise ValueError("監理・整理銘柄一覧から 1 件も読み取れませんでした")
    return stocks


def fetch_supervision_html(timeout: int = 30) -> str:
    """一覧ページの HTML を取得する。"""
    req = urllib.request.Request(
        JPX_SUPERVISION_URL,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "ja,en-US;q=0.7,en;q=0.3",
        },
    )
    opener = urllib.request.build_opener(SSRFBlockRedirectHandler)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("監理・整理銘柄一覧のレスポンスが大きすぎます")
    return raw.decode("utf-8")


def save_supervised_stocks(
    conn: duckdb.DuckDBPyConnection, snapshot_date: date, stocks: list[SupervisedStock]
) -> int:
    """snapshot_date 分を置き換えて保存する（冪等）。テーブルが無ければ作る。"""
    # 同じ銘柄が複数の表に載った場合は後の表（整理銘柄）を優先する
    unique = {s.code: s for s in stocks}
    conn.execute(SUPERVISED_STOCKS_DDL)
    conn.execute("BEGIN")
    try:
        conn.execute("DELETE FROM supervised_stocks WHERE snapshot_date = ?", [snapshot_date])
        conn.executemany(
            "INSERT INTO supervised_stocks (snapshot_date, code, name, status, designated_date)"
            " VALUES (?, ?, ?, ?, ?)",
            [(snapshot_date, s.code, s.name, s.status, s.designated_date) for s in unique.values()],
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(unique)


def load_supervised_codes(
    conn: duckdb.DuckDBPyConnection, as_of: date
) -> tuple[date | None, frozenset[str]]:
    """as_of 以前で最新の一覧を (取得日, 銘柄コード) で返す。一覧が無ければ (None, 空)。"""
    try:
        rows = conn.execute(
            """
            SELECT snapshot_date, code FROM supervised_stocks
            WHERE snapshot_date = (
                SELECT MAX(snapshot_date) FROM supervised_stocks WHERE snapshot_date <= ?
            )
            """,
            [as_of],
        ).fetchall()
    except duckdb.CatalogException:
        return None, frozenset()
    if not rows:
        return None, frozenset()
    return rows[0][0], frozenset(r[1] for r in rows)


def refresh_supervised_codes(
    conn: duckdb.DuckDBPyConnection, today: date
) -> tuple[frozenset[str], str | None]:
    """一覧を取得・保存し、(BUY から除外する銘柄コード, 警告) を返す。

    取得に失敗しても例外は送出せず、保存済みの最新の一覧と警告を返す。
    """
    try:
        stocks = parse_supervision_html(fetch_supervision_html())
        saved = save_supervised_stocks(conn, today, stocks)
        logger.info("監理・整理銘柄一覧を更新しました: %d 銘柄 (date=%s)", saved, today)
        return frozenset(s.code for s in stocks), None
    except Exception:
        logger.warning("監理・整理銘柄一覧の更新に失敗しました", exc_info=True)

    snapshot_date, codes = load_supervised_codes(conn, today)
    if snapshot_date is None:
        return codes, (
            "監理・整理銘柄一覧を取得できず、保存済みの一覧もないため、"
            "監理・整理銘柄を BUY 候補から除外していません"
        )
    return codes, (
        f"監理・整理銘柄一覧を取得できなかったため、{snapshot_date} 時点の一覧で除外しました"
    )
