"""
아침 시장 지표 수집 스크립트 (GitHub Actions, 매일 저녁~밤에 여러 번 실행)

원칙
- "전 거래일 확정치"만 쓸모 있다. 장중 값(잠정치)은 본문에 넣지 않는다.
- 실행이 몇 시간 늦어져도 결과가 같도록, 수집 시각이 아니라 "데이터 날짜"로 신선도를 판정한다.
- 항목마다 status를 붙인다: fresh(기대한 날짜의 확정치) / stale(기대한 날짜가 아님)

수집 항목
- 한국투자증권(KIS) Open API: 증시자금(신용융자·미수금·예탁금), 코스피/코스닥 투자자별 순매수,
  삼성전자·SK하이닉스 투자자별 순매수(주식현재가 투자자, FHKST01010900)
- 금융투자협회 FreeSIS: 증시자금추이(위탁매매 미수금, 미수금 대비 실제 반대매매금액·비중)
- DRAMeXchange 첫 화면: DRAM 현물가(일간)

미국 지표(VIX, 10년물)는 이 스크립트에서 받지 않는다.
미국 장 마감(한국시간 06:00, 서머타임 05:00) 직후 값을 07:50 전에 받을 방법이 이 실행 구조에는 없으므로,
브리핑 작업이 직접 확인한다.

결과: data/latest.json, data/YYYY-MM-DD.json
API 키는 환경변수(KIS_APP_KEY, KIS_APP_SECRET)로만 받고, 어디에도 출력·저장하지 않는다.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

KST = timezone(timedelta(hours=9))
NOW = datetime.now(KST)
TODAY = NOW.strftime("%Y%m%d")
FINAL_AFTER = "1800"   # 국내 수급: 이 시각(한국시간) 이후에 받은 당일 행만 확정치로 인정
BASE = "https://openapi.koreainvestment.com:9443"
TIMEOUT = 20
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

APP_KEY = os.environ.get("KIS_APP_KEY", "")
APP_SECRET = os.environ.get("KIS_APP_SECRET", "")

result = {
    "schema": 2,
    "collected_at_kst": NOW.strftime("%Y-%m-%d %H:%M"),
    "rules": {
        "status": "fresh=기대 기준일의 확정치, stale=기대 기준일 값이 아님(브리핑에 쓰지 말 것)",
        "krx_last_completed_day": "이 실행 시점에 장이 끝나고 확정치가 나온 마지막 한국 거래일",
        "lag": "증시자금·반대매매는 금융투자협회 공표가 하루 늦어 기대 기준일이 그 전 거래일임",
    },
    "krx_last_completed_day": None,
    "krx_trading_days_recent": [],
    "kis": {},
    "kofia": {},
    "dram": {},
    "skipped": [],
    "errors": [],
}


def err(where, e):
    msg = f"{where}: {type(e).__name__}: {str(e)[:300]}"
    result["errors"].append(msg)
    print("ERROR", msg)


def stamp(d):
    d["collected_at_kst"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    return d


def retry(fn, tries=3, wait=5):
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last = e
            if i < tries - 1:
                time.sleep(wait * (i + 1))
    raise last


def num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- KIS
def get_token():
    def call():
        r = requests.post(
            f"{BASE}/oauth2/tokenP",
            json={"grant_type": "client_credentials", "appkey": APP_KEY, "appsecret": APP_SECRET},
            timeout=TIMEOUT,
        )
        r.raise_for_status()
        return r.json()["access_token"]
    return retry(call)


def kis_get(token, path, tr_id, params):
    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {token}",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
        "tr_id": tr_id,
        "custtype": "P",
    }

    def call():
        r = requests.get(f"{BASE}{path}", headers=headers, params=params, timeout=TIMEOUT)
        time.sleep(0.6)  # 초당 호출 제한 여유
        body = r.json()
        if r.status_code != 200 or body.get("rt_cd") not in ("0", 0):
            raise RuntimeError(f"HTTP {r.status_code} rt_cd={body.get('rt_cd')} msg={body.get('msg1')}")
        return body
    return retry(call, tries=2, wait=3)


def rows(body, key):
    v = body.get(key)
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def pick(row, keys):
    return {k: row.get(k) for k in keys if k in row}


def is_final_row(date_str):
    """국내 일별 행이 확정치인지: 과거 날짜이거나, 오늘 날짜인데 18시 이후에 받은 경우"""
    if not date_str:
        return False
    if date_str < TODAY:
        return True
    return date_str == TODAY and NOW.strftime("%H%M") >= FINAL_AFTER


def to_eok_from_million(v):
    x = num(v)
    return None if x is None else round(x / 100, 1)


def collect_kis():
    if not (APP_KEY and APP_SECRET):
        err("kis", RuntimeError("KIS_APP_KEY / KIS_APP_SECRET 시크릿이 없습니다"))
        return
    try:
        token = get_token()
    except Exception as e:  # noqa: BLE001
        err("kis.token", e)
        return

    # 1) 시장별 투자자매매동향(일별): 거래일 목록도 여기서 얻는다
    for name, iscd1, iscd in (("kospi", "KSP", "0001"), ("kosdaq", "KSQ", "1001")):
        try:
            b = kis_get(token, "/uapi/domestic-stock/v1/quotations/inquire-investor-daily-by-market",
                        "FHPTJ04040000", {
                            "FID_COND_MRKT_DIV_CODE": "U",
                            "FID_INPUT_ISCD": iscd,
                            "FID_INPUT_DATE_1": TODAY,
                            "FID_INPUT_ISCD_1": iscd1,
                            "FID_INPUT_DATE_2": TODAY,
                            "FID_INPUT_ISCD_2": iscd,
                        })
            rs = rows(b, "output") or rows(b, "output1")
            final_rows, dropped = [], []
            for r in rs:
                d = r.get("stck_bsop_date")
                (final_rows if is_final_row(d) else dropped).append(r)
            result["kis"][f"investor_{name}"] = stamp({
                "unit": "억원 (원자료 백만원 ÷ 100)",
                "recent": [{
                    "date": r.get("stck_bsop_date"),
                    "index_close": num(r.get("bstp_nmix_prpr")),
                    "index_change_pct": num(r.get("bstp_nmix_prdy_ctrt")),
                    "foreign_net_eok": to_eok_from_million(r.get("frgn_ntby_tr_pbmn")),
                    "institution_net_eok": to_eok_from_million(r.get("orgn_ntby_tr_pbmn")),
                    "individual_net_eok": to_eok_from_million(r.get("prsn_ntby_tr_pbmn")),
                } for r in final_rows[:5]],
                "dropped_provisional_dates": [r.get("stck_bsop_date") for r in dropped],
            })
            if name == "kospi":
                days = [r.get("stck_bsop_date") for r in rs if r.get("stck_bsop_date")]
                result["krx_trading_days_recent"] = days[:10]
                done = [d for d in days if is_final_row(d)]
                result["krx_last_completed_day"] = done[0] if done else None
        except Exception as e:  # noqa: BLE001
            err(f"kis.investor_{name}", e)

    # 2) 종목별 투자자(주식현재가 투자자): 시간 제한 없음, 당일 행은 장 종료 후 제공
    for name, code in (("samsung", "005930"), ("skhynix", "000660")):
        try:
            b = kis_get(token, "/uapi/domestic-stock/v1/quotations/inquire-investor",
                        "FHKST01010900", {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
            rs = [r for r in rows(b, "output") if is_final_row(r.get("stck_bsop_date"))]
            out = []
            for r in rs[:5]:
                pb, qty, clpr = num(r.get("frgn_ntby_tr_pbmn")), num(r.get("frgn_ntby_qty")), num(r.get("stck_clpr"))
                # 단위 자동 점검: 순매수대금 ÷ (순매수수량 × 종가) ≈ 1e-6 이면 백만원 단위
                unit_check = None
                if pb and qty and clpr:
                    unit_check = round(pb / (qty * clpr) * 1e6, 2)
                out.append({
                    "date": r.get("stck_bsop_date"),
                    "close": clpr,
                    "foreign_net_qty": qty,
                    "foreign_net_eok": to_eok_from_million(pb),
                    "institution_net_eok": to_eok_from_million(r.get("orgn_ntby_tr_pbmn")),
                    "individual_net_eok": to_eok_from_million(r.get("prsn_ntby_tr_pbmn")),
                    "unit_check": unit_check,
                })
            result["kis"][f"stock_{name}"] = stamp({
                "unit": "억원 (원자료 백만원 ÷ 100). unit_check가 1 근처면 백만원 단위가 맞음",
                "recent": out,
            })
        except Exception as e:  # noqa: BLE001
            err(f"kis.stock_{name}", e)

    # 3) 증시자금 종합: 신용융자잔고, 미수금, 고객예탁금 (공표가 하루 늦음)
    try:
        b = kis_get(token, "/uapi/domestic-stock/v1/quotations/mktfunds",
                    "FHKST649100C0", {"FID_INPUT_DATE_1": ""})
        rs = rows(b, "output")
        result["kis"]["market_funds"] = stamp({
            "unit": "억원",
            "recent": [{
                "date": r.get("bsop_date"),
                "credit_loan_eok": num(r.get("crdt_loan_rmnd")),
                "unpaid_eok": num(r.get("uncl_amt")),
                "deposit_eok": num(r.get("cust_dpmn_amt")),
            } for r in rs[:5]],
        })
    except Exception as e:  # noqa: BLE001
        err("kis.market_funds", e)


# ------------------------------------------- 금융투자협회 FreeSIS: 반대매매
def collect_kofia():
    start = (NOW - timedelta(days=20)).strftime("%Y%m%d")

    def call():
        r = requests.post(
            "https://freesis.kofia.or.kr/meta/getMetaDataList.do",
            headers={"Content-Type": "application/json; charset=utf-8",
                     "X-Requested-With": "XMLHttpRequest", "User-Agent": UA,
                     "Referer": "https://freesis.kofia.or.kr/stat/FreeSIS.do?parentDivId="
                                "MSIS10000000000000&serviceId=STATSCU0100000060"},
            data=json.dumps({"dmSearch": {"tmpV40": "1000000", "tmpV41": "1", "tmpV1": "D",
                                          "tmpV45": start, "tmpV46": TODAY,
                                          "OBJ_NM": "STATSCU0100000060BO"}}),
            timeout=TIMEOUT,
        )
        r.raise_for_status()
        return r.json()

    try:
        j = retry(call)
        ds = j.get("ds1") or []
        if not ds:
            raise RuntimeError("ds1이 비어 있음")
        # TMPV1 날짜, TMPV2 투자자예탁금, TMPV5 위탁매매 미수금, TMPV6 실제 반대매매금액(백만원), TMPV7 비중(%)
        result["kofia"]["forced_sales"] = stamp({
            "source": "금융투자협회 FreeSIS 증시자금추이(STATSCU0100000060)",
            "unit": "억원 (원자료 백만원 ÷ 100), ratio_pct=미수금 대비 반대매매 비중(%)",
            "recent": [{
                "date": d.get("TMPV1"),
                "deposit_eok": to_eok_from_million(d.get("TMPV2")),
                "unpaid_eok": to_eok_from_million(d.get("TMPV5")),
                "forced_sale_eok": to_eok_from_million(d.get("TMPV6")),
                "ratio_pct": num(d.get("TMPV7")),
            } for d in ds[:5]],
        })
    except Exception as e:  # noqa: BLE001
        err("kofia.forced_sales", e)


# ------------------------------------------- DRAMeXchange 첫 화면 DRAM 현물가
DRAM_ITEMS = {
    "ddr5_16gb_4800_5600": "DDR5 16Gb (2Gx8) 4800/5600",
    "ddr4_16gb_3200": "DDR4 16Gb (2Gx8) 3200",
    "ddr4_8gb_3200": "DDR4 8Gb (1Gx8) 3200",
}
MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def parse_dram(html):
    m = re.search(r'id="NationalDramSpotPrice_show_day".*?Last Update:\s*([A-Za-z]{3})\.\s*(\d{1,2})\s+(\d{4})\s+(\d{1,2}:\d{2})',
                  html, re.S)
    if not m:
        raise RuntimeError("DRAM Last Update 문구를 찾지 못함(페이지 구조 변경 가능)")
    mon, day, year, hm = m.groups()
    upd_date = f"{year}{MONTHS[mon]:02d}{int(day):02d}"
    items = {}
    for key, label in DRAM_ITEMS.items():
        i = html.find(label)
        if i < 0:
            continue
        seg = html[i:html.find("</tr>", i)]
        nums = re.findall(r'class="tab_tr_gray">\s*([\d.,]+)\s*</td>', seg)
        chg = re.search(r'(-?[\d.]+)\s*%', seg)
        if len(nums) >= 5:
            items[key] = {
                "label": label,
                "daily_high": num(nums[0]), "daily_low": num(nums[1]),
                "session_high": num(nums[2]), "session_low": num(nums[3]),
                "session_average": num(nums[4]),
                "session_change_pct": num(chg.group(1)) if chg else None,
            }
    if not items:
        raise RuntimeError("DRAM 품목 행을 찾지 못함(페이지 구조 변경 가능)")
    return {"date": upd_date, "last_update_text": f"{mon}.{day} {year} {hm} (GMT+8)", "items": items}


def collect_dram():
    def call():
        r = requests.get("https://www.dramexchange.com/", headers={"User-Agent": UA,
                         "Accept-Language": "en-US,en;q=0.9"}, timeout=30)
        r.raise_for_status()
        return r.text
    try:
        d = parse_dram(retry(call))
        d["unit"] = "USD, session_average가 대표 가격(평균 체결가)"
        result["dram"]["spot"] = stamp(d)
    except Exception as e:  # noqa: BLE001
        err("dram.spot", e)


# ------------------------------------------- 신선도 판정
def expected_tw_spot_date():
    """DRAMeXchange 현물가는 대만 거래일 18:10(GMT+8)=한국 19:10에 마감 갱신.
    지금 기준으로 마감이 지난 마지막 평일(대만 휴일은 반영 못 함)"""
    d = NOW
    if NOW.strftime("%H%M") < "1910":
        d = NOW - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


def latest_date(section):
    rs = section.get("recent") or []
    return rs[0].get("date") if rs else None


def set_status(section, expected, note=None):
    actual = latest_date(section) if "recent" in section else section.get("date")
    section["expected_date"] = expected
    section["latest_date"] = actual
    section["status"] = "fresh" if (actual and expected and actual >= expected) else "stale"
    if note:
        section["note"] = note


def judge_freshness():
    days = result["krx_trading_days_recent"]
    last = result["krx_last_completed_day"]
    prev = None
    if last and last in days:
        i = days.index(last)
        prev = days[i + 1] if i + 1 < len(days) else None

    for k in ("investor_kospi", "investor_kosdaq", "stock_samsung", "stock_skhynix"):
        if k in result["kis"]:
            set_status(result["kis"][k], last)
    if "market_funds" in result["kis"]:
        set_status(result["kis"]["market_funds"], prev, "공표가 하루 늦어 기대 기준일은 마지막 거래일의 전 거래일")
    if "forced_sales" in result["kofia"]:
        set_status(result["kofia"]["forced_sales"], prev, "공표가 하루 늦어 기대 기준일은 마지막 거래일의 전 거래일")
    if "spot" in result["dram"]:
        set_status(result["dram"]["spot"], expected_tw_spot_date(),
                   "대만 휴장일에는 stale로 나올 수 있음")


def keep_previous():
    """이번 실행에서 못 받은 섹션은 직전 값을 가져오되, 신선도는 데이터 날짜로 다시 판정한다."""
    try:
        with open("data/latest.json", encoding="utf-8") as f:
            prev = json.load(f)
    except Exception:  # noqa: BLE001
        return
    if prev.get("schema") != 2:
        return
    for group in ("kis", "kofia", "dram"):
        for k, v in (prev.get(group) or {}).items():
            if k in result[group] or not isinstance(v, dict):
                continue
            v["carried_over_from_previous_run"] = True
            result[group][k] = v
    if not result["krx_trading_days_recent"] and prev.get("krx_trading_days_recent"):
        result["krx_trading_days_recent"] = prev["krx_trading_days_recent"]
        result["krx_last_completed_day"] = prev.get("krx_last_completed_day")
        result["skipped"].append("거래일 목록을 이번에 못 받아 직전 실행 값을 사용")


def summary():
    s = {}
    for group in ("kis", "kofia", "dram"):
        for k, v in result[group].items():
            s[f"{group}.{k}"] = {"status": v.get("status"), "latest_date": v.get("latest_date"),
                                 "expected_date": v.get("expected_date"),
                                 "carried_over": bool(v.get("carried_over_from_previous_run"))}
    result["freshness_summary"] = s


def main():
    collect_kis()
    collect_kofia()
    collect_dram()
    keep_previous()
    judge_freshness()
    summary()

    os.makedirs("data", exist_ok=True)
    out = json.dumps(result, ensure_ascii=False, indent=2)
    with open("data/latest.json", "w", encoding="utf-8") as f:
        f.write(out)
    with open(f"data/{NOW.strftime('%Y-%m-%d')}.json", "w", encoding="utf-8") as f:
        f.write(out)
    print(json.dumps(result["freshness_summary"], ensure_ascii=False, indent=1))
    print(f"saved. errors={len(result['errors'])}")
    if not (result["kis"] or result["kofia"] or result["dram"]):
        sys.exit(1)


if __name__ == "__main__":
    main()
