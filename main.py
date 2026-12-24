"""astrbot_plugin_quote_card —— 语录卡片生成插件（v1.2.0）。

在引用一条消息的状态下发送 /记录语录，生成
「左侧头像 + 右侧文本 + 右下角 --- 用户名」的语录卡片图并发送。

v1.2.0 新增（官方消息资料缓存桥）：
- 监听 QQ 官方群消息事件，把 author.avatar / username / member_nickname
  按 msg_id 缓存（TTL 7 天，上限 6000 条）；/记录语录 时用被引用消息 ID
  查缓存，命中即真实头像与昵称，未命中回退默认头像/昵称/首字渐变。
- render_card 支持 avatar_url 直连头像。
- 工坊 WebUI 显示缓存统计并支持清理。

v1.1.0：样式配置化（尺寸/背景/字体/颜色/渐变过渡/头像淡化/默认头像昵称）、
WebUI 语录工坊（实时预览/保存/语录管理）、/记录语录 可带昵称参数。

依赖：Pillow（AstrBot venv 已内置）。
"""
from __future__ import annotations

import json
import random
import re
import time
import urllib.request
import uuid
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.message import components as Comp
from astrbot.core.star.filter.command import GreedyStr

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
)
DATA_DIR = Path(__file__).resolve().parents[2]
SHOT_DIR = DATA_DIR / "temp"
STORE_DIR = DATA_DIR / "plugin_data" / "astrbot_plugin_quote_card"
STORE_PATH = STORE_DIR / "quotes.json"
PROFILE_CACHE_PATH = STORE_DIR / "profile_cache.json"
PROFILE_TTL = 7 * 86400
PROFILE_MAX = 6000
MAX_TEXT_LEN = 300

DEFAULT_STYLE = {
    "card_width": 800,
    "card_height": 450,
    "avatar_ratio": 0.34,
    "bg_color": "#101014",
    "bg_gradient": "",
    "text_color": "#FFFFFF",
    "sig_color": "#D2D2D6",
    "font_path": "",
    "font_size": 34,
    "font_bold": True,
    "gradient_blend_px": 80,
    "avatar_fade": False,
    "bg_mode": "auto",
    "auto_text_color": True,
}
DEFAULT_AVATAR_CFG = {"default_nickname": "用户", "default_avatar": ""}
DEFAULT_STORE = {"limit": 500}
DEFAULT_PERM = {"mode": "all", "custom_users": []}

INSTANCE: "QuoteCard | None" = None


def _cfg_get(section: str, key: str, default):
    """读取插件配置（兼容 config 未注入的场景）。"""
    try:
        cfg = INSTANCE.config if INSTANCE is not None else None
        if cfg is not None:
            sec = cfg.get(section)
            if isinstance(sec, dict) and sec.get(key) not in (None, ""):
                return sec.get(key)
    except Exception:
        pass
    base = {"style": DEFAULT_STYLE, "avatar": DEFAULT_AVATAR_CFG, "store": DEFAULT_STORE, "perm": DEFAULT_PERM}
    return base[section].get(key, default)


def _clamp(v, lo, hi, default):
    try:
        v = type(default)(float(v))
    except Exception:
        return default
    return max(lo, min(hi, v))


def _style_cfg() -> dict:
    st = dict(DEFAULT_STYLE)
    st["card_width"] = _clamp(_cfg_get("style", "card_width", 800), 480, 1600, 800)
    st["card_height"] = _clamp(_cfg_get("style", "card_height", 450), 320, 1200, 450)
    st["avatar_ratio"] = _clamp(_cfg_get("style", "avatar_ratio", 0.34), 0.2, 0.6, 0.34)
    st["font_size"] = int(_clamp(_cfg_get("style", "font_size", 34), 18, 64, 34))
    st["gradient_blend_px"] = int(_clamp(_cfg_get("style", "gradient_blend_px", 80), 0, 300, 80))
    st["font_bold"] = bool(_cfg_get("style", "font_bold", True))
    st["avatar_fade"] = bool(_cfg_get("style", "avatar_fade", False))
    st["auto_text_color"] = bool(_cfg_get("style", "auto_text_color", True))
    st["bg_mode"] = str(_cfg_get("style", "bg_mode", "auto") or "auto").strip().lower()
    if st["bg_mode"] not in ("auto", "fixed"):
        st["bg_mode"] = "auto"
    for k in ("bg_color", "bg_gradient", "text_color", "sig_color", "font_path"):
        st[k] = str(_cfg_get("style", k, DEFAULT_STYLE[k]) or "")
    return st


def _perm_cfg() -> dict:
    """权限配置：all=所有人可用，admin=仅管理员，custom=管理员+白名单。"""
    mode = str(_cfg_get("perm", "mode", "all") or "all").strip().lower()
    if mode not in ("all", "admin", "custom"):
        mode = "all"
    raw = _cfg_get("perm", "custom_users", [])
    users: list[str] = []
    for u in (raw if isinstance(raw, list) else []):
        u = str(u or "").strip()
        if u and u not in users:
            users.append(u)
    return {"mode": mode, "custom_users": users}


def _perm_deny(event) -> str:
    """返回拒绝文案；空串表示放行。"""
    cfg = _perm_cfg()
    if cfg["mode"] == "all":
        return ""
    try:
        if event.is_admin():
            return ""
        sid = str(event.get_sender_id() or "")
    except Exception:
        return "语录命令仅管理员可用（当前权限模式 admin）。"
    if cfg["mode"] == "custom" and sid and sid in cfg["custom_users"]:
        return ""
    return "语录命令仅管理员可用。" if cfg["mode"] == "admin" else "你没有权限使用语录命令。"


def _avatar_cfg() -> dict:
    return {
        "default_nickname": str(_cfg_get("avatar", "default_nickname", "用户") or "用户"),
        "default_avatar": str(_cfg_get("avatar", "default_avatar", "") or ""),
    }


def _store_limit() -> int:
    return int(_clamp(_cfg_get("store", "limit", 500), 50, 5000, 500))


PLUGIN_FONT_DIR = Path(__file__).resolve().parent / "fonts"


def _find_font(size: int, bold: bool = False, custom: str = "") -> ImageFont.FreeTypeFont:
    """按顺序取字体：用户自定义 > 插件内置 fonts/（可爱字体）> 系统候选。"""
    candidates: list[str] = []
    if custom and Path(custom).exists():
        candidates.append(custom)
    if PLUGIN_FONT_DIR.is_dir():
        for p in sorted(PLUGIN_FONT_DIR.glob("*.ttf")) + \
                sorted(PLUGIN_FONT_DIR.glob("*.ttc")) + \
                sorted(PLUGIN_FONT_DIR.glob("*.otf")):
            candidates.append(str(p))
    candidates.extend(FONT_CANDIDATES)
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _fit_contain(im: Image.Image, w: int, h: int) -> Image.Image:
    """完整显示头像（等比、不裁切不变形），四周用模糊拉伸的主题色补底。"""
    im = ImageOps.exif_transpose(im).convert("RGB")
    scale = min(w / max(1, im.width), h / max(1, im.height))
    nw, nh = max(1, round(im.width * scale)), max(1, round(im.height * scale))
    small = im.resize((nw, nh), Image.LANCZOS)
    canvas = im.resize((w, h), Image.LANCZOS).filter(ImageFilter.GaussianBlur(22))
    # 主体四周渐隐，融入模糊底（避免硬边缘突兀）
    fade = max(6, int(min(nw, nh) * 0.18))
    mask = Image.new("L", (nw, nh), 255)
    md = ImageDraw.Draw(mask)
    for i in range(fade):
        a = int(255 * (i / fade))
        md.line([(i, 0), (i, nh)], fill=a)
        md.line([(nw - 1 - i, 0), (nw - 1 - i, nh)], fill=a)
        md.line([(0, i), (nw, i)], fill=a)
        md.line([(0, nh - 1 - i), (nw, nh - 1 - i)], fill=a)
    small = small.convert("RGBA")
    small.putalpha(mask)
    canvas.paste(small, ((w - nw) // 2, (h - nh) // 2), small)
    return canvas


def _round_img(img: Image.Image, size: int) -> Image.Image:
    """圆形头像（带抗锯齿遮罩）。"""
    im = ImageOps.fit(img.convert("RGBA"), (size, size), Image.LANCZOS)
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)
    im.putalpha(mask)
    return im


# ---- emoji 混排渲染（CJK 字体缺字形时用彩色表情字体补齐） ----
EMOJI_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji-Regular.ttf",
)
_EMOJI_STATE = {"font": None, "tried": False, "cmap": None, "cmap_tried": False}
_EMOJI_IMG_CACHE: dict = {}
_EMOJI_JOINERS = {"\ufe0f", "\u200d", "\u20e3"}


def _emoji_font():
    st = _EMOJI_STATE
    if not st["tried"]:
        st["tried"] = True
        for p in EMOJI_FONT_CANDIDATES:
            try:
                st["font"] = ImageFont.truetype(p, 109)  # Noto 彩色字体固定位图尺寸
                break
            except Exception:
                continue
    return st["font"]


def _emoji_cmap() -> set:
    st = _EMOJI_STATE
    if not st["cmap_tried"]:
        st["cmap_tried"] = True
        try:
            from fontTools.ttLib import TTFont
            f = TTFont(EMOJI_FONT_CANDIDATES[0], fontNumber=0, lazy=True)
            covered: set = set()
            for table in f["cmap"].tables:
                covered.update(table.cmap.keys())
            st["cmap"] = covered
        except Exception:
            st["cmap"] = set()
    return st["cmap"]


def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    if ch in _EMOJI_JOINERS:
        return True
    interesting = (cp >= 0x1F000 or cp in (0xA9, 0xAE)
                   or 0x2600 <= cp <= 0x27BF or 0x2B00 <= cp <= 0x2BFF)
    if not interesting:
        return False
    cmap = _emoji_cmap()
    if cmap:
        return cp in cmap
    return cp >= 0x1F000


def _split_runs(text: str) -> list[tuple[str, bool]]:
    """把文本切成 (片段, 是否表情) 序列，便于混排测量与绘制。"""
    runs: list[tuple[str, bool]] = []
    cur, cur_emo = "", None
    for ch in str(text or ""):
        emo = _is_emoji(ch)
        if cur_emo is None or emo == cur_emo:
            cur += ch
            cur_emo = emo
        else:
            runs.append((cur, bool(cur_emo)))
            cur, cur_emo = ch, emo
    if cur:
        runs.append((cur, bool(cur_emo)))
    return runs


def _emoji_image(run: str, px: int) -> Image.Image | None:
    """把 emoji 片段按 109px 位图渲染后缩放到目标高度（带缓存）。"""
    key = (run, px)
    cached = _EMOJI_IMG_CACHE.get(key)
    if cached is not None:
        return cached
    ef = _emoji_font()
    if ef is None:
        return None
    try:
        tmp = Image.new("RGBA", (int(109 * len(run)) + 60, 170), (0, 0, 0, 0))
        ImageDraw.Draw(tmp).text((30, 25), run, font=ef, embedded_color=True)
        bbox = tmp.getbbox()
        if not bbox:
            return None
        crop = tmp.crop(bbox)
        scale = px / max(1, crop.height)
        out = crop.resize((max(1, round(crop.width * scale)),
                           max(1, round(crop.height * scale))), Image.LANCZOS)
    except Exception:
        return None
    if len(_EMOJI_IMG_CACHE) > 300:
        _EMOJI_IMG_CACHE.clear()
    _EMOJI_IMG_CACHE[key] = out
    return out


def _runs_width(runs: list[tuple[str, bool]], font, emoji_px: int) -> float:
    total = 0.0
    for seg, emo in runs:
        img = _emoji_image(seg, emoji_px) if emo else None
        total += img.width if img else font.getlength(seg)
    return total


def _draw_mixed(card: Image.Image, xy, runs: list[tuple[str, bool]],
                font, fill, emoji_px: int) -> None:
    """混排绘制：文本走 CJK 字体，emoji 走彩色表情字体，y 以字体顶部为基准。"""
    draw = ImageDraw.Draw(card)
    x, y = xy
    for seg, emo in runs:
        img = _emoji_image(seg, emoji_px) if emo else None
        if img:
            dy = y + (font.size - img.height) // 2 + int(font.size * 0.10)
            card.paste(img, (int(x), int(dy)), img)
            x += img.width
        else:
            draw.text((x, y), seg, font=font, fill=fill)
            x += draw.textlength(seg, font=font)


def _wrap_cjk(text: str, font: ImageFont.FreeTypeFont, max_w: int,
              emoji_px: int = 0) -> list[str]:
    """按混排宽度换行（emoji 片段按彩色字体渲染宽度计算）。"""
    if emoji_px <= 0:
        emoji_px = int(font.size * 1.08)
    lines: list[str] = []
    for raw in text.splitlines() or [""]:
        raw = raw.strip()
        if not raw:
            lines.append("")
            continue
        cur, cur_w = "", 0.0
        for seg, emo in _split_runs(raw):
            if emo:
                img = _emoji_image(seg, emoji_px)
                w = img.width if img else font.getlength(seg)
                if cur and cur_w + w > max_w:
                    lines.append(cur)
                    cur, cur_w = seg, w
                else:
                    cur += seg
                    cur_w += w
                continue
            # 文本 run 按字符细分断行，避免整句超宽溢出
            for ch in seg:
                cw = font.getlength(ch)
                if cur and cur_w + cw > max_w:
                    lines.append(cur)
                    cur, cur_w = ch, cw
                else:
                    cur += ch
                    cur_w += cw
        if cur:
            lines.append(cur)
    return lines


def _fit_font(text: str, max_w: int, max_h: int, style: dict) -> ImageFont.FreeTypeFont:
    size = int(style.get("font_size", 34))
    floor = max(22, int(size * 0.55))
    while size >= floor:
        font = _find_font(size, bold=bool(style.get("font_bold")), custom=style.get("font_path", ""))
        epx = int(font.size * 1.08)
        lines = _wrap_cjk(text, font, max_w, epx)
        line_h = int(size * 1.55)
        if len(lines) * line_h <= max_h and all(
                _runs_width(_split_runs(x), font, epx) <= max_w for x in lines):
            return font
        size -= 2
    return _find_font(floor, custom=style.get("font_path", ""))


def _hex_rgb(color: str, fallback: tuple) -> tuple:
    try:
        c = str(color or "").strip().lstrip("#")
        if re.match(r"^[0-9a-fA-F]{6}$", c or ""):
            return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        pass
    return fallback


def _gradient_bg(w: int, h: int, top: tuple, bottom: tuple) -> Image.Image:
    im = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(im)
    for i in range(h):
        t = i / max(1, h - 1)
        c = tuple(int(top[k] + (bottom[k] - top[k]) * t) for k in range(3))
        d.line([(0, i), (w, i)], fill=c)
    return im


def _initial_avatar(nickname: str, w: int, h: int) -> Image.Image:
    im = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(im)
    top, bottom = (96, 110, 145), (150, 130, 170)
    for i in range(h):
        t = i / max(1, h - 1)
        c = tuple(int(top[k] + (bottom[k] - top[k]) * t) for k in range(3))
        d.line([(0, i), (w, i)], fill=c)
    ch = (nickname or "?").strip()[:1] or "?"
    font = _find_font(int(h * 0.45), bold=True)
    d.text((w / 2, h / 2), ch, font=font, fill=(255, 255, 255), anchor="mm")
    return im


def _load_avatar_image(spec: str) -> Image.Image | None:
    """加载原头像：只做 EXIF 校正与 RGB 转换，不缩放、不裁切、不变形。"""
    spec = str(spec or "").strip()
    if not spec:
        return None
    try:
        if spec.startswith(("http://", "https://")):
            with urllib.request.urlopen(spec, timeout=8) as resp:
                data = resp.read()
            im = Image.open(BytesIO(data))
        else:
            im = Image.open(spec)
        return ImageOps.exif_transpose(im).convert("RGB")
    except Exception as e:
        logger.warning(f"[quote_card] 头像加载失败: {e}")
        return None


def _qq_avatar(sender_id) -> Image.Image | None:
    sid = str(sender_id or "").strip()
    if not sid or not sid.isdigit():
        return None
    for host in ("q1.qlogo.cn", "q2.qlogo.cn", "q3.qlogo.cn"):
        try:
            with urllib.request.urlopen(f"https://{host}/g?b=qq&nk={sid}&s=640", timeout=6) as resp:
                im = Image.open(BytesIO(resp.read()))
            return ImageOps.exif_transpose(im).convert("RGB")
        except Exception:
            continue
    return None


def _apply_avatar_fade(avatar: Image.Image) -> Image.Image:
    """头像左实右虚的整体淡化（保留 RGBA，供后续羽化与 alpha 合成）。"""
    w, h = avatar.size
    mask = Image.new("L", (w, h), 255)
    md = ImageDraw.Draw(mask)
    for i in range(w):
        a = int(255 * (1 - i / max(1, w - 1) * 0.75))
        md.line([(i, 0), (i, h)], fill=max(60, a))
    avatar = avatar.convert("RGBA")
    avatar.putalpha(mask)
    return avatar


def _feather_right(avatar: Image.Image, feather_px: int) -> Image.Image:
    """头像右缘 alpha 线性降到 0，消除与背景相接的硬边界。"""
    feather_px = max(0, min(int(feather_px), avatar.width - 12))
    if feather_px <= 0:
        return avatar
    avatar = avatar.convert("RGBA")
    w, h = avatar.size
    ramp = Image.new("L", (w, h), 255)
    rd = ImageDraw.Draw(ramp)
    x0 = w - feather_px
    for i in range(feather_px):
        a = int(255 * (1 - (i + 1) / feather_px))
        rd.line([(x0 + i, 0), (x0 + i, h)], fill=a)
    alpha = ImageChops.multiply(avatar.split()[3], ramp)
    avatar.putalpha(alpha)
    return avatar


def _luminance(rgb: tuple) -> float:
    r, g, b = (x / 255 for x in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _dominant_rgb(img: Image.Image) -> tuple:
    """取头像主色（偏饱和、偏亮的像素）。"""
    try:
        small = img.convert("RGB").resize((8, 8))
        px = list(small.getdata())
        return max(px, key=lambda c: (max(c) - min(c)) + sum(c) / 1200)
    except Exception:
        return (90, 90, 110)


def _truncate_lines(text: str, font, max_w: int, max_lines: int, emoji_px: int) -> list[str]:
    lines = _wrap_cjk(text, font, max_w, emoji_px)
    if len(lines) <= max_lines:
        return lines
    kept = lines[:max_lines]
    last = kept[-1]
    while last and _runs_width(_split_runs(last + "…"), font, emoji_px) > max_w:
        last = last[:-1]
    kept[-1] = last + "…"
    return kept


def norm_nick(t) -> str:
    return re.sub(r"\s+", "", str(t or "")).lower()


def _at_targets(event) -> list[str]:
    """提取命令消息里 @ 的目标 ID（QQ 数字号或平台 openid）。"""
    ids: list[str] = []
    try:
        for comp in (event.get_messages() or []):
            qq = getattr(comp, "qq", None)
            s = str(qq).strip() if qq is not None else ""
            if s and s not in ids:
                ids.append(s)
    except Exception:
        pass
    return ids


def _match_user_quotes(entries: list[dict], q: str, at_ids: list[str]) -> dict[str, list[dict]]:
    """按 @ 目标（sender_id 直配 / openid→缓存昵称）与模糊昵称匹配语录。"""
    matched: dict[str, list[dict]] = {}

    def _put(nick, e: dict) -> None:
        matched.setdefault(str(e.get("nickname") or "匿名"), []).append(e)

    for aid in at_ids:
        hit = False
        for e in entries:
            if str(e.get("sender_id") or "") == aid:
                _put(e.get("nickname"), e)
                hit = True
        if hit:
            continue
        info = _cache_get(aid)
        if info:
            nick = (info.get("member_nickname") or info.get("username") or "").strip()
            if nick:
                n = norm_nick(nick)
                for e in entries:
                    en = norm_nick(e.get("nickname"))
                    if en and (en == n or n in en or (len(en) >= 2 and en in n)):
                        _put(nick, e)
    if not matched and q:
        for e in entries:
            en = norm_nick(e.get("nickname"))
            if en and (en == q or q in en or (len(en) >= 2 and en in q)):
                _put(e.get("nickname"), e)
    return matched


def render_digest_card(rows: list[tuple[int, dict]], nick: str, page: int, pages: int,
                       out_path: Path, style: dict | None = None) -> Path:
    """汇总图：单张图片内展示同一用户的多条语录（翻页由命令层控制）。"""
    st = {**_style_cfg(), **(style or {})}
    W = int(st["card_width"]); H = int(st["card_height"])
    bg_rgb = _hex_rgb(st["bg_color"], (16, 16, 20))
    grad_rgb = _hex_rgb(st.get("bg_gradient"), bg_rgb) if st.get("bg_gradient") else bg_rgb
    text_rgb = _hex_rgb(st["text_color"], (255, 255, 255))
    sig_rgb = _hex_rgb(st["sig_color"], (210, 210, 214))
    card = _gradient_bg(W, H, bg_rgb, grad_rgb)
    draw = ImageDraw.Draw(card)
    tx0, tx1 = int(W * 0.06), W - int(W * 0.06)
    max_w = tx1 - tx0
    # 头部：圆形头像 + 标题
    av_size = max(30, int(H * 0.082))
    av_x, av_y = tx0, int(H * 0.03)
    av_url = next((str(q.get("avatar") or "") for _, q in rows if q.get("avatar")), "")
    t_x = tx0
    if av_url:
        av_img = _load_avatar_image(av_url)
        if av_img is not None:
            rim = _round_img(av_img, av_size)
            card.paste(rim, (av_x, av_y), rim)
            t_x = av_x + av_size + int(W * 0.018)
    tfont = _find_font(max(20, int(H * 0.05)), bold=bool(st.get("font_bold")))
    draw.text((t_x, int(H * 0.035)), f"{nick[:14]} 的语录", font=tfont, fill=text_rgb)
    pfont = _find_font(max(14, int(H * 0.038)))
    draw.text((tx1, int(H * 0.05)), f"{page}/{pages}", font=pfont, fill=sig_rgb, anchor="ra")
    draw.line([(tx0, int(H * 0.105)), (tx1, int(H * 0.105))], fill=sig_rgb, width=2)
    top, bottom = int(H * 0.135), int(H * 0.85)
    n = max(1, len(rows))
    row_h = (bottom - top) / n
    bsize = max(15, min(int(H * 0.041), int(row_h * 0.40)))
    bfont = _find_font(bsize, bold=bool(st.get("font_bold")))
    epx = int(bsize * 1.08)
    sfont = _find_font(max(13, int(bsize * 0.72)))
    max_lines = 3 if H >= 560 else 2
    for i, (gidx, q) in enumerate(rows):
        y0 = int(top + i * row_h)
        ym = int(top + (i + 1) * row_h)
        num = f"{gidx}."
        num_w = sfont.getlength(num) + 6
        draw.text((tx0, y0 + int(row_h * 0.1)), num, font=sfont, fill=sig_rgb)
        lines = _truncate_lines(str(q.get("text") or "（空）"), bfont,
                                max_w - num_w, max_lines, epx)
        y = y0 + int(row_h * 0.08)
        for ln in lines:
            _draw_mixed(card, (tx0 + num_w, y), _split_runs(ln), bfont, text_rgb, epx)
            y += int(bsize * 1.42)
        if i < n - 1:
            draw.line([(tx0, ym), (tx1, ym)],
                      fill=tuple(int(c * 0.55) for c in sig_rgb), width=1)
    draw.text((tx1, int(H * 0.9)), f"—— {nick[:14]}", font=sfont, fill=sig_rgb, anchor="ra")
    draw.text((int(W * 0.06), int(H * 0.9)), "翻页：/全部语录 用户名 页码",
              font=sfont, fill=sig_rgb)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    card.save(out_path, format="PNG")
    return out_path


def render_card(text: str, nickname: str, sender_id, out_path: Path,
                style: dict | None = None, avatar_cfg: dict | None = None,
                avatar_url: str | None = None,
                content_image: bytes | None = None) -> Path:
    """渲染语录卡片。style/avatar_cfg 为覆盖项；avatar_url 优先级最高的头像来源。"""
    st = {**_style_cfg(), **(style or {})}
    av = {**_avatar_cfg(), **(avatar_cfg or {})}
    text = (text or "").strip()[:MAX_TEXT_LEN] or "（空）"
    nickname = (nickname or "").strip() or av.get("default_nickname", "用户")

    W_cfg = int(st["card_width"]); H = int(st["card_height"])
    bg_rgb = _hex_rgb(st["bg_color"], (16, 16, 20))
    grad_rgb = _hex_rgb(st.get("bg_gradient"), bg_rgb) if st.get("bg_gradient") else bg_rgb
    text_rgb = _hex_rgb(st["text_color"], (255, 255, 255))
    sig_rgb = _hex_rgb(st["sig_color"], (210, 210, 214))

    avatar = None
    if avatar_url:
        avatar = _load_avatar_image(avatar_url)
    if avatar is None:
        avatar = _qq_avatar(sender_id)
    if avatar is None:
        avatar = _load_avatar_image(av.get("default_avatar"))

    # 背景随头像主题色 + 文字自动适配对比度（bg_mode=auto 且有真实头像时）
    if str(st.get("bg_mode") or "auto") == "auto" and avatar is not None:
        dom = _dominant_rgb(avatar)
        bg_rgb = tuple(int(c * 0.34) for c in dom)
        grad_rgb = tuple(int(c * 0.58) for c in dom)
        if st.get("auto_text_color", True):
            mid = tuple((a + b) // 2 for a, b in zip(bg_rgb, grad_rgb))
            if _luminance(mid) > 0.55:
                text_rgb, sig_rgb = (26, 26, 30), (92, 92, 100)
            else:
                text_rgb, sig_rgb = (255, 255, 255), (212, 212, 218)

    # 头像拼贴显示：按卡片高度等比撑满（不裁切不拉伸），超宽图按宽度上限
    nw, nh = 0, 0
    if avatar is not None:
        scale = H / max(1, avatar.height)
        scale = min(scale, int(W_cfg * 0.75) / max(1, avatar.width))
        nw, nh = max(1, round(avatar.width * scale)), max(1, round(avatar.height * scale))
        if (nw, nh) != avatar.size:
            avatar = avatar.resize((nw, nh), Image.LANCZOS)

    # 右侧文字区随头像等比拉长，卡片宽度自适应
    text_zone = max(int(H * 1.38), int(W_cfg * 0.55))
    W = (nw + int(H * 0.05) + text_zone + int(H * 0.08)) if avatar is not None else W_cfg
    W = max(W, int(W_cfg * 0.9))
    card = _gradient_bg(W, H, bg_rgb, grad_rgb)

    if avatar is not None:
        ax, ay = 0, max(0, (H - nh) // 2)
        # 左/上/下三边齐边拼贴；仅右缘 8% 轻渐隐与文字区自然衔接
        fade = max(6, int(nw * 0.08))
        mask = Image.new("L", (nw, nh), 255)
        md = ImageDraw.Draw(mask)
        for i in range(fade):
            a = int(255 * (i / fade) ** 1.6)
            md.line([(nw - 1 - i, 0), (nw - 1 - i, nh)], fill=a)
        av_rgba = avatar.convert("RGBA")
        av_rgba.putalpha(mask)
        card.paste(av_rgba, (ax, ay), av_rgba)
        tx0 = nw + int(H * 0.05)
    else:
        tx0 = int(H * 0.06)
    tx1 = W - int(H * 0.08)
    max_w = tx1 - tx0
    cx = (tx0 + tx1) / 2
    # 字号随头像大小等比放大，保持观感匹配
    st = {**st, "font_size": max(int(st.get("font_size") or 34), int(H * 0.098))}
    show_image = False
    if content_image:
        try:
            cimg = Image.open(BytesIO(content_image)).convert("RGBA")
            scale = min(max_w * 0.92 / max(1, cimg.width),
                        H * 0.55 / max(1, cimg.height))
            nw, nh = max(1, int(cimg.width * scale)), max(1, int(cimg.height * scale))
            if (nw, nh) != cimg.size:
                cimg = cimg.resize((nw, nh), Image.LANCZOS)
            card.paste(cimg, (int(cx - nw / 2), int(H / 2 - nh / 2 - H * 0.02)), cimg)
            show_image = True
        except Exception as e:
            logger.debug(f"[quote_card] 表情包渲染失败: {e}")
    if not show_image:
        font = _fit_font(text, max_w, int(H * 0.84), st)
        epx = int(font.size * 1.08)
        lines = _wrap_cjk(text, font, max_w, epx)
        line_h = int(font.size * 1.55)
        y = max(int(H * 0.06), (H - len(lines) * line_h) // 2 - int(font.size * 0.3))
        for line in lines:
            runs = _split_runs(line)
            w = _runs_width(runs, font, epx)
            _draw_mixed(card, (cx - w / 2, y), runs, font, text_rgb, epx)
            y += line_h

    sig = "--- " + (nickname[:14] + "…" if len(nickname) > 15 else nickname)
    sig_font = _find_font(max(16, int(H * 0.053)))
    sig_runs = _split_runs(sig)
    sw = _runs_width(sig_runs, sig_font, int(sig_font.size * 1.05))
    _draw_mixed(card, (W - int(W * 0.033) - sw, H - int(H * 0.089)),
                sig_runs, sig_font, sig_rgb, int(sig_font.size * 1.05))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    card.save(out_path, format="PNG")
    return out_path


def _reply_of(event: AstrMessageEvent) -> Comp.Reply | None:
    for comp in event.get_messages():
        if isinstance(comp, Comp.Reply):
            return comp
    return None


def _quoted_text(reply: Comp.Reply) -> str:
    text = (reply.message_str or reply.text or "").strip()
    if text:
        return text
    parts: list[str] = []
    for comp in (reply.chain or []):
        if isinstance(comp, Comp.Plain):
            parts.append(comp.text or "")
        elif isinstance(comp, Comp.Image):
            parts.append("[图片]")
    return " ".join(p.strip() for p in parts if p.strip()).strip()


def _load_store() -> list[dict]:
    try:
        data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_store(entries: list[dict]) -> None:
    try:
        STORE_DIR.mkdir(parents=True, exist_ok=True)
        STORE_PATH.write_text(json.dumps(entries[-_store_limit():], ensure_ascii=False, indent=1),
                              encoding="utf-8")
    except Exception as e:
        logger.warning(f"[quote_card] 存储语录失败: {e}")


def _cleanup_shots(keep: int = 50) -> None:
    try:
        shots = sorted(SHOT_DIR.glob("quote_card_*.png"), key=lambda p: p.stat().st_mtime)
        for p in shots[:-keep]:
            p.unlink(missing_ok=True)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 官方消息资料缓存桥（msg_id -> avatar/username/member_nickname）
# --------------------------------------------------------------------------- #
_CACHE_STATS = {"hits": 0, "misses": 0, "captured": 0, "last_at": None}
_CACHE_LAST_SAVE = 0.0


_CACHE_MEM: dict | None = None


def _cache_load() -> tuple[dict, dict]:
    """返回进程内共享的缓存字典（首次从文件加载，之后内存为权威数据源）。"""
    global _CACHE_MEM
    if _CACHE_MEM is None:
        profiles, stats = {}, {}
        try:
            data = json.loads(PROFILE_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                profiles = data.get("profiles") or {}
                stats = data.get("stats") or {}
        except Exception:
            pass
        _CACHE_MEM = {"profiles": profiles, "stats": stats}
    return _CACHE_MEM["profiles"], _CACHE_MEM["stats"]


def _cache_save(profiles: dict, stats: dict) -> None:
    try:
        STORE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = PROFILE_CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"profiles": profiles, "stats": stats},
                                  ensure_ascii=False), encoding="utf-8")
        tmp.replace(PROFILE_CACHE_PATH)
    except Exception as e:
        logger.debug(f"[quote_card] 资料缓存写盘失败: {e}")


def _cache_put(msg_id: str, info: dict, alias_ids: list[str] | None = None) -> bool:
    """写入/更新一条资料缓存（msg_id 与别名如 msg_idx 均指向同一资料）。"""
    global _CACHE_LAST_SAVE
    if not msg_id or not isinstance(info, dict):
        return False
    info = {k: info.get(k) for k in ("avatar", "username", "member_nickname",
                                     "content", "group", "att") if info.get(k)}
    if not info:
        return False
    profiles, stats = _cache_load()
    keys = [msg_id] + [a for a in (alias_ids or []) if a and a != msg_id]
    now_ts = round(time.time(), 3)
    for key in keys:
        if key in profiles:
            profiles[key].update({**profiles[key], **info, "ts": now_ts})
        else:
            profiles[key] = {**info, "ts": now_ts}
            stats["captured"] = int(stats.get("captured") or 0) + 1
    stats["last_at"] = now_ts
    # 原地淘汰（profiles 是进程级共享字典，必须原地修改，未写盘也不丢数据）
    cutoff = time.time() - PROFILE_TTL
    stale = [k for k, v in profiles.items()
             if not isinstance(v, dict) or v.get("ts", 0) < cutoff]
    for k in stale:
        profiles.pop(k, None)
    if len(profiles) > PROFILE_MAX:
        keep = sorted(profiles.items(), key=lambda kv: kv[1].get("ts", 0))[-PROFILE_MAX:]
        profiles.clear()
        profiles.update(dict(keep))
    now = time.time()
    if now - _CACHE_LAST_SAVE >= 30 or len(profiles) % 25 == 0:
        _cache_save(profiles, stats)
        _CACHE_LAST_SAVE = now
    return True


def _cache_get(msg_id: str) -> dict | None:
    profiles, stats = _cache_load()
    info = profiles.get(str(msg_id or ""))
    now = time.time()
    if info and isinstance(info, dict) and info.get("ts", 0) >= now - PROFILE_TTL:
        stats["hits"] = int(stats.get("hits") or 0) + 1
        _cache_save(profiles, stats)
        return info
    stats["misses"] = int(stats.get("misses") or 0) + 1
    _cache_save(profiles, stats)
    return None


def _extract_official_payload(event: AstrMessageEvent) -> dict | None:
    """从 qq_official 事件的原始 payload 里提取完整 data（含 author/message_scene）。"""
    try:
        if event.get_platform_name() not in ("qqofficial", "qq_official"):
            return None
        raw = getattr(event.message_obj, "raw_message", None)
        data = None
        for attr in ("msg", "message"):
            obj = getattr(raw, attr, None)
            d = getattr(obj, "raw_data", None) if obj is not None else None
            if isinstance(d, dict) and "author" in d:
                data = d
                break
        if data is None and isinstance(getattr(raw, "raw_data", None), dict):
            data = raw.raw_data
        return data if isinstance(data, dict) else None
    except Exception:
        return None


_FACE_TAG_RE = re.compile(r"<faceType=[^>]*>|<@[A-Za-z0-9]+>|\[表情\]")


def _norm_text(t: str) -> str:
    """匹配用归一化：去掉表情标记、@ 标记与全部空白。"""
    return re.sub(r"\s+", "", _FACE_TAG_RE.sub("", str(t or "")))


def _cache_find_by_content(group: str, text: str, window: float = 6 * 3600) -> dict | None:
    """官方引用不带消息 ID：按 群 + 内容(容忍包含关系) + 时间窗 匹配最近一条。"""
    profiles, stats = _cache_load()
    norm = _norm_text(text)
    if not norm:
        stats["misses"] = int(stats.get("misses") or 0) + 1
        _cache_save(profiles, stats)
        return None
    now = time.time()
    best = None
    for info in profiles.values():
        if not isinstance(info, dict) or info.get("ts", 0) < now - window:
            continue
        if group and info.get("group") and info.get("group") != group:
            continue
        c = _norm_text(info.get("content"))
        if not c:
            continue
        if c == norm or (len(c) >= 6 and (c in norm or norm in c)):
            if best is None or info.get("ts", 0) > best.get("ts", 0):
                best = info
    if best:
        stats["hits"] = int(stats.get("hits") or 0) + 1
        _cache_save(profiles, stats)
        return best
    stats["misses"] = int(stats.get("misses") or 0) + 1
    _cache_save(profiles, stats)
    return None


def _quote_candidate_ids(event: AstrMessageEvent) -> tuple[list[str], str, list[str], list[str]]:
    """从原始引用元素提取候选 ID、附件文件名/URL，并返回调试 dump。

    注意：msg_idx 每次投递都会变化，引用方客户端看到的 idx 与机器人收到的
    通常不同；附件文件名（文件哈希）才是跨投递稳定的匹配键。
    """
    keys: list[str] = []
    att_files: list[str] = []
    att_urls: list[str] = []
    dump = ""
    try:
        raw = getattr(event.message_obj, "raw_message", None)
        els = getattr(raw, "msg_elements", None)
        el = els[0] if isinstance(els, list) and els else None
        if isinstance(el, dict):
            dump = json.dumps(el, ensure_ascii=False)[:600]
        elif el is not None:
            dump = str(getattr(el, "__dict__", el))[:600]

        def _add(v) -> None:
            v = str(v or "").strip()
            if v and v not in keys:
                keys.append(v)

        if isinstance(el, dict):
            for k in ("id", "message_id", "msg_idx", "msg_id", "message_seq"):
                _add(el.get(k))
            exts = el.get("ext") or []
            if isinstance(exts, list):
                for ext in exts:
                    if isinstance(ext, str) and ext.startswith("msg_idx="):
                        _add(ext.split("=", 1)[1])
            for k in ("message_reference", "reference"):
                sub = el.get(k)
                if isinstance(sub, dict):
                    _add(sub.get("message_id"))
                    _add(sub.get("msg_idx"))
            for a in (el.get("attachments") or []):
                if isinstance(a, dict):
                    fn = str(a.get("filename") or "").strip()
                    if fn and fn not in att_files:
                        att_files.append(fn)
                    url = str(a.get("url") or "").strip()
                    if url and url not in att_urls:
                        att_urls.append(url)
        elif el is not None:
            for k in ("id", "message_id", "msg_idx", "msg_id", "message_seq"):
                _add(getattr(el, k, None))
        ref = getattr(raw, "message_reference", None)
        refd = getattr(ref, "__dict__", None) if ref is not None else None
        if refd:
            dump += " ;ref=" + json.dumps(refd, ensure_ascii=False, default=str)[:300]
            _add(refd.get("message_id"))
            _add(refd.get("msg_idx"))
    except Exception:
        pass
    return keys, dump, att_files, att_urls


def _cache_find_by_attachment(group: str, files: list[str],
                              window: float = 6 * 3600) -> dict | None:
    """按附件文件名（文件哈希，跨投递稳定）匹配最近一条缓存。"""
    profiles, stats = _cache_load()
    want = [f for f in {str(x or "").strip() for x in (files or [])} if f]
    if not want:
        stats["misses"] = int(stats.get("misses") or 0) + 1
        return None
    now = time.time()
    best = None
    for info in profiles.values():
        if not isinstance(info, dict) or info.get("ts", 0) < now - window:
            continue
        if group and info.get("group") and info.get("group") != group:
            continue
        att = str(info.get("att") or "")
        if att and any(f in att.split(",") for f in want):
            if best is None or info.get("ts", 0) > best.get("ts", 0):
                best = info
    if best:
        stats["hits"] = int(stats.get("hits") or 0) + 1
    else:
        stats["misses"] = int(stats.get("misses") or 0) + 1
    return best


def flush_profile_cache() -> None:
    """把内存中的资料缓存强制写盘（卸载/重启时调用，防丢失）。"""
    global _CACHE_LAST_SAVE
    if _CACHE_MEM is not None:
        _cache_save(_CACHE_MEM["profiles"], _CACHE_MEM["stats"])
        _CACHE_LAST_SAVE = time.time()


def _cache_stats_snapshot() -> dict:
    profiles, stats = _cache_load()
    out = dict(stats or {})
    out["entries"] = len(profiles)
    return out


@register("quote_card", "nasiecyo", "语录卡片：引用消息生成左头像右文本语录图", "1.3.6")
class QuoteCard(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config
        global INSTANCE
        INSTANCE = self
        self._register_console(context)

    def _register_console(self, context) -> None:
        try:
            import importlib.util
            import sys
            spec = importlib.util.spec_from_file_location(
                "quote_card_console", Path(__file__).with_name("console_api.py"))
            mod = importlib.util.module_from_spec(spec)
            sys.modules["quote_card_console"] = mod
            spec.loader.exec_module(mod)
            mod.register(context, sys.modules[__name__])
        except Exception as e:
            logger.warning(f"[quote_card] WebUI 语录工坊注册失败: {e}")

    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE | filter.EventMessageType.PRIVATE_MESSAGE,
        priority=100,
    )
    async def capture_official_profiles(self, event: AstrMessageEvent):
        """官方消息资料缓存桥：把 qq_official 事件的 author 资料按 msg_id / msg_idx 缓存。"""
        try:
            if event.get_platform_name() not in ("qqofficial", "qq_official"):
                return
            data = _extract_official_payload(event)
            if not data:
                logger.debug("[quote_card] 捕获跳过：未找到官方原始 payload "
                             f"(mid={event.message_obj.message_id})")
                return
            author = data.get("author") or {}
            info = {
                "avatar": author.get("avatar") or "",
                "username": author.get("username") or "",
                "member_nickname": author.get("member_nickname") or "",
            }
            mid = str(data.get("id") or event.message_obj.message_id or "")
            info["content"] = (data.get("content") or "")[:150]
            info["group"] = (data.get("group_openid")
                             or event.message_obj.group_id or "")
            # 附件文件名（图片/表情包的文件哈希，跨投递稳定，引用匹配的关键键）
            atts: list[str] = []
            for a in (data.get("attachments") or []):
                if isinstance(a, dict) and a.get("filename"):
                    fn = str(a["filename"])
                    if fn not in atts:
                        atts.append(fn)
            if atts:
                info["att"] = ",".join(atts)[:400]
            # 引用回复使用 msg_idx（REFIDX 形式），提取为别名一起缓存
            alias_ids: list[str] = []
            scene = data.get("message_scene") or {}
            for ext in (scene.get("ext") or []):
                if isinstance(ext, str) and ext.startswith("msg_idx="):
                    alias_ids.append(ext.split("=", 1)[1])
            for oid in (author.get("member_openid"), author.get("user_openid"),
                        author.get("id")):
                oid = str(oid or "").strip()
                if oid and oid not in alias_ids:
                    alias_ids.append(oid)
            if any([info.get("avatar"), info.get("username"),
                    info.get("member_nickname"), info.get("content"),
                    info.get("att")]):
                _cache_put(mid, info, alias_ids)
                logger.debug("[quote_card] 已缓存资料 mid=%s idx=%s author=%s/%s avatar=%s" % (
                    mid[:28], (alias_ids[0][:28] if alias_ids else "-"),
                    info.get("username", "")[:16], info.get("member_nickname", "")[:16],
                    "Y" if info.get("avatar") else "N"))
            else:
                logger.debug("[quote_card] 捕获跳过：author 无资料 mid=%s keys=%s" % (
                    mid[:28], list(author.keys())))
        except Exception:
            pass

    @filter.command("记录语录")
    async def record_quote(self, event: AstrMessageEvent, nickname: GreedyStr = ""):
        """/记录语录（引用一条消息，可带昵称参数）生成语录卡片图并保存"""
        deny = _perm_deny(event)
        if deny:
            yield event.plain_result(deny)
            return
        reply = _reply_of(event)
        if reply is None:
            yield event.plain_result("请先引用一条消息，再发送 /记录语录")
            return
        text = _quoted_text(reply)
        if not text:
            yield event.plain_result("引用的消息里没有文本内容，无法生成语录。")
            return
        name = (str(nickname or "").strip()
                or (reply.sender_nickname or "").strip()
                or _avatar_cfg()["default_nickname"])
        sender_id = reply.sender_id
        # 官方资料缓存桥：① 引用元素里的 ID/msg_idx 精确匹配 → ② 群+内容匹配
        cand_ids, quote_dump, quote_atts, quote_urls = _quote_candidate_ids(event)
        logger.debug("[quote_card] 引用元素 dump=%s cand=%s atts=%s text=%r",
                     quote_dump, cand_ids, quote_atts, text[:60])
        avatar_url: str | None = None
        info = None
        for k in ([str(reply.id)] if str(reply.id or "").strip() else []) + cand_ids:
            info = _cache_get(k)
            if info:
                break
        group = str(getattr(event.message_obj, "group_id", "") or "")
        if info is None and quote_atts:
            info = _cache_find_by_attachment(group, quote_atts)
            if info and not any(_cache_get(k) for k in cand_ids):
                # 自愈：把引用方的 msg_idx 也注册到该资料，下次直接命中
                for cid in cand_ids:
                    _cache_put(cid, {k: info.get(k) for k in
                                     ("avatar", "username", "member_nickname",
                                      "content", "group", "att")})
        if info is None:
            info = _cache_find_by_content(group, text)
        if info:
            avatar_url = info.get("avatar") or None
            name = (info.get("member_nickname") or info.get("username") or name).strip()
        else:
            logger.debug(f"[quote_card] 资料缓存未命中 reply.id={str(reply.id)[:40]} "
                         f"text={text[:40]!r}")
        # 纯表情包/图片引用（无有效文字）：下载原图渲染进卡片
        content_image: bytes | None = None
        if quote_urls and not _norm_text(text):
            try:
                req_img = urllib.request.Request(
                    quote_urls[0], headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req_img, timeout=8) as resp:
                    content_image = resp.read()
            except Exception as e:
                logger.debug(f"[quote_card] 表情包原图下载失败: {e}")
        out = SHOT_DIR / f"quote_card_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.png"
        try:
            render_card(text, name, sender_id, out, avatar_url=avatar_url,
                        content_image=content_image)
        except Exception as e:
            logger.error(f"[quote_card] 渲染失败: {e}")
            yield event.plain_result(f"语录卡片生成失败: {e}")
            return
        entries = _load_store()
        entries.append({
            "id": uuid.uuid4().hex[:8],
            "ts": round(time.time(), 3),
            "text": text[:MAX_TEXT_LEN],
            "nickname": name[:32],
            "sender_id": str(sender_id or ""),
            "avatar": avatar_url or "",
            "session": event.unified_msg_origin,
            "image": out.name,
        })
        _save_store(entries)
        _cleanup_shots()
        yield event.image_result(str(out))

    @filter.command("随机语录")
    async def random_quote(self, event: AstrMessageEvent):
        """/随机语录 从已保存的语录里随机抽一张重新生成并发送"""
        deny = _perm_deny(event)
        if deny:
            yield event.plain_result(deny)
            return
        entries = [x for x in _load_store() if x.get("text")]
        if not entries:
            yield event.plain_result("还没有保存过语录，先引用消息发送 /记录语录 吧。")
            return
        pick = random.choice(entries)
        out = SHOT_DIR / f"quote_card_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.png"
        try:
            render_card(pick["text"], pick.get("nickname", "匿名"), pick.get("sender_id"), out,
                        avatar_url=pick.get("avatar") or None)
        except Exception as e:
            yield event.plain_result(f"语录卡片生成失败: {e}")
            return
        yield event.image_result(str(out))

    @filter.command("语录")
    async def view_quotes(self, event: AstrMessageEvent, query: GreedyStr = ""):
        """/语录 [@某人|模糊用户名] 随机抽一条该用户的语录（无参数显示统计）"""
        deny = _perm_deny(event)
        if deny:
            yield event.plain_result(deny)
            return
        entries = _load_store()
        if not entries:
            yield event.plain_result("还没有收藏语录，引用一条消息发 /记录语录 吧。")
            return
        q = norm_nick(query)
        at_ids = _at_targets(event)
        if not q and not at_ids:
            cnt: dict[str, int] = {}
            for e in entries:
                n = str(e.get("nickname") or "匿名")
                cnt[n] = cnt.get(n, 0) + 1
            top = "、".join(f"{n}×{c}" for n, c in
                            sorted(cnt.items(), key=lambda kv: -kv[1])[:12])
            yield event.plain_result(
                f"共 {len(entries)} 条语录（{len(cnt)} 位用户）。"
                f"/语录 用户名 或 /语录 @某人：{top}")
            return
        matched = _match_user_quotes(entries, q, at_ids)
        if not matched:
            yield event.plain_result(f"没找到匹配「{query or '@…'}」的语录。发 /语录 看看都有谁～")
            return
        if len(matched) > 1:
            listing = "、".join(f"{n}({len(v)})" for n, v in
                                sorted(matched.items(), key=lambda kv: -len(kv[1]))[:10])
            yield event.plain_result(f"匹配到 {len(matched)} 位用户：{listing}。请用更完整的名字～")
            return
        nick, pool = next(iter(matched.items()))
        pick = random.choice(pool)
        out = SHOT_DIR / f"quote_card_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.png"
        try:
            render_card(pick["text"], nick, pick.get("sender_id"), out,
                        avatar_url=pick.get("avatar") or None)
        except Exception as e:
            yield event.plain_result(f"语录卡片生成失败: {e}")
            return
        _cleanup_shots()
        yield event.image_result(str(out))
        yield event.plain_result(f"{nick} 共 {len(pool)} 条语录，随机展示一条")

    @filter.command("全部语录")
    async def all_quotes(self, event: AstrMessageEvent, query: GreedyStr = ""):
        """/全部语录 [@某人|用户名] [页码] 单图展示该用户的语录，过多时可翻页"""
        deny = _perm_deny(event)
        if deny:
            yield event.plain_result(deny)
            return
        entries = _load_store()
        if not entries:
            yield event.plain_result("还没有收藏语录，引用一条消息发 /记录语录 吧。")
            return
        raw = str(query or "").strip()
        page = 1
        m = re.search(r"\s+(\d+)\s*$", raw)
        if m:
            page = max(1, int(m.group(1)))
            raw = raw[: m.start()].strip()
        matched = _match_user_quotes(entries, norm_nick(raw), _at_targets(event))
        if not matched:
            yield event.plain_result(f"没找到匹配「{raw or '@…'}」的语录。发 /语录 看看都有谁～")
            return
        if len(matched) > 1:
            listing = "、".join(f"{n}({len(v)})" for n, v in
                                sorted(matched.items(), key=lambda kv: -len(kv[1]))[:10])
            yield event.plain_result(f"匹配到 {len(matched)} 位用户：{listing}。请用更完整的名字～")
            return
        nick, pool = next(iter(matched.items()))
        pool = sorted(pool, key=lambda e: e.get("ts", 0))
        per = 4
        pages = max(1, (len(pool) + per - 1) // per)
        page = min(max(1, page), pages)
        seg = pool[(page - 1) * per: page * per]
        rows = [((page - 1) * per + i + 1, e) for i, e in enumerate(seg)]
        out = SHOT_DIR / f"quote_card_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.png"
        try:
            render_digest_card(rows, nick, page, pages, out)
        except Exception as e:
            yield event.plain_result(f"语录汇总图生成失败: {e}")
            return
        _cleanup_shots()
        yield event.image_result(str(out))
        tip = f"；翻页：/全部语录 {nick} {page + 1}" if page < pages else ""
        yield event.plain_result(f"{nick} 共 {len(pool)} 条语录，第 {page}/{pages} 页{tip}")

    @filter.command("语录数")
    async def quote_count(self, event: AstrMessageEvent):
        """/语录数 查看已保存语录数量与最近几条"""
        deny = _perm_deny(event)
        if deny:
            yield event.plain_result(deny)
            return
        entries = _load_store()
        if not entries:
            yield event.plain_result("当前还没有保存语录。")
            return
        recent = [f"- {x.get('nickname', '?')}: {x.get('text', '')[:24]}" for x in entries[-3:]]
        yield event.plain_result(f"已保存 {len(entries)} 条语录。\n最近：\n" + "\n".join(recent))

    async def terminate(self):
        profiles, stats = _cache_load()
        _cache_save(profiles, stats)
