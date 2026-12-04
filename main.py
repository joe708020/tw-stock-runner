# -*- coding: utf-8 -*-
"""
全台股量化選股與防衛戰報（整合版）
整合 stock_runner.py（四象限大盤 + 選股）與 ptt_thermometer.py（PTT 溫度計），
並串接 Google Sheets 庫存，依 PRD 輸出順序：
  1.【大盤四象限診斷】 2.【🛡️ 現有庫存健檢】 3.【🏆 明日新標的推薦】
  4.【💰 明日低價新標的推薦 (百元以下)】 5.【🚨 主力倒貨警戒區】

升級：動態全市場股票池 + 真實三大法人籌碼（TWSE T86 / TPEx）。
新增：落底止跌（紫燈）判定 —— 雙指數破線但負乖離過大 + 長下影線 → 破底翻試單機制。

必要環境變數：
  LINE_TOKEN                    LINE Messaging API Channel Access Token
  LINE_USER_ID                  (選填) 有填 → Push；沒填 → Broadcast
  GOOGLE_SERVICE_ACCOUNT_JSON   服務帳戶金鑰 JSON 全文（或改用 GOOGLE_APPLICATION_CREDENTIALS 指向檔案路徑）
  SHEET_WORKSHEET               (選填) 工作表名稱，預設「持股健檢」，找不到才退回第一個分頁

注意：試算表需「共用」給服務帳戶的 client_email（檢視者即可）。
安裝：pip install requests beautifulsoup4 pytz yfinance pandas numpy gspread google-auth
"""

import os
import re
import csv
import json
import time
import datetime
from io import StringIO
from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR, ROUND_CEILING

import pytz
import requests
import numpy as np  # noqa: F401  (保留與原腳本相容)
import pandas as pd
import yfinance as yf
from bs4 import BeautifulSoup

# ======================= 設定區 =======================
LINE_TOKEN = os.environ.get("LINE_TOKEN", "").strip()
LINE_USER_ID = os.environ.get("LINE_USER_ID", "").strip()

SHEET_ID = "1e7cSItMfq6bOai1BEwBWic0gLVGX9QTKzvoomjyEOBM"
SHEET_WORKSHEET = os.environ.get("SHEET_WORKSHEET", "").strip()
DEFAULT_WORKSHEET = "持股健檢"

MAX_HOLDINGS = 5          # 庫存達此檔數 → 停止推播新標的
# 雙榜燈號配額（大盤文案與推播檔數的唯一來源）
MAIN_QUOTA_MAP = {"GREEN": 5, "BLUE": 3, "YELLOW": 1, "PURPLE": 1, "RED": 0}
LOW_PRICE_QUOTA_MAP = {"GREEN": 5, "BLUE": 3, "YELLOW": 1, "PURPLE": 1, "RED": 0}

POS_WORDS = ['噴', '多', '賺', '目標價', '買', '加碼', '歐印', 'all in', '財富自由',
             '舒服', '漲停', '進場', '抄底', '紅']
NEG_WORDS = ['空', '跌停', '崩', '救命', '停損', '畢業', '韭菜', '塊陶', '慘', '綠',
             '出清', '快逃', '丸子', '套牢']

STATUS_HOT = "🔥極度過熱 (當心出貨)"
STATUS_PANIC = "🧊恐慌絕望 (散戶人踩人)"
STATUS_WARM = "🍗溫火加熱 (多空交戰)"
STATUS_NONE = "😶無明顯討論"

HOT_SECTORS = ["23", "24", "30", "32", "35", "37", "49", "54", "61", "62",
               "64", "65", "66", "80", "82"]

# 櫃買中心法人報表欄位索引（若官方改版請在此調整）
TPEX_IDX_FOREIGN = 4    # 外資買賣超(股)
TPEX_IDX_IT = 10        # 投信買賣超(股)

TZ = pytz.timezone("Asia/Taipei")
SEP = "=" * 22

# 選股濾網參數
MIN_INST_BUY_LOTS = 300        # 法人單日最低買超門檻（張）
MAX_BIAS_20 = 0.08             # 20 日均線正乖離率上限（8%）
MAX_UPPER_SHADOW_RATIO = 0.40  # 當日 K 棒上影線佔全振幅比例上限（40%）
MAX_STOP_LOSS_PCT = 0.07       # 單筆最大停損上限（7%）
YELLOW_VOL_RATIO = 2.5         # 黃燈量增門檻：當日量 ≥ 前 5 日均量倍數
YELLOW_MAX_UPPER_SHADOW = 0.10 # 黃燈「光頭紅K」上影線比例上限（10%）

# 紫燈風控紀律文案
PURPLE_RISK_NOTE = ("💡 風控紀律：目前為破底翻試單，雙榜標的僅供二擇一、合計最多試單 1 檔（動用單筆資金即可）；"
                    "若隔日跌破今日低點請無條件停損。")

# 百元以下低價榜
LOW_PRICE_MIN = 15.0                  # 百元以下低價榜最低股價（避開雞蛋水餃股）
LOW_PRICE_MAX = 100.0                 # 百元以下低價榜股價上限（不含 100 元）
LOW_PRICE_MIN_INST_AMOUNT = 15_000_000  # 低價榜法人單日淨買超金額門檻（1,500 萬台幣）
LOW_PRICE_MIN_AVG_VOL_5_LOTS = 1000   # 低價榜近 5 日均量門檻（1,000 張）
LOW_PRICE_MIN_STOP_PCT = 0.03         # 低價榜最小停損緩衝空間（3%）
# ======================================================


# ====================== 工具函式 ======================
def to_float(v, default=None):
    """容錯轉數字：支援 '1,234.5'、'NT$950' 等格式"""
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^\d.\-]", "", str(v))
    try:
        return float(s)
    except ValueError:
        return default


def normalize_code(v):
    """代號正規化：去空白；純數字且不足 4 碼者補零（Sheets 會吃掉 0050 的開頭 0）"""
    s = str(v).strip()
    if s.isdigit() and len(s) < 4:
        s = s.zfill(4)
    return s


def _tw_tick_size(price):
    """台股（TWSE/TPEx）股票升降單位"""
    for upper, tick in ((10, "0.01"), (50, "0.05"), (100, "0.1"), (500, "0.5"), (1000, "1")):
        if price < upper:
            return Decimal(tick)
    return Decimal("5")


def round_tw_tick(price, mode="nearest"):
    """依台股升降單位對齊價位；mode：nearest（四捨五入）/ floor（向下）/ ceil（向上）"""
    rounding = {"nearest": ROUND_HALF_UP, "floor": ROUND_FLOOR, "ceil": ROUND_CEILING}[mode]
    # 先收斂到小數 6 位，消除 46.50000000000001 之類的浮點誤差
    d = Decimal(str(round(float(price), 6)))
    tick = _tw_tick_size(d)
    return float((d / tick).to_integral_value(rounding=rounding) * tick)


def download_daily(sym, days=65):
    """下載日 K，並攤平 MultiIndex 欄位"""
    end_date = datetime.date.today() + datetime.timedelta(days=1)
    start_date = datetime.date.today() - datetime.timedelta(days=days)
    df = yf.download(sym, start=start_date, end=end_date, progress=False, auto_adjust=False)
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df


def resolve_df(code):
    """依代號嘗試 .TW（上市）→ .TWO（上櫃），回傳 (df, ticker)"""
    for suffix in (".TW", ".TWO"):
        sym = f"{code}{suffix}"
        try:
            df = download_daily(sym, days=30)
            if df is not None and len(df) >= 2:
                return df, sym
        except Exception:
            continue
    return None, None


def get_all_tickers():
    """從開放資料自動獲取全台股上市/上櫃代號，轉換為 yfinance 格式"""
    print("⏳ 正在建立全台股監控池...")
    targets = []
    try:
        # 上市
        res_l = requests.get("https://mopsfin.twse.com.tw/opendata/t187ap03_L.csv", timeout=10)
        res_l.encoding = 'utf-8'
        for row in csv.reader(StringIO(res_l.text)):
            if len(row) >= 4 and row[1].strip().isdigit():
                targets.append(f"{row[1].strip()}.TW")
        # 上櫃
        res_o = requests.get("https://mopsfin.twse.com.tw/opendata/t187ap03_O.csv", timeout=10)
        res_o.encoding = 'utf-8'
        for row in csv.reader(StringIO(res_o.text)):
            if len(row) >= 4 and row[1].strip().isdigit():
                targets.append(f"{row[1].strip()}.TWO")
    except Exception as e:
        print(f"⚠️ 股票池建立失敗: {e}")
    return targets


def _to_lots(s):
    """'1,234,000' 股 → 1234 張（容錯：空值/破折號視為 0）"""
    s = str(s).replace(",", "").strip()
    try:
        return int(float(s)) // 1000
    except ValueError:
        return 0


def fetch_institutional_summary():
    """
    一次性抓取全市場上市與上櫃的「最近一個交易日」三大法人買賣超。
    回傳字典格式： { '2330': {'foreign_buy': 1500, 'it_buy': 500}, ... }
    """
    print("📊 正在抓取全市場三大法人籌碼數據...")
    inst_data = {}

    # 往回測試最多 5 天，找到最近有開盤的資料
    for days_back in range(5):
        target_date = datetime.datetime.now(TZ) - datetime.timedelta(days=days_back)
        date_twse = target_date.strftime("%Y%m%d")      # 證交所格式：20231030
        date_tpex = f"{target_date.year - 1911}/{target_date.strftime('%m/%d')}"  # 櫃買格式：112/10/30

        has_data = False

        # 1. 抓取上市 (TWSE) T86
        try:
            url = f"https://www.twse.com.tw/rwd/zh/fund/T86?response=json&date={date_twse}&selectType=ALL"
            res = requests.get(url, timeout=10).json()
            if res.get("stat") == "OK" and res.get("data"):
                fields = res.get("fields", [])
                # 動態尋找欄位索引，避免證交所改版
                idx_code = fields.index("證券代號")
                # 外資欄位名稱可能為「外陸資買賣超股數(不含外資自營商)」或「外資及陸資買賣超股數」
                idx_foreign = next(
                    i for i, f in enumerate(fields)
                    if ("外陸資買賣超股數" in f or "外資及陸資買賣超股數" in f) and "自營商" not in f.replace("不含外資自營商", "")
                )
                idx_it = next(i for i, f in enumerate(fields) if "投信買賣超股數" in f)

                for row in res["data"]:
                    code = row[idx_code].strip()
                    # 證交所回傳的字串包含逗號，需清除後轉整數，再換算為「張」
                    inst_data[code] = {
                        'foreign_buy': _to_lots(row[idx_foreign]),
                        'it_buy': _to_lots(row[idx_it]),
                    }
                has_data = True
        except Exception as e:
            print(f"⚠️ TWSE 法人資料 {date_twse} 取得失敗：{e}")

        # 2. 抓取上櫃 (TPEx)
        try:
            url = (f"https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php"
                   f"?l=zh-tw&o=json&d={date_tpex}&se=EW")
            res = requests.get(url, timeout=10).json()
            if res.get("aaData"):
                for row in res["aaData"]:
                    code = row[0].strip()
                    inst_data[code] = {
                        'foreign_buy': _to_lots(row[TPEX_IDX_FOREIGN]),
                        'it_buy': _to_lots(row[TPEX_IDX_IT]),
                    }
                has_data = True
        except Exception as e:
            print(f"⚠️ TPEx 法人資料 {date_tpex} 取得失敗：{e}")

        if has_data:
            print(f"✅ 成功抓取 {target_date.strftime('%Y-%m-%d')} 法人籌碼資料（{len(inst_data)} 檔）。")
            break

    if not inst_data:
        print("⚠️ 近 5 天皆無法取得法人籌碼資料。")
    return inst_data


# ====================== 股票名稱 ======================
def get_stock_names():
    """抓取上市櫃官方清單，建立 { '2330': '台積電' } 字典"""
    stock_dict = {}
    urls = [
        "https://mopsfin.twse.com.tw/opendata/t187ap03_L.csv",
        "https://mopsfin.twse.com.tw/opendata/t187ap03_O.csv",
    ]
    for url in urls:
        try:
            res = requests.get(url, timeout=10)
            res.encoding = "utf-8"
            reader = csv.reader(StringIO(res.text))
            next(reader)
            for row in reader:
                if len(row) >= 4:
                    stock_dict[row[1].strip()] = row[3].strip()
        except Exception:
            continue
    return stock_dict


# ====================== PTT 溫度計 ======================
def classify_ptt(pos, neg, count):
    """沿用原溫度計門檻"""
    if count == 0:
        return STATUS_NONE
    if pos > neg * 2 and pos > 10:
        return STATUS_HOT
    if neg > pos * 2 and neg > 10:
        return STATUS_PANIC
    return STATUS_WARM


def get_ptt_sentiment(stock_codes, stock_names=None, pages=15):
    """
    掃描 PTT 股版過去 24 小時，回傳指定股票的聲量與多空狀態。
    回傳：{ '2330': {'count': 3, 'pos': 12, 'neg': 4, 'status': '🍗溫火加熱 (多空交戰)'}, ... }
    （未被討論的代號也會回傳 count=0、status=STATUS_NONE）
    """
    targets = {normalize_code(c) for c in stock_codes}
    stats = {c: {"count": 0, "pos": 0, "neg": 0} for c in targets}
    if not targets:
        return {}

    now = datetime.datetime.now(TZ)
    start_time = now - datetime.timedelta(days=1)

    session = requests.Session()
    session.cookies.set("over18", "1")
    session.headers.update({"User-Agent": "Mozilla/5.0"})

    current_url = "https://www.ptt.cc/bbs/Stock/index.html"
    print("🔥 開始掃描 PTT 股版...")

    for _ in range(pages):
        try:
            res = session.get(current_url, timeout=10)
            soup = BeautifulSoup(res.text, "html.parser")
            articles = soup.find_all("div", class_="r-ent")
        except Exception:
            break

        for article in articles:
            a_tag = article.find("a")
            if "標題已被刪除" in article.text or not a_tag:
                continue

            title = a_tag.text
            hit_codes = [c for c in re.findall(r"(?<!\d)\d{4}(?!\d)", title) if c in targets]
            if not hit_codes:
                continue

            link = "https://www.ptt.cc" + a_tag["href"]
            time.sleep(0.1)
            try:
                inner = session.get(link, timeout=5)
                inner_soup = BeautifulSoup(inner.text, "html.parser")
                meta_values = inner_soup.find_all("span", class_="article-meta-value")
                if len(meta_values) < 4:
                    continue
                article_time = TZ.localize(
                    datetime.datetime.strptime(meta_values[3].text, "%a %b %d %H:%M:%S %Y")
                )
                if not (start_time <= article_time <= now):
                    continue

                content = inner_soup.text.lower()
                pos_score = sum(content.count(w) for w in POS_WORDS)
                neg_score = sum(content.count(w) for w in NEG_WORDS)

                for code in set(hit_codes):
                    stats[code]["count"] += 1
                    stats[code]["pos"] += pos_score
                    stats[code]["neg"] += neg_score
            except Exception:
                continue

        paging_div = soup.find("div", class_="btn-group btn-group-paging")
        if paging_div and len(paging_div.find_all("a")) > 1 and paging_div.find_all("a")[1].get("href"):
            current_url = "https://www.ptt.cc" + paging_div.find_all("a")[1]["href"]
        else:
            break

    for code, d in stats.items():
        d["status"] = classify_ptt(d["pos"], d["neg"], d["count"])
    return stats


# ====================== Google Sheets 庫存 ======================
HEADER_ALIASES = {
    "code": ["代號", "股票代號", "代碼", "股號", "code", "symbol"],
    "name": ["名稱", "股票名稱", "股名", "name"],
    "cost": ["實際買進價格", "買進價格", "成本", "成本價", "買進成本", "平均成本", "cost"],
    "lots": ["買進張數", "張數", "持股張數", "股數", "lots", "qty"],
    "stop": ["原始跌破停損價", "原始停損價", "跌破停損價", "停損價", "停損", "原始停損", "stop"],
    "target": ["原始目標停利價", "目標停利價", "停利價", "目標價", "target"],
}

# 模糊比對時的排除字詞，避免停損/停利欄位互相誤抓
HEADER_EXCLUDES = {"stop": ("停利", "目標"), "target": ("停損",)}


def _clean_header(h):
    """移除所有空白與換行後轉小寫"""
    return re.sub(r"\s+", "", str(h)).lower()


def _find_col(headers, key):
    norm = [_clean_header(h) for h in headers]
    aliases = [_clean_header(a) for a in HEADER_ALIASES[key]]
    # 第一階段：精準比對
    for alias in aliases:
        if alias in norm:
            return norm.index(alias)
    # 第二階段：模糊包含比對
    excludes = HEADER_EXCLUDES.get(key, ())
    for alias in aliases:
        for i, h in enumerate(norm):
            if alias in h and not any(x in h for x in excludes):
                return i
    return None


def get_holdings():
    """
    讀取 Google Sheets「現有庫存」。
    回傳 list[dict]：[{'code','name','cost','lots','stop','target'}, ...]；讀取失敗回傳 (None)。
    """
    try:
        import gspread
        from google.oauth2.service_account import Credentials

        scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
        raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
        if raw:
            creds = Credentials.from_service_account_info(json.loads(raw), scopes=scopes)
        else:
            path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
            if not path:
                raise RuntimeError("未設定 GOOGLE_SERVICE_ACCOUNT_JSON 或 GOOGLE_APPLICATION_CREDENTIALS")
            creds = Credentials.from_service_account_file(path, scopes=scopes)

        gc = gspread.authorize(creds)
        sh = gc.open_by_key(SHEET_ID)
        if SHEET_WORKSHEET:
            ws = sh.worksheet(SHEET_WORKSHEET)
        else:
            try:
                ws = sh.worksheet(DEFAULT_WORKSHEET)
            except gspread.exceptions.WorksheetNotFound:
                ws = sh.sheet1
                print(f"⚠️ 找不到工作表『{DEFAULT_WORKSHEET}』，退回第一個分頁『{ws.title}』")
        rows = ws.get_all_values()
        if not rows:
            return []

        headers = rows[0]
        idx = {k: _find_col(headers, k) for k in HEADER_ALIASES}
        if idx["code"] is None:
            raise RuntimeError(f"找不到『代號』欄位，現有標題：{headers}")

        # 欄位若以「股」為單位（股數），換算為張
        lots_in_shares = idx["lots"] is not None and "股數" in _clean_header(headers[idx["lots"]])

        holdings = []
        for r in rows[1:]:
            def cell(k):
                i = idx[k]
                return r[i] if i is not None and i < len(r) else ""

            code = normalize_code(cell("code"))
            if not code:
                continue
            lots = to_float(cell("lots"))
            if lots is not None and lots_in_shares:
                lots = lots / 1000
            holdings.append({
                "code": code,
                "name": cell("name").strip(),
                "cost": to_float(cell("cost")),
                "lots": lots,
                "stop": to_float(cell("stop")),
                "target": to_float(cell("target")),
            })
        return holdings
    except Exception as e:
        print(f"❌ Google Sheets 讀取失敗：{e}")
        return None


# ====================== 大盤四象限 ======================
# FinMind 櫃買指數候選 (dataset, data_id)，依序嘗試；官方若調整代碼只需改這裡
FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
FINMIND_TPEX_CANDIDATES = [
    ("TaiwanStockPrice", "TPEx"),
    ("TaiwanStockPrice", "櫃買指數"),
    ("TaiwanStockTotalReturnIndex", "TPEx"),
]


def _finmind_rows_to_df(rows):
    """FinMind 回傳 rows → 與 yfinance 同格式 DataFrame（DatetimeIndex；Open/High/Low/Close）"""
    raw = pd.DataFrame(rows)
    if raw.empty or "date" not in raw.columns:
        raise Exception("FinMind 回傳格式異常：無 date 欄位")
    cols = {c.lower(): c for c in raw.columns}

    def pick(*names):
        for n in names:
            if n in cols:
                return pd.to_numeric(raw[cols[n]], errors="coerce")
        return None

    close = pick("close", "price")
    if close is None:
        raise Exception(f"FinMind 回傳格式異常：找不到收盤欄位 {list(raw.columns)}")
    open_ = pick("open")
    high = pick("max", "high")
    low = pick("min", "low")

    df = pd.DataFrame({"Close": close})
    if open_ is not None and high is not None and low is not None:
        df["Open"], df["High"], df["Low"] = open_, high, low
    else:
        print("⚠️ FinMind 該資料集僅有收盤價，OHLC 以收盤填補（下影線比例將為 0）")
        df["Open"] = df["High"] = df["Low"] = close

    df.index = pd.to_datetime(raw["date"])
    df.index.name = "Date"
    df = df[["Open", "High", "Low", "Close"]]
    df = df[~df.index.duplicated(keep="last")].sort_index()
    # 剔除休市/無效資料（開高低收為 0 或缺值）
    df = df.dropna()
    df = df[(df[["Open", "High", "Low", "Close"]] > 0).all(axis=1)]
    return df


def fetch_real_tpex_index(days=65):
    """
    以 FinMind v4 API 取得真實櫃買指數日 K，轉為與 yfinance 相同結構的 DataFrame
    （Index=DatetimeIndex；欄位 Open/High/Low/Close）。
    可選環境變數 FINMIND_TOKEN（未設定則走匿名額度）。
    任何失敗、格式異常或有效資料 < 25 筆 → 拋出例外，由呼叫端依序退回 yfinance ^TWOII → 006201.TWO。
    """
    today = datetime.datetime.now(TZ).date()
    start = today - datetime.timedelta(days=days)
    token = os.environ.get("FINMIND_TOKEN", "").strip()

    errors = []
    for dataset, data_id in FINMIND_TPEX_CANDIDATES:
        try:
            params = {
                "dataset": dataset,
                "data_id": data_id,
                "start_date": start.strftime("%Y-%m-%d"),
                "end_date": today.strftime("%Y-%m-%d"),
            }
            if token:
                params["token"] = token
            res = requests.get(FINMIND_URL, params=params, timeout=15)
            res.raise_for_status()
            body = res.json()
            if body.get("status") not in (200, None):
                raise Exception(f"FinMind status={body.get('status')} msg={body.get('msg')}")
            df = _finmind_rows_to_df(body.get("data") or [])
            if len(df) < 25:
                raise Exception(f"有效資料不足（{len(df)} 筆）")
            return df
        except Exception as e:
            errors.append(f"{dataset}/{data_id}: {e}")
    raise Exception("FinMind 櫃買指數抓取失敗 → " + " | ".join(errors))


def fetch_index_metrics(ticker):
    """下載指數日 K，計算收盤、漲跌幅、5/10/20MA、均線狀態描述、20日乖離率與下影線比例"""
    df = None
    if ticker == "^TWOII":
        # 櫃買指數：無條件優先走官方 TPEx；失敗才退回 yfinance
        try:
            df = fetch_real_tpex_index(days=65)
        except Exception as e:
            print(f"⚠️ TPEx 官方櫃買指數抓取失敗，退回 yfinance：{e}")
            df = None
    if df is None:
        df = download_daily(ticker, days=65)
    if df is None or len(df) < 25:
        return None
    close = df["Close"].dropna()
    if len(close) < 22:
        return None

    c_close = float(close.iloc[-1])
    prev_close = float(close.iloc[-2])
    pct = round((c_close - prev_close) / prev_close * 100, 2)

    ma5 = float(close.rolling(5).mean().iloc[-1])
    ma10 = float(close.rolling(10).mean().iloc[-1])
    ma10_prev = float(close.rolling(10).mean().iloc[-2])
    ma20 = float(close.rolling(20).mean().iloc[-1])
    is_ma10_down = ma10 < ma10_prev

    # 20日乖離率（%）
    bias_20 = round((c_close - ma20) / ma20 * 100, 2)

    # 最後一根 K 棒的下影線比例：(min(Open, Close) - Low) / (High - Low)
    last = df.iloc[-1]
    k_open = float(last["Open"])
    k_high = float(last["High"])
    k_low = float(last["Low"])
    k_range = k_high - k_low
    if k_range > 0:
        lower_shadow_ratio = round((min(k_open, c_close) - k_low) / k_range, 4)
    else:
        lower_shadow_ratio = 0.0  # 一字線/無振幅，視為無下影線

    ma20_display = round(ma20, 2)  # 月線實際點數（供戰報顯示）

    if c_close >= ma5 and c_close >= ma10 and c_close >= ma20:
        status_str = f"站穩 5/10/20MA 多頭攻擊（月線 {ma20_display}）"
    elif c_close >= ma10 and c_close >= ma20:
        status_str = f"跌破 5MA 短線小歇，守穩 10MA/月線({ma20_display})"
    elif c_close < ma10 and c_close >= ma20:
        status_str = f"跌破 10MA 整理，月線({ma20_display})有守"
    else:
        status_str = f"跌破月線({ma20_display}) 結構轉弱"

    return {
        "close": c_close, "pct": pct,
        "ma5": ma5, "ma10": ma10, "ma20": ma20,
        "is_ma10_down": is_ma10_down,
        "bias_20": bias_20,
        "lower_shadow_ratio": lower_shadow_ratio,
        "strong": (c_close >= ma10 and c_close >= ma20),
        "broken": ((c_close < ma10 and is_ma10_down) or (c_close < ma20)),
        "below_ma5": (c_close < ma5),
        "status_str": status_str,
    }


def _quota_text(stage):
    return f"主榜 {MAIN_QUOTA_MAP[stage]} 檔＋低價榜 {LOW_PRICE_QUOTA_MAP[stage]} 檔"


def get_market_stage():
    """【第 0 層】雙指數四象限總開關（含落底止跌紫燈），回傳 (燈號, 診斷文字)"""
    try:
        tw = fetch_index_metrics("^TWII")
        otc_label = "櫃買指數"
        otc = fetch_index_metrics("^TWOII")
        if otc is None:  # 真實櫃買指數雙重失效 → 以富櫃50 ETF 備援，並在戰報明確標示
            otc_label = "櫃買(備援ETF 006201)"
            otc = fetch_index_metrics("006201.TWO")
        if tw is None or otc is None:
            return "GREEN", f"⚠️ 指數歷史數據讀取異常，系統預設維持常規運作（推播上限：{_quota_text('GREEN')}）"

        tw_pct = f"{'+' if tw['pct'] > 0 else ''}{tw['pct']}%"
        otc_pct = f"{'+' if otc['pct'] > 0 else ''}{otc['pct']}%"
        summary = (
            f"📈 加權指數：{round(tw['close'], 1)} ({tw_pct})｜{tw['status_str']}\n"
            f"🚀 {otc_label}：{round(otc['close'], 2)} ({otc_pct})｜{otc['status_str']}"
        )

        if tw["broken"] and otc["broken"]:
            # 紫燈：雙指數破線，但任一指數出現「負乖離過大 + 長下影線」→ 落底止跌試單
            is_purple = any(
                m["bias_20"] < -7 and m["lower_shadow_ratio"] > 0.6
                for m in (tw, otc)
            )
            if is_purple:
                return "PURPLE", (
                    f"🟣【紫燈：極度超跌｜主力換手試單區】大盤負乖離過大且出現長下影線。"
                    f"\n💡 系統決策：啟動極端反彈試單機制，嚴格限制推播上限：{_quota_text('PURPLE')}（雙榜僅供二擇一，合計最多試單 1 檔）。\n{summary}\n"
                    f"📉 乖離/下影線：加權 {tw['bias_20']}% / {tw['lower_shadow_ratio']}｜"
                    f"櫃買 {otc['bias_20']}% / {otc['lower_shadow_ratio']}"
                )
            return "RED", (
                f"🔴【紅燈：覆巢之下｜雙指數破線修正段】\n{summary}\n"
                f"💡 系統決策：內外資同步撤退、系統性風險高！強制關閉個股推播（上限：{_quota_text('RED')}），"
                f"建議保留 100% 現金空手觀望！"
            )

        if (not tw["broken"] and otc["broken"]) or (tw["below_ma5"] and otc["below_ma5"]):
            sub = "拉積盤（權值獨秀、中小失血）" if otc["broken"] else "雙指數跌破 5MA 短線洗盤"
            return "YELLOW", (
                f"🟡【黃燈：防禦警戒｜{sub}】\n{summary}\n"
                f"💡 系統決策：嚴防中小型股假突破真出貨！啟動極限防禦門檻（量增≥2.5倍+土洋合買+光頭紅K），"
                f"推播上限：{_quota_text('YELLOW')}，僅供觀察（建議資金 0%~30%）。"
            )

        if tw["close"] < tw["ma10"] and otc["strong"]:
            return "BLUE", (
                f"🔵【藍燈：內資作帳盤｜權值休兵、中小活絡】\n{summary}\n"
                f"💡 系統決策：外資調節大型權值股，但內資主力積極點火中小型股！不封殺上市強勢股，"
                f"並啟動「投信/上櫃作帳加分傾斜」，推播上限：{_quota_text('BLUE')}（建議資金 40%~50%）。"
            )

        return "GREEN", (
            f"🟢【綠燈：雙頭馬車｜內外資齊攻段】\n{summary}\n"
            f"💡 系統決策：加權與櫃買多頭結構健康、內外資同步做多！維持常規波段選股，"
            f"推播上限：{_quota_text('GREEN')}（建議資金 50%~75%）。"
        )
    except Exception as e:
        return "GREEN", f"⚠️ 大盤解析異常 ({e})，系統預設維持常規運作（推播上限：{_quota_text('GREEN')}）"


# ====================== 量化選股 ======================
def scan_candidates(market_stage, stock_names, exclude_codes=()):
    """回傳依總分排序的候選清單（套用真實三大法人數據）"""
    # 1. 取得全市場股票池
    all_targets = get_all_tickers()
    if not all_targets:
        print("⚠️ 股票池為空，請檢查網路連線。")
        return []

    # 2. 一次性取得全市場法人數據
    inst_data_map = fetch_institutional_summary()

    results = []
    print(f"🔍 開始掃描 {len(all_targets)} 檔股票，這可能需要幾分鐘...")

    for sym in all_targets:
        try:
            code = sym.split(".")[0]
            if code in exclude_codes:  # 已持有者不重複推薦
                continue

            # 查表獲取法人籌碼 (若查無資料則預設為 0 張)
            inst = inst_data_map.get(code, {'foreign_buy': 0, 'it_buy': 0})
            today_f_buy = inst['foreign_buy']
            today_it_buy = inst['it_buy']

            # 【初步過濾】：外資或投信單日買超達標，或土洋合買合計達標才放行（下載前執行，節省 YFinance 時間）
            if not (
                today_f_buy >= MIN_INST_BUY_LOTS
                or today_it_buy >= MIN_INST_BUY_LOTS
                or (today_f_buy > 0 and today_it_buy > 0
                    and today_f_buy + today_it_buy >= MIN_INST_BUY_LOTS)
            ):
                continue

            df = download_daily(sym, days=60)
            if df is None or len(df) < 25:
                continue
            close = df["Close"].dropna()
            if len(close) < 22:
                continue

            k_open = float(df["Open"].iloc[-1])
            k_high = float(df["High"].iloc[-1])
            k_low = float(df["Low"].iloc[-1])
            c_close = float(close.iloc[-1])
            if any(pd.isna(v) or v <= 0 for v in (k_open, k_high, k_low, c_close)):
                continue
            prev_close = float(close.iloc[-2])
            is_otc = sym.endswith(".TWO")

            ma5 = float(close.rolling(5).mean().iloc[-1])
            ma10 = float(close.rolling(10).mean().iloc[-1])
            ma20 = float(close.rolling(20).mean().iloc[-1])

            if c_close < ma20:  # 技術防守過濾 (月線之下不玩)
                continue

            bias_20 = (c_close - ma20) / ma20  # 月線正乖離過大不追
            if bias_20 > MAX_BIAS_20:
                continue

            k_range = k_high - k_low  # 防出貨長上影線
            if k_range > 0:
                upper_shadow_ratio = (k_high - max(k_open, c_close)) / k_range
            else:
                upper_shadow_ratio = 0.0  # 一字線/無振幅
            if upper_shadow_ratio > MAX_UPPER_SHADOW_RATIO:
                continue

            if market_stage == "YELLOW":  # 極限防禦門檻：三項須同時滿足
                if not (today_f_buy > 0 and today_it_buy > 0):  # 土洋合買
                    continue
                vol = df["Volume"]
                today_vol = float(vol.iloc[-1])
                avg_vol_5 = float(vol.iloc[-6:-1].mean())
                if any(pd.isna(v) or v <= 0 for v in (today_vol, avg_vol_5)):
                    continue
                if today_vol < avg_vol_5 * YELLOW_VOL_RATIO:  # 量增不足
                    continue
                if not (c_close > k_open and upper_shadow_ratio <= YELLOW_MAX_UPPER_SHADOW):  # 光頭紅K
                    continue

            # 法人淨買超（張 / 元）與近 5 日均量（張；yfinance Volume 單位為股）
            net_inst_lots = today_f_buy + today_it_buy
            inst_buy_amount = net_inst_lots * 1000 * c_close
            avg_vol_5_lots = 0.0
            if "Volume" in df.columns:
                v = df["Volume"].iloc[-6:-1].mean() / 1000.0
                if not pd.isna(v):
                    avg_vol_5_lots = float(v)

            score = 40
            reasons = []

            if code[:2] in HOT_SECTORS:
                score += 15
                reasons.append("主流族群")

            # ✅ 採用真實法人數據判定
            is_co_buy = (today_f_buy > 0 and today_it_buy > 0)
            if is_co_buy:
                score += 10
                reasons.append(f"土洋合買(外+{today_f_buy}/投+{today_it_buy})")
            elif today_it_buy > 0:
                reasons.append(f"投信買超({today_it_buy}張)")

            if market_stage == "BLUE":
                bonus = 0
                if today_it_buy >= 200:  # 投信單日大買 200 張以上加分
                    bonus += 10
                if is_otc:
                    bonus += 5
                if bonus:
                    score += bonus
                    reasons.append("💼內資作帳加權")

            if c_close > ma5 > ma10 > ma20:
                score += 15
                reasons.append("多頭排列")

            buy_price = round_tw_tick(k_high, mode="nearest")  # 突破今日最高價才進場
            stop_price = round_tw_tick(max(ma20, buy_price * (1 - MAX_STOP_LOSS_PCT)), mode="floor")  # 月線與 -7% 取高者
            risk = max(buy_price - stop_price, 0)
            target = round_tw_tick(buy_price + risk * 2.0, mode="nearest")
            pct = round((c_close - prev_close) / prev_close * 100, 2)

            results.append({
                "code": code,
                "name": stock_names.get(code, sym),
                "market_tag": "上櫃" if is_otc else "上市",
                "score": score,
                "close": round(c_close, 2),
                "pct": pct,
                "reasons": reasons,
                "buy": buy_price,
                "stop": stop_price,
                "target": target,
                "ma20": ma20,
                "inst_buy_amount": inst_buy_amount,
                "net_inst_lots": net_inst_lots,
                "avg_vol_5_lots": avg_vol_5_lots,
            })
        except Exception:
            continue

    results.sort(key=_rank_key, reverse=True)
    return results


def _rank_key(x):
    """總分優先；同分時法人淨買超金額高者在前"""
    return (x["score"], x["inst_buy_amount"])


def build_low_price_list(buy_list):
    """由主榜候選分流出百元以下低價榜（不與主榜去重，不修改原 dict）"""
    low = []
    for c in buy_list:
        if not (
            LOW_PRICE_MIN <= c["close"] < LOW_PRICE_MAX
            and c["inst_buy_amount"] >= LOW_PRICE_MIN_INST_AMOUNT
            and c["avg_vol_5_lots"] >= LOW_PRICE_MIN_AVG_VOL_5_LOTS
        ):
            continue
        lp_buy = round_tw_tick(c["buy"], mode="nearest")
        stop_ceiling = lp_buy * (1 - LOW_PRICE_MIN_STOP_PCT)  # 至少距進場 -3%
        stop_floor = lp_buy * (1 - MAX_STOP_LOSS_PCT)         # 最深 -7%
        lp_stop = round_tw_tick(max(min(c["ma20"], stop_ceiling), stop_floor), mode="floor")
        lp_risk = max(lp_buy - lp_stop, 0)

        item = c.copy()
        item.update(buy=lp_buy, stop=lp_stop,
                    target=round_tw_tick(lp_buy + lp_risk * 2.0, mode="nearest"))
        item["reasons"] = c["reasons"] + [f"法人淨買約 {c['inst_buy_amount'] / 10_000:,.0f} 萬"]
        low.append(item)
    low.sort(key=_rank_key, reverse=True)
    return low


# ====================== 庫存健檢 ======================
def check_holdings(holdings, market_stage, ptt_map, stock_names):
    """依 PRD 規則產生庫存健檢文字區塊（list[str]）"""
    lines = []
    weak_market = market_stage in ("YELLOW", "RED", "PURPLE")

    for i, h in enumerate(holdings, 1):
        code = h["code"]
        name = h["name"] or stock_names.get(code, "未知")
        cost = h["cost"]
        orig_stop = h["stop"]
        lots = h.get("lots")
        orig_target = h.get("target")
        ptt_status = ptt_map.get(code, {}).get("status", STATUS_NONE)
        is_panic = ptt_status == STATUS_PANIC

        cost_str = f"{cost:g}" if cost is not None else "未填"
        stop_str = f"{orig_stop:g}" if orig_stop is not None else "未填"
        df, _ = resolve_df(code)
        today_low = today_close = None
        if df is not None:
            today_low = round(float(df["Low"].iloc[-1]), 2)
            today_close = round(float(df["Close"].iloc[-1]), 2)
            today_low = None if pd.isna(today_low) else today_low
            today_close = None if pd.isna(today_close) else today_close

        has_pnl = cost is not None and cost > 0 and today_close is not None
        if has_pnl:
            ret = (today_close - cost) / cost * 100
            lines.append(f"{i}. {code} {name} (成本: {cost_str}｜現價: {today_close:g}｜{ret:+.2f}%)")
            if lots is not None and lots > 0:
                pnl = round((today_close - cost) * lots * 1000)
                lines.append(f"   💰 估算未實現損益：{pnl:+,} 元（{lots:g} 張，未計手續費與稅）")
        else:
            lines.append(f"{i}. {code} {name} (成本: {cost_str})")

        flags = []

        # 規則 3-2：PTT 恐慌絕望 → 死守原始停損（優先於大盤轉弱上調，避免恐慌殺低）
        if is_panic:
            flags.append(
                f"[🚨 持股恐慌警戒] PTT哀號，死守原始停損價 {stop_str} 元，沒破不賣！"
            )
        # 規則 3-1：大盤 YELLOW / RED / PURPLE → 停損上調至今日最低價
        elif weak_market:
            low_str = f"{today_low:g}" if today_low is not None else "(今日最低價取得失敗)"
            flags.append(
                f"[🛡️ 獲利保護機制啟動] 大盤轉弱，停損價上調至今日最低價 {low_str} 元。"
            )

        if not flags:
            flags.append(f"[✅ 持股正常] 續抱，原始停損價 {stop_str} 元。")

        for f in flags:
            lines.append(f"   👉 狀態：{f}")

        # 已實際跌破原始停損 → 額外硬性提醒（紀律優先）
        if orig_stop is not None and today_close is not None and today_close < orig_stop:
            lines.append(f"   ⛔ 收盤 {today_close:g} 已跌破原始停損 {orig_stop:g}，請依紀律執行出場！")
        if orig_target is not None and orig_target > 0 and today_close is not None and today_close >= orig_target:
            lines.append(f"   🎯 收盤 {today_close:g} 已達原始目標停利 {orig_target:g}，可依紀律分批停利或移動停利！")
        if ptt_map.get(code, {}).get("count", 0) > 0:
            p = ptt_map[code]
            lines.append(f"   📣 PTT：{p['count']} 篇｜{ptt_status}｜多({p['pos']})/空({p['neg']})")
    return lines


# ====================== 戰報排版 ======================
def format_picks(picks):
    """主榜與低價榜共用的個股顯示格式"""
    lines = []
    for rank, s in enumerate(picks, 1):
        lines.append(f"第 {rank} 名：{s['code']} {s['name']} [{s['market_tag']}] (收 {s['close']}, {s['pct']}%)")
        lines.append(f"  🔍 原因：{' / '.join(s['reasons'])}")
        lines.append(f"  👉 突破進場：{s['buy']:g}")
        lines.append(f"  🛑 跌破停損：{s['stop']:g}")
        lines.append(f"  🎯 目標停利：{s['target']:g}")
        lines.append("")
    return lines


# ====================== LINE 發送 ======================
def _chunk_text(text, limit=4800):
    """LINE 單則文字上限 5000 字，依行切分"""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit and cur:
            chunks.append(cur.rstrip("\n"))
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur.rstrip("\n"))
    return chunks


def send_line_message(msg):
    """透過 LINE Messaging API 發送（有 LINE_USER_ID → push，否則 broadcast）"""
    if not LINE_TOKEN:
        print("⚠️ 未設定 LINE_TOKEN，僅列印結果：\n" + msg)
        return

    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {LINE_TOKEN}"}
    messages = [{"type": "text", "text": c} for c in _chunk_text(msg.strip())][:5]  # 單次請求最多 5 則

    if LINE_USER_ID:
        url = "https://api.line.me/v2/bot/message/push"
        payload = {"to": LINE_USER_ID, "messages": messages}
    else:
        url = "https://api.line.me/v2/bot/message/broadcast"
        payload = {"messages": messages}

    print("🚀 正在透過 LINE Messaging API 發送戰報...")
    for attempt in range(3):
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=15)
            if r.status_code == 200:
                print(f"✅ LINE 推播成功！(嘗試次數: {attempt + 1})")
                return
            print(f"❌ LINE 推播失敗，狀態碼: {r.status_code}, 回應: {r.text}")
        except Exception as e:
            print(f"⚠️ LINE 連線異常 (嘗試 {attempt + 1}/3): {e}")
        if attempt < 2:
            time.sleep(3)


# ====================== 主流程 ======================
def main():
    today_str = datetime.date.today().strftime("%m/%d")
    stock_names = get_stock_names()

    # 【1】大盤四象限
    stage, market_text = get_market_stage()
    print(f"大盤四象限判定完成：{stage}")

    # 讀取庫存
    holdings = get_holdings()
    holdings_failed = holdings is None
    holdings = holdings or []
    holding_codes = {h["code"] for h in holdings}

    # 倉位控管：庫存達上限 → 不選新標的
    position_full = len(holdings) >= MAX_HOLDINGS
    scan_new = (stage != "RED") and not position_full and not holdings_failed

    # 量化選股（先取全部候選，之後再套 PTT 過熱封鎖與配額）
    candidates = scan_candidates(stage, stock_names, holding_codes) if scan_new else []

    # PTT：一次掃描「庫存 + 候選」
    ptt_codes = holding_codes | {c["code"] for c in candidates}
    ptt_map = get_ptt_sentiment(ptt_codes, stock_names) if ptt_codes else {}

    # 【2】庫存健檢
    holding_lines = check_holdings(holdings, stage, ptt_map, stock_names) if holdings else []

    # 過熱封鎖線：極度過熱者剔出買進清單 → 警戒區
    buy_list, danger_list = [], []
    for c in candidates:
        ptt = ptt_map.get(c["code"], {})
        status = ptt.get("status", STATUS_NONE)
        if status == STATUS_HOT:
            danger_list.append((c, ptt))
            continue
        if status == STATUS_PANIC:
            c["reasons"].append("[🧊散戶恐慌錯殺，留意籌碼換手]")
        buy_list.append(c)

    main_quota = MAIN_QUOTA_MAP.get(stage, 0)
    low_quota = LOW_PRICE_QUOTA_MAP.get(stage, 0)
    picks = buy_list[:main_quota]
    low_picks = build_low_price_list(buy_list)[:low_quota]

    # ---------------- 組合戰報（嚴格依序） ----------------
    out = [f"📊 【{today_str} 全台股量化選股與防衛戰報】", ""]

    # 1. 大盤四象限診斷
    out += ["【大盤四象限診斷】", market_text, SEP, ""]

    # 2. 現有庫存健檢
    out.append("【🛡️ 現有庫存健檢】 (最優先確認出場與防守)")
    if holdings_failed:
        out.append("⚠️ Google Sheets 庫存讀取失敗，本次無法健檢，已暫停新標的推薦（請檢查權限/金鑰）。")
    elif not holdings:
        out.append("目前無庫存。")
    else:
        out += holding_lines
    out += [SEP, ""]

    # 3. 明日新標的推薦
    out.append(f"【🏆 明日新標的推薦】 (全市場強勢榜｜上限 {main_quota} 檔)")
    if holdings_failed:
        out.append("⏸️ 因庫存資料無法確認，暫停新標的推薦。")
    elif position_full:
        out.append(f"⏸️ 已達 {MAX_HOLDINGS} 檔持股上限，暫停新標的進場")
    elif stage == "RED":
        out.append("💡 風控紀律：大盤處於覆巢之下修正期，已全面暫停多單推薦，嚴禁逆勢接刀。")
    elif not picks:
        if stage == "YELLOW":
            reason = "拉積盤或短線洗盤期間，無標的符合極限防禦門檻。"
        elif stage == "PURPLE":
            reason = "大盤雖現落底跡象，但無標的符合極端反彈試單門檻。"
        else:
            reason = "今日無標的通過嚴格多因子共振健檢。"
        out.append(f"💡 今日選股結果：{reason}建議空手觀望。")
        if stage == "PURPLE":
            out.append(PURPLE_RISK_NOTE)
    else:
        out += format_picks(picks)
        out.append("💡 風控提醒：隔日開盤直接跳空大漲 >2% 或未過突破價皆放棄不追；同時持股以 5 檔為限。")
        if stage == "PURPLE":
            out.append(PURPLE_RISK_NOTE)
    out += [SEP, ""]

    # 4. 百元以下低價榜
    out.append(
        f"【💰 明日低價新標的推薦 (百元以下)】 ({LOW_PRICE_MIN:g}~{LOW_PRICE_MAX - 0.1:g}元｜"
        f"法人淨買超≥{LOW_PRICE_MIN_INST_AMOUNT / 10_000:.0f}萬｜上限 {low_quota} 檔)"
    )
    if not scan_new:
        out.append("⏸️ 同主榜：本次暫停新標的推薦。")
    elif not low_picks:
        out.append(
            f"💡 今日無百元以下標的通過法人金額（≥{LOW_PRICE_MIN_INST_AMOUNT / 10_000:.0f}萬）"
            f"與流動性（均量≥{LOW_PRICE_MIN_AVG_VOL_5_LOTS}張）檢核。"
        )
    else:
        out += format_picks(low_picks)
        out.append("💡 風控提醒：同一檔若雙榜皆入選，請擇一價位執行，勿重複下單。")
    out += [SEP, ""]

    # 5. 主力倒貨警戒區
    out.append("【🚨 主力倒貨警戒區 (PTT極度過熱)】")
    out.append("(量化系統選出，但散戶過熱，系統強制鎖定)")
    if danger_list:
        for c, ptt in danger_list:
            out.append(f"- {c['code']} {c['name']}：系統封鎖進場價，嚴禁追高！"
                       f"（PTT {ptt.get('count', 0)} 篇，多{ptt.get('pos', 0)}/空{ptt.get('neg', 0)}）")
    else:
        out.append("- 目前無")

    send_line_message("\n".join(out))


if __name__ == "__main__":
    main()
