"""面板页（View）的后端接口。

AstrBot 自带「插件页面」机制：插件目录下放 `views/<名字>/index.html`，
它就会出现在面板的插件详情里，用框架自己的鉴权（dashboard 登录态），
**不需要密钥、不需要额外端口、不会随隧道暴露到公网**。
页面里的 JS 通过 **`/api/plugin/page/bridge-sdk.js`（单数 plugin）** 拿到
`window.AstrBotPluginPage`，用 `apiGet/apiPost` 调到这里注册的路由。

注意这个路径会被 `PluginPageService.process_plugin_page_html` 精确匹配，
改写成带 `asset_token` 的真实地址；写成 `/api/plugins/...`（复数）或
`/api/v1/...` 都不会被改写，页面就会拿不到桥接对象。
桥接的 `apiGet/apiPost` 直接 resolve 后端 `json_response` 里的 `data`，
不要再取一层 `.data`；查询参数走 `apiGet(path, params)`，不能塞进 path。

为什么把颜色做成面板页而不是配置项：框架的 `_conf_schema.json` 只支持
int/float/bool/string/text/list/dict/file/object/template_list 十种类型
（`core/config/default.py` 的 DEFAULT_VALUE_MAP），**没有取色器**。
所以颜色这块只能自己起页——而现在有官方页面机制，正好用它。

预览图是真渲染出来的：直接调 draw.render_help_image，转成 data URI
回传给页面。用的是一份**精简的假指令表**（9:16 竖版示意），
不是去扫用户真实装了的插件——那样一屏放不下，而且每次重画都要遍历
所有 star 的 handler，面板里拖动滑杆时会卡。
"""

from __future__ import annotations

import base64
import io
from typing import List, Optional

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from .draw import render_help_image
from .style import COLOR_KEYS, StyleStore

# 预览用的假指令表。分区名与条数都照真实排版来，
# 这样预览的高度、卡片密度和真图一致，不会出现「预览好看、真图翻车」。
DEMO_SECTIONS = {
    "常用小指令": [
        {"command": "帮助图鉴", "desc": "把我会的指令画成一张图", "permission": "everyone"},
        {"command": "天气", "desc": "查一下明天下不下雨", "permission": "everyone"},
        {"command": "点歌", "desc": "点一首喜欢的歌", "permission": "everyone"},
        {"command": "新闻", "desc": "看今日头条", "permission": "everyone"},
    ],
    "娱乐插件": [
        {"command": "掷骰子", "desc": "投一个 D100", "permission": "everyone"},
        {"command": "抽签", "desc": "今日运势如何", "permission": "everyone"},
        {"command": "猜谜", "desc": "出个字谜给你猜", "permission": "everyone"},
    ],
    "管理指令": [
        {"command": "图鉴背景", "desc": "换背景图", "permission": "admin"},
    ],
}

ROUTE_PREFIX = "/astrbot_plugin_command_handbook"


def _hex_of(style: StyleStore, key: str) -> str:
    """取某个部位当前的颜色，规范成 #RRGGBB（input[type=color] 只认 6 位）。"""
    values = style.colors.get(key) or COLOR_KEYS[key][0]
    text = str(values[0] or "").strip()
    if not text.startswith("#"):
        text = "#" + text
    if len(text) == 9:          # #RRGGBBAA → 丢掉 alpha
        text = text[:7]
    return text.upper()


def _snapshot(style: StyleStore, config, bots: List[str], bot: str) -> dict:
    """面板需要的全部当前值。"""
    try:
        card_opacity = int(getattr(config, "card_opacity", 92) or 92)
    except (TypeError, ValueError):
        card_opacity = 92
    return {
        "bots": list(bots),
        "colors": {key: _hex_of(style, key) for key in COLOR_KEYS},
        # 哪些部位是用户自己改过的——面板上要给它们标个记号，
        # 不然「恢复默认」按下去不知道哪个会变。
        "custom": {key: True for key in COLOR_KEYS if key in style.colors},
        "tone": getattr(style, "tone", "auto") or "auto",
        "card_opacity": max(20, min(100, card_opacity)),
        "bg_overlay_strength": max(
            0, min(100, int(getattr(style, "bg_overlay_strength", 60)))
        ),
    }


def _render_preview_png(style: StyleStore, config, bot: str) -> Optional[bytes]:
    try:
        return render_help_image(config, style, DEMO_SECTIONS, bot_id=bot or None)
    except Exception as exc:
        logger.warning(f"[command_handbook] 面板预览渲染失败: {exc}")
        return None


class DexViewApi:
    """面板页的后端。由 main.py 在 initialize() 里注册路由。"""

    def __init__(self, plugin) -> None:
        # 持有插件引用：样式、配置、bot 列表都在它身上。
        # 不复制这些对象——复制一份就会出现「面板改了、插件没看见」。
        self.plugin = plugin

    # ---------- 注册 ----------

    def register(self) -> None:
        reg = self.plugin.context.register_web_api
        reg(f"{ROUTE_PREFIX}/style", self.api_style_get, ["GET"], "读取图鉴外观当前值")
        reg(f"{ROUTE_PREFIX}/style", self.api_style_post, ["POST"], "保存图鉴外观")
        reg(f"{ROUTE_PREFIX}/preview", self.api_preview, ["GET"], "渲染预览图")
        logger.info("[command_handbook] 面板页接口已注册")

    # ---------- 读 ----------

    async def api_style_get(self):
        try:
            bot = str(request.query.get("bot", "") or "").strip()
            known = self._known_bots()
            # 不认识的 bot 名不接受：不然随便传一个就能往里写颜色，
            # 会凭空造出一堆没人用的数据。
            if bot and bot not in known:
                return error_response("不认识的 bot", status_code=400)
            return json_response(
                _snapshot(self.plugin.style, self.plugin.config, known, bot)
            )
        except Exception as exc:
            logger.warning(f"[command_handbook] 面板读取失败: {exc}")
            return error_response("读取失败", status_code=500)

    async def api_preview(self):
        try:
            bot = str(request.query.get("bot", "") or "").strip()
            png = _render_preview_png(self.plugin.style, self.plugin.config, bot)
        except Exception as exc:
            logger.warning(f"[command_handbook] 面板预览失败: {exc}")
            return error_response("渲染失败", status_code=500)
        if not png:
            return error_response("渲染失败", status_code=500)
        return json_response(
            {
                "image": "data:image/png;base64,"
                + base64.b64encode(png).decode("ascii"),
                "bytes": len(png),
            }
        )

    # ---------- 写 ----------

    async def api_style_post(self):
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return error_response("请求体不对", status_code=400)

        bot = str(payload.get("bot", "") or "").strip()
        known = self._known_bots()
        if bot and bot not in known:
            return error_response("不认识的 bot", status_code=400)

        style = self.plugin.style

        # 全部恢复默认：语义是全局的（颜色/基调/背景/Logo 全清），
        # 和 /图鉴重置 指令一致。带 bot 就拒——分 bot 重置反而难懂。
        if payload.get("reset_all"):
            if bot:
                return error_response("「全部恢复默认」请选全局再操作", status_code=400)
            style.reset_all()
            return json_response({"ok": True, **_snapshot(style, self.plugin.config, known, bot)})

        # 单个部位恢复默认
        for key in COLOR_KEYS:
            if payload.get("reset_" + key):
                style.reset_color(key)

        # 批量改色
        colors = payload.get("colors")
        if isinstance(colors, dict):
            for key, value in colors.items():
                if key not in COLOR_KEYS:
                    continue
                text = str(value or "").strip()
                if not text:
                    continue
                error = style.set_color(key, [text])
                if error:
                    return error_response(error, status_code=400)

        # 基调
        if "tone" in payload:
            error = style.set_tone(payload.get("tone"))
            if error:
                return error_response(error, status_code=400)

        # 数值项：card_opacity 只活在配置里（draw.py 直接读 config），
        # bg_overlay_strength 在 StyleStore 里（draw.py 读 style），
        # 但配置面板也要能改它——所以**两边都要写**。
        # 只写配置不写 style 的话：面板显示改了、图却不跟着变，
        # 而 style.json 一有值就以它为准，配置那份永远被压住。
        for key in ("card_opacity", "bg_overlay_strength"):
            if key not in payload:
                continue
            try:
                number = int(payload[key])
            except (TypeError, ValueError):
                return error_response(f"{key} 要填整数", status_code=400)
            if key == "card_opacity":
                number = max(20, min(100, number))
                self.plugin.config[key] = number
            else:
                number = max(0, min(100, number))
                self.plugin.config[key] = number
                # 同步到 style，让渲染立刻看见；style.json 也会落一份，
                # 之后就以 style.json 为准（配置面板改成兜底）。
                self.plugin.style.bg_overlay_strength = number
                self.plugin.style._save()
            try:
                self.plugin.config.save_config()
            except Exception as exc:
                # 存盘失败不影响本次生效，但必须说一声，
                # 不然用户会以为设好了、重启后又变回去。
                logger.warning(f"[command_handbook] 面板保存 {key} 失败: {exc}")
                return json_response(
                    {"ok": True, "warn": "生效了，但写进配置文件失败",
                     **_snapshot(style, self.plugin.config, known, bot)}
                )

        return json_response(_snapshot(style, self.plugin.config, known, bot))

    # ---------- 工具 ----------

    def _known_bots(self) -> List[str]:
        try:
            return list(self.plugin.identity.known_identities())
        except Exception:
            return []


__all__ = ["DexViewApi", "ROUTE_PREFIX", "DEMO_SECTIONS"]
