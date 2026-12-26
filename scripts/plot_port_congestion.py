"""巴西核心粮港拥堵与发船天气现状图（云端/本地通用版）。

使用公开数据源：桑托斯 APS 锚地/在泊 + 巴拉那瓜 COREX 排船 + Open-Meteo 7天停装窗口。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import urllib.request
import zoneinfo
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image

from fonts_config import mpl_font

HDRS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}
SANTOS_FUNDEADOS_URL = "https://www.portodesantos.com.br/informacoes-operacionais/operacoes-portuarias/navegacao-e-movimento-de-navios/navios-fundeados/"
SANTOS_ATRACADOS_URL = "https://www.portodesantos.com.br/informacoes-operacionais/operacoes-portuarias/navegacao-e-movimento-de-navios/atracados-porto-terminais/"
PARANAGUA_COREX_URL = "http://www.appaweb.appa.pr.gov.br/appaweb/pesquisa.aspx?WCI=relEmitirLineUpCorex&Criterio=PageSize%3D50&sqlFLG_STATUS=0"

CARGO_CATS = ["玉米", "大豆", "豆粕", "小麦/高粱"]
CARGO_COLORS = {
    "玉米": "#f59e0b",
    "大豆": "#16a34a",
    "豆粕": "#2563eb",
    "小麦/高粱": "#8b5cf6",
}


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


def fetch_santos(now_br: dt.datetime) -> dict:
    sf_html = urllib.request.urlopen(urllib.request.Request(SANTOS_FUNDEADOS_URL, headers=HDRS), timeout=25).read().decode("utf-8", errors="ignore")
    sf_tables = _parse_tables(sf_html)
    if not sf_tables or len(sf_tables[0]) < 2:
        raise RuntimeError(f"Santos fundeados empty/blocked (tables={len(sf_tables)}, len={len(sf_html)})")
    sf_rows = sf_tables[0][1:]

    anchored_grain, anchored_sugar, outliers = [], [], []
    for r in sf_rows:
        if len(r) < 13:
            continue
        op, cargo = r[7].upper(), r[8].upper()
        wt = _parse_br_num(r[9])
        arr = _parse_dt(r[4])
        wait_d = (now_br - arr).total_seconds() / 86400.0 if arr else None
        if "ACUCAR" in cargo and op == "EMB":
            anchored_sugar.append({"ship": r[0], "wt": wt, "wait_d": wait_d})
            continue
        cat = _classify_grain(cargo)
        if cat and op == "EMB":
            item = {"ship": r[0], "cat": cat, "wt": wt, "wait_d": wait_d, "terminal": r[12]}
            anchored_grain.append(item)
            if wait_d is not None and wait_d > 35:
                outliers.append(item)

    sa_html = urllib.request.urlopen(urllib.request.Request(SANTOS_ATRACADOS_URL, headers=HDRS), timeout=25).read().decode("utf-8", errors="ignore")
    sa_rows = _parse_tables(sa_html)[0][1:]
    berthed_grain = []
    for r in sa_rows:
        if len(r) < 9:
            continue
        cat = _classify_grain(r[6])
        emb = _parse_br_num(r[8])
        if cat and emb > 0:
            berthed_grain.append({"ship": r[1], "cat": cat, "wt": emb, "berth": r[0]})

    if len(anchored_grain) + len(berthed_grain) == 0:
        raise RuntimeError(f"Santos parsed 0 grain vessels (anchored_rows={len(sf_rows)}, berthed_rows={len(sa_rows)})")

    return {
        "total_anchored": len(sf_rows),
        "anchored_grain": anchored_grain,
        "anchored_sugar": anchored_sugar,
        "berthed_grain": berthed_grain,
        "outliers": outliers,
    }


def fetch_paranagua(now_br: dt.datetime) -> dict:
    html = urllib.request.urlopen(urllib.request.Request(PARANAGUA_COREX_URL, headers=HDRS), timeout=25).read().decode("utf-8", errors="ignore")
    tbs = _parse_tables(html)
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
            dep_dt = _parse_dt(r[h_idx["DESATRACAÇÃO"]]) if "DESATRACAÇÃO" in h_idx else None
            wait_now = (now_br - arr).total_seconds() / 86400.0 if arr else None
            actual_wait = (berth_dt - arr).total_seconds() / 86400.0 if (arr and berth_dt) else None
            port_stay = (dep_dt - arr).total_seconds() / 86400.0 if (arr and dep_dt) else None
            sections[key].append({
                "ship": r[h_idx["EMBARCAÇÃO"]],
                "berth": r[h_idx["BERÇO"]],
                "cat": cat,
                "tons": tons,
                "wait_now": wait_now,
                "actual_wait": actual_wait,
                "port_stay": port_stay,
            })

    total_active = sum(len(sections[k]) for k in ("ATRACADOS", "PROGRAMADOS", "LINE UP", "PRÉ-LINE UP"))
    if not emit_txt or total_active == 0:
        snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))[:160].strip()
        raise RuntimeError(
            f"Paranaguá COREX lineup empty/blocked (tables={len(tbs)}, html_len={len(html)}, active={total_active}, snippet={snippet!r})"
        )

    return {"emissao": emit_txt, "sections": sections}


def _agg_by_cat(items: list[dict], wt_key: str) -> dict[str, float]:
    d = {c: 0.0 for c in CARGO_CATS}
    for it in items:
        d[it["cat"]] += it[wt_key] / 10000.0
    return d


def _chuva_desc(val: float | None) -> str:
    if val is None:
        return "待更新"
    if val < 1.0:
        return "装船作业顺畅"
    if val < 5.0:
        return "轻微雨停影响"
    if val < 10.0:
        return "明显雨停受阻"
    return "重度雨停"


def build_chart(
    run_date: str,
    *,
    wx_data: dict,
    santos: dict,
    pgua: dict,
    corex_latest: dict | None,
    out_jpg: Path,
) -> Path:
    """绘制巴西核心粮港拥堵与发船天气现状高清 JPG（可直接用于网页与邮件附件）。"""
    fp = mpl_font(bold=False)
    fp_bold = mpl_font(bold=True)

    pgua_anchored = pgua["sections"]["PROGRAMADOS"] + pgua["sections"]["LINE UP"] + pgua["sections"]["PRÉ-LINE UP"]
    pgua_berthed = pgua["sections"]["ATRACADOS"]
    pgua_announced = pgua["sections"]["ANUNCIADOS"]
    pgua_departed = pgua["sections"]["DESPACHADOS"]

    fig = plt.figure(figsize=(16.5, 11.4), dpi=200, facecolor="#f8fafc")
    gs = fig.add_gridspec(2, 2, left=0.125, right=0.975, top=0.875, bottom=0.128, wspace=0.34, hspace=0.36)

    date_fmt = f"{run_date[:4]}-{run_date[4:6]}-{run_date[6:]}"
    fig.text(0.03, 0.955, f"巴西核心粮港拥堵与发船天气现状（{date_fmt}）", fontproperties=fp_bold, fontsize=20, color="#0f172a")
    fig.text(
        0.03, 0.922,
        f"实况排船（桑托斯 APS 锚地/在泊 × 巴拉那瓜 COREX 粮食走廊 {pgua['emissao']}）  |  未来 7 天天气停装压力（Open-Meteo）",
        fontproperties=fp, fontsize=11, color="#475569",
    )

    # Panel A: 粮食队列规模
    ax1 = fig.add_subplot(gs[0, 0])
    ax1.set_facecolor("white")
    bar_specs = [
        ("巴拉那瓜 · 预报待抵", pgua_announced, "tons"),
        ("巴拉那瓜 · 锚地等泊", pgua_anchored, "tons"),
        ("巴拉那瓜 · 在泊装船", pgua_berthed, "tons"),
        ("桑托斯 · 锚地等泊*", santos["anchored_grain"], "wt"),
        ("桑托斯 · 在泊装船", santos["berthed_grain"], "wt"),
    ]
    y_pos = np.arange(len(bar_specs))
    lefts = np.zeros(len(bar_specs))
    for cat in CARGO_CATS:
        vals = np.array([_agg_by_cat(items, wk)[cat] for _, items, wk in bar_specs])
        ax1.barh(y_pos, vals, left=lefts, height=0.56, color=CARGO_COLORS[cat], edgecolor="white", linewidth=0.8, label=cat)
        for idx, v in enumerate(vals):
            if v >= 9.0:
                ax1.text(lefts[idx] + v / 2.0, y_pos[idx], f"{v:.0f}", ha="center", va="center",
                         fontproperties=fp_bold, fontsize=8.5, color="white")
        lefts += vals

    for idx, (_, items, _) in enumerate(bar_specs):
        ax1.text(lefts[idx] + 2.2, y_pos[idx], f"{lefts[idx]:.1f}万t（{len(items)}艘）",
                 va="center", ha="left", fontproperties=fp_bold, fontsize=9, color="#1e293b")

    ax1.set_yticks(y_pos)
    ax1.set_yticklabels([b[0] for b in bar_specs], fontproperties=fp_bold, fontsize=9.5, color="#1e293b")
    ax1.set_xlim(0, max(float(lefts.max()), 10.0) * 1.32)
    ax1.set_xlabel("待装 / 在泊粮食吨位（万吨）", fontproperties=fp, fontsize=9.5, color="#334155")
    ax1.set_title("一、桑托斯 vs 巴拉那瓜粮食队列规模（按货种）", fontproperties=fp_bold, fontsize=12, color="#0f172a", loc="left", pad=10)
    ax1.grid(axis="x", linestyle="--", alpha=0.45, color="#cbd5e1")
    ax1.set_axisbelow(True)
    for sp in ("top", "right"):
        ax1.spines[sp].set_visible(False)
    ax1.legend(loc="lower right", frameon=True, facecolor="white", edgecolor="#e2e8f0", prop=fp, fontsize=8.5, ncol=2)
    sugar_tons = sum(x["wt"] for x in santos["anchored_sugar"]) / 10000.0
    ax1.text(0.0, -0.19, f"*注：仅统计出口粮油（玉米/大豆/豆粕/小麦高粱）；桑托斯锚地另有糖类 {len(santos['anchored_sugar'])} 艘（{sugar_tons:.1f} 万吨）未混入。",
             transform=ax1.transAxes, fontproperties=fp, fontsize=8, color="#64748b")

    # Panel B: 等待天数分布
    ax2 = fig.add_subplot(gs[0, 1])
    ax2.set_facecolor("white")
    s_waits_clean = sorted([x["wait_d"] for x in santos["anchored_grain"] if x["wait_d"] is not None and x["wait_d"] <= 35.0])
    p_waits = sorted([x["wait_now"] for x in pgua_anchored if x["wait_now"] is not None])
    p_berthed_waits = sorted([x["actual_wait"] for x in pgua_berthed if x["actual_wait"] is not None])

    groups = [
        ("桑托斯 · 锚地等泊*", s_waits_clean, "#2563eb"),
        ("巴拉那瓜 · 锚地等泊", p_waits, "#ea580c"),
        ("巴拉那瓜 · 在泊船已等", p_berthed_waits, "#0f766e"),
    ]
    rng = np.random.default_rng(42)
    for idx, (_, vals, col) in enumerate(groups):
        if not vals:
            continue
        q25, med, q75 = np.percentile(vals, [25, 50, 75])
        ax2.barh(idx, q75 - q25, left=q25, height=0.38, color=col, alpha=0.20, edgecolor=col, linewidth=1.2)
        ax2.plot([med, med], [idx - 0.23, idx + 0.23], color=col, linewidth=2.8, zorder=4)
        jitter = rng.uniform(-0.11, 0.11, size=len(vals))
        ax2.scatter(vals, np.full(len(vals), idx) + jitter, color=col, s=36, alpha=0.88, edgecolors="white", linewidth=0.6, zorder=5)
        ax2.text(max(vals) + 0.8, idx, f"中位 {med:.1f}天（{min(vals):.1f}~{max(vals):.1f}天，{len(vals)}艘）",
                 va="center", ha="left", fontproperties=fp_bold, fontsize=8.8, color="#1e293b")

    ax2.set_yticks(range(len(groups)))
    ax2.set_yticklabels([g[0] for g in groups], fontproperties=fp_bold, fontsize=9.5, color="#1e293b")
    ax2.set_ylim(-0.6, 2.75)
    max_x = max(max(s_waits_clean or [0]), max(p_waits or [0]), max(p_berthed_waits or [0]))
    ax2.set_xlim(0, max_x + 17)
    ax2.set_xlabel("从到港抛锚算起的等待天数（天）", fontproperties=fp, fontsize=9.5, color="#334155")
    ax2.set_title("二、锚地等泊天数分布（竖线=中位数，阴影=25–75%分位）", fontproperties=fp_bold, fontsize=12, color="#0f172a", loc="left", pad=10)
    ax2.grid(axis="x", linestyle="--", alpha=0.45, color="#cbd5e1")
    ax2.set_axisbelow(True)
    for sp in ("top", "right"):
        ax2.spines[sp].set_visible(False)

    top_p = sorted(pgua_anchored, key=lambda x: x["wait_now"] or 0, reverse=True)[:2]
    top_txt = "、".join(f"{x['ship']}({x['cat']} {(x['wait_now'] or 0):.1f}天)" for x in top_p)
    outlier_note = ""
    if santos["outliers"]:
        o = santos["outliers"][0]
        outlier_note = f"*桑托斯剔除跨航次转货船 {o['ship']}({(o['wait_d'] or 0):.1f}天)；"
    ax2.text(0.0, -0.19, f"{outlier_note}巴拉那瓜最长：{top_txt or '无'}",
             transform=ax2.transAxes, fontproperties=fp, fontsize=7.6, color="#64748b")

    # Panel C: 巴拉那瓜周转节奏
    ax3 = fig.add_subplot(gs[1, 0])
    ax3.set_facecolor("white")
    p_berth_tons = sum(x["tons"] for x in pgua_berthed) / 10000.0
    p_queue_tons = sum(x["tons"] for x in pgua_anchored) / 10000.0
    p_dep_tons = sum(x["tons"] for x in pgua_departed) / 10000.0
    p_ann_tons = sum(x["tons"] for x in pgua_announced) / 10000.0
    daily_clear = p_dep_tons / 3.0 if p_dep_tons > 0 else 0.0
    clear_days = p_queue_tons / daily_clear if daily_clear > 0 else 0.0

    stages = [
        ("在泊装船中", p_berth_tons, len(pgua_berthed), "#0d9488"),
        ("锚地等泊队列", p_queue_tons, len(pgua_anchored), "#ea580c"),
        ("近72h已完船离泊", p_dep_tons, len(pgua_departed), "#2563eb"),
        ("未来待抵港预报", p_ann_tons, len(pgua_announced), "#64748b"),
    ]
    x_pos = np.arange(len(stages))
    ax3.bar(x_pos, [s[1] for s in stages], width=0.52, color=[s[3] for s in stages], edgecolor="white", linewidth=1.0)
    for idx, (_, tons, cnt, _) in enumerate(stages):
        ax3.text(x_pos[idx], tons + 1.8, f"{tons:.1f}万t\n({cnt}艘)", ha="center", va="bottom",
                 fontproperties=fp_bold, fontsize=9, color="#1e293b")
    ax3.set_xticks(x_pos)
    ax3.set_xticklabels([s[0] for s in stages], fontproperties=fp_bold, fontsize=9.2, color="#1e293b")
    ax3.set_ylim(0, max([s[1] for s in stages] + [10.0]) * 1.56)
    ax3.set_ylabel("粮食吨位（万吨）", fontproperties=fp, fontsize=9.5, color="#334155")
    ax3.set_title("三、巴拉那瓜 COREX 排船周转与当前消化速度", fontproperties=fp_bold, fontsize=12, color="#0f172a", loc="left", pad=10)
    ax3.grid(axis="y", linestyle="--", alpha=0.45, color="#cbd5e1")
    ax3.set_axisbelow(True)
    for sp in ("top", "right"):
        ax3.spines[sp].set_visible(False)

    chuva_val = (corex_latest or {}).get("grain_avg_chuva_h")
    chuva_str = f"{chuva_val}h" if chuva_val is not None else "N/A"
    win_str = f"{corex_latest.get('window_start', '')[5:10]}–{corex_latest.get('window_end', '')[5:10]}" if corex_latest else ""
    callout = (
        f"近3天日均离泊：{daily_clear:.1f} 万吨/天（{len(pgua_departed)/3:.1f} 艘/天）  |  "
        f"当前锚地 {p_queue_tons:.1f} 万吨按此速率约需 {clear_days:.1f} 天消化\n"
        f"最新 COREX 实况({win_str})：粮泊雨停 {chuva_str}（{_chuva_desc(chuva_val)}）"
    )
    ax3.text(
        0.02, 0.96, callout, transform=ax3.transAxes, va="top", ha="left",
        fontproperties=fp, fontsize=8.4, color="#0f172a",
        bbox=dict(boxstyle="round,pad=0.42", facecolor="#fff7ed", edgecolor="#fdba74", linewidth=1.0),
    )

    # Panel D: 未来 7 天停装风险矩阵
    ax4 = fig.add_subplot(gs[1, 1])
    ax4.set_facecolor("white")
    ports_wx = wx_data["ports"]
    dates_wx = [d["date"] for d in ports_wx[0]["daily"]]
    n_rows, n_cols = len(ports_wx), len(dates_wx)
    color_map = {"🟢": "#dcfce7", "🟡": "#fef3c7", "🔴": "#fee2e2"}
    text_color_map = {"🟢": "#166534", "🟡": "#92400e", "🔴": "#991b1b"}

    for r_idx, p in enumerate(ports_wx):
        y_draw = n_rows - 1 - r_idx
        for c_idx, day in enumerate(p["daily"]):
            lvl = day["level"]
            rect = mpatches.Rectangle((c_idx, y_draw), 1, 1, facecolor=color_map[lvl], edgecolor="white", linewidth=2.0)
            ax4.add_patch(rect)
            rh, hd, mm = day["rain_hours"], day["humid_drizzle_hours"], day["rain_mm"]
            if rh == 0 and hd == 0:
                lbl = "顺畅" if lvl == "🟢" else f"{mm:.0f}mm"
            elif mm >= 10:
                lbl = f"{rh}h\n{mm:.0f}mm"
            elif hd > 0:
                lbl = f"{rh}+{hd}湿"
            else:
                lbl = f"{rh}h"
            if day["storm_hours"] > 0 and lvl == "🔴":
                lbl += "*"
            ax4.text(c_idx + 0.5, y_draw + 0.5, lbl, ha="center", va="center",
                     fontproperties=fp_bold, fontsize=8.3, color=text_color_map[lvl])
        hd_tot = p["total_humid_drizzle_hours"]
        tot_lbl = f"{p['total_rain_hours']}h" + (f"+{hd_tot}湿" if hd_tot > 0 else "")
        ax4.text(n_cols + 0.15, y_draw + 0.5, f"{tot_lbl} ({p['total_rain_mm']:.0f}mm)",
                 va="center", ha="left", fontproperties=fp_bold, fontsize=8.5, color="#1e293b")

    ax4.set_xlim(0, n_cols + 2.65)
    ax4.set_ylim(0, n_rows)
    ax4.set_xticks(np.arange(n_cols) + 0.5)
    ax4.set_xticklabels([f"{int(d[5:7])}/{int(d[8:10])}" for d in dates_wx], fontproperties=fp_bold, fontsize=9.2, color="#1e293b")
    ax4.set_yticks(np.arange(n_rows) + 0.5)
    short_names = [p["name"].split(" (")[0] + " (" + p["region"][:2] + ")" for p in reversed(ports_wx)]
    ax4.set_yticklabels(short_names, fontproperties=fp_bold, fontsize=9.2, color="#1e293b")
    ax4.text(n_cols + 0.15, n_rows + 0.10, "7天雨停(含湿)", fontproperties=fp_bold, fontsize=8.3, color="#475569")
    ax4.set_title("四、未来 7 天核心港停装风险（绿顺畅 / 黄阵雨 / 红受阻）", fontproperties=fp_bold, fontsize=11.8, color="#0f172a", loc="left", pad=18)
    for sp in ("top", "right", "bottom", "left"):
        ax4.spines[sp].set_visible(False)
    ax4.tick_params(length=0)
    ax4.text(-0.10, -0.175, "口径：显性雨停 ≥0.5mm/h；+N湿 为 0.1–0.4mm/h 且 RH≥90%；* 含雷暴。",
             transform=ax4.transAxes, fontproperties=fp, fontsize=7.8, color="#64748b")

    s_med = float(np.median(s_waits_clean)) if s_waits_clean else 0.0
    p_med = float(np.median(p_waits)) if p_waits else 0.0
    p_max = max(p_waits) if p_waits else 0.0
    s_tons = sum(x["wt"] for x in santos["anchored_grain"]) / 10000.0
    worst_p = max(wx_data["ports"], key=lambda p: (p["total_rain_hours"], p["total_rain_mm"]))
    worst_short = worst_p["name"].split(" (")[0]
    pgua_wx = next((p for p in wx_data["ports"] if p["key"] == "paranagua"), None)
    pgua_reds = "、".join(f"{int(d[5:7])}/{int(d[8:10])}" for d in pgua_wx["red_days"]) if (pgua_wx and pgua_wx["red_days"]) else "无"
    summary = (
        f"核心结论：巴拉那瓜 COREX 锚地 {len(pgua_anchored)} 艘（{p_queue_tons:.1f} 万吨）、中位等泊 {p_med:.1f} 天（最长 {p_max:.1f} 天），"
        f"近72h离泊 {len(pgua_departed)} 艘（日均 {daily_clear:.1f} 万吨，约需 {clear_days:.1f} 天消化）；\n"
        f"桑托斯粮食锚地 {len(santos['anchored_grain'])} 艘（{s_tons:.1f} 万吨）、中位 {s_med:.1f} 天；未来 7 天 {worst_short} 降雨最重（{worst_p['total_rain_hours']}h/{worst_p['total_rain_mm']:.0f}mm），巴拉那瓜受阻日：{pgua_reds}。"
    )
    fig.text(
        0.03, 0.018, summary, fontproperties=fp_bold, fontsize=9.1, color="#0f172a", linespacing=1.45,
        bbox=dict(boxstyle="round,pad=0.45", facecolor="#e0f2fe", edgecolor="#7dd3fc", linewidth=1.0),
    )

    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    tmp_png = out_jpg.with_suffix(".tmp.png")
    fig.savefig(tmp_png, dpi=200)
    plt.close(fig)
    Image.open(tmp_png).convert("RGB").save(out_jpg, quality=88)
    tmp_png.unlink(missing_ok=True)
    print(f"CHART_SAVED: {out_jpg} ({out_jpg.stat().st_size} bytes)")
    return out_jpg
