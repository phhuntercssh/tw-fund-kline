# ==========================================
# 程式框 1 / 8：環境設定、圖表引擎下載與基礎工具
# ==========================================
import datetime
import json
import math
import os
import re
import time
import urllib3
import pandas as pd
import requests
import yfinance as yf

# 關閉證交所/櫃買中心 OpenAPI 連線時的 SSL 憑證警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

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
    "櫃買指數": "00733.TW",
    "台積電(2330)": "2330.TW",
    "00935": "00935.TW",
    "00981A": "00981A.TW",
    "00865B": "00865B.TW",
    "美元兌台幣": "TWD=X",
    "費城半導體": "^SOX",
    "美債10Y殖利率": "^TNX",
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
# SITCA 投信投顧公會淨值查詢與缺口回補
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




# ==========================================
# 程式框 2 / 8：淨值異常資料清洗與 data.json 存檔
# ==========================================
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
# 程式框 3 / 8：FinMind 批次秒抓三大法人現貨、融資餘額與台指期未平倉
# ==========================================
def fetch_twse_tpex_latest_fallback(session, d_iso):
  """備援機制：針對 FinMind 尚未更新的當日盤後最新交易日，向證交所/櫃買補抓"""
  d_compact = d_iso.replace("-", "")
  y, m, d = d_iso.split("-")
  roc_date = f"{int(y)-1911}/{m}/{d}"
  day_res = {}

  # 1. 證交所(TWSE)三大法人買賣金額統計表
  try:
    u1 = build_url(
        "https://www." + "twse.com.tw",
        ["rwd", "zh", "fund", "BFI82U"],
        f"response=json&dayDate={d_compact}&type=day",
    )
    r1 = session.get(u1, headers=HEADERS, timeout=5, verify=False).json()
    if r1.get("stat") == "OK":
      for row in r1.get("data", []):
        name = str(row[0]).strip()
        diff_b = round(float(str(row[3]).replace(",", "")) / 1e8, 2)
        if "外資及陸資" in name and "自營商" not in name:
          day_res["上市_外資買賣超_億"] = diff_b
        elif "投信" in name:
          day_res["上市_投信買賣超_億"] = diff_b
        elif "自營商" in name and "合計" in name:
          day_res["上市_自營商買賣超_億"] = diff_b
  except Exception:
    pass

  # 2. 櫃買中心(TPEx)三大法人買賣金額統計表（修正為新版 RWD 端點與 5 秒快速逾時）
  try:
    u2 = build_url(
        "https://www." + "tpex.org.tw",
        ["www", "zh-tw", "insti", "dailyTrade"],
        f"type=Daily&sect=EW&date={roc_date}&id=&response=json",
    )
    r2 = session.get(u2, headers=HEADERS, timeout=5, verify=False).json()
    tables = r2.get("tables", [])
    rows2 = tables[0].get("data", []) if tables else r2.get("aaData", [])
    for row in rows2:
      name = str(row[0]).strip()
      diff_b = round(float(str(row[3]).replace(",", "")) / 1e8, 2)
      if "外資及陸資" in name and "合計" in name:
        day_res["上櫃_外資買賣超_億"] = diff_b
      elif "投信" in name:
        day_res["上櫃_投信買賣超_億"] = diff_b
      elif "自營商" in name and "合計" in name:
        day_res["上櫃_自營商買賣超_億"] = diff_b
  except Exception:
    pass

  # 3. 證交所(TWSE)信用交易融資融券彙總
  try:
    u3 = build_url(
        "https://www." + "twse.com.tw",
        ["rwd", "zh", "marginTrading", "MI_MARGN"],
        f"response=json&date={d_compact}&selectType=MS",
    )
    r3 = session.get(u3, headers=HEADERS, timeout=5, verify=False).json()
    tables = r3.get("tables", [])
    target_data = tables[0].get("data", []) if tables else r3.get("data", [])
    for row in target_data:
      if "融資金額" in str(row[0]):
        bal_k = float(str(row[5]).replace(",", ""))
        day_res["上市融資餘額_億"] = round(bal_k / 1e5, 2)
        break
  except Exception:
    pass

  return day_res


def update_all_chips_daily(
    session, existing_chips=None, twii_map=None, start_date="2023-01-01"
):
  chips_daily = dict(existing_chips) if existing_chips else {}
  fm_token = os.environ.get("FINMIND_TOKEN", "").strip()
  headers = {
      **HEADERS,
      **({"Authorization": f"Bearer {fm_token}"} if fm_token else {}),
  }
  fm_url = build_url("https://api." + "finmindtrade.com", ["api", "v4", "data"])

  twii_dict = (
      twii_map
      if twii_map
      else load_existing_data().get("benchmarks", {}).get("加權指數", {})
  )
  target_trading_dates = sorted(
      d for d in twii_dict.keys() if d >= "2025-05-01"
  )[-320:]
  query_start = (
      target_trading_dates[0] if target_trading_dates else "2025-05-01"
  )

  # 1. FinMind 批次秒抓大盤三大法人現貨買賣金額 (TaiwanStockTotalInstitutionalInvestors)
  try:
    r_inst = session.get(
        fm_url,
        params={
            "dataset": "TaiwanStockTotalInstitutionalInvestors",
            "start_date": query_start,
        },
        headers=headers,
        timeout=25,
    )
    if r_inst.status_code == 200:
      df_inst = pd.DataFrame(r_inst.json().get("data", []))
      if not df_inst.empty:
        df_inst["net_yi"] = (
            pd.to_numeric(df_inst["buy"], errors="coerce").fillna(0)
            - pd.to_numeric(df_inst["sell"], errors="coerce").fillna(0)
        ) / 1e8
        for d, grp in df_inst.groupby("date"):
          chips_daily.setdefault(d, {})
          f_val = grp[grp["name"].str.contains("Foreign_Investor", na=False)]["net_yi"].sum()
          t_val = grp[grp["name"].str.contains("Investment_Trust", na=False)]["net_yi"].sum()
          d_val = grp[grp["name"].str.contains("Dealer", na=False)]["net_yi"].sum()
          chips_daily[d]["上市_外資買賣超_億"] = round(float(f_val), 2)
          chips_daily[d]["上市_投信買賣超_億"] = round(float(t_val), 2)
          chips_daily[d]["上市_自營商買賣超_億"] = round(float(d_val), 2)
        print(f"  -> FinMind 成功批次同步 {df_inst['date'].nunique()} 日三大法人現貨買賣超！", flush=True)
  except Exception as e:
    print(f"    [FinMind三大法人現貨異常] {e}", flush=True)

  # 1B. 櫃買中心(TPEx)官方 OpenAPI 補抓最新日上櫃三大法人買賣超
  try:
    tpex_openapi_url = build_url(
        "https://www." + "tpex.org.tw",
        ["openapi", "v1", "tpex_3insti_daily_trading"],
    )
    r_tpex = session.get(tpex_openapi_url, headers=headers, timeout=5, verify=False)      
    if r_tpex.status_code == 200:
      tpex_rows = r_tpex.json()
      if isinstance(tpex_rows, list) and tpex_rows:
        sample_dt = str(tpex_rows[0].get("Date", "")).strip()
        if len(sample_dt) == 7 and sample_dt.isdigit():
          d_iso_tpex = f"{int(sample_dt[:3]) + 1911}-{sample_dt[3:5]}-{sample_dt[5:7]}"
          f_tpex_net, t_tpex_net, d_tpex_net = 0.0, 0.0, 0.0
          for row in tpex_rows:
            title = str(row.get("Title", "")).strip()
            diff_val = float(str(row.get("Diff", "0")).replace(",", "") or 0) / 1e8
            if "外資及陸資" in title and "合計" in title:
              f_tpex_net = round(diff_val, 2)
            elif "投信" in title:
              t_tpex_net = round(diff_val, 2)
            elif "自營商" in title and "合計" in title:
              d_tpex_net = round(diff_val, 2)
          if d_iso_tpex in chips_daily or f_tpex_net != 0 or t_tpex_net != 0:
            chips_daily.setdefault(d_iso_tpex, {})
            chips_daily[d_iso_tpex]["上櫃_外資買賣超_億"] = f_tpex_net
            chips_daily[d_iso_tpex]["上櫃_投信買賣超_億"] = t_tpex_net
            chips_daily[d_iso_tpex]["上櫃_自營商買賣超_億"] = d_tpex_net
            print(f"  -> 櫃買 OpenAPI 成功同步 {d_iso_tpex} 上櫃三大法人買賣超！", flush=True)
  except Exception:
    print("    [櫃買OpenAPI] 境外連線逾時略過（不影響上市與期貨主數據）", flush=True)
    
  # 2. FinMind 批次秒抓大盤融資融券總表 (TaiwanStockTotalMarginPurchaseShortSale)
  try:
    r_mgn = session.get(
        fm_url,
        params={
            "dataset": "TaiwanStockTotalMarginPurchaseShortSale",
            "start_date": query_start,
        },
        headers=headers,
        timeout=25,
    )
    if r_mgn.status_code == 200:
      df_mgn = pd.DataFrame(r_mgn.json().get("data", []))
      if not df_mgn.empty:
        sub_mgn = df_mgn[df_mgn["name"].str.contains("MarginPurchaseMoney", na=False)].copy()
        for _, row in sub_mgn.iterrows():
          d = str(row["date"])
          bal = float(pd.to_numeric(row.get("TodayBalance", 0), errors="coerce") or 0)
          if bal > 0:
            chips_daily.setdefault(d, {})
            # FinMind 融資金額單位為千元，除以 1e5 換算為億元（若原值為元則除以 1e8）
            bal_yi = round(bal / 1e8, 2) if bal > 1e7 else round(bal / 1e5, 2)
            chips_daily[d]["上市融資餘額_億"] = bal_yi
        print(f"  -> FinMind 成功批次同步 {len(sub_mgn)} 日大盤融資餘額！", flush=True)
  except Exception as e:
    print(f"    [FinMind大盤融資異常] {e}", flush=True)

  # 3. 針對最近 10 個交易日，若 FinMind 尚未入庫或缺少「上櫃三大法人」資料，啟用證交所/櫃買官方 API 補抓
  for d_iso in target_trading_dates[-10:]:
    cur = chips_daily.get(d_iso, {})
    missing_twse = cur.get("上市融資餘額_億", 0) <= 100 or (
        cur.get("上市_外資買賣超_億", 0) == 0 and cur.get("上市_投信買賣超_億", 0) == 0
    )
    missing_tpex = (
        cur.get("上櫃_外資買賣超_億", 0) == 0
        and cur.get("上櫃_投信買賣超_億", 0) == 0
        and cur.get("上櫃_自營商買賣超_億", 0) == 0
    )
    if missing_twse or missing_tpex:
      fb_data = fetch_twse_tpex_latest_fallback(session, d_iso)
      if fb_data:
        chips_daily.setdefault(d_iso, {}).update(fb_data)
      time.sleep(0.3)

  # 4. 台指期(TX) 三大法人淨未平倉口數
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

  # 5. 統一依日期排序重算「融資單日增減」、「台指期單日增減口數」與「大盤融資維持率_%」
  prev_twse_m = None
  prev_f_oi, prev_t_oi, prev_d_oi = None, None, None
  for d in sorted(chips_daily.keys()):
    cur = chips_daily[d]
    cur_twse = cur.get("上市融資餘額_億")
    if isinstance(cur_twse, (int, float)) and cur_twse > 100:
      cur["上市融資增減_億"] = (
          round(cur_twse - prev_twse_m, 2) if prev_twse_m is not None else 0.0
      )
      prev_twse_m = cur_twse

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

  sorted_m_dates = sorted(
      d
      for d in chips_daily.keys()
      if chips_daily[d].get("上市融資餘額_億", 0) > 100 and d in twii_dict
  )
  if len(sorted_m_dates) >= 20:
    for idx, d in enumerate(sorted_m_dates):
      win_dates = sorted_m_dates[max(0, idx - 59) : idx + 1]
      avg_cost_idx = sum(twii_dict[wd] for wd in win_dates) / len(win_dates)
      chips_daily[d]["大盤融資維持率_%"] = round(
          166.67 * (twii_dict[d] / avg_cost_idx), 1
      )

  return chips_daily
    
# ==========================================
# 程式框 4 / 8：五階段波段轉折引擎（含 code=2 右側三重濾網）
# ==========================================
def compute_swing_signals(
    price_dict, rank_120d_map, target_type="00981A", tsmc_state_map=None
):
  """
  五階段波段轉折引擎（兼顧「早期轉弱預警」與「底部完成測試右側訊號」）：
  回傳純數字陣列：[收盤價, 波段漲幅%, 高點回撤%, 轉折代碼]
  代碼定義：
     0: 趨勢行進中
     1: 🟢 多頭技術性回測買點（守季線）
     2: 🟢 底部完成測試（不再破底＋連兩日站穩翻揚月線＋當日收紅＋台積電非空頭）
    -1: 🔴 波段漲幅滿足／過熱警戒
    -3: ⚠️ 早期動能轉弱預警（跌破月線且月線下彎，提早避開主跌段）
    -2: 🛑 系統性大回檔主跌段（仍在破底且壓在月線下，切勿接刀）
  """
  profiles = {
      "00935": {
          "rally_warn": 0.25,
          "rally_max": 0.35,
          "pb_min": -0.10,
          "pb_max": -0.18,
          "mdd_warn": -0.20,
      },
      "00981A": {
          "rally_warn": 0.30,
          "rally_max": 0.45,
          "pb_min": -0.15,
          "pb_max": -0.25,
          "mdd_warn": -0.25,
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
    win_20 = closes[max(0, i - 19) : i + 1]
    win_10 = closes[max(0, i - 9) : i + 1]

    s_high, s_low = max(win_90), min(win_90)
    ma60 = sum(win_60) / len(win_60)
    ma20 = sum(win_20) / len(win_20)

    # 3 日前的 20MA，判斷月線斜率是否翻揚或下彎
    prev_win_20 = closes[max(0, i - 22) : max(1, i - 2)]
    prev_ma20 = sum(prev_win_20) / len(prev_win_20)
    ma20_rising = ma20 > prev_ma20
    ma20_falling = ma20 < prev_ma20

    cur = closes[i]
    low_10d = min(win_10)
    no_new_low = (low_10d > s_low) or (cur >= s_low * 1.035)

    rally = (cur - s_low) / s_low if s_low > 0 else 0.0
    dd = (cur - s_high) / s_high if s_high > 0 else 0.0
    r120 = rank_120d_map.get(d, 50.0)

    above_ma60 = cur >= ma60
    above_ma20 = cur >= ma20

    # ★ code = 2 右側買點三重濾網：
    # (1) 當日不可收黑（擋掉 2026-12-04 類型長黑大跌日因月線斜率滯後誤亮買點）
    day_ret = (
        (cur - closes[i - 1]) / closes[i - 1]
        if (i >= 1 and closes[i - 1] > 0)
        else 0.0
    )
    # (2) 須連續 2 個交易日站穩 20MA（擋掉單日假突破）
    if i >= 1:
      prev_1d_win_20 = closes[max(0, i - 20) : i]
      prev_1d_ma20 = sum(prev_1d_win_20) / len(prev_1d_win_20)
      above_ma20_2d = above_ma20 and (closes[i - 1] >= prev_1d_ma20)
    else:
      above_ma20_2d = False
    # (3) 權值核心台積電不可處於空頭排列（-1）
    tsmc_not_bearish = (
        (tsmc_state_map.get(d, 0) >= 0)
        if isinstance(tsmc_state_map, dict)
        else True
    )

    code = 0
    if (
        (dd <= -0.18 or r120 <= 25.0)
        and no_new_low
        and above_ma20_2d
        and ma20_rising
        and day_ret >= 0.0
        and tsmc_not_bearish
    ):
      code = 2
    elif (dd <= cfg["mdd_warn"] or (dd < cfg["pb_max"] and not above_ma60)) and (
        not above_ma20
    ):
      code = -2
    elif (-0.18 < dd <= -0.05) and (not above_ma20) and ma20_falling:
      code = -3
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


# ==========================================
# 共用核心：方案 A 統一 Z-Score 計算引擎（與前端 index.html 100% 同步）
# ==========================================
ACTIVE_ETF_FILE = globals().get("ACTIVE_ETF_FILE", "active_etf.json")


def calc_unified_zscore_map(
    series_a, series_b, window=15, ema_span=3, cutoff_date=None
):
  """
  全站統一 Z-Score 演算法：
    - 短週期 (window <= 20)：3 日 EMA 平滑 + 60 日均線防塌陷錨定 (0.8 * M_win + 0.2 * M_60)
    - 長週期 (window > 20)：原始比值滾動 Z-Score（避免過度鈍化）
  """
  if not isinstance(series_a, dict) or not isinstance(series_b, dict):
    return {}
  cd = sorted(
      d
      for d in (set(series_a.keys()) & set(series_b.keys()))
      if (cutoff_date is None or d <= cutoff_date)
      and series_a.get(d) is not None
      and series_b.get(d) is not None
      and float(series_a[d]) > 0
      and float(series_b[d]) > 0
  )
  if len(cd) < window:
    return {}

  rats = [float(series_a[d]) / float(series_b[d]) for d in cd]
  use_smooth_anchor = window <= 20

  if use_smooth_anchor:
    alpha = 2.0 / (ema_span + 1.0)
    vals = []
    ema_v = rats[0]
    for r in rats:
      ema_v = alpha * r + (1.0 - alpha) * ema_v
      vals.append(ema_v)
  else:
    vals = rats

  z_map = {}
  for i in range(window - 1, len(cd)):
    sl = vals[i - window + 1 : i + 1]
    m_short = sum(sl) / float(window)
    std = math.sqrt(sum((x - m_short) ** 2 for x in sl) / float(window))
    if use_smooth_anchor and i >= 59:
      m_60 = sum(vals[i - 59 : i + 1]) / 60.0
      m = 0.8 * m_short + 0.2 * m_60
    else:
      m = m_short
    z_map[cd[i]] = round((vals[i] - m) / std, 2) if std > 1e-12 else 0.0
  return z_map


def calc_pair_zscores_plan_a(
    series_a, series_b, last_n=30, ema_span=3, cutoff_date=None
):
  """方案 A 多尺度 Z-Score 快照（與圖表統一公式，不依賴舊版 calc_pair_zscores）"""
  z15_map = calc_unified_zscore_map(
      series_a, series_b, window=15, ema_span=ema_span, cutoff_date=cutoff_date
  )
  z40_map = calc_unified_zscore_map(
      series_a, series_b, window=40, ema_span=ema_span, cutoff_date=cutoff_date
  )
  z60_map = calc_unified_zscore_map(
      series_a, series_b, window=60, ema_span=ema_span, cutoff_date=cutoff_date
  )
  z120_map = calc_unified_zscore_map(
      series_a, series_b, window=120, ema_span=ema_span, cutoff_date=cutoff_date
  )

  all_d = sorted(set(z15_map.keys()) | set(z40_map.keys()) | set(z60_map.keys()))
  latest_d = all_d[-1] if all_d else None
  tail_d = all_d[-last_n:] if all_d else []

  return {
      "latest_date": latest_d,
      "formula_short": f"EMA{ema_span}+M60_anchor",
      "formula_long": "raw",
      "z15_now": z15_map.get(latest_d) if latest_d else None,
      "z40_now": z40_map.get(latest_d) if latest_d else None,
      "z60_now": z60_map.get(latest_d) if latest_d else None,
      "z120_now": z120_map.get(latest_d) if latest_d else None,
      "tail_dates": tail_d,
      "z15_series": [z15_map.get(d) for d in tail_d],
      "z40_series": [z40_map.get(d) for d in tail_d],
      "z60_series": [z60_map.get(d) for d in tail_d],
  }


def calc_composite_fund_nav_series(merged_all, cutoff_date=None):
  """
  建立「四檔主動基金等權重日報酬合成指數」（避免單一基金缺漏或除息造成失真），
  供方案 A 股內輪動副軸（四檔平均 ÷ 00935）進行一致且可驗證的 Z-Score 計算。
  """
  all_dates = sorted(
      set().union(
          *(
              [
                  d
                  for d in (merged_all.get(fn, {}) or {}).keys()
                  if cutoff_date is None or d <= cutoff_date
              ]
              for fn in FUNDS
          )
      )
  )
  if not all_dates:
    return {}

  idx_val = 100.0
  comp_map = {all_dates[0]: round(idx_val, 6)}
  for i in range(1, len(all_dates)):
    prev_d, cur_d = all_dates[i - 1], all_dates[i]
    rets = []
    for fn in FUNDS:
      fm = merged_all.get(fn, {})
      p0, p1 = fm.get(prev_d), fm.get(cur_d)
      if p0 and p1 and float(p0) > 0 and float(p1) > 0:
        rets.append((float(p1) / float(p0)) - 1.0)
    if rets:
      idx_val *= 1.0 + (sum(rets) / len(rets))
    comp_map[cur_d] = round(idx_val, 6)
  return comp_map


# ==========================================
# 預留掛勾：讀取 active_etf.json（主動式 ETF 防禦水位，無檔案時靜默略過）
# ==========================================
def load_active_etf_snapshot(target_date, path=ACTIVE_ETF_FILE):
  """
  從獨立腳本產出的 active_etf.json 讀取 <= target_date 的最新一筆法人防禦溫度計數據。
  嚴格防未來函數；檔案尚未建立或格式異常時回傳 None，不中斷主系統流程。
  """
  if not path or not os.path.exists(path):
    return None
  try:
    with open(path, "r", encoding="utf-8") as f:
      payload = json.load(f)
    comp = payload.get("composite", [])
    if not isinstance(comp, list) or not comp:
      return None
    valid_rows = [
        r
        for r in comp
        if isinstance(r, dict)
        and r.get("date")
        and (not target_date or r["date"] <= target_date)
    ]
    if not valid_rows:
      return None
    valid_rows.sort(key=lambda x: x["date"])
    latest = valid_rows[-1]
    prev = valid_rows[-2] if len(valid_rows) >= 2 else None

    # 計算單日防禦現金變動（供判讀右側回補訊號）
    cash_chg_1d = None
    if (
        prev
        and latest.get("nav_w_cash_pct") is not None
        and prev.get("nav_w_cash_pct") is not None
    ):
      cash_chg_1d = round(
          float(latest["nav_w_cash_pct"]) - float(prev["nav_w_cash_pct"]), 2
      )

    # 同步擷取各檔最新真實防禦現金比（若有）
    per_etf = {}
    etfs_obj = payload.get("etfs", {})
    if isinstance(etfs_obj, dict):
      for sym, rows in etfs_obj.items():
        if not isinstance(rows, list):
          continue
        vr = [
            x
            for x in rows
            if isinstance(x, dict)
            and x.get("date")
            and (not target_date or x["date"] <= target_date)
        ]
        if vr:
          vr.sort(key=lambda x: x["date"])
          per_etf[sym] = {
              "date": vr[-1]["date"],
              "true_defensive_cash_pct": vr[-1].get("true_defensive_cash_pct"),
              "offensive_weight": vr[-1].get("offensive_weight"),
              "signal": vr[-1].get("signal"),
          }

    return {
        "date": latest["date"],
        "nav_w_cash_pct": latest.get("nav_w_cash_pct"),
        "eq_avg_cash_pct": latest.get("eq_avg_cash_pct"),
        "eq_avg_offensive_pct": latest.get("eq_avg_offensive_pct"),
        "composite_zscore_60d": latest.get("composite_zscore_60d"),
        "cash_chg_1d": cash_chg_1d,
        "market_signal": latest.get("market_signal"),
        "etf_count": latest.get("etf_count"),
        "per_etf_latest": per_etf,
    }
  except Exception:
    return None


# ==========================================
# 程式框 5 / 8：盤後完整性閘門與四維度快照匯出 (market_raw.json)
# ==========================================
def check_postmarket_ready(target_date, merged_all, benchmarks_out, chips_daily):
  """檢查指定交易日的盤後五大核心資料是否全數齊全，防止半成品寫入 market_raw.json 與 AI 報告"""
  missing = []
  c = (chips_daily or {}).get(target_date, {})

  for bk in ("加權指數", "00935", "00865B"):
    if target_date not in benchmarks_out.get(bk, {}):
      missing.append(f"{bk}收盤價")

  missing_funds = [
      fn for fn in FUNDS if target_date not in merged_all.get(fn, {})
  ]
  if missing_funds:
    missing.append(f"基金淨值({len(missing_funds)}檔未出)")

  has_spot = (
      abs(float(c.get("上市_外資買賣超_億", 0.0))) > 0
      or abs(float(c.get("上市_投信買賣超_億", 0.0))) > 0
  )
  if not has_spot:
    missing.append("上市三大法人現貨")

  if int(c.get("台指期_外資淨未平倉_口", 0)) == 0:
    missing.append("台指期外資未平倉")

  has_margin = (
      float(c.get("上市融資餘額_億", 0.0)) > 100
      and "大盤融資維持率_%" in c
      and c.get("大盤融資維持率_%") is not None
      and float(c.get("大盤融資維持率_%", 0.0)) > 50
  )
  if not has_margin:
    missing.append("上市融資餘額/維持率")

  return (len(missing) == 0), missing


def find_latest_complete_date(
    merged_all, benchmarks_out, chips_daily, lookback=10
):
  """從加權指數最近交易日往回找，回傳最新一個盤後資料完全齊全的交易日"""
  twii_dates = sorted(benchmarks_out.get("加權指數", {}).keys(), reverse=True)
  for idx, d in enumerate(twii_dates[:lookback]):
    is_ready, missing = check_postmarket_ready(
        d, merged_all, benchmarks_out, chips_daily
    )
    if is_ready:
      return d
    if idx == 0:
      print(
          f"⏳ [盤後防呆] {d} 盤後資料尚未齊全（尚缺：{'、'.join(missing)}），回退至前一個完整交易日",
          flush=True,
      )
  return None


def export_market_raw_json(
    merged_all, benchmarks_out, chips_daily, output_path=RAW_FILE, keep_days=300
):
  twii = benchmarks_out.get("加權指數", {})
  otc = benchmarks_out.get("櫃買指數", {})
  p_2330 = benchmarks_out.get("台積電(2330)", {})
  p_935 = benchmarks_out.get("00935", {})
  p_981a = benchmarks_out.get("00981A", {})
  p_865b = benchmarks_out.get("00865B", {})

  dates = sorted(twii.keys())
  if not dates:
    return

  ready_date = find_latest_complete_date(
      merged_all, benchmarks_out, chips_daily
  )
  if not ready_date:
    print(
        "⚠️ [盤後防呆] 近期查無盤後資料齊全的交易日，略過寫入 market_raw.json",
        flush=True,
    )
    return
  dates = [d for d in dates if d <= ready_date]

  # 1. 大盤每日 120 日宏觀位階百分位
  rank_120d_map = {}
  for i, d in enumerate(dates):
    win = [twii[x] for x in dates[max(0, i - 119) : i + 1]]
    rank_120d_map[d] = (
        round((sum(1 for v in win if v <= twii[d]) / len(win)) * 100, 1)
        if len(win) >= 20
        else 50.0
    )

  # 2. 台積電趨勢狀態（供 code = 2 濾網與 macro_4d 共用）
  tsmc_dates = sorted(d for d in p_2330.keys() if d <= ready_date)
  tsmc_state_map = {}
  for i, d in enumerate(tsmc_dates):
    if i >= 20:
      ma20 = sum(p_2330[x] for x in tsmc_dates[i - 19 : i + 1]) / 20
      prev_ma20 = sum(p_2330[x] for x in tsmc_dates[i - 22 : i - 2]) / 20
      cur = p_2330[d]
      tsmc_state_map[d] = (
          1
          if (cur >= ma20 and ma20 >= prev_ma20)
          else (-1 if (cur < ma20 and ma20 < prev_ma20) else 0)
      )

  # 3. 00935 與 00981A 五階段轉折（啟用 code = 2 三重濾網）
  sig_935 = compute_swing_signals(
      p_935, rank_120d_map, "00935", tsmc_state_map=tsmc_state_map
  )
  sig_981a = compute_swing_signals(
      p_981a, rank_120d_map, "00981A", tsmc_state_map=tsmc_state_map
  )

  # 4. 統一使用 calc_unified_zscore_map 計算 15日 Z（EMA3 + 60日防塌陷錨定）
  bond_z15_map = calc_unified_zscore_map(
      p_935, p_865b, window=15, ema_span=3, cutoff_date=ready_date
  )
  comp_fund_map = calc_composite_fund_nav_series(
      merged_all, cutoff_date=ready_date
  )
  comp_alpha_z15_map = calc_unified_zscore_map(
      comp_fund_map, p_935, window=15, ema_span=3, cutoff_date=ready_date
  )

  # 5. 彙整每日籌碼、技術與四維度指標寫入 market_raw.json
  otc_dates = sorted(d for d in otc.keys() if d <= ready_date)
  otc_idx_map = {od: idx for idx, od in enumerate(otc_dates)}

  f_streak, t_streak = 0, 0
  last_valid_maint = None
  raw_out = {}
  start_idx = max(0, len(dates) - keep_days)

  for i, d in enumerate(dates):
    c = chips_daily.get(d, {})
    f_twse = round(float(c.get("上市_外資買賣超_億", 0.0)), 1)
    t_twse = round(float(c.get("上市_投信買賣超_億", 0.0)), 1)
    f_streak = (
        (f_streak + 1 if f_streak > 0 else 1)
        if f_twse > 0
        else ((f_streak - 1 if f_streak < 0 else -1) if f_twse < 0 else 0)
    )
    t_streak = (
        (t_streak + 1 if t_streak > 0 else 1)
        if t_twse > 0
        else ((t_streak - 1 if t_streak < 0 else -1) if t_twse < 0 else 0)
    )

    otc_pct = 0.0
    if d in otc_idx_map and otc_idx_map[d] > 0:
      prev_od = otc_dates[otc_idx_map[d] - 1]
      if otc[prev_od] > 0:
        otc_pct = round(((otc[d] - otc[prev_od]) / otc[prev_od]) * 100, 2)
    elif len(otc_dates) >= 2 and otc_dates[-1] < d:
      last_od, prev_od = otc_dates[-1], otc_dates[-2]
      if otc[prev_od] > 0:
        otc_pct = round(((otc[last_od] - otc[prev_od]) / otc[prev_od]) * 100, 2)

    m_bal = round(float(c.get("上市融資餘額_億", 0.0)), 1)
    prev_20_d = dates[max(0, i - 20)]
    m_20_bal = float(chips_daily.get(prev_20_d, {}).get("上市融資餘額_億", m_bal))
    m_band_chg = (
        round(m_bal - m_20_bal, 1) if (m_bal > 0 and m_20_bal > 0) else 0.0
    )

    raw_maint = c.get("大盤融資維持率_%")
    if isinstance(raw_maint, (int, float)) and raw_maint > 50:
      maint_val = round(float(raw_maint), 1)
      last_valid_maint = maint_val
    else:
      maint_val = last_valid_maint if last_valid_maint is not None else 160.0

    if i >= start_idx:
      raw_out[d] = {
          "c": round(float(twii[d]), 2),
          "r": rank_120d_map[d],
          "f_s": [
              f_twse,
              otc_pct,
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
              maint_val,
          ],
          "etf_935": sig_935.get(d, []),
          "etf_981a": sig_981a.get(d, []),
          # macro_4d: [四檔合成主動÷00935 15日Z, 00935÷00865B 15日Z, 台積電趨勢狀態]
          "macro_4d": [
              comp_alpha_z15_map.get(d, 0.0),
              bond_z15_map.get(d, 0.0),
              tsmc_state_map.get(d, 0),
          ],
      }

  with open(output_path, "w", encoding="utf-8") as f:
    json.dump(raw_out, f, ensure_ascii=False, separators=(",", ":"))
  print(
      f"✅ 已產出四維度升級版 {output_path}（共 {len(raw_out)} 交易日，最新完整日：{ready_date}）",
      flush=True,
  )
    
# ==========================================
# 程式框 6 / 8：近 20/60 日籌碼統計快照與多尺度 Z-Score 計算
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

def calc_pair_zscores(
    series_a,
    series_b,
    windows=(15, 40, 60, 120),
    last_n=30,
    ema_span=3,
    crash_thresh=-0.025,
):
  """計算比值 (A / B) 的 15/40/60/120日 Z-Score（含短週期3日EMA平滑、60日均線防塌陷與暴跌凍結旗標）"""
  common_dates = sorted(set(series_a.keys()) & set(series_b.keys()))
  ratios, valid_dates, vals_a = [], [], []
  for d in common_dates:
    if series_b[d] and series_b[d] > 0 and series_a[d] is not None:
      ratios.append(series_a[d] / series_b[d])
      vals_a.append(series_a[d])
      valid_dates.append(d)

  res = {"latest_date": valid_dates[-1] if valid_dates else None}

  if len(vals_a) >= 2 and vals_a[-2] > 0:
    a_ret = (vals_a[-1] - vals_a[-2]) / vals_a[-2]
    res["a_ret_pct"] = round(a_ret * 100, 2)
    res["crash_freeze"] = a_ret < crash_thresh
  else:
    res["a_ret_pct"] = 0.0
    res["crash_freeze"] = False

  if len(ratios) >= 20:
    r_120 = ratios[-120:]
    r_min, r_max, r_cur = min(r_120), max(r_120), r_120[-1]
    pct_120 = (
        round(((r_cur - r_min) / (r_max - r_min)) * 100, 1)
        if (r_max - r_min) > 1e-12
        else 50.0
    )
    res["rank_120d_pct"] = pct_120

  smooth_ratios = []
  if ratios:
    alpha = 2.0 / (ema_span + 1.0)
    ema_v = ratios[0]
    for r in ratios:
      ema_v = alpha * r + (1.0 - alpha) * ema_v
      smooth_ratios.append(ema_v)

  for w in windows:
    n_keep = last_n if w in (15, 40) else 5
    z_list = []
    target_seq = smooth_ratios if w <= 20 else ratios
    if len(target_seq) >= w:
      start_idx = max(w - 1, len(target_seq) - n_keep)
      for idx in range(start_idx, len(target_seq)):
        sl = target_seq[idx - w + 1 : idx + 1]
        m_short = sum(sl) / w
        std_v = math.sqrt(sum((x - m_short) ** 2 for x in sl) / w)
        if w <= 20 and idx >= 59:
          m_60 = sum(target_seq[idx - 59 : idx + 1]) / 60.0
          mean_v = 0.8 * m_short + 0.2 * m_60
        else:
          mean_v = m_short
        z_list.append(
            round((target_seq[idx] - mean_v) / std_v, 2) if std_v > 1e-12 else 0.0
        )
    if w in (15, 40):
      res[f"z{w}_seq"] = z_list
    res[f"z{w}_now"] = z_list[-1] if z_list else None
  return res

# ==========================================
# 程式框 7 / 8：硬數據文字錨點（含方案 A 雙軸 + 上櫃法人 + active_etf.json 掛勾）
# ==========================================
def format_raw_anchor_text(
    target_date,
    raw_file=RAW_FILE,
    merged_all=None,
    benchmarks_out=None,
    real_z_avgs=None,
    active_etf_snap=None,
):
  """從 market_raw.json、淨值、跨資產基準與 active_etf.json 提取硬數據文字錨點，強制注入 Prompt"""
  if not os.path.exists(raw_file):
    return ""
  code_labels = {
      0: "趨勢行進中",
      1: "🟢 多頭技術性回測買點（守季線）",
      2: "🟢 底部完成測試（不再破底＋連兩日站穩翻揚月線＋收紅＋台積電非空頭）",
      -1: "🔴 波段漲幅滿足／過熱警戒",
      -3: "⚠️ 早期動能轉弱預警（跌破月線且月線下彎）",
      -2: "🛑 系統性大回檔主跌段（仍在破底且壓在月線下）",
  }
  try:
    with open(raw_file, "r", encoding="utf-8") as f:
      raw_all = json.load(f)
    r = raw_all.get(target_date)
    if not r:
      return ""

    disk_data = None
    if merged_all is None or benchmarks_out is None:
      if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as df:
          disk_data = json.load(df)
    funds_source = (
        merged_all
        if merged_all is not None
        else (disk_data.get("funds", {}) if disk_data else {})
    )
    bench_source = (
        benchmarks_out
        if benchmarks_out is not None
        else (disk_data.get("benchmarks", {}) if disk_data else {})
    )

    def get_series_change(s_map, ref_date, is_bps=False, unit=""):
      if not isinstance(s_map, dict) or not s_map:
        return "無資料"
      valid_ds = [d for d in sorted(s_map.keys()) if d <= ref_date]
      if not valid_ds:
        return "無資料"
      cur_d = valid_ds[-1]
      cur_v = s_map[cur_d]
      if len(valid_ds) < 2:
        return f"{cur_v:.2f}{unit} ({cur_d})"
      prev_v = s_map[valid_ds[-2]]
      diff = cur_v - prev_v
      if is_bps:
        bps = diff * 100
        return f"{cur_v:.2f}% ({bps:+.1f} bps)"
      pct = (diff / prev_v) * 100 if prev_v != 0 else 0.0
      return f"{cur_v:,.2f}{unit} ({diff:+.2f} / {pct:+.2f}%)"

    # 1. 加權指數單日漲跌
    sorted_raw_dates = sorted(raw_all.keys())
    twii_chg_str = "無前日資料"
    twii_day_pct = 0.0
    if target_date in sorted_raw_dates:
      t_idx = sorted_raw_dates.index(target_date)
      if t_idx > 0:
        prev_c = raw_all[sorted_raw_dates[t_idx - 1]].get("c")
        cur_c = r.get("c")
        if prev_c and cur_c and prev_c > 0:
          diff_pts = cur_c - prev_c
          twii_day_pct = (diff_pts / prev_c) * 100
          twii_chg_str = f"{diff_pts:+.2f} 點 ({twii_day_pct:+.2f}%)"

    # 2. 四檔主動基金單日漲跌幅平均
    fund_rets = []
    if isinstance(funds_source, dict):
      for fn in FUNDS:
        nav_map = funds_source.get(fn, {})
        if target_date in nav_map:
          f_dates = sorted(nav_map.keys())
          f_idx = f_dates.index(target_date)
          if f_idx > 0 and nav_map[f_dates[f_idx - 1]] > 0:
            prev_nav = nav_map[f_dates[f_idx - 1]]
            cur_nav = nav_map[target_date]
            fund_rets.append(((cur_nav - prev_nav) / prev_nav) * 100)

    avg_fund_pct = (sum(fund_rets) / len(fund_rets)) if fund_rets else 0.0
    avg_fund_chg_str = (
        f"{avg_fund_pct:+.2f}%（{len(fund_rets)} 檔平均）"
        if fund_rets
        else "當日淨值尚未全數更新"
    )
    crash_freeze = (avg_fund_pct <= -2.5) or (twii_day_pct <= -2.0)

    # 3. 跨資產指標
    otc_str = get_series_change(bench_source.get("櫃買指數", {}), target_date)
    fx_str = get_series_change(
        bench_source.get("美元兌台幣", {}), target_date, unit=" 元"
    )
    sox_str = get_series_change(bench_source.get("費城半導體", {}), target_date)
    tnx_str = get_series_change(
        bench_source.get("美債10Y殖利率", {}), target_date, is_bps=True
    )

    fs, fo = r.get("f_s", [0, 0, 0]), r.get("f_o", [0, 0])
    ts, to = r.get("t_s", [0, 0, 0]), r.get("t_o", [0, 0])
    ds, do_ = r.get("d_s", [0, 0]), r.get("d_o", [0, 0])
    m = r.get("m", [0, 0, 0, 160.0])
    e935 = r.get("etf_935", [])
    e981a = r.get("etf_981a", [])
    lbl_935 = code_labels.get(e935[3], "趨勢行進中") if len(e935) >= 4 else "無"
    lbl_981a = code_labels.get(e981a[3], "趨勢行進中") if len(e981a) >= 4 else "無"

    # 4. 方案 A 雙軸 Z-Score 硬錨點
    dual_z_block = ""
    if isinstance(real_z_avgs, dict):
      dual_z_block = (
          f"- 股債攻守主軸(00935 ÷ 00865B，控總持股)："
          f"15日Z(EMA3+60錨)={real_z_avgs.get('z15_avg', 0):+.2f} ｜ "
          f"40日Z(原始)={real_z_avgs.get('z40_avg', 0):+.2f} ｜ "
          f"60日Z(原始)={real_z_avgs.get('z60_avg', 0):+.2f}\n"
          f"- 股內輪動副軸(四檔合成主動 ÷ 00935，權值vs成長)："
          f"15日Z(EMA3+60錨)={real_z_avgs.get('alpha_z15_avg', 0):+.2f} ｜ "
          f"40日Z(原始)={real_z_avgs.get('alpha_z40_avg', 0):+.2f} ｜ "
          f"60日Z(原始)={real_z_avgs.get('alpha_z60_avg', 0):+.2f}\n"
      )

    # 5. 預留：主動式 ETF 法人防禦溫度計（active_etf.json，有資料才注入）
    active_etf_block = ""
    if isinstance(active_etf_snap, dict) and active_etf_snap.get(
        "nav_w_cash_pct"
    ) is not None:
      sig_lbl = active_etf_snap.get("market_signal") or "無特殊轉折訊號"
      chg_txt = (
          f"（單日 {active_etf_snap['cash_chg_1d']:+.2f}%）"
          if active_etf_snap.get("cash_chg_1d") is not None
          else ""
      )
      off_txt = (
          f"{active_etf_snap['eq_avg_offensive_pct']:.1f}%"
          if active_etf_snap.get("eq_avg_offensive_pct") is not None
          else "無資料"
      )
      z60_txt = (
          f"{active_etf_snap['composite_zscore_60d']:+.2f}"
          if active_etf_snap.get("composite_zscore_60d") is not None
          else "無資料"
      )
      active_etf_block = (
          f"\n【主動式 ETF 法人防禦溫度計（資料日：{active_etf_snap.get('date')}，第二線同步確認指標）】\n"
          f"- {active_etf_snap.get('etf_count', 6)} 檔規模加權真實防禦現金比(已扣期貨名目價值)："
          f"{active_etf_snap['nav_w_cash_pct']:.2f}%{chg_txt} ｜ 60日Z-Score：{z60_txt}\n"
          f"- 等權平均高 Beta 攻擊股權重：{off_txt} ｜ 當前偵測訊號：{sig_lbl}\n"
      )

    return f"""
【強制引用硬數據基準（{target_date}，嚴禁省略數字或改用模糊形容詞）】
- 加權指數表現：收盤 {r.get('c')} 點 ｜ 單日漲跌 {twii_chg_str} ｜ 120日宏觀位階百分位：{r.get('r')}% ｜ crash_freeze={str(crash_freeze).lower()}
- 櫃買指數(中小型風向)：{otc_str}（單日漲跌幅 {fs[1]:+.2f}%）
- 四檔主動基金單日表現：平均漲跌幅 {avg_fund_chg_str}
{dual_z_block}- 跨資產宏觀與匯率：美元兌台幣 {fx_str} ｜ 費城半導體 {sox_str} ｜ 美債10Y殖利率 {tnx_str}
- 外資動向：上市現貨 {fs[0]:+.1f}億（連買賣 {fs[2]} 日）；台指期淨未平倉 {fo[0]:+,d}口（單日增減 {fo[1]:+,d}口）
- 投信動向：上市現貨 {ts[0]:+.1f}億 / 上櫃現貨 {ts[1]:+.1f}億（連買賣 {ts[2]} 日）；台指期淨未平倉 {to[0]:+,d}口（單日增減 {to[1]:+,d}口）
- 自營商動向(短線避險溫度計)：上市現貨 {ds[0]:+.1f}億 / 上櫃現貨 {ds[1]:+.1f}億；台指期淨未平倉 {do_[0]:+,d}口（單日增減 {do_[1]:+,d}口）
- 大盤融資：餘額 {m[0]:,.1f}億 / 單日 {m[1]:+.1f}億 / 近20日波段 {m[2]:+.1f}億 / 融資維持率 {m[3]:.1f}%
- 00935 波段偵測：{lbl_935}（波段漲幅 {e935[1] if len(e935)>=2 else 0}% / 高點回撤 {e935[2] if len(e935)>=3 else 0}%）
- 00981A 波段偵測：{lbl_981a}（波段漲幅 {e981a[1] if len(e981a)>=2 else 0}% / 高點回撤 {e981a[2] if len(e981a)>=3 else 0}%）{active_etf_block}
"""
  except Exception:
    return ""


# ==========================================
# 程式框 7 & 8 / 8：方案 A 雙軸快照與 Gemini 結構化策略生成
# ==========================================
def generate_zscore_and_ai_summary(merged_all, benchmarks_out, chips_daily=None):
  """整合方案 A 雙軸統一 Z-Score + 籌碼/融資 + active_etf.json（若有），盤後齊全後才產出 AI 策略"""
  tw_now = (
      datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)
  ).strftime("%Y-%m-%d %H:%M:%S CST")

  # ★ 盤後防呆：鎖定最新完整交易日
  ready_date = find_latest_complete_date(
      merged_all, benchmarks_out, chips_daily or {}
  )
  if not ready_date:
    print(
        "⏳ [AI 防呆] 找不到盤後資料齊全的交易日，暫緩更新 latest.json 與 AI 報告",
        flush=True,
    )
    return

  def _slice_upto(d_map, cutoff):
    return {k: v for k, v in (d_map or {}).items() if k <= cutoff}

  funds_clean = {
      fn: _slice_upto(merged_all.get(fn, {}), ready_date) for fn in FUNDS
  }
  bench_clean = {
      bn: _slice_upto(benchmarks_out.get(bn, {}), ready_date)
      for bn in BENCHMARKS
  }
  chips_clean = _slice_upto(chips_daily or {}, ready_date)

  # 計算方案 A 統一 Z-Score 序列（短週期 EMA3 + 60日防塌陷錨定；長週期原始值）
  pairs_to_track = {}
  for f_name in FUNDS:
    for b_name in ("00935", "00865B", "台積電(2330)"):
      pairs_to_track[f"{f_name} ÷ {b_name}"] = calc_pair_zscores_plan_a(
          funds_clean.get(f_name, {}),
          bench_clean.get(b_name, {}),
          last_n=30,
          cutoff_date=ready_date,
      )

  # 主軸：股債攻守 (00935 ÷ 00865B)
  bond_pair = calc_pair_zscores_plan_a(
      bench_clean.get("00935", {}),
      bench_clean.get("00865B", {}),
      last_n=30,
      cutoff_date=ready_date,
  )
  pairs_to_track["00935 ÷ 00865B"] = bond_pair

  # 副軸：股內輪動 (四檔合成主動基金等權指數 ÷ 00935)
  comp_fund_map = calc_composite_fund_nav_series(
      funds_clean, cutoff_date=ready_date
  )
  alpha_pair = calc_pair_zscores_plan_a(
      comp_fund_map,
      bench_clean.get("00935", {}),
      last_n=30,
      cutoff_date=ready_date,
  )
  pairs_to_track["四檔合成主動 ÷ 00935"] = alpha_pair

  real_z_avgs = {
      "axis_mode": "plan_a_dual_axis",
      "primary_pair": "00935 ÷ 00865B",
      "z15_avg": bond_pair.get("z15_now") if bond_pair.get("z15_now") is not None else 0.0,
      "z40_avg": bond_pair.get("z40_now") if bond_pair.get("z40_now") is not None else 0.0,
      "z60_avg": bond_pair.get("z60_now") if bond_pair.get("z60_now") is not None else 0.0,
      "alpha_pair": "四檔主動基金平均 ÷ 00935",
      "alpha_z15_avg": alpha_pair.get("z15_now") if alpha_pair.get("z15_now") is not None else 0.0,
      "alpha_z40_avg": alpha_pair.get("z40_now") if alpha_pair.get("z40_now") is not None else 0.0,
      "alpha_z60_avg": alpha_pair.get("z60_now") if alpha_pair.get("z60_now") is not None else 0.0,
  }

  chips_data = build_chips_snapshot_from_daily(chips_clean, days=20)
  latest_date = ready_date

  # 預留掛勾：若專案內存在 active_etf.json，一併載入供 latest.json 與 AI 判讀
  active_etf_snap = load_active_etf_snapshot(latest_date, path=ACTIVE_ETF_FILE)

  full_snapshot = {
      "updated_at": tw_now,
      "latest_market_date": latest_date,
      "axis_mode": "plan_a_dual_axis",
      "baseline_allocation": {
          "主動式基金": 25,
          "00935": 25,
          "00865B": 25,
          "台幣定存": 25,
      },
      "real_zscore_averages": real_z_avgs,
      "z_scores_multi_horizon": pairs_to_track,
      "chips_and_macro": chips_data,
      "active_etf_defense": active_etf_snap,
  }

  with open("latest.json", "w", encoding="utf-8") as f:
    json.dump(full_snapshot, f, ensure_ascii=False, indent=2)
  print(
      f"✅ 已產出 latest.json（方案 A 雙軸｜基準完整日：{latest_date}"
      f"{'｜已掛載 active_etf.json' if active_etf_snap else ''}）",
      flush=True,
  )

  api_key = os.environ.get("GEMINI_API_KEY", "").strip()
  if not api_key:
    print("ℹ️ 未偵測到 GEMINI_API_KEY，跳過生成 commentary.json", flush=True)
    return

  if os.path.exists("commentary.json") and latest_date:
    try:
      with open("commentary.json", "r", encoding="utf-8") as f:
        old_c = json.load(f)
      old_struct = old_c.get("structured", {})
      old_chips = old_struct.get("1_chips", {})
      old_z2 = old_struct.get("2_zscore", {})
      old_margin_str = str(old_chips.get("margin", ""))
      old_foreign_str = str(old_chips.get("foreign_oi", ""))
      is_valid_margin = (
          ("0.07億" not in old_margin_str)
          and ("0.03億" not in old_margin_str)
          and ("餘額0.0億" not in old_margin_str)
          and ("餘額 0.0億" not in old_margin_str)
          and bool(re.search(r"[1-9],?\d{3}", old_margin_str))
      )
      is_valid_futures = (
          ("淨未平倉 0口" not in old_foreign_str)
          and ("淨未平倉 +0口" not in old_foreign_str)
      )
      is_plan_a = old_z2.get("axis_mode") == "plan_a_dual_axis"
      if (
          old_c.get("market_date") == latest_date
          and isinstance(old_struct, dict)
          and is_valid_margin
          and is_valid_futures
          and is_plan_a
      ):
        append_daily_ai_history(
            latest_date, old_struct, history_path=HISTORY_FILE
        )
        print(
            f"ℹ️ {latest_date} 的方案 A 雙軸 AI 策略已存在並同步至 {HISTORY_FILE}，略過重複生成",
            flush=True,
        )
        return
      elif old_c.get("market_date") == latest_date and not is_plan_a:
        print(
            f"🔄 偵測到 {latest_date} 為舊版口徑，將自動升級重算為方案 A 雙軸格式...",
            flush=True,
        )
    except Exception:
      pass

  past_3_days_context = []
  if os.path.exists(HISTORY_FILE) and latest_date:
    try:
      with open(HISTORY_FILE, "r", encoding="utf-8") as f:
        hist_all = json.load(f)
      prev_dates = sorted(d for d in hist_all.keys() if d < latest_date)[-3:]
      for pd_str in prev_dates:
        z_prev = hist_all[pd_str].get("2_zscore", {})
        past_3_days_context.append({
            "date": pd_str,
            "axis_mode": z_prev.get("axis_mode", "legacy_fund_vs_00935"),
            "allocation": hist_all[pd_str].get("4_allocation", {}),
            "action": hist_all[pd_str]
            .get("5_execution", {})
            .get("action_type", ""),
            "zscore_summary": z_prev.get("summary", ""),
        })
    except Exception:
      pass

  raw_anchor_text = format_raw_anchor_text(
      latest_date,
      raw_file=RAW_FILE,
      merged_all=funds_clean,
      benchmarks_out=bench_clean,
      real_z_avgs=real_z_avgs,
      active_etf_snap=active_etf_snap,
  )

  active_etf_rule_txt = (
      "\n4. 【主動式 ETF 法人防禦溫度計判讀準則】：若上述基準包含 active_etf.json 數據，請將其定位為「第二線同步確認指標」（高點背離減碼、恐慌極值忌殺低、現金高檔驟降 ≥3% 為右側回補確認、反彈虛胖忌追高）。"
      if active_etf_snap
      else ""
  )

  try:
    from google import genai

    client = genai.Client(api_key=api_key)

    prompt = f"""
你是一位機構法人投資委員會的量化策略專員。
投資人的中性預設配置為：【主動式台股基金 25% / 00935 25% / 00865B 25% / 台幣定存 25%】（總和 100%）。
{raw_anchor_text}
請採用【方案 A 雙軸決策架構】綜合上述數據，嚴格只輸出一個合法的 JSON 物件（不要有任何 Markdown 標記或額外文字），包含以下 6 個鍵值，且 1_chips 的四個數值欄位必須完整帶出上述具體數字與增減口數：

{{
  "1_chips": {{
    "summary": "請根據今日數據撰寫約50字實質籌碼與波段結論，嚴禁照抄此說明",
    "foreign_oi": "外資上市 ±XX.X億（連買賣X日），櫃買指數 ±X.XX%；台指期淨未平倉 ±XX,XXX口（單日 ±X,XXX口）",
    "trust_oi": "投信上市 ±XX.X億/上櫃 ±XX.X億（連買賣X日）；台指期淨未平倉 ±XX,XXX口（單日 ±X,XXX口）",
    "margin": "大盤融資餘額X,XXX.X億 / 單日±XX.X億 / 波段±XXX.X億 / 融資維持率 XXX.X%",
    "rank_120d": "XX.X% ｜ 位階區間與波段狀態描述"
  }},
  "2_zscore": {{
    "summary": "請同時解讀【股債攻守主軸 00935÷00865B】與【股內輪動副軸 主動÷00935】約45字結論，嚴禁照抄此說明",
    "axis_mode": "plan_a_dual_axis",
    "primary_pair": "00935 ÷ 00865B",
    "z15_avg": {real_z_avgs["z15_avg"]},
    "z40_avg": {real_z_avgs["z40_avg"]},
    "z60_avg": {real_z_avgs["z60_avg"]},
    "alpha_pair": "四檔主動基金平均 ÷ 00935",
    "alpha_z15_avg": {real_z_avgs["alpha_z15_avg"]},
    "alpha_z40_avg": {real_z_avgs["alpha_z40_avg"]},
    "alpha_z60_avg": {real_z_avgs["alpha_z60_avg"]},
    "status": "股債與風格輪動狀態標籤"
  }},
  "3_scenarios": [
    {{"name": "低檔震盪築底", "prob": 50, "desc": "股債15日Z回測止穩但40日Z仍受壓，區間打底"}},
    {{"name": "強勢反轉向上", "prob": 35, "desc": "外資回補空單且股債40日Z突破0軸"}},
    {{"name": "輪動補跌破底", "prob": 15, "desc": "權值股轉弱且櫃買中小型同步承壓"}}
  ],
  "4_allocation": {{
    "fund": 25,
    "etf_00935": 25,
    "bond_00865B": 25,
    "cash": 25,
    "top_fund": "野村台灣運籌",
    "reason": "第一層說明總持股比例(主動+00935 vs 債+現金)依據，第二層說明股內偏主動或00935依據，嚴禁照抄範例"
  }},
  "5_execution": {{
    "action_type": "觀望防守",
    "current_stage": 0,
    "stages": [
      {{"step": "第1批 (3%)", "trigger": "股債15日Z(00935÷00865B)站上+0.25且單日止跌回穩", "est_level": "大盤止跌回穩 / 股債15日Z > +0.25"}},
      {{"step": "第2批 (3%)", "trigger": "股債15日Z回測0~+0.3不破確認走穩", "est_level": "回測15MA有守 / 股債40日Z > -0.5"}},
      {{"step": "第3批 (4%)", "trigger": "股債40日Z正式突破0軸確認趨勢翻多", "est_level": "站穩40MA / 股債40日Z > +0.1"}}
    ],
    "stop_loss": "股債15日Z跌破 -1.5 且 股債40日Z跌破 -2.0 時退回防禦配置"
  }},
  "6_advice": [
    "觀察指標1：請填入具體股債與股內輪動量化指標",
    "觀察指標2：請填入具體法人未平倉、融資維持率或主動ETF防禦水位指標",
    "其他建言：請填入具體風控或資金停泊建議"
  ]
}}

【方案 A 雙軸決策鐵律】
1. 3_scenarios 必須依照 prob 機率「由高到低」排序且總和為 100；4_allocation 四項總和必須為 100。
2. 第一層（控總持股：主動+00935 vs 00865B+定存）一律以【股債攻守主軸 00935 ÷ 00865B】判斷；第二層（股內權值 vs 中小型成長選邊）一律以【股內輪動副軸 四檔平均 ÷ 00935】判斷（正值＝成長擴散偏主動基金，負值＝台積電/權值集中偏 00935）。注意：前 3 日歷史紀錄若標記 legacy_fund_vs_00935，切勿與今日股債主軸數值混淆。
3. 【暴跌煞車與防假突破鐵律】：若 crash_freeze 為 true（基金單日跌逾 -2.5% 或大盤單日跌逾 -2%），或 00935/00981A 處於「-2 系統性大回檔主跌段」或「-3 早期動能轉弱預警」，即使任一短週期 Z-Score 翻正，也【嚴禁】觸發分批建倉或將股票總配置（fund + etf_00935）上調超過 50%，必須維持「觀望防守」直到單日止跌回穩且股債 15日Z 站穩 +0.25 以上！{active_etf_rule_txt}

【前 3 個交易日歷史 AI 策略參考】
{json.dumps(past_3_days_context, ensure_ascii=False)}

【今日完整量化與籌碼數據（基準日：{latest_date}）】
{json.dumps(full_snapshot, ensure_ascii=False)}
"""

    resp = None
    for model_name in (
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-3.5-flash-lite",
    ):
      try:
        resp = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config={
                "temperature": 0.0,
                "seed": 42,
                "max_output_tokens": 4096,
                "response_mime_type": "application/json",
            },
        )
        if resp and resp.text:
          print(f"✅ 成功使用模型 {model_name} 生成方案 A 結構化策略！", flush=True)
          break
      except Exception as m_err:
        print(f"⚠️ 嘗試模型 {model_name} 失敗: {m_err}", flush=True)

    if not resp or not resp.text:
      raise RuntimeError("所有備援模型皆無法取得回應")

    raw_txt = resp.text.strip()
    raw_txt = re.sub(r"^```(?:json)?\s*", "", raw_txt)
    raw_txt = re.sub(r"\s*```$", "", raw_txt).strip()
    first_b, last_b = raw_txt.find("{"), raw_txt.rfind("}")
    if first_b != -1 and last_b != -1:
      raw_txt = raw_txt[first_b : last_b + 1]
    structured_obj = json.loads(raw_txt)

    # 強制用 Python 精算結果覆蓋 2_zscore 雙軸數值，確保與圖表 100% 一致
    if not isinstance(structured_obj.get("2_zscore"), dict):
      structured_obj["2_zscore"] = {}
    structured_obj["2_zscore"].update({
        "axis_mode": "plan_a_dual_axis",
        "primary_pair": "00935 ÷ 00865B",
        "z15_avg": real_z_avgs["z15_avg"],
        "z40_avg": real_z_avgs["z40_avg"],
        "z60_avg": real_z_avgs["z60_avg"],
        "alpha_pair": "四檔主動基金平均 ÷ 00935",
        "alpha_z15_avg": real_z_avgs["alpha_z15_avg"],
        "alpha_z40_avg": real_z_avgs["alpha_z40_avg"],
        "alpha_z60_avg": real_z_avgs["alpha_z60_avg"],
    })

    if isinstance(structured_obj.get("3_scenarios"), list):
      structured_obj["3_scenarios"].sort(
          key=lambda x: x.get("prob", 0) if isinstance(x, dict) else 0,
          reverse=True,
      )

    commentary_payload = {
        "updated_at": tw_now,
        "market_date": latest_date,
        "axis_mode": "plan_a_dual_axis",
        "structured": structured_obj,
    }
    with open("commentary.json", "w", encoding="utf-8") as f:
      json.dump(commentary_payload, f, ensure_ascii=False, indent=2)

    if latest_date:
      append_daily_ai_history(
          latest_date, structured_obj, history_path=HISTORY_FILE
      )
    print(
        f"✅ 已成功生成方案 A 雙軸 AI 策略 commentary.json 並寫入 {HISTORY_FILE}！",
        flush=True,
    )
  except Exception as e:
    import traceback

    print(f"⚠️ AI 結構化策略生成失敗: {e}", flush=True)
    traceback.print_exc()

    need_rescue = (not os.path.exists("commentary.json")) or (
        os.path.getsize("commentary.json") < 50
    )
    if need_rescue and os.path.exists(HISTORY_FILE):
      try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as hf:
          hist_data = json.load(hf)
        if hist_data:
          fallback_d = max(hist_data.keys())
          rescue_payload = {
              "updated_at": tw_now,
              "market_date": fallback_d,
              "structured": hist_data[fallback_d],
          }
          with open("commentary.json", "w", encoding="utf-8") as cf:
            json.dump(rescue_payload, cf, ensure_ascii=False, indent=2)
          print(
              f"🛡️ 已自動從 {HISTORY_FILE} ({fallback_d}) 救援還原 commentary.json！",
              flush=True,
          )
      except Exception as re_err:
        print(f"⚠️ 救援還原亦失敗: {re_err}", flush=True)


# ==========================================
# main() 主程式流程（已修正 .TWO fast_info 補值支援）
# ==========================================
def main():
  existing = load_existing_data()
  merged_all = {
      name: dict(existing.get("funds", {}).get(name, {})) for name in FUNDS
  }
  benchmarks_out = {
      name: dict(existing.get("benchmarks", {}).get(name, {}))
      for name in BENCHMARKS
  }
  chips_daily = dict(existing.get("chips_daily", {}))

  # 1. 更新大盤指數與基準 ETF（支援 .TW 與 .TWO 的 fast_info 即時收盤價備援）
  latest_twii_date = None
  for b_name, ticker in BENCHMARKS.items():
    print(f"Fetching benchmark: {b_name} ({ticker})...", flush=True)
    try:
      df_b = yf.download(
          ticker, start=START_DATE, progress=False, auto_adjust=True
      )
      if not df_b.empty:
        closes = df_b["Close"]
        if isinstance(closes, pd.DataFrame):
          closes = closes.iloc[:, 0]
        for dt_idx, val in closes.dropna().items():
          d_str = pd.Timestamp(dt_idx).strftime("%Y-%m-%d")
          benchmarks_out[b_name][d_str] = round(float(val), 4)

      if b_name == "加權指數" and benchmarks_out[b_name]:
        latest_twii_date = max(benchmarks_out[b_name].keys())
      elif (
          latest_twii_date
          and benchmarks_out[b_name]
          and max(benchmarks_out[b_name].keys()) < latest_twii_date
          and ticker.endswith((".TW", ".TWO"))
      ):
        t_obj = yf.Ticker(ticker)
        last_px = getattr(t_obj.fast_info, "last_price", None)
        if last_px and float(last_px) > 0:
          benchmarks_out[b_name][latest_twii_date] = round(float(last_px), 4)
          print(
              f"    -> [fast_info補齊] {ticker} {latest_twii_date} ="
              f" {benchmarks_out[b_name][latest_twii_date]}",
              flush=True,
          )

      if benchmarks_out[b_name]:
        latest_b_d = max(benchmarks_out[b_name].keys())
        print(
            f"  -> {ticker} 最新資料日期: {latest_b_d} ="
            f" {benchmarks_out[b_name][latest_b_d]}",
            flush=True,
        )
    except Exception as e:
      print(f"  -> {ticker} 抓取異常: {e}", flush=True)

  # 2. 更新 SITCA 投信投顧公會主動式基金淨值
  valid_trading_dates = list(benchmarks_out.get("加權指數", {}).keys())
  session = requests.Session()
  corp_groups = {}
  for f_name, cfg in FUNDS.items():
    corp_groups.setdefault(cfg["sitca_corp"], {})[cfg["code"]] = f_name

  for corp_id, code_to_name in corp_groups.items():
    print(f"Processing SITCA corp {corp_id}...", flush=True)
    corp_funds_map = {fn: merged_all[fn] for fn in code_to_name.values()}
    gaps = find_missing_gaps(corp_funds_map, valid_trading_dates)
    if gaps:
      batch_gaps = gaps[:25]
      print(
          f"    [精準補缺] {corp_id} 發現 {len(gaps)} 個交易日缺口，本輪最多補"
          f" {len(batch_gaps)} 日...",
          flush=True,
      )
      try:
        s_url, hidden = init_sitca_session(session)
        filled_days = 0
        for g_str in batch_gaps:
          g_dt = datetime.datetime.strptime(g_str, "%Y-%m-%d")
          found, hidden = query_sitca_single_day(
              session, s_url, hidden, corp_id, g_dt, code_to_name
          )
          if found:
            for fn, (act_d, nav_v) in found.items():
              merged_all[fn][act_d] = nav_v
            filled_days += 1
          time.sleep(0.4)
        print(
            f"    -> {corp_id} 本輪查詢 {len(batch_gaps)} 個交易日，成功補齊"
            f" {filled_days} 日",
            flush=True,
        )
      except Exception as e:
        print(f"    -> {corp_id} SITCA 查詢異常: {e}", flush=True)
    save_progress(merged_all, benchmarks_out, chips_daily)
    print(f"  -> 已即時保存 {corp_id} 進度至 data.json", flush=True)

  for fn in FUNDS:
    if merged_all[fn]:
      ds = sorted(merged_all[fn].keys())
      print(
          f"  -> {fn} 目前總筆數: {len(ds)} 筆 ({ds[0]} ~ {ds[-1]})",
          flush=True,
      )

  # 3. 更新上市櫃三大法人現貨、融資餘額與台指期未平倉
  print("Fetching TWSE/TPEx institutional chips, margin & futures OI...", flush=True)
  chips_daily = update_all_chips_daily(
      session,
      existing_chips=chips_daily,
      twii_map=benchmarks_out.get("加權指數", {}),
      start_date=START_DATE,
  )
  save_progress(merged_all, benchmarks_out, chips_daily)

  # 4. 產出四維度升級版 market_raw.json、方案 A latest.json 與 AI 結構化策略
  export_market_raw_json(
      merged_all, benchmarks_out, chips_daily, output_path=RAW_FILE, keep_days=300
  )
  generate_zscore_and_ai_summary(
      merged_all, benchmarks_out, chips_daily=chips_daily
  )
  print(
      "Successfully updated data.json, market_raw.json, latest.json,"
      " commentary.json & ai_history.json!",
      flush=True,
  )


if __name__ == "__main__":
  main()
