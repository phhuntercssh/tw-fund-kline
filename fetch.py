import datetime
import json
import os
import re
import time
import requests
import yfinance as yf

DATA_FILE = "data.json"
START_DATE = "2021-10-01"

FUNDS = {
    "野村台灣運籌": {
        "sitca_corp": "A0032",
        "fund_id": "20400862",
        "cnyes_id": "A08016",
        "moneydj_id": "ACNOM08",
        "keywords": ["野村台灣運籌", "台灣運籌"],
        "min_nav": 50.0,
        "max_nav": 500.0
    },
    "野村優質(累積)": {
        "sitca_corp": "A0032",
        "fund_id": "20400836",
        "cnyes_id": "A08013",
        "moneydj_id": "ACNOM05",
        "keywords": ["野村優質", "優質基金"],
        "min_nav": 80.0,
        "max_nav": 500.0
    },
    "施羅德台灣樂活A": {
        "sitca_corp": "A0042",
        "fund_id": "51990015",
        "cnyes_id": "A32018",
        "moneydj_id": "ACSLD18",
        "keywords": ["施羅德台灣樂活", "台灣樂活"],
        "min_nav": 30.0,
        "max_nav": 250.0
    },
    "安聯台灣科技": {
        "sitca_corp": "A0034",
        "fund_id": "18480065",
        "yf_ticker": "0P00006AAO.TW",
        "cnyes_id": "A36004",
        "moneydj_id": "ACDD04",
        "keywords": ["安聯台灣科技"],
        "min_nav": 80.0,
        "max_nav": 1500.0
    }
}


BENCHMARKS = {
    "00935": "00935.TW",
    "00865B": "00865B.TW",
    "台積電": "2330.TW",
    "加權指數": "^TWII"
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
}


def load_existing_data():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[警告] 讀取舊有 {DATA_FILE} 失敗：{e}", flush=True)
    return {"funds": {}, "benchmarks": {}}


def fetch_moneydj_full_history(session, moneydj_id, min_nav, max_nav):
    """從 MoneyDJ 嘉實資訊一次秒抓完整歷史淨值"""
    base_url = "https://moneydj.com"
    out = {}
    try:
        resp = session.get(base_url, params={"a": moneydj_id}, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return out
        parts = resp.text.strip().split(" ")
        if len(parts) >= 2:
            dates = parts[0].split(",")
            navs = parts[1].split(",")
            for d_raw, n_raw in zip(dates, navs):
                d_clean = d_raw.strip().replace("/", "-")
                if len(d_clean) == 8 and "-" not in d_clean:
                    d_clean = f"{d_clean[:4]}-{d_clean[4:6]}-{d_clean[6:8]}"
                if d_clean < START_DATE:
                    continue
                try:
                    val = float(n_raw)
                    if min_nav <= val <= max_nav:
                        out[d_clean] = round(val, 4)
                except ValueError:
                    continue
    except Exception as e:
        print(f"    [MoneyDJ 歷史抓取異常 {moneydj_id}] {e}", flush=True)
    return out


def fetch_cnyes_full_history(session, cnyes_id, min_nav, max_nav):
    """從鉅亨網基金 API 抓取完整歷史淨值"""
    out = {}
    end_ts = int(time.time())
    start_ts = int(datetime.datetime.strptime(START_DATE, "%Y-%m-%d").timestamp())
    base_url = f"https://cnyes.com{cnyes_id}/nav"
    for page in range(1, 5):
        try:
            resp = session.get(
                base_url,
                params={"startAt": start_ts, "endAt": end_ts, "page": page, "limit": 500},
                headers=HEADERS,
                timeout=15
            )
            if resp.status_code != 200:
                break
            items = resp.json().get("items", {}).get("data", [])
            if not items:
                break
            for row in items:
                ts = row.get("tradeDate")
                nav_v = row.get("nav")
                if ts and nav_v is not None:
                    dt_str = (datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")
                    val = float(nav_v)
                    if dt_str >= START_DATE and min_nav <= val <= max_nav:
                        out[dt_str] = round(val, 4)
            if len(items) < 500:
                break
            time.sleep(0.2)
        except Exception:
            break
    return out


def fetch_twse_stock_month(session, stock_no, year, month):
    """從 TWSE 證交所官方 API 抓取單月日收盤價補齊最新交易日"""
    date_param = f"{year}{month:02d}01"
    url = "https://twse.com.tw"
    out = {}
    try:
        resp = session.get(url, params={"response": "json", "date": date_param, "stockNo": stock_no}, headers=HEADERS, timeout=12)
        if resp.status_code != 200:
            return out
        data = resp.json()
        if data.get("stat") != "OK":
            return out
        for row in data.get("data", []):
            if len(row) < 7:
                continue
            roc_date = str(row[0]).strip()
            close_str = str(row[6]).strip().replace(",", "")
            parts = roc_date.split("/")
            if len(parts) == 3:
                ad_year = int(parts[0]) + 1911
                ad_date = f"{ad_year}-{int(parts[1]):02d}-{int(parts[2]):02d}"
                try:
                    val = float(close_str)
                    if val > 0 and ad_date >= START_DATE:
                        out[ad_date] = round(val, 2)
                except ValueError:
                    continue
    except Exception:
        pass
    return out


def fetch_sitca_daily_nav(session, corp_id, target_date_str):
    """從投信投顧公會 (SITCA) 查詢指定投信於單一交易日的所有基金淨值"""
    roc_parts = target_date_str.split("-")
    roc_date = f"{int(roc_parts[0]) - 1911}/{roc_parts[1]}/{roc_parts[2]}"
    url = "https://sitca.org.tw"
    nav_results = {}
    try:
        resp_get = session.get(url, headers=HEADERS, timeout=10)
        viewstate = re.search(r'id="__VIEWSTATE" value="([^"]+)"', resp_get.text)
        eventval = re.search(r'id="__EVENTVALIDATION" value="([^"]+)"', resp_get.text)
        viewstategen = re.search(r'id="__VIEWSTATEGENERATOR" value="([^"]+)"', resp_get.text)
        if not viewstate or not eventval:
            return nav_results

        payload = {
            "__VIEWSTATE": viewstate.group(1),
            "__VIEWSTATEGENERATOR": viewstategen.group(1) if viewstategen else "",
            "__EVENTVALIDATION": eventval.group(1),
            "ctl00$ContentPlaceHolder1$txtQ_Date": roc_date,
            "ctl00$ContentPlaceHolder1$ddlQ_Comid": corp_id,
            "ctl00$ContentPlaceHolder1$btnQuery": "查詢"
        }
        resp_post = session.post(url, data=payload, headers=HEADERS, timeout=10)
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", resp_post.text, re.S)
        for r in rows:
            cols = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)]
            if len(cols) >= 4:
                f_title = cols[1]
                for col_txt in cols[2:]:
                    try:
                        nav_v = float(col_txt.replace(",", ""))
                        if 10.0 <= nav_v <= 2000.0:
                            nav_results[f_title] = round(nav_v, 4)
                            break
                    except ValueError:
                        continue
    except Exception:
        pass
    return nav_results


def backfill_corp_days(session, corp_id, corp_funds_map, max_trading_days=15):
    """僅針對最近 15 個交易日向 SITCA 補齊最新淨值，避免重打歷史造成超時"""
    now_tw = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).date()
    checked = 0
    cursor = now_tw
    while checked < max_trading_days and cursor.strftime("%Y-%m-%d") >= START_DATE:
        if cursor.weekday() < 5:
            d_str = cursor.strftime("%Y-%m-%d")
            missing_funds = [fn for fn, m in corp_funds_map.items() if d_str not in m]
            if missing_funds:
                daily_table = fetch_sitca_daily_nav(session, corp_id, d_str)
                if daily_table:
                    for fn in missing_funds:
                        cfg = FUNDS[fn]
                        for row_name, nav_v in daily_table.items():
                            if any(kw in row_name for kw in cfg["keywords"]):
                                if "累積" in fn and ("配息" in row_name or "B" in row_name):
                                    continue
                                if cfg["min_nav"] <= nav_v <= cfg["max_nav"]:
                                    corp_funds_map[fn][d_str] = nav_v
                                    break
                time.sleep(0.2)
            checked += 1
        cursor -= datetime.timedelta(days=1)
def fetch_benchmark_history(session, ticker, existing_dict=None):
    """抓取基準指數/ETF完整歷史，並額外透過 period='5d' 與 TWSE 官方 API 補齊最新交易日"""
    result = dict(existing_dict) if existing_dict else {}
    try:
        df = yf.download(ticker, start=START_DATE, progress=False, auto_adjust=True)
        if df is not None and not df.empty:
            close_series = df["Close"]
            if hasattr(close_series, "columns"):
                close_series = close_series.iloc[:, 0]
            for idx, val in close_series.items():
                if val == val and float(val) > 0:
                    date_str = idx.strftime("%Y-%m-%d")
                    if date_str >= START_DATE:
                        result[date_str] = round(float(val), 2)

        df_recent = yf.download(ticker, period="5d", progress=False, auto_adjust=True)
        if df_recent is not None and not df_recent.empty:
            recent_close = df_recent["Close"]
            if hasattr(recent_close, "columns"):
                recent_close = recent_close.iloc[:, 0]
            for idx, val in recent_close.items():
                if val == val and float(val) > 0:
                    date_str = idx.strftime("%Y-%m-%d")
                    if date_str >= START_DATE:
                        result[date_str] = round(float(val), 2)

        if ticker.endswith(".TW"):
            stock_no = ticker.replace(".TW", "")
            now_tw = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).date()
            prev_month_dt = now_tw.replace(day=1) - datetime.timedelta(days=1)
            for dt_obj in (prev_month_dt, now_tw):
                twse_data = fetch_twse_stock_month(session, stock_no, dt_obj.year, dt_obj.month)
                if twse_data:
                    result.update(twse_data)
                time.sleep(0.2)

    except Exception as e:
        print(f"    [基準指標異常 {ticker}] {e}", flush=True)

    return dict(sorted(result.items()))


def clean_and_validate_fund_navs(merged_all, benchmarks_data):
    """
    自動偵測並清除「大盤當天波動 > 0.3%，但基金淨值卻與前一日完全一模一樣」的異常凍結重複日
    """
    twii_dict = benchmarks_data.get("加權指數", {})
    for fund_name, nav_map in merged_all.items():
        if not nav_map:
            continue
        sorted_dates = sorted(nav_map.keys())
        dates_to_remove = []

        for i in range(1, len(sorted_dates)):
            prev_d = sorted_dates[i - 1]
            curr_d = sorted_dates[i]
            if abs(nav_map[curr_d] - nav_map[prev_d]) < 1e-6:
                if prev_d in twii_dict and curr_d in twii_dict and twii_dict[prev_d] > 0:
                    twii_chg_pct = abs((twii_dict[curr_d] - twii_dict[prev_d]) / twii_dict[prev_d]) * 100
                    if twii_chg_pct > 0.3:
                        print(f"🧹 [資料清洗] 清除異常重複淨值：{fund_name} {curr_d}（同前日 {nav_map[curr_d]}，大盤波動 {twii_chg_pct:.2f}%）", flush=True)
                        dates_to_remove.append(curr_d)

        for d in dates_to_remove:
            del nav_map[d]


def save_progress(merged_all, benchmarks_data):
    clean_and_validate_fund_navs(merged_all, benchmarks_data)
    output = {
        "updated_at": (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S CST"),
        "funds": {name: dict(sorted(merged_all[name].items())) for name in FUNDS},
        "benchmarks": benchmarks_data
    }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)


def main():
    existing = load_existing_data()
    existing_funds = existing.get("funds", {})
    existing_benchmarks = existing.get("benchmarks", {})
    session = requests.Session()

    # 1. 更新大盤與 ETF 基準指標
    benchmarks_out = dict(existing_benchmarks)
    for name, ticker in BENCHMARKS.items():
        print(f"Fetching benchmark: {name} ({ticker})...", flush=True)
        benchmarks_out[name] = fetch_benchmark_history(session, ticker, existing_benchmarks.get(name, {}))

    # 2. 載入現有基金資料，若某檔基金筆數不足 300 筆（例如安聯台灣科技），透過 MoneyDJ / 鉅亨網一次秒抓完整歷史
    merged_all = {}
    for name, cfg in FUNDS.items():
        records = dict(existing_funds.get(name, {}))
        if name == "施羅德台灣樂活A":
            records = {
                d: v for d, v in records.items()
                if not (d >= "2026-04-01" and v < 45.0)
            }
        cleaned = {
            d: v for d, v in records.items()
            if cfg["min_nav"] <= v <= cfg["max_nav"]
        }

        if len(cleaned) < 300:
            print(f"Fetching full history for {name} (MoneyDJ {cfg['moneydj_id']} / Cnyes {cfg['cnyes_id']})...", flush=True)
            mdj_hist = fetch_moneydj_full_history(session, cfg["moneydj_id"], cfg["min_nav"], cfg["max_nav"])
            cnyes_hist = fetch_cnyes_full_history(session, cfg["cnyes_id"], cfg["min_nav"], cfg["max_nav"])
            cleaned.update(mdj_hist)
            cleaned.update(cnyes_hist)
            print(f"  -> {name} 歷史回補取得 {len(cleaned)} 筆", flush=True)

        merged_all[name] = cleaned

    clean_and_validate_fund_navs(merged_all, benchmarks_out)

    # 3. 依投信分組僅針對近 15 個交易日執行 SITCA 官方最新淨值補齊（避免重打歷史超時）
    corps = {}
    for name, info in FUNDS.items():
        corp_id = info["sitca_corp"]
        corps.setdefault(corp_id, {})[name] = merged_all[name]

    for corp_id, corp_funds_map in corps.items():
        print(f"Processing SITCA corp {corp_id} (近 15 交易日同步)...", flush=True)
        backfill_corp_days(session, corp_id, corp_funds_map, max_trading_days=15)
        save_progress(merged_all, benchmarks_out)
        print(f"  -> 已即時保存 {corp_id} 進度至 data.json", flush=True)

    for name in FUNDS:
        dates = sorted(merged_all[name].keys())
        if dates:
            first_d = next(iter(dates))
            last_d = dates[-1]
            print(f"  -> {name} 目前總筆數: {len(dates)} 筆 ({first_d} ~ {last_d})", flush=True)

    save_progress(merged_all, benchmarks_out)
    print("Successfully updated data.json!", flush=True)


if __name__ == "__main__":
    main()
