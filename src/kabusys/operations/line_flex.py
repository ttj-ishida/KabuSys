"""line_flex.py — 通知テキストを、銘柄コードがリンクになった LINE Flex Message に変換する。

LINE のテキストメッセージは文字列の一部をリンクにできないため、銘柄行を含む通知だけ
Flex Message（1 行 = 1 テキスト部品）にする。Flex では文字装飾用の span にアクションを
付けられないので、タップ範囲は銘柄行全体、見た目のリンク表示はコード部分だけになる。

すべて純粋関数。送信は notifier.py が行う。
"""

from __future__ import annotations

import json
import re

_YAHOO_QUOTE_URL = "https://finance.yahoo.co.jp/quote/{code}.T"
_LINK_COLOR = "#1A5FB4"
_ALT_TEXT_MAX = 400
_BUBBLE_MAX_BYTES = 30_000

# line_reports.py / manual_order_report_format.py の銘柄行（"  72030 トヨタ自動車 ..."）。
# 銘柄コードは 4 桁（130A のような英字入りを含む）か、末尾に 1 桁付いた 5 桁。
_STOCK_LINE = re.compile(r"^  (?P<code>\d[\dA-Z]\d[\dA-Z]\d?)(?P<rest>[ :].*)$")
_RULE_LINE = re.compile(r"^─+$")


def yahoo_finance_url(code: str) -> str:
    """銘柄コードの Yahoo!ファイナンス URL を返す。

    普通株の 5 桁コード（末尾 0）は 4 桁に直す。優先株など末尾が 0 以外の 5 桁はそのまま使う。
    """
    if len(code) == 5 and code.endswith("0"):
        code = code[:4]
    return _YAHOO_QUOTE_URL.format(code=code)


def _line_component(line: str) -> dict:
    if _RULE_LINE.match(line):
        return {"type": "separator", "margin": "md"}

    component: dict = {"type": "text", "text": line, "size": "sm", "wrap": True}
    m = _STOCK_LINE.match(line)
    if m:
        component["contents"] = [
            {"type": "span", "text": m["code"], "color": _LINK_COLOR, "decoration": "underline"},
            {"type": "span", "text": m["rest"]},
        ]
        component["margin"] = "md"
        component["action"] = {
            "type": "uri",
            "label": m["code"],
            "uri": yahoo_finance_url(m["code"]),
        }
    return component


def build_flex_message(message: str) -> dict | None:
    """銘柄行を含む通知テキストを Flex Message に変換する。

    Returns:
        Flex Message。銘柄行がない、またはサイズ上限を超えるときは None（テキストで送る）。
    """
    lines = [line for line in message.split("\n") if line.strip()]
    if not any(_STOCK_LINE.match(line) for line in lines):
        return None

    bubble = {
        "type": "bubble",
        "size": "giga",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "xs",
            "contents": [_line_component(line) for line in lines],
        },
    }
    if len(json.dumps(bubble).encode("utf-8")) > _BUBBLE_MAX_BYTES:
        return None
    # altText は端末のプッシュ通知とトーク一覧に表示される
    return {"type": "flex", "altText": message[:_ALT_TEXT_MAX], "contents": bubble}
