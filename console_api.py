"""语录工坊 WebUI 后端：配置读写、实时预览、语录管理、字体上传。

通过 AstrBot 插件 Web API 注册（context.register_web_api），
前端 views/studio 通过 bridge-sdk 调用：
- GET  studio/config          读取当前样式配置
- POST studio/config          保存样式配置（带范围校验）
- GET  studio/preview         按当前（或临时覆盖）配置渲染预览，返回 data_url
- GET  studio/quotes          语录列表（?users=1 用户列表 / ?nick=模糊筛选）
- POST studio/quotes          语录管理（delete by id/index / clear）
- POST studio/font            上传自定义字体（ttf/otf/ttc，base64）
- GET  studio/cache           官方资料缓存统计；POST 清空
"""
from __future__ import annotations

import base64
import json
import re
import uuid
from pathlib import Path

from astrbot.api import logger

try:
    from astrbot.api.web import error_response, json_response, request

    _HAS_WEB_API = True
except ImportError:  # pragma: no cover
    from quart import jsonify, request  # type: ignore

    _HAS_WEB_API = False

ROUTE_PREFIX = "/astrbot_plugin_quote_card"

STYLE_KEYS = {
    "card_width": (480, 1600, 800, int),
    "card_height": (320, 1200, 450, int),
    "avatar_ratio": (0.2, 0.6, 0.34, float),
    "bg_color": None,
    "bg_gradient": None,
    "text_color": None,
    "sig_color": None,
    "font_path": None,
    "font_size": (18, 64, 34, int),
    "font_bold": None,
    "gradient_blend_px": (0, 300, 80, int),
    "avatar_fade": None,
    "bg_mode": None,
    "auto_text_color": None,
}
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
FONT_RE = re.compile(r"^[\w.\- ]{1,64}\.(ttf|otf|ttc)$", re.I)


def _ok(data):
    if _HAS_WEB_API:
        return json_response({"status": "ok", "message": "", "data": data})
    return jsonify({"status": "ok", "message": "", "data": data})


def _err(message: str, status_code: int = 400):
    if _HAS_WEB_API:
        return error_response(message, status_code=status_code)
    resp = jsonify({"status": "error", "message": message, "data": {}})
    resp.status_code = status_code
    return resp


class StudioAPI:
    def __init__(self, main_mod):
        self.main = main_mod

    def _instance(self):
        return getattr(self.main, "INSTANCE", None)

    def _collect(self) -> dict:
        return {
            "style": self.main._style_cfg(),
            "avatar": self.main._avatar_cfg(),
            "store_limit": self.main._store_limit(),
            "perm": self.main._perm_cfg(),
        }

    def _overrides(self, payload: dict) -> tuple[dict | None, dict | None]:
        """从请求里提取合法的样式/头像覆盖项。"""
        style, avatar = {}, {}
        src = payload if isinstance(payload, dict) else {}
        s = src.get("style") or {}
        a = src.get("avatar") or {}
        for key, spec in STYLE_KEYS.items():
            if key not in s:
                continue
            v = s.get(key)
            if spec is None:
                if key in ("font_bold", "avatar_fade", "auto_text_color"):
                    style[key] = bool(v)
                elif key == "font_path":
                    style[key] = str(v or "").strip()[:500]
                elif key == "bg_mode":
                    mode = str(v or "auto").strip().lower()
                    style[key] = mode if mode in ("auto", "fixed") else "auto"
                else:
                    v = str(v or "").strip()
                    if v and not HEX_RE.match(v):
                        return None, _err(f"{key} 需要是 #RRGGBB 格式")
                    style[key] = v
                continue
            lo, hi, default, typ = spec
            try:
                style[key] = max(lo, min(hi, typ(float(v))))
            except Exception:
                return None, _err(f"{key} 必须是数字")
        if "default_nickname" in a:
            avatar["default_nickname"] = str(a["default_nickname"] or "")[:32]
        if "default_avatar" in a:
            avatar["default_avatar"] = str(a["default_avatar"] or "").strip()[:500]
        return {"style": style, "avatar": avatar}, None

    async def config(self):
        inst = self._instance()
        try:
            if request.method == "GET":
                return _ok(self._collect())
            payload = await request.json(default=None)
            if not isinstance(payload, dict):
                return _err("请求体必须是 JSON 对象")
            overrides, err = self._overrides(payload)
            if err is not None:
                return err
            inst_cfg = getattr(inst, "config", None) if inst else None
            if inst_cfg is None:
                return _err("插件配置未注入（缺少 _conf_schema.json？）", 500)
            for section, values in overrides.items():
                sec = inst_cfg.setdefault(section, {})
                for k, v in values.items():
                    sec[k] = v
            save = getattr(inst_cfg, "save_config", None)
            if callable(save):
                save()
            logger.info(f"[quote_card] 语录工坊更新配置: {overrides}")
            return _ok(self._collect())
        except Exception as e:
            logger.warning(f"[quote_card] studio config 失败: {e}")
            return _err(f"配置读写失败: {e}", 500)

    async def preview(self):
        try:
            q = request.query or {}
            style, avatar = {}, {}
            s = json.loads(str(q.get("style") or "{}")) if q.get("style") else {}
            a = json.loads(str(q.get("avatar") or "{}")) if q.get("avatar") else {}
            overrides, err = self._overrides({"style": s, "avatar": a})
            if err is not None:
                return err
            style, avatar = overrides["style"], overrides["avatar"]
            text = str(q.get("text") or "把这句话记进语录里吧~ 白苓如是说")[:300]
            nickname = str(q.get("nickname") or "白苓")[:32]
            sender_id = str(q.get("sender_id") or "")
            out = Path(self.main.SHOT_DIR) / f"quote_preview_{uuid.uuid4().hex[:8]}.png"
            self.main.render_card(text, nickname, sender_id, out,
                                  style=style or None, avatar_cfg=avatar or None)
            data = out.read_bytes()
            out.unlink(missing_ok=True)
            return _ok({"data_url": "data:image/png;base64,"
                        + base64.b64encode(data).decode()})
        except Exception as e:
            logger.warning(f"[quote_card] studio preview 失败: {e}")
            return _err(f"预览失败: {e}", 500)

    async def quotes(self):
        try:
            if request.method == "GET":
                entries = self.main._load_store()
                q = request.query or {}
                if str(q.get("users") or "").strip():
                    cnt: dict[str, int] = {}
                    for e in entries:
                        n = str(e.get("nickname") or "匿名")
                        cnt[n] = cnt.get(n, 0) + 1
                    users = [{"nick": n, "count": c} for n, c in
                             sorted(cnt.items(), key=lambda kv: -kv[1])]
                    return _ok({"total": len(entries), "users": users})
                nick = str(q.get("nick") or "").strip().lower()
                if nick:
                    nl = re.sub(r"\s+", "", nick)
                    entries = [e for e in entries
                               if nl and (nl in re.sub(r"\s+", "", str(e.get("nickname") or "")).lower()
                                          or re.sub(r"\s+", "", str(e.get("nickname") or "")).lower() in nl)]
                items = []
                for idx, e in enumerate(entries[-200:]):
                    it = dict(e)
                    it["_index"] = idx
                    items.append(it)
                return _ok({"total": len(entries), "items": list(reversed(items))})
            payload = await request.json(default=None)
            if not isinstance(payload, dict):
                return _err("请求体必须是 JSON 对象")
            action = str(payload.get("action") or "")
            entries = self.main._load_store()
            if action == "delete":
                eid = str(payload.get("id") or "").strip()
                if eid:
                    before = len(entries)
                    entries = [e for e in entries if str(e.get("id") or "") != eid]
                    if len(entries) == before:
                        return _err("未找到该条语录（id 无效）")
                    self.main._save_store(entries)
                    return _ok({"total": len(entries)})
                idx = payload.get("index")
                if idx is None or not isinstance(idx, int):
                    return _err("需要 id 或 index")
                if 0 <= idx < len(entries):
                    entries.pop(idx)
                    self.main._save_store(entries)
                return _ok({"total": len(entries)})
            if action == "clear":
                self.main._save_store([])
                return _ok({"total": 0})
            return _err("action 只能是 delete / clear")
        except Exception as e:
            logger.warning(f"[quote_card] studio quotes 失败: {e}")
            return _err(f"语录管理失败: {e}", 500)

    async def font(self):
        """POST studio/font：上传自定义字体并设为当前字体。"""
        try:
            payload = await request.json(default=None)
            if not isinstance(payload, dict):
                return _err("请求体必须是 JSON 对象")
            name = str(payload.get("filename") or "").strip()
            data_b64 = str(payload.get("data_b64") or "")
            if not FONT_RE.match(name):
                return _err("仅支持 ttf/otf/ttc 字体文件（文件名限 64 字符内）")
            try:
                raw = base64.b64decode(data_b64)
            except Exception:
                return _err("字体数据解码失败")
            if not raw:
                return _err("字体内容为空")
            if len(raw) > 20 * 1024 * 1024:
                return _err("字体文件超过 20MB 上限")
            fdir = Path(self.main.STORE_DIR) / "fonts"
            fdir.mkdir(parents=True, exist_ok=True)
            path = fdir / name
            path.write_bytes(raw)
            inst = self._instance()
            inst_cfg = getattr(inst, "config", None) if inst else None
            if inst_cfg is None:
                return _err("插件配置未注入", 500)
            inst_cfg.setdefault("style", {})["font_path"] = str(path)
            save = getattr(inst_cfg, "save_config", None)
            if callable(save):
                save()
            logger.info(f"[quote_card] 字体已上传: {path} ({len(raw)} bytes)")
            return _ok({"font_path": str(path), "size": len(raw)})
        except Exception as e:
            logger.warning(f"[quote_card] studio font 失败: {e}")
            return _err(f"字体上传失败: {e}", 500)

    async def cache(self):
        """GET /studio/cache：官方资料缓存统计；POST：action=clear 清空缓存。"""
        try:
            if request.method == "GET":
                return _ok(self.main._cache_stats_snapshot())
            payload = await request.json(default=None)
            if not isinstance(payload, dict):
                return _err("请求体必须是 JSON 对象")
            if str(payload.get("action") or "") == "clear":
                self.main._cache_save({}, {"hits": 0, "misses": 0,
                                           "captured": 0, "last_at": None})
                return _ok(self.main._cache_stats_snapshot())
            return _err("action 只能是 clear")
        except Exception as e:
            logger.warning(f"[quote_card] studio cache 失败: {e}")
            return _err(f"缓存接口失败: {e}", 500)


def register(context, main_mod) -> None:
    api = StudioAPI(main_mod)
    try:
        prefix = "/" + Path(main_mod.__file__).resolve().parent.name
    except Exception:
        prefix = ROUTE_PREFIX
    routes = [
        (f"{prefix}/studio/config", api.config, ["GET", "POST"], "语录工坊：读取/保存样式配置"),
        (f"{prefix}/studio/preview", api.preview, ["GET"], "语录工坊：实时预览"),
        (f"{prefix}/studio/quotes", api.quotes, ["GET", "POST"], "语录工坊：语录管理"),
        (f"{prefix}/studio/font", api.font, ["POST"], "语录工坊：上传自定义字体"),
        (f"{prefix}/studio/cache", api.cache, ["GET", "POST"], "语录工坊：官方资料缓存统计与清理"),
    ]
    for path, handler, methods, desc in routes:
        context.register_web_api(path, handler, methods, desc)
