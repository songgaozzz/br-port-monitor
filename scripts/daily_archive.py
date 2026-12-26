"""GitHub Actions 每日无头归档与回测任务（零 matplotlib/中文字体依赖）。

每天自动完成：
1. 抓取巴拉那瓜 COREX 官方 PDF 日报（真实 CHUVA 雨停工时），合并写入 data/corex_rain_log.json；
2. 拉取 Open-Meteo 6 大港 7 天天气与 5 内陆走廊 10 天预报；
3. 尝试抓取桑托斯 APS 与巴拉那瓜 COREX 实时粮船排队明细（失败不影响主体任务）；
4. 更新 data/YYYY-MM-DD.json（保留已有本地高清图表链接）与 data/dates.json；
5. 运行 backtest_engine.run_backtest 更新 data/backtest.json。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import statistics
import urllib.request
import zoneinfo
from pathlib import Path

from appa_corex import COREX_URL, UA, fetch_paranagua_window_weather, parse_corex_pdf
from backtest_engine import run_backtest
from br_logistics_weather import (
    BR_TZ,
    CORRIDORS,
    PORTS,
    _as_list,
    fetch_json_with_retry,
    summarize_corridors,
    summarize_ports,
)

SITE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = SITE_DIR / "data"
HDRS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
}
SANTOS_FUNDEADOS_URL = "https://www.portodesantos.com.br/informacoes-operacionais/operacoes-portuarias/navegacao-e-movimento-de-navios/navios-fundeados/"
SANTOS_ATRACADOS_URL = "https://www.portodesantos.com.br/informacoes-operacionais/operacoes-portuarias/navegacao-e-movimento-de-navios/atracados-porto-terminais/"
PARANAGUA_COREX_LINEUP_URL = "http://www.appaweb.appa.pr.gov.br/appaweb/pesquisa.aspx?WCI=relEmitirLineUpCorex&Criterio=PageSize%3D50&sqlFLG_STATUS=0"


def _parse_tables(html: str) -> list[list[list[str]]]:
    out = []
    for tb in re.findall(r"<table[^>]*>.*?</table>", html, re.I | re.S):
        rows = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tb, re.I | re.S):
            cols = [
                re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
                for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.I | re.S)
            ]
            if cols:
                rows.append(cols)
        out.append(rows)
    return out


def _classify_grain(cargo: str) -> str | None:
    u = cargo.upper()
    if "SOJA" in u and "FARELO" not in u and "OLEO" not in u:
        return "大豆"
    if "FARELO" in u or "PELLETS" in u:
        return "豆粕"
    if "MILHO" in u:
        return "玉米"
    if "TRIGO" in u or "SORGO" in u:
        return "小麦/高粱"
    return None


def _parse_br_num(s: str) -> float:
    s = s.strip()
    if not s:
        return 0.0
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def _parse_dt(s: str) -> dt.datetime | None:
    s = s.strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None


def _archive_corex_json() -> None:
    corex_path = DATA_DIR / "corex_rain_log.json"
    existing: dict[str, dict] = {}
    if corex_path.exists():
        for item in json.loads(corex_path.read_text(encoding="utf-8")):
            if isinstance(item, dict) and item.get("report_key"):
                existing[item["report_key"]] = item

    req = urllib.request.Request(COREX_URL, headers={"User-Agent": UA})
    pdf_bytes = urllib.request.urlopen(req, timeout=30).read()
    parsed = parse_corex_pdf(pdf_bytes)
    om_wx = fetch_paranagua_window_weather(parsed["window_start"], parsed["window_end"])
    rec = {
        **parsed,
        **om_wx,
        "archived_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    existing[rec["report_key"]] = rec
    ordered = [existing[k] for k in sorted(existing.keys())]
    corex_path.write_text(json.dumps(ordered, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"COREX_ARCHIVED: {rec['report_key']} (total={len(ordered)})")


def _fetch_weather_payload(port_days: int = 7, corr_days: int = 10) -> dict:
    all_land_nodes = [(p.lat, p.lon) for p in PORTS] + [(c.lat, c.lon) for c in CORRIDORS]
    land_payload = _as_list(fetch_json_with_retry(
        "https://api.open-meteo.com/v1/forecast",
        {
            "latitude": ",".join(f"{lat:.4f}" for lat, _ in all_land_nodes),
            "longitude": ",".join(f"{lon:.4f}" for _, lon in all_land_nodes),
            "hourly": "precipitation,temperature_2m,relative_humidity_2m,wind_speed_10m,wind_gusts_10m,weather_code",
            "forecast_days": str(max(port_days, corr_days)),
            "timezone": BR_TZ,
        },
    ))
    marine_payload = _as_list(fetch_json_with_retry(
        "https://marine-api.open-meteo.com/v1/marine",
        {
            "latitude": ",".join(f"{p.marine_lat:.4f}" for p in PORTS),
            "longitude": ",".join(f"{p.marine_lon:.4f}" for p in PORTS),
            "hourly": "wave_height,swell_wave_height",
            "forecast_days": str(port_days),
            "timezone": BR_TZ,
        },
    ))
    n_ports = len(PORTS)
    return {
        "ports": summarize_ports(land_payload[:n_ports], marine_payload, days=port_days),
        "corridors": summarize_corridors(land_payload[n_ports:], days=corr_days),
    }


def _fetch_lineup_payload() -> dict:
    now_br = dt.datetime.now(zoneinfo.ZoneInfo(BR_TZ)).replace(tzinfo=None)

    # Santos
    sf_html = urllib.request.urlopen(urllib.request.Request(SANTOS_FUNDEADOS_URL, headers=HDRS), timeout=25).read().decode("utf-8", errors="ignore")
    sf_rows = _parse_tables(sf_html)[0][1:]
    s_anchored, s_sugar = [], []
    for r in sf_rows:
        if len(r) < 13:
            continue
        op, cargo = r[7].upper(), r[8].upper()
        wt = _parse_br_num(r[9])
        arr = _parse_dt(r[4])
        wait_d = (now_br - arr).total_seconds() / 86400.0 if arr else None
        if "ACUCAR" in cargo and op == "EMB":
            s_sugar.append({"ship": r[0], "wt": wt, "wait_d": wait_d})
            continue
        cat = _classify_grain(cargo)
        if cat and op == "EMB":
            s_anchored.append({
                "ship": r[0],
                "cat": cat,
                "cargo": cat,
                "terminal": r[12],
                "wt": wt,
                "wait_d": round(wait_d, 1) if wait_d is not None else None,
            })
    s_anchored.sort(key=lambda x: x["wait_d"] or 0.0, reverse=True)
    s_waits = [x["wait_d"] for x in s_anchored if x["wait_d"] is not None and x["wait_d"] <= 35.0]

    sa_html = urllib.request.urlopen(urllib.request.Request(SANTOS_ATRACADOS_URL, headers=HDRS), timeout=25).read().decode("utf-8", errors="ignore")
    sa_rows = _parse_tables(sa_html)[0][1:]
    s_berthed = []
    for r in sa_rows:
        if len(r) < 9:
            continue
        cat = _classify_grain(r[6])
        emb = _parse_br_num(r[8])
        if cat and emb > 0:
            s_berthed.append({"ship": r[1], "cat": cat, "wt": emb, "berth": r[0]})

    # Paranaguá COREX lineup
    pg_html = urllib.request.urlopen(urllib.request.Request(PARANAGUA_COREX_LINEUP_URL, headers=HDRS), timeout=25).read().decode("utf-8", errors="ignore")
    tbs = _parse_tables(pg_html)
    emit_txt = tbs[0][0][2] if tbs and tbs[0] and len(tbs[0][0]) >= 3 else ""
    sections: dict[str, list[dict]] = {k: [] for k in ("ATRACADOS", "PROGRAMADOS", "LINE UP", "PRÉ-LINE UP", "ANUNCIADOS", "DESPACHADOS")}
    for tb in tbs[1:]:
        if len(tb) < 2:
            continue
        sec_title = tb[0][0].upper()
        headers = tb[1]
        h_idx = {h: i for i, h in enumerate(headers)}
        key = next((k for k in sections if sec_title.startswith(k)), None)
        if not key:
            continue
        for r in tb[2:]:
            if len(r) < len(headers) - 1:
                continue
            prod = r[h_idx["PRODUTOS"]] if "PRODUTOS" in h_idx else ""
            cat = _classify_grain(prod) or "小麦/高粱"
            tons = _parse_br_num(r[h_idx["TONS PREV"]]) if "TONS PREV" in h_idx else 0.0
            arr = _parse_dt(r[h_idx["CHEGADA"]]) if "CHEGADA" in h_idx else None
            berth_dt = _parse_dt(r[h_idx["ATRACAÇÃO"]]) if "ATRACAÇÃO" in h_idx else None
            wait_now = (now_br - arr).total_seconds() / 86400.0 if arr else None
            actual_wait = (berth_dt - arr).total_seconds() / 86400.0 if (arr and berth_dt) else None
            sections[key].append({
                "ship": r[h_idx["EMBARCAÇÃO"]],
                "berth": r[h_idx["BERÇO"]],
                "cat": cat,
                "tons": tons,
                "wait_now": round(wait_now, 1) if wait_now is not None else None,
                "actual_wait": round(actual_wait, 1) if actual_wait is not None else None,
            })

    p_queue = sections["PROGRAMADOS"] + sections["LINE UP"] + sections["PRÉ-LINE UP"]
    p_queue_tagged = (
        [{"stage": "待靠 (PROGRAMADOS)", **x} for x in sections["PROGRAMADOS"]]
        + [{"stage": "主队列 (LINE UP)", **x} for x in sections["LINE UP"]]
        + [{"stage": "预排队 (PRÉ-LINE UP)", **x} for x in sections["PRÉ-LINE UP"]]
    )
    p_waits = [x["wait_now"] for x in p_queue if x["wait_now"] is not None]

    return {
        "paranagua": {
            "emissao": emit_txt,
            "queue_count": len(p_queue),
            "queue_tons_10k": round(sum(x["tons"] for x in p_queue) / 10000.0, 2),
            "queue_median_wait_d": round(float(statistics.median(p_waits)), 1) if p_waits else None,
            "departed_72h_tons_10k": round(sum(x["tons"] for x in sections["DESPACHADOS"]) / 10000.0, 2),
            "queue_vessels": p_queue_tagged,
            "berthed_vessels": sections["ATRACADOS"],
            "announced_vessels": sections["ANUNCIADOS"],
        },
        "santos": {
            "anchored_count": len(s_anchored),
            "anchored_tons_10k": round(sum(x["wt"] for x in s_anchored) / 10000.0, 2),
            "median_wait_d": round(float(statistics.median(s_waits)), 1) if s_waits else None,
            "berthed_count": len(s_berthed),
            "sugar_count": len(s_sugar),
            "anchored_vessels": s_anchored,
            "berthed_vessels": s_berthed,
        },
    }


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now_cst = dt.datetime.now(zoneinfo.ZoneInfo("Asia/Shanghai"))
    date_label = now_cst.strftime("%Y-%m-%d")
    run_date = now_cst.strftime("%Y%m%d")

    try:
        _archive_corex_json()
    except Exception as exc:
        print("WARN COREX PDF archive failed:", exc)

    out_json = DATA_DIR / f"{date_label}.json"
    existing_snap = json.loads(out_json.read_text(encoding="utf-8")) if out_json.exists() else {}

    weather = _fetch_weather_payload()
    lineup = existing_snap.get("lineup")
    try:
        lineup = _fetch_lineup_payload()
        print("LINEUP_FETCHED: OK")
    except Exception as exc:
        print("WARN lineup fetch failed (keeping previous):", exc)

    payload = {
        "date": run_date,
        "date_label": date_label,
        "generated_at": now_cst.strftime("%Y-%m-%d %H:%M CST"),
        "weather": weather,
        "lineup": lineup,
        "charts": existing_snap.get("charts", []),
    }
    out_json.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print("SNAPSHOT_SAVED:", out_json)

    all_dates = sorted([p.stem for p in DATA_DIR.glob("????-??-??.json")], reverse=True)
    (DATA_DIR / "dates.json").write_text(
        json.dumps({"dates": all_dates, "updated_at": payload["generated_at"]}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    run_backtest(SITE_DIR)


if __name__ == "__main__":
    main()
