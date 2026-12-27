"""巴拉那瓜港（Paranaguá）COREX 粮食出口走廊官方日报自动归档与雨停工时解析。

每日从 Portos do Paraná 公开的 INFOGER 接口抓取最新 24 小时 COREX 作业 PDF，
提取各粮食泊位（大豆/玉米/豆粕/小麦）的实际 CHUVA（雨停工时），并与同期
Open-Meteo 在巴拉那瓜的逐小时气象实况对齐，持续累积回测台账。
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import fitz

COREX_URL = "http://www.infoger.appa.pr.gov.br/appa-ade02/relatorioMovimentacaoDiariaCorexSCOA.do?action=gerarRelatorio"
UA = "Mozilla/5.0 (compatible; sa-soy-weather/1.0)"
PARANAGUA_LAT = -25.5163
PARANAGUA_LON = -48.5225
BR_TZ = "America/Sao_Paulo"


def _hhmm_to_hours(hhmm: str) -> float:
    hh, mm = hhmm.split(":")
    return round(int(hh) + int(mm) / 60.0, 2)


def parse_corex_pdf(pdf_bytes: bytes) -> dict:
    """解析 INFOGER COREX PDF，返回报告起止窗口及各泊位产品与 CHUVA 雨停时长。"""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    p1_text = doc[0].get_text("text")

    # 解析窗口：如 16/12/2026 07:00 à 17/12/2026 07:00
    m_win = re.search(r"(\d{2}/\d{2}/\d{4})\s+(\d{2}:\d{2})\s+à\s+(\d{2}/\d{2}/\d{4})\s+(\d{2}:\d{2})", p1_text)
    if not m_win:
        raise ValueError("无法在 COREX PDF 第 1 页解析报告起止时间窗口")

    start_dt = dt.datetime.strptime(f"{m_win.group(1)} {m_win.group(2)}", "%d/%m/%Y %H:%M")
    end_dt = dt.datetime.strptime(f"{m_win.group(3)} {m_win.group(4)}", "%d/%m/%Y %H:%M")

    # 从第 1 页提取 BERÇO -> 船名、主要货种
    berth_meta: dict[str, dict] = {}
    berth_blocks = re.split(r"(BERÇO\s+\d+)", p1_text)
    for i in range(1, len(berth_blocks), 2):
        berth = berth_blocks[i].strip()
        body = berth_blocks[i + 1] if i + 1 < len(berth_blocks) else ""
        ship_m = re.search(r"Programação de Navio:\s*\n\s*\d+\s*-\s*([^\n]+)", body)
        ship = ship_m.group(1).strip() if ship_m else ""
        products = []
        for kw in ("SOJA", "FARELO", "MILHO", "TRIGO"):
            if kw in body.upper():
                products.append(kw)
        berth_meta[berth] = {
            "berth": berth,
            "ship": ship,
            "products": "/".join(products) if products else "OTHER",
        }

    # 从 "Relatório de Resumo por Ocorrência" 页面按横版坐标提取各 BERÇO 的 204 CHUVA 时长
    chuva_by_berth: dict[str, float] = {}
    for pno in range(len(doc)):
        txt = doc[pno].get_text("text")
        if "Resumo por Ocorrência" not in txt:
            continue
        words = doc[pno].get_text("words")
        bercos = sorted(
            [
                (w[1], f"BERÇO {words[i + 1][4]}")
                for i, w in enumerate(words)
                if w[4] == "BERÇO" and i + 1 < len(words)
            ],
            reverse=True,
        )
        chuva_headers = [w for w in words if w[4] == "CHUVA"]
        if not bercos or not chuva_headers:
            continue

        cx = chuva_headers[0][0]
        band = sorted(
            [(w[1], w[4]) for w in words if abs(w[0] - cx) <= 6.0],
            reverse=True,
        )
        # 按 "204" 分割每个泊位区块，按 y 降序与 bercos 一一对应
        blocks: list[list[str]] = []
        for _, tok in band:
            if tok == "204":
                blocks.append([])
            elif blocks and re.fullmatch(r"\d{2}:\d{2}", tok):
                blocks[-1].append(tok)

        for (_, berth_name), times_list in zip(bercos, blocks):
            if not times_list:
                chuva_by_berth[berth_name] = 0.0
            else:
                # 同一泊位可能配两台装船机（若其中一台全天闲置则显示 00:00），取有效作业机最大雨停时长
                vals = [_hhmm_to_hours(t) for t in times_list]
                chuva_by_berth[berth_name] = max(vals)

    berths = []
    for b_name, meta in berth_meta.items():
        berths.append({
            **meta,
            "chuva_hours": chuva_by_berth.get(b_name, 0.0),
        })

    grain_berths = [b for b in berths if any(k in b["products"] for k in ("SOJA", "MILHO", "FARELO", "TRIGO"))]
    soy_berths = [b for b in berths if any(k in b["products"] for k in ("SOJA", "FARELO"))]

    return {
        "window_start": start_dt.strftime("%Y-%m-%d %H:%M"),
        "window_end": end_dt.strftime("%Y-%m-%d %H:%M"),
        "report_key": f"{start_dt.strftime('%Y%m%d')}_{end_dt.strftime('%Y%m%d')}",
        "berths": berths,
        "grain_avg_chuva_h": round(sum(b["chuva_hours"] for b in grain_berths) / len(grain_berths), 2) if grain_berths else None,
        "grain_max_chuva_h": max((b["chuva_hours"] for b in grain_berths), default=None),
        "soy_avg_chuva_h": round(sum(b["chuva_hours"] for b in soy_berths) / len(soy_berths), 2) if soy_berths else None,
    }


def _fetch_om_json(base_url: str, params: dict[str, str], attempts: int = 4) -> dict:
    req_params = dict(params)
    api_key = os.getenv("OPEN_METEO_API_KEY", "").strip()
    target_url = base_url
    if api_key and "open-meteo.com" in base_url:
        req_params["apikey"] = api_key
        if base_url.startswith("https://api.open-meteo.com/"):
            target_url = base_url.replace("https://api.open-meteo.com/", "https://customer-api.open-meteo.com/", 1)
    url = f"{target_url}?{urllib.parse.urlencode(req_params)}"
    last_err: Exception | None = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_err = exc
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="ignore").strip()[:200]
            except Exception:
                pass
            if exc.code not in (429, 500, 502, 503, 504):
                raise RuntimeError(f"HTTP {exc.code} from {target_url}: {body}") from exc
            ra = exc.headers.get("Retry-After") if exc.headers else None
            try:
                wait_s = max(1.0, min(90.0, float(ra))) if ra else min(45.0, 6.0 * (2 ** i)) + random.uniform(1.0, 4.0)
            except ValueError:
                wait_s = min(45.0, 6.0 * (2 ** i)) + random.uniform(1.0, 4.0)
            print(f"WARN COREX OM HTTP {exc.code} ({body}); retry {i + 1}/{attempts} in {wait_s:.1f}s")
            if i < attempts - 1:
                time.sleep(wait_s)
        except Exception as exc:
            last_err = exc
            if i < attempts - 1:
                time.sleep(4.0 * (i + 1) + random.uniform(0.5, 2.5))
    raise RuntimeError(f"请求失败 {base_url}: {last_err}")


def fetch_paranagua_window_weather(window_start: str, window_end: str) -> dict:
    """获取巴拉那瓜对应 24h 窗口的 Open-Meteo 逐小时降雨、高湿毛毛雨与湿度实况。"""
    s_date = window_start[:10]
    e_date = window_end[:10]
    start_iso = window_start.replace(" ", "T")
    end_iso = window_end.replace(" ", "T")

    rows = []
    primary_err: Exception | None = None
    try:
        data = _fetch_om_json(
            "https://api.open-meteo.com/v1/forecast",
            {
                "latitude": f"{PARANAGUA_LAT:.4f}",
                "longitude": f"{PARANAGUA_LON:.4f}",
                "hourly": "precipitation,relative_humidity_2m,wind_speed_10m",
                "past_days": "5",
                "forecast_days": "2",
                "timezone": BR_TZ,
            },
            attempts=4,
        )
        h = data["hourly"]
        rows = [
            (t, p or 0.0, rh or 0.0, w or 0.0)
            for t, p, rh, w in zip(h["time"], h["precipitation"], h["relative_humidity_2m"], h["wind_speed_10m"])
            if start_iso <= t < end_iso
        ]
    except Exception as exc:
        primary_err = exc
        print(f"WARN primary Open-Meteo forecast failed for COREX window, trying historical-forecast-api: {exc}")

    if not rows:
        # 窗口更早或主 forecast 接口触发 429 时，回退到 historical-forecast-api
        try:
            d2 = _fetch_om_json(
                "https://historical-forecast-api.open-meteo.com/v1/forecast",
                {
                    "latitude": f"{PARANAGUA_LAT:.4f}",
                    "longitude": f"{PARANAGUA_LON:.4f}",
                    "start_date": s_date,
                    "end_date": e_date,
                    "hourly": "precipitation,relative_humidity_2m,wind_speed_10m",
                    "timezone": BR_TZ,
                },
                attempts=4,
            )
            h2 = d2["hourly"]
            rows = [
                (t, p or 0.0, rh or 0.0, w or 0.0)
                for t, p, rh, w in zip(h2["time"], h2["precipitation"], h2["relative_humidity_2m"], h2["wind_speed_10m"])
                if start_iso <= t < end_iso
            ]
        except Exception as exc:
            raise RuntimeError(f"COREX 窗口气象获取失败（primary={primary_err}; fallback={exc}）") from exc

    rain_mm = round(sum(r[1] for r in rows), 1)
    h_ge_05 = sum(1 for r in rows if r[1] >= 0.5)
    h_ge_02 = sum(1 for r in rows if r[1] >= 0.2)
    h_humid_drizzle = sum(1 for r in rows if 0.1 <= r[1] < 0.5 and r[2] >= 90.0)
    avg_rh = round(sum(r[2] for r in rows) / len(rows), 1) if rows else None

    return {
        "om_hours": len(rows),
        "om_rain_mm": rain_mm,
        "om_h_ge_05": h_ge_05,
        "om_h_ge_02": h_ge_02,
        "om_h_humid_drizzle": h_humid_drizzle,
        "om_h_risk_total": h_ge_05 + h_humid_drizzle,
        "om_avg_rh": avg_rh,
    }


def archive_corex(data_dir: Path) -> dict:
    """下载并解析最新 COREX 日报，去重保存 PDF 与回测台账，返回最新记录及累计天数。"""
    corex_dir = data_dir / "appa_corex"
    raw_dir = corex_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    pdf_bytes = urllib.request.urlopen(urllib.request.Request(COREX_URL, headers={"User-Agent": UA}), timeout=25).read()
    parsed = parse_corex_pdf(pdf_bytes)
    key = parsed["report_key"]
    pdf_path = raw_dir / f"corex_{key}.pdf"
    if not pdf_path.exists():
        pdf_path.write_bytes(pdf_bytes)

    om_wx = fetch_paranagua_window_weather(parsed["window_start"], parsed["window_end"])
    record = {
        **parsed,
        **om_wx,
        "pdf_path": str(pdf_path),
        "archived_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    jsonl_path = corex_dir / "corex_rain_log.jsonl"
    existing: dict[str, dict] = {}
    if jsonl_path.exists():
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                item = json.loads(line)
                existing[item["report_key"]] = item
    existing[key] = record

    ordered = [existing[k] for k in sorted(existing.keys())]
    jsonl_path.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in ordered) + "\n",
        encoding="utf-8",
    )

    csv_path = corex_dir / "corex_rain_log.csv"
    fieldnames = [
        "report_key", "window_start", "window_end",
        "grain_avg_chuva_h", "grain_max_chuva_h", "soy_avg_chuva_h",
        "om_rain_mm", "om_h_ge_05", "om_h_humid_drizzle", "om_h_risk_total", "om_h_ge_02", "om_avg_rh",
        "berths_summary",
    ]
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in ordered:
            b_sum = "; ".join(f"{b['berth']}({b['products']}):{b['chuva_hours']}h" for b in row["berths"])
            writer.writerow({**{k: row.get(k) for k in fieldnames if k != "berths_summary"}, "berths_summary": b_sum})

    return {
        "latest": record,
        "total_days": len(ordered),
        "csv_path": str(csv_path),
        "jsonl_path": str(jsonl_path),
    }
