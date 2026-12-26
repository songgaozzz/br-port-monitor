"""Cross-platform CJK font helpers for Matplotlib (Windows MSYH / Linux Noto Sans CJK)."""
from __future__ import annotations

from pathlib import Path

from matplotlib import font_manager as fm

WINDOWS_CANDIDATES = [
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("C:/Windows/Fonts/NotoSansSC-VF.ttf"),
]
LINUX_CANDIDATES = [
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf"),
    Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
]


def _find_linux_cjk() -> Path | None:
    for p in LINUX_CANDIDATES:
        if p.exists():
            return p
    font_root = Path("/usr/share/fonts")
    if font_root.exists():
        for pattern in ("*NotoSansCJK*.ttc", "*NotoSansCJK*.otf", "*NotoSansSC*.ttf", "*wqy*.ttc"):
            hits = sorted(font_root.rglob(pattern))
            if hits:
                return hits[0]
    return None


def mpl_font(bold: bool = False) -> fm.FontProperties:
    """Return Matplotlib FontProperties supporting Simplified Chinese labels."""
    if bold:
        for bp in (
            Path("C:/Windows/Fonts/msyhbd.ttc"),
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
            Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
            Path("/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf"),
        ):
            if bp.exists():
                return fm.FontProperties(fname=str(bp))

    for wp in WINDOWS_CANDIDATES:
        if wp.exists():
            return fm.FontProperties(fname=str(wp))

    lp = _find_linux_cjk()
    if lp is not None:
        return fm.FontProperties(fname=str(lp))

    return fm.FontProperties()
