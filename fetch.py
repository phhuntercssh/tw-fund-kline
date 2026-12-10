import datetime
import json
import math
import os
import re
import time
import pandas as pd
import requests
import yfinance as yf

# 1. 下載本地圖表引擎 lightweight-charts.js（供 index.html 載入）
if (
    not os.path.exists("lightweight-charts.js")
    or os.path.getsize("lightweight-charts.js") < 100000
):
  cdn_urls = [
      "https://unpkg.com",
      "https://jsdelivr.net",
  ]
  for u in cdn_urls:
    try:
      r = requests.get(u, timeout=20)
      if (
          r.status_code == 200
          and "LightweightCharts" in r.text
          and len(r.text) > 100000
      ):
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
        "max_nav": 900.0,
    },
    "野村優質(累積)": {
        "code": "T3201Y",
        "sitca_corp": "A0032",
        "min_nav": 15.0,
        "max_nav": 900.0,
    },
    "施羅德台灣樂活A": {
        "code": "T4209Y",
        "sitca_corp": "A0042",
        "min_nav": 10.0,
        "max_nav": 900.0,
    },
    "安聯台灣科技": {
        "code": "T3604Y",
        "sitca_corp": "A0036",
        "min_nav": 10.0,
        "max_nav": 1200.0,
    },
}

BENCHMARKS = {
    "加權指數": "^TWII",
    "台積電(2330)": "2330.TW",
    "00935": "00935.TW",
    "00981A": "00981A.TW",
    "00865B": "00865B.TW",
}

START_DATE = "2010-01-04"
DATA_FILE = "data.json"
RAW_FILE = "market_raw.json"
HISTORY_FILE = "ai_history.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML,"
        " like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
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


def append_daily_ai_history(
    trade_date, ai_struct, history_path=HISTORY_FILE
):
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
# ==========================================
# 程式框 2 / 6：SITCA 投信投顧公會淨值查詢與缺口回補
# ==========================================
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
  url = build_url(
      "https://www." + "sitca.org.tw",
      ["ROC", "Industry", "IN2106.aspx"],
      "pid=IN2213_02",
  )
  r_get = session.get(url, headers=HEADERS, timeout=25)
  r_get.raise_for_status()
  r_get.encoding = "utf-8"
  return url, parse_aspnet_hidden(r_get.text)


def query_sitca_single_day(
    session, url, hidden_fields, corp_id, target_dt, code_to_name
):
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
      r_post = session.post(
          url, data=post_data, headers={**HEADERS, "Referer": url}, timeout=25
      )
      if r_post.status_code != 200:
        time.sleep(1)
        continue
      r_post.encoding = "utf-8"

      new_hidden = parse_aspnet_hidden(r_post.text)
      if new_hidden:
        hidden_fields = new_hidden

      rows = re.findall(r"<tr[^>]*>(.*?)</tr>", r_post.text, re.S | re.I)
      for row_html in rows:
        cells = [
            re.sub(r"<[^>]+>", "", c).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.S | re.I)
        ]
        if len(cells) < 8:
          continue

        actual_date_iso = d_iso
        for c_txt in cells:
          m_slash = re.search(r"(20\d{2})[/\-](\d{2})[/\-](\d{2})", c_txt)
          if m_slash:
            actual_date_iso = (
                f"{m_slash.group(1)}-{m_slash.group(2)}-{m_slash.group(3)}"
            )
            break
          m_comp = re.fullmatch(r"(20\d{2})(\d{2})(\d{2})", c_txt)
          if m_comp:
            actual_date_iso = (
                f"{m_comp.group(1)}-{m_comp.group(2)}-{m_comp.group(3)}"
            )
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

        if (
            row_corp == corp_id
            and row_code in code_to_name
            and row_curr == "TWD"
        ):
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


def backfill_corp_days(
    session, corp_id, corp_funds_map, valid_trading_dates, max_trading_days=25
):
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
    print(
        f"    [精準補缺] {corp_id} 發現 {len(missing_list)} 個交易日缺口，本輪最多補"
        f" {max_trading_days} 日...",
        flush=True,
    )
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

  print(
      f"    -> {corp_id} 本輪查詢 {queried_count} 個交易日，成功補齊"
      f" {hit_days} 日",
      flush=True,
  )
# ==========================================
# 程式框 3 / 6：基準指數與 ETF（含 00935、00981A）抓取與資料清洗
# ==========================================
def fetch_twse_stock_month(session, stock_no, year, month):
  """向證交所 (TWSE) 與 FinMind 台灣股市 API 補齊指定年月個股/ETF收盤價"""
  parsed = {}

  twse_host = "https://www." + "twse.com.tw"
  url = build_url(
      twse_host,
      ["exchangeReport", "STOCK_DAY"],
      f"response=json&date={year}{month:02d}01&stockNo={stock_no}",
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
    end_str = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(hours=8)
    ).strftime("%Y-%m-%d")
    fm_url = build_url(
        fm_host,
        ["api", "v4", "data"],
        f"dataset=TaiwanStockPrice&data_id={stock_no}&start_date={year}-{month:02d}-01&end_date={end_str}",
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
  """抓取基準指數/ETF完整歷史，支援 .TW 與 .TWO 自動嘗試，並透過 TWSE 與 FinMind 補齊最新交易日"""
  result = dict(existing_dict) if existing_dict else {}
  try:
    tickers_to_try = [ticker]
    if ticker.endswith(".TW"):
      tickers_to_try.append(ticker.replace(".TW", ".TWO"))

    df = None
    for tk in tickers_to_try:
      if len(result) > 500:
        temp_df = yf.download(tk, period="1mo", progress=False, auto_adjust=True)
      else:
        temp_df = yf.download(
            tk, start=START_DATE, progress=False, auto_adjust=True
        )
      if temp_df is not None and not temp_df.empty:
        df = temp_df
        break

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
      now_tw = (
          datetime.datetime.now(datetime.timezone.utc)
          + datetime.timedelta(hours=8)
      ).date()
      prev_month_dt = now_tw.replace(day=1) - datetime.timedelta(days=1)
      for dt_obj in (prev_month_dt, now_tw):
        twse_data = fetch_twse_stock_month(
            session, stock_no, dt_obj.year, dt_obj.month
        )
        if twse_data:
          result.update(twse_data)
        time.sleep(0.2)

  except Exception as e:
    print(f"    [基準指標異常 {ticker}] {e}", flush=True)

  sorted_res = dict(sorted(result.items()))
  if sorted_res:
    last_k = list(sorted_res.keys())[-1]
    print(
        f"  -> {ticker} 最新資料日期: {last_k} = {sorted_res[last_k]}",
        flush=True,
    )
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
      if (
          abs(nav_map[d1] - nav_map[d0]) < 1e-6
          and abs(nav_map[d2] - nav_map[d0]) < 1e-6
      ):
        if d0 in twii_dict and d2 in twii_dict and twii_dict[d0] > 0:
          twii_chg_pct = (
              abs((twii_dict[d2] - twii_dict[d0]) / twii_dict[d0]) * 100
          )
          if twii_chg_pct > 0.5:
            print(
                f"🧹 [資料清洗] 清除連續凍結異常：{fund_name} {d1}~{d2}（連兩日同"
                f" {nav_map[d0]}）",
                flush=True,
            )
            dates_to_remove.extend([d1, d2])

    for d in set(dates_to_remove):
      if d in nav_map:
        del nav_map[d]


def save_progress(merged_all, benchmarks_data, chips_daily=None):
  clean_and_validate_fund_navs(merged_all, benchmarks_data)
  output = {
      "updated_at": (
          datetime.datetime.now(datetime.timezone.utc)
          + datetime.timedelta(hours=8)
      ).strftime("%Y-%m-%d %H:%M:%S CST"),
      "funds": {name: dict(sorted(merged_all[name].items())) for name in FUNDS},
      "benchmarks": {
          name: dict(sorted(benchmarks_data.get(name, {}).items()))
          for name in BENCHMARKS
      },
      "chips_daily": dict(sorted((chips_daily or {}).items())),
  }
  with open(DATA_FILE, "w", encoding="utf-8") as f:
    json.dump(output, f, ensure_ascii=False, indent=2)
# ==========================================
# 程式框 4 / 6：三大法人現貨、融資、台指期未平倉與增減抓取
# ==========================================
def update_all_chips_daily(
    session, existing_chips=None, twii_map=None, start_date="2023-01-01"
):
"""
    recent_check_dates = sorted(chips_daily.keys())[-120:]
    zero_spot_days = sum(1 for d in recent_check_dates if chips_daily[d].get("上市_外資買賣超_億", 0) == 0)
    zero_margin_days = sum(1 for d in recent_check_dates if chips_daily[d].get("上市融資餘額_億", 0) == 0)

    has_full_hist = (
        len(recent_check_dates) >= 100
        and zero_spot_days < 10
        and zero_margin_days < 10
        and any("台指期_外資淨未平倉_口" in chips_daily[d] for d in recent_check_dates[-5:])
    )
    if has_full_hist:
        latest_c = max(chips_daily.keys())
        query_start = (datetime.date.fromisoformat(latest_c) - datetime.timedelta(days=15)).strftime("%Y-%m-%d")
    else:
        # 縮短回補起點至 2024-06-01，避免一次拉太多年觸發 FinMind 免費版超時
        query_start = "2024-06-01"
"""
  chips_daily = dict(existing_chips) if existing_chips else {}
  fm_token = os.environ.get("FINMIND_TOKEN", "").strip()
  headers = {
      **HEADERS,
      **({"Authorization": f"Bearer {fm_token}"} if fm_token else {}),
  }
  fm_url = build_url("https://api." + "finmindtrade.com", ["api", "v4", "data"])

  # 若已有完整歷史資料（同時含上市/上櫃融資 > 100 且含台指期欄位），才走 15 天增量更新；否則自動全量回補
  has_full_hist = len(chips_daily) > 100 and any(
      v.get("上市融資餘額_億", 0) > 500
      and v.get("上櫃融資餘額_億", 0) > 100
      and "台指期_外資淨未平倉_口" in v
      for v in list(chips_daily.values())[-5:]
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
      r = session.get(
          fm_url,
          params={
              "dataset": "TaiwanStockInstitutionalInvestorsBuySell",
              "data_id": m_id,
              "start_date": query_start,
          },
          headers=headers,
          timeout=25,
      )
      if r.status_code == 200:
        df = pd.DataFrame(r.json().get("data", []))
        if not df.empty:
          df["net_b"] = (df["buy"] - df["sell"]) / 1e8
          for d, grp in df.groupby("date"):
            chips_daily.setdefault(d, {})
            f_val = grp[grp["name"].str.contains("Foreign", na=False)][
                "net_b"
            ].sum()
            t_val = grp[grp["name"] == "Investment_Trust"]["net_b"].sum()
            d_val = grp[
                grp["name"].str.contains("Dealer", na=False)
                & ~grp["name"].str.contains("Foreign", na=False)
            ]["net_b"].sum()
            chips_daily[d][f"{m_label}_外資買賣超_億"] = round(float(f_val), 2)
            chips_daily[d][f"{m_label}_投信買賣超_億"] = round(float(t_val), 2)
            chips_daily[d][f"{m_label}_自營商買賣超_億"] = round(
                float(d_val), 2
            )
    except Exception as e:
      print(f"    [{m_label}三大法人現貨買賣超異常] {e}", flush=True)

  # 2. 上市(TWSE) & 上櫃(TPEx) 大盤整體融資餘額(億元)
  try:
    rm = session.get(
        fm_url,
        params={
            "dataset": "TaiwanStockTotalMarginPurchaseShortSale",
            "start_date": query_start,
        },
        headers=headers,
        timeout=25,
    )
    if rm.status_code == 200:
      df_m = pd.DataFrame(rm.json().get("data", []))
      if not df_m.empty and "MarginPurchaseTodayBalance" in df_m.columns:

        def to_billion(v):
          if v > 1e10:
            return v / 1e8  # 元
          if v > 1e7:
            return v / 1e5  # 千元
          if v > 1e5:
            return v / 1e2  # 百萬元
          return v  # 億元

        for d, grp in df_m.groupby("date"):
          chips_daily.setdefault(d, {})
          money_rows = (
              grp[grp["name"].str.contains("Money|金額", case=False, na=True)]
              if "name" in grp.columns
              else grp
          )
          if money_rows.empty:
            money_rows = grp
          vals = sorted(
              [
                  float(x)
                  for x in money_rows["MarginPurchaseTodayBalance"]
                  if float(x) > 0
              ],
              reverse=True,
          )
          if vals:
            chips_daily[d]["上市融資餘額_億"] = round(to_billion(vals[0]), 2)
            if len(vals) >= 2:
              chips_daily[d]["上櫃融資餘額_億"] = round(to_billion(vals[1]), 2)
  except Exception as e:
    print(f"    [FinMind大盤融資總表異常] {e}", flush=True)

  # 2B. 證交所 & 櫃買中心官方 OpenAPI 補齊最新交易日大盤融資金額
  try:
    r_twse_m = session.get(
        build_url(
            "https://openapi." + "twse.com.tw",
            ["v1", "exchangeReport", "MI_MARGN"],
        ),
        headers=HEADERS,
        timeout=15,
    )
    if r_twse_m.status_code == 200:
      m_list = r_twse_m.json()
      if isinstance(m_list, list) and m_list:
        target_row = next(
            (x for x in m_list if "融資金額" in str(x) or "總計" in str(x)),
            m_list[-1],
        )
        raw_date = str(
            target_row.get("日期", target_row.get("Date", ""))
        ).strip()
        raw_bal = (
            str(
                target_row.get(
                    "融資今日餘額", target_row.get("TodayBalance", "0")
                )
            )
            .replace(",", "")
            .strip()
        )
        if len(raw_date) == 7 and raw_bal.replace(".", "").isdigit():
          d_iso = f"{int(raw_date[:3])+1911:04d}-{int(raw_date[3:5]):02d}-{int(raw_date[5:7]):02d}"
          bal_val = float(raw_bal)
          bal_b = round(bal_val / 1e5 if bal_val > 1e6 else bal_val, 2)
          if bal_b > 500:
            chips_daily.setdefault(d_iso, {})["上市融資餘額_億"] = bal_b

    r_tpex_m = session.get(
        build_url(
            "https://www." + "tpex.org.tw",
            ["openapi", "v1", "tpex_mainboard_margin_balance"],
        ),
        headers=HEADERS,
        timeout=15,
    )
    if r_tpex_m.status_code == 200:
      t_list = r_tpex_m.json()
      if isinstance(t_list, list) and t_list:
        raw_date = str(t_list[-1].get("Date", "")).strip()
        if len(raw_date) == 7:
          d_iso = f"{int(raw_date[:3])+1911:04d}-{int(raw_date[3:5]):02d}-{int(raw_date[5:7]):02d}"
          total_k = sum(
              float(
                  str(x.get("MarginPurchaseTodayBalance", 0)).replace(",", "")
                  or 0
              )
              for x in t_list
              if str(x.get("SecuritiesCompanyCode", "")).isdigit()
          )
          if total_k > 1e6:
            chips_daily.setdefault(d_iso, {})["上櫃融資餘額_億"] = round(
                total_k / 1e5, 2
            )
  except Exception as e:
    print(f"    [官方OpenAPI融資補齊異常] {e}", flush=True)

  # 3. 台指期(TX) 三大法人淨未平倉口數 (外資、投信、自營商)
  try:
    rf = session.get(
        fm_url,
        params={
            "dataset": "TaiwanFuturesInstitutionalInvestors",
            "data_id": "TX",
            "start_date": query_start,
        },
        headers=headers,
        timeout=25,
    )
    if rf.status_code == 200:
      df_f = pd.DataFrame(rf.json().get("data", []))
      if not df_f.empty:
        df_f["net_oi"] = (
            df_f["long_open_interest_balance_volume"]
            - df_f["short_open_interest_balance_volume"]
        )
        for d, grp in df_f.groupby("date"):
          chips_daily.setdefault(d, {})
          for inst_label, key_prefix in [
              ("外資", "台指期_外資淨未平倉_口"),
              ("投信", "台指期_投信淨未平倉_口"),
              ("自營商", "台指期_自營商淨未平倉_口"),
          ]:
            sub = grp[
                grp["institutional_investors"].str.contains(
                    inst_label, na=False
                )
            ]
            if not sub.empty:
              chips_daily[d][key_prefix] = int(sub["net_oi"].sum())
  except Exception as e:
    print(f"    [台指期三大法人未平倉異常] {e}", flush=True)

  # 4. 統一依日期排序重算「融資單日增減」、「台指期單日增減口數」與「大盤融資維持率_%」
  prev_twse_m, prev_tpex_m = None, None
  prev_f_oi, prev_t_oi, prev_d_oi = None, None, None
  for d in sorted(chips_daily.keys()):
    cur = chips_daily[d]
    cur_twse = cur.get("上市融資餘額_億")
    if isinstance(cur_twse, (int, float)) and cur_twse > 100:
      cur["上市融資增減_億"] = (
          round(cur_twse - prev_twse_m, 2) if prev_twse_m is not None else 0.0
      )
      prev_twse_m = cur_twse
    cur_tpex = cur.get("上櫃融資餘額_億")
    if isinstance(cur_tpex, (int, float)) and cur_tpex > 50:
      cur["上櫃融資增減_億"] = (
          round(cur_tpex - prev_tpex_m, 2) if prev_tpex_m is not None else 0.0
      )
      prev_tpex_m = cur_tpex

    if "台指期_外資淨未平倉_口" in cur:
      cur["台指期_外資增減_口"] = (
          (cur["台指期_外資淨未平倉_口"] - prev_f_oi)
          if prev_f_oi is not None
          else 0
      )
      prev_f_oi = cur["台指期_外資淨未平倉_口"]
    if "台指期_投信淨未平倉_口" in cur:
      cur["台指期_投信增減_口"] = (
          (cur["台指期_投信淨未平倉_口"] - prev_t_oi)
          if prev_t_oi is not None
          else 0
      )
      prev_t_oi = cur["台指期_投信淨未平倉_口"]
    if "台指期_自營商淨未平倉_口" in cur:
      cur["台指期_自營商增減_口"] = (
          (cur["台指期_自營商淨未平倉_口"] - prev_d_oi)
          if prev_d_oi is not None
          else 0
      )
      prev_d_oi = cur["台指期_自營商淨未平倉_口"]

  try:
    twii_dict = (
        twii_map
        if twii_map
        else load_existing_data().get("benchmarks", {}).get("加權指數", {})
    )
    sorted_m_dates = sorted(
        d
        for d in chips_daily.keys()
        if chips_daily[d].get("上市融資餘額_億", 0) > 100 and d in twii_dict
    )
    if len(sorted_m_dates) >= 20:
      for idx, d in enumerate(sorted_m_dates):
        win_dates = sorted_m_dates[max(0, idx - 59) : idx + 1]
        avg_cost_idx = sum(twii_dict[wd] for wd in win_dates) / len(win_dates)
        cur_idx = twii_dict[d]
        chips_daily[d]["大盤融資維持率_%"] = round(
            166.67 * (cur_idx / avg_cost_idx), 1
        )
  except Exception as e:
    print(f"    [融資維持率推算異常] {e}", flush=True)

  return chips_daily
# ==========================================
# 程式框 5 / 6：零延遲波段轉折判斷引擎與極速純數字檔 market_raw.json
# ==========================================
def compute_swing_signals(price_dict, rank_120d_map, target_type="00981A"):
  """回傳純數字陣列：[收盤價, 波段漲幅%, 高點回撤%, 轉折代碼(1買/-1賣/-2系統風險/0行進)]"""
  profiles = {
      "00935": {
          "rally_warn": 0.25,
          "rally_max": 0.35,
          "pb_min": -0.10,
          "pb_max": -0.18,
          "mdd_warn": -0.25,
      },
      "00981A": {
          "rally_warn": 0.30,
          "rally_max": 0.45,
          "pb_min": -0.15,
          "pb_max": -0.25,
          "mdd_warn": -0.30,
      },
  }
  cfg = profiles.get(target_type, profiles["00981A"])
  dates = sorted(price_dict.keys())
  if not dates:
    return {}

  closes = [price_dict[d] for d in dates]
  signals = {}

  for i, d in enumerate(dates):
    win_90 = closes[max(0, i - 89) : i + 1]
    win_60 = closes[max(0, i - 59) : i + 1]
    s_high, s_low = max(win_90), min(win_90)
    ma60 = sum(win_60) / len(win_60)
    cur = closes[i]

    rally = (cur - s_low) / s_low if s_low > 0 else 0.0
    dd = (cur - s_high) / s_high if s_high > 0 else 0.0
    r120 = rank_120d_map.get(d, 50.0)
    above_ma60 = cur >= ma60

    code = 0
    if dd <= cfg["mdd_warn"] or (dd < cfg["pb_max"] and not above_ma60):
      code = -2
    elif cfg["pb_max"] <= dd <= cfg["pb_min"] and above_ma60:
      code = 1
    elif rally >= cfg["rally_max"] or (
        rally >= cfg["rally_warn"] and r120 >= 80.0
    ):
      code = -1

    signals[d] = [
        round(cur, 2),
        round(rally * 100, 1),
        round(dd * 100, 1),
        code,
    ]
  return signals


def export_market_raw_json(
    benchmarks_out, chips_daily, output_path=RAW_FILE, keep_days=300
):
  """
    產出極速純數字快取 market_raw.json（體積 < 60KB，供前端四圖區 0 延遲渲染，並作為後端 AI 回看統一數字來源）
    欄位說明：
      c: 加權收盤 | r: 120日宏觀位階百分位(%)
      f_s: [上市外資億, 上櫃外資億, 連買賣天數] | f_o: [外資期貨未平倉口, 單日增減口]
      t_s: [上市投信億, 上櫃投信億, 連買賣天數] | t_o: [投信期貨未平倉口, 單日增減口]
      d_s: [上市自營億, 上櫃自營億]             | d_o: [自營期貨未平倉口, 單日增減口]
      m: [上市融資餘額億, 單日增減億, 近20日波段增減億, 大盤融資維持率%]
      etf_935 / etf_981a: [收盤價, 波段漲幅%, 高點回撤%, 轉折代碼, 狀態文字]
    """
  twii = benchmarks_out.get("加權指數", {})
  p_935 = benchmarks_out.get("00935", {})
  p_981a = benchmarks_out.get("00981A", {})

  dates = sorted(twii.keys())
  if not dates:
    return

  # 計算大盤每日 120 日宏觀位階百分位
  rank_120d_map = {}
  for i, d in enumerate(dates):
    win = [twii[x] for x in dates[max(0, i - 119) : i + 1]]
    if len(win) >= 20:
      cnt = sum(1 for v in win if v <= twii[d])
      rank_120d_map[d] = round((cnt / len(win)) * 100, 1)
    else:
      rank_120d_map[d] = 50.0

  sig_935 = compute_swing_signals(p_935, rank_120d_map, "00935")
  sig_981a = compute_swing_signals(p_981a, rank_120d_map, "00981A")

  f_streak, t_streak = 0, 0
  raw_out = {}
  start_idx = max(0, len(dates) - keep_days)

  for i, d in enumerate(dates):
    c = chips_daily.get(d, {})
    f_twse = round(float(c.get("上市_外資買賣超_億", 0.0)), 1)
    t_twse = round(float(c.get("上市_投信買賣超_億", 0.0)), 1)

    if f_twse > 0:
      f_streak = f_streak + 1 if f_streak > 0 else 1
    elif f_twse < 0:
      f_streak = f_streak - 1 if f_streak < 0 else -1
    else:
      f_streak = 0

    if t_twse > 0:
      t_streak = t_streak + 1 if t_streak > 0 else 1
    elif t_twse < 0:
      t_streak = t_streak - 1 if t_streak < 0 else -1
    else:
      t_streak = 0

    m_bal = round(float(c.get("上市融資餘額_億", 0.0)), 1)
    prev_20_d = dates[max(0, i - 20)]
    m_20_bal = float(chips_daily.get(prev_20_d, {}).get("上市融資餘額_億", m_bal))
    m_band_chg = (
        round(m_bal - m_20_bal, 1) if (m_bal > 0 and m_20_bal > 0) else 0.0
    )

    if i >= start_idx:
      raw_out[d] = {
          "c": round(float(twii[d]), 2),
          "r": rank_120d_map[d],
          "f_s": [
              f_twse,
              round(float(c.get("上櫃_外資買賣超_億", 0.0)), 1),
              f_streak,
          ],
          "f_o": [
              int(c.get("台指期_外資淨未平倉_口", 0)),
              int(c.get("台指期_外資增減_口", 0)),
          ],
          "t_s": [
              t_twse,
              round(float(c.get("上櫃_投信買賣超_億", 0.0)), 1),
              t_streak,
          ],
          "t_o": [
              int(c.get("台指期_投信淨未平倉_口", 0)),
              int(c.get("台指期_投信增減_口", 0)),
          ],
          "d_s": [
              round(float(c.get("上市_自營商買賣超_億", 0.0)), 1),
              round(float(c.get("上櫃_自營商買賣超_億", 0.0)), 1),
          ],
          "d_o": [
              int(c.get("台指期_自營商淨未平倉_口", 0)),
              int(c.get("台指期_自營商增減_口", 0)),
          ],
          "m": [
              m_bal,
              round(float(c.get("上市融資增減_億", 0.0)), 1),
              m_band_chg,
              round(float(c.get("大盤融資維持率_%", 160.0)), 1),
          ],
          "etf_935": sig_935.get(d, []),
          "etf_981a": sig_981a.get(d, []),
      }

  with open(output_path, "w", encoding="utf-8") as f:
    json.dump(raw_out, f, ensure_ascii=False, separators=(",", ":"))
  print(
      f"✅ 已產出極速純數字檔 {output_path}（共 {len(raw_out)} 交易日，含"
      " 00935/00981A 波段轉折燈號）",
      flush=True,
  )
# ==========================================
# 程式框 6 / 6：Z-Score 計算、統一數字注入 AI 策略生成與 main() 主程式
# ==========================================
def build_chips_snapshot_from_daily(chips_daily, days=20):
  """直接從已抓好的 chips_daily 整理近 20 日明細與 60 日波段統計（供 latest.json 與 AI 報告使用）"""
  result = {
      "spot_twse_tpex_20d": [],
      "futures_tx_20d": [],
      "futures_60d_summary": {},
      "margin_twse_tpex_20d": [],
      "margin_60d_summary": {},
  }
  if not chips_daily:
    return result

  all_dates = sorted(chips_daily.keys())[-60:]
  recent_dates = all_dates[-days:]

  f_vals = [
      chips_daily[d]["台指期_外資淨未平倉_口"]
      for d in all_dates
      if "台指期_外資淨未平倉_口" in chips_daily[d]
  ]
  if f_vals:
    result["futures_60d_summary"] = {
        "foreign_oi_60d_max": max(f_vals),
        "foreign_oi_60d_min": min(f_vals),
        "foreign_oi_60d_net_chg": f_vals[-1] - f_vals[0],
    }

  m_twse_vals = [
      chips_daily[d]["上市融資餘額_億"]
      for d in all_dates
      if "上市融資餘額_億" in chips_daily[d]
  ]
  m_tpex_vals = [
      chips_daily[d]["上櫃融資餘額_億"]
      for d in all_dates
      if "上櫃融資餘額_億" in chips_daily[d]
  ]
  if m_twse_vals:
    result["margin_60d_summary"] = {
        "twse_margin_60d_max_billion": max(m_twse_vals),
        "twse_margin_from_60d_high_chg": round(
            m_twse_vals[-1] - max(m_twse_vals), 2
        ),
        "tpex_margin_60d_max_billion": (
            max(m_tpex_vals) if m_tpex_vals else None
        ),
        "tpex_margin_from_60d_high_chg": (
            round(m_tpex_vals[-1] - max(m_tpex_vals), 2)
            if m_tpex_vals
            else None
        ),
    }

  for i, d in enumerate(recent_dates):
    cur = chips_daily[d]
    result["spot_twse_tpex_20d"].append({
        "date": d,
        "twse_foreign_b": cur.get("上市_外資買賣超_億", 0),
        "twse_trust_b": cur.get("上市_投信買賣超_億", 0),
        "twse_dealer_b": cur.get("上市_自營商買賣超_億", 0),
        "tpex_foreign_b": cur.get("上櫃_外資買賣超_億", 0),
        "tpex_trust_b": cur.get("上櫃_投信買賣超_億", 0),
        "tpex_dealer_b": cur.get("上櫃_自營商買賣超_億", 0),
    })

    result["futures_tx_20d"].append({
        "date": d,
        "foreign_net_oi": cur.get("台指期_外資淨未平倉_口", 0),
        "foreign_chg": cur.get("台指期_外資增減_口", 0),
        "trust_net_oi": cur.get("台指期_投信淨未平倉_口", 0),
        "trust_chg": cur.get("台指期_投信增減_口", 0),
        "dealer_net_oi": cur.get("台指期_自營商淨未平倉_口", 0),
        "dealer_chg": cur.get("台指期_自營商增減_口", 0),
    })

    result["margin_twse_tpex_20d"].append({
        "date": d,
        "twse_margin_b": cur.get("上市融資餘額_億", 0),
        "twse_margin_diff_b": cur.get("上市融資增減_億", 0),
        "tpex_margin_b": cur.get("上櫃融資餘額_億", 0),
        "tpex_margin_diff_b": cur.get("上櫃融資增減_億", 0),
        "maint_ratio_pct": cur.get("大盤融資維持率_%", None),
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

  if len(ratios) >= 20:
    r_120 = ratios[-120:]
    r_min, r_max, r_cur = min(r_120), max(r_120), r_120[-1]
    pct_120 = (
        round(((r_cur - r_min) / (r_max - r_min)) * 100, 1)
        if (r_max - r_min) > 1e-12
        else 50.0
    )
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
        z_list.append(
            round((ratios[idx] - mean_v) / std_v, 2) if std_v > 1e-12 else 0.0
        )
    if w in (15, 40):
      res[f"z{w}_seq"] = z_list
    res[f"z{w}_now"] = z_list[-1] if z_list else None
  return res


def format_raw_anchor_text(target_date, raw_file=RAW_FILE):
  """從 market_raw.json 提取指定日期的硬數據文字錨點，強制注入 Prompt 杜絕無數字空話"""
  if not os.path.exists(raw_file):
    return ""
  try:
    with open(raw_file, "r", encoding="utf-8") as f:
      raw_all = json.load(f)
    r = raw_all.get(target_date)
    if not r:
      return ""
    fs, fo = r.get("f_s", [0, 0, 0]), r.get("f_o", [0, 0])
    ts, to = r.get("t_s", [0, 0, 0]), r.get("t_o", [0, 0])
    m = r.get("m", [0, 0, 0, 160.0])
    e935 = r.get("etf_935", [])
    e981a = r.get("etf_981a", [])
    return f"""
【強制引用硬數據基準（{target_date}，嚴禁省略數字或改用模糊形容詞）】
- 加權指數收盤：{r.get('c')} 點 ｜ 120日宏觀位階百分位：{r.get('r')}%
- 外資動向：上市 {fs[0]:+.1f}億 / 上櫃 {fs[1]:+.1f}億（連買賣 {fs[2]} 日）；台指期淨未平倉 {fo[0]:+,d}口（單日增減 {fo[1]:+,d}口）
- 投信動向：上市 {ts[0]:+.1f}億 / 上櫃 {ts[1]:+.1f}億（連買賣 {ts[2]} 日）；台指期淨未平倉 {to[0]:+,d}口（單日增減 {to[1]:+,d}口）
- 大盤融資：餘額 {m[0]:,.1f}億 / 單日 {m[1]:+.1f}億 / 近20日波段 {m[2]:+.1f}億 / 融資維持率 {m[3]:.1f}%
- 00935 波段偵測：{e935[4] if len(e935)>=5 else '無'}（波段漲幅 {e935[1] if len(e935)>=2 else 0}% / 高點回撤 {e935[2] if len(e935)>=3 else 0}%）
- 00981A 波段偵測：{e981a[4] if len(e981a)>=5 else '無'}（波段漲幅 {e981a[1] if len(e981a)>=2 else 0}% / 高點回撤 {e981a[2] if len(e981a)>=3 else 0}%）
"""
  except Exception:
    return ""


def generate_zscore_and_ai_summary(merged_all, benchmarks_out, chips_daily=None):
  """整合多尺度 Z-Score + 上市櫃現貨/期貨增減/融資籌碼 + 波段轉折燈號，產出 AI 結構化配置建議"""
  tw_now = (
      datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)
  ).strftime("%Y-%m-%d %H:%M:%S CST")

  pairs_to_track = {}
  for f_name in FUNDS:
    for b_name in ("00935", "00865B", "台積電(2330)"):
      pairs_to_track[f"{f_name} ÷ {b_name}"] = calc_pair_zscores(
          merged_all.get(f_name, {}), benchmarks_out.get(b_name, {}), last_n=30
      )
  pairs_to_track["00935 ÷ 00865B"] = calc_pair_zscores(
      benchmarks_out.get("00935", {}),
      benchmarks_out.get("00865B", {}),
      last_n=30,
  )

  chips_data = build_chips_snapshot_from_daily(chips_daily, days=20)
  latest_date = pairs_to_track["00935 ÷ 00865B"].get("latest_date")

  full_snapshot = {
      "updated_at": tw_now,
      "latest_market_date": latest_date,
      "baseline_allocation": {
          "主動式基金": 25,
          "00935": 25,
          "00865B": 25,
          "台幣定存": 25,
      },
      "z_scores_multi_horizon": pairs_to_track,
      "chips_and_macro": chips_data,
  }
  with open("latest.json", "w", encoding="utf-8") as f:
    json.dump(full_snapshot, f, ensure_ascii=False, indent=2)
  print("✅ 已產出 latest.json（多尺度 Z-Score 與上市櫃籌碼/融資完整快照）", flush=True)

  api_key = os.environ.get("GEMINI_API_KEY", "").strip()
  if not api_key:
    print("ℹ️ 未偵測到 GEMINI_API_KEY，跳過生成 commentary.json", flush=True)
    return

  if os.path.exists("commentary.json") and latest_date:
    try:
      with open("commentary.json", "r", encoding="utf-8") as f:
        old_c = json.load(f)
      old_margin_str = str(
          old_c.get("structured", {}).get("1_chips", {}).get("margin", "")
      )
      is_valid_margin = (
          ("0.07億" not in old_margin_str)
          and ("0.03億" not in old_margin_str)
          and bool(re.search(r"[1-9],?\d{3}", old_margin_str))
      )
      if (
          old_c.get("market_date") == latest_date
          and isinstance(old_c.get("structured"), dict)
          and is_valid_margin
      ):
        append_daily_ai_history(
            latest_date, old_c["structured"], history_path=HISTORY_FILE
        )
        print(
            f"ℹ️ {latest_date} 的結構化 AI 策略已存在並同步至 {HISTORY_FILE}，略過重複生成",
            flush=True,
        )
        return
    except Exception:
      pass

  past_3_days_context = []
  if os.path.exists(HISTORY_FILE) and latest_date:
    try:
      with open(HISTORY_FILE, "r", encoding="utf-8") as f:
        hist_all = json.load(f)
      prev_dates = sorted(d for d in hist_all.keys() if d < latest_date)[-3:]
      for pd_str in prev_dates:
        past_3_days_context.append({
            "date": pd_str,
            "allocation": hist_all[pd_str].get("4_allocation", {}),
            "action": hist_all[pd_str]
            .get("5_execution", {})
            .get("action_type", ""),
            "zscore_summary": hist_all[pd_str]
            .get("2_zscore", {})
            .get("summary", ""),
        })
    except Exception:
      pass

  raw_anchor_text = format_raw_anchor_text(latest_date, raw_file=RAW_FILE)

  try:
    from google import genai

    client = genai.Client(api_key=api_key)

    prompt = f"""
你是一位機構法人投資委員會的量化策略專員。
投資人的中性預設配置為：【主動式台股基金 25% / 00935 25% / 00865B 25% / 台幣定存 25%】（總和 100%）。
{raw_anchor_text}
請綜合上述【強制引用硬數據基準】、【近 30 日 Z-Score 序列】、【60日/120日宏觀位階百分位】以及【前 3 個交易日歷史配置紀錄】，嚴格只輸出一個合法的 JSON 物件（不要有任何 Markdown ```json 標記或額外文字），包含以下 6 個鍵值，且 1_chips 的四個數值欄位必須完整帶出上述具體數字與增減口數：

{{
  "1_chips": {{
    "summary": "綜合上市/上櫃外資投信買賣超、外資期貨增減口數、00935/00981A波段轉折狀態與大盤融資水位判讀",
    "foreign_oi": "必須含具體數字：外資上市±XX億/上櫃±XX億；台指期淨未平倉±XX,XXX口（單日±X,XXX口）",
    "trust_oi": "必須含具體數字：投信上市±XX億/上櫃±XX億；台指期淨未平倉±XX,XXX口（單日±X,XXX口）",
    "margin": "必須含具體數字：大盤融資餘額X,XXX億 / 單日±XX億 / 波段±XX億 / 融資維持率 XXX.X%",
    "rank_120d": "必須含具體數字：XX.X% + 位階區間描述"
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
      {"step": "第2批 (3%)", "trigger": "15日Z-Score回測0~+0.3不破確認走穩", "est_level": "回測15MA有守 / 40日Z > -0.5"},
      {"step": "第3批 (4%)", "trigger": "40日Z-Score正式突破0軸確認趨勢翻多", "est_level": "站穩40MA / 40日Z > +0.1"}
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
    for model_name in (
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-3.5-flash-lite",
    ):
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
    # 安全清除 Markdown 程式碼圍欄（避免反引號排版干擾）
    fence = chr(96) * 3
    raw_json_str = re.sub(rf"^{fence}(?:json)?\s*", "", raw_json_str)
    raw_json_str = re.sub(rf"\s*{fence}$", "", raw_json_str)
    structured_data = json.loads(raw_json_str)

    if "3_scenarios" in structured_data and isinstance(
        structured_data["3_scenarios"], list
    ):
      structured_data["3_scenarios"].sort(
          key=lambda x: x.get("prob", 0), reverse=True
      )

    with open("commentary.json", "w", encoding="utf-8") as f:
      json.dump(
          {
              "updated_at": tw_now,
              "market_date": latest_date,
              "structured": structured_data,
          },
          f,
          ensure_ascii=False,
          indent=2,
      )
    print("✅ 已產出 6 大模組結構化 commentary.json！", flush=True)

    if latest_date:
      append_daily_ai_history(
          latest_date, structured_data, history_path=HISTORY_FILE
      )
      print(
          f"✅ 已將 {latest_date} 策略同步累積寫入 {HISTORY_FILE}！", flush=True
      )

  except Exception as e:
    print(f"⚠️ AI 結構化策略生成失敗: {e}", flush=True)


def main():
  existing = load_existing_data()
  existing_funds = existing.get("funds", {})
  existing_benchmarks = existing.get("benchmarks", {})
  chips_daily = existing.get("chips_daily", {})
  session = requests.Session()

  # 1. 先更新大盤與 ETF 基準指標（包含新增的 00981A）
  benchmarks_out = dict(existing_benchmarks)
  for name, ticker in BENCHMARKS.items():
    print(f"Fetching benchmark: {name} ({ticker})...", flush=True)
    benchmarks_out[name] = fetch_benchmark_history(
        session, ticker, existing_benchmarks.get(name, {})
    )

  save_progress(existing_funds, benchmarks_out, chips_daily)
  print("  -> 已即時將最新指數與基準 ETF 寫入 data.json", flush=True)

  # 2. 載入現有基金資料並清除異常淨值區間
  merged_all = {}
  for name, cfg in FUNDS.items():
    records = dict(existing_funds.get(name, {}))
    if name == "施羅德台灣樂活A":
      records = {
          d: v
          for d, v in records.items()
          if not (d >= "2026-04-01" and v < 45.0)
      }
    merged_all[name] = {
        d: v for d, v in records.items() if cfg["min_nav"] <= v <= cfg["max_nav"]
    }

  clean_and_validate_fund_navs(merged_all, benchmarks_out)
  valid_trading_dates = list(benchmarks_out.get("加權指數", {}).keys())

  # 3. 依投信分組執行 SITCA 官方精準補缺
  corps = {}
  for name, info in FUNDS.items():
    corp_id = info["sitca_corp"]
    corps.setdefault(corp_id, {})[name] = merged_all[name]

  for corp_id, corp_funds_map in corps.items():
    print(f"Processing SITCA corp {corp_id}...", flush=True)
    backfill_corp_days(
        session, corp_id, corp_funds_map, valid_trading_dates, max_trading_days=25
    )
    save_progress(merged_all, benchmarks_out, chips_daily)
    print(f"  -> 已即時保存 {corp_id} 進度至 data.json", flush=True)

  for name in FUNDS:
    dates = sorted(merged_all[name].keys())
    if dates:
      print(
          f"  -> {name} 目前總筆數: {len(dates)} 筆 ({dates[0]} ~ {dates[-1]})",
          flush=True,
      )

  # 4. 抓取上市櫃現貨買賣超、大盤融資、台指期未平倉與單日增減口數
  print(
      "Fetching TWSE/TPEx institutional chips, margin & futures OI...",
      flush=True,
  )
  chips_daily = update_all_chips_daily(
      session,
      chips_daily,
      twii_map=benchmarks_out.get("加權指數", {}),
      start_date="2023-01-01",
  )
  save_progress(merged_all, benchmarks_out, chips_daily)

  # 5. 產出極速純數字快取 market_raw.json（含 00935 & 00981A 零延遲波段轉折燈號）
  export_market_raw_json(
      benchmarks_out, chips_daily, output_path=RAW_FILE, keep_days=300
  )

  # 6. 產出多尺度 Z-Score、籌碼快照、AI 結構化報告並同步累積至 ai_history.json
  generate_zscore_and_ai_summary(merged_all, benchmarks_out, chips_daily)
  print(
      f"Successfully updated {DATA_FILE}, {RAW_FILE}, latest.json,"
      f" commentary.json & {HISTORY_FILE}!",
      flush=True,
  )


if __name__ == "__main__":
  main()

