"""巴西收割期物流走廊与核心港口发船天气监测（方案 A：轻量文字/表格简报）。

基于 Open-Meteo 逐小时天气预报与 Marine API，统计：
1. 核心散货粮港未来 7 天“降雨停装小时数”（precip >= 0.2 mm/h）、日雨量、阵风与近海浪高；
2. 内陆收割及集港干线（BR-163 北上走廊、南下铁路枢纽）未来 10 天干湿作业窗口。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo
from dataclasses import dataclass
from pathlib import Path

from appa_corex import archive_corex

UA_OM = "Mozilla/5.0 (compatible; sa-soy-weather/1.0)"
RUNNER = Path(__file__).resolve().parent
BR_TZ = "America/Sao_Paulo"

# 港口降雨停装与风浪判定阈值（经 2026 年 2-3 月巴西 5 港周边 METAR 实测对齐与 NPCP 规范校准）
RAIN_HOUR_MM = 0.5       # >=0.5 mm/h 与 METAR 实测降雨小时数最接近（0.81x-1.33x，过滤 0.1-0.4mm/h 毛毛雨偏差）
HUMID_DRIZZLE_MIN_MM = 0.1
HUMID_DRIZZLE_RH = 90.0  # 0.1-0.4 mm/h 毛毛雨叠加 >=90% 高湿，粮食泊位常延续关舱
HEAVY_RAIN_DAY_MM = 15.0 # 单日强降水参考线
HIGH_WIND_KMH = 40.0     # 10m 持续风速 >=40 km/h（蒲福 6 级，贴近 NPCP 港内作业警戒线）
HIGH_GUST_KMH = 65.0     # 10m 阵风 >=65 km/h（避开北方弧 45-55 km/h 常态信风误报）
HIGH_WAVE_M = 2.0        # 近海锚地/港外有效浪高参考线
STORM_WMO_CODES = {65, 81, 82, 95, 96, 99}  # 大雨、强阵雨、雷暴 WMO 代码


@dataclass(frozen=True)
class PortNode:
    """巴西核心粮食出口港节点（港区陆上坐标 + 港外近海海况坐标）。"""

    key: str
    name: str
    region: str
    lat: float
    lon: float
    marine_lat: float
    marine_lon: float


@dataclass(frozen=True)
class CorridorNode:
    """内陆收割与集疏运走廊节点。"""

    key: str
    name: str
    corridor: str
    lat: float
    lon: float


PORTS: list[PortNode] = [
    PortNode("santos", "桑托斯 (Santos, SP)", "东南部主力", -23.9608, -46.3336, -24.10, -46.20),
    PortNode("paranagua", "巴拉那瓜 (Paranaguá, PR)", "南部主力", -25.5163, -48.5225, -25.65, -48.15),
    PortNode("sfs", "圣弗朗西斯科 (SFS, SC)", "南部主力", -26.2433, -48.6383, -26.20, -48.35),
    PortNode("riogrande", "里奥格兰德 (Rio Grande, RS)", "南部主力", -32.0350, -52.0986, -32.22, -51.95),
    PortNode("barcarena", "巴卡雷纳 (Barcarena, PA)", "北方弧", -1.5450, -48.7450, -0.50, -47.90),
    PortNode("itaqui", "伊塔基 (Itaqui, MA)", "北方弧", -2.5780, -44.3670, -2.35, -44.30),
]

CORRIDORS: list[CorridorNode] = [
    CorridorNode("sorriso", "索里索 (Sorriso, MT)", "BR-163 起点/早熟产区", -12.5425, -55.7211),
    CorridorNode("novoprogresso", "新普罗格雷索 (Novo Progresso, PA)", "BR-163 中段干线", -7.1450, -55.3830),
    CorridorNode("miritituba", "米里蒂图巴 (Miritituba, PA)", "BR-163 终点/河港转运", -4.2890, -55.9550),
    CorridorNode("rondonopolis", "隆多诺波利斯 (Rondonópolis, MT)", "南下铁路枢纽", -16.4706, -54.6356),
    CorridorNode("dourados", "杜拉杜斯 (Dourados, MS)", "中南部集港干线", -22.2211, -54.8056),
]


def _parse_retry_after(header_val: str | None) -> float | None:
    if not header_val:
        return None
    try:
        return max(1.0, min(120.0, float(header_val.strip())))
    except ValueError:
        return None


def fetch_json_with_retry(base_url: str, params: dict[str, str], attempts: int = 6) -> list[dict] | dict:
    """带 Retry-After、抖动指数退避与响应体诊断的 Open-Meteo JSON 拉取。"""
    req_params = dict(params)
    api_key = os.getenv("OPEN_METEO_API_KEY", "").strip()
    target_url = base_url
    if api_key and "open-meteo.com" in base_url:
        req_params["apikey"] = api_key
        if base_url.startswith("https://api.open-meteo.com/"):
            target_url = base_url.replace("https://api.open-meteo.com/", "https://customer-api.open-meteo.com/", 1)
    url = f"{target_url}?{urllib.parse.urlencode(req_params)}"
    last_err: Exception | None = None
    last_detail = ""
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA_OM})
            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_err = exc
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore").strip()[:220]
            except Exception:
                pass
            last_detail = f" ({body})" if body else ""
            if exc.code not in (429, 500, 502, 503, 504):
                break
            retry_after = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
            wait_s = retry_after if retry_after is not None else min(65.0, 8.0 * (2 ** i)) + random.uniform(1.0, 5.0)
            print(f"WARN HTTP {exc.code} from {target_url}{last_detail}; retry {i + 1}/{attempts} in {wait_s:.1f}s")
            if i < attempts - 1:
                time.sleep(wait_s)
        except Exception as exc:
            last_err = exc
            last_detail = ""
            wait_s = min(45.0, 6.0 * (i + 1)) + random.uniform(0.5, 3.0)
            print(f"WARN error from {target_url}: {exc}; retry {i + 1}/{attempts} in {wait_s:.1f}s")
            if i < attempts - 1:
                time.sleep(wait_s)
    raise RuntimeError(f"请求失败 {base_url}: {last_err}{last_detail}")


def _as_list(payload: list[dict] | dict) -> list[dict]:
    return payload if isinstance(payload, list) else [payload]


def _group_hourly_by_day(times: list[str], *series: list[float | None]) -> dict[str, list[tuple]]:
    """按 YYYY-MM-DD 分组逐小时序列。"""
    grouped: dict[str, list[tuple]] = {}
    for idx, ts in enumerate(times):
        day = ts[:10]
        row = tuple(s[idx] if idx < len(s) else None for s in series)
        grouped.setdefault(day, []).append(row)
    return grouped


def _max_consecutive_true(flags: list[bool]) -> int:
    best = cur = 0
    for f in flags:
        if f:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best


def summarize_ports(land_items: list[dict], marine_items: list[dict], days: int = 7) -> list[dict]:
    """汇总各港口未来 N 天发船天气指标。"""
    results: list[dict] = []
    for port, land, marine in zip(PORTS, land_items, marine_items):
        lh = land["hourly"]
        mh = marine["hourly"]
        land_by_day = _group_hourly_by_day(
            lh["time"],
            lh["precipitation"],
            lh["wind_gusts_10m"],
            lh["wind_speed_10m"],
            lh["relative_humidity_2m"],
            lh["weather_code"],
        )
        marine_by_day = _group_hourly_by_day(
            mh["time"],
            mh["wave_height"],
            mh["swell_wave_height"],
        )

        day_keys = sorted(land_by_day.keys())[:days]
        daily_rows = []
        for d in day_keys:
            l_rows = land_by_day[d]
            m_rows = marine_by_day.get(d, [])
            precips = [r[0] for r in l_rows if r[0] is not None]
            gusts = [r[1] for r in l_rows if r[1] is not None]
            winds = [r[2] for r in l_rows if r[2] is not None]
            rhs = [r[3] for r in l_rows if r[3] is not None]
            wmos = [r[4] for r in l_rows if r[4] is not None]
            waves = [r[0] for r in m_rows if r[0] is not None]
            swells = [r[1] for r in m_rows if r[1] is not None]

            rain_flags = [(r[0] or 0.0) >= RAIN_HOUR_MM for r in l_rows]
            rain_hours = sum(1 for x in rain_flags if x)
            humid_drizzle_hours = sum(
                1 for r in l_rows
                if HUMID_DRIZZLE_MIN_MM <= (r[0] or 0.0) < RAIN_HOUR_MM and (r[3] or 0.0) >= HUMID_DRIZZLE_RH
            )
            risk_hours = rain_hours + humid_drizzle_hours
            max_streak = _max_consecutive_true(rain_flags)
            rain_mm = sum(precips)
            max_gust = max(gusts) if gusts else 0.0
            max_wind = max(winds) if winds else 0.0
            max_wave = max(waves) if waves else 0.0
            max_swell = max(swells) if swells else 0.0
            avg_rh = sum(rhs) / len(rhs) if rhs else 0.0
            storm_hours = sum(1 for w in wmos if w in STORM_WMO_CODES)

            # 作业风险分档：高风险(🔴)、中风险/阵雨间断(🟡)、顺畅(🟢)
            wind_risk = max_wind >= HIGH_WIND_KMH or max_gust >= HIGH_GUST_KMH
            if rain_hours >= 5 or risk_hours >= 10 or rain_mm >= HEAVY_RAIN_DAY_MM or wind_risk or max_wave >= HIGH_WAVE_M:
                level = "🔴"
            elif rain_hours >= 2 or risk_hours >= 4 or rain_mm >= 2.0 or storm_hours > 0:
                level = "🟡"
            else:
                level = "🟢"

            daily_rows.append({
                "date": d,
                "rain_hours": rain_hours,
                "humid_drizzle_hours": humid_drizzle_hours,
                "risk_hours": risk_hours,
                "max_rain_streak_h": max_streak,
                "rain_mm": round(rain_mm, 1),
                "max_wind_kmh": round(max_wind, 1),
                "max_gust_kmh": round(max_gust, 1),
                "max_wave_m": round(max_wave, 2),
                "max_swell_m": round(max_swell, 2),
                "avg_rh": round(avg_rh, 0),
                "storm_hours": storm_hours,
                "level": level,
            })

        results.append({
            "key": port.key,
            "name": port.name,
            "region": port.region,
            "daily": daily_rows,
            "total_rain_hours": sum(r["rain_hours"] for r in daily_rows),
            "total_humid_drizzle_hours": sum(r["humid_drizzle_hours"] for r in daily_rows),
            "total_risk_hours": sum(r["risk_hours"] for r in daily_rows),
            "total_rain_mm": round(sum(r["rain_mm"] for r in daily_rows), 1),
            "red_days": [r["date"] for r in daily_rows if r["level"] == "🔴"],
            "yellow_days": [r["date"] for r in daily_rows if r["level"] == "🟡"],
            "peak_wind_kmh": max(r["max_wind_kmh"] for r in daily_rows),
            "peak_gust_kmh": max(r["max_gust_kmh"] for r in daily_rows),
            "peak_wave_m": max(r["max_wave_m"] for r in daily_rows),
            "total_storm_hours": sum(r["storm_hours"] for r in daily_rows),
        })
    return results


def summarize_corridors(land_items: list[dict], days: int = 10) -> list[dict]:
    """汇总内陆收割与集港走廊未来 N 天干湿窗口。"""
    results: list[dict] = []
    for node, land in zip(CORRIDORS, land_items):
        lh = land["hourly"]
        by_day = _group_hourly_by_day(
            lh["time"],
            lh["precipitation"],
            lh["temperature_2m"],
            lh["relative_humidity_2m"],
        )
        day_keys = sorted(by_day.keys())[:days]
        daily_rows = []
        for d in day_keys:
            rows = by_day[d]
            precips = [r[0] for r in rows if r[0] is not None]
            temps = [r[1] for r in rows if r[1] is not None]
            rhs = [r[2] for r in rows if r[2] is not None]
            rain_mm = sum(precips)
            rain_hours = sum(1 for r in rows if (r[0] or 0.0) >= RAIN_HOUR_MM)
            max_temp = max(temps) if temps else 0.0
            avg_rh = sum(rhs) / len(rhs) if rhs else 0.0

            if rain_mm >= 15.0:
                status = "🔴"  # 强雨停收/干线降速
            elif rain_mm >= 2.0:
                status = "🟡"  # 阵雨间歇
            else:
                status = "🟢"  # 干爽可收割/顺畅通行

            daily_rows.append({
                "date": d,
                "rain_mm": round(rain_mm, 1),
                "rain_hours": rain_hours,
                "max_temp_c": round(max_temp, 1),
                "avg_rh": round(avg_rh, 0),
                "status": status,
            })

        dry_flags = [r["rain_mm"] < 2.0 for r in daily_rows]
        wet_flags = [r["rain_mm"] >= 10.0 for r in daily_rows]
        results.append({
            "key": node.key,
            "name": node.name,
            "corridor": node.corridor,
            "daily": daily_rows,
            "dry_days": sum(1 for x in dry_flags if x),
            "max_dry_streak": _max_consecutive_true(dry_flags),
            "max_wet_streak": _max_consecutive_true(wet_flags),
            "total_rain_mm": round(sum(r["rain_mm"] for r in daily_rows), 1),
            "avg_rh": round(sum(r["avg_rh"] for r in daily_rows) / len(daily_rows), 0),
        })
    return results


def _fmt_md(date_str: str) -> str:
    return f"{int(date_str[5:7])}/{int(date_str[8:10])}"


def render_markdown(
    run_date: str,
    port_days: int,
    corr_days: int,
    ports_data: list[dict],
    corr_data: list[dict],
    corex_info: dict | None = None,
) -> str:
    """生成可直接拼入交付底稿的 Markdown 简报段落。"""
    p_dates = [r["date"] for r in ports_data[0]["daily"]]
    c_dates = [r["date"] for r in corr_data[0]["daily"]]

    lines: list[str] = []
    lines.append(f"## 巴西收割物流与核心港口发船天气简报（{run_date[:4]}-{run_date[4:6]}-{run_date[6:]} 生成，巴西时间）")
    lines.append("")
    lines.append("> 口径说明：显性降水停装按 `≥ 0.5 mm/h` 统计（2026 年 2–3 月 5 港 METAR 校准基准）；针对粮食泊位怕潮特点，另统计**高湿毛毛雨延误**（`0.1–0.4 mm/h 且 RH ≥ 90%`，记作 `+N湿`）。海况取近海锚地有效浪高，风力按 NPCP 规范盯持续风。图例：`🟢` 顺畅、`🟡` 阵雨/湿延误间断、`🔴` 明显受阻（显性雨停 ≥5h 或 含湿风险 ≥10h 或 ≥15mm 或 持续风 ≥40 km/h 或 阵风 ≥65 km/h 或 浪高 ≥2.0m）；`⚡` 强对流/雷暴时段。")
    lines.append("")

    # 1. 港口7天汇总 + 逐日矩阵
    lines.append(f"### 一、核心港口发船天气窗口（未来 {port_days} 天：{_fmt_md(p_dates[0])}–{_fmt_md(p_dates[-1])}）")
    lines.append("")
    lines.append("| 港口 | 所属片区 | 7天显性雨时 (+高湿延误) | 7天雨量 | 峰值持续风/阵风 | 峰值浪高 | 明显受阻日 (`🔴`) |")
    lines.append("|---|---|---:|---:|---:|---:|---|")
    for p in ports_data:
        reds = "、".join(_fmt_md(d) for d in p["red_days"]) if p["red_days"] else "无"
        hd = p["total_humid_drizzle_hours"]
        h_str = f"{p['total_rain_hours']}h (+{hd}h湿)" if hd > 0 else f"{p['total_rain_hours']}h"
        lines.append(
            f"| {p['name']} | {p['region']} | {h_str} | {p['total_rain_mm']} mm | "
            f"{p['peak_wind_kmh']:.0f} / {p['peak_gust_kmh']:.0f} km/h | {p['peak_wave_m']:.2f} m | {reds} |"
        )

    lines.append("")
    header = "| 港口 | " + " | ".join(_fmt_md(d) for d in p_dates) + " |"
    sep = "|---|" + "|".join("---" for _ in p_dates) + "|"
    lines.append("**逐日停装风险与雨时明细（格内格式：`状态 显性雨时+湿延误 / 雨量mm`）：**")
    lines.append("")
    lines.append(header)
    lines.append(sep)
    for p in ports_data:
        cells = []
        for r in p["daily"]:
            extra = ""
            if r["storm_hours"] > 0:
                extra += " ⚡"
            if r["max_wind_kmh"] >= HIGH_WIND_KMH or r["max_gust_kmh"] >= HIGH_GUST_KMH:
                extra += f" 风{int(round(r['max_wind_kmh']))}"
            if r["max_wave_m"] >= HIGH_WAVE_M:
                extra += f" 浪{r['max_wave_m']:.1f}m"
            h_part = f"{r['rain_hours']}h+{r['humid_drizzle_hours']}湿" if r["humid_drizzle_hours"] > 0 else f"{r['rain_hours']}h"
            cells.append(f"{r['level']} {h_part}/{r['rain_mm']:.0f}mm{extra}")
        lines.append(f"| {p['name']} | " + " | ".join(cells) + " |")

    # 2. 内陆物流走廊与收割窗口
    lines.append("")
    lines.append(f"### 二、内陆收割与集港干线窗口（未来 {corr_days} 天：{_fmt_md(c_dates[0])}–{_fmt_md(c_dates[-1])}）")
    lines.append("")
    lines.append("| 关键节点 | 物流走廊角色 | 10天累计雨量 | 干爽可作业天数 (<2mm) | 最长连续干窗 | 日均相对湿度 | 逐日节奏 (`🟢<2mm 🟡2-15mm 🔴≥15mm`) |")
    lines.append("|---|---|---:|---:|---:|---:|---|")
    for c in corr_data:
        strip = "".join(r["status"] for r in c["daily"])
        lines.append(
            f"| {c['name']} | {c['corridor']} | {c['total_rain_mm']} mm | {c['dry_days']}/{corr_days} 天 | "
            f"{c['max_dry_streak']} 天 | {int(c['avg_rh'])}% | {strip} |"
        )

    lines.append("")
    lines.append("**走廊强雨日明细（单日 ≥ 10 mm 节点，提示田间湿滑与未硬化路段/河港转运降速风险）：**")
    lines.append("")
    any_wet = False
    for c in corr_data:
        wet_days = [f"{_fmt_md(r['date'])}({r['rain_mm']:.0f}mm/{r['rain_hours']}h)" for r in c["daily"] if r["rain_mm"] >= 10.0]
        if wet_days:
            any_wet = True
            lines.append(f"- **{c['name']}**：" + "、".join(wet_days))
    if not any_wet:
        lines.append("- 未来 10 天各重点干线节点均无单日 ≥ 10 mm 强降水。")

    # 3. 自动提炼要点
    lines.append("")
    lines.append("### 三、发船与物流要点速览")
    lines.append("")
    sorted_ports = sorted(ports_data, key=lambda x: (x["total_rain_hours"], x["total_rain_mm"]), reverse=True)
    top_port = sorted_ports[0]
    quiet_port = sorted_ports[-1]
    lines.append(
        f"- **港口雨停分化**：未来 7 天雨停压力最大为 **{top_port['name']}**（预计有效降水停装 {top_port['total_rain_hours']} 小时 / {top_port['total_rain_mm']} mm，"
        f"明显受阻 {len(top_port['red_days'])} 天）；相对最顺畅为 **{quiet_port['name']}**（累计 {quiet_port['total_rain_hours']} 小时 / {quiet_port['total_rain_mm']} mm）。"
    )
    high_wave_ports = [
        p["name"]
        for p in ports_data
        if p["peak_wave_m"] >= HIGH_WAVE_M or p["peak_wind_kmh"] >= HIGH_WIND_KMH or p["peak_gust_kmh"] >= HIGH_GUST_KMH
    ]
    if high_wave_ports:
        lines.append(
            f"- **风浪提示**：{'、'.join(high_wave_ports)} 存在持续风 ≥ {int(HIGH_WIND_KMH)} km/h、阵风 ≥ {int(HIGH_GUST_KMH)} km/h "
            f"或浪高 ≥ {HIGH_WAVE_M} m 时段，需留意锚地等泊及引航影响。"
        )
    else:
        lines.append(
            f"- **风浪提示**：未来 7 天各主要港口峰值持续风均低于 {int(HIGH_WIND_KMH)} km/h、阵风低于 {int(HIGH_GUST_KMH)} km/h、"
            f"近海有效浪高均低于 {HIGH_WAVE_M} m，海况整体平稳，主要扰动仍来自降水关舱。"
        )

    br163 = [c for c in corr_data if "BR-163" in c["corridor"]]
    br163_wet = [f"{c['name']}({c['total_rain_mm']}mm)" for c in br163 if c["total_rain_mm"] >= 60.0]
    if br163_wet:
        lines.append(f"- **BR-163 走廊**：{'、'.join(br163_wet)} 未来 10 天累计降雨偏多，需关注公路集港与 Miritituba 河港驳船露天转运节奏。")
    else:
        lines.append("- **BR-163 走廊**：未来 10 天干湿交替为主，暂未见持续多日极端暴雨集中堵点。")

    if corex_info and "latest" in corex_info:
        rec = corex_info["latest"]
        berth_bits = "；".join(
            f"{b['berth']}({b['products']}): {b['chuva_hours']:.2f}h"
            for b in rec["berths"]
        )
        lines.append("")
        lines.append(f"### 四、巴拉那瓜 COREX 官方实况归档（已累计 {corex_info['total_days']} 天样本）")
        lines.append("")
        lines.append(
            f"- **最新实况窗口**：`{rec['window_start']}` 至 `{rec['window_end']}`（巴西时间）"
        )
        lines.append(f"- **泊位真实雨停 (`CHUVA`)**：{berth_bits}")
        lines.append(
            f"- **同期 Open-Meteo 对照**：总雨量 `{rec['om_rain_mm']} mm`，显性雨时 `≥0.5mm/h` 为 `{rec['om_h_ge_05']}h`，"
            f"高湿毛毛雨 `{rec['om_h_humid_drizzle']}h`（合计风险 `{rec['om_h_risk_total']}h`，均湿 `{rec['om_avg_rh']}%`）；"
            f"粮泊均停 `{rec['grain_avg_chuva_h']}h` / 最高 `{rec['grain_max_chuva_h']}h`。"
        )
    elif corex_info and "error" in corex_info:
        lines.append("")
        lines.append(f"### 四、巴拉那瓜 COREX 官方实况归档")
        lines.append("")
        lines.append(f"- 今日 COREX 日报拉取失败（不影响气象预报主体）：`{corex_info['error']}`")

    return "\n".join(lines) + "\n"


def run(run_date: str | None = None, port_days: int = 7, corr_days: int = 10) -> tuple[Path, Path, str]:
    """拉取最新数据、保存缓存 JSON 与 Markdown 简报，返回 (json_path, md_path, md_text)。"""
    today = (
        dt.datetime.now(zoneinfo.ZoneInfo("Asia/Shanghai")).date()
        if not run_date
        else dt.datetime.strptime(run_date, "%Y%m%d").date()
    )
    d_str = today.strftime("%Y%m%d")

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
    ports_summary = summarize_ports(land_payload[:n_ports], marine_payload, days=port_days)
    corr_summary = summarize_corridors(land_payload[n_ports:], days=corr_days)

    try:
        corex_info = archive_corex(RUNNER / "data")
    except Exception as exc:
        corex_info = {"error": str(exc)}

    work_dir = RUNNER / "work" / d_str
    out_dir = RUNNER / "out" / d_str
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    json_path = work_dir / f"br_logistics_{d_str}.json"
    json_path.write_text(
        json.dumps(
            {
                "date": d_str,
                "timezone": BR_TZ,
                "ports": ports_summary,
                "corridors": corr_summary,
                "appa_corex": corex_info,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    md_text = render_markdown(d_str, port_days, corr_days, ports_summary, corr_summary, corex_info=corex_info)
    md_path = out_dir / f"br_logistics_{d_str}.md"
    md_path.write_text(md_text, encoding="utf-8")
    return json_path, md_path, md_text


def main() -> None:
    ap = argparse.ArgumentParser(description="巴西收割期物流与港口发船天气简报")
    ap.add_argument("--date", default=None, help="YYYYMMDD（默认今天 Asia/Shanghai）")
    ap.add_argument("--port-days", type=int, default=7, help="港口预报天数（默认 7）")
    ap.add_argument("--corr-days", type=int, default=10, help="走廊预报天数（默认 10）")
    args = ap.parse_args()

    json_path, md_path, md_text = run(args.date, args.port_days, args.corr_days)
    print(f"SAVED_JSON: {json_path}")
    print(f"SAVED_MD: {md_path}")
    print("--- REPORT ---")
    print(md_text)


if __name__ == "__main__":
    main()
