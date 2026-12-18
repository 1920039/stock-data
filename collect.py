"""
아침 시장 지표 수집 스크립트 (GitHub Actions에서 매일 실행)

- 한국투자증권(KIS) Open API: 신용융자·미수금·예탁금, 코스피/코스닥 투자자별 매매,
  삼성전자·SK하이닉스 투자자별 매매
- FRED: 미국 10년물 금리(DGS10), VIX(VIXCLS) — 키 필요 없음, 하루 늦게 갱신
- KIS 해외지수 마스터 파일: VIX·미국채·원달러 코드 후보를 찾아 저장(첫 실행 확인용)

결과: data/latest.json, data/YYYY-MM-DD.json
API 키는 환경변수(KIS_APP_KEY, KIS_APP_SECRET)로만 받고, 어디에도 출력·저장하지 않습니다.
"""

import io
import json
import os
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone

import requests

KST = timezone(timedelta(hours=9))
NOW = datetime.now(KST)
TODAY = NOW.strftime("%Y%m%d")
BASE = "https://openapi.koreainvestment.com:9443"
TIMEOUT = 20

APP_KEY = os.environ.get("KIS_APP_KEY", "")
APP_SECRET = os.environ.get("KIS_APP_SECRET", "")

result = {
    "collected_at_kst": NOW.strftime("%Y-%m-%d %H:%M"),
    "query_date": TODAY,
    "kis": {},
    "fred": {},
    "errors": [],
}


def err(where, e):
    msg = f"{where}: {type(e).__name__}: {str(e)[:300]}"
    result["errors"].append(msg)
    print("ERROR", msg)


# ---------------------------------------------------------------- KIS
def get_token():
    r = requests.post(
        f"{BASE}/oauth2/tokenP",
        json={"grant_type": "client_credentials", "appkey": APP_KEY, "appsecret": APP_SECRET},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def kis_get(token, path, tr_id, params):
    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {token}",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
        "tr_id": tr_id,
        "custtype": "P",
    }
    r = requests.get(f"{BASE}{path}", headers=headers, params=params, timeout=TIMEOUT)
    time.sleep(0.6)  # 초당 호출 제한 여유
    body = r.json()
    if r.status_code != 200 or body.get("rt_cd") not in ("0", 0):
        raise RuntimeError(f"HTTP {r.status_code} rt_cd={body.get('rt_cd')} msg={body.get('msg1')}")
    return body


def rows(body, key):
    v = body.get(key)
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def pick(row, keys):
    return {k: row.get(k) for k in keys if k in row}


def stamp(d):
    d["collected_at_kst"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    return d


def collect_kis():
    if not (APP_KEY and APP_SECRET):
        err("kis", RuntimeError("KIS_APP_KEY / KIS_APP_SECRET 시크릿이 없습니다"))
        return
    try:
        token = get_token()
    except Exception as e:
        err("kis.token", e)
        return

    # 1) 국내 증시자금 종합: 신용융자잔고, 미수금, 고객예탁금
    try:
        b = kis_get(token, "/uapi/domestic-stock/v1/quotations/mktfunds",
                    "FHKST649100C0", {"FID_INPUT_DATE_1": ""})
        rs = rows(b, "output")
        result["kis"]["market_funds"] = stamp({
            "unit": "억원 (crdt_loan_rmnd=신용융자잔고, uncl_amt=미수금, cust_dpmn_amt=고객예탁금)",
            "summary_recent": [pick(r, ["bsop_date", "crdt_loan_rmnd", "uncl_amt",
                                        "cust_dpmn_amt", "cust_dpmn_amt_prdy_vrss"]) for r in rs[:5]],
            "raw_first_rows": rs[:3],
        })
    except Exception as e:
        err("kis.market_funds", e)

    # 2) 시장별 투자자매매동향(일별): 코스피(KSP/0001), 코스닥(KSQ/1001)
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
            result["kis"][f"investor_{name}"] = stamp({
                "unit": "*_tr_pbmn=순매수 거래대금(백만원), *_qty=수량(천주). 장중 수집 시 당일 행은 잠정치",
                "summary_recent": [pick(r, ["stck_bsop_date", "bstp_nmix_prpr", "bstp_nmix_prdy_ctrt",
                                            "frgn_ntby_tr_pbmn", "prsn_ntby_tr_pbmn",
                                            "orgn_ntby_tr_pbmn"]) for r in rs[:5]],
                "raw_first_rows": rs[:2],
            })
        except Exception as e:
            err(f"kis.investor_{name}", e)

    # 3) 종목별 투자자매매동향(일별): 삼성전자, SK하이닉스
    #    한투 제한: 00:00~15:40에는 호출 불가(TIME LIMIT) → 저녁 실행 때만 수집
    if NOW.strftime("%H%M") < "1540":
        print("skip stock-level investor data (KIS time limit 00:00~15:40)")
        stocks = ()
    else:
        stocks = (("samsung", "005930"), ("skhynix", "000660"))
    for name, code in stocks:
        try:
            b = kis_get(token, "/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily",
                        "FHPTJ04160001", {
                            "FID_COND_MRKT_DIV_CODE": "J",
                            "FID_INPUT_ISCD": code,
                            "FID_INPUT_DATE_1": TODAY,
                            "FID_ORG_ADJ_PRC": "",
                            "FID_ETC_CLS_CODE": "",
                        })
            rs = rows(b, "output2")
            result["kis"][f"stock_{name}"] = stamp({
                "unit": "*_tr_pbmn=순매수 거래대금(백만원 추정), *_qty=수량(주)",
                "summary_recent": [pick(r, ["stck_bsop_date", "stck_clpr", "prdy_ctrt",
                                            "frgn_ntby_qty", "frgn_ntby_tr_pbmn",
                                            "orgn_ntby_tr_pbmn", "prsn_ntby_tr_pbmn"]) for r in rs[:5]],
                "raw_first_rows": rs[:2],
            })
        except Exception as e:
            err(f"kis.stock_{name}", e)

    # 4) 해외 지수·국채·환율 일별 시세 (코드: 한투 해외지수 마스터 파일 기준)
    start = (NOW - timedelta(days=14)).strftime("%Y%m%d")
    overseas = (
        ("vix", "N", "VIX"),
        ("us10y", "I", "Y0202"),       # 미국 10년 T-NOTE 수익률
        ("usdkrw_kmb", "X", "FX@KRW"),  # 원/달러(KMB)
        ("usdkrw", "X", "FX@KRWKFTC"),  # 원/달러
    )
    for name, mkt, code in overseas:
        try:
            b = kis_get(token, "/uapi/overseas-price/v1/quotations/inquire-daily-chartprice",
                        "FHKST03030100", {
                            "FID_COND_MRKT_DIV_CODE": mkt,
                            "FID_INPUT_ISCD": code,
                            "FID_INPUT_DATE_1": start,
                            "FID_INPUT_DATE_2": TODAY,
                            "FID_PERIOD_DIV_CODE": "D",
                        })
            r2 = rows(b, "output2")
            result["kis"][f"overseas_{name}"] = stamp({
                "code": f"{mkt}/{code}",
                "summary_recent": [pick(r, ["stck_bsop_date", "ovrs_nmix_prpr", "ovrs_nmix_oprc",
                                            "ovrs_nmix_hgpr", "ovrs_nmix_lwpr"]) for r in r2[:5]],
                "output1": rows(b, "output1")[:1],
            })
        except Exception as e:
            err(f"kis.overseas_{name}", e)


# ------------------------------------------- KIS 해외지수 코드 후보(첫 실행 확인용)
def find_overseas_codes():
    try:
        r = requests.get("https://new.real.download.dws.co.kr/common/master/frgn_code.mst.zip",
                         timeout=60)
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        text = z.read(z.namelist()[0]).decode("cp949", errors="replace")
        words = ("VIX", "VOLATILITY", "TREASURY", "T-NOTE", "10Y", "KRW", "원/달러", "미국채", "국채")
        hits = [line.strip()[:90] for line in text.splitlines()
                if any(w in line.upper() for w in words)]
        result["kis"]["overseas_code_candidates"] = hits[:80]
    except Exception as e:
        err("kis.overseas_code_candidates", e)


# ---------------------------------------------------------------- FRED
def collect_fred():
    for sid in ("DGS10", "VIXCLS"):
        try:
            r = requests.get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}", timeout=TIMEOUT)
            r.raise_for_status()
            lines = [l for l in r.text.strip().splitlines()[1:] if not l.endswith(",.") and "," in l]
            last = [dict(zip(("date", "value"), l.split(","))) for l in lines[-5:]]
            result["fred"][sid] = stamp({"recent": last[::-1]})  # 최신이 맨 앞
        except Exception as e:
            err(f"fred.{sid}", e)


def keep_previous():
    """이번 실행에서 못 받은 섹션은 직전 latest.json 값을 그대로 두고 표시"""
    try:
        with open("data/latest.json", encoding="utf-8") as f:
            prev = json.load(f)
    except Exception:
        return
    for group in ("kis", "fred"):
        for k, v in (prev.get(group) or {}).items():
            if k in result[group]:
                continue
            if isinstance(v, dict):
                v["carried_over_from_previous_run"] = True
            result[group][k] = v


def main():
    collect_kis()
    if NOW.strftime("%H%M") >= "1540":  # 코드 후보 목록은 저녁에만 갱신
        find_overseas_codes()
    collect_fred()
    keep_previous()

    os.makedirs("data", exist_ok=True)
    out = json.dumps(result, ensure_ascii=False, indent=2)
    with open("data/latest.json", "w", encoding="utf-8") as f:
        f.write(out)
    with open(f"data/{NOW.strftime('%Y-%m-%d')}.json", "w", encoding="utf-8") as f:
        f.write(out)
    print(f"saved. errors={len(result['errors'])}")
    # 전부 실패했을 때만 실패로 표시(일부 실패는 errors에 기록하고 계속)
    if not result["kis"] and not result["fred"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
