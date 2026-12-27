"""GitHub Actions 每日无头归档、中文高清图渲染、回测与邮件日报任务。

每天自动完成：
1. 抓取巴拉那瓜 COREX 官方 PDF 日报（真实 CHUVA 雨停工时），合并写入 data/corex_rain_log.json；
2. 拉取 Open-Meteo 6 大港 7 天天气与 5 内陆走廊 10 天预报；
3. 抓取桑托斯 APS 与巴拉那瓜 COREX 实时粮船排队明细（失败不影响主体任务）；
4. 使用 Noto Sans CJK 云端直接渲染中文高清图 charts/br_port_congestion_YYYYMMDD.jpg；
5. 更新 data/YYYY-MM-DD.json（保留已有本地 combo 图表链接）与 data/dates.json；
6. 运行 backtest_engine.run_backtest 更新 data/backtest.json；
7. 如配置了 SMTP Secrets，自动发送含执行状态 + 关键指标 + 高清图附件的每日执行报告邮件。
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import smtplib
import statistics
import traceback
import urllib.request
import zoneinfo
from email.message import EmailMessage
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
from plot_port_congestion import build_chart, fetch_paranagua, fetch_santos
from plot_port_weather import build_weather_chart

SITE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = SITE_DIR / "data"
CHARTS_DIR = SITE_DIR / "charts"
DASHBOARD_URL = "https://songgaozzz.github.io/br-port-monitor/"


def _archive_corex_json() -> dict:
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
    return {"latest": rec, "total": len(ordered)}


def _load_latest_corex() -> dict | None:
    corex_path = DATA_DIR / "corex_rain_log.json"
    if not corex_path.exists():
        return None
    items = json.loads(corex_path.read_text(encoding="utf-8"))
    return items[-1] if isinstance(items, list) and items else None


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


def _lineup_from_raw(santos: dict, pgua: dict) -> dict:
    s_anchored = sorted(santos["anchored_grain"], key=lambda x: x["wait_d"] or 0.0, reverse=True)
    s_waits = [x["wait_d"] for x in s_anchored if x["wait_d"] is not None and x["wait_d"] <= 35.0]
    s_vessels = [
        {
            "ship": x["ship"],
            "cat": x["cat"],
            "cargo": x["cat"],
            "terminal": x["terminal"],
            "wt": x["wt"],
            "wait_d": round(x["wait_d"], 1) if x["wait_d"] is not None else None,
        }
        for x in s_anchored
    ]

    p_queue = pgua["sections"]["PROGRAMADOS"] + pgua["sections"]["LINE UP"] + pgua["sections"]["PRÉ-LINE UP"]
    p_queue_tagged = (
        [{"stage": "待靠 (PROGRAMADOS)", **x} for x in pgua["sections"]["PROGRAMADOS"]]
        + [{"stage": "主队列 (LINE UP)", **x} for x in pgua["sections"]["LINE UP"]]
        + [{"stage": "预排队 (PRÉ-LINE UP)", **x} for x in pgua["sections"]["PRÉ-LINE UP"]]
    )
    p_waits = [x["wait_now"] for x in p_queue if x["wait_now"] is not None]

    return {
        "paranagua": {
            "emissao": pgua["emissao"],
            "queue_count": len(p_queue),
            "queue_tons_10k": round(sum(x["tons"] for x in p_queue) / 10000.0, 2),
            "queue_median_wait_d": round(float(statistics.median(p_waits)), 1) if p_waits else None,
            "departed_72h_tons_10k": round(sum(x["tons"] for x in pgua["sections"]["DESPACHADOS"]) / 10000.0, 2),
            "queue_vessels": [
                {**x, "wait_now": round(x["wait_now"], 1) if x["wait_now"] is not None else None}
                for x in p_queue_tagged
            ],
            "berthed_vessels": [
                {**x, "actual_wait": round(x["actual_wait"], 1) if x["actual_wait"] is not None else None}
                for x in pgua["sections"]["ATRACADOS"]
            ],
            "announced_vessels": pgua["sections"]["ANUNCIADOS"],
        },
        "santos": {
            "anchored_count": len(santos["anchored_grain"]),
            "anchored_tons_10k": round(sum(x["wt"] for x in santos["anchored_grain"]) / 10000.0, 2),
            "median_wait_d": round(float(statistics.median(s_waits)), 1) if s_waits else None,
            "berthed_count": len(santos["berthed_grain"]),
            "sugar_count": len(santos["anchored_sugar"]),
            "anchored_vessels": s_vessels,
            "berthed_vessels": santos["berthed_grain"],
        },
    }


def _infer_smtp(username: str) -> tuple[str, int]:
    domain = username.split("@")[-1].lower() if "@" in username else ""
    mapping = {
        "qq.com": ("smtp.qq.com", 465),
        "foxmail.com": ("smtp.qq.com", 465),
        "163.com": ("smtp.163.com", 465),
        "126.com": ("smtp.126.com", 465),
        "gmail.com": ("smtp.gmail.com", 465),
        "feishu.cn": ("smtp.feishu.cn", 465),
        "outlook.com": ("smtp.office365.com", 587),
        "hotmail.com": ("smtp.office365.com", 587),
    }
    return mapping.get(domain, ("", 465))


def _find_latest_aps_combo() -> tuple[Path, str] | tuple[None, None]:
    matches = sorted(CHARTS_DIR.glob("br_aps_weather_combo_????????.jpg"), reverse=True)
    if not matches:
        return None, None
    p = matches[0]
    ds = p.stem.rsplit("_", 1)[-1]
    label = f"{ds[:4]}-{ds[4:6]}-{ds[6:]}" if len(ds) == 8 and ds.isdigit() else ds
    return p, label


def _fmt_md(d_str: str) -> str:
    return f"{int(d_str[5:7])}/{int(d_str[8:10])}"


def _signed(v: float | int, digits: int = 0) -> str:
    if digits > 0:
        return f"+{v:.{digits}f}" if v > 0 else f"{v:.{digits}f}"
    return f"+{int(v)}" if v > 0 else f"{int(v)}"


def _compute_forecast_changes(date_label: str, weather: dict | None, lineup: dict | None) -> dict:
    """对比上一期快照，计算共同目标日的港口/走廊预报变化及双港排船变化。"""
    prev_files = sorted([p for p in DATA_DIR.glob("????-??-??.json") if p.stem < date_label], reverse=True)
    if not prev_files:
        return {"has_prev": False}

    prev_path = prev_files[0]
    prev_date = prev_path.stem
    prev_snap = json.loads(prev_path.read_text(encoding="utf-8"))

    port_rows: list[dict] = []
    flip_count_ports = 0
    if weather and weather.get("ports") and (prev_snap.get("weather") or {}).get("ports"):
        prev_ports = {p["key"]: p for p in prev_snap["weather"]["ports"]}
        for cp in weather["ports"]:
            pp = prev_ports.get(cp["key"])
            if not pp:
                continue
            p_days = {d["date"]: d for d in pp.get("daily") or []}
            c_days = {d["date"]: d for d in cp.get("daily") or []}
            common = sorted(set(p_days.keys()) & set(c_days.keys()))
            if not common:
                continue
            p_rh = sum(p_days[d]["rain_hours"] for d in common)
            c_rh = sum(c_days[d]["rain_hours"] for d in common)
            p_risk = sum(p_days[d].get("risk_hours", p_days[d]["rain_hours"] + p_days[d].get("humid_drizzle_hours", 0)) for d in common)
            c_risk = sum(c_days[d].get("risk_hours", c_days[d]["rain_hours"] + c_days[d].get("humid_drizzle_hours", 0)) for d in common)
            p_mm = round(sum(p_days[d]["rain_mm"] for d in common), 1)
            c_mm = round(sum(c_days[d]["rain_mm"] for d in common), 1)
            flips = []
            for d in common:
                pl, cl = p_days[d]["level"], c_days[d]["level"]
                if pl != cl:
                    flips.append(
                        f"{_fmt_md(d)} {pl}→{cl} ({p_days[d]['rain_hours']}h/{p_days[d]['rain_mm']:.1f}→{c_days[d]['rain_hours']}h/{c_days[d]['rain_mm']:.1f}mm)"
                    )
            if flips or abs(c_rh - p_rh) >= 2 or abs(c_mm - p_mm) >= 3.0:
                flip_count_ports += 1
            port_rows.append({
                "name": cp["name"].split(" (")[0],
                "window": f"{_fmt_md(common[0])}–{_fmt_md(common[-1])}({len(common)}天)",
                "p_rh": p_rh, "c_rh": c_rh, "d_rh": c_rh - p_rh,
                "p_risk": p_risk, "c_risk": c_risk, "d_risk": c_risk - p_risk,
                "p_mm": p_mm, "c_mm": c_mm, "d_mm": round(c_mm - p_mm, 1),
                "flips": flips,
                "significant": bool(flips or abs(c_rh - p_rh) >= 2 or abs(c_mm - p_mm) >= 3.0),
            })

    corr_rows: list[dict] = []
    status_cn = {"🟢": "干", "🟡": "湿", "🔴": "雨", "干": "干", "湿": "湿", "雨": "雨"}
    if weather and weather.get("corridors") and (prev_snap.get("weather") or {}).get("corridors"):
        prev_corrs = {c["key"]: c for c in prev_snap["weather"]["corridors"]}
        for cc in weather["corridors"]:
            pc = prev_corrs.get(cc["key"])
            if not pc:
                continue
            p_days = {d["date"]: d for d in pc.get("daily") or []}
            c_days = {d["date"]: d for d in cc.get("daily") or []}
            common = sorted(set(p_days.keys()) & set(c_days.keys()))
            if not common:
                continue
            p_mm = round(sum(p_days[d]["rain_mm"] for d in common), 1)
            c_mm = round(sum(c_days[d]["rain_mm"] for d in common), 1)
            p_dry = sum(1 for d in common if status_cn.get(p_days[d].get("status", ""), "") == "干")
            c_dry = sum(1 for d in common if status_cn.get(c_days[d].get("status", ""), "") == "干")
            c_flips = []
            for d in common:
                ps = status_cn.get(p_days[d].get("status", ""), "")
                cs = status_cn.get(c_days[d].get("status", ""), "")
                if ps and cs and ps != cs:
                    c_flips.append(f"{_fmt_md(d)} {ps}→{cs}")
            corr_rows.append({
                "name": cc["name"].split(" (")[0],
                "window": f"{_fmt_md(common[0])}–{_fmt_md(common[-1])}({len(common)}天)",
                "p_mm": p_mm, "c_mm": c_mm, "d_mm": round(c_mm - p_mm, 1),
                "p_dry": p_dry, "c_dry": c_dry,
                "flips": c_flips,
            })

    # 排船拥堵对比（取最近一期有有效 lineup 的历史快照）
    lineup_diff: list[str] = []
    prev_lu_date = None
    prev_lu = None
    for pf in prev_files:
        ps = json.loads(pf.read_text(encoding="utf-8"))
        lu = ps.get("lineup") or {}
        if lu.get("paranagua") or lu.get("santos"):
            prev_lu_date = pf.stem
            prev_lu = lu
            break
    if lineup and prev_lu:
        ppg, cpg = prev_lu.get("paranagua") or {}, lineup.get("paranagua") or {}
        if ppg.get("queue_count") is not None and cpg.get("queue_count") is not None:
            lineup_diff.append(
                f"巴拉那瓜排队：{ppg['queue_count']}→{cpg['queue_count']} 艘（{ppg.get('queue_tons_10k', '-')}→{cpg.get('queue_tons_10k', '-')} 万t），"
                f"中位等泊 {ppg.get('queue_median_wait_d', '-')}→{cpg.get('queue_median_wait_d', '-')} 天"
            )
        pst, cst = prev_lu.get("santos") or {}, lineup.get("santos") or {}
        if pst.get("anchored_count") is not None and cst.get("anchored_count") is not None:
            lineup_diff.append(
                f"桑托斯锚泊：{pst['anchored_count']}→{cst['anchored_count']} 艘（{pst.get('anchored_tons_10k', '-')}→{cst.get('anchored_tons_10k', '-')} 万t），"
                f"中位等泊 {pst.get('median_wait_d', '-')}→{cst.get('median_wait_d', '-')} 天"
            )

    return {
        "has_prev": True,
        "prev_date": prev_date,
        "port_rows": port_rows,
        "changed_port_count": flip_count_ports,
        "corr_rows": corr_rows,
        "lineup_prev_date": prev_lu_date,
        "lineup_diff": lineup_diff,
    }


def _send_execution_email(
    *,
    date_label: str,
    run_time_cst: str,
    steps: list[tuple[str, bool, str]],
    lineup: dict | None,
    weather: dict | None,
    corex_latest: dict | None,
    backtest_path: Path | None,
    chart_paths: list[tuple[Path, str]],
) -> None:
    username = os.getenv("MAIL_USERNAME", "").strip()
    password = os.getenv("MAIL_PASSWORD", "").strip()
    if not username or not password:
        print("MAIL_SKIPPED: MAIL_USERNAME / MAIL_PASSWORD secrets not configured")
        return

    host = os.getenv("MAIL_SMTP_HOST", "").strip()
    port_raw = os.getenv("MAIL_SMTP_PORT", "").strip()
    inferred_host, inferred_port = _infer_smtp(username)
    host = host or inferred_host
    port = int(port_raw) if port_raw else inferred_port
    if not host:
        print("MAIL_SKIPPED: unable to infer SMTP host; please set MAIL_SMTP_HOST secret")
        return

    mail_to_raw = os.getenv("MAIL_TO", "").strip() or username
    recipients = [x.strip() for x in mail_to_raw.split(",") if x.strip()]
    run_url = os.getenv("GITHUB_RUN_URL", "").strip()

    all_ok = all(ok for _, ok, _ in steps)
    status_tag = "全部成功" if all_ok else "部分异常"
    changes = _compute_forecast_changes(date_label, weather, lineup)
    chg_tag = f"｜{changes['changed_port_count']}港显著变动" if changes.get("has_prev") and changes.get("changed_port_count") else ""
    subject = f"[巴西港口监测] {date_label} 自动执行报告（{status_tag}{chg_tag}）"

    # 组织关键业务与回测摘要
    lines_txt = [
        f"巴西港口天气与拥堵监测 · 每日自动执行报告",
        f"日期：{date_label} | 执行时间：{run_time_cst} | 总结：{status_tag}",
        "",
        "【执行步骤】",
    ]
    step_rows_html = []
    for name, ok, detail in steps:
        badge = "✅ 成功" if ok else "❌ 失败"
        lines_txt.append(f"- {name}: {badge} | {detail}")
        color = "#166534" if ok else "#991b1b"
        bg = "#dcfce7" if ok else "#fee2e2"
        step_rows_html.append(
            f"<tr><td style='padding:6px 10px;border-bottom:1px solid #e2e8f0'>{html.escape(name)}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #e2e8f0'><span style='background:{bg};color:{color};padding:2px 8px;border-radius:10px;font-size:12px;font-weight:700'>{badge}</span></td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #e2e8f0;color:#475569;font-size:12px'>{html.escape(detail)}</td></tr>"
        )

    highlights: list[str] = []
    if lineup:
        pg = lineup.get("paranagua") or {}
        st = lineup.get("santos") or {}
        highlights.append(f"巴拉那瓜排队：{pg.get('queue_count', '-')} 艘 / {pg.get('queue_tons_10k', '-')} 万吨，中位等泊 {pg.get('queue_median_wait_d', '-')} 天（近72h离泊 {pg.get('departed_72h_tons_10k', '-')} 万吨）")
        highlights.append(f"桑托斯锚泊：{st.get('anchored_count', '-')} 艘 / {st.get('anchored_tons_10k', '-')} 万吨，中位等泊 {st.get('median_wait_d', '-')} 天")
    if corex_latest:
        highlights.append(
            f"最新 COREX 实况（{corex_latest.get('window_start', '')[5:10]}–{corex_latest.get('window_end', '')[5:10]}）："
            f"粮泊均雨停 {corex_latest.get('grain_avg_chuva_h', '-')}h（最高 {corex_latest.get('grain_max_chuva_h', '-')}h）"
        )
    if weather and weather.get("ports"):
        wp = max(weather["ports"], key=lambda p: (p["total_rain_hours"], p["total_rain_mm"]))
        highlights.append(f"未来7天降雨最重：{wp['name'].split(' (')[0]}（{wp['total_rain_hours']}h / {wp['total_rain_mm']}mm）")
    if backtest_path and backtest_path.exists():
        bt = json.loads(backtest_path.read_text(encoding="utf-8"))
        cb = bt.get("corex_berth") or {}
        met = cb.get("metrics") or {}
        lt_d1 = (bt.get("lead_time") or {}).get("summary_by_lead", {}).get("D-1") or {}
        cm = bt.get("congestion_meta") or {}
        highlights.append(
            f"回测进度：COREX {cb.get('sample_count', 0)}/{cb.get('calibration_min_samples', 15)} 期"
            f"（风险口径 MAE {met.get('mae_risk_total_h', '-')}h，4档命中 {met.get('tier4_hit_risk', '-')}，±3h {met.get('within_3h_hit_risk', '-')}）"
        )
        if lt_d1:
            highlights.append(
                f"D-1 预报稳定性：雨时MAE {lt_d1.get('mae_rh', '-')}h，雨量MAE {lt_d1.get('mae_mm', '-')}mm，"
                f"漏警 {lt_d1.get('missed_alarm_count', 0)}/{lt_d1.get('actual_risk_count', 0)}"
            )
        highlights.append(f"拥堵时序积累：{cm.get('complete_days', 0)}/{cm.get('lag_min_days', 14)} 天")

    lines_txt.append("")
    if changes.get("has_prev"):
        lines_txt.append(f"【相比上期预报变化（{changes['prev_date']} → {date_label}，仅比共同目标日）】")
        for r in changes["port_rows"]:
            f_txt = "；".join(r["flips"]) if r["flips"] else "无等级翻转"
            lines_txt.append(
                f"- 港口 {r['name']} [{r['window']}]: 显性 {r['p_rh']}→{r['c_rh']}h ({_signed(r['d_rh'])}h), "
                f"含湿 {r['p_risk']}→{r['c_risk']}h ({_signed(r['d_risk'])}h), "
                f"雨量 {r['p_mm']}→{r['c_mm']}mm ({_signed(r['d_mm'], 1)}mm) | {f_txt}"
            )
        for r in changes["corr_rows"]:
            f_txt = "；".join(r["flips"]) if r["flips"] else "无状态翻转"
            lines_txt.append(
                f"- 走廊 {r['name']} [{r['window']}]: 雨量 {r['p_mm']}→{r['c_mm']}mm ({_signed(r['d_mm'], 1)}mm), "
                f"干窗 {r['p_dry']}→{r['c_dry']}天 | {f_txt}"
            )
        for ld in changes["lineup_diff"]:
            lines_txt.append(f"- 排船({changes['lineup_prev_date']}→{date_label}) {ld}")
    else:
        lines_txt.append("【相比上期预报变化】暂无上期快照可供对比。")

    # 构建 HTML 变化区块
    if changes.get("has_prev"):
        p_rows_html = []
        for r in changes["port_rows"]:
            d_rh_col = "#b91c1c" if r["d_rh"] >= 2 else ("#15803d" if r["d_rh"] <= -2 else "#475569")
            d_mm_col = "#b91c1c" if r["d_mm"] >= 3 else ("#15803d" if r["d_mm"] <= -3 else "#475569")
            flip_html = html.escape("；".join(r["flips"])) if r["flips"] else "<span style='color:#94a3b8'>无翻转</span>"
            row_bg = "#fff7ed" if r["significant"] else "#ffffff"
            p_rows_html.append(
                f"<tr style='background:{row_bg}'>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #e2e8f0;font-weight:700'>{html.escape(r['name'])}<br><span style='font-size:11px;font-weight:400;color:#64748b'>{html.escape(r['window'])}</span></td>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #e2e8f0;text-align:right;white-space:nowrap'>{r['p_rh']}→{r['c_rh']}h <strong style='color:{d_rh_col}'>({_signed(r['d_rh'])})</strong></td>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #e2e8f0;text-align:right;white-space:nowrap'>{r['p_mm']:.1f}→{r['c_mm']:.1f} <strong style='color:{d_mm_col}'>({_signed(r['d_mm'], 1)})</strong></td>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #e2e8f0;font-size:12px'>{flip_html}</td>"
                f"</tr>"
            )
        c_items_html = []
        for r in changes["corr_rows"]:
            fl = "；".join(r["flips"]) if r["flips"] else "无状态翻转"
            c_items_html.append(
                f"<li style='margin:2px 0'><strong>{html.escape(r['name'])}</strong>：雨量 {r['p_mm']:.1f}→{r['c_mm']:.1f}mm ({_signed(r['d_mm'], 1)})，干窗 {r['p_dry']}→{r['c_dry']}天 · <span style='color:#475569'>{html.escape(fl)}</span></li>"
            )
        lu_html = ""
        if changes["lineup_diff"]:
            lu_lis = "".join(f"<li style='margin:2px 0'>{html.escape(x)}</li>" for x in changes["lineup_diff"])
            lu_html = f"<div style='margin-top:8px;font-size:12.5px;color:#334155'><strong>排船拥堵变化（{html.escape(changes['lineup_prev_date'] or '')} → {html.escape(date_label)}）：</strong><ul style='margin:3px 0 0;padding-left:18px'>{lu_lis}</ul></div>"

        changes_html = f"""
        <h3 style="margin:0 0 8px;font-size:14px;color:#1e3a8a">二、相比上期预报变化（{html.escape(changes['prev_date'])} → {html.escape(date_label)}，仅比共同目标日）</h3>
        <table style="width:100%;border-collapse:collapse;font-size:12.5px;margin-bottom:8px">
          <thead><tr style="background:#f8fafc">
            <th style="text-align:left;padding:5px 8px;border-bottom:1px solid #e2e8f0">港口（共同窗口）</th>
            <th style="text-align:right;padding:5px 8px;border-bottom:1px solid #e2e8f0">显性雨时(Δ)</th>
            <th style="text-align:right;padding:5px 8px;border-bottom:1px solid #e2e8f0">雨量mm(Δ)</th>
            <th style="text-align:left;padding:5px 8px;border-bottom:1px solid #e2e8f0">逐日等级翻转</th>
          </tr></thead>
          <tbody>{''.join(p_rows_html)}</tbody>
        </table>
        <div style="font-size:12px;color:#475569;margin-bottom:16px">
          <strong>内陆走廊共同窗口变化：</strong>
          <ul style="margin:3px 0 0;padding-left:18px">{''.join(c_items_html)}</ul>
          {lu_html}
        </div>
        """
    else:
        changes_html = """
        <h3 style="margin:0 0 8px;font-size:14px;color:#1e3a8a">二、相比上期预报变化</h3>
        <div style="font-size:12.5px;color:#64748b;margin-bottom:16px">暂无上期快照可供对比，明日运行后将自动输出逐港/逐走廊预报变化。</div>
        """

    lines_txt.append("")
    lines_txt.append("【今日核心摘要】")
    for h in highlights:
        lines_txt.append(f"- {h}")
    lines_txt.append("")
    lines_txt.append(f"在线看板：{DASHBOARD_URL}")
    if run_url:
        lines_txt.append(f"运行日志：{run_url}")

    hl_html = "".join(f"<li style='margin:4px 0'>{html.escape(h)}</li>" for h in highlights)
    run_link_html = f" &nbsp;|&nbsp; <a href='{html.escape(run_url)}'>查看 Actions 日志</a>" if run_url else ""
    attach_note = ""
    valid_charts = [(p, desc) for p, desc in chart_paths if p and p.exists()]
    if valid_charts:
        items_li = "".join(f"<li>{html.escape(desc)}（<code>{html.escape(p.name)}</code>）</li>" for p, desc in valid_charts)
        attach_note = f"<div style='font-size:12px;color:#475569;margin-top:10px'><strong>附件图表：</strong><ul style='margin:4px 0 0;padding-left:18px'>{items_li}</ul></div>"

    html_body = f"""
    <div style="font-family:'Microsoft YaHei',Arial,sans-serif;max-width:740px;margin:0 auto;color:#0f172a;line-height:1.6">
      <div style="background:#0f172a;color:#fff;padding:14px 18px;border-radius:8px 8px 0 0">
        <div style="font-size:17px;font-weight:700">巴西港口天气与拥堵监测 · 每日执行报告</div>
        <div style="font-size:12px;color:#cbd5e1;margin-top:4px">{html.escape(date_label)} &nbsp;|&nbsp; {html.escape(run_time_cst)} &nbsp;|&nbsp; 状态：{html.escape(status_tag)}</div>
      </div>
      <div style="border:1px solid #e2e8f0;border-top:none;padding:16px 18px;border-radius:0 0 8px 8px;background:#fff">
        <h3 style="margin:0 0 8px;font-size:14px;color:#1e3a8a">一、执行步骤明细</h3>
        <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:16px">
          <thead><tr style="background:#f8fafc">
            <th style="text-align:left;padding:6px 10px;border-bottom:1px solid #e2e8f0">步骤</th>
            <th style="text-align:left;padding:6px 10px;border-bottom:1px solid #e2e8f0">状态</th>
            <th style="text-align:left;padding:6px 10px;border-bottom:1px solid #e2e8f0">详情</th>
          </tr></thead>
          <tbody>{''.join(step_rows_html)}</tbody>
        </table>
        {changes_html}
        <h3 style="margin:0 0 8px;font-size:14px;color:#1e3a8a">三、今日核心摘要</h3>
        <ul style="padding-left:18px;margin:0 0 16px;font-size:13px;color:#334155">{hl_html}</ul>
        <div style="font-size:13px;padding-top:10px;border-top:1px solid #e2e8f0">
          <a href="{DASHBOARD_URL}" style="color:#1d4ed8;font-weight:700">打开在线监测看板</a>{run_link_html}
        </div>
        {attach_note}
      </div>
    </div>
    """

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = username
    msg["To"] = ", ".join(recipients)
    msg.set_content("\n".join(lines_txt))
    msg.add_alternative(html_body, subtype="html")

    for c_path, _ in valid_charts:
        msg.add_attachment(
            c_path.read_bytes(),
            maintype="image",
            subtype="jpeg",
            filename=c_path.name,
        )

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30) as srv:
            srv.login(username, password)
            srv.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as srv:
            srv.starttls()
            srv.login(username, password)
            srv.send_message(msg)
    print(f"MAIL_SENT: {len(recipients)} recipient(s) via {host}:{port}")


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)

    now_cst = dt.datetime.now(zoneinfo.ZoneInfo("Asia/Shanghai"))
    now_br = dt.datetime.now(zoneinfo.ZoneInfo(BR_TZ)).replace(tzinfo=None)
    date_label = now_cst.strftime("%Y-%m-%d")
    run_date = now_cst.strftime("%Y%m%d")
    run_time_cst = now_cst.strftime("%Y-%m-%d %H:%M CST")

    steps: list[tuple[str, bool, str]] = []
    weather: dict | None = None
    lineup: dict | None = None
    corex_latest: dict | None = None
    email_charts: list[tuple[Path, str]] = []
    bt_path: Path | None = None
    fatal_exc: BaseException | None = None

    try:
        # 1. COREX PDF 归档
        try:
            res_corex = _archive_corex_json()
            corex_latest = res_corex["latest"]
            steps.append(("巴拉那瓜 COREX 日报归档", True, f"{corex_latest['report_key']}（累计 {res_corex['total']} 期，雨停 {corex_latest.get('grain_avg_chuva_h')}h）"))
        except Exception as exc:
            corex_latest = _load_latest_corex()
            print("WARN COREX PDF archive failed:", exc)
            steps.append(("巴拉那瓜 COREX 日报归档", False, str(exc)[:120]))

        # 2. Open-Meteo 天气（失败时不中断后续实时排船归档）
        out_json = DATA_DIR / f"{date_label}.json"
        existing_snap = json.loads(out_json.read_text(encoding="utf-8")) if out_json.exists() else {}
        try:
            weather = _fetch_weather_payload()
            steps.append(("Open-Meteo 港口/走廊天气", True, f"{len(weather['ports'])} 港口 × 7天，{len(weather['corridors'])} 走廊 × 10天"))
        except Exception as exc:
            weather = existing_snap.get("weather")
            fatal_exc = exc
            print("WARN Open-Meteo weather failed (continuing with lineup/archive):", exc)
            steps.append(("Open-Meteo 港口/走廊天气", False, str(exc)[:180]))

        # 3. 实时排船抓取（双港独立容错，空页/拦截绝不覆盖已有有效数据）
        santos_raw = None
        pgua_raw = None
        prev_lu = existing_snap.get("lineup") or {}
        lineup = {"paranagua": prev_lu.get("paranagua"), "santos": prev_lu.get("santos")} if prev_lu else None

        try:
            santos_raw = fetch_santos(now_br)
            s_part = _lineup_from_raw(santos_raw, {"emissao": "", "sections": {k: [] for k in ("ATRACADOS", "PROGRAMADOS", "LINE UP", "PRÉ-LINE UP", "ANUNCIADOS", "DESPACHADOS")}})["santos"]
            lineup = {"paranagua": (lineup or {}).get("paranagua"), "santos": s_part}
            steps.append(("桑托斯 APS 实时排船", True, f"锚泊 {s_part['anchored_count']} 艘 / {s_part['anchored_tons_10k']} 万t"))
        except Exception as exc:
            print("WARN Santos lineup fetch failed (keeping previous):", exc)
            steps.append(("桑托斯 APS 实时排船", False, f"沿用旧快照：{str(exc)[:100]}"))

        try:
            pgua_raw = fetch_paranagua(now_br)
            p_part = _lineup_from_raw({"anchored_grain": [], "berthed_grain": [], "anchored_sugar": []}, pgua_raw)["paranagua"]
            lineup = {"paranagua": p_part, "santos": (lineup or {}).get("santos")}
            steps.append(("巴拉那瓜 COREX 实时排船", True, f"排队 {p_part['queue_count']} 艘 / {p_part['queue_tons_10k']} 万t ({p_part['emissao']})"))
        except Exception as exc:
            print("WARN Paranaguá lineup fetch failed (keeping previous):", exc)
            steps.append(("巴拉那瓜 COREX 实时排船", False, f"沿用旧快照：{str(exc)[:140]}"))

        if lineup and not lineup.get("paranagua") and not lineup.get("santos"):
            lineup = None

        # 4. 云端生成中文高清图（拥堵图 + 独立港口降雨停装与内陆走廊预报图）
        charts_list = list(existing_snap.get("charts") or [])
        wx_name = f"br_port_weather_forecast_{run_date}.jpg"
        wx_dst = CHARTS_DIR / wx_name
        if weather:
            try:
                build_weather_chart(run_date, wx_data=weather, out_jpg=wx_dst)
                email_charts.append((wx_dst, f"港口7天降雨停装与内陆走廊10天预报图（{date_label}）"))
                charts_list = [c for c in charts_list if c.get("path") != f"charts/{wx_name}"]
                charts_list.insert(0, {"title": f"巴西港口7天降雨停装与内陆走廊10天预报（{date_label}）", "path": f"charts/{wx_name}"})
                steps.append(("港口降雨预报图渲染", True, f"{wx_name} ({wx_dst.stat().st_size // 1024} KB)"))
            except Exception as exc:
                print("WARN weather chart render failed:", exc)
                steps.append(("港口降雨预报图渲染", False, str(exc)[:120]))

        cong_name = f"br_port_congestion_{run_date}.jpg"
        cong_dst = CHARTS_DIR / cong_name
        if santos_raw and pgua_raw and weather:
            try:
                build_chart(
                    run_date,
                    wx_data=weather,
                    santos=santos_raw,
                    pgua=pgua_raw,
                    corex_latest=corex_latest,
                    out_jpg=cong_dst,
                )
                email_charts.insert(0, (cong_dst, f"核心粮港拥堵与发船天气现状图（{date_label}）"))
                title = f"巴西核心粮港拥堵与发船天气现状（{date_label}）"
                # 去重更新同名图条目，同时保留本地推上来的 APS 融合图
                charts_list = [c for c in charts_list if c.get("path") != f"charts/{cong_name}"]
                charts_list.insert(0, {"title": title, "path": f"charts/{cong_name}"})
                steps.append(("云端中文拥堵图渲染", True, f"{cong_name} ({cong_dst.stat().st_size // 1024} KB)"))
            except Exception as exc:
                print("WARN chart render failed:", exc)
                steps.append(("云端中文拥堵图渲染", False, str(exc)[:120]))
        else:
            missing = []
            if not santos_raw:
                missing.append("桑托斯")
            if not pgua_raw:
                missing.append("巴拉那瓜")
            steps.append(("云端中文拥堵图渲染", False, f"缺少 {'/'.join(missing)} 有效排船数据，保留现有图表"))

        aps_path, aps_date = _find_latest_aps_combo()
        if aps_path is not None:
            email_charts.append((aps_path, f"全港排船水位×7天降雨融合图（APS 周报 PDF 日期：{aps_date}）"))

        # 5. 保存快照与 dates.json
        payload = {
            "date": run_date,
            "date_label": date_label,
            "generated_at": run_time_cst,
            "weather": weather,
            "lineup": lineup,
            "charts": charts_list,
        }
        out_json.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print("SNAPSHOT_SAVED:", out_json)

        all_dates = sorted([p.stem for p in DATA_DIR.glob("????-??-??.json")], reverse=True)
        (DATA_DIR / "dates.json").write_text(
            json.dumps({"dates": all_dates, "updated_at": run_time_cst}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        # 6. 自动回测引擎（如 Open-Meteo 云端偶发 429，保留现有 backtest.json 并写入邮件告警）
        try:
            bt_path = run_backtest(SITE_DIR)
            bt = json.loads(bt_path.read_text(encoding="utf-8"))
            steps.append((
                "自动回测引擎",
                True,
                f"METAR {len(bt['metar_60d']['ports'])}港 / COREX {bt['corex_berth']['sample_count']}期 / 核验 {bt['lead_time']['total_evals']}条",
            ))
        except Exception as exc:
            prev_bt = DATA_DIR / "backtest.json"
            bt_path = prev_bt if prev_bt.exists() else None
            print("WARN backtest failed (keeping previous backtest.json):", exc)
            steps.append(("自动回测引擎", False, f"沿用旧回测结果：{str(exc)[:110]}"))
    except BaseException as exc:
        fatal_exc = exc
        traceback.print_exc()
    finally:
        # 7. 发送每日执行报告邮件（无论成功或异常均尝试通知）
        try:
            _send_execution_email(
                date_label=date_label,
                run_time_cst=run_time_cst,
                steps=steps,
                lineup=lineup,
                weather=weather,
                corex_latest=corex_latest,
                backtest_path=bt_path,
                chart_paths=email_charts,
            )
        except Exception as mail_exc:
            print("WARN email notification failed:", mail_exc)

    if fatal_exc is not None:
        raise fatal_exc


if __name__ == "__main__":
    main()
