"""巴西 6 大核心粮港 7 天降雨停装 + 5 大内陆走廊 10 天干湿窗口高清中文图（云端/本地通用版）。"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image

from fonts_config import mpl_font


def build_weather_chart(
    run_date: str,
    *,
    wx_data: dict,
    out_jpg: Path,
) -> Path:
    """绘制巴西核心粮港未来 7 天降雨停装预报 & 内陆走廊 10 天干湿窗口高清 JPG。"""
    fp = mpl_font(bold=False)
    fp_bold = mpl_font(bold=True)

    ports = wx_data.get("ports") or []
    corridors = wx_data.get("corridors") or []
    if not ports:
        raise ValueError("weather.ports is empty")

    fig = plt.figure(figsize=(16.5, 10.6), dpi=200, facecolor="#f8fafc")
    gs = fig.add_gridspec(2, 2, height_ratios=[1.26, 0.94], width_ratios=[1.48, 0.92],
                          left=0.145, right=0.97, top=0.835, bottom=0.095, wspace=0.22, hspace=0.36)

    date_fmt = f"{run_date[:4]}-{run_date[4:6]}-{run_date[6:]}"
    fig.text(0.03, 0.950, f"巴西核心港口降雨停装与内陆走廊天气预报（{date_fmt}）", fontproperties=fp_bold, fontsize=20, color="#0f172a")
    fig.text(
        0.03, 0.916,
        "数据源：Open-Meteo 逐小时天气与近海海况预报（巴西时间 BRT）  |  显性雨停 ≥0.5mm/h；+N湿 为 0.1–0.4mm/h 且 RH≥90%；* 含雷暴",
        fontproperties=fp, fontsize=10.8, color="#475569",
    )

    # ---------------- Panel A: 6 港 × 7 天停装风险矩阵 ----------------
    ax1 = fig.add_subplot(gs[0, 0])
    ax1.set_facecolor("white")
    dates_wx = [d["date"] for d in ports[0]["daily"]]
    n_rows, n_cols = len(ports), len(dates_wx)
    color_map = {"🟢": "#dcfce7", "🟡": "#fef3c7", "🔴": "#fee2e2"}
    text_color_map = {"🟢": "#166534", "🟡": "#92400e", "🔴": "#991b1b"}

    for r_idx, p in enumerate(ports):
        y_draw = n_rows - 1 - r_idx
        for c_idx, day in enumerate(p["daily"]):
            lvl = day["level"]
            rect = mpatches.Rectangle((c_idx, y_draw), 1, 1, facecolor=color_map.get(lvl, "#f1f5f9"), edgecolor="white", linewidth=2.2)
            ax1.add_patch(rect)
            rh, hd, mm = day["rain_hours"], day["humid_drizzle_hours"], day["rain_mm"]
            if rh == 0 and hd == 0:
                lbl = "顺畅" if lvl == "🟢" else f"{mm:.1f}mm"
            elif mm >= 10:
                lbl = f"{rh}h\n{mm:.0f}mm"
            elif hd > 0:
                lbl = f"{rh}+{hd}湿\n{mm:.1f}mm"
            else:
                lbl = f"{rh}h\n{mm:.1f}mm"
            if day.get("storm_hours", 0) > 0 and lvl == "🔴":
                lbl += "*"
            ax1.text(c_idx + 0.5, y_draw + 0.5, lbl, ha="center", va="center",
                     fontproperties=fp_bold, fontsize=8.1, color=text_color_map.get(lvl, "#1e293b"), linespacing=1.18)

        # 右侧 7 天汇总列
        hd_tot = p.get("total_humid_drizzle_hours", 0)
        tot_lbl = f"{p['total_rain_hours']}h" + (f"+{hd_tot}湿" if hd_tot > 0 else "")
        sub_lbl = f"阵风{p.get('peak_gust_kmh', 0):.0f} | 浪{p.get('peak_wave_m', 0):.1f}m"
        ax1.text(n_cols + 0.16, y_draw + 0.62, f"{tot_lbl} ({p['total_rain_mm']:.0f}mm)",
                 va="center", ha="left", fontproperties=fp_bold, fontsize=8.6, color="#0f172a")
        ax1.text(n_cols + 0.16, y_draw + 0.30, sub_lbl,
                 va="center", ha="left", fontproperties=fp, fontsize=7.6, color="#64748b")

    ax1.set_xlim(0, n_cols + 2.75)
    ax1.set_ylim(0, n_rows)
    ax1.set_xticks(np.arange(n_cols) + 0.5)
    ax1.set_xticklabels([f"{int(d[5:7])}/{int(d[8:10])}" for d in dates_wx], fontproperties=fp_bold, fontsize=9.4, color="#1e293b")
    ax1.set_yticks(np.arange(n_rows) + 0.5)
    short_names = [f"{p['name'].split(' (')[0]} ({p['region'][:2]})" for p in reversed(ports)]
    ax1.set_yticklabels(short_names, fontproperties=fp_bold, fontsize=9.6, color="#1e293b")
    ax1.text(n_cols + 0.16, n_rows + 0.10, "7天累计 / 风浪峰值", fontproperties=fp_bold, fontsize=8.3, color="#475569")
    ax1.set_title("一、6 大核心粮港未来 7 天停装风险矩阵（绿顺畅 / 黄阵雨 / 红受阻）", fontproperties=fp_bold, fontsize=12.0, color="#0f172a", loc="left", pad=18)
    for sp in ("top", "right", "bottom", "left"):
        ax1.spines[sp].set_visible(False)
    ax1.tick_params(length=0)

    # ---------------- Panel B: 7 天累计降雨量 & 风险小时 ----------------
    ax2 = fig.add_subplot(gs[0, 1])
    ax2.set_facecolor("white")
    y_pos = np.arange(n_rows)
    p_rev = list(reversed(ports))
    rain_h = np.array([p["total_rain_hours"] for p in p_rev])
    hum_h = np.array([p.get("total_humid_drizzle_hours", 0) for p in p_rev])
    rain_mm = [p["total_rain_mm"] for p in p_rev]

    ax2.barh(y_pos, rain_h, height=0.52, color="#dc2626", alpha=0.88, edgecolor="white", label="显性雨停 ≥0.5mm/h")
    ax2.barh(y_pos, hum_h, left=rain_h, height=0.52, color="#f59e0b", alpha=0.78, edgecolor="white", label="高湿毛毛雨 (+N湿)")
    max_tot = max(float((rain_h + hum_h).max()), 10.0)
    for idx, (rh, hh, mm, p) in enumerate(zip(rain_h, hum_h, rain_mm, p_rev)):
        reds = len(p.get("red_days") or [])
        yels = len(p.get("yellow_days") or [])
        tag = f" {rh+hh:.0f}h | {mm:.0f}mm"
        if reds > 0:
            tag += f" (红{reds}天)"
        elif yels > 0:
            tag += f" (黄{yels}天)"
        ax2.text(rh + hh + max_tot * 0.02, idx, tag, va="center", ha="left",
                 fontproperties=fp_bold, fontsize=8.3, color="#1e293b")

    ax2.set_yticks(y_pos)
    ax2.set_yticklabels([p["name"].split(" (")[0] for p in p_rev], fontproperties=fp_bold, fontsize=9.2, color="#1e293b")
    ax2.set_xlim(0, max_tot * 1.56)
    ax2.set_xlabel("未来 7 天累计风险小时数（h）", fontproperties=fp, fontsize=9.5, color="#334155")
    ax2.set_title("二、未来 7 天停装压力对比（含高湿延误）", fontproperties=fp_bold, fontsize=12.0, color="#0f172a", loc="left", pad=18)
    ax2.grid(axis="x", linestyle="--", alpha=0.45, color="#cbd5e1")
    ax2.set_axisbelow(True)
    for sp in ("top", "right"):
        ax2.spines[sp].set_visible(False)
    ax2.legend(loc="lower right", frameon=True, facecolor="white", edgecolor="#e2e8f0", prop=fp, fontsize=8.2)

    # ---------------- Panel C: 内陆收割与 BR-163 走廊 10 天干湿窗口 ----------------
    ax3 = fig.add_subplot(gs[1, :])
    ax3.set_facecolor("white")
    if corridors:
        c_dates = [d["date"] for d in corridors[0]["daily"]]
        nc_rows, nc_cols = len(corridors), len(c_dates)
        st_map = {
            "🟢": ("干", "#dcfce7", "#166534"),
            "干": ("干", "#dcfce7", "#166534"),
            "🟡": ("湿", "#fef3c7", "#92400e"),
            "湿": ("湿", "#fef3c7", "#92400e"),
            "🔴": ("雨", "#fee2e2", "#991b1b"),
            "雨": ("雨", "#fee2e2", "#991b1b"),
        }

        for r_idx, c in enumerate(corridors):
            y_draw = nc_rows - 1 - r_idx
            for c_idx, day in enumerate(c["daily"]):
                raw_st = day.get("status", "干")
                st_txt, bg_col, fg_col = st_map.get(raw_st, ("干", "#f1f5f9", "#1e293b"))
                rect = mpatches.Rectangle((c_idx, y_draw), 1, 1, facecolor=bg_col, edgecolor="white", linewidth=2.2)
                ax3.add_patch(rect)
                mm = day.get("rain_mm", 0.0)
                txt = f"{st_txt}\n{mm:.1f}mm" if mm >= 0.5 else f"{st_txt}\n{mm:.0f}mm"
                ax3.text(c_idx + 0.5, y_draw + 0.5, txt, ha="center", va="center",
                         fontproperties=fp_bold, fontsize=8.4, color=fg_col, linespacing=1.2)

            summary_r = (
                f"累计 {c['total_rain_mm']:.1f}mm  |  干窗 {c['dry_days']}/{len(c['daily'])}天"
                f"（最长连干 {c['max_dry_streak']}天）  |  均湿 {c['avg_rh']:.0f}%"
            )
            ax3.text(nc_cols + 0.18, y_draw + 0.5, summary_r, va="center", ha="left",
                     fontproperties=fp_bold, fontsize=8.7, color="#1e293b")

        ax3.set_xlim(0, nc_cols + 4.35)
        ax3.set_ylim(0, nc_rows)
        ax3.set_xticks(np.arange(nc_cols) + 0.5)
        ax3.set_xticklabels([f"{int(d[5:7])}/{int(d[8:10])}" for d in c_dates], fontproperties=fp_bold, fontsize=9.3, color="#1e293b")
        ax3.set_yticks(np.arange(nc_rows) + 0.5)
        corr_labels = [f"{c['name'].split(' (')[0]}\n{c['corridor'].split('（')[0]}" for c in reversed(corridors)]
        ax3.set_yticklabels(corr_labels, fontproperties=fp_bold, fontsize=8.9, color="#1e293b")
        ax3.text(nc_cols + 0.18, nc_rows + 0.10, "10 天干湿汇总", fontproperties=fp_bold, fontsize=8.3, color="#475569")
        ax3.set_title("三、内陆收割与 BR-163 集疏运走廊未来 10 天干湿作业窗口（绿干 / 黄湿 / 红雨）", fontproperties=fp_bold, fontsize=12.0, color="#0f172a", loc="left", pad=16)
        for sp in ("top", "right", "bottom", "left"):
            ax3.spines[sp].set_visible(False)
        ax3.tick_params(length=0)

    # 底部自动摘要
    worst = max(ports, key=lambda p: (p["total_rain_hours"], p["total_rain_mm"]))
    driest = min(ports, key=lambda p: (p["total_rain_hours"], p["total_rain_mm"]))
    pgua = next((p for p in ports if p["key"] == "paranagua"), None)
    pgua_reds = "、".join(f"{int(d[5:7])}/{int(d[8:10])}" for d in pgua["red_days"]) if (pgua and pgua.get("red_days")) else "无"
    summary = (
        f"天气要点：未来 7 天降雨压力最大为【{worst['name'].split(' (')[0]}】（显性 {worst['total_rain_hours']}h / +{worst.get('total_humid_drizzle_hours',0)}湿 / {worst['total_rain_mm']:.0f}mm）；"
        f"窗口最顺畅为【{driest['name'].split(' (')[0]}】（{driest['total_rain_hours']}h / {driest['total_rain_mm']:.0f}mm）；巴拉那瓜红灯受阻日：{pgua_reds}。"
    )
    fig.text(
        0.03, 0.022, summary, fontproperties=fp_bold, fontsize=9.3, color="#0f172a",
        bbox=dict(boxstyle="round,pad=0.42", facecolor="#e0f2fe", edgecolor="#7dd3fc", linewidth=1.0),
    )

    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    tmp_png = out_jpg.with_suffix(".tmp.png")
    fig.savefig(tmp_png, dpi=200)
    plt.close(fig)
    Image.open(tmp_png).convert("RGB").save(out_jpg, quality=88)
    tmp_png.unlink(missing_ok=True)
    print(f"WEATHER_CHART_SAVED: {out_jpg} ({out_jpg.stat().st_size} bytes)")
    return out_jpg


if __name__ == "__main__":
    site_dir = Path(__file__).resolve().parent.parent
    dates = sorted((site_dir / "data").glob("????-??-??.json"), reverse=True)
    if dates:
        snap = json.loads(dates[0].read_text(encoding="utf-8"))
        d = snap["date"]
        build_weather_chart(d, wx_data=snap["weather"], out_jpg=site_dir / "charts" / f"br_port_weather_forecast_{d}.jpg")
