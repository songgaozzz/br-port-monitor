"""四层自动回测引擎（P0 诚实口径版）：
1. 气象预报准度回测：过去 60 天 Open-Meteo 历史预报 vs 5 港周边真实地面 METAR 观测（含覆盖率、日完整性过滤与弱样本标识）；
2. 码头真实停装回测：巴拉那瓜 COREX 真实 CHUVA 工时 vs 三种模型口径（4 档业务分档 + ±3h 误差带命中率 + MAE/Bias）；
3. 历史期次预报稳定性核验：已发布历史期次（D-1 / D-2 / D-3 / D-5 / D-7）预报 vs 事后 Open-Meteo（含雨量 MAE 与漏警率）；
4. 港口拥堵与实况降雨时序：逐日记录桑托斯/巴拉那瓜排队吨位、中位等待天数与已完成的前 7 天累计实况降雨。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import time
import urllib.parse
import urllib.request
import zoneinfo
from collections import defaultdict
from pathlib import Path

RUNNER = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (compatible; sa-soy-weather/1.0)"
BR_TZ = "America/Sao_Paulo"

# 5 港周边 WMO/ICAO 地面气象站（用于 60 天滚动气象准度回测）
METAR_STATIONS = [
    ("santos", "桑托斯", "SBST", -23.928, -46.299),
    ("sfs", "圣弗朗西斯科/巴拉那瓜片区", "SBJV", -26.224, -48.797),
    ("riogrande", "里奥格兰德周边", "SBPK", -31.718, -52.328),
    ("barcarena", "巴卡雷纳/贝伦", "SBBE", -1.379, -48.476),
    ("itaqui", "伊塔基/圣路易斯", "SBSL", -2.585, -44.234),
]

RAIN_HOUR_MM = 0.5
HUMID_DRIZZLE_MIN_MM = 0.1
HUMID_DRIZZLE_RH = 90.0
MIN_DAY_HOURS = 10             # METAR 日完整性门槛（兼容固定日间班次机场如 SBST ~11h/天，另以 coverage_pct 标注非全天站）
MIN_OBS_WET_DAYS = 5           # 实况湿日(<5天)标注“样本过少”
CALIBRATION_MIN_SAMPLES = 15   # COREX 满 15 期后具备重拟合条件
LAG_MIN_DAYS = 14              # 拥堵时序满 14 个完整样本后计算滞后相关


def _fetch_text(url: str, timeout: int = 60, attempts: int = 4) -> str:
    last_err: Exception | None = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as exc:
            last_err = exc
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"请求失败 {url}: {last_err}")


def _fetch_metar_window(stations: list[str], start_d: dt.date, end_d: dt.date) -> dict[str, dict[str, bool]]:
    params = [
        *[("station", s) for s in stations],
        ("data", "wxcodes"),
        ("year1", str(start_d.year)), ("month1", str(start_d.month)), ("day1", str(start_d.day)),
        ("year2", str(end_d.year)), ("month2", str(end_d.month)), ("day2", str(end_d.day)),
        ("tz", BR_TZ),
        ("format", "onlycomma"), ("latlon", "no"), ("elev", "no"),
        ("missing", "M"), ("trace", "T"), ("direct", "no"),
        ("report_type", "3"), ("report_type", "4"),
    ]
    url = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?" + urllib.parse.urlencode(params)
    text = _fetch_text(url, timeout=60)
    rows: dict[str, dict[str, bool]] = defaultdict(dict)
    for r in csv.DictReader(io.StringIO(text)):
        st = r.get("station", "")
        valid = r.get("valid", "")
        wx = r.get("wxcodes", "M")
        if not st or len(valid) < 13:
            continue
        hr = valid[:13] + ":00"
        has_rain = (wx != "M") and any(tok in wx for tok in ("RA", "DZ", "TS", "SH", "GR", "GS"))
        rows[st][hr] = rows[st].get(hr, False) or has_rain
    return rows


def _fetch_om_historical_hourly(lat: float, lon: float, start_d: dt.date, end_d: dt.date) -> dict[str, float]:
    q = urllib.parse.urlencode({
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "start_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "hourly": "precipitation",
        "timezone": BR_TZ,
    })
    url = f"https://historical-forecast-api.open-meteo.com/v1/forecast?{q}"
    data = json.loads(_fetch_text(url, timeout=60))
    h = data["hourly"]
    return {t.replace("T", " "): (p or 0.0) for t, p in zip(h["time"], h["precipitation"])}


def _fetch_om_historical_hourly_batch(
    stations: list[tuple[str, str, str, float, float]],
    start_d: dt.date,
    end_d: dt.date,
) -> dict[str, dict[str, float]]:
    q = urllib.parse.urlencode({
        "latitude": ",".join(f"{s[3]:.4f}" for s in stations),
        "longitude": ",".join(f"{s[4]:.4f}" for s in stations),
        "start_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "hourly": "precipitation",
        "timezone": BR_TZ,
    })
    url = f"https://historical-forecast-api.open-meteo.com/v1/forecast?{q}"
    raw = json.loads(_fetch_text(url, timeout=60))
    items = raw if isinstance(raw, list) else [raw]
    out: dict[str, dict[str, float]] = {}
    for s, item in zip(stations, items):
        h = item["hourly"]
        out[s[2]] = {t.replace("T", " "): (p or 0.0) for t, p in zip(h["time"], h["precipitation"])}
    return out


def run_metar_backtest(end_d: dt.date, lookback_days: int = 60) -> dict:
    """过去 N 天 Open-Meteo 历史预报 vs 5 港真实 METAR 观测准度回测。"""
    start_d = end_d - dt.timedelta(days=lookback_days - 1)
    expected_hours = lookback_days * 24
    metar = _fetch_metar_window([s[2] for s in METAR_STATIONS], start_d, end_d)
    om_by_icao = _fetch_om_historical_hourly_batch(METAR_STATIONS, start_d, end_d)

    port_stats = []
    for key, label, icao, lat, lon in METAR_STATIONS:
        obs = metar.get(icao, {})
        if len(obs) < 100:
            continue
        om = om_by_icao.get(icao, {})
        common = sorted(set(obs.keys()) & set(om.keys()))
        if not common:
            continue

        obs_h = sum(1 for k in common if obs[k])
        om_05_h = sum(1 for k in common if om[k] >= RAIN_HOUR_MM)
        om_02_h = sum(1 for k in common if om[k] >= 0.2)

        # 按天统计：仅保留有效对齐小时 >= MIN_DAY_HOURS 的完整日
        d_obs: dict[str, int] = defaultdict(int)
        d_om: dict[str, int] = defaultdict(int)
        d_cnt: dict[str, int] = defaultdict(int)
        for k in common:
            d = k[:10]
            d_cnt[d] += 1
            if obs[k]:
                d_obs[d] += 1
            if om[k] >= RAIN_HOUR_MM:
                d_om[d] += 1

        valid_days = sorted(d for d, c in d_cnt.items() if c >= MIN_DAY_HOURS)
        if valid_days:
            xs = [d_obs[d] for d in valid_days]
            ys = [d_om[d] for d in valid_days]
            mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
            num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
            den = (sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys)) ** 0.5
            corr = round(num / den, 2) if den else 0.0
            daily_mae = round(sum(abs(x - y) for x, y in zip(xs, ys)) / len(valid_days), 2)

            obs_wet_days = [d for d in valid_days if d_obs[d] >= 2]
            om_wet_days = [d for d in valid_days if d_om[d] >= 2]
            tp_days = len(set(obs_wet_days) & set(om_wet_days))
            recall = round(tp_days / len(obs_wet_days) * 100, 1) if obs_wet_days else None
            precision = round(tp_days / len(om_wet_days) * 100, 1) if om_wet_days else None
        else:
            corr = None
            daily_mae = None
            obs_wet_days = []
            om_wet_days = []
            recall = None
            precision = None

        port_stats.append({
            "key": key,
            "label": label,
            "icao": icao,
            "matched_hours": len(common),
            "coverage_pct": round(len(common) / expected_hours * 100, 1),
            "partial_day": (len(common) / expected_hours * 100) < 70.0,
            "valid_days": len(valid_days),
            "obs_wet_days": len(obs_wet_days),
            "om_wet_days": len(om_wet_days),
            "low_sample": len(obs_wet_days) < MIN_OBS_WET_DAYS,
            "metar_rain_hours": obs_h,
            "om_05_hours": om_05_h,
            "om_02_hours": om_02_h,
            "ratio_05": round(om_05_h / obs_h, 2) if obs_h else None,
            "ratio_02": round(om_02_h / obs_h, 2) if obs_h else None,
            "daily_corr": corr,
            "daily_mae_h": daily_mae,
            "wet_day_recall_pct": recall,
            "wet_day_precision_pct": precision,
        })

    return {
        "window_start": start_d.isoformat(),
        "window_end": end_d.isoformat(),
        "lookback_days": lookback_days,
        "min_day_hours": MIN_DAY_HOURS,
        "min_obs_wet_days": MIN_OBS_WET_DAYS,
        "ports": port_stats,
    }


def _corex_tier(h: float) -> str:
    if h < 1.0:
        return "顺畅"
    if h < 5.0:
        return "轻微"
    if h < 10.0:
        return "受阻"
    return "重度"


def _load_corex_rows(site_data_dir: Path) -> list[dict]:
    """合并网页 data/corex_rain_log.json 与本地 _runner/data/appa_corex/corex_rain_log.jsonl。"""
    merged: dict[str, dict] = {}
    candidates = [
        site_data_dir / "corex_rain_log.json",
        RUNNER / "data" / "appa_corex" / "corex_rain_log.jsonl",
    ]
    for p in candidates:
        if not p.exists():
            continue
        if p.suffix == ".json":
            try:
                items = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and item.get("report_key"):
                            merged[item["report_key"]] = item
            except Exception:
                continue
        else:
            for ln in p.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    item = json.loads(ln)
                    if item.get("report_key"):
                        merged[item["report_key"]] = item
    return [merged[k] for k in sorted(merged.keys())]


def run_corex_backtest(site_data_dir: Path) -> dict:
    """基于已归档的巴拉那瓜 COREX 官方日报，计算真实停装工时 4 档命中、±3h 命中、MAE 与 Bias。"""
    rows = _load_corex_rows(site_data_dir)
    if not rows:
        return {
            "sample_count": 0,
            "calibration_ready": False,
            "calibration_min_samples": CALIBRATION_MIN_SAMPLES,
            "samples": [],
            "metrics": {},
        }

    samples = []
    for r in rows:
        actual = r.get("grain_avg_chuva_h")
        if actual is None:
            continue
        h05 = r.get("om_h_ge_05", 0)
        hd = r.get("om_h_humid_drizzle", 0)
        hrisk = r.get("om_h_risk_total", h05 + hd)
        h02 = r.get("om_h_ge_02", 0)

        act_tier = _corex_tier(actual)
        t05 = _corex_tier(h05)
        trisk = _corex_tier(hrisk)
        t02 = _corex_tier(h02)

        berths_summary = "；".join(
            f"{b.get('berth', '')}({b.get('products', '')}): {b.get('chuva_hours', 0)}h"
            for b in (r.get("berths") or [])
        )
        samples.append({
            "report_key": r["report_key"],
            "window": f"{r['window_start']} ~ {r['window_end'][11:]}",
            "actual_grain_avg_h": actual,
            "actual_grain_max_h": r.get("grain_max_chuva_h"),
            "actual_tier": act_tier,
            "om_rain_mm": r.get("om_rain_mm", 0.0),
            "om_avg_rh": r.get("om_avg_rh"),
            "om_h_ge_05": h05,
            "om_h_humid_drizzle": hd,
            "om_h_risk_total": hrisk,
            "om_h_ge_02": h02,
            "tier_05": t05,
            "tier_risk": trisk,
            "tier_02": t02,
            "err_ge_05": round(h05 - actual, 2),
            "err_risk_total": round(hrisk - actual, 2),
            "err_ge_02": round(h02 - actual, 2),
            "within_3h_05": abs(h05 - actual) <= 3.0,
            "within_3h_risk": abs(hrisk - actual) <= 3.0,
            "within_3h_02": abs(h02 - actual) <= 3.0,
            "berths_summary": berths_summary,
        })

    if not samples:
        return {
            "sample_count": 0,
            "calibration_ready": False,
            "calibration_min_samples": CALIBRATION_MIN_SAMPLES,
            "samples": [],
            "metrics": {},
        }

    n = len(samples)
    mae_05 = round(sum(abs(s["err_ge_05"]) for s in samples) / n, 2)
    bias_05 = round(sum(s["err_ge_05"] for s in samples) / n, 2)
    mae_risk = round(sum(abs(s["err_risk_total"]) for s in samples) / n, 2)
    bias_risk = round(sum(s["err_risk_total"] for s in samples) / n, 2)
    mae_02 = round(sum(abs(s["err_ge_02"]) for s in samples) / n, 2)
    bias_02 = round(sum(s["err_ge_02"] for s in samples) / n, 2)

    t4_05 = sum(1 for s in samples if s["tier_05"] == s["actual_tier"])
    t4_risk = sum(1 for s in samples if s["tier_risk"] == s["actual_tier"])
    t4_02 = sum(1 for s in samples if s["tier_02"] == s["actual_tier"])

    w3_05 = sum(1 for s in samples if s["within_3h_05"])
    w3_risk = sum(1 for s in samples if s["within_3h_risk"])
    w3_02 = sum(1 for s in samples if s["within_3h_02"])

    return {
        "sample_count": n,
        "calibration_ready": n >= CALIBRATION_MIN_SAMPLES,
        "calibration_min_samples": CALIBRATION_MIN_SAMPLES,
        "samples": list(reversed(samples)),
        "metrics": {
            "mae_ge_05_h": mae_05,
            "bias_ge_05_h": bias_05,
            "tier4_hit_05": f"{t4_05}/{n}",
            "within_3h_hit_05": f"{w3_05}/{n}",
            "mae_risk_total_h": mae_risk,
            "bias_risk_total_h": bias_risk,
            "tier4_hit_risk": f"{t4_risk}/{n}",
            "within_3h_hit_risk": f"{w3_risk}/{n}",
            "mae_ge_02_h": mae_02,
            "bias_ge_02_h": bias_02,
            "tier4_hit_02": f"{t4_02}/{n}",
            "within_3h_hit_02": f"{w3_02}/{n}",
        },
    }


def _fetch_port_daily_actuals(
    port_defs: list,
    start_d: dt.date,
    end_d: dt.date,
    ref_date: dt.date,
) -> dict[str, dict[str, dict]]:
    """拉取指定日期范围内 6 大港已完成日期的 Open-Meteo 逐日降水与风险等级。"""
    lats = ",".join(f"{p.lat:.4f}" for p in port_defs)
    lons = ",".join(f"{p.lon:.4f}" for p in port_defs)

    # 先拉 historical-forecast-api 覆盖完整历史区间，再用最近 past_days=16 覆盖最新回算
    daily_raw: dict[str, dict[str, list[tuple[float, float]]]] = {p.key: defaultdict(list) for p in port_defs}

    def _merge(payload_list: list[dict]) -> None:
        for pdef, item in zip(port_defs, payload_list):
            h = item.get("hourly", {})
            times = h.get("time", [])
            precs = h.get("precipitation", [])
            rhs = h.get("relative_humidity_2m", [])
            tmp: dict[str, list[tuple[float, float]]] = defaultdict(list)
            for t, pr, rh in zip(times, precs, rhs):
                tmp[t[:10]].append((pr or 0.0, rh or 0.0))
            for d_str, rows in tmp.items():
                if len(rows) >= 24:
                    daily_raw[pdef.key][d_str] = rows

    q_hist = urllib.parse.urlencode({
        "latitude": lats,
        "longitude": lons,
        "start_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "hourly": "precipitation,relative_humidity_2m",
        "timezone": BR_TZ,
    })
    try:
        hist_p = json.loads(_fetch_text(f"https://historical-forecast-api.open-meteo.com/v1/forecast?{q_hist}", timeout=60))
        _merge(hist_p if isinstance(hist_p, list) else [hist_p])
    except Exception:
        pass

    q_recent = urllib.parse.urlencode({
        "latitude": lats,
        "longitude": lons,
        "hourly": "precipitation,relative_humidity_2m",
        "past_days": "16",
        "forecast_days": "1",
        "timezone": BR_TZ,
    })
    rec_p = json.loads(_fetch_text(f"https://api.open-meteo.com/v1/forecast?{q_recent}", timeout=60))
    _merge(rec_p if isinstance(rec_p, list) else [rec_p])

    actuals: dict[str, dict[str, dict]] = {}
    for pdef in port_defs:
        actuals[pdef.key] = {}
        for d_str, rows in daily_raw[pdef.key].items():
            if dt.date.fromisoformat(d_str) >= ref_date:
                continue  # 仅评估已完成日期
            rh_cnt = sum(1 for pr, _ in rows if pr >= RAIN_HOUR_MM)
            hd_cnt = sum(1 for pr, rh in rows if HUMID_DRIZZLE_MIN_MM <= pr < RAIN_HOUR_MM and rh >= HUMID_DRIZZLE_RH)
            mm_tot = round(sum(pr for pr, _ in rows), 1)
            if rh_cnt >= 5 or (rh_cnt + hd_cnt) >= 10 or mm_tot >= 15.0:
                lvl = "🔴"
            elif rh_cnt >= 2 or (rh_cnt + hd_cnt) >= 4 or mm_tot >= 2.0:
                lvl = "🟡"
            else:
                lvl = "🟢"
            actuals[pdef.key][d_str] = {"rh": rh_cnt, "hd": hd_cnt, "mm": mm_tot, "lvl": lvl}
    return actuals


def run_lead_time_backtest(site_data_dir: Path, ref_date: dt.date, actuals: dict[str, dict[str, dict]]) -> dict:
    """用已发布的历史快照 JSON（D-1 / D-2 / D-3 / D-5 / D-7 预报）对齐事后 Open-Meteo 稳定性核验。"""
    snapshot_files = sorted(site_data_dir.glob("????-??-??.json"))
    if not snapshot_files or not actuals:
        return {"total_evals": 0, "summary_by_lead": {}, "records": [], "note": "本表核验的是 Open-Meteo 预报稳定性（非码头真实停装）。"}

    records = []
    for sf in snapshot_files:
        issue_d = dt.date.fromisoformat(sf.stem)
        snap = json.loads(sf.read_text(encoding="utf-8"))
        for p in snap.get("weather", {}).get("ports", []):
            pkey = p["key"]
            for day in p.get("daily", []):
                tgt_str = day["date"]
                tgt_d = dt.date.fromisoformat(tgt_str)
                lead = (tgt_d - issue_d).days
                if lead not in (1, 2, 3, 5, 7):
                    continue
                act = actuals.get(pkey, {}).get(tgt_str)
                if not act:
                    continue
                fcst_risk = day["level"] in ("🟡", "🔴")
                act_risk = act["lvl"] in ("🟡", "🔴")
                records.append({
                    "issue_date": sf.stem,
                    "target_date": tgt_str,
                    "lead_days": lead,
                    "port_key": pkey,
                    "port_name": p["name"].split(" (")[0],
                    "fcst_rh": day["rain_hours"],
                    "fcst_mm": day["rain_mm"],
                    "fcst_lvl": day["level"],
                    "act_rh": act["rh"],
                    "act_mm": act["mm"],
                    "act_lvl": act["lvl"],
                    "lvl_exact_match": day["level"] == act["lvl"],
                    "risk_match": fcst_risk == act_risk,
                    "missed_alarm": act_risk and (not fcst_risk),
                    "false_alarm": fcst_risk and (not act_risk),
                    "err_rh": day["rain_hours"] - act["rh"],
                    "err_mm": round(day["rain_mm"] - act["mm"], 1),
                })

    summary_by_lead = {}
    for ld in sorted({r["lead_days"] for r in records}):
        sub = [r for r in records if r["lead_days"] == ld]
        act_risk_cnt = sum(1 for r in sub if r["act_lvl"] in ("🟡", "🔴"))
        missed_cnt = sum(1 for r in sub if r["missed_alarm"])
        summary_by_lead[f"D-{ld}"] = {
            "count": len(sub),
            "mae_rh": round(sum(abs(r["err_rh"]) for r in sub) / len(sub), 2),
            "mae_mm": round(sum(abs(r["err_mm"]) for r in sub) / len(sub), 2),
            "exact_hit_pct": round(sum(1 for r in sub if r["lvl_exact_match"]) / len(sub) * 100, 1),
            "wet_dry_hit_pct": round(sum(1 for r in sub if r["risk_match"]) / len(sub) * 100, 1),
            "actual_risk_count": act_risk_cnt,
            "missed_alarm_count": missed_cnt,
            "missed_alarm_pct": round(missed_cnt / act_risk_cnt * 100, 1) if act_risk_cnt else None,
        }

    return {
        "total_evals": len(records),
        "note": "本表核验的是 Open-Meteo 预报稳定性（对比其事后回算），并非码头真实停装。",
        "summary_by_lead": summary_by_lead,
        "records": sorted(records, key=lambda r: (r["target_date"], r["lead_days"], r["port_key"]), reverse=True)[:120],
    }


def _sum_prev_7d(port_actuals: dict[str, dict], day_d: dt.date) -> tuple[int | None, float | None]:
    vals = []
    for k in range(1, 8):
        ds = (day_d - dt.timedelta(days=k)).isoformat()
        if ds in port_actuals:
            vals.append(port_actuals[ds])
    if len(vals) < 7:
        return None, None
    return sum(v["rh"] for v in vals), round(sum(v["mm"] for v in vals), 1)


def build_congestion_history(
    site_data_dir: Path,
    actuals: dict[str, dict[str, dict]],
) -> tuple[list[dict], dict]:
    """汇总所有历史期次的桑托斯/巴拉那瓜排队水位与已完成实况降雨（含前 7 天累计）。"""
    pg_act = actuals.get("paranagua", {})
    st_act = actuals.get("santos", {})

    series = []
    complete_days = 0
    for sf in sorted(site_data_dir.glob("????-??-??.json")):
        d_str = sf.stem
        d_obj = dt.date.fromisoformat(d_str)
        snap = json.loads(sf.read_text(encoding="utf-8"))
        lu = snap.get("lineup") or {}
        pg = lu.get("paranagua") or {}
        st = lu.get("santos") or {}
        ports = {p["key"]: p for p in snap.get("weather", {}).get("ports", [])}
        pg_d0 = ports.get("paranagua", {}).get("daily", [{}])[0]
        st_d0 = ports.get("santos", {}).get("daily", [{}])[0]

        pg_7d_rh, pg_7d_mm = _sum_prev_7d(pg_act, d_obj)
        st_7d_rh, st_7d_mm = _sum_prev_7d(st_act, d_obj)

        row = {
            "date": d_str,
            "pgua_queue_tons_10k": pg.get("queue_tons_10k"),
            "pgua_med_wait_d": pg.get("queue_median_wait_d"),
            "pgua_fcst_d0_rh": pg_d0.get("rain_hours"),
            "pgua_act_d0_rh": pg_act[d_str]["rh"] if d_str in pg_act else None,
            "pgua_act_7d_rh": pg_7d_rh,
            "pgua_act_7d_mm": pg_7d_mm,
            "santos_anchored_tons_10k": st.get("anchored_tons_10k"),
            "santos_med_wait_d": st.get("median_wait_d"),
            "santos_fcst_d0_rh": st_d0.get("rain_hours"),
            "santos_act_d0_rh": st_act[d_str]["rh"] if d_str in st_act else None,
            "santos_act_7d_rh": st_7d_rh,
            "santos_act_7d_mm": st_7d_mm,
        }
        if (
            row["pgua_med_wait_d"] is not None
            and row["santos_med_wait_d"] is not None
            and row["pgua_act_7d_rh"] is not None
            and row["santos_act_7d_rh"] is not None
        ):
            complete_days += 1
        series.append(row)

    meta = {
        "complete_days": complete_days,
        "lag_min_days": LAG_MIN_DAYS,
        "lag_ready": complete_days >= LAG_MIN_DAYS,
    }
    return series, meta


def run_backtest(site_dir: Path, ref_date: dt.date | None = None) -> Path:
    """运行全部回测模块并写入 br-port-monitor/data/backtest.json。"""
    if ref_date is None:
        ref_date = dt.datetime.now(zoneinfo.ZoneInfo(BR_TZ)).date()
    yesterday = ref_date - dt.timedelta(days=1)

    site_data_dir = site_dir / "data"
    site_data_dir.mkdir(parents=True, exist_ok=True)

    from br_logistics_weather import PORTS as PORT_DEFS

    snap_dates = [dt.date.fromisoformat(p.stem) for p in sorted(site_data_dir.glob("????-??-??.json"))]
    min_d = (min(snap_dates) - dt.timedelta(days=8)) if snap_dates else (yesterday - dt.timedelta(days=14))
    start_actuals = min(min_d, yesterday - dt.timedelta(days=14))
    actuals = _fetch_port_daily_actuals(PORT_DEFS, start_actuals, yesterday, ref_date)

    metar_bt = run_metar_backtest(yesterday, lookback_days=60)
    corex_bt = run_corex_backtest(site_data_dir)
    lead_bt = run_lead_time_backtest(site_data_dir, ref_date, actuals)
    cong_hist, cong_meta = build_congestion_history(site_data_dir, actuals)

    out = {
        "generated_at": dt.datetime.now(zoneinfo.ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M CST"),
        "metar_60d": metar_bt,
        "corex_berth": corex_bt,
        "lead_time": lead_bt,
        "congestion_history": cong_hist,
        "congestion_meta": cong_meta,
    }
    out_path = site_data_dir / "backtest.json"
    out_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print("BACKTEST_SAVED:", out_path)
    return out_path


if __name__ == "__main__":
    run_backtest(RUNNER.parent / "br-port-monitor")
