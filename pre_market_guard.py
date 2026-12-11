#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤前熔斷推播（pre_market_guard.py）

獨立腳本，與選股主程式完全解耦。
每個交易日早上抓取：
  1. 台指期夜盤近月（TAIFEX MIS API，主指標）
  2. 台積電 ADR（TSM，yfinance）
  3. 費城半導體指數（^SOX，yfinance）
依門檻判定 🟢 放行 / 🔴 熔斷 / ⚠️ 異常，並一律透過 LINE 推播（杜絕靜默故障）。

用法：
  python pre_market_guard.py                    # 真實抓取 + 發送 LINE
  python pre_market_guard.py --dry-run          # 真實抓取，只印訊息不發送
  python pre_market_guard.py --dry-run --mock-red   # 注入紅燈模擬數據測試排版
"""

import argparse
import os
import re
import sys
import time
from datetime import datetime

import pytz
import requests

# ====================== 可調整參數 ======================
TXF_NIGHT_LIMIT = -1.5   # 台指期夜盤跌幅門檻（%）
TSM_ADR_LIMIT = -2.5     # 台積電 ADR 跌幅門檻（%）
SOX_LIMIT = -2.5         # 費城半導體跌幅門檻（%）

HTTP_TIMEOUT = 10        # 外部 API 逾時秒數
TZ = pytz.timezone("Asia/Taipei")

TAIFEX_URL = "https://mis.taifex.com.tw/futures/api/getQuoteList"

LINE_TOKEN = os.environ.get("LINE_TOKEN", "").strip()
LINE_USER_ID = os.environ.get("LINE_USER_ID", "").strip()


# ====================== 共用工具 ======================
def _ok(pct, date, close=None):
    return {"ok": True, "pct": pct, "date": date, "close": close, "err": ""}


def _fail(err):
    return {"ok": False, "pct": None, "date": None, "close": None, "err": err}


def _to_float(v):
    """把 '23,150'、'-1.85%'、'--' 之類的欄位安全轉成 float，失敗回傳 None"""
    if v is None:
        return None
    s = str(v).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "--", "null", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _fmt_yyyymmdd(s):
    """'20261211' → '12/11'；其他格式原樣回傳或 None"""
    s = str(s or "").strip()
    if re.fullmatch(r"\d{8}", s):
        return f"{s[4:6]}/{s[6:8]}"
    return s or None


# ====================== 1. 台指期夜盤（TAIFEX） ======================
_MONTH_CODES = "ABCDEFGHIJKL"  # A=1月 ... L=12月


def _expiry_key(symbol, now):
    """TXFL6 → (2026, 12)；無法解析回傳 None（價差、選擇權等一律排除）"""
    m = re.match(r"^TXF([A-L])(\d)", symbol)
    if not m:
        return None
    month = _MONTH_CODES.index(m.group(1)) + 1
    year = now.year - now.year % 10 + int(m.group(2))
    if year < now.year - 1:  # 跨十年（例如 2029 年看到 TXFA0 → 2030）
        year += 10
    return (year, month)


def fetch_txf_night():
    """抓期交所盤後（夜盤）台指期近月報價；任何錯誤都回傳 _fail，不拋例外"""
    payload = {
        "MarketType": "1",   # 1 = 盤後交易時段（夜盤），0 = 一般交易時段
        "SymbolType": "F",
        "KindID": "1",
        "CID": "TXF",
        "ExpireMonth": "",
        "RowSize": "全部",
        "PageNo": "",
        "SortColumn": "",
        "AscDesc": "A",
    }
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "Origin": "https://mis.taifex.com.tw",
        "Referer": "https://mis.taifex.com.tw/futures/AfterHoursSession/EquityIndices/FuturesDomestic/",
    }
    try:
        r = requests.post(TAIFEX_URL, json=payload, headers=headers, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        data = r.json()

        quotes = (data.get("RtData") or {}).get("QuoteList") or []
        if not quotes:
            return _fail(f"API 無報價資料 (RtCode={data.get('RtCode')}, RtMsg={data.get('RtMsg')})")

        now = datetime.now(TZ)
        candidates = []
        for q in quotes:
            sym = str(q.get("SymbolID", "")).strip()
            if "/" in sym:          # 排除價差商品
                continue
            key = _expiry_key(sym, now)
            if key is None:
                continue
            last = _to_float(q.get("CLastPrice"))
            ref = _to_float(q.get("CRefPrice"))   # 夜盤參考價 = 前一日盤結算/收盤
            if not last or not ref:
                continue
            candidates.append((key, sym, q, last, ref))

        if not candidates:
            return _fail("無有效近月成交價（可能休市或欄位變更）")

        candidates.sort(key=lambda x: x[0])        # 到期月最近者 = 近月
        _, sym, q, last, ref = candidates[0]
        pct = (last - ref) / ref * 100
        date = _fmt_yyyymmdd(q.get("CDate")) or now.strftime("%m/%d")
        print(f"  [TXF] {sym} 收 {last:,.0f} / 參考 {ref:,.0f} → {pct:+.2f}% ({date})")
        return _ok(round(pct, 2), date, close=last)

    except requests.Timeout:
        return _fail(f"連線逾時（>{HTTP_TIMEOUT}s）")
    except Exception as e:  # noqa: BLE001 — 任何異常都降級，不讓程式崩潰
        return _fail(f"{type(e).__name__}: {e}")


# ====================== 2 & 3. 美股（yfinance） ======================
def fetch_yf_change(ticker):
    """抓最近 5 個交易日日 K，取最後 2 筆收盤計算單日漲跌幅"""
    try:
        import yfinance as yf  # 延遲匯入：mock 測試時不需要 yfinance

        df = yf.Ticker(ticker).history(period="5d", interval="1d", auto_adjust=False)
        if df is None or df.empty or "Close" not in df:
            return _fail("yfinance 無資料")
        closes = df["Close"].dropna()
        if len(closes) < 2:
            return _fail(f"收盤資料不足 2 筆（僅 {len(closes)} 筆）")
        prev, last = float(closes.iloc[-2]), float(closes.iloc[-1])
        if prev == 0:
            return _fail("前收為 0，無法計算")
        pct = (last - prev) / prev * 100
        date = closes.index[-1].strftime("%m/%d")
        print(f"  [{ticker}] {prev:,.2f} → {last:,.2f} → {pct:+.2f}% ({date})")
        return _ok(round(pct, 2), date, close=last)
    except Exception as e:  # noqa: BLE001
        return _fail(f"{type(e).__name__}: {e}")


# ====================== 判定 ======================
def judge(txf, tsm, sox):
    """回傳 (status, reasons)；status ∈ {'ERROR','RED','GREEN'}"""
    if not (txf["ok"] or tsm["ok"] or sox["ok"]):
        return "ERROR", []

    reasons = []
    for name, res, limit in (
        ("台指期夜盤", txf, TXF_NIGHT_LIMIT),
        ("台積電 ADR", tsm, TSM_ADR_LIMIT),
        ("費城半導體", sox, SOX_LIMIT),
    ):
        if res["ok"] and res["pct"] <= limit:
            reasons.append(f"{name} {res['pct']:+.2f}%")

    return ("RED" if reasons else "GREEN"), reasons


# ====================== 訊息組裝 ======================
def _line_txf(res):
    if not res["ok"]:
        return "• 台指期夜盤：取得失敗／無資料"
    return f"• 台指期夜盤：{res['pct']:+.2f}% (收 {res['close']:,.0f})"


def _line_us(label, res):
    if not res["ok"]:
        return f"• {label}：取得失敗／無資料"
    return f"• {label}：{res['pct']:+.2f}% ({res['date']})"


def build_message(status, reasons, txf, tsm, sox, today):
    if status == "ERROR":
        return "\n".join([
            f"⚠️【{today} 盤前系統異常｜請人工確認】",
            "所有盤前指標（夜盤 / TSM / SOX）皆抓取失敗。",
            f"👉 動作：07:30 掛單前請手動查看台指期夜盤，確認跌幅未達 {TXF_NIGHT_LIMIT}% 再行掛單。",
        ])

    if status == "RED":
        lines = [
            f"🔴【{today} 盤前熔斷｜今日禁止掛新買單！】",
            f"⚠️ 觸發原因：{' / '.join(reasons)}",
        ]
    else:
        lines = [f"🟢【{today} 盤前放行｜07:30 可掛新買單】"]

    lines += [
        _line_txf(txf),
        _line_us("台積電 ADR", tsm),
        _line_us("費城半導體", sox),
    ]

    if not txf["ok"]:
        lines.append("⚠️ 提醒：台指期夜盤抓取失敗，本次僅依美股判定，掛單前請人工瞥一眼夜盤。")

    if status == "RED":
        lines.append("👉 動作：全面停止掛新買單！僅維持昨晚已掛妥之庫存賣出智慧單。")
    else:
        lines.append("👉 動作：無隔夜系統性風險，依昨晚戰報正常掛買單。")

    return "\n".join(lines)


# ====================== LINE 發送 ======================
def send_line_message(msg):
    """有 LINE_USER_ID → push，否則 broadcast；失敗重試 3 次（間隔 3 秒）。成功回傳 True"""
    if not LINE_TOKEN:
        print("⚠️ 未設定 LINE_TOKEN，僅列印結果：\n" + msg)
        return True

    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {LINE_TOKEN}"}
    messages = [{"type": "text", "text": msg.strip()[:4900]}]

    if LINE_USER_ID:
        url = "https://api.line.me/v2/bot/message/push"
        payload = {"to": LINE_USER_ID, "messages": messages}
    else:
        url = "https://api.line.me/v2/bot/message/broadcast"
        payload = {"messages": messages}

    print("🚀 正在透過 LINE Messaging API 發送盤前訊號...")
    for attempt in range(3):
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=15)
            if r.status_code == 200:
                print(f"✅ LINE 推播成功！(嘗試次數: {attempt + 1})")
                return True
            print(f"❌ LINE 推播失敗，狀態碼: {r.status_code}, 回應: {r.text}")
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ LINE 連線異常 (嘗試 {attempt + 1}/3): {e}")
        if attempt < 2:
            time.sleep(3)
    return False


# ====================== 主程式 ======================
def main():
    parser = argparse.ArgumentParser(description="台股盤前熔斷推播")
    parser.add_argument("--dry-run", action="store_true", help="只印出訊息，不呼叫 LINE API")
    parser.add_argument("--mock-red", action="store_true", help="注入紅燈模擬數據（不抓真實資料）")
    args = parser.parse_args()

    now = datetime.now(TZ)
    today = now.strftime("%m/%d")
    print(f"⏰ 執行時間（台北）：{now:%Y-%m-%d %H:%M:%S}")

    if args.mock_red:
        print("🧪 使用 --mock-red 模擬數據")
        txf = _ok(-2.00, today, close=22450)
        tsm = _ok(-3.00, today)
        sox = _ok(-3.50, today)
    else:
        print("📡 抓取盤前指標...")
        txf = fetch_txf_night()
        tsm = fetch_yf_change("TSM")
        sox = fetch_yf_change("^SOX")
        for name, res in (("TXF 夜盤", txf), ("TSM", tsm), ("^SOX", sox)):
            if not res["ok"]:
                print(f"  ✖ {name} 取得失敗：{res['err']}")

    status, reasons = judge(txf, tsm, sox)
    msg = build_message(status, reasons, txf, tsm, sox, today)

    print(f"\n📊 判定結果：{status}")
    print("-" * 40)
    print(msg)
    print("-" * 40)

    if args.dry_run:
        print("🔕 --dry-run：不發送 LINE。")
        return 0

    # 推播失敗 → exit 1，讓 GitHub Actions 亮紅燈、寄失敗通知信
    return 0 if send_line_message(msg) else 1


if __name__ == "__main__":
    sys.exit(main())
