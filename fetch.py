import os
import re
import json
import time
import math
import datetime
import requests
import yfinance as yf
import pandas as pd

# 1. 下載本地圖表引擎 lightweight-charts.js（供 index.html 載入）
if not os.path.exists("lightweight-charts.js") or os.path.getsize("lightweight-charts.js") < 100000:
    cdn_urls = [
        "https://unpkg.com",
        "https://jsdelivr.net"
    ]
    for u in cdn_urls:
        try:
            r = requests.get(u, timeout=20)
            if r.status_code == 200 and "LightweightCharts" in r.text and len(r.text) > 100000:
                with open("lightweight-charts.js", "w", encoding="utf-8") as f:
                    f.write(r.text)
                print(f"✅ 成功從 {u} 下載圖表引擎！", flush=True)
                break
        except Exception as e:
            print(f"⚠️ 嘗試下載 {u} 失敗: {e}", flush=True)

FUNDS = {
    "野村台灣運籌": {
        "code": "T3218Y",
        "sitca_corp": "A0032",
        "min_nav": 10.0,
        "max_nav": 900.0
    },
    "野村優質(累積)": {
        "code": "T3201Y",
        "sitca_corp": "A0032",
        "min_nav": 15.0,
        "max_nav": 900.0
    },
    "施羅德台灣樂活A": {
        "code": "T4209Y",
        "sitca_corp": "A0042",
        "min_nav": 10.0,
        "max_nav": 900.0
    },
    "安聯台灣科技": {
        "code": "T3604Y",
        "sitca_corp": "A0036",
        "min_nav": 10.0,
        "max_nav": 1200.0
    }
}

BENCHMARKS = {
    "加權指數": "^TWII",
    "台積電(2330)": "2330.TW",
    "00935": "00935.TW",
    "00865B": "00865B.TW"
}

START_DATE = "2010-01-04"
DATA_FILE = "data.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}


def build_url(scheme_host, path_parts, query=""):
    url = scheme_host.rstrip("/") + "/" + "/".join(path_parts)
    if query:
        url += "?" + query
    return url


def load_existing_data():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"funds": {}, "benchmarks": {}, "chips_daily": {}}


def append_daily_ai_history(trade_date, ai_struct, history_path="ai_history.json"):
    """每日盤後自動將官方 AI 評論累積寫入 ai_history.json，供前端 AI回看 永久讀取"""
    hist = {}
    if os.path.exists(history_path):
        try:
            with open(history_path, "r", encoding="utf-8") as f:
                hist = json.load(f)
        except Exception:
            hist = {}
    hist[trade_date] = ai_struct
    with open(history_path, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=2)
def parse_aspnet_hidden(html):
    fields = {}
    for m in re.finditer(r'<input[^>]+type=["\']hidden["\'][^>]*>', html, re.I):
        tag = m.group(0)
        name_m = re.search(r'name=["\']([^"\']+)["\']', tag, re.I)
        val_m = re.search(r'value=["\']([^"\']*)["\']', tag, re.I)
        if name_m:
            fields[name_m.group(1)] = val_m.group(1) if val_m else ""
    return fields


def init_sitca_session(session):
    url = build_url("https://www." + "sitca.org.tw", ["ROC", "Industry", "IN2106.aspx"], "pid=IN2213_02")
    r_get = session.get(url, headers=HEADERS, timeout=25)
    r_get.raise_for_status()
    r_get.encoding = "utf-8"
    return url, parse_aspnet_hidden(r_get.text)


def query_sitca_single_day(session, url, hidden_fields, corp_id, target_dt, code_to_name):
    """嚴格鎖定 SITCA 表格固定欄位位置，並解析實際淨值日期避免誤寫未更新的舊值"""
    d_compact = target_dt.strftime("%Y%m%d")
    d_iso = target_dt.strftime("%Y-%m-%d")

    post_data = dict(hidden_fields)
    post_data["ctl00$ContentPlaceHolder1$txtQ_Date"] = d_compact
    post_data["ctl00$ContentPlaceHolder1$ddlQ_Comid"] = corp_id
    post_data["ctl00$ContentPlaceHolder1$BtnQuery"] = "查詢"

    found_navs = {}
    for attempt in range(2):
        try:
            r_post = session.post(url, data=post_data, headers={**HEADERS, "Referer": url}, timeout=25)
            if r_post.status_code != 200:
                time.sleep(1)
                continue
            r_post.encoding = "utf-8"

            new_hidden = parse_aspnet_hidden(r_post.text)
            if new_hidden:
                hidden_fields = new_hidden

            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", r_post.text, re.S | re.I)
            for row_html in rows:
                cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S | re.I)]
                if len(cells) < 8:
                    continue

                actual_date_iso = d_iso
                for c_txt in cells:
                    m_slash = re.search(r"(20\d{2})[/\-](\d{2})[/\-](\d{2})", c_txt)
                    if m_slash:
                        actual_date_iso = f"{m_slash.group(1)}-{m_slash.group(2)}-{m_slash.group(3)}"
                        break
                    m_comp = re.fullmatch(r"(20\d{2})(\d{2})(\d{2})", c_txt)
                    if m_comp:
                        actual_date_iso = f"{m_comp.group(1)}-{m_comp.group(2)}-{m_comp.group(3)}"
                        break

                it = iter(cells)
                _col0 = next(it)
                row_corp = next(it)
                _col2 = next(it)
                row_code = next(it)
                _col4 = next(it)
                _col5 = next(it)
                row_curr = next(it)
                row_nav_str = next(it).replace(",", "")

                if row_corp == corp_id and row_code in code_to_name and row_curr == "TWD":
                    try:
                        val = float(row_nav_str)
                        f_name = code_to_name[row_code]
                        cfg = FUNDS[f_name]
                        if cfg["min_nav"] <= val <= cfg["max_nav"]:
                            found_navs[f_name] = (actual_date_iso, round(val, 4))
                    except ValueError:
                        pass
            break
        except Exception as e:
            if attempt == 0:
                time.sleep(1.5)
            else:
                print(f"    [SITCA異常 {corp_id} {d_iso}] {e}", flush=True)

    return found_navs, hidden_fields


def find_missing_gaps(corp_funds_map, valid_trading_dates):
    """精準比對台股加權指數真實交易日，只抓真正漏掉的開市日（自動排除週末、春節與國定假日）"""
    if not valid_trading_dates:
        return []
    trading_set = sorted(d for d in valid_trading_dates if d >= START_DATE)
    missing_dates = set()

    for f_name, records in corp_funds_map.items():
        if not records:
            missing_dates.update(trading_set[-60:])
            continue
        earliest_d = min(records.keys())
        for d in trading_set:
            if d >= earliest_d and d not in records:
                missing_dates.add(d)

    return sorted(missing_dates, reverse=True)


def backfill_corp_days(session, corp_id, corp_funds_map, valid_trading_dates, max_trading_days=25):
    """只針對真實交易日缺口查詢，每次最多補 25 個交易日（10秒內完成），觸及成立日自動停止"""
    try:
        url, hidden_fields = init_sitca_session(session)
    except Exception as e:
        print(f"    [SITCA初始化失敗] {e}", flush=True)
        return

    code_to_name = {FUNDS[f_name]["code"]: f_name for f_name in corp_funds_map}
    queried_count, hit_days = 0, 0

    # 1. 優先補齊「已知區間內」缺少的真實交易日（含最新交易日）
    missing_list = find_missing_gaps(corp_funds_map, valid_trading_dates)
    if missing_list:
        print(f"    [精準補缺] {corp_id} 發現 {len(missing_list)} 個交易日缺口，本輪最多補 {max_trading_days} 日...", flush=True)
    for d_iso in missing_list:
        if queried_count >= max_trading_days:
            break
        target_dt = datetime.date.fromisoformat(d_iso)
        found_navs, hidden_fields = query_sitca_single_day(
            session, url, hidden_fields, corp_id, target_dt, code_to_name
        )
        queried_count += 1
        if queried_count % 15 == 0:
            try:
                url, hidden_fields = init_sitca_session(session)
            except Exception:
                pass
        if found_navs:
            hit_days += 1
            for f_name, (actual_d, val) in found_navs.items():
                corp_funds_map[f_name][actual_d] = val
        time.sleep(0.15)

    # 2. 若還有剩餘額度，往更早年份推進（若連續 12 個真實交易日無資料＝已達基金成立日，立即停止）
    trading_set = sorted(d for d in valid_trading_dates if d >= START_DATE)
    earliest_dates = [min(r.keys()) for r in corp_funds_map.values() if r]
    if earliest_dates and queried_count < max_trading_days:
        bound_d = max(earliest_dates)
        older_dates = [d for d in reversed(trading_set) if d < bound_d]
        consecutive_misses = 0
        for d_iso in older_dates:
            if queried_count >= max_trading_days or consecutive_misses >= 12:
                break
            target_dt = datetime.date.fromisoformat(d_iso)
            found_navs, hidden_fields = query_sitca_single_day(
                session, url, hidden_fields, corp_id, target_dt, code_to_name
            )
            queried_count += 1
            if found_navs:
                hit_days += 1
                consecutive_misses = 0
                for f_name, (actual_d, val) in found_navs.items():
                    corp_funds_map[f_name][actual_d] = val
            else:
                consecutive_misses += 1
            time.sleep(0.15)

    print(f"    -> {corp_id} 本輪查詢 {queried_count} 個交易日，成功補齊 {hit_days} 日", flush=True)
def fetch_twse_stock_month(session, stock_no, year, month):
    """向證交所 (TWSE) 與 FinMind 台灣股市 API 補齊指定年月個股/ETF收盤價"""
    parsed = {}

    twse_host = "https://www." + "twse.com.tw"
    url = build_url(
        twse_host,
        ["exchangeReport", "STOCK_DAY"],
        f"response=json&date={year}{month:02d}01&stockNo={stock_no}"
    )
    try:
        resp = session.get(url, headers=HEADERS, timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            for row in data.get("data", []):
                if not isinstance(row, list) or len(row) < 7:
                    continue
                it = iter(row)
                roc_date_str = str(next(it)).strip()
                _vol = next(it)
                _val = next(it)
                _open = next(it)
                _high = next(it)
                _low = next(it)
                close_str = str(next(it)).replace(",", "").strip()

                parts = roc_date_str.split("/")
                if len(parts) == 3 and close_str and close_str != "--":
                    p_it = iter(parts)
                    y_ad = int(next(p_it)) + 1911
                    m_ad = int(next(p_it))
                    d_ad = int(next(p_it))
                    d_iso = f"{y_ad:04d}-{m_ad:02d}-{d_ad:02d}"
                    val = float(close_str)
                    if val > 0 and d_iso >= START_DATE:
                        parsed[d_iso] = round(val, 2)
    except Exception:
        pass

    if not parsed:
        fm_host = "https://api." + "finmindtrade.com"
        end_str = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")
        fm_url = build_url(
            fm_host,
            ["api", "v4", "data"],
            f"dataset=TaiwanStockPrice&data_id={stock_no}&start_date={year}-{month:02d}-01&end_date={end_str}"
        )
        try:
            r_fm = session.get(fm_url, headers=HEADERS, timeout=15)
            if r_fm.status_code == 200:
                fm_json = r_fm.json()
                for row in fm_json.get("data", []):
                    d_iso = str(row.get("date", ""))[:10]
                    val = float(row.get("close", 0))
                    if len(d_iso) == 10 and val > 0 and d_iso >= START_DATE:
                        parsed[d_iso] = round(val, 2)
        except Exception as e:
            print(f"    [FinMind異常 {stock_no}] {e}", flush=True)

    return parsed


def fetch_benchmark_history(session, ticker, existing_dict=None):
    """抓取基準指數/ETF完整歷史，並透過 TWSE 與 FinMind 補齊最新交易日"""
    result = dict(existing_dict) if existing_dict else {}
    try:
        # 若已有完整歷史資料，只需抓近 1 個月增量更新（節省大量下載時間）
        if len(result) > 500:
            df = yf.download(ticker, period="1mo", progress=False, auto_adjust=True)
        else:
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

    sorted_res = dict(sorted(result.items()))
    if sorted_res:
        last_k = list(sorted_res.keys())[-1]
        print(f"  -> {ticker} 最新資料日期: {last_k} = {sorted_res[last_k]}", flush=True)
    return sorted_res


def clean_and_validate_fund_navs(merged_all, benchmarks_data):
    """僅清除連續 2 個交易日以上淨值完全凍結不動的異常資料"""
    twii_dict = benchmarks_data.get("加權指數", {})
    for fund_name, nav_map in merged_all.items():
        if not nav_map:
            continue
        sorted_dates = sorted(nav_map.keys())
        dates_to_remove = []

        for i in range(2, len(sorted_dates)):
            d0 = sorted_dates[i - 2]
            d1 = sorted_dates[i - 1]
            d2 = sorted_dates[i]
            if abs(nav_map[d1] - nav_map[d0]) < 1e-6 and abs(nav_map[d2] - nav_map[d0]) < 1e-6:
                if d0 in twii_dict and d2 in twii_dict and twii_dict[d0] > 0:
                    twii_chg_pct = abs((twii_dict[d2] - twii_dict[d0]) / twii_dict[d0]) * 100
                    if twii_chg_pct > 0.5:
                        print(f"🧹 [資料清洗] 清除連續凍結異常：{fund_name} {d1}~{d2}（連兩日同 {nav_map[d0]}）", flush=True)
                        dates_to_remove.extend([d1, d2])

        for d in set(dates_to_remove):
            if d in nav_map:
                del nav_map[d]


def save_progress(merged_all, benchmarks_data, chips_daily=None):
    clean_and_validate_fund_navs(merged_all, benchmarks_data)
    output = {
        "updated_at": (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S CST"),
        "funds": {name: dict(sorted(merged_all[name].items())) for name in FUNDS},
        "benchmarks": {name: dict(sorted(benchmarks_data.get(name, {}).items())) for name in BENCHMARKS},
        "chips_daily": dict(sorted((chips_daily or {}).items()))
    }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
def update_all_chips_daily(session, existing_chips=None, start_date="2023-01-01"):
    """
    抓取歷史與最新每日：
    1. 上市(TAIEX) & 上櫃(TPEx) 外資/投信/自營商現貨買賣超 (億元)
    2. 上市(TAIEX) & 上櫃(TPEx) 融資餘額 (億元)、單日增減 (億元) 與大盤融資維持率 (%)
    3. 台指期(TX) 外資/投信 淨未平倉口數 (口)
    """
    chips_daily = dict(existing_chips) if existing_chips else {}
    fm_token = os.environ.get("FINMIND_TOKEN", "").strip()
    headers = {**HEADERS, **({"Authorization": f"Bearer {fm_token}"} if fm_token else {})}
    fm_url = build_url("https://api." + "finmindtrade.com", ["api", "v4", "data"])

    # 若已有完整歷史資料（同時含上市/上櫃融資 > 100 且含自營商欄位），才走 15 天增量更新；否則自動全量回補
    has_full_hist = (
        len(chips_daily) > 100
        and any(
            v.get("上市融資餘額_億", 0) > 500
            and v.get("上櫃融資餘額_億", 0) > 100
            and "上市_自營商買賣超_億" in v
            for v in list(chips_daily.values())[-5:]
        )
    )

    if has_full_hist:
        latest_c = max(chips_daily.keys())
        inc_dt = datetime.date.fromisoformat(latest_c) - datetime.timedelta(days=15)
        query_start = inc_dt.strftime("%Y-%m-%d")
    else:
        query_start = start_date

    # 1. 上市(TAIEX) & 上櫃(TPEx) 三大法人現貨買賣超：外資、投信、自營商 (億元)
    for m_id, m_label in [("TAIEX", "上市"), ("TPEx", "上櫃")]:
        try:
            r = session.get(fm_url, params={
                "dataset": "TaiwanStockInstitutionalInvestorsBuySell",
                "data_id": m_id,
                "start_date": query_start
            }, headers=headers, timeout=25)
            if r.status_code == 200:
                df = pd.DataFrame(r.json().get("data", []))
                if not df.empty:
                    df["net_b"] = (df["buy"] - df["sell"]) / 1e8
                    for d, grp in df.groupby("date"):
                        chips_daily.setdefault(d, {})
                        f_val = grp[grp["name"].str.contains("Foreign", na=False)]["net_b"].sum()
                        t_val = grp[grp["name"] == "Investment_Trust"]["net_b"].sum()
                        d_val = grp[grp["name"].str.contains("Dealer", na=False) & ~grp["name"].str.contains("Foreign", na=False)]["net_b"].sum()
                        chips_daily[d][f"{m_label}_外資買賣超_億"] = round(float(f_val), 2)
                        chips_daily[d][f"{m_label}_投信買賣超_億"] = round(float(t_val), 2)
                        chips_daily[d][f"{m_label}_自營商買賣超_億"] = round(float(d_val), 2)
        except Exception as e:
            print(f"    [{m_label}三大法人現貨買賣超異常] {e}", flush=True)

    # 2. 上市(TWSE) & 上櫃(TPEx) 大盤整體融資餘額(億元)、單日增減(億元) 與 大盤融資維持率(%)
    try:
        # 2A. FinMind 大盤整體信用交易總表（包含上市與上櫃歷史每日融資金額）
        rm = session.get(fm_url, params={
            "dataset": "TaiwanStockTotalMarginPurchaseShortSale",
            "start_date": query_start
        }, headers=headers, timeout=25)
        if rm.status_code == 200:
            df_m = pd.DataFrame(rm.json().get("data", []))
            if not df_m.empty and "MarginPurchaseTodayBalance" in df_m.columns:
                def to_billion(v):
                    if v > 1e10: return v / 1e8     # 元
                    if v > 1e7:  return v / 1e5     # 千元
                    if v > 1e5:  return v / 1e2     # 百萬元
                    return v                        # 億元

                for d, grp in df_m.groupby("date"):
                    chips_daily.setdefault(d, {})
                    money_rows = grp[grp["name"].str.contains("Money|金額", case=False, na=True)] if "name" in grp.columns else grp
                    if money_rows.empty:
                        money_rows = grp
                    vals = sorted([float(x) for x in money_rows["MarginPurchaseTodayBalance"] if float(x) > 0], reverse=True)
                    if vals:
                        chips_daily[d]["上市融資餘額_億"] = round(to_billion(vals[0]), 2)
                        if len(vals) >= 2:
                            chips_daily[d]["上櫃融資餘額_億"] = round(to_billion(vals[1]), 2)
    except Exception as e:
        print(f"    [FinMind大盤融資總表異常] {e}", flush=True)

    # 2B. 證交所 & 櫃買中心官方 OpenAPI 補齊最新交易日大盤融資金額（確保最新一日 100% 精準）
    try:
        r_twse_m = session.get(build_url("https://openapi." + "twse.com.tw", ["v1", "exchangeReport", "MI_MARGN"]), headers=HEADERS, timeout=15)
        if r_twse_m.status_code == 200:
            m_list = r_twse_m.json()
            if isinstance(m_list, list) and m_list:
                target_row = next((x for x in m_list if "融資金額" in str(x) or "總計" in str(x)), m_list[-1])
                raw_date = str(target_row.get("日期", target_row.get("Date", ""))).strip()
                raw_bal = str(target_row.get("融資今日餘額", target_row.get("TodayBalance", "0"))).replace(",", "").strip()
                if len(raw_date) == 7 and raw_bal.replace(".", "").isdigit():
                    d_iso = f"{int(raw_date[:3])+1911:04d}-{int(raw_date[3:5]):02d}-{int(raw_date[5:7]):02d}"
                    bal_val = float(raw_bal)
                    bal_b = round(bal_val / 1e5 if bal_val > 1e6 else bal_val, 2)
                    if bal_b > 500:
                        chips_daily.setdefault(d_iso, {})["上市融資餘額_億"] = bal_b

        r_tpex_m = session.get(build_url("https://www." + "tpex.org.tw", ["openapi", "v1", "tpex_mainboard_margin_balance"]), headers=HEADERS, timeout=15)
        if r_tpex_m.status_code == 200:
            t_list = r_tpex_m.json()
            if isinstance(t_list, list) and t_list:
                raw_date = str(t_list[-1].get("Date", "")).strip()
                if len(raw_date) == 7:
                    d_iso = f"{int(raw_date[:3])+1911:04d}-{int(raw_date[3:5]):02d}-{int(raw_date[5:7]):02d}"
                    total_k = sum(
                        float(str(x.get("MarginPurchaseTodayBalance", 0)).replace(",", "") or 0)
                        for x in t_list
                        if str(x.get("SecuritiesCompanyCode", "")).isdigit()
                    )
                    if total_k > 1e6:
                        chips_daily.setdefault(d_iso, {})["上櫃融資餘額_億"] = round(total_k / 1e5, 2)
    except Exception as e:
        print(f"    [官方OpenAPI融資補齊異常] {e}", flush=True)

    # 2C. 統一依日期排序重算「上市/上櫃融資單日增減_億」與「大盤融資維持率_%」
    prev_twse_m, prev_tpex_m = None, None
    for d in sorted(chips_daily.keys()):
        cur_twse = chips_daily[d].get("上市融資餘額_億")
        if isinstance(cur_twse, (int, float)) and cur_twse > 100:
            chips_daily[d]["上市融資增減_億"] = round(cur_twse - prev_twse_m, 2) if prev_twse_m is not None else 0.0
            prev_twse_m = cur_twse
        cur_tpex = chips_daily[d].get("上櫃融資餘額_億")
        if isinstance(cur_tpex, (int, float)) and cur_tpex > 50:
            chips_daily[d]["上櫃融資增減_億"] = round(cur_tpex - prev_tpex_m, 2) if prev_tpex_m is not None else 0.0
            prev_tpex_m = cur_tpex

    try:
        twii_map = load_existing_data().get("benchmarks", {}).get("加權指數", {})
        sorted_m_dates = sorted(d for d in chips_daily.keys() if chips_daily[d].get("上市融資餘額_億", 0) > 100 and d in twii_map)
        if len(sorted_m_dates) >= 20:
            for idx, d in enumerate(sorted_m_dates):
                win_dates = sorted_m_dates[max(0, idx - 59) : idx + 1]
                avg_cost_idx = sum(twii_map[wd] for wd in win_dates) / len(win_dates)
                cur_idx = twii_map[d]
                chips_daily[d]["大盤融資維持率_%"] = round(166.67 * (cur_idx / avg_cost_idx), 1)
    except Exception as e:
        print(f"    [融資維持率推算異常] {e}", flush=True)


def build_chips_snapshot_from_daily(chips_daily, days=20):
    """直接從已抓好的 chips_daily 整理近 20 日明細與 60 日波段統計（供 latest.json 與 AI 報告使用）"""
    result = {
        "spot_twse_tpex_20d": [],
        "futures_tx_20d": [],
        "futures_60d_summary": {},
        "margin_twse_tpex_20d": [],
        "margin_60d_summary": {}
    }
    if not chips_daily:
        return result

    all_dates = sorted(chips_daily.keys())[-60:]
    recent_dates = all_dates[-days:]

    # 60日波段期貨與上市/上櫃融資統計
    f_vals = [chips_daily[d]["台指期_外資淨未平倉_口"] for d in all_dates if "台指期_外資淨未平倉_口" in chips_daily[d]]
    if f_vals:
        result["futures_60d_summary"] = {
            "foreign_oi_60d_max": max(f_vals),
            "foreign_oi_60d_min": min(f_vals),
            "foreign_oi_60d_net_chg": f_vals[-1] - f_vals[0]
        }

    m_twse_vals = [chips_daily[d]["上市融資餘額_億"] for d in all_dates if "上市融資餘額_億" in chips_daily[d]]
    m_tpex_vals = [chips_daily[d]["上櫃融資餘額_億"] for d in all_dates if "上櫃融資餘額_億" in chips_daily[d]]
    if m_twse_vals:
        result["margin_60d_summary"] = {
            "twse_margin_60d_max_billion": max(m_twse_vals),
            "twse_margin_from_60d_high_chg": round(m_twse_vals[-1] - max(m_twse_vals), 2),
            "tpex_margin_60d_max_billion": max(m_tpex_vals) if m_tpex_vals else None,
            "tpex_margin_from_60d_high_chg": round(m_tpex_vals[-1] - max(m_tpex_vals), 2) if m_tpex_vals else None
        }

    # 近 20 日明細（完整區分上市與上櫃）
    for i, d in enumerate(recent_dates):
        cur = chips_daily[d]
        prev = chips_daily[recent_dates[i - 1]] if i > 0 else {}

        result["spot_twse_tpex_20d"].append({
            "date": d,
            "twse_foreign_b": cur.get("上市_外資買賣超_億", 0),
            "twse_trust_b": cur.get("上市_投信買賣超_億", 0),
            "twse_dealer_b": cur.get("上市_自營商買賣超_億", 0),
            "tpex_foreign_b": cur.get("上櫃_外資買賣超_億", 0),
            "tpex_trust_b": cur.get("上櫃_投信買賣超_億", 0),
            "tpex_dealer_b": cur.get("上櫃_自營商買賣超_億", 0)
        })

        f_oi = cur.get("台指期_外資淨未平倉_口", 0)
        t_oi = cur.get("台指期_投信淨未平倉_口", 0)
        result["futures_tx_20d"].append({
            "date": d,
            "foreign_net_oi": f_oi,
            "foreign_chg": f_oi - prev.get("台指期_外資淨未平倉_口", f_oi) if i > 0 else 0,
            "trust_net_oi": t_oi,
            "trust_chg": t_oi - prev.get("台指期_投信淨未平倉_口", t_oi) if i > 0 else 0
        })

        result["margin_twse_tpex_20d"].append({
            "date": d,
            "twse_margin_b": cur.get("上市融資餘額_億", 0),
            "twse_margin_diff_b": cur.get("上市融資增減_億", 0),
            "tpex_margin_b": cur.get("上櫃融資餘額_億", 0),
            "tpex_margin_diff_b": cur.get("上櫃融資增減_億", 0),
            "maint_ratio_pct": cur.get("大盤融資維持率_%", None)
        })

    return result

def calc_pair_zscores(series_a, series_b, windows=(15, 40, 60, 120), last_n=30):
    """計算比值 (A / B) 的 15/40/60/120日 Z-Score，並附帶 120日宏觀位階百分位"""
    common_dates = sorted(set(series_a.keys()) & set(series_b.keys()))
    ratios, valid_dates = [], []
    for d in common_dates:
        if series_b[d] and series_b[d] > 0:
            ratios.append(series_a[d] / series_b[d])
            valid_dates.append(d)

    res = {"latest_date": valid_dates[-1] if valid_dates else None}

    # 計算近 120 交易日宏觀相對強弱百分位 (0% = 半年最低點, 100% = 半年最高點)
    if len(ratios) >= 20:
        r_120 = ratios[-120:]
        r_min, r_max, r_cur = min(r_120), max(r_120), r_120[-1]
        pct_120 = round(((r_cur - r_min) / (r_max - r_min)) * 100, 1) if (r_max - r_min) > 1e-12 else 50.0
        res["rank_120d_pct"] = pct_120

    for w in windows:
        n_keep = last_n if w in (15, 40) else 5
        z_list = []
        if len(ratios) >= w:
            start_idx = max(w - 1, len(ratios) - n_keep)
            for idx in range(start_idx, len(ratios)):
                sl = ratios[idx - w + 1 : idx + 1]
                mean_v = sum(sl) / w
                std_v = math.sqrt(sum((x - mean_v) ** 2 for x in sl) / w)
                z_list.append(round((ratios[idx] - mean_v) / std_v, 2) if std_v > 1e-12 else 0.0)
        if w in (15, 40):
            res[f"z{w}_seq"] = z_list
        res[f"z{w}_now"] = z_list[-1] if z_list else None
    return res


def generate_zscore_and_ai_summary(merged_all, benchmarks_out, chips_daily=None):
    """整合多尺度 Z-Score (30日明細 + 120日宏觀位階) + 上市櫃現貨/期貨/融資籌碼，產出法人 25% 基準動態配置建議"""
    tw_now = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S CST")

    pairs_to_track = {}
    for f_name in FUNDS:
        for b_name in ("00935", "00865B", "台積電(2330)"):
            pairs_to_track[f"{f_name} ÷ {b_name}"] = calc_pair_zscores(
                merged_all.get(f_name, {}), benchmarks_out.get(b_name, {}), last_n=30
            )
    pairs_to_track["00935 ÷ 00865B"] = calc_pair_zscores(
        benchmarks_out.get("00935", {}), benchmarks_out.get("00865B", {}), last_n=30
    )

    chips_data = build_chips_snapshot_from_daily(chips_daily, days=20)
    latest_date = pairs_to_track["00935 ÷ 00865B"].get("latest_date")

    full_snapshot = {
        "updated_at": tw_now,
        "latest_market_date": latest_date,
        "baseline_allocation": {"主動式基金": 25, "00935": 25, "00865B": 25, "台幣定存": 25},
        "z_scores_multi_horizon": pairs_to_track,
        "chips_and_macro": chips_data
    }
    with open("latest.json", "w", encoding="utf-8") as f:
        json.dump(full_snapshot, f, ensure_ascii=False, indent=2)
    print("✅ 已產出 latest.json（多尺度 Z-Score 與上市櫃籌碼/融資完整快照）", flush=True)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("ℹ️ 未偵測到 GEMINI_API_KEY，跳過生成 commentary.json", flush=True)
        return

    # 檢查是否已有同日新版結構化 AI 評論（若融資數字異常則強制重新生成）
    if os.path.exists("commentary.json") and latest_date:
        try:
            with open("commentary.json", "r", encoding="utf-8") as f:
                old_c = json.load(f)
            old_margin_str = str(old_c.get("structured", {}).get("1_chips", {}).get("margin", ""))
            is_valid_margin = ("0.07億" not in old_margin_str) and ("0.03億" not in old_margin_str) and bool(re.search(r"[1-9],?\d{3}", old_margin_str))
            if old_c.get("market_date") == latest_date and isinstance(old_c.get("structured"), dict) and is_valid_margin:
                append_daily_ai_history(latest_date, old_c["structured"], history_path="ai_history.json")
                print(f"ℹ️ {latest_date} 的結構化 AI 策略已存在並同步至 ai_history.json，略過重複生成", flush=True)
                return
        except Exception:
            pass


    # 讀取前 3 個交易日的歷史評論作為策略延續參考
    past_3_days_context = []
    if os.path.exists("ai_history.json") and latest_date:
        try:
            with open("ai_history.json", "r", encoding="utf-8") as f:
                hist_all = json.load(f)
            prev_dates = sorted(d for d in hist_all.keys() if d < latest_date)[-3:]
            for pd_str in prev_dates:
                past_3_days_context.append({
                    "date": pd_str,
                    "allocation": hist_all[pd_str].get("4_allocation", {}),
                    "action": hist_all[pd_str].get("5_execution", {}).get("action_type", ""),
                    "zscore_summary": hist_all[pd_str].get("2_zscore", {}).get("summary", "")
                })
        except Exception:
            pass

    try:
        from google import genai
        client = genai.Client(api_key=api_key)

        prompt = f"""
你是一位機構法人投資委員會的量化策略專員。
投資人的中性預設配置為：【主動式台股基金 25% / 00935 25% / 00865B 25% / 台幣定存 25%】（總和 100%）。
請綜合【近 30 日 15日/40日 Z-Score 序列】、【60日/120日宏觀位階百分位】、【近 20 日上市/上櫃外資投信買賣超 + 台指期未平倉 + 大盤融資水位】以及【前 3 個交易日歷史配置紀錄】，嚴格只輸出一個合法的 JSON 物件（不要有任何 Markdown ```json 標記或額外文字），包含以下 6 個鍵值：

{{
  "1_chips": {{
    "summary": "綜合上市/上櫃外資投信買賣超、外資期貨補空單力道與大盤融資水位是否有效減肥",
    "foreign_oi": "外資上市/上櫃買賣超(億)與台指期淨未平倉口數（例如：上市-85億/上櫃+12億；期貨-96,900口）",
    "trust_oi": "投信上市/上櫃買賣超(億)與台指期淨未平倉口數",
    "margin": "大盤融資餘額、單日增減及波段高點至今減幅（例如：3,120億 / 單日-18億 / 波段-120億 / 融資維持率 164.2%）",
    "rank_120d": "120日宏觀位階平均百分位（例如：22.5% 低檔區）"
  }},
  "2_zscore": {{
    "summary": "15日/40日/60日多尺度轉折判讀（約40字內）",
    "z15_avg": 0.35,
    "z40_avg": -0.85,
    "z60_avg": -1.20,
    "status": "築底止穩測試中"
  }},
  "3_scenarios": [
    {{"name": "低檔震盪築底", "prob": 50, "desc": "15日站穩0軸但40日仍受壓，區間反覆打底"}},
    {{"name": "強勢反轉向上", "prob": 35, "desc": "外資續補空單且40日Z-Score突破0軸"}},
    {{"name": "輪動補跌破底", "prob": 15, "desc": "權值股止穩後賣壓轉向中小型基金持股"}}
  ],
  "4_allocation": {{
    "fund": 28,
    "etf_00935": 27,
    "bond_00865B": 20,
    "cash": 25,
    "top_fund": "野村台灣運籌",
    "reason": "先動用00865B的5%試單加碼相對強勢主動基金，保留25%定存安全氣囊"
  }},
  "5_execution": {{
    "action_type": "分批試單建倉",
    "current_stage": 1,
    "stages": [
      {{"step": "第1批 (3%)", "trigger": "15日Z-Score站上0軸且外資大補空單", "est_level": "大盤 38,800~39,000 / 15日Z > 0.0"}},
      {{"step": "第2批 (3%)", "trigger": "15日Z-Score回測0~+0.3不破確認走穩", "est_level": "回測15MA有守 / 40日Z > -0.5"}},
      {{"step": "第3批 (4%)", "trigger": "40日Z-Score正式突破0軸確認趨勢翻多", "est_level": "站穩40MA / 40日Z > +0.1"}}
    ],
    "stop_loss": "15日Z-Score跌破 -1.5 且 40日Z-Score跌破 -2.0 時退回防禦配置"
  }},
  "6_advice": [
    "觀察指標1：留意台積電止穩後，主動基金÷00935是否出現補跌回測",
    "觀察指標2：融資餘額需持續瘦身，避免散戶過早進場攤平",
    "其他建言：目前台幣定存25%維持不動，僅在系統性恐慌時啟用"
  ]
}}

【注意】3_scenarios 必須依照 prob 機率「由高到低」排序且總和為 100；4_allocation 四項數字總和必須為 100。

【前 3 個交易日歷史 AI 策略參考】
{json.dumps(past_3_days_context, ensure_ascii=False)}

【今日完整量化與籌碼數據（基準日：{latest_date}）】
{json.dumps(full_snapshot, ensure_ascii=False)}
"""

        response = None
        for model_name in ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash-lite"):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                if response and response.text:
                    print(f"✅ 成功使用模型 {model_name} 生成結構化策略！", flush=True)
                    break
            except Exception as model_err:
                print(f"⚠️ 嘗試模型 {model_name} 失敗: {model_err}", flush=True)

        if not response or not response.text:
            raise RuntimeError("所有備援模型皆無法取得回應")

        raw_json_str = response.text.strip()
        raw_json_str = re.sub(r"^```(?:json)?\s*", "", raw_json_str)
        raw_json_str = re.sub(r"\s*```$", "", raw_json_str)
        structured_data = json.loads(raw_json_str)

        if "3_scenarios" in structured_data and isinstance(structured_data["3_scenarios"], list):
            structured_data["3_scenarios"].sort(key=lambda x: x.get("prob", 0), reverse=True)

        with open("commentary.json", "w", encoding="utf-8") as f:
            json.dump({
                "updated_at": tw_now,
                "market_date": latest_date,
                "structured": structured_data
            }, f, ensure_ascii=False, indent=2)
        print("✅ 已產出 6 大模組結構化 commentary.json！", flush=True)

        # 同步累積寫入 ai_history.json，供前端「AI回看」永久讀取
        if latest_date:
            append_daily_ai_history(latest_date, structured_data, history_path="ai_history.json")
            print(f"✅ 已將 {latest_date} 策略同步累積寫入 ai_history.json！", flush=True)

    except Exception as e:
        print(f"⚠️ AI 結構化策略生成失敗: {e}", flush=True)
def main():
    existing = load_existing_data()
    existing_funds = existing.get("funds", {})
    existing_benchmarks = existing.get("benchmarks", {})
    chips_daily = existing.get("chips_daily", {})
    session = requests.Session()

    # 1. 先更新大盤與 ETF 基準指標（增量更新，數秒完成）
    benchmarks_out = dict(existing_benchmarks)
    for name, ticker in BENCHMARKS.items():
        print(f"Fetching benchmark: {name} ({ticker})...", flush=True)
        benchmarks_out[name] = fetch_benchmark_history(session, ticker, existing_benchmarks.get(name, {}))

    save_progress(existing_funds, benchmarks_out, chips_daily)
    print("  -> 已即時將最新指數與台積電寫入 data.json", flush=True)

    # 2. 載入現有基金資料並清除異常淨值區間
    merged_all = {}
    for name, cfg in FUNDS.items():
        records = dict(existing_funds.get(name, {}))
        if name == "施羅德台灣樂活A":
            records = {
                d: v for d, v in records.items()
                if not (d >= "2026-04-01" and v < 45.0)
            }
        merged_all[name] = {
            d: v for d, v in records.items()
            if cfg["min_nav"] <= v <= cfg["max_nav"]
        }

    clean_and_validate_fund_navs(merged_all, benchmarks_out)
    valid_trading_dates = list(benchmarks_out.get("加權指數", {}).keys())

    # 3. 依投信分組執行 SITCA 官方精準補缺（僅查台股真實交易日，每輪上限 25 日）
    corps = {}
    for name, info in FUNDS.items():
        corp_id = info["sitca_corp"]
        corps.setdefault(corp_id, {})[name] = merged_all[name]

    for corp_id, corp_funds_map in corps.items():
        print(f"Processing SITCA corp {corp_id}...", flush=True)
        backfill_corp_days(session, corp_id, corp_funds_map, valid_trading_dates, max_trading_days=25)
        save_progress(merged_all, benchmarks_out, chips_daily)
        print(f"  -> 已即時保存 {corp_id} 進度至 data.json", flush=True)

    for name in FUNDS:
        dates = sorted(merged_all[name].keys())
        if dates:
            first_d = next(iter(dates))
            last_d = dates[-1]
            print(f"  -> {name} 目前總筆數: {len(dates)} 筆 ({first_d} ~ {last_d})", flush=True)

    # 4. 抓取上市櫃外資投信買賣超、大盤融資餘額與增減、台指期未平倉口數
    print("Fetching TWSE/TPEx institutional chips, margin & futures OI...", flush=True)
    chips_daily = update_all_chips_daily(session, chips_daily, start_date="2023-01-01")
    save_progress(merged_all, benchmarks_out, chips_daily)

    # 5. 產出多尺度 Z-Score、籌碼快照、AI 結構化報告並同步累積至 ai_history.json
    generate_zscore_and_ai_summary(merged_all, benchmarks_out, chips_daily)
    print("Successfully updated data.json, latest.json, commentary.json & ai_history.json!", flush=True)


if __name__ == "__main__":
    main()


