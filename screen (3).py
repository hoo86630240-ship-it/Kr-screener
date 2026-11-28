#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
한국 주식 조건검색 스크리너 (키움 HTS 조건식 재현)

조건식:  A and (C or D) and E and F and G and H and (I or J or K or L)

  A : 시가총액 >= 500억원
  C : [일] 1봉전 5봉 평균거래량 >= 70,000주
  D : 5일 평균거래대금(백만, 금일 제외) 700 이상 10,000 이하
  E : [일] 0봉전 60이평 < 112이평 < 224이평
  F : [일] 0봉전 종가 >= 60이평
  G : [일] 0봉전 종가 >= 112이평
  H : [일] 0봉전 EMA5 >= EMA20   (전일 EMA5 < EMA20 이면 '5/20 상향돌파'로 표시)
  I/J/K/L : 최근 120봉 이내에 전봉 거래량 대비 10배(1000%) 이상 폭증한 날이 1회 이상

데이터 출처
  - 종목 목록/시총/현재가 : https://m.stock.naver.com/api/stocks/marketValue/{KOSPI,KOSDAQ}
  - 일봉 차트              : https://fchart.stock.naver.com/sise.nhn?symbol=CODE&timeframe=day&count=400

출력: 같은 폴더의 data.json
사용: python3 screen.py            (결과 저장, 표준 라이브러리만 필요)
      python3 screen.py --limit 50 (테스트: 앞 50종목만 스캔)
"""

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_PATH = os.path.join(BASE_DIR, "data.json")

UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Mobile Safari/537.36"
KST = dt.timezone(dt.timedelta(hours=9))

# --- 조건 파라미터 (필요하면 여기만 고치면 됨) ---
MIN_MCAP_EOK = 500.0        # A: 500억원
MIN_AVG_VOL_5 = 70_000      # C: 1봉전 5봉 평균거래량
MIN_AVG_VAL_5_M = 700.0     # D: 5일 평균거래대금(백만원) 하한
MAX_AVG_VAL_5_M = 10_000.0  # D: 상한
SPIKE_LOOKBACK = 120        # 폭증 탐색 봉 수
SPIKE_RATIO = 10.0          # 전봉 대비 10배 (1000%)
CHART_COUNT = 400           # 224이평 + 120봉 폭증탐색을 모두 덮는 봉 수
WORKERS = 12

ETF_BRANDS = (
    "KODEX", "TIGER", "KBSTAR", "ACE", "SOL", "RISE", "PLUS", "HANARO",
    "ARIRANG", "KOSEF", "TIMEFOLIO", "히어로즈", "WOORI", "BNK", "마이다스",
    "파워", "삼성KODEX", "ETN", "레버리지", "인버스",
)
SPAC_HINTS = ("스팩", "SPAC", "기업인수목적")


def http_get(url, timeout=30, retries=3):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://m.stock.naver.com/"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(0.6 * (attempt + 1))
    raise last


def to_float(v):
    if v is None:
        return float("nan")
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "N/A", "nan"):
        return float("nan")
    try:
        return float(s)
    except ValueError:
        return float("nan")


# ---------------- 종목 목록 ----------------
def fetch_market(market):
    """KOSPI/KOSDAQ 전 종목(ETF·ETN 포함) 목록을 페이지네이션으로 수집."""
    out = {}
    page = 1
    while page <= 80:
        url = (f"https://m.stock.naver.com/api/stocks/marketValue/{market}"
               f"?page={page}&pageSize=100")
        data = json.loads(http_get(url).decode("utf-8"))
        stocks = data.get("stocks") or []
        for s in stocks:
            s["_market"] = market
            out[s["itemCode"]] = s
        if len(stocks) < 100:
            break
        page += 1
    return out


def classify_fund(s):
    """ETF/ETN/SPAC/우선주 등 보통주가 아닌 종목 판별."""
    end_type = (s.get("stockEndType") or "").lower()
    if end_type in ("etf", "etn"):
        return True
    name = (s.get("stockName") or "").strip()
    if any(h in name for h in SPAC_HINTS):
        return True
    if any(name.upper().startswith(b) for b in ETF_BRANDS):
        return True
    code = s.get("itemCode") or ""
    if code and code[-1] in "579KL":
        return True
    if re.search(r"\d?우[A-Z]?$", name):
        return True
    return False


# ---------------- 일봉 ----------------
def fetch_daily(code):
    url = (f"https://fchart.stock.naver.com/sise.nhn?symbol={code}"
           f"&timeframe=day&count={CHART_COUNT}&requestType=0")
    raw = http_get(url, timeout=20)
    text = raw.decode("euc-kr", errors="replace")
    dates, closes, volumes = [], [], []
    for chunk in text.split('<item data="')[1:]:
        body = chunk.split('"', 1)[0]
        parts = body.split("|")
        if len(parts) < 6:
            continue
        d, _o, _h, _l, c, v = parts[:6]
        try:
            dates.append(d)
            closes.append(float(c))
            volumes.append(float(v))
        except ValueError:
            continue
    return dates, closes, volumes


def sma(arr, n):
    if len(arr) < n:
        return float("nan")
    return sum(arr[-n:]) / float(n)


def ema_series(arr, n):
    """EMA 전체 시계열 (초기값은 첫 n개 단순평균). 길이가 len-n+1."""
    if len(arr) < n:
        return []
    k = 2.0 / (n + 1.0)
    out = [sum(arr[:n]) / float(n)]
    for x in arr[n:]:
        out.append(x * k + out[-1] * (1 - k))
    return out


def evaluate(dates, closes, volumes, meta):
    """한 종목에 대해 모든 지표와 조건 판정."""
    n = len(closes)
    rec = {
        "code": meta["code"],
        "name": meta["name"],
        "market": meta["market"],
        "mcap": round(meta["mcap"], 1),
        "close": round(closes[-1], 2) if n else None,
        "change_pct": round(meta["change_pct"], 2) if meta["change_pct"] == meta["change_pct"] else None,
        "volume": int(volumes[-1]) if n else None,
        "is_etf_or_pref": bool(meta["is_etf_or_pref"]),
        "bars": n,
        "_last_date": dates[-1] if dates else "",
    }
    if n < 225:
        rec["skip"] = "insufficient_history"
        return rec

    ma60 = sma(closes, 60)
    ma112 = sma(closes, 112)
    ma224 = sma(closes, 224)
    e5 = ema_series(closes, 5)
    e20 = ema_series(closes, 20)
    ema5, ema20 = e5[-1], e20[-1]
    prev_ema5, prev_ema20 = e5[-2], e20[-2]

    avg_vol_5 = sum(volumes[-6:-1]) / 5.0 if n >= 6 else float("nan")
    vals = [closes[i] * volumes[i] for i in range(max(0, n - 6), n - 1)]
    avg_val_5_m = (sum(vals) / len(vals)) / 1e6 if vals else float("nan")

    # 폭증(I~L): 최근 120봉 이내, 직전 봉 대비 10배 이상. 가장 최근 것만 기록.
    spike_idx = None
    start = max(1, n - SPIKE_LOOKBACK)
    for i in range(n - 1, start - 1, -1):
        if volumes[i - 1] > 0 and volumes[i] >= volumes[i - 1] * SPIKE_RATIO:
            spike_idx = i
            break

    rec.update({
        "ma60": round(ma60, 2),
        "ma112": round(ma112, 2),
        "ma224": round(ma224, 2),
        "ema5": round(ema5, 2),
        "ema20": round(ema20, 2),
        "avg_vol_5": int(round(avg_vol_5)) if avg_vol_5 == avg_vol_5 else None,
        "avg_val_5_m": round(avg_val_5_m, 1) if avg_val_5_m == avg_val_5_m else None,
        "cross_up": bool(prev_ema5 < prev_ema20 and ema5 >= ema20),
        "spike_date": None,
        "spike_pct": None,
        "spike_ratio": None,
    })
    if spike_idx is not None:
        ratio = volumes[spike_idx] / volumes[spike_idx - 1]
        rec["spike_date"] = f"{dates[spike_idx][:4]}-{dates[spike_idx][4:6]}-{dates[spike_idx][6:8]}"
        rec["spike_pct"] = round(ratio * 100.0, 1)   # 전봉 거래량 = 100%
        rec["spike_ratio"] = round(ratio, 1)         # 배수
        rec["spike_days_ago"] = n - 1 - spike_idx

    cond = {
        "A": meta["mcap"] >= MIN_MCAP_EOK,
        "C": avg_vol_5 >= MIN_AVG_VOL_5,
        "D": (avg_val_5_m == avg_val_5_m) and MIN_AVG_VAL_5_M <= avg_val_5_m <= MAX_AVG_VAL_5_M,
        "E": ma60 < ma112 < ma224,
        "F": closes[-1] >= ma60,
        "G": closes[-1] >= ma112,
        "H": ema5 >= ema20,
        "IJKL": spike_idx is not None,
    }
    rec["cond"] = cond
    rec["matched"] = bool(
        cond["A"] and (cond["C"] or cond["D"]) and cond["E"] and cond["F"]
        and cond["G"] and cond["H"] and cond["IJKL"]
    )
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="테스트용: 앞에서 N종목만 스캔")
    ap.add_argument("--out", default=OUT_PATH)
    ap.add_argument("--embed", action="store_true",
                    help="index.html 의 내장 데이터(오프라인 폴백)도 함께 갱신")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    t0 = time.time()
    print("[1/3] 종목 목록 수집 중...", file=sys.stderr)
    listing = {}
    for mkt in ("KOSPI", "KOSDAQ"):
        got = fetch_market(mkt)
        print(f"      {mkt}: {len(got)} 종목", file=sys.stderr)
        listing.update(got)

    # 1차 필터: 시총 500억 이상 (차트 요청 수를 줄임)
    cands = []
    for code, s in listing.items():
        mcap = to_float(s.get("marketValue"))
        if mcap != mcap or mcap < MIN_MCAP_EOK:
            continue
        cands.append({
            "code": code,
            "name": (s.get("stockName") or "").strip(),
            "market": s["_market"],
            "mcap": mcap,
            "change_pct": to_float(s.get("fluctuationsRatio")),
            "is_etf_or_pref": classify_fund(s),
        })
    cands.sort(key=lambda x: -x["mcap"])
    if args.limit:
        cands = cands[: args.limit]
    ordinary = sum(1 for c in cands if not c["is_etf_or_pref"])
    print(f"[2/3] 1차 통과 {len(cands)}종목 (보통주 {ordinary}) 일봉 수집...", file=sys.stderr)

    records = []
    failures = []
    done = 0

    def work(meta):
        try:
            dates, closes, volumes = fetch_daily(meta["code"])
            if not closes:
                return ("fail", meta, "empty_chart")
            return ("ok", evaluate(dates, closes, volumes, meta), None)
        except Exception as e:  # noqa: BLE001
            return ("fail", meta, repr(e)[:120])

    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for status, payload, err in ex.map(work, cands):
            done += 1
            if status == "ok":
                records.append(payload)
            else:
                failures.append({"code": payload["code"], "name": payload["name"], "error": err})
            if done % 200 == 0:
                print(f"      {done}/{len(cands)} ... ({time.time()-t0:.0f}s)", file=sys.stderr)

    evaluated = [r for r in records if "matched" in r]
    matched = [r for r in evaluated if r["matched"]]
    matched.sort(key=lambda r: -r["mcap"])
    for r in matched:
        r.pop("cond", None)
        r.pop("skip", None)

    # 시장 기준일: 수집한 차트에서 가장 많이 나온 마지막 봉 날짜
    last_dates = Counter(r.get("_last_date", "") for r in evaluated)
    market_date = last_dates.most_common(1)[0][0] if last_dates else ""
    for r in records:
        r.pop("_last_date", None)

    updated = dt.datetime.now(KST)
    out = {
        "updated_kst": updated.strftime("%Y-%m-%d %H:%M KST"),
        "updated_iso": updated.isoformat(timespec="seconds"),
        "market_date": f"{market_date[:4]}-{market_date[4:6]}-{market_date[6:8]}" if market_date else "",
        "total_scanned": len(evaluated),
        "total_universe": len(listing),
        "candidates": len(cands),
        "chart_failures": len(failures),
        "match_count": len(matched),
        "match_ordinary": sum(1 for r in matched if not r["is_etf_or_pref"]),
        "match_cross_up": sum(1 for r in matched if r["cross_up"]),
        "conditions": {
            "A": f"시가총액 >= {MIN_MCAP_EOK:.0f}억원",
            "C": f"1봉전 5봉 평균거래량 >= {MIN_AVG_VOL_5:,}주",
            "D": f"5일 평균거래대금 {MIN_AVG_VAL_5_M:.0f}~{MAX_AVG_VAL_5_M:.0f}백만원 (금일제외)",
            "E": "60이평 < 112이평 < 224이평",
            "F": "종가 >= 60이평",
            "G": "종가 >= 112이평",
            "H": "EMA5 >= EMA20",
            "IJKL": f"최근 {SPIKE_LOOKBACK}봉 내 전봉 대비 {SPIKE_RATIO:.0f}배(1000%) 이상 거래량 폭증",
        },
        "stocks": matched,
    }
    if failures:
        out["failures_sample"] = failures[:15]

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"[3/3] 완료: 매칭 {len(matched)}종목 / 스캔 {len(evaluated)}종목 / 실패 {len(failures)}건 "
          f"/ {time.time()-t0:.0f}s → {args.out}", file=sys.stderr)

    if args.embed:
        embed_into_html(out)


def embed_into_html(payload):
    """index.html 안의 <script id="embedded-data"> 블록을 최신 JSON으로 교체(오프라인 폴백)."""
    path = os.path.join(BASE_DIR, "index.html")
    if not os.path.exists(path):
        print("      index.html 없음 → 내장 데이터 갱신 건너뜀", file=sys.stderr)
        return
    with open(path, encoding="utf-8") as f:
        html = f.read()
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if "</script" in compact.lower():
        compact = compact.replace("</", "<\\/")
    new_html, n = re.subn(
        r'(<script type="application/json" id="embedded-data">).*?(</script>)',
        lambda m: m.group(1) + compact + m.group(2),
        html, count=1, flags=re.S)
    if not n:
        print("      embedded-data 블록을 찾지 못함 → 건너뜀", file=sys.stderr)
        return
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_html)
    print(f"      index.html 내장 데이터 갱신 완료 ({len(compact):,}자)", file=sys.stderr)


if __name__ == "__main__":
    main()
