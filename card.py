# -*- coding: utf-8 -*-
"""查蛋结果渲染成图片卡片（Pillow）。

设计要点：
- **Pillow 是可选依赖**。没装的时候 `available()` 返回 False，
  插件那边会自动退回纯文字，不会因为少个库就发不出消息。
- **配色和字号全部可配**，见 `parse_theme()` / `find_font()`。
- **字体找不到就用 None**，渲染时用 Pillow 内置位图字体兜底（中文会变方块，
  但至少不崩），插件那边靠这条判断要不要退回文字。

渲染成本实测：热态约 6 ms/张，冷启动第一张约 56 ms（含 import PIL）。
"""
from __future__ import annotations

import io
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------- 主题与字体

#: 配色默认值（键 → #RRGGBB）。用户可以在配置里逐项覆盖。
# 暖纸图鉴风：纸底 + 白磨砂卡 + 单一金强调（参考 rocom / gamewiki）。
THEME_DEFAULT: Dict[str, str] = {
    "背景": "#E1E9FB",   # 暖纸底
    "卡片": "#FFFEF9",   # 白卡
    "边框": "#C6D2ED",   # 1px 边框
    "标题": "#223767",   # 深褐
    "正文": "#314465",   # 褐
    "次要": "#586989",   # 暖灰
    "强调": "#E6A645",   # 金
    "标签底": "#EDF2FF", # 浅奶油
    "天空顶": "#D1E5FF", # 纸面渐变顶
    "天空底": "#EBE5FB", # 纸面渐变底
    "金": "#E6A645",
    "金深": "#6751A2",
    "纸": "#E1E9FB",
    "纸边": "#C6D2ED",
    "云": "#FFFEF9",
    "星": "#FFD978",
    "网格线": "#D1DCED",
}

#: 字号比例：以配置里的「正文字号」为基准推导其它字号
SIZE_RATIO = {
    "标题": 14,     # 正文 + 14（拉大主次对比，标题更突出）
    "名字": 2,      # 正文 + 2
    "正文": 0,
    "次要": -3,
    "更小": -4,
    "数字": 2,      # 正文 + 2
}

#: 候选字体，按顺序探测。第一个存在的就用。
FONT_CANDIDATES: Tuple[str, ...] = (
    "msyh.ttc", "msyhbd.ttc", "simhei.ttf", "Deng.ttf", "simsun.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
)

#: 插件目录里自带的字体（放哪个名字都认）
BUNDLED_FONTS: Tuple[str, ...] = (
    "font.ttf", "font.otf", "font.ttc",
    "NotoSansSC-Regular.otf", "NotoSansSC-Regular.ttf",
    "SourceHanSansSC-Regular.otf", "msyh.ttc",
)


def _pil():
    """延迟导入 Pillow；没装就返回 None。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
        return Image, ImageDraw, ImageFont
    except Exception:
        return None


def available() -> bool:
    """Pillow 装了没。没装就别调 render_*。"""
    return _pil() is not None


def parse_theme(text: Any, base: Optional[Dict[str, Any]] = None) -> Dict[str, Tuple[int, int, int]]:
    """解析配色配置 → {键: (r, g, b)}。

    格式：每行一项 `键=#RRGGBB`，分隔符 `=`、`:`、`：` 都行，# 可省略。
    写错的、认不出的键一律忽略，不影响其它项。
    """
    out: Dict[str, Tuple[int, int, int]] = {}
    src = base if base is not None else THEME_DEFAULT
    for key, val in src.items():
        rgb = _to_rgb(val)
        if rgb:
            out[key] = rgb

    if isinstance(text, dict):
        items = text.items()
    else:
        items = []
        for line in str(text or "").splitlines():
            line = line.strip()
            if not line or line.startswith("#") and "=" not in line:
                continue
            for sep in ("：", ":", "="):
                if sep in line:
                    k, _, v = line.partition(sep)
                    items.append((k.strip(), v.strip()))
                    break

    for k, v in items:
        if k in out:
            rgb = _to_rgb(v)
            if rgb:
                out[k] = rgb
    return out


def _to_rgb(val: Any) -> Optional[Tuple[int, int, int]]:
    if isinstance(val, (tuple, list)) and len(val) == 3:
        try:
            return tuple(int(x) & 255 for x in val)  # type: ignore[return-value]
        except Exception:
            return None
    s = str(val or "").strip().lstrip("#").strip()
    if len(s) == 3 and all(c in "0123456789abcdefABCDEF" for c in s):
        s = "".join(c * 2 for c in s)
    if len(s) == 6 and all(c in "0123456789abcdefABCDEF" for c in s):
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    return None


# ---------------------------------------------------------------- 洛克风装饰

def _lerp_rgb(a, b, t: float):
    t = max(0.0, min(1.0, float(t)))
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _vgrad(size, top, bottom):
    """竖向渐变（宽 1 拉伸）。"""
    Image, _, _ = _pil()  # type: ignore[misc]
    w, h = max(1, int(size[0])), max(1, int(size[1]))
    strip = Image.new("RGB", (1, h))
    px = strip.load()
    for y in range(h):
        px[0, y] = _lerp_rgb(top, bottom, y / float(max(1, h - 1)))
    return strip.resize((w, h))


def _paper_noise(size: int = 96, seed: int = 7):
    """暖纸纹理（和 grid.py 同一套颗粒）。"""
    Image, _, _ = _pil()  # type: ignore[misc]
    import random
    rnd = random.Random(seed)
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = im.load()
    for _ in range(size * size // 8):
        x, y = rnd.randrange(size), rnd.randrange(size)
        tone = rnd.choice(((96, 78, 48), (140, 120, 86), (70, 58, 36)))
        px[x, y] = (tone[0], tone[1], tone[2], rnd.randint(2, 6))
    return im


def _grad_round(img, box, radius: float, c1, c2, *, outline=None,
                width: int = 2, horizontal: bool = False) -> None:
    """圆角矩形内填渐变。"""
    Image, ImageDraw, _ = _pil()  # type: ignore[misc]
    x0, y0, x1, y1 = [int(v) for v in box]
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    if horizontal:
        strip = Image.new("RGB", (w, 1))
        px = strip.load()
        for x in range(w):
            px[x, 0] = _lerp_rgb(c1, c2, x / float(max(1, w - 1)))
        grad = strip.resize((w, h))
    else:
        grad = _vgrad((w, h), c1, c2)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1],
                                           radius=max(0, int(radius)), fill=255)
    img.paste(grad, (x0, y0), mask)
    if outline:
        ImageDraw.Draw(img).rounded_rectangle(
            [x0, y0, x1 - 1, y1 - 1], radius=max(0, int(radius)),
            outline=outline, width=width)


def _star_poly(draw, cx: float, cy: float, r: float, fill) -> None:
    pts = []
    for i in range(10):
        ang = math.radians(-90 + i * 36)
        rr = r if i % 2 == 0 else r * 0.46
        pts.append((cx + rr * math.cos(ang), cy + rr * math.sin(ang)))
    draw.polygon(pts, fill=fill)


def _diamond(draw, cx: float, cy: float, r: float, fill, outline=None) -> None:
    draw.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)],
                 fill=fill, outline=outline)


def _dotted(draw, x0: float, x1: float, y: float, color,
            width: int = 2, dash: float = 6.0, gap: float = 5.0) -> None:
    x = x0
    while x < x1:
        draw.line([(x, y), (min(x + dash, x1), y)], fill=color, width=width)
        x += dash + gap


def paint_sheet(width: int, height: int, theme=None,
                margin: int = 10, radius: int = 22):
    """给自定义画图函数铺「天空渐变 + 羊皮纸卡 + 金边」底。

    返回 (RGB 图, 配色表)。main.py 里的图鉴卡 / 查蛋卡等手绘画布
    统一走这里，和 render_card / render_grid 同一套皮肤。
    """
    Image, ImageDraw, _ = _pil()  # type: ignore[misc]
    colors = _norm_theme(theme)
    w, h = max(1, int(width)), max(1, int(height))
    img = _vgrad((w, h), colors["天空顶"], colors["天空底"]).convert("RGB")
    _tex = _paper_noise(96, 7)
    for _ty in range(0, h, _tex.height):
        for _tx in range(0, w, _tex.width):
            img.paste(_tex, (_tx, _ty), _tex)
    dr = ImageDraw.Draw(img)
    dr.rounded_rectangle([margin, margin, width - margin - 1, height - margin - 1],
                         radius=radius, fill=colors["卡片"],
                         outline=colors["边框"], width=1)
    return img, colors


def _corner_brackets(draw, box, inset: float, size: float, color,
                     width: int = 3) -> None:
    x0, y0, x1, y1 = box
    for x, y, sx, sy in ((x0 + inset, y0 + inset, 1, 1),
                         (x1 - inset, y0 + inset, -1, 1),
                         (x0 + inset, y1 - inset, 1, -1),
                         (x1 - inset, y1 - inset, -1, -1)):
        draw.line([(x, y), (x + sx * size, y)], fill=color, width=width)
        draw.line([(x, y), (x, y + sy * size)], fill=color, width=width)


def _load_font(path: str, size: int):
    """按路径加载字体；path 为空/加载失败就用 Pillow 默认字体。

    以前 card.py 里多处调 `_load_font` 却没有定义（只在配了
    `card_font_path` 或画版本水印时触发），异常被外层 try 吞掉，
    表现为「副标题/水印偶尔不画」。这里补上统一定义。
    """
    _, _, ImageFont = _pil()  # type: ignore[misc]
    try:
        if path:
            return ImageFont.truetype(str(path), int(size))
    except Exception:
        pass
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def find_font(custom: str = "") -> Optional[str]:
    """找一个能用的中文字体文件。找不到返回 None。

    顺序：用户指定 → 插件目录自带 → 系统常见路径。
    """
    if custom:
        p = Path(os.path.expanduser(str(custom).strip()))
        if p.is_file():
            return str(p)

    here = Path(__file__).resolve().parent
    for name in BUNDLED_FONTS:
        p = here / name
        if p.is_file():
            return str(p)

    win = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name in FONT_CANDIDATES:
        p = Path(name)
        if not p.is_absolute():
            p = win / name
        if p.is_file():
            return str(p)

    # 系统里随便捞一个 ttf/ttc（可能不含中文，但好过没有）
    for root in ("/usr/share/fonts", "/usr/local/share/fonts",
                 str(win), "/System/Library/Fonts", "/Library/Fonts"):
        r = Path(root)
        if not r.is_dir():
            continue
        try:
            for f in sorted(r.rglob("*")):
                if f.suffix.lower() in (".ttf", ".ttc", ".otf"):
                    return str(f)
        except Exception:
            continue
    return None


# ---------------------------------------------------------------- 渲染


def _png_bytes(img) -> bytes:
    """编码 PNG。

    先用最快的一档（不 optimize、compress_level=6）——optimize 要多花 7 倍时间，
    却只小 1.6%，不划算。
    超过 100 KB 的图（比如帮助菜单那种长卡片）再换成 128 色调色板压一遍：
    文字卡只有几百种颜色，换调色板能小到 1/3，发图也快。
    """

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=False, compress_level=6)
    data = buf.getvalue()
    if len(data) > 100_000:
        try:
            Image, _, _ = _pil()  # type: ignore[misc]
            buf2 = io.BytesIO()
            img.convert("P", palette=Image.ADAPTIVE, colors=128).save(
                buf2, "PNG", optimize=True, compress_level=9)
            if buf2.tell() < len(data):
                data = buf2.getvalue()
        except Exception:
            pass
    return data

#: 图标目录（和 card.py 同级）—— 安装包里只放 index.json
ICON_DIR = Path(__file__).resolve().parent / "icons"

#: 运行时下载的图标缓存目录（asset_store 往这里写）。查找顺序：ICON_DIR → 这里
ICON_EXTRA_DIRS: List[Path] = []


def set_icon_dirs(*dirs) -> None:
    """登记额外的图标目录（例如 <data>/icons）。包内没有的图会去这些目录找。"""
    global ICON_EXTRA_DIRS
    out: List[Path] = []
    for d in dirs:
        p = Path(d)
        if p not in out:
            out.append(p)
    ICON_EXTRA_DIRS = out


def _icon_file(kind: str, slug: str) -> Optional[str]:
    """按 kind/slug 找图标文件：先包内、再缓存目录。都没有返回 None。"""
    if not kind or not slug:
        return None
    for base in [ICON_DIR] + list(ICON_EXTRA_DIRS):
        try:
            p = base / kind / f"{slug}.png"
            if p.is_file():
                return str(p)
        except Exception:
            continue
    return None


_ICON_INDEX: Optional[Dict[str, Dict[str, str]]] = None


def _icon_index() -> Dict[str, Dict[str, str]]:
    global _ICON_INDEX
    if _ICON_INDEX is None:
        _ICON_INDEX = {"pet": {}, "egg": {}, "pet_form": {}, "egg_form": {},
                       "pet_shiny": {}, "pet_stage1": {}}
        try:
            p = ICON_DIR / "index.json"
            if not p.is_file():                 # 包内没有就退到运行时缓存目录
                for _d in ICON_EXTRA_DIRS:
                    if (_d / "index.json").is_file():
                        p = _d / "index.json"
                        break
            if p.is_file():
                d = json.loads(p.read_text(encoding="utf-8"))
                for k in ("pet", "egg", "pet_form", "egg_form", "pet_shiny",
                          "pet_stage1"):
                    _ICON_INDEX[k] = d.get(k) or {}
        except Exception:
            pass
    return _ICON_INDEX


def icon_path(kind: str, name: str, form: str = "") -> Optional[str]:
    """名字 → 图标文件路径。kind='pet'（精灵）| 'egg'（蛋）。找不到返回 None。

    多形态精灵（鸭吉吉 6 种、海枝枝 4 种…）在宠物库里是**不同的 petId、不同的图**，
    所以传了 form 就先按「名字|形态」精确找，找不到再退回按名字找。
    """
    full = _icon_index()
    n0 = str(name or "").strip()
    f0 = str(form or "").strip()
    if kind == "shiny":
        # 异色宠物图：assets/pets/<id>/shiny.png
        sm = full.get("pet_shiny") or {}
        base_names = [n0]
        b = n0
        for suf in ("的蛋蛋", "的蛋", "蛋"):
            if b.endswith(suf):
                base_names.append(b[: -len(suf)])
                break
        cands = []
        for bn in base_names:
            if not bn:
                continue
            if f0:
                cands.append(f"{bn}|{f0}")
            cands.append(bn)
        for k in cands:
            sl = sm.get(k)
            if sl:
                p = _icon_file("shiny", sl)
                if p:
                    return p
        return None
    if kind == "pet_stage1" and n0:
        _p1 = full.get("pet_stage1") or {}
        s1 = (_p1.get(f"{n0}|{f0}") if f0 else None) or _p1.get(n0)
        if s1:
            p = _icon_file("pet", s1)
            if p:
                return p
    if kind == "pet" and n0 and f0:
        pf = (full.get("pet_form") or {}).get(f"{n0}|{f0}")
        if not pf:                       # 形态名可能带「名字（形态）」这种写法
            short = f0.replace(n0, "").strip("（）() ")
            if short:
                pf = (full.get("pet_form") or {}).get(f"{n0}|{short}")
        if pf:
            p = _icon_file("pet", pf)
            if p:
                return p
    if kind == "egg" and n0 and f0:
        # 同一只精灵的不同形态，蛋名可能一样但蛋图不一样
        # （鸭吉吉 5 个形态都叫「鸭吉吉蛋」，图标却分别是 107009/107017/…）
        # 索引键用的是**精灵名**，调用方可能传的是**蛋名**，先归一化再查
        base_names = [n0, str(f0).split("（")[0].strip()]
        b = n0
        for suf in ("的蛋蛋", "的蛋", "蛋"):
            if b.endswith(suf):
                base_names.append(b[: -len(suf)])
                break
        forms = [f0, f0.replace("（", "(").split("(")[-1].rstrip("）) ").strip()]
        for bn in base_names:
            for fm in forms:
                if not bn or not fm:
                    continue
                ef = (full.get("egg_form") or {}).get(f"{bn}|{fm}")
                if ef:
                    p = _icon_file("egg", ef)
                    if p:
                        return p
    idx = full.get(kind) or {}
    n = n0
    if not n or not idx:
        return None
    cands = [n]
    if n.endswith("的蛋"):
        cands.append(n[:-2])
        cands.append(n[:-2] + "蛋")
    elif n.endswith("蛋"):
        cands.append(n[:-1])
    else:
        cands.extend([n + "蛋", n + "的蛋"])
    slug = None
    for c in cands:
        slug = idx.get(c)
        if slug:
            break
    if not slug:
        return None
    return _icon_file(kind, slug)


def type_icon(name: str) -> Optional[str]:
    """系别球图标：'萌系' / '草系' / '火系' … → icons/types/<系别>.png。

    wiki 的 Type_N.png（40px 版），随插件打包，不进运行时素材同步。
    """
    n = str(name or "").strip()
    if not n:
        return None
    if not n.endswith("系"):
        n += "系"
    return _icon_file("types", n)


def fact_icon(name: str) -> Optional[str]:
    """基础资料图标：'星光值' / '回顾' → icons/facts/<名字>.png（wiki 的 Item_6 / Item_1）。"""
    n = str(name or "").strip()
    if not n:
        return None
    return _icon_file("facts", n)


def has_icons() -> bool:
    """图标库装了没（打包时可能没带）。"""
    return bool((_icon_index().get("egg") or {}) or (_icon_index().get("pet") or {}))


def _load_icon(path, size: int):
    """读一张图标，缩放到 size×size，返回 RGBA 图；读不了返回 None。"""
    pil = _pil()
    if not pil or not path:
        return None
    Image, _, _ = pil
    try:
        im = Image.open(str(path)).convert("RGBA")
        if im.size != (size, size):
            im = im.resize((size, size), Image.LANCZOS)
        return im
    except Exception:
        return None


def _sizes(base: int) -> Dict[str, int]:
    return {k: max(9, base + off) for k, off in SIZE_RATIO.items()}


def _fonts(font_path: Optional[str], sizes: Dict[str, int]):
    _, _, ImageFont = _pil()  # type: ignore[misc]
    out = {}
    for key, size in sizes.items():
        try:
            out[key] = ImageFont.truetype(font_path, size) if font_path else ImageFont.load_default()
        except Exception:
            try:
                out[key] = ImageFont.load_default()
            except Exception:
                out[key] = None
    return out


def _fit(draw, text: str, font, limit: float) -> str:
    """超宽就截断加省略号，绝不画出卡片外。"""
    text = "" if text is None else str(text)
    if font is None:
        return text
    try:
        if draw.textlength(text, font=font) <= limit:
            return text
    except Exception:
        return text
    while text and draw.textlength(text + "…", font=font) > limit:
        text = text[:-1]
    return text + "…" if text else ""


def _lazy_image():
    """滚动的图片容器：先照着估算开一块，装不下就换更长的重画。

    比一开始就算准高度省事得多，而且不会因为字体度量差异裁掉内容。
    """
    return None



def _split_gender(text: str):
    """把文字按 ♂/♀ 切成 [("t", 普通文字), ("m", "♂"), ("f", "♀"), ...]。"""
    out = []
    buf = ""
    for ch in str(text):
        if ch in ("♂", "♀"):
            if buf:
                out.append(("t", buf))
                buf = ""
            out.append(("m" if ch == "♂" else "f", ch))
        else:
            buf += ch
    if buf:
        out.append(("t", buf))
    return out

def _night_banner(img, height):
    """星夜城堡。用局部二倍采样保持小屏下的塔尖和弧线清晰。"""
    Image, ImageDraw, _ = _pil()
    w, h = img.width * 2, int(height * 2)
    sky = _vgrad((w, h), (32, 50, 109), (86, 100, 181)).convert("RGB")
    d = ImageDraw.Draw(sky)
    gold = (255, 220, 143)
    for i in range(42):
        x, y = (i * 197 + 37) % w, (i * 73 + 13) % h
        if x > w * .56 and i % 5 == 0:
            _star_poly(d, x, y, 6 + i % 6, gold)
        else:
            _diamond(d, x, y, 2, (157, 187, 239))
    unit = min(h, w * .19)
    x, y, r = w - 1.46 * unit, .38 * h, .19 * unit
    d.ellipse((x-r, y-r, x+r, y+r), gold)
    d.ellipse((x-r*.46, y-r*1.18, x+r*1.1, y+r*.38), sky.getpixel((0, int(y))))
    for i, level in enumerate((.25, .43, .3, .68, .46, .8, .37)):
        x = w - unit * (1.25 - .19*i)
        y = h - unit * level
        r = unit * .085
        ink = (39, 54, 118)
        d.rectangle((x-r, y+r*2, x+r, h), ink)
        d.polygon([(x-r*1.35, y+r*2), (x, y-r), (x+r*1.35, y+r*2)], ink)
        d.rounded_rectangle((x-3, y+r*2.5, x+3, y+r*3.3), 3, gold)
        if level > .6:
            d.line((x, y-r, x, y-r*2), gold, 2)
            d.polygon([(x, y-r*2), (x+r, y-r*1.7), (x, y-r*1.4)], gold)
    d.line((0, h-4, w, h-4), gold, 5)
    img.paste(sky.resize((img.width, int(height)), getattr(Image, "Resampling", Image).LANCZOS), (0, 0))


def render_card(
    title: str,
    subtitle: str = "",
    tag: str = "",
    rows: Optional[Sequence[Sequence[Any]]] = None,
    boxes: Optional[Sequence[Sequence[Any]]] = None,
    table: Optional[Dict[str, Any]] = None,
    theme: Any = None,
    font_path: str = "",
    width: int = 700,
    font_size: int = 18,
    head_icons: Optional[Sequence[str]] = None,
    tiles: Optional[Sequence[Sequence[Any]]] = None,
    tiles_per_row: int = 4,
    tile_icon: int = 64,
    head_icon: int = 0,
    card_version: str = "",
    hits: Optional[Sequence[Sequence[Any]]] = None,
    type_badges: Optional[Sequence[Sequence[Any]]] = None,
) -> bytes:
    """画一张卡片，返回 PNG bytes。

    rows  : [(左, 右), ...]                       普通键值行
            左栏为空、右栏是「—— 标题 ——」这类 → 画成分组标题行
    boxes : [(标签, 内容, (r,g,b)), ...]          两列色块（大小头那种）
    head_icons : 标题**前面**的图（精灵图 / 蛋图），最多 4 张
    tiles : [(图标路径, [说明行...]), ...]         图标格（说明最多 3 行）
    hits  : [(图标路径, 名字, 首行值, [子行...]), ...]
            名字在左栏，图标塞在**名字下面**那块空白里，子行排在右边
    type_badges : [(图标路径, 文字), ...]          标题行下面的系别球（萌系 / 草系…）
    """
    pil = _pil()
    if not pil:
        raise RuntimeError("没装 Pillow")
    Image, ImageDraw, _ = pil

    colors = _norm_theme(theme)
    sizes = _sizes(int(font_size))
    fonts = _fonts(font_path or find_font(""), sizes)

# ---- 版面：暖纸 + 星夜页头 + 白内容卡（参考 rocom / gamewiki）
    outer = 12
    pad = 30
    x0, x1 = pad, width - pad
    inner = x1 - x0
    lh_row = sizes["正文"] + 17
    box_h = sizes["正文"] + 22
    head_h = sizes["数字"] + 20

    rows = list(rows or [])
    boxes = list(boxes or [])
    tcols = list((table or {}).get("columns") or [])
    titems = list((table or {}).get("items") or [])
    hi = [x for x in (head_icons or []) if x][:4]
    tl = [x for x in (tiles or []) if x]
    hl = [x for x in (hits or []) if x]
    tb = [x for x in (type_badges or []) if x]
    type_ico = max(18, min(30, int(sizes["正文"] * 1.5)))
    type_h = type_ico if tb else 0

    tile_ico = int(tile_icon)
    hi_base = int(head_icon or 64)
    if hi:
        _maxw = int(width * 0.34)
        _fitw = (_maxw - (len(hi) - 1) * 8 - 12) // max(1, len(hi))
        hi_size = max(16, min(hi_base, _fitw))
    else:
        hi_size = hi_base
    hi_w = (len(hi) * hi_size + (len(hi) - 1) * 8 + 12) if hi else 0
    title_block_h = sizes["标题"] + (sizes["次要"] + 8 if subtitle else 0)
    title_h = max(title_block_h, (hi_size + 4) if hi else 0)
    band_pad = 22
    band_h = int(band_pad + title_h + (type_h + 8 if tb else 0) + 20)
    content_top = band_h + 12 + 20

    tile_line = sizes["更小"] + 6
    per_row = max(1, int(tiles_per_row))
    tile_w = inner // per_row
    max_caps = min(3, max((len(x[1]) for x in tl if len(x) > 1 and x[1]), default=0))
    tile_h = (tile_ico + tile_line * max_caps + 18) if tl else 0
    tile_rows = ((len(tl) + per_row - 1) // per_row) if tl else 0

    hit_ico = tile_ico
    key_w = min(inner // 3, max(sizes["次要"] * 4 + 10, round(inner * 0.20)))
    hit_ico = min(hit_ico, key_w - 6)

    def hit_h(item) -> int:
        subs = item[3] if len(item) > 3 and item[3] else []
        count = sum(len(_wrap(pd, sub, fonts["正文"], inner - key_w)) for sub in subs if sub)
        return lh_row + max(hit_ico, count * lh_row) + 10

    probe = Image.new("RGB", (width, 10), colors["背景"])
    pd = ImageDraw.Draw(probe)
    box_cols = 1 if inner < sizes["更小"] * 36 else 2
    bw_box = (inner - 14 * (box_cols - 1)) // box_cols

    def value_lines(item):
        return _wrap(pd, str(item[1]), fonts["正文"], inner - key_w) or [""]


    def _row_h(item) -> int:
        extra = item[2] if len(item) > 2 else None
        if isinstance(extra, dict) and extra.get("boxes"):
            n = len(extra["boxes"])
            return box_h * math.ceil(n / box_cols) + 8
        if len(item) > 1 and item[1] and _divider_label(str(item[1])) is None:
            return lh_row * len(value_lines(item))
        return lh_row

    def measure(_d) -> int:
        y = content_top
        if rows or boxes or titems or tl or hl:
            y += 2
        y += sum(_row_h(x) for x in rows)
        if boxes:
            y += 12 + box_h * math.ceil(len(boxes) / box_cols)
        if tcols or titems:
            y += 14 + head_h + head_h * len(titems)
        if hl:
            y += 14 + sum(hit_h(x) for x in hl)
        if tl:
            y += 14 + tile_h * tile_rows
        y += outer + 24
        return y

    height = measure(pd)

    # 浅色纸纹
    img = _vgrad((width, height), colors["天空顶"], colors["天空底"]).convert("RGBA")
    _tex = _paper_noise(96, 7)
    for _ty in range(0, height, _tex.height):
        for _tx in range(0, width, _tex.width):
            img.alpha_composite(_tex, (_tx, _ty))
    draw = ImageDraw.Draw(img)

    _night_banner(img, band_h)

    # 标题区
    _cy = band_pad
    _half = max(0.0, (hi_size - title_block_h) / 2.0) if hi else 0.0
    _title_y = _cy + _half
    if hi:
        _ix = 30
        for pth in hi:
            ic = _load_icon(pth, hi_size)
            if ic is None:
                continue
            img.paste(ic, (int(_ix), int(_cy)), ic)
            _ix += hi_size + 8
    _tx = 30 + hi_w

    # 右上角标签
    _tag_w = 0
    if tag:
        _tg = _fit(draw, str(tag), fonts["次要"], inner * 0.30)
        _tag_w = int(draw.textlength(_tg, font=fonts["次要"])) + 26
        _tag_h = sizes["次要"] + 16
        _tx1 = width - 30
        draw.rounded_rectangle([_tx1 - _tag_w, 18, _tx1, 18 + _tag_h],
                               radius=_tag_h / 2.0, fill=(255, 248, 222),
                               outline=(255, 255, 255, 190), width=1)
        draw.text((_tx1 - _tag_w + 13, 18 + (_tag_h - sizes["次要"]) / 2.0 - 2),
                  _tg, font=fonts["次要"], fill=colors["金深"])

    _title_lim = width - 30 - _tx - (_tag_w + 12 if tag else 0)
    title_txt = _fit(draw, title, fonts["标题"], max(60, _title_lim))
    draw.text((_tx, _title_y), title_txt, font=fonts["标题"], fill="white")

    if subtitle:
        _st = _fit(draw, subtitle, fonts["次要"], max(40, _title_lim))
        _sy = _title_y + sizes["标题"] + 6
        _sf = _load_font(font_path or find_font(""), sizes["次要"] + 2)
        _sx = _tx
        if "\x01" in _st or "\x02" in _st:
            _cur, _buf = "t", ""
            for _ch in _st:
                if _ch in ("\x01", "\x02"):
                    if _buf:
                        _c0 = ("#E3F0FF" if _cur == "t" else
                               ((130, 255, 194) if _cur == "1" else (255, 182, 166)))
                        draw.text((_sx, _sy), _buf, font=_sf, fill=_c0)
                        _sx += draw.textlength(_buf, font=_sf)
                    _cur, _buf = ("1" if _ch == "\x01" else "2"), ""
                else:
                    _buf += _ch
            if _buf:
                _c0 = ("#E3F0FF" if _cur == "t" else
                       ((130, 255, 194) if _cur == "1" else (255, 182, 166)))
                draw.text((_sx, _sy), _buf, font=_sf, fill=_c0)
        else:
            draw.text((_sx, _sy), _st, font=_sf, fill="#E3F0FF")

    # 系别球行
    if tb:
        _bx = 30
        _by = band_pad + title_h + 6
        for item in tb:
            ipath = item[0] if len(item) > 0 else None
            label = str(item[1]) if len(item) > 1 else ""
            ic = _load_icon(ipath, type_ico) if ipath else None
            if ic is not None:
                img.paste(ic, (int(_bx), int(_by)), ic)
                _bx += type_ico + 6
            if label:
                draw.text((_bx, _by + max(0, (type_ico - sizes["次要"]) // 2)),
                          label, font=fonts["次要"], fill="white")
                _bx += int(draw.textlength(label, font=fonts["次要"])) + 16

    # ---------------- 白色内容卡 ----------------
    body_y = band_h + 12
    draw.rounded_rectangle([outer, body_y, width - outer, height - outer],
                           radius=18, fill=colors["卡片"],
                           outline=colors["边框"], width=1)
    dr = draw
    y = content_top

    def draw_boxes(box_list, top: int) -> None:
        """画一组两列色块（小块头 / 大块头那种）。"""
        bw = bw_box
        for i in range(0, len(box_list), box_cols):
            cy = top + (i // box_cols) * box_h
            for j, box in enumerate(box_list[i:i + box_cols]):
                lbl = box[0] if len(box) > 0 else ""
                txt = box[1] if len(box) > 1 else ""
                col = _to_rgb(box[2]) if len(box) > 2 else colors["强调"]
                bx = x0 + j * (bw + 14)
                # 奶油色块 + 系别色左竖条 + 金色细边
                dr.rounded_rectangle([bx, cy, bx + bw, cy + box_h - 4], 10,
                                     fill=colors["标签底"], outline=colors["边框"], width=1)
                # 左侧色块做成和胶囊同高的「左耳」：贴住上下边、左侧同圆角、右缘平直，
                # 不再是一条悬空的小竖条
                bar_col = col or colors["强调"]
                cap_r = 9
                cap_w = 9
                dr.rounded_rectangle([bx + 1, cy + 1, bx + 1 + cap_w, cy + box_h - 5],
                                     cap_r, fill=bar_col)
                dr.rectangle([bx + 1 + cap_w - 4, cy + 1,
                              bx + 1 + cap_w, cy + box_h - 5], fill=bar_col)
                lw = (dr.textlength(str(lbl), font=fonts["次要"]) + 10
                      if fonts["次要"] else 40)
                dr.text((bx + 15, cy + 6), _fit(dr, lbl, fonts["次要"], bw * 0.4),
                        font=fonts["次要"], fill=bar_col)
                dr.text((bx + lw + 15, cy + 6),
                        _fit(dr, txt, fonts["更小"], bw - lw - 28),
                        font=fonts["更小"], fill=colors["标题"])

    for item in rows:
        k = item[0] if len(item) > 0 else ""
        v = item[1] if len(item) > 1 else ""
        _extra = item[2] if len(item) > 2 else None
        # 行内色块组：(左栏空, 右栏空, {"boxes": [...]}) → 就地画一组框
        # （多阶段每只精灵的「小不点 / 大块头」用这个，样式和蛋数据那两个框一致）
        if isinstance(_extra, dict) and _extra.get("boxes"):
            draw_boxes(_extra["boxes"], y + 4)
            y += _row_h(item)
            continue
        # 行首图标：{"icon": 路径} → 在左边画个小图标，标签文字右移
        _icon_off = 0
        if isinstance(_extra, dict) and _extra.get("icon"):
            _ic = _load_icon(_extra["icon"], 20)
            if _ic is not None:
                img.paste(_ic, (int(x0), int(y + 3)), _ic)
                _icon_off = 24
        # 一行多组「图标 + 数值」：{"facts": [(图标路径, 文字), ...]}
        # 多阶段每只精灵的 星光值 / 回顾值 用这个，图标和数值当整体画，逐行左对齐
        if isinstance(_extra, dict) and _extra.get("facts"):
            _fx = float(x0)
            for _ip, _tx in _extra["facts"]:
                _fic = _load_icon(_ip, 18) if _ip else None
                if _fic is not None:
                    img.paste(_fic, (int(_fx), int(y + 5)), _fic)
                    _fx += 22
                if _tx:
                    dr.text((int(_fx), y + 3), str(_tx), font=fonts["更小"],
                            fill=colors["正文"])
                    _fx += int(dr.textlength(str(_tx), font=fonts["更小"])) + 16
            y += lh_row
            continue
        # 分组标题行：(左栏空, "—— 自学（13）——") → 画成一条带文字的细分割线
        if not k and v:
            _lab = _divider_label(str(v))
            if _lab is not None:
                _mid = (x0 + x1) / 2.0
                _cy = int(y + lh_row / 2)
                if _lab:
                    _lw = dr.textlength(_lab, font=fonts["更小"]) if fonts["更小"] else 0
                    dr.ellipse([x0 + 1, _cy - 3, x0 + 7, _cy + 3], fill=colors["强调"])
                    dr.text((x0 + 13, _cy - sizes["更小"] / 2 - 1), _lab,
                            font=fonts["更小"], fill=colors["金深"])
                    _sx2 = x0 + 13 + _lw + 10
                    if _sx2 < x1:
                        dr.line([(_sx2, _cy), (x1, _cy)], fill=colors["网格线"], width=1)
                else:
                    dr.line([(x0, _cy), (x1, _cy)], fill=colors["网格线"], width=1)
                y += lh_row
                continue
        if k:
            dr.text((x0 + _icon_off, y + 3), _fit(dr, k, fonts["次要"], key_w - 8 - _icon_off),
                    font=fonts["次要"], fill=colors["次要"])
        if v is not None and str(v) != "":
            lines = value_lines(item)
            _vt = lines[0]
            for index, line in enumerate(lines[1:], 1):
                dr.text((x0 + key_w, y + index * lh_row), line,
                        font=fonts["正文"], fill=colors["正文"])
            # ♂ 蓝 / ♀ 红：按符号切段着色，其余仍是正文色
            if "♂" in _vt or "♀" in _vt:
                _cx = x0 + key_w
                for _seg in _split_gender(_vt):
                    _col = (colors["正文"] if _seg[0] == "t"
                            else ((70, 140, 255) if _seg[1] == "♂" else (240, 80, 90)))
                    dr.text((_cx, y), _seg[1], font=fonts["正文"], fill=_col)
                    _cx += dr.textlength(_seg[1], font=fonts["正文"])
            else:
                dr.text((x0 + key_w, y), _vt, font=fonts["正文"], fill=colors["正文"])
        y += _row_h(item)

    if boxes:
        y += 10
        draw_boxes(boxes, y)
        y += box_h * math.ceil(len(boxes) / box_cols)

    if tcols or titems:
        y += 12
        n_num = max(1, len(tcols) - 1 or 3)
        num_area = inner * 0.62
        num_start = x1 - num_area
        right_x = [num_start + num_area * (i + 1) / n_num for i in range(n_num)]

        for i, cname in enumerate(tcols):
            if i == 0:
                dr.text((x0 + 4, y), str(cname), font=fonts["次要"], fill=colors["次要"])
            elif i - 1 < len(right_x):
                dr.text((right_x[i - 1], y), str(cname), font=fonts["次要"],
                        fill=colors["次要"], anchor="ra")
        dr.line([(x0, y + head_h - 10), (x1, y + head_h - 10)],
                fill=colors["网格线"], width=1)
        y += head_h - 4

        for _ri, item in enumerate(titems):
            values = list(item)
            if _ri % 2 == 0:
                dr.rectangle([x0 - 4, y - 2, x1 + 4, y + head_h - 8],
                             fill=(250, 246, 237))
            if values:
                dr.text((x0 + 4, y), _fit(dr, values[0], fonts["名字"], inner * 0.3),
                        font=fonts["名字"], fill=colors["标题"])
            for i, val in enumerate(values[1:len(right_x) + 1]):
                _sv = str(val)
                _mark = _sv[:1] if _sv[:1] in ("\x01", "\x02") else ""
                if _mark:
                    _sv = _sv[1:]
                _col = (colors["强调"] if i == 1 else colors["正文"])
                if _mark == "\x01":
                    _col = (60, 190, 110)          # 绿：比中位价低
                elif _mark == "\x02":
                    _col = (235, 85, 95)           # 红：比中位价高
                dr.text((right_x[i], y), _sv, font=fonts["数字"],
                        fill=_col, anchor="ra")
            y += head_h

    # ---- 每条结果：名字在左栏，图塞在名字下面那块空白里
    if hl:
        y += 12
        for item in hl:
            ipath = item[0] if len(item) > 0 else None
            name = str(item[1]) if len(item) > 1 else ""
            first = str(item[2]) if len(item) > 2 else ""
            subs = [str(x) for x in (item[3] if len(item) > 3 and item[3] else []) if str(x)]
            hh = hit_h(item)
            dr.text((x0, y), _fit(dr, name, fonts["名字"], key_w - 8),
                    font=fonts["名字"], fill=colors["标题"])
            if first:
                dr.text((x0 + key_w, y), _fit(dr, first, fonts["正文"], inner - key_w),
                        font=fonts["正文"], fill=colors["正文"])
            ic = _load_icon(ipath, hit_ico)
            if ic is not None:
                img.paste(ic, (x0, y + lh_row), ic)
            wrapped = [line for sub in subs for line in _wrap(pd, sub, fonts["正文"], inner - key_w)]
            for i, sub in enumerate(wrapped):
                dr.text((x0 + key_w, y + lh_row * (i + 1)),
                        _fit(dr, sub, fonts["正文"], inner - key_w),
                        font=fonts["正文"], fill=colors["正文"])
            y += hh

    # ---- 图标格
    if tl:
        y += 12
        for i, tile in enumerate(tl):
            col = i % per_row
            rw = i // per_row
            tx2 = x0 + col * tile_w
            ty = y + rw * tile_h
            dr.rounded_rectangle([tx2 + 3, ty - 2, tx2 + tile_w - 3, ty + tile_h - 8],
                                 radius=12, fill=(250, 246, 237),
                                 outline=colors["边框"], width=1)
            icon = _load_icon(tile[0] if len(tile) > 0 else None, tile_ico)
            if icon is not None:
                img.paste(icon, (tx2 + (tile_w - tile_ico) // 2, ty), icon)
            caps = [str(c) for c in (tile[1] if len(tile) > 1 and tile[1] else [])][:max_caps]
            cy = ty + tile_ico + 4
            for cap in caps:
                dr.text((tx2 + tile_w // 2, cy),
                        _fit(dr, cap, fonts["更小"], tile_w - 8),
                        font=fonts["更小"], fill=colors["正文"], anchor="ma")
                cy += tile_line

    # 底部版本号水印（画在图片最下方居中，浅灰但看得见）
    if card_version:
        try:
            _vd = ImageDraw.Draw(img)
            _vf = _load_font(font_path or find_font(""), 13)
            _txt = f"v{card_version}"
            _tw = _vd.textlength(_txt, font=_vf)
            _vd.text(((img.width - _tw) / 2, img.height - 24), _txt,
                     font=_vf, fill=colors["次要"])
        except Exception:
            pass
    return _png_bytes(img)

def head_x_advance(head_h: int) -> int:
    return head_h


def render_identify_card(
    head: str,
    hits: Sequence[Dict[str, Any]],
    theme: Any = None,
    font_path: str = "",
    width: int = 700,
    font_size: int = 18,
) -> bytes:
    """身高体重查蛋的结果卡。`hits` 为空时也出一张（写「没有匹配」）。"""
    rows: List[Tuple[str, Any]] = []
    if not hits:
        rows.append(("结果", "没有匹配的精灵蛋"))
        rows.append(("", "可能是输入格式不对，或者这颗蛋不是图鉴里的品种"))
    else:
        rows.append(("可能孵出", f"{len(hits)} 种"))
        for i, h in enumerate(hits, 1):
            nm = h.get("name") or "—"
            rows.append((f"{i}. {nm}", f"{h.get('range') or ''} · {h.get('size') or ''}".strip(" ·")))
            sub = " · ".join(x for x in (f"蛋名 {h.get('egg')}" if h.get("egg") else "",
                                         h.get("groups") or "", h.get("sex") or "") if x)
            if sub:
                rows.append(("", sub))
            if h.get("hw"):
                rows.append(("", h["hw"]))
    return render_card(
        title="身高体重查蛋",
        subtitle=head,
        rows=rows,
        theme=theme,
        font_path=font_path,
        width=width,
        font_size=font_size,
    )

# ---------------------------------------------------------------- 任意文字 → 卡片

#: 分隔符用的字符集
_DIV_CHARS = "-—=_*~━"

_COLSPLIT_RE = re.compile(r"^(\S.*?)\s{2,}(\S.*)$")
_DIV_MID_RE = re.compile(r"^[-—=_*~━]{2,}.*[-—=_*~━]{2,}$")


def _split_columns(line: str):
    """'查询 火花      说明' → ('查询 火花', '说明')；拆不开就 None。"""
    s = str(line or "")
    if not s.strip():
        return None
    m = _COLSPLIT_RE.match(s.strip())
    if not m:
        return None
    return m.group(1).strip(), m.group(2).strip()


def _divider_label(line: str):
    """'———— 在售 3 件 ————' → '在售 3 件'；不是分隔线就 None。"""
    s = str(line or "").strip()
    if not s:
        return None
    core = s.strip(_DIV_CHARS + " ")
    if not core:
        return "" if len(s) >= 3 else None
    if _DIV_MID_RE.match(s):
        return core
    return None


def _wrap(draw, text: str, font, limit: float):
    """保留百分数、数值区间及单位，单个超宽词才拆开。"""
    text = "" if text is None else str(text)
    if font is None or not text:
        return [text]
    out, cur = [], ""
    pattern = r"[-+]?\d+(?:\.\d+)?(?:[~～]\d+(?:\.\d+)?)?(?: ?(?:kg|cm|m|%|％))?|[a-zA-Z_]+|."
    for token in re.findall(pattern, text):
        if draw.textlength(cur + token, font=font) <= limit:
            cur += token
            continue
        if cur.strip():
            out.append(cur.rstrip())
        cur = ""
        for ch in token.lstrip():
            if cur and draw.textlength(cur + ch, font=font) > limit:
                out.append(cur)
                cur = ""
            cur += ch
    if cur:
        out.append(cur)
    return out or [""]


def _norm_theme(theme) -> Dict[str, Tuple[int, int, int]]:
    """把 theme（str 配置 / 已解析的 dict）统一成完整配色表。"""
    colors = {}
    if isinstance(theme, dict) and theme:
        colors = dict(theme)
    else:
        colors = parse_theme(theme if isinstance(theme, str) else None)
    fixed = {}
    for k, default in THEME_DEFAULT.items():
        rgb = _to_rgb(colors.get(k, default)) or _to_rgb(default)
        fixed[k] = rgb
    return fixed


def render_text_card(
    text: str,
    theme=None,
    font_path: str = "",
    width: int = 700,
    font_size: int = 18,
    max_lines: int = 80,
    head_icons: Optional[Sequence[str]] = None,
    tile_icon: int = 64,
    head_icon: int = 0,
    card_version: str = "",
) -> bytes:
    """把一段普通文字画成卡片，返回 PNG bytes。

    认三种行：
      - 第一行当标题（放大、加重）
      - `———— 小节 ————` 当分隔线 + 居中标签
      - `命令<两个以上空格>说明` 拆成两列，左列对齐
    其余按正文折行。行数超过 max_lines 就截断并注明。
    """
    pil = _pil()
    if not pil:
        raise RuntimeError("没装 Pillow")
    Image, ImageDraw, _ = pil

    colors = _norm_theme(theme)
    sizes = _sizes(int(font_size))
    fonts = _fonts(font_path or find_font(""), sizes)

    pad = max(14, round(width * 0.037))
    inner = width - pad * 2
    lh = sizes["正文"] + 12

    raw = str(text or "").replace("\r\n", "\n").replace("\t", "    ").split("\n")
    raw = [x.rstrip() for x in raw]
    while raw and not raw[0].strip():
        raw.pop(0)
    while raw and not raw[-1].strip():
        raw.pop()

    title = None
    body = raw
    if len(raw) > 1 and _divider_label(raw[0]) is None:
        title = raw[0].strip()
        body = raw[1:]

    probe = Image.new("RGB", (width, 10), colors["背景"])
    pd = ImageDraw.Draw(probe)

    # 两列基准：所有能拆的行的左列最大宽度
    max_left = 0.0
    for line in body:
        cols = _split_columns(line)
        if cols and fonts["正文"] is not None:
            try:
                max_left = max(max_left, pd.textlength(cols[0], font=fonts["正文"]))
            except Exception:
                pass
    col_x = min(max_left + 18, inner * 0.62) if max_left else inner * 0.42
    col_x = max(col_x, 60)

    blocks = []
    used = 0
    for line in body:
        if not line.strip():
            blocks.append(("gap", 10))
            continue
        # 遗传卡将实测单位放在第二行，避免 kg 被拆开。
        parent = re.fullmatch(r"([父母] .+?)（([^（）]+(?:kg|m))）", line)
        if parent and "身高" in line and "体重" in line:
            summary = parent[1].replace("　", "   ")
            lines = _wrap(pd, summary, fonts["正文"], inner - 16)
            units = _wrap(pd, parent[2], fonts["次要"], inner - 16)
            blocks.append(("parent", lines, units))
            used += len(lines) + len(units)
            if used > max_lines:
                break
            continue
        dl = _divider_label(line)
        if dl is not None:
            blocks.append(("div", dl))
            used += 0
            continue
        cols = _split_columns(line)
        if cols:
            try:
                left_w = pd.textlength(cols[0], font=fonts["正文"])
            except Exception:
                left_w = 0
            if left_w <= col_x - 6:
                wrapped = _wrap(pd, cols[1], fonts["正文"], inner - col_x)
                blocks.append(("col", cols[0], wrapped))
                used += len(wrapped)
                if used > max_lines:
                    break
                continue
        indent_ch = len(line) - len(line.lstrip())
        ind = min(indent_ch * 3, 24)
        wrapped = _wrap(pd, line.strip(), fonts["正文"], inner - ind)
        blocks.append(("text", ind, wrapped))
        used += len(wrapped)
        if used > max_lines:
            break

    truncated = used > max_lines
    if truncated:
        blocks.append(("text", 0, ["……（后面还有内容，回复里看不全）"]))

    hi = [x for x in (head_icons or []) if x][:4]
    hi_size = max(16, min(int(head_icon or tile_icon), (inner // 2 - len(hi)*8) // len(hi))) if hi else 0
    hi_w = (len(hi) * hi_size + (len(hi) - 1) * 8 + 12) if hi else 0
    title_h = max(sizes["标题"] + 20, (hi_size + 10) if hi else 0)

    # 估高度
    h = pad
    if title or hi:
        title_h += 24
        h += title_h
    for b in blocks:
        if b[0] == "gap":
            h += b[1]
        elif b[0] == "parent":
            h += lh * (len(b[1]) + len(b[2])) + 10
        elif b[0] == "div":
            h += sizes["次要"] + 22
        else:
            h += lh * len(b[2])
    h += max(pad, 38 if card_version else pad)
    h = max(h, pad * 2 + 40)

    img = _vgrad((width, h), colors["天空顶"], colors["天空底"]).convert("RGB")
    _tex = _paper_noise(96, 7)
    for _ty in range(0, h, _tex.height):
        for _tx in range(0, width, _tex.width):
            img.paste(_tex, (_tx, _ty), _tex)
    dr = ImageDraw.Draw(img)
    dr.rounded_rectangle([10, 10, width - 11, h - 11], 18,
                         fill=colors["卡片"], outline=colors["边框"], width=1)

    x0, x1 = pad, width - pad
    y = pad
    if title or hi:
        _night_banner(img, title_h + pad - 12)
    if hi:
        cx = x0
        for pth in hi:
            ic = _load_icon(pth, hi_size)
            if ic is None:
                continue
            img.paste(ic, (cx, y), ic)
            cx += hi_size + 8
    if title:
        dr.text((x0 + hi_w, y), _fit(dr, title, fonts["标题"], max(60, inner - hi_w)),
                font=fonts["标题"], fill="white", stroke_width=1)
    if title or hi:
        y += title_h

    for b in blocks:
        if y > h - pad:
            break
        if b[0] == "gap":
            y += b[1]
        elif b[0] == "parent":
            bottom = y + lh * (len(b[1]) + len(b[2]))
            dr.rounded_rectangle((x0-6, y-2, x1+6, bottom+1), 10, fill=colors["标签底"])
            for part, key in ((b[1], "正文"), (b[2], "次要")):
                for line in part:
                    dr.text((x0+8, y+2), line, font=fonts[key], fill=colors[key])
                    y += lh
            y += 10
        elif b[0] == "div":
            label = b[1]
            cy = y + sizes["次要"] // 2 + 4
            if label:
                tw = dr.textlength(label, font=fonts["次要"])
                _diamond(dr, x0 + 5, cy, 6, colors["强调"])
                dr.text((x0 + 13, cy - sizes["次要"] // 2 - 1), label,
                        font=fonts["次要"], fill=colors["金深"])
                _sx2 = x0 + 13 + tw + 10
                if _sx2 < x1:
                    dr.line([(_sx2, cy), (x1, cy)], fill=colors["网格线"], width=1)
            else:
                dr.line([(x0, cy), (x1, cy)], fill=colors["网格线"], width=1)
            y += sizes["次要"] + 22
        elif b[0] == "col":
            left, wrapped = b[1], b[2]
            dr.text((x0, y), _fit(dr, left, fonts["正文"], col_x - 6),
                    font=fonts["正文"], fill=colors["标题"])
            for w_ in wrapped:
                dr.text((x0 + col_x, y), w_, font=fonts["正文"], fill=colors["正文"])
                y += lh
        else:
            ind, wrapped = b[1], b[2]
            badge = wrapped[0].startswith(("小不点 ", "大块头 ")) if wrapped else False
            if badge:
                dr.rounded_rectangle((x0-7, y-3, x1+7, y+lh*len(wrapped)-5), 9,
                                     fill="#DEF5ED" if wrapped[0].startswith("小") else "#FFF0D1")
            for w_ in wrapped:
                dr.text((x0 + ind, y), w_, font=fonts["正文"], fill=colors["标题" if badge else "正文"])
                y += lh

    # 底部版本号水印（画在图片最下方居中，浅灰但看得见）
    if card_version:
        try:
            _vd = ImageDraw.Draw(img)
            _vf = _load_font(font_path or find_font(""), 13)
            _txt = f"v{card_version}"
            _tw = _vd.textlength(_txt, font=_vf)
            _vd.text(((img.width - _tw) / 2, img.height - 24), _txt,
                     font=_vf, fill=colors["次要"])
        except Exception:
            pass
    return _png_bytes(img)