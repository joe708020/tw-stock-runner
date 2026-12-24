# -*- coding: utf-8 -*-
"""
10:00 撤單避雷雷達：檢核前一晚推薦標的（data/latest_watchlist.json），推播盤中警示。
  python morning_guard_10am.py              正式推播
  python morning_guard_10am.py --dry-run    只印出、不發 LINE
  python morning_guard_10am.py --mock       假數據測試排版（一律不發 LINE）
"""
import argparse
import datetime
import json
import time

import pandas as pd
import requests
import yfinance as yf

from main import TZ, WATCHLIST_PATH, send_line_message

MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
MIS_HOME = "https://mis.twse.com.tw/stock/index.jsp"
MAX_AGE_DAYS = 4        # 查不到最後交易日時的過期上限
BAR_STALE_MINUTES = 20  # 5 分 K 落後超過此值 → 改用估算均價
OVERHEAT_RATIO = 1.025

DANGER, HOT, OK, FLAT, NODATA = "danger", "hot", "ok", "flat", "nodata"
SECTIONS = (
    (DANGER, "🚨【建議立即撤單｜開高走低／轉弱】", "若 07:30 掛單尚未成交，請立即上線撤單！"),
    (HOT, "⚠️【過熱勿追｜已噴離突破價】", "已噴出遠離安全買點，若尚未成交切勿改價硬追。"),
    (OK, "✅【結構健康｜維持原掛單／續抱】", "走勢健康，維持 07:30 原定智慧單或安心續抱。"),
    (FLAT, "⏳【平盤整理｜持續觀察】", "方向未明，暫不動作。"),
    (NODATA, "❓【無法取得報價】", "請自行查看盤面。"),
)


def _num(v):
    try:
        x = float(str(v).split("_")[0])
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


def parse_mis(msg):
    """MIS 單檔訊息 → quote dict"""
    price = _num(msg.get("z"))
    if price is None:  # 無最新成交 → 最佳委買賣中價
        sides = [x for x in (_num(msg.get("a")), _num(msg.get("b"))) if x]
        price = sum(sides) / len(sides) if sides else None
    d = str(msg.get("d", ""))
    return {
        "open": _num(msg.get("o")), "high": _num(msg.get("h")), "low": _num(msg.get("l")),
        "current": price, "prev_close": _num(msg.get("y")), "volume": _num(msg.get("v")),
        "date": datetime.datetime.strptime(d, "%Y%m%d").date() if len(d) == 8 else None,
    }


def fetch_mis(items):
    """回傳 ({code: quote}, 是否成功連線)"""
    ex_ch = "|".join(f"{'otc' if i['market_tag'] == '上櫃' else 'tse'}_{i['code']}.tw" for i in items)
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0", "Referer": MIS_HOME})
    for attempt in range(3):
        if attempt:
            time.sleep(1.5)
        try:
            session.get(MIS_HOME, timeout=10)  # 取得 Cookie
        except Exception as e:
            print(f"⚠️ MIS 首頁連線失敗（{attempt + 1}/3）：{e}")
        try:
            res = session.get(MIS_URL, params={"ex_ch": ex_ch, "json": "1", "delay": "0"}, timeout=10)
            res.raise_for_status()
            rows = res.json()["msgArray"]
            if rows:
                return {m["c"]: parse_mis(m) for m in rows}, True
        except Exception as e:
            print(f"⚠️ MIS 報價失敗（{attempt + 1}/3）：{e}")
    return {}, False


def fetch_bars(item, today):
    """當日 5 分 K；無今日資料回傳 None"""
    sym = f"{item['code']}{'.TWO' if item['market_tag'] == '上櫃' else '.TW'}"
    try:
        df = yf.download(sym, period="1d", interval="5m", progress=False, auto_adjust=False)
        if df is None or df.empty:
            return None
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        if df.index.tz is None:
            df.index = df.index.tz_localize(TZ)
        else:
            df.index = df.index.tz_convert(TZ)
        df = df[df.index.date == today].dropna(subset=["Open", "High", "Low", "Close"])
        return None if df.empty else df
    except Exception as e:
        print(f"⚠️ {sym} 分 K 失敗：{e}")
        return None


def bars_to_quote(df, prev_close):
    return {
        "open": float(df["Open"].iloc[0]), "high": float(df["High"].max()),
        "low": float(df["Low"].min()), "current": float(df["Close"].iloc[-1]),
        "prev_close": prev_close, "volume": float(df["Volume"].sum()) / 1000,
        "date": df.index[-1].date(),
        "backup_time": f"{df.index[-1]:%H:%M}",  # 標示備援報價時間（可能延遲）
    }


def calc_vwap(df, quote, now):
    """回傳 (均價, 是否估算)"""
    if df is not None and (now - df.index[-1]).total_seconds() <= BAR_STALE_MINUTES * 60:
        volume = float(df["Volume"].sum())
        if volume > 0:
            typical = (df["High"] + df["Low"] + df["Close"]) / 3
            return float((typical * df["Volume"]).sum() / volume), False
    est = (quote["open"] + quote["high"] + quote["low"] + quote["current"]) / 4
    return est, True


def classify(q, buy, vwap):
    """回傳 (分類, 觸發原因)"""
    o, h, l, c, prev = (q[k] for k in ("open", "high", "low", "current", "prev_close"))
    why = []
    if o > prev and c < o and c < vwap:
        why.append("開高走低")
    if c < prev and c < buy:
        why.append("跌破昨收")
    if h >= buy and c < buy and (h - c) / max(h - l, 0.01) >= 0.5:
        why.append("衝高回落")
    if why:
        return DANGER, "、".join(why)
    if c > buy * OVERHEAT_RATIO:
        return HOT, ""
    return (OK, "") if c >= vwap else (FLAT, "")


def evaluate(item, quote, bars, now):
    row = {**item, "group": NODATA}
    if not quote or any(quote.get(k) is None for k in ("open", "high", "low", "current")):
        return row
    quote = {**quote, "prev_close": quote.get("prev_close") or item["prev_close"]}
    vwap, estimated = calc_vwap(bars, quote, now)
    group, why = classify(quote, item["buy"], vwap)
    row.update(group=group, why=why, current=quote["current"], vwap=vwap, estimated=estimated,
               pct=(quote["current"] / quote["prev_close"] - 1) * 100,
               backup_time=quote.get("backup_time"))
    return row


def format_report(rows, stage, today):
    lamp = {"GREEN": "🟢 綠燈", "BLUE": "🔵 藍燈", "YELLOW": "🟡 黃燈",
            "PURPLE": "🟣 紫燈", "RED": "🔴 紅燈"}.get(stage, stage)
    out = [f"⏰ 【{today:%m/%d} 10:00 盤中撤單避雷雷達】", f"昨晚大盤燈號：{lamp}", ""]
    for key, title, advice in SECTIONS:
        group = [r for r in rows if r["group"] == key]
        if not group:
            continue
        out.append(title)
        for r in group:
            out.append(f"- {r['code']} {r['name']}（{r['list_type']}）")
            if key == NODATA:
                out.append(f"  昨晚突破價 {r['buy']:g}")
                continue
            est = " (估算均價)" if r["estimated"] else ""
            out.append(f"  現價 {r['current']:g}｜{r['pct']:+.2f}%｜突破價 {r['buy']:g}｜均價 {r['vwap']:.2f}{est}")
            if r["backup_time"]:
                out.append(f"  ⏱️ 備援報價（{r['backup_time']} 起的 5 分 K，可能延遲），撤單前請看盤確認")
            if r["why"]:
                out.append(f"  觸發：{r['why']}")
        out += [f"👉 {advice}", ""]
    return "\n".join(out).rstrip()


def load_watchlist(path=WATCHLIST_PATH):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as e:
        print(f"ℹ️ 無法讀取監控名單：{e}")
        return None


def is_stale(generated, today, last_trade_date):
    """名單必須產生於「上一個交易日」當天或之後（連假自然通過）；查不到交易日才用 4 天上限"""
    if generated > today:
        return True
    if last_trade_date:
        return generated < last_trade_date
    return (today - generated).days > MAX_AGE_DAYS


def get_last_trade_date(today):
    """加權指數中，今天以前的最後一個交易日"""
    try:
        df = yf.download("^TWII", period="1mo", progress=False, auto_adjust=False)
        dates = [d.date() for d in df.index if d.date() < today]
        return max(dates) if dates else None
    except Exception as e:
        print(f"⚠️ 無法取得最後交易日：{e}")
        return None


def mock_data(now):
    def item(code, name, tag="上市"):
        return {"code": code, "name": name, "market_tag": tag, "list_type": "主榜",
                "score": 80, "prev_close": 100.0, "buy": 103.0, "stop": 96.0, "target": 117.0}

    def quote(o, h, l, c):
        return {"open": o, "high": h, "low": l, "current": c, "prev_close": 100.0,
                "volume": 1000, "date": now.date()}

    items = [item("9001", "模擬開高走低"), item("9002", "模擬噴出", "上櫃"),
             item("9003", "模擬健康"), item("9004", "模擬盤整")]
    quotes = {"9001": quote(102, 102.5, 99, 99.5), "9002": quote(103, 108, 102.5, 107),
              "9003": quote(100.5, 102.5, 100, 102), "9004": quote(100, 101, 99.5, 100.1)}
    quotes["9004"]["high"] = 102.0  # 均價高於現價
    return {"generated_date": now.date().isoformat(), "market_stage": "GREEN", "items": items}, quotes


def run(dry_run=False, mock=False, now=None):
    """回傳戰報文字；不需推播時回傳 None"""
    now = now or datetime.datetime.now(TZ)
    today = now.date()

    if mock:
        dry_run = True  # 假數據絕不推播
        watch, quotes = mock_data(now)
        items, bars = watch["items"], {}
    else:
        if today.weekday() >= 5:
            print("ℹ️ 週末非開盤日，結束。")
            return None
        watch = load_watchlist()
        if not watch or not watch.get("items"):
            print("ℹ️ 名單不存在或為空，結束。")
            return None
        items = watch["items"]
        generated = datetime.date.fromisoformat(watch["generated_date"])
        if is_stale(generated, today, get_last_trade_date(today)):
            print(f"ℹ️ 名單日期 {generated} 已過期，結束。")
            return None

        mis, mis_ok = fetch_mis(items)
        bars = {i["code"]: fetch_bars(i, today) for i in items}
        quotes = {}
        for i in items:
            code = i["code"]
            q = mis.get(code)
            if q and q["date"] == today and q["current"] and q["open"]:
                quotes[code] = q
            elif bars[code] is not None:
                quotes[code] = bars_to_quote(bars[code], (q or {}).get("prev_close") or i["prev_close"])

        traded = any((q["volume"] or 0) > 0 for q in quotes.values())
        if not traded:
            if mis_ok:
                print("ℹ️ 今日無成交資料，判定非開盤日，結束。")
                return None
            # 資料源全掛 ≠ 休市，必須讓使用者知道雷達沒有運作
            msg = (f"⏰ 【{today:%m/%d} 10:00 盤中撤單避雷雷達】\n⚠️ 報價資料源全部取得失敗，"
                   "本次無法判斷。若今日有開盤，請自行檢查 07:30 掛單。")
            return _deliver(msg, dry_run)

    rows = [evaluate(i, quotes.get(i["code"]), bars.get(i["code"]), now) for i in items]
    return _deliver(format_report(rows, watch.get("market_stage", "?"), today), dry_run)


def _deliver(msg, dry_run):
    if dry_run:
        print("🧪 [dry-run] 不推播 LINE：\n" + msg)
    else:
        send_line_message(msg)
    return msg


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="10:00 撤單避雷雷達")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mock", action="store_true")
    args = ap.parse_args()
    run(dry_run=args.dry_run, mock=args.mock)
