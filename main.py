import asyncio
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import aiohttp

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.event.filter import (
    CustomFilter,
    EventMessageType,
)
from astrbot.api.star import Context, Star, register
from astrbot.api import logger
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.components import At, Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_type import MessageType
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.star_handler import star_handlers_registry, StarHandlerMetadata
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .draw import render_help_image, _read_metadata_value, _parse_pair_list
from .dexview import DexViewApi
from .identity import (
    BotIdentity,
    is_fallback_key,
    platform_id_of,
    sanitize_identity,
)
from .page import (
    DEFAULT_PORT,
    LOOPBACK_HINT,
    PageServer,
    TunnelError,
    TunnelManager,
    build_page_payload,
    classify_base_url,
    describe_override,
    find_cloudflared,
    generate_access_key,
    is_cloudflare_url,
    is_cpolar_url,
    parse_group_override,
    sanitize_access_key,
)
from .style import COLOR_KEYS, StyleStore, background_file_name
PLUGIN_NAME = "astrbot_plugin_command_handbook"

# 这两个是框架本体与内置提醒，不该被当成「插件的指令」列出来。
# 注意：不要把自己（command_handbook）加进来——那会让图鉴里一条自己的指令都没有，
# 用户连「怎么用图鉴」都没处看。
SKIP_STARS = {"astrbot", "astrbot-reminder"}

SEEN_GROUPS_FILE = "groups.json"
KNOWN_GROUPS_FILE = "known_groups.json"

# 群列表轮询：group_increase 通知在某些 OneBot 实现上根本不上报，
# 群列表是另一条独立可靠的路——机器人在的群才会出现在里面。
# 间隔不能太大：它是「进群后多久才发链接」的唯一决定因素（通知没来时）。
GROUP_POLL_INTERVAL = 8.0
GROUP_POLL_WARMUP = 2.0
GROUP_POLL_TIMEOUT = 15.0

# 群从某个 bot 的列表里消失后，连续几轮都不在才判定「真退出」。
# 单轮缺失多半是那一次拉取返回不全；立刻忘记去重状态会让群再出现时重发欢迎。
GROUP_LEAVE_STREAK = 3

_DETECT_LABELS = {"notice": "仅进群通知", "both": "通知 + 群列表",
                   "unknown": "仅陌生群", "off": "关掉"}

# 默认引导语：不表明是机器人，不放表情包堆砌，把链接单独一行。
DEFAULT_WELCOME_TEXT = "我到了，这页写着我都能做什么：\n{link}"

# 探测对外地址：太短会误判成不通，太长会把入群卡住
PROBE_TIMEOUT = 8.0
PROBE_TTL = 300.0
# 快隧道每次重连都换域名，trycloudflare 的 DNS 传播要几秒到几十秒。
# 只探一次必然把「刚重连」误判成「不通」——所以失败要再试，每次间隔递增。
PROBE_RETRIES = 3
PROBE_RETRY_DELAY = 2.0
# 隧道刚起来时后台持续重试探测的上限：通了就停，别再刷。
PROBE_WARMUP_ATTEMPTS = 8
PROBE_WARMUP_DELAY = 5.0

_URL_RE = re.compile(r"https?://\S+")
_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF8", ".gif"),
    (b"RIFF", ".webp"),
)

HELP_TEXT = """📖 指令速查手册

用：/帮助图鉴 发一张图；群里只 @ 我 也发。
搜：/图鉴搜索 <关键词> 在聊天里按关键词找指令；网页版顶部也有搜索框。

调颜色（不设指令，全在面板里）：
AstrBot 面板 → 左下「扩展功能」→「图鉴外观」。
（插件详情 →「插件处理器」→「页面」也能进；不用密钥、不用另开网页。）
10 个部位都是取色器，右边实时预览，松手就存。
不在电脑前可以发 /图鉴面板 拿本机直连地址；/图鉴链接 里也有。

网页和公网链接是全自动的，装好即用：
本地端口自己找、密钥自己生成、隧道自己拉、地址变了自己回写，
进程死了自己重拉，探测不通自己重试。你不用发任何指令。
想手动管：/图鉴隧道 开|关（快|国内|自动 切模式，令牌 <token> 配 cpolar）。

其它外观：
/图鉴背景 + 图片 —— 给当前 bot 设背景；加「全局」= 所有 bot 的默认
/图鉴logo + 图片 —— 设 Logo
/图鉴基调 浅|深|自动 —— 整体明暗（背景图再暗也能是亮版面）
/图鉴标题 / /图鉴简介 —— 改图上那两行字
/图鉴重置 —— 外观全恢复默认

入群与网页：
/图鉴入群 开|关 —— 开关进群引导
/图鉴静默 <秒> —— 进群后多久不回话，0 关（只压制自动回复，指令随时可用）
/图鉴规则 <文字> —— 改网页顶部规则
/图鉴链接 —— 看网页地址；加「换」换密钥
/图鉴面板 —— 图鉴外观面板从哪进（含本机直连地址）
/图鉴隧道 开|关 —— 开=公网隧道；快|国内|自动 切模式
/图鉴页面 [群号] —— 看某群网页配置
/图鉴诊断 —— 排查进群不发链接

数据在 data/plugin_data/astrbot_plugin_command_handbook/，升级不丢。"""

NO_IMAGE_TIP = "⚠️ 没找到图片。用法：/{} + 图片（或直接发图片链接）"


class _BotGroupJoinFilter(CustomFilter):
    """只认「机器人自己进群/被移出群」两件事。

    为什么不用 EventMessageType.ALL：框架里每个 handler 跑完都会执行
    `event.clear_result()`，而 ALL 匹配**所有**群消息——command_handbook 在每条消息上
    都执行一次、清一次结果，会把排在后面的插件（比如自主社交）的结果清掉。

    精确匹配后，平时 command_handbook 的 handler 根本不会被激活；只有机器人自己
    被拉进群或被踢出群时才进来。
    """

    def filter(self, event, cfg) -> bool:
        try:
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            if not isinstance(raw, dict):
                return False
            notice = str(raw.get("notice_type") or "")
            getter = getattr(event, "get_self_id", None)
            self_id = str(getter() or "").strip() if callable(getter) else ""
            if not self_id or str(raw.get("user_id") or "") != self_id:
                return False
            return notice in ("group_increase", "group_decrease")
        except Exception:
            return False


class _OnlyAtBotFilter(CustomFilter):
    """只认「这条消息除了 @ 机器人什么都没有」，同样为了不占 activated_handlers。"""

    def filter(self, event, cfg) -> bool:
        try:
            if (getattr(event, "message_str", "") or "").strip():
                return False
            self_id = str(getattr(getattr(event, "message_obj", None), "self_id", "") or "")
            if not self_id:
                get = getattr(event, "get_self_id", None)
                self_id = str(get() or "") if callable(get) else ""
            if not self_id:
                return False
            try:
                components = list(event.get_messages())
            except Exception:
                return False
            at_bot = False
            for comp in components:
                if isinstance(comp, At):
                    if str(getattr(comp, "qq", "") or "") == self_id:
                        at_bot = True
                    continue
                if isinstance(comp, Plain) and not (getattr(comp, "text", "") or "").strip():
                    continue
                return False
            return at_bot
        except Exception:
            return False


def _arg_after(text: str, command: str) -> str:
    raw = (text or "").strip()
    index = raw.find(command)
    if index == -1:
        return raw.lstrip("/").strip()
    return raw[index + len(command):].strip()


def _arg_after_any(text: str, commands: Tuple[str, ...]) -> str:
    """带别名的指令取参数：命中哪个别名就从哪个别名后面切。"""
    raw = (text or "").strip()
    for command in commands:
        index = raw.find(command)
        if index != -1:
            return raw[index + len(command):].strip()
    return ""


SEARCH_LIMIT = 20


def _search_commands(commands: Dict[str, List[dict]], query: str) -> List[Tuple[str, dict]]:
    """按关键词搜指令。空格分隔多个词（全部命中才算），忽略大小写和开头的 /。"""
    tokens = [
        token.casefold().lstrip("/")
        for token in re.split(r"\s+", (query or "").strip())
        if token.strip()
    ]
    tokens = [token for token in tokens if token]
    if not tokens:
        return []
    query_bare = (query or "").strip().casefold().lstrip("/")
    scored: List[Tuple[int, int, str, dict]] = []
    order = 0
    for plugin, items in commands.items():
        for item in items:
            command = str(item.get("command") or "")
            aliases = [str(alias) for alias in (item.get("aliases") or [])]
            desc = str(item.get("desc") or "")
            haystack = " ".join([plugin, command, *aliases, desc]).casefold()
            if not all(token in haystack for token in tokens):
                order += 1
                continue
            names = [command.casefold(), *[alias.casefold() for alias in aliases]]
            joined = " ".join(names)
            if query_bare and any(name == query_bare for name in names):
                score = 0
            elif any(name.startswith(token) for name in names for token in tokens):
                score = 1
            elif all(token in joined for token in tokens):
                score = 2
            else:
                score = 3
            scored.append((score, order, plugin, item))
            order += 1
    scored.sort(key=lambda row: (row[0], row[1]))
    return [(plugin, item) for _, _, plugin, item in scored]


def _image_components(event: AstrMessageEvent) -> List[Image]:
    try:
        return [m for m in event.get_messages() if isinstance(m, Image)]
    except Exception:
        return []


def _discard_temp(path: Optional[str]) -> None:
    """删掉下载到临时目录的图片；不存在或删不掉都不当回事。"""
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


@register(
    PLUGIN_NAME,
    "娜莉灵",
    "一条指令，把机器人会的一切画成一张简洁亮色图鉴。群里@一下就发图；配色在 AstrBot 面板里拖个色块就生效、带实时预览，不用碰文件不用重启。同机多 bot 各自独立：每个 bot 可以有自己的背景图，谁进群就从谁嘴里发图鉴，不会串到别的 bot 上。背景图一律拍平为不透明，可强制浅色基调，再深的背景图也是亮版面。被拉进群时会自动发一条链接，指向一个只给自己人看的浅色网页版图鉴，并顺手掐掉进群那一刻的 LLM 调用。公网默认走 cloudflared 快隧道：不用注册、不用登录、不用实名，插件自己下载客户端、自动拉起、地址变了自动回写",
    _read_metadata_value("version") or "0.99.11",
)
class HelpDexPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data_dir = Path(get_astrbot_data_path()).joinpath("plugin_data", PLUGIN_NAME)
        self.style = StyleStore(self.data_dir)
        # 配置面板里那两个外观项作为**兜底**：style.json 没写时才用它们。
        # 为什么两处都留：面板写 style.json（改完立刻生效、有预览），
        # 而配置面板是给「不想开面板」的人用的，两边都不该互相覆盖。
        self._apply_config_appearance()
        self.server: Optional[PageServer] = None
        self._tunnel = TunnelManager(on_url_changed=self._on_tunnel_url_changed)
        self._quiet: Dict[str, float] = {}
        self._seen_groups = self._load_seen_groups()
        self._fired_groups: set = set()
        self._probe_ok: Optional[bool] = None
        self._probed_at: float = 0.0
        self._probe_warmup: Optional[asyncio.Task] = None
        self._recent: List[dict] = []
        loaded_groups, loaded_per_bot = self._load_known_groups()
        self._known_groups_initialized = loaded_groups is not None
        self._known_groups: set = loaded_groups or set()
        # 同机多 Bot 的关键：群列表基线要按 bot 分开记。
        # 群在 B 的列表里不代表对 A 是「已知群」——只有出现在 A 自己
        # 那份列表里、且上一轮不在，才算「A 进了群」。
        self._known_by_bot: Dict[str, set] = loaded_per_bot
        # (bot key, 群号) -> 连续多少轮不在这个 bot 的列表里。用来区分
        # 「真退出」和「某一次拉取返回不全」，后者不该重发欢迎。
        self._missing_rounds: Dict[Tuple[str, str], int] = {}
        # 实例对象 -> bot key 的缓存（get_login_info 每个实例只问一次）
        self._inst_keys: Dict[int, str] = {}
        # bot 身份解析：QQ ↔ platform_id 的学习表 + 连接表直读。
        # 这是「专属背景对不上」的根治点——以前轮询路径只能拿到
        # inst_<平台名>_<序号> 这种兜底名，而背景文件是按 QQ 号存的。
        self.identity = BotIdentity(self.data_dir)
        self._poller = None
        self._tunnel_task: Optional[asyncio.Task] = None
        self._poll_ready = False
        self._last_poll_error = ""
        self._link_down_reason = ""
        self._suppress_welcome_until = 0.0

    # -------------------- 生命周期 --------------------
    def _apply_config_appearance(self) -> None:
        """把配置面板里的外观项同步到 StyleStore。

        规则：**style.json 已有的不覆盖**（那是用户在外观面板里定的，
        更细、有预览）；style.json 里没有的才用配置面板的值。
        这样两边不会打架：第一次用配置面板设一次，之后在外观面板里改，
        再回去改配置面板也不会把面板的设置冲掉。
        """
        style_path = self.style._style_path()
        has_style_file = style_path.is_file()
        try:
            raw = json.loads(style_path.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        changed = False

        if "tone" not in raw:
            tone = self._cfg_str("image_tone").lower()
            if tone in ("light", "dark", "auto"):
                self.style.tone = tone
                changed = True

        if "bg_overlay_strength" not in raw:
            strength = max(0, min(100, self._cfg_int("bg_overlay_strength", 60)))
            if strength != self.style.bg_overlay_strength:
                self.style.bg_overlay_strength = strength
                changed = True

        if changed and not has_style_file:
            # 没有 style.json 时才落盘：把配置面板的值固化成 style 的初始值。
            # 已有 style.json 就不写——那是用户的既有选择，不该被配置面板改动。
            self.style._save()

    async def initialize(self) -> None:
        """服务必须挂在这里而不是 on_astrbot_loaded：后者只在启动时触发一次，
        面板「重载插件」不会重新触发，那样热重载后服务就没了。

        群列表轮询必须在最前面启动：它和网页服务是两件事。
        之前放在最后一行，page_enabled 一关（或者服务启动失败）就跟着 return，
        于是入群检测整个死掉，而表面上只像是「网页功能没开」。
        """
        self._start_group_poll()
        # 0.6.x 留下的 inst_* 兜底键要迁成 QQ 号；这个函数是 async 的，
        # 之前漏了 await，协程从来没跑过（日志里那条 RuntimeWarning）。
        await self._migrate_fallback_bot_keys()
        # 面板页接口：AstrBot 自带的插件页面机制（views/appearance/index.html），
        # 在面板的「扩展功能 → 图鉴外观」和插件详情的「插件处理器 → 页面」里都能打开，
        # 用框架自己的登录态鉴权。
        self._view_api = DexViewApi(self)
        self._view_api.register()
        if not self._cfg_bool("page_enabled", True):
            logger.info("[command_handbook] 欢迎页服务已在配置里关闭")
            return
        key = sanitize_access_key(self._cfg("page_access_key", ""))
        if not key:
            key = generate_access_key()
            self.config["page_access_key"] = key
            self._save_config()
            logger.info("[command_handbook] 已生成页面访问密钥")
        preferred = self._cfg_int("page_port", DEFAULT_PORT)
        self.server = PageServer(
            self.style, key, preferred, self._page_payload, config=self.config
        )
        try:
            port = await self.server.start()
        except Exception as exc:
            logger.error(f"[command_handbook] 欢迎页服务启动失败：{exc}")
            self.server = None
            return
        logger.info(f"[command_handbook] 欢迎页服务已启动：http://127.0.0.1:{port}/{key}/")
        if not self._base_url():
            raw = self._cfg_str("public_base_url")
            if raw:
                logger.error("[command_handbook] " + LOOPBACK_HINT)
        # 隧道放后台拉：首次会自动下载 cpolar（十几 MB），网络不好要几分钟，
        # 不能卡住插件加载；轮询与指令在这期间照常可用。
        if self._tunnel_task is None or self._tunnel_task.done():
            self._tunnel_task = asyncio.create_task(self._restore_tunnel(port))

    async def _restore_tunnel(self, port: int) -> None:
        """启动时把隧道拉回来——不然每次重启都必然「对外地址不可用」。

        换到 cpolar 后这里简单多了：token 在就行——
        没 token 就什么都不做（等用户粘 token），有 token 就直接拉。
        没装 cpolar 也不让用户管：当场自动下载安装。
        免费版随机地址本来就会重置，拉起来会拿一个新地址写回配置。

        这个函数跑在后台任务里，**整段包一层**：任何一个漏网异常
        都会变成「Task exception was never retrieved」——不响、也没人管。
        """
        try:
            await self._restore_tunnel_inner(port)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[command_handbook] 隧道初始化异常（不影响其他功能）：{exc}")

    async def _restore_tunnel_inner(self, port: int) -> None:
        """启动时把隧道拉回来。

        默认走 **cloudflared 快隧道**：零注册、零登录、零域名，插件自己下载
        二进制、自己拉进程、自己抓地址。这是「不想注册这里注册那里」的那条路。

        用户配了 cpolar token 就自动切到 cpolar（国内节点，地址同样会自动重取）。
        两条路都不需要人干预；`tunnel_mode` 可以强制指定。

        地址每次重开都会变，所以这里必然要拿一个新地址写回配置——
        不然配置里躺着一个已失效的地址，入群发出去就是死链。
        """
        if not self._cfg_bool("tunnel_autostart", True):
            logger.info("[command_handbook] tunnel_autostart 是关的，启动时不自动拉隧道")
            return
        mode = self._cfg_str("tunnel_mode", "quick").lower()
        raw = self._cfg_str("public_base_url")
        if self._base_url() and not (is_cpolar_url(raw) or is_cloudflare_url(raw)):
            # 用户自己配了反代/其他公网地址：不动它
            logger.info("[command_handbook] 对外地址不是插件拉的隧道，请自行确认反代指向本机端口")
            return
        # 自动选择：用户显式指定 mode 时听他的；否则配了 cpolar token 就用
        # cpolar（国内快），没配就走 cloudflared 快隧道。
        if mode == "auto":
            mode = "cpolar" if TunnelManager.has_token() else "quick"
        if mode not in ("quick", "cpolar"):
            logger.warning(f"[command_handbook] tunnel_mode 配成了 {mode}，按 quick 处理")
            mode = "quick"
        if mode == "cpolar" and not TunnelManager.has_token():
            # 想用 cpolar 但没 token：退回快隧道，别让人白等
            logger.info("[command_handbook] 没配 cpolar token，先用 cloudflared 快隧道")
            mode = "quick"
        if mode == "quick":
            logger.info("[command_handbook] 正在拉起 cloudflared 快隧道（没装会自动下载）…")
        else:
            logger.info("[command_handbook] 正在拉起 cpolar 隧道…")
        try:
            url = await self._tunnel.start(port, mode=mode)
        except Exception as exc:
            logger.warning(f"[command_handbook] 隧道自动拉起失败：{exc}")
            return
        if url != raw:
            logger.info(f"[command_handbook] 隧道地址已更新：{raw or '（无）'} → {url}")
        self.config["public_base_url"] = url
        self._save_config()
        self._probe_ok = None
        self._probed_at = 0.0
        # 和守护进程、和图鉴隧道 开 走同一条路：地址变更 → 挂后台探测预热。
        # 没有这一步，AstrBot 重启后新域名在 DNS 上还没铺开，本机探测连续
        # 超时，用户看到的就是「对外地址不通」，于是反复手发 /图鉴隧道 开。
        self._start_probe_warmup()

    async def terminate(self) -> None:
        if self._poller is not None:
            self._poller.cancel()
            self._poller = None
        if self._tunnel_task is not None:
            self._tunnel_task.cancel()
            self._tunnel_task = None
        if self._probe_warmup is not None:
            self._probe_warmup.cancel()
            self._probe_warmup = None
        await self._tunnel.stop()
        if self.server is not None:
            await self.server.stop()
            self.server = None

    # -------------------- 内部状态 --------------------
    def _cfg(self, key: str, default=None):
        """读配置项，**缺失或为 None 时返回 default**。

        为什么必须有这一层：`AstrBotConfig` 继承 dict，它的 `__getattr__`
        在键不存在时返回 **None 而不是抛 AttributeError**。所以
        `getattr(self.config, "page_enabled", True)` 永远拿不到那个 True——
        键缺失时它返回 None，`bool(None)` 是 False。

        这不是假设，是踩过的坑：配置项从 `_conf_schema.json` 收掉之后，
        AstrBot 按 schema 重写配置 JSON，那些键直接消失，于是
        `page_enabled` / `tunnel_autostart` / `group_poll` / `quiet_enabled`
        / `show_builtin_cmds` 全部静默变成 False——表现就是「网页不开了」
        「隧道不自启了」，而日志里只有一句「tunnel_autostart 是关的」。
        """
        value = getattr(self.config, key, None)
        return default if value is None else value

    def _cfg_bool(self, key: str, default: bool = False) -> bool:
        value = self._cfg(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "开")
        return bool(value)

    def _cfg_int(self, key: str, default: int) -> int:
        try:
            return int(self._cfg(key, default))
        except (TypeError, ValueError):
            return default

    def _cfg_str(self, key: str, default: str = "") -> str:
        return str(self._cfg(key, default) or "").strip()

    def _save_config(self) -> None:
        try:
            self.config.save_config()
        except Exception as exc:
            logger.warning(f"[command_handbook] 保存配置失败: {exc}")

    def _load_known_groups(self) -> Tuple[Optional[set], Dict[str, set]]:
        """群列表基线。两层：per_bot 那份驱动「哪个 bot 进了哪个群」，
        并集只留给诊断看。旧文件没有 per_bot 键时返回空 dict——
        首轮只建基线，不会误触发。"""
        try:
            raw = json.loads(
                (self.data_dir / KNOWN_GROUPS_FILE).read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            return None, {}
        except Exception:
            return None, {}
        known = raw.get("known") if isinstance(raw, dict) else None
        if not isinstance(known, list):
            return None, {}
        known_set = {str(item).strip() for item in known if str(item).strip()}
        per_bot_raw = raw.get("per_bot") if isinstance(raw, dict) else None
        per_bot: Dict[str, set] = {}
        if isinstance(per_bot_raw, dict):
            for key, groups in per_bot_raw.items():
                if isinstance(groups, list):
                    per_bot[str(key).strip()] = {
                        str(g).strip() for g in groups if str(g).strip()
                    }
        return known_set, per_bot

    def _save_known_groups(self) -> None:
        try:
            (self.data_dir / KNOWN_GROUPS_FILE).write_text(
                json.dumps(
                    {
                        "known": sorted(self._known_groups),
                        "per_bot": {
                            key: sorted(groups)
                            for key, groups in sorted(self._known_by_bot.items())
                        },
                        "at": time.time(),
                    },
                    ensure_ascii=False, indent=2,
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning(f"[command_handbook] 保存群列表基线失败: {exc}")

    def _platform_instances(self) -> List:
        manager = getattr(self.context, "platform_manager", None)
        return list(getattr(manager, "platform_insts", []) or []) if manager else []

    async def _migrate_fallback_bot_keys(self) -> None:
        """把旧版留下的 `inst_<平台名>_<序号>` 键换成真正的 QQ 号。

        0.6.x 的轮询路径拿不到 QQ（`get_login_info` 在多 bot 下必然失败），
        于是 `known_groups.json` 的 `per_bot` 里躺着一批兜底名，而背景图
        文件是按 QQ 号存的——两边对不上，专属背景整个失效。

        迁移规则：对每个兜底键，用新的身份解析重新解析一遍；解析出了 QQ，
        就把该键下的群基线并到 QQ 键上，并删掉旧键。
        解析不出（比如那个实例已经不在了）就原样保留——只多建基线，
        不会误触发。
        """
        stale = [key for key in self._known_by_bot if is_fallback_key(key)]
        if not stale:
            return
        # 平台名 → 该实例现在解析出来的 key。兜底名里就带着平台名，
        # 拿它把「旧键」对回「现在还在的实例」。
        resolved: Dict[str, str] = {}
        for index, inst in enumerate(self._platform_instances()):
            plat = self._platform_id(inst) or "?"
            resolved[plat] = await self._bot_key_of(inst, index)
        moved = 0
        for old_key in stale:
            # 兜底名是 inst_<平台名>_<序号>，而**平台名本身可以含下划线**
            # （你的就叫「娜莉灵」这种中文名，别人可能叫 my_bot_1）。
            # 所以不能取 parts[1]——那会把 my_bot_1 截成 my。
            # 正确做法：去掉开头的 inst_ 和结尾的 _<序号>，中间整段就是平台名。
            parts = old_key.split("_")
            plat = "_".join(parts[1:-1]) if len(parts) > 2 else ""
            new_key = resolved.get(plat)
            if not new_key or new_key == old_key or is_fallback_key(new_key):
                continue
            groups = self._known_by_bot.pop(old_key, set())
            if groups:
                self._known_by_bot.setdefault(new_key, set()).update(groups)
            for pair in [p for p in self._missing_rounds if p[0] == old_key]:
                self._missing_rounds.pop(pair, None)
            moved += 1
            logger.info(
                f"[command_handbook] bot 身份迁移：{old_key} → {new_key}"
                f"（{len(groups)} 个群的基线已并入）"
            )
        if moved:
            self._known_groups = self._union_of_bot_groups()
            self._save_known_groups()

    def _union_of_bot_groups(self) -> set:
        found: set = set()
        for groups in self._known_by_bot.values():
            found |= groups
        return found

    async def _fetch_groups_per_instance(self) -> List[dict]:
        """逐个 bot 拉群列表。拉不到的实例**不进结果**——
        调用方保留它上一轮的基线，瞬时故障绝不能判成「退出了所有群」。
        一个都没拉到时返回空列表，等价于旧的 None。"""
        rows: List[dict] = []
        for index, inst in enumerate(self._platform_instances()):
            bot = getattr(inst, "bot", None)
            data: Optional[set] = None
            error = ""
            for attr in ("call_api", "call_action"):
                caller = getattr(bot, attr, None)
                if not callable(caller):
                    continue
                try:
                    resp = await asyncio.wait_for(
                        caller("get_group_list", no_cache=True),
                        timeout=GROUP_POLL_TIMEOUT,
                    )
                except TypeError:
                    # 签名不接受 no_cache，去掉重试一次
                    try:
                        resp = await asyncio.wait_for(
                            caller("get_group_list"), timeout=GROUP_POLL_TIMEOUT
                        )
                    except Exception as exc:
                        error = "{} 失败: {}".format(attr, exc)
                        continue
                except Exception as exc:
                    error = "{} 失败: {}".format(attr, exc)
                    continue
                data = self._parse_group_list(resp)
                if data is None:
                    error = "{} 返回了看不懂的东西".format(attr)
                    continue
                error = ""
                break
            if data is None:
                if error and not self._last_poll_error:
                    self._last_poll_error = error
                continue
            rows.append(
                {
                    "key": await self._bot_key_of(inst, index),
                    "groups": data,
                    "inst": inst,
                }
            )
        if not rows and not self._last_poll_error:
            self._last_poll_error = "没有可用平台实例"
        return rows

    async def _bot_key_of(self, inst, index: int) -> str:
        """bot 的稳定标识：QQ 号。拿不到才用兜底名。

        以前这里只有一条 `get_login_info` 的路，而那条路在多 bot 下**必然失败**：
        aiocqhttp 的反向 ws API 需要知道往哪条连接发，没传 self_id、又不在事件
        上下文里、且连接数不止一个时，它直接抛 ApiNotAvailable
        （api_impl.py:129）。群列表轮询三条全中，所以永远拿不到 QQ，
        于是退化成 `inst_<平台名>_<序号>`——而 `/图鉴背景` 存文件用的是
        事件上的 QQ 号，两边对不上，专属背景就整个丢了。

        现在按优先级：
        1. 连接表直读（`_wsr_api_clients` 的键就是 QQ）——零网络、多连接也可用
        2. 事件路径学到的 `platform_id → QQ`
        3. 兜底名（只多建基线，不会误触发）
        """
        cached = self._inst_keys.get(id(inst))
        if cached:
            return cached
        key = self.identity.resolve(inst, index)
        self._inst_keys[id(inst)] = key
        return key

    async def _find_instance_by_key(self, key: Optional[str]):
        """按 bot key（QQ）找平台实例。

        key 是兜底名（inst_*）时只能按「解析结果等于它」匹配；
        key 是 QQ 时优先用学到的 platform_id 精确匹配，避免把
        「另一个 bot 的实例」认成进群的那个。
        """
        if not key:
            return None
        want_platform = self.identity.platform_for_identity(key)
        instances = self._platform_instances()
        for index, inst in enumerate(instances):
            if want_platform and platform_id_of(inst) == want_platform:
                return inst
        for index, inst in enumerate(instances):
            if await self._bot_key_of(inst, index) == key:
                return inst
        return None

    async def _send_via_instance(self, inst, group_id: str, text: str) -> bool:
        """从**这个 bot 自己的连接**直接发群消息。

        框架的 context.send_message 会路由到「第一个成功的实例」：
        两个 bot 同群时你控制不了哪张嘴开口——这正是「A 进群、B 说话」
        的根源。直连 send_group_msg 才能保证欢迎语从刚进群的 bot 嘴里发出。
        auto_escape=True：文本原样发出，不碰 CQ 码解析。
        """
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return False
        bot = getattr(inst, "bot", None)
        for attr in ("call_api", "call_action"):
            caller = getattr(bot, attr, None)
            if not callable(caller):
                continue
            try:
                await asyncio.wait_for(
                    caller(
                        "send_group_msg",
                        group_id=gid,
                        message=text,
                        auto_escape=True,
                    ),
                    timeout=15.0,
                )
                return True
            except Exception as exc:
                logger.warning(f"[command_handbook] bot 直连发送失败({attr}): {exc}")
                continue
        return False

    async def _send_image_via_instance(self, inst, group_id: str,
                                       image: bytes) -> bool:
        """从**这个 bot 自己的连接**直接发群图片。

        以前图片没有直连这条路，`_send_image_to_group` 只走框架路由，
        于是「A 进群、B 发图」。这里补上，语义与文字直连完全一致。

        图片走 OneBot 的 image 段 + base64 data URI：NapCat / Lagrange 都认，
        且不需要落临时文件。框架的 `Image` 组件在这里用不上——它是给事件
        管线用的，直连 API 只认 OneBot 的 message 格式。
        """
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return False
        import base64 as _b64

        payload = "base64://" + _b64.b64encode(image).decode("ascii")
        bot = getattr(inst, "bot", None)
        for attr in ("call_api", "call_action"):
            caller = getattr(bot, attr, None)
            if not callable(caller):
                continue
            try:
                await asyncio.wait_for(
                    caller(
                        "send_group_msg",
                        group_id=gid,
                        message=[{"type": "image", "data": {"file": payload}}],
                    ),
                    timeout=15.0,
                )
                return True
            except Exception as exc:
                logger.warning(f"[command_handbook] bot 直连发图失败({attr}): {exc}")
                continue
        return False

    async def _fetch_group_ids(self) -> Optional[set]:
        """所有 bot 的群并集。拉不到返回 None，别当成空列表。"""
        rows = await self._fetch_groups_per_instance()
        if not rows:
            return None
        found: set = set()
        for row in rows:
            found |= row["groups"]
        return found

    @staticmethod
    def _parse_group_list(resp) -> Optional[set]:
        """兼容几种返回形态：{'data': [...]} / [...] / None。"""
        if resp is None:
            return None
        rows = resp.get("data") if isinstance(resp, dict) else resp
        if not isinstance(rows, list):
            return None
        found = set()
        for item in rows:
            if isinstance(item, dict):
                gid = str(item.get("group_id") or "").strip()
            else:
                gid = str(item or "").strip()
            if gid:
                found.add(gid)
        return found

    @staticmethod
    def _platform_id(inst) -> str:
        """适配器的 meta 在不同版本可能是方法也可能是属性，都得认。"""
        meta = getattr(inst, "meta", None)
        if callable(meta):
            try:
                meta = meta()
            except Exception:
                return ""
        return str(getattr(meta, "id", "") or "")

    def _session_ums(self, group_id: str, platform_id: str = "") -> List[str]:
        """构造群会话 umo。

        `platform_id` 非空时只返回那一个平台的 umo。这是「图片发错 bot」的
        另一半根治点：以前它给**所有**平台实例各生成一个 umo，而
        `context.send_message` 会取第一个 `meta().id` 匹配上的实例
        （star/context.py:677）——多 bot 时那就是第一个，不是对的那个。

        收敛到单一平台后，即使直连失败要走框架路由，也只可能落到对的那条
        连接上，不会串到别的 bot 嘴里。
        """
        if platform_id:
            return [
                "{}:{}:{}".format(
                    platform_id, MessageType.GROUP_MESSAGE.value, group_id
                )
            ]
        umos: List[str] = []
        for inst in self._platform_instances():
            pid = self._platform_id(inst)
            if pid:
                umos.append(
                    "{}:{}:{}".format(
                        pid, MessageType.GROUP_MESSAGE.value, group_id
                    )
                )
        return umos or [
            "aiocqhttp:{}:{}".format(MessageType.GROUP_MESSAGE.value, group_id)
        ]

    async def _send_to_group(self, group_id: str, text: str,
                             via_key: Optional[str] = None) -> bool:
        # 优先从「刚进群的 bot」自己的连接发：多 bot 同群时
        # 框架路由会让别的 bot 抢着开口。
        if via_key:
            inst = await self._find_instance_by_key(via_key)
            if inst is not None and await self._send_via_instance(inst, group_id, text):
                return True
            # 直连没成：回落时**只发给那一个平台**，不要遍历所有 bot
            platform_id = self.identity.platform_for_identity(via_key)
            if platform_id:
                for umo in self._session_ums(group_id, platform_id):
                    try:
                        await self.context.send_message(umo, MessageChain([Plain(text)]))
                        return True
                    except Exception as exc:
                        logger.warning(f"[command_handbook] 主动发消息失败({umo}): {exc}")
                return False
        for umo in self._session_ums(group_id):
            try:
                await self.context.send_message(umo, MessageChain([Plain(text)]))
                return True
            except Exception as exc:
                logger.warning(f"[command_handbook] 主动发消息失败({umo}): {exc}")
        return False

    async def _send_image_to_group(self, group_id: str, image: bytes,
                                   via_key: Optional[str] = None) -> bool:
        """发一张图到群（入群兜底用）。发送失败只记日志，不重试。

        `via_key` 是谁进的群：**必须从它自己嘴里发**。以前这个函数完全
        不吃 via_key，图片只走框架路由，于是「A 进群、B 发图」。
        """
        if via_key:
            inst = await self._find_instance_by_key(via_key)
            if inst is not None and await self._send_image_via_instance(
                inst, group_id, image
            ):
                return True
            platform_id = self.identity.platform_for_identity(via_key)
            if platform_id:
                chain = MessageChain([Image.fromBytes(image)])
                for umo in self._session_ums(group_id, platform_id):
                    try:
                        await self.context.send_message(umo, chain)
                        return True
                    except Exception as exc:
                        logger.warning(f"[command_handbook] 主动发图失败({umo}): {exc}")
                return False
        chain = MessageChain([Image.fromBytes(image)])
        for umo in self._session_ums(group_id):
            try:
                await self.context.send_message(umo, chain)
                return True
            except Exception as exc:
                logger.warning(f"[command_handbook] 主动发图失败({umo}): {exc}")
        return False

    async def _deliver_welcome(self, group_id: str,
                               via_key: Optional[str] = None) -> bool:
        """发一条带链接的入群引导。链接不可用就返回 False。

        发不出去就是发不出去：不登记、不重试、不补发。调用方拿到 False
        会改用图鉴图片兜底，兜底也发不出去就只记一条日志。
        via_key 是谁刚进群的 bot：从它自己的嘴开口。

        探测不通也照样发：快隧道每次重连都换域名，新域名的 DNS 在全球 CDN
        上要几秒到几十秒才铺开，这期间本机探测必然超时。那不是「功能坏了」，
        只是「还没铺开」。所以这里走 tolerant：隧道进程活着、地址拿到了就发。
        """
        link = await self._resolve_link(group_id, tolerant=True)
        if not link:
            return False
        template = (
            self._cfg_str("welcome_text")
            or DEFAULT_WELCOME_TEXT
        )
        await self._send_to_group(group_id, template.replace("{link}", link),
                                  via_key=via_key)
        return True

    async def _on_group_appeared(self, group_id: str,
                                 via_key: Optional[str] = None) -> None:
        """某个 bot 的列表里冒出新群 = 那个 bot 被拉进去了。
        via_key 是谁进的群；多 bot 同群时只有刚进的那个开口。"""
        who = f"（bot {via_key}）" if via_key else ""
        logger.info(f"[command_handbook] 群 {group_id} 新出现在群列表里{who}，按入群处理")
        self._open_quiet(group_id)
        if not self._cfg_bool("welcome_enabled", True):
            return
        if not self._claim_group(group_id):
            return
        if await self._deliver_welcome(group_id, via_key=via_key):
            return
        image = self._render_image(bot_id=via_key)
        if image:
            await self._send_image_to_group(group_id, image, via_key=via_key)

    async def _apply_group_snapshot(self, rows: List[dict]) -> None:
        """应用一轮成功拉取。rows 里每个元素是某个 bot 的群列表。

        首轮成功只建基线，绝不触发——否则一启动就给每个老群发欢迎。
        本轮才首次出现的 bot（新登录/换了 key）也只建基线。
        拉取失败的 bot 不在 rows 里：保留它上一轮的基线——
        瞬时故障不能被误判成「退出了所有群」。
        """
        if not self._known_groups_initialized:
            for row in rows:
                self._known_by_bot[row["key"]] = set(row["groups"])
            summary = "、".join(
                "{} {} 个群".format(row["key"], len(row["groups"])) for row in rows
            ) or "没有实例"
            logger.info(f"[command_handbook] 群列表基线：{summary}")
            self._known_groups_initialized = True
            self._known_groups = self._union_of(rows)
            self._save_known_groups()
            self._poll_ready = True
            return

        for row in rows:
            key = row["key"]
            current = set(row["groups"])
            prev = self._known_by_bot.get(key)
            if prev is None:
                logger.info(
                    f"[command_handbook] bot {key} 第一轮：建群基线（{len(current)} 个群），不触发"
                )
                self._known_by_bot[key] = current
                continue
            arrived = current - prev
            still_known = set(prev)
            # 上一轮在、这一轮不在：先记为「疑似退出」。单轮缺失多半是这次
            # 拉取返回不全，立刻忘记去重状态会让群再出现时重发欢迎；
            # 连续 GROUP_LEAVE_STREAK 轮都不在，才当真的离开了。
            for gid in prev - current:
                pair = (key, gid)
                streak = self._missing_rounds.get(pair, 0) + 1
                if streak >= GROUP_LEAVE_STREAK:
                    self._missing_rounds.pop(pair, None)
                    still_known.discard(gid)
                    self._forget_group(gid)
                    self._save_seen_groups()
                    logger.info(
                        f"[command_handbook] 群 {gid} 连续 {streak} 轮不在 bot {key} 列表里，按退出清理"
                    )
                else:
                    self._missing_rounds[pair] = streak
            for gid in current:
                self._missing_rounds.pop((key, gid), None)
            # 疑似退出的群先留在已知集合里：这样它下一轮若回来，不算「新入群」。
            self._known_by_bot[key] = still_known | current
            for gid in sorted(arrived):
                await self._on_group_appeared(gid, via_key=key)
        fresh = {row["key"] for row in rows}
        stale = {
            gid
            for key, groups in self._known_by_bot.items()
            if key not in fresh
            for gid in groups
        }
        self._known_groups = self._union_of(rows) | stale
        self._save_known_groups()
        self._poll_ready = True

    @staticmethod
    def _union_of(rows: List[dict]) -> set:
        found: set = set()
        for row in rows:
            found |= row["groups"]
        return found

    async def _group_poll_loop(self) -> None:
        await asyncio.sleep(GROUP_POLL_WARMUP)
        while True:
            try:
                rows = await self._fetch_groups_per_instance()
                if rows:
                    await self._apply_group_snapshot(rows)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[command_handbook] 群列表轮询异常: {exc}")
            await asyncio.sleep(GROUP_POLL_INTERVAL)

    def _forget_group(self, group_id: str) -> None:
        self._seen_groups.discard(group_id)
        self._fired_groups.discard(group_id)
        self._quiet.pop(group_id, None)
        for pair in [p for p in self._missing_rounds if p[1] == group_id]:
            self._missing_rounds.pop(pair, None)

    def _forget_bot_left(self, event: AstrMessageEvent) -> None:
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if not isinstance(raw, dict):
            return
        if str(raw.get("notice_type") or "") != "group_decrease":
            return
        self_id = str(event.get_self_id() or "").strip()
        if not self_id or str(raw.get("user_id") or "") != self_id:
            return
        group_id = str(raw.get("group_id") or event.get_group_id() or "").strip()
        if group_id:
            self._forget_group(group_id)
            self._save_seen_groups()
            logger.info(f"[command_handbook] 机器人离开群 {group_id}，已清理入群去重状态")

    def _start_group_poll(self) -> None:
        if not self._cfg_bool("group_poll", True):
            logger.info("[command_handbook] 群列表轮询已在配置里关闭")
            return
        if self._poller is not None and not self._poller.done():
            return
        self._poller = asyncio.create_task(self._group_poll_loop())

    def _load_seen_groups(self) -> set:
        """已见过的群号要落盘，否则重启后所有老群都会被当成新群再发一遍欢迎。"""
        try:
            raw = json.loads(
                (self.data_dir / SEEN_GROUPS_FILE).read_text(encoding="utf-8")
            )
        except Exception:
            return set()
        seen = raw.get("seen") if isinstance(raw, dict) else None
        if not isinstance(seen, list):
            return set()
        return {str(item).strip() for item in seen if str(item).strip()}

    def _save_seen_groups(self) -> None:
        try:
            (self.data_dir / SEEN_GROUPS_FILE).write_text(
                json.dumps({"seen": sorted(self._seen_groups)}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning(f"[command_handbook] 保存群记录失败: {exc}")

    def _render_image(self, commands: Optional[Dict[str, List[dict]]] = None,
                      bot_id: Optional[str] = None) -> Optional[bytes]:
        try:
            return render_help_image(
                self.config, self.style, commands or self.collect_commands(),
                bot_id=bot_id,
            )
        except Exception as exc:
            logger.error(f"[command_handbook] 渲染帮助图失败: {exc}")
            return None

    def _bot_id_for(self, event: AstrMessageEvent) -> Optional[str]:
        """当前事件属于哪个 bot。取 self_id（QQ 号）当 bot 标识。

        顺手把 `QQ ↔ platform_id` 学下来：这是轮询路径唯一的身份来源
        （轮询是后台任务，拿不到事件，只能靠这里学过的东西）。
        """
        getter = getattr(event, "get_self_id", None)
        value = str(getter() or "").strip() if callable(getter) else ""
        identity = sanitize_identity(value)
        if identity:
            platform_getter = getattr(event, "get_platform_id", None)
            platform_id = (
                str(platform_getter() or "").strip() if callable(platform_getter) else ""
            )
            if not platform_id:
                meta = getattr(event, "platform_meta", None)
                platform_id = str(getattr(meta, "id", "") or "").strip()
            if platform_id:
                self.identity.learn(identity, platform_id)
        return identity or None

    def _public_commands(self) -> Dict[str, List[dict]]:
        """页面对公网开放，管理员指令一律不上页。

        不看「显示管理员指令」那个配置：它管的是给谁看的图鉴图片，
        放上公网就等于把 /图鉴重置、/图鉴链接 这类入口也贴出去。
        """
        public: Dict[str, List[dict]] = {}
        for plugin, items in self.collect_commands().items():
            rows = [item for item in items if item.get("permission") != "admin"]
            if rows:
                public[plugin] = rows
        return public

    def _page_payload(self, group_id: str = "") -> dict:
        return build_page_payload(
            config=self.config,
            style=self.style,
            commands=self._public_commands(),
            group_id=group_id,
        )

    def _public_link(self, group_id: str = "") -> Optional[str]:
        if self.server is None:
            return None
        base = self._base_url()
        if not base:
            return None
        return self.server.link(base, group_id)

    def _base_url(self) -> str:
        """对外地址。回环与内网地址都当没填处理。

        因为探测是从这台机器发出的，探 127.0.0.1 必然“通”，
        但群里的人在手机上点，127.0.0.1 指的是他自己的手机；
        192.168.x.x 同理。不在探测之前拦掉，就会报出「已探测通过」这种骗人的话。
        """
        base = self._cfg_str("public_base_url")
        if not base:
            return ""
        if not base.startswith(("http://", "https://")):
            base = "https://" + base
        kind = classify_base_url(base)
        if kind:
            logger.error(
                f"[command_handbook] 「对外访问地址」填的是 {base}（{kind}），"
                "群里的人打不开，已当没填处理。"
            )
            return ""
        return base

    @staticmethod
    def _group_of(event: AstrMessageEvent) -> str:
        getter = getattr(event, "get_group_id", None)
        return str(getter() or "").strip() if callable(getter) else ""

    @staticmethod
    def _is_private(event: AstrMessageEvent) -> bool:
        checker = getattr(event, "is_private_chat", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                pass
        return not HelpDexPlugin._group_of(event)

    async def _probe_public_link(self, retries: int = PROBE_RETRIES) -> bool:
        """自己探一下对外地址通不通。

        探不通就退回发图鉴图片——在群里发一条点不开的死链，比发张图糟得多。
        注意探测只能验证「链路通不通」，验证不了「别人能不能打开」，
        所以回环与内网地址必须由 _base_url() 在探测之前就拦掉。

        刚改完地址或刚换密钥，用 force 立刻重探一次。

        **为什么要重试**：快隧道的地址每次重连都会变，而 trycloudflare.com
        的 DNS 在全球 CDN 上传播要几秒到几十秒。这期间从本机探必然超时
        （aiohttp 的 TimeoutError 连 message 都是空的，日志里只剩一个冒号），
        于是「自启明明成功了，用户看到的却是不通」。所以超时给足、
        失败还要再试，别让一次网络抖动判成功能坏掉。
        """
        probe_url = self._public_link()
        if not probe_url:
            self._probe_ok = False
            self._probed_at = time.time()
            return False
        last_error = ""
        for attempt in range(max(1, int(retries))):
            if attempt:
                await asyncio.sleep(PROBE_RETRY_DELAY * attempt)
            try:
                timeout = aiohttp.ClientTimeout(total=PROBE_TIMEOUT)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(probe_url, allow_redirects=True) as resp:
                        await resp.read()
                        # 能收到 HTTP 响应就说明 DNS 和链路都通，剩下的属于配置问题
                        ok = resp.status < 500
            except asyncio.TimeoutError:
                # Python 3.11 起 TimeoutError 的 str() 是空的，得自己写原因
                last_error = "连接超时（{}s）".format(PROBE_TIMEOUT)
                continue
            except Exception as exc:
                last_error = str(exc) or exc.__class__.__name__
                if "getaddrinfo" in last_error or "Name or service not known" in last_error:
                    # 域名还没解析出来：这是传播延迟，不是配置错误
                    last_error = "域名还没解析出来（{}）".format(last_error)
                continue
            self._probe_ok = ok
            self._probed_at = time.time()
            logger.info(f"[command_handbook] 对外地址探测结果: {'通' if ok else '不通'}（{probe_url}）")
            return ok
        logger.info(f"[command_handbook] 探测对外地址不通（试了 {retries} 次）: {last_error}")
        self._probe_ok = False
        self._probed_at = time.time()
        return False

    def _on_tunnel_url_changed(self, url: str) -> None:
        """守护进程重开隧道后地址会变，必须立刻回写配置。

        不回写的话：入群发的还是旧地址，而旧地址已经作废。
        临时隧道本来就每次重开都换地址，这里就是它“链接能不能用”的关键一环。
        """
        if not url:
            return
        changed = self._cfg_str("public_base_url") != url
        if changed:
            self.config["public_base_url"] = url
            self._save_config()
            self._probe_ok = None
            self._probed_at = 0.0
            logger.info(f"[command_handbook] 隧道地址已更新并写回配置：{url}")
        # 新域名的 DNS 要在全球 CDN 上传播，本机探测会连续超时。
        # 不起个后台任务去等它，用户看到的就永远是「不通」，然后反复手发
        # /图鉴隧道 开——那就不叫自启。这里主动重试到通为止。
        self._start_probe_warmup()

    def _start_probe_warmup(self) -> None:
        """后台把探测刷到「通」为止。

        幂等：已有任务在跑就不重复起。通了立刻停，失败最多试
        PROBE_WARMUP_ATTEMPTS 次，不会无限刷。
        """
        if self._probe_warmup is not None and not self._probe_warmup.done():
            return

        async def warm() -> None:
            for _ in range(PROBE_WARMUP_ATTEMPTS):
                if self._probe_ok is True:
                    return
                await asyncio.sleep(PROBE_WARMUP_DELAY)
                try:
                    if await self._probe_public_link():
                        return
                except Exception:
                    return

        self._probe_warmup = asyncio.create_task(warm())

    async def _resolve_link(
        self, group_id: str = "", force: bool = False, tolerant: bool = False
    ) -> Optional[str]:
        """拿一个可以往群里发的链接。

        `tolerant=True` 用于入群欢迎：隧道进程在跑、地址也拿到了，就发。
        探测不通多半是刚重连、新域名的 DNS 还在传播（本机探不到 ≠ 别人打不开），
        这时候宁可发一条「稍慢几秒才打开」的链接，也不要退回发图片——
        那就成了用户说的「自启没生效」。

        `tolerant=False`（/图鉴链接）照旧如实报状态：不通就说不通，
        但会把后台重试挂上，让下一条指令看到的已经是通的。
        """
        link = self._public_link(group_id)
        if not link:
            return None
        # 存的是插件拉的隧道地址、但进程根本没在跑：不用等探测也知道打不开。
        # 用户自配的反代地址不做这个判定——那种地址的生命周期不归这里管。
        base = self._base_url()
        tunnel_addr = is_cpolar_url(base) or is_cloudflare_url(base)
        if tunnel_addr and not self._tunnel.running():
            self._probe_ok = False
            self._probed_at = time.time()
            self._link_down_reason = (
                "隧道进程没在跑，稍等会自动拉起；也可以发 /图鉴隧道 开 看看。"
            )
            return None
        # 进程在跑但地址还没拿到（刚重开、还在握手）：此时发链接必然是死链
        if tunnel_addr and not self._tunnel.url:
            self._probe_ok = False
            self._probed_at = time.time()
            self._link_down_reason = "隧道刚重开、地址还没就绪，稍等几秒再试。"
            return None
        fresh = (
            self._probe_ok is not None and (time.time() - self._probed_at) < PROBE_TTL
        )
        if fresh and not force:
            if self._probe_ok:
                return link
            # 探测过且不通：隧道在跑说明只是 DNS 还在传播，后台去刷通它
            self._start_probe_warmup()
            return link if tolerant else None
        if await self._probe_public_link():
            return link
        # 探不通：隧道进程活着就挂个后台重试，然后按调用方意图决定发不发
        self._start_probe_warmup()
        if not self._link_down_reason:
            self._link_down_reason = "这个地址现在访问不到"
        return link if tolerant else None

    # -------------------- 入群检测 --------------------
    @staticmethod
    def _is_self_joined(raw, event: AstrMessageEvent) -> bool:
        """只认「Bot 自己进群」，群里别人被拉进来不算。

        框架没有群成员增加事件，OneBot 适配器又把 notice 原样全量转进来，
        所以判据得自己从 raw_message 里读。
        """
        if not isinstance(raw, dict):
            return False
        if str(raw.get("notice_type") or "") != "group_increase":
            return False
        getter = getattr(event, "get_self_id", None)
        self_id = str(getter() or "").strip() if callable(getter) else ""
        return bool(self_id) and str(raw.get("user_id") or "") == self_id

    def _detect_group_join(self, event: AstrMessageEvent) -> Tuple[str, bool]:
        group_id = self._group_of(event)
        if not group_id:
            return "", False
        # 默认 both：通知 + 群列表两条路都用。只认通知会漏（某些 OneBot
        # 实现根本不上报 group_increase），只认群列表首轮又要等 8 秒。
        # 这个项已从面板收掉，老配置里写着什么就照旧用什么。
        mode = self._cfg_str("welcome_detect", "both").lower()
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        notice = str(raw.get("notice_type") or "") if isinstance(raw, dict) else ""
        # 每条都记一条，「入群不触发」这种事光看图猜不出来
        self._recent.append({
            "at": time.strftime("%H:%M:%S"),
            "group": group_id,
            "notice": notice or "（普通消息）",
            "self": str(raw.get("user_id") or "") if isinstance(raw, dict) else "",
        })
        del self._recent[:-20]
        if mode == "off":
            return "", False
        if mode in ("notice", "both") and self._is_self_joined(raw, event):
            return group_id, True
        # 兜底：有些 OneBot 实现不会给自己上报 group_increase，
        # 这时「没见过的群号」就是唯一能救场的信号。
        if mode in ("unknown", "both") and group_id not in self._seen_groups:
            return group_id, True
        # ⚠ 这里**不能**再加「群不在已知列表就算新群」之类的兜底。
        # 已知列表在插件刚装、还没跑过第一轮轮询时是空的，那种兜底会在
        # 预热窗口内把群里**任何一条消息**都当成入群——别人说话也发欢迎语。
        # 群列表这条路已经由 _on_group_appeared 独立处理（它比对的是
        # 「列表里真的多了一个群」，只有机器人自己被拉进去才会多），
        # 不需要在这里重复判断，也不该绕过 welcome_detect。
        return "", False

    def _claim_group(self, group_id: str) -> bool:
        """本次运行里这个群已经发过欢迎就返回 False。

        _fired_groups 故意只在内存：被踢之后重新拉进群会再来一条
        group_increase，那时它已经被清空，所以能再发一次。
        """
        if group_id in self._fired_groups:
            return False
        self._fired_groups.add(group_id)
        if group_id not in self._seen_groups:
            self._seen_groups.add(group_id)
            self._save_seen_groups()
        return True

    async def _force_join(self, event: AstrMessageEvent, group_id: str):
        """手动走一遍「进群」流程，不写已触发名单。

        用来把「检测」和「执行」分开验证：执行这边坏了，一发就能看出来；
        检测那边（收没收到进群通知）靠 /图鉴诊断 判断。
        """
        if not group_id:
            yield event.plain_result(
                "用法：/图鉴入群 试 <群号>（在群里发就默认用当前群）"
            )
            return
        self._open_quiet(group_id)
        try:
            quiet = self._cfg_int("welcome_quiet_seconds", 60)
        except (TypeError, ValueError):
            quiet = 60
        left = self._quiet_left(group_id)
        lines = ["🧪 手动触发一次入群流程（群 {}）。".format(group_id)]
        lines.append(
            "静默窗口：{}".format(
                "已开，还剩 {:.0f} 秒".format(left) if left > 0 else "❌ 没开"
            )
        )
        yield event.plain_result("\n".join(lines))
        link = await self._resolve_link(group_id, tolerant=True)
        if link:
            template = (
                self._cfg_str("welcome_text")
                or DEFAULT_WELCOME_TEXT
            )
            yield event.plain_result(template.replace("{link}", link))
            return
        yield event.plain_result(
            "⚠️ 对外地址不可用，这次退回发图鉴（和真实入群时行为一致）。"
        )
        image = self._render_image(bot_id=self._bot_id_for(event))
        if image:
            yield event.chain_result([Image.fromBytes(image)])
        else:
            yield event.plain_result("👋（图鉴也渲染失败了，看后台日志）")

    def _open_quiet(self, group_id: str) -> None:
        if not self._cfg_bool("quiet_enabled", True):
            return
        try:
            seconds = self._cfg_int("welcome_quiet_seconds", 60)
        except (TypeError, ValueError):
            seconds = 60
        if seconds > 0:
            now = time.time()
            # 顺手清掉过期的，不然没人查的群条目会一直留着
            for gid in [g for g, deadline in self._quiet.items() if deadline <= now]:
                self._quiet.pop(gid, None)
            self._quiet[group_id] = now + seconds

    def _quiet_left(self, group_id: str) -> float:
        deadline = self._quiet.get(group_id, 0.0)
        if deadline <= 0.0:
            return 0.0
        left = deadline - time.time()
        if left <= 0.0:
            self._quiet.pop(group_id, None)
            return 0.0
        return left

    @filter.custom_filter(_BotGroupJoinFilter)
    async def watch_group_join(self, event: AstrMessageEvent):
        """机器人进群：开静默并发引导；机器人离群：清去重，允许同进程重拉再触发。"""
        try:
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            notice = str(raw.get("notice_type") or "") if isinstance(raw, dict) else ""
            if notice == "group_decrease":
                self._forget_bot_left(event)
                return
            group_id, joined = self._detect_group_join(event)
        except Exception as exc:
            # 这里的异常会被框架当异常消息发到群里，必须自己吃掉
            logger.warning(f"[command_handbook] 入群检测异常: {exc}")
            return
        if not joined:
            return
        # 静默和「发不发欢迎语」是两件事，不该绑在一起：
        # 关掉欢迎语但仍要防撞车的情况是存在的。
        self._open_quiet(group_id)
        if not self._claim_group(group_id):
            logger.info(
                f"[command_handbook] 群 {group_id} 这次又收到入群事件，"
                "静默窗口已重开，引导不重复发。"
            )
            return
        logger.info(f"[command_handbook] 群 {group_id} 触发入群引导")
        # 事件上的 self_id 就是「刚进群的 bot」。欢迎语必须从那 bot 自己嘴里发，
        # 不能让同机另一个 bot 替它开口。
        # `_bot_id_for` 除了取 QQ，还会顺手把 QQ ↔ platform_id 学下来——
        # 那是轮询路径唯一的身份来源，别在这里图省事直接读 self_id。
        via_key = self._bot_id_for(event)
        if await self._deliver_welcome(group_id, via_key=via_key):
            return
        # 链接不可用：直接发图鉴兜底，不登记、不重试。
        image = self._render_image(bot_id=via_key)
        if image:
            await self._announce(event, None, image)

    @staticmethod
    async def _announce(event: AstrMessageEvent, text: Optional[str] = None,
                        image: Optional[bytes] = None) -> None:
        """把入群欢迎语当**一条独立消息**发出去。

        之前是用 `yield event.plain_result(...)` 挂到事件管线上的，
        那是错的：star_request 里每个 handler 执行完都会
        `event.clear_result()`，只要后面还有别的 handler（我这个插件自己
        就还有一个 EventMessageType.ALL 的 handler），欢迎语就被清掉，
        永远到不了 RespondStage。表现是「进群那一刻不发，过一会儿才冒出来」。

        而且它本来就该是一条普通消息，不是某条指令的回复——
        没人 @ 机器人，这条消息跟当前这条事件没有语义关系。
        顺带的好处：event.send() 会置 _has_send_oper=True，
        ProcessStage 的 LLM 分支判的就是 `not event._has_send_oper`，
        所以发完这一轮天然不会走 LLM。
        """
        chain = MessageChain()
        if image is not None:
            chain.append(Image.fromBytes(image))
        elif text is not None:
            chain.append(Plain(text))
        try:
            await event.send(chain)
        except Exception as exc:
            logger.warning(f"[command_handbook] 发送入群欢迎语失败: {exc}")

    @filter.on_waiting_llm_request()
    async def guard_llm(self, event: AstrMessageEvent):
        """静默窗口内只拦「自动回话」，带指令输出的不拦。

        这里是唯一真正能拦住 LLM 的地方：钩子里 raise 会被 call_event_hook
        的 except BaseException 吞掉只打日志，请求照发；只有 stop_event 能让
        它返回 True 从而中断。

        但 stop_event 会连本轮的回复一起停掉，所以分两种：
        - 事件上已经带着指令输出（get_result() 不为 None）→ 不拦，让指令发出去
        - 纯粹聊天、没有任何指令输出 → 拦，这就是「静默」压制的对象
        """
        group_id = self._group_of(event)
        if not group_id or self._quiet_left(group_id) <= 0.0:
            return
        getter = getattr(event, "get_result", None)
        result = getter() if callable(getter) else None
        if result is None:
            event.stop_event()

    # -------------------- 对外指令 --------------------
    @filter.command("帮助图鉴", alias={"指令图鉴", "指令速查手册"})
    async def help_image(self, event: AstrMessageEvent):
        """生成一张收录所有指令的图鉴图片"""
        if not self.collect_commands():
            yield event.plain_result("暂时没有收集到任何指令，先确认装了别的插件再试试～")
            return
        image = self._render_image(bot_id=self._bot_id_for(event))
        if image is None:
            yield event.plain_result("图鉴绘制失败了，请看后台日志排查。")
        else:
            yield event.chain_result([Image.fromBytes(image)])
        # 私聊时把网页地址也给他，方便转到需要的地方。
        # 这里也走 tolerant：探测不通通常是新域名还没铺开，不是坏了，
        # 直接把链接给他，让他自己点开看。
        if self._is_private(event):
            link = await self._resolve_link(tolerant=True)
            if link:
                yield event.plain_result(
                    f"网页版也在这儿（每条指令都能一键复制）：\n{link}"
                )

    @filter.custom_filter(_OnlyAtBotFilter)
    async def at_only_help(self, event: AstrMessageEvent):
        """群里只 @ 机器人（不带任何文字）时，直接发送指令速查手册。

        「是不是只 @ 了机器人」由 _OnlyAtBotFilter 在激活阶段就判完了。
        """
        if not self.collect_commands():
            return
        image = self._render_image(bot_id=self._bot_id_for(event))
        if image is None:
            return
        yield event.chain_result([Image.fromBytes(image)])

    @filter.command("图鉴预览")
    async def preview(self, event: AstrMessageEvent):
        """预览当前图鉴样式与自定义状态"""
        if not self.collect_commands():
            yield event.plain_result("暂时没有收集到任何指令，先确认装了别的插件再试试～")
            return
        image = self._render_image(bot_id=self._bot_id_for(event))
        if image is None:
            yield event.plain_result("图鉴绘制失败了，请看后台日志排查。")
            return
        yield event.chain_result([Image.fromBytes(image)])
        yield event.plain_result(self._style_status(self._bot_id_for(event)))

    @filter.command("图鉴帮助")
    async def plugin_help(self, event: AstrMessageEvent):
        """查看指令速查手册自己的用法"""
        yield event.plain_result(HELP_TEXT)

    @filter.command("图鉴搜索", alias={"指令搜索", "帮助搜索"})
    async def search_commands(self, event: AstrMessageEvent):
        """按关键词搜索指令（空格分隔多个词，例如：/图鉴搜索 天气）"""
        query = _arg_after_any(event.message_str, ("图鉴搜索", "指令搜索", "帮助搜索"))
        if not query:
            yield event.plain_result(
                "🔍 用法：/图鉴搜索 <关键词>\n"
                "多个词用空格分隔，例如：/图鉴搜索 天气 预报\n"
                "也可以直接发 /帮助图鉴 看完整图鉴。"
            )
            return
        checker = getattr(event, "is_admin", None)
        try:
            is_admin = bool(checker()) if callable(checker) else False
        except Exception:
            is_admin = False
        # 普通用户永远搜不到管理员指令；管理员搜索时不受「显示管理员指令」开关限制。
        table = self.collect_commands(show_admin=is_admin)
        custom_pairs = _parse_pair_list(self._cfg("custom_cmds", None))
        if custom_pairs:
            table = dict(table)
            table["自定义命令"] = [
                {
                    "command": str(cmd).strip().lstrip("/").strip(),
                    "desc": desc,
                    "permission": "everyone",
                    "aliases": [],
                }
                for cmd, desc in custom_pairs
                if str(cmd).strip().lstrip("/").strip()
            ]
        rows = _search_commands(table, query)
        if not rows:
            yield event.plain_result(
                f"🔍 「{query}」没找到匹配的指令。\n"
                "换个更短的关键词试试，或发 /帮助图鉴 看全部。"
            )
            return
        lines = [f"🔍 「{query}」找到 {len(rows)} 条指令：", ""]
        last_plugin = None
        for plugin, item in rows[:SEARCH_LIMIT]:
            if plugin != last_plugin:
                lines.append(f"【{plugin}】")
                last_plugin = plugin
            command = str(item.get("command") or "")
            desc = str(item.get("desc") or "")
            aliases = [str(alias) for alias in (item.get("aliases") or [])]
            line = f"/{command}"
            if desc:
                line += f" — {desc}"
            if item.get("permission") == "admin":
                line += "（管理员）"
            if aliases:
                line += "（别名：" + "、".join("/" + alias for alias in aliases) + "）"
            lines.append(line)
        if len(rows) > SEARCH_LIMIT:
            lines.append("")
            lines.append(
                f"只显示前 {SEARCH_LIMIT} 条，更多结果请在网页版里搜索（发 /图鉴链接 获取地址）。"
            )
        yield event.plain_result("\n".join(lines))

    # -------------------- 管理员指令 --------------------
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴背景")
    async def set_background(self, event: AstrMessageEvent):
        """上传/重置帮助图背景图（管理员）

        三种用法：
        - 直接发图/图链：只给「当前这个 bot」设背景
        - /图鉴背景 全局 + 图：给所有 bot 设默认背景
        - /图鉴背景 重置：删当前 bot 的；后面跟「全局」则删全局的
        """
        arg = _arg_after(event.message_str, "图鉴背景")
        current_bot = self._bot_id_for(event)
        if arg in ("重置", "复位", "删除"):
            removed = self.style.clear_background(current_bot)
            if removed:
                yield event.plain_result(
                    "✅ 本 bot（{}）的专属背景图已移除。".format(current_bot or "?")
                )
            else:
                yield event.plain_result(
                    "本 bot 没单独设置过背景图，没什么可重置的。\n"
                    "（想删全局默认背景：/图鉴背景 重置 全局）"
                )
            return
        if arg in ("重置 全局", "复位 全局", "删除 全局", "重置全局", "全局重置"):
            removed = self.style.clear_background(None)
            if removed:
                yield event.plain_result("✅ 全局默认背景图已移除。")
            else:
                yield event.plain_result("本来就没设过全局背景图。")
            return
        target_bot: Optional[str] = current_bot
        if arg in ("全局", "默认") or arg.startswith(("全局 ", "默认 ")):
            target_bot = None
            arg = arg[len("全局"):].strip() if arg.startswith("全局") else arg[len("默认"):].strip()
        elif arg.startswith("重置"):
            pass  # 上面的精确匹配已经处理了
        source, error, temp = await self._resolve_image_source(event, arg, "图鉴背景")
        if error:
            yield event.plain_result(error)
            return
        try:
            error = self.style.set_background(source, bot_id=target_bot)
        finally:
            if temp:
                _discard_temp(source)
        if error:
            yield event.plain_result(f"❌ {error}")
            return
        if target_bot:
            yield event.plain_result(
                f"✅ 背景图已更新（只对 bot {target_bot} 生效）。\n"
                "发 /帮助图鉴 看看效果～\n"
                "想给所有 bot 用同一张：发 /图鉴背景 全局 + 图片。"
            )
        else:
            yield event.plain_result(
                "✅ 全局默认背景图已更新（所有没单独设过的 bot 都会用它）。\n"
                "发 /帮助图鉴 看看效果～"
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴logo")
    async def set_logo(self, event: AstrMessageEvent):
        """上传/移除帮助图 Logo（管理员）"""
        arg = _arg_after(event.message_str, "图鉴logo")
        if arg in ("重置", "复位", "删除", "移除"):
            self.style.clear_logo()
            yield event.plain_result("✅ Logo 已移除。")
            return
        source, error, temp = await self._resolve_image_source(event, arg, "图鉴logo")
        if error:
            yield event.plain_result(error)
            return
        try:
            error = self.style.set_logo(source)
        finally:
            if temp:
                _discard_temp(source)
        if error:
            yield event.plain_result(f"❌ {error}")
            return
        yield event.plain_result(
                "✅ Logo 已更新，发 /帮助图鉴 看看效果～\n"
                "（透明底 PNG 效果最好；不透明的图会原样使用，不会自动抠）"
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴基调")
    async def set_tone(self, event: AstrMessageEvent):
        """切换图鉴整体明暗（管理员）

        这是为了解决「背景图一深，整张图就黑黑的」：强制浅色会在背景图上
        叠一层可调强度的白蒙版，文字固定走深色，版面永远是亮的。
        """
        arg = _arg_after(event.message_str, "图鉴基调").strip()
        if not arg:
            lines = [
                "当前基调：{}".format(self.style.tone_label()),
                "背景蒙版强度：{}".format(self.style.bg_overlay_strength),
                "",
                "换基调：/图鉴基调 浅｜深｜自动",
                "  · 浅＝强制浅色，背景图再暗也是亮版面（治「黑黑的」）",
                "  · 深＝强制深色",
                "  · 自动＝跟着背景图明暗走（默认）",
                "",
                "蒙版强度：/图鉴基调 蒙版 <0~100>",
                "  只在设了背景图时起作用，越高背景越淡、字越清晰，0＝完全露出背景图",
            ]
            yield event.plain_result("\n".join(lines))
            return

        # 蒙版强度：/图鉴基调 蒙版 70
        for prefix in ("蒙版", "强度"):
            if arg.startswith(prefix):
                rest = arg[len(prefix):].strip(" ：:=")
                try:
                    value = int(rest)
                except ValueError:
                    yield event.plain_result("请填 0~100 的整数，如 /图鉴基调 蒙版 70")
                    return
                error = self.style.set_bg_overlay_strength(value)
                if error:
                    yield event.plain_result(f"❌ {error}")
                    return
                yield event.plain_result(
                    "✅ 背景蒙版强度已设为 {}，发 /帮助图鉴 看看效果～".format(
                        self.style.bg_overlay_strength
                    )
                )
                return

        error = self.style.set_tone(arg)
        if error:
            yield event.plain_result(f"❌ {error}")
            return
        yield event.plain_result(
            "✅ 基调已切到「{}」，发 /帮助图鉴 看看效果～".format(
                self.style.tone_label()
            )
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴标题")
    async def set_title(self, event: AstrMessageEvent):
        """自定义帮助图大标题（管理员）"""
        arg = _arg_after(event.message_str, "图鉴标题")
        if arg in ("重置", "复位"):
            self.style.set_title(None)
            yield event.plain_result("✅ 标题已恢复为插件配置里的值。")
            return
        if not arg:
            yield event.plain_result(
                f"用法：/图鉴标题 <文字>（当前：{self.style.effective_title(str(getattr(self.config, 'title_help', '') or '指令速查手册'))}）"
            )
            return
        self.style.set_title(arg)
        yield event.plain_result("✅ 标题已更新，发 /帮助图鉴 看看效果～")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴简介")
    async def set_subtitle(self, event: AstrMessageEvent):
        """自定义帮助图简介（管理员）"""
        arg = _arg_after(event.message_str, "图鉴简介")
        if arg in ("重置", "复位"):
            self.style.set_subtitle(None)
            yield event.plain_result("✅ 简介已恢复为插件配置里的值。")
            return
        if not arg:
            yield event.plain_result(
                f"用法：/图鉴简介 <文字>（当前：{self.style.effective_subtitle(str(getattr(self.config, 'title_desc', '') or '这里收录了我会的所有指令'))}）"
            )
            return
        self.style.set_subtitle(arg)
        yield event.plain_result("✅ 简介已更新，发 /帮助图鉴 看看效果～")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴重置")
    async def reset_style(self, event: AstrMessageEvent):
        """恢复图鉴全部默认样式（管理员）"""
        self.style.reset_all()
        yield event.plain_result("✅ 图鉴样式已全部恢复默认（颜色、标题、背景、Logo）。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴入群")
    async def toggle_welcome(self, event: AstrMessageEvent):
        """开关入群欢迎语与进群静默（管理员）"""
        arg = _arg_after(event.message_str, "图鉴入群")
        if arg.startswith("试"):
            rest = arg[len("试"):].replace("：", " ").replace(":", " ")
            gid = (rest.split() or [""])[0] or self._group_of(event)
            async for item in self._force_join(event, gid):
                yield item
            return
        if arg.startswith("允许"):
            raw = arg[len("允许"):].replace("，", " ").replace(",", " ")
            ids = [item for item in raw.split() if item.strip()]
            if not ids:
                yield event.plain_result(
                    "用法：/图鉴入群 允许 123456789（多个群号用空格或逗号隔开）\n"
                    "把这些群从「已触发过」名单里去掉，下次它们来消息时会重新发欢迎语。"
                )
                return
            cleared = [gid for gid in ids if gid in self._seen_groups]
            for gid in ids:
                self._seen_groups.discard(gid)
            if cleared:
                self._save_seen_groups()
            yield event.plain_result(
                "✅ 已清除 {} 个群的记录。".format(len(cleared))
                + ("（这些群本来就还没触发过）" if not cleared else "")
            )
            return
        if arg in ("开", "开启", "启用", "on"):
            enabled = True
        elif arg in ("关", "关闭", "禁用", "off"):
            enabled = False
        elif arg in ("静默开", "静默"):
            self.config["quiet_enabled"] = True
            self._save_config()
            yield event.plain_result("✅ 进群静默已单独打开。")
            return
        elif arg in ("静默关",):
            self.config["quiet_enabled"] = False
            self._save_config()
            yield event.plain_result("✅ 进群静默已单独关掉（欢迎语不受影响）。")
            return
        else:
            lines = [
                "入群欢迎：{}".format(
                    "开" if self._cfg_bool("welcome_enabled", True) else "关"
                ),
                "进群静默：{}".format(
                    "开" if self._cfg_bool("quiet_enabled", True) else "关"
                ),
                "",
                "开关：/图鉴入群 开｜关　　只开关静默：/图鉴入群 静默开｜静默关",
                "让某个群能重新触发：/图鉴入群 允许 <群号>",
                "立刻试一遍发不发：/图鉴入群 试 [群号]（不写已触发名单）",
            ]
            yield event.plain_result("\n".join(lines))
            return
        self.config["welcome_enabled"] = enabled
        self._save_config()
        yield event.plain_result(f"✅ 入群欢迎已{'开启' if enabled else '关闭'}。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴静默")
    async def set_quiet(self, event: AstrMessageEvent):
        """设置进群后多久不自动回话（管理员）"""
        arg = _arg_after(event.message_str, "图鉴静默")
        if not arg:
            current = self._cfg_int("welcome_quiet_seconds", 60)
            yield event.plain_result(
                "进群静默：{}\n".format(f"{current} 秒" if current else "关")
                + "作用：进群后这段时间，别人 @ 我我不会自动回，\n"
                "避免一群机器人刚进群就抢着说话。\n"
                "**指令不受影响**：/帮助图鉴 这类指令随时照常用。\n"
                "改：/图鉴静默 <秒>（0 关掉）"
            )
            return
        try:
            seconds = int(arg)
        except ValueError:
            yield event.plain_result("请填整数秒，如 /图鉴静默 60；0 = 关掉。")
            return
        seconds = max(0, min(3600, seconds))
        self.config["welcome_quiet_seconds"] = seconds
        self._save_config()
        if seconds == 0:
            yield event.plain_result("✅ 已关掉进群静默，进群后别人 @ 我会正常回话。")
        else:
            yield event.plain_result(
                f"✅ 进群静默 {seconds} 秒。\n"
                f"这段时间只压制自动回话，指令照常能用。"
            )

    def _page_status_lines(self) -> List[str]:
        """网页功能到底是开着还是死着，一眼看得出来。"""
        if self.server is None:
            return [
                "欢迎页服务：❌ 没跑（配置里的 page_enabled 是关的？或者启动时报错了，看后台日志）"
            ]
        lines = [f"欢迎页服务：✅ 在跑，本机 127.0.0.1:{self.server.port}（只监听本机）"]
        raw = self._cfg_str("public_base_url")
        kind = classify_base_url(raw if "//" in raw else "//" + raw if raw else "")
        if not raw:
            lines += [
                "对外地址：❌ 没填",
                "所以现在入群发的是图鉴图片，网页功能等于没开。",
            ]
        elif kind == "loopback":
            lines += [
                f"对外地址：❌ {raw}",
                "❗ 这种地址只有这台机器能用，群里的人点 100% 打不开。",
                "探测没用——探的是本机，探 127.0.0.1 当然“通”。",
            ]
        elif kind == "private":
            lines += [
                f"对外地址：⚠️ {raw}",
                "这是内网地址，群里的人在手机上同样打不开。",
            ]
        elif self._probe_ok is True:
            lines.append(f"对外地址：✅ {raw}（已探测通过）")
        elif self._probe_ok is False:
            lines += [
                f"对外地址：❌ {raw}（探测不通）",
                "地址能解析到，但这台机器自己访问不到。",
            ]
        else:
            lines.append(f"对外地址：{raw}（还没探过，发 /图鉴链接 试一次）")
        return lines

    def _panel_url_line(self) -> str:
        """调色面板地址（插件本机 HTTP 服务上的 /panel 备用入口）。

        主入口是 AstrBot 自带的「插件页面」：面板左下「扩展功能 → 图鉴外观」。
        那个页面走 dashboard 登录态，不需要密钥、也不会被公网隧道带出去。
        这里的 /panel 只是给「不在电脑前 / 想直接在浏览器打开」的人用的兜底。
        """
        if self.server is None:
            return "（欢迎页服务没跑，先把配置里的 page_enabled 打开）"
        url = self.server.panel_link()
        return url or "（端口还没就绪，稍等再试）"

    def _setup_guide(self) -> str:
        base = self._base_url()
        if base and self._probe_ok:
            return ""
        mode = self._effective_tunnel_mode()
        if mode == "quick":
            return (
                "\n\n修好只要一条指令：发 /图鉴隧道 开。\n"
                "它走 cloudflared 快隧道——**不用注册、不用登录、不用实名**，\n"
                "没装 cloudflared 也会自己下载。"
            )
        if not TunnelManager.has_token():
            return (
                "\n\n现在走的是 cpolar，还差一个 token：\n"
                "去 https://www.cpolar.com 注册（免费），把后台「验证」页的 "
                "authtoken 发过来：/图鉴隧道 令牌 <token>。\n"
                "不想注册就发 /图鉴隧道 快，切回不用账号的快隧道。"
            )
        return "\n\n修好只要一条指令：发 /图鉴隧道 开，它会拉起 cpolar 隧道并把地址换好。"

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴链接")
    async def show_link(self, event: AstrMessageEvent):
        """发当前网页地址 / 轮换访问密钥（管理员）"""
        arg = _arg_after(event.message_str, "图鉴链接")
        if arg in ("换", "换密钥", "轮换", "换key"):
            new_key = generate_access_key()
            self.config["page_access_key"] = new_key
            self._save_config()
            if self.server is not None:
                self.server.access_key = new_key
            # 换完密钥立刻重探，否则会拿旧探测结果告诉用户「通」
            link = await self._resolve_link(force=True)
            yield event.plain_result(
                f"✅ 访问密钥已轮换，旧链接即刻失效。\n新地址：{link or '（对外地址不通，先把地址配好）'}"
            )
            return
        if self.server is None:
            yield event.plain_result(
                "⚠️ 欢迎页服务没跑起来，网页功能现在是关的。\n"
                + "\n".join(self._page_status_lines())
                + self._setup_guide()
            )
            return
        link = await self._resolve_link(force=True)
        status = "\n".join(self._page_status_lines())
        if not link:
            # 原因要分清：回环/内网是「白填了」，隧道没跑是「重启后正常现象」，
            # 其余才是「真的打不开」。含糊过去只会让人反复试。
            reason = self._link_down_reason
            if not reason:
                raw = self._cfg_str("public_base_url")
                kind = classify_base_url(raw if "//" in raw else "//" + raw if raw else "")
                if kind == "loopback":
                    reason = "❗ 地址白填了（127.0.0.1 / localhost）"
                elif kind == "private":
                    reason = "❗ 地址填的是内网地址，群里的人同样打不开"
                else:
                    reason = "❌ 这个地址打不开"
            yield event.plain_result(
                reason + "\n\n" + status + self._setup_guide()
            )
            return
        yield event.plain_result(
            f"🔗 欢迎页地址：\n{link}\n\n{status}\n"
            "「/图鉴链接 换」可以轮换密钥，旧地址会立刻失效。\n\n"
            "━━━━━━━━━━━━━━\n"
            "🎨 调颜色（推荐，不用记地址）：\n"
            "AstrBot 面板 → 左下「扩展功能」→「图鉴外观」\n"
            "（插件详情的「插件处理器 → 页面」里也能进）\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"备用直连（只在本机有效）：\n{self._panel_url_line()}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "10 个部位都有取色器，右边实时预览。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴面板")
    async def show_panel(self, event: AstrMessageEvent):
        """告诉我图鉴外观面板从哪进（管理员）"""
        lines = [
            "🎨 图鉴外观面板",
            "① 推荐：AstrBot 面板 → 左下「扩展功能」→「图鉴外观」",
            "② 插件详情 → 「插件处理器」→「页面」→「图鉴外观」",
            "这两条都走面板登录态，不用密钥。",
        ]
        if self.server is not None:
            lines += [
                "",
                "③ 本机浏览器直连（备用）：",
                self._panel_url_line(),
            ]
        lines += [
            "",
            "颜色、明暗、卡片不透明度、背景蒙版都能调，右边实时预览。",
        ]
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴隧道")
    async def tunnel(self, event: AstrMessageEvent):
        """开/关公网隧道，切模式，配 cpolar token（管理员）

        开/关/配 token 都是把欢迎页暴露到公网，只认管理员手动下令。

        两条隧道：
        - 快隧道（默认）：cloudflared，**不用注册不用登录**
        - cpolar：国内节点，要注册一次粘 token
        """
        arg = _arg_after(event.message_str, "图鉴隧道")
        if arg in ("关", "关闭", "off", "停止", "停"):
            await self._tunnel.stop()
            self.config["public_base_url"] = ""
            self._save_config()
            self._probe_ok = None
            self._probed_at = 0.0
            yield event.plain_result(
                "✅ 隧道已关，「对外访问地址」也清空了。\n"
                "现在入群发的是图鉴图片。"
            )
            return
        if arg.startswith(("令牌", "token", "Token")):
            rest = arg[len("令牌"):].strip() if arg.startswith("令牌") else arg[5:].strip()
            for sep in ("=", "：", ":"):
                if rest.startswith(sep):
                    rest = rest[len(sep):].strip()
            rest = rest.split()[0] if rest.split() else ""
            if not rest:
                yield event.plain_result(self._token_guide_text())
                return
            try:
                TunnelManager.set_token(rest)
            except TunnelError as exc:
                yield event.plain_result(f"❌ {exc}")
                return
            # 存了 token 就切到 cpolar：用户贴 token 的意图就是用国内节点，
            # 不该再让他多发一条指令去切模式。
            self.config["tunnel_mode"] = "cpolar"
            self._save_config()
            yield event.plain_result("✅ token 已保存，已切到 cpolar。")
            # 顺手直接把隧道拉起来。服务没就绪时不算失败：启动后会自动拉起。
            if self.server is None:
                yield event.plain_result(
                    "欢迎页服务没在跑（page_enabled 关着），重新加载插件后会自动拉起隧道。"
                )
                return
            async for line in self._start_tunnel_flow(event):
                yield line
            return
        # 模式切换：快隧道 / cpolar / 自动
        if arg in ("快", "快隧道", "quick", "cloudflare", "免费"):
            self.config["tunnel_mode"] = "quick"
            self._save_config()
            yield event.plain_result(
                "✅ 已切到 cloudflared 快隧道（不用注册不用登录）。\n"
                "下次发 /图鉴隧道 开 或重启插件时生效。"
            )
            return
        if arg in ("国内", "cpolar", "极点"):
            if not TunnelManager.has_token():
                yield event.plain_result(self._token_guide_text())
                return
            self.config["tunnel_mode"] = "cpolar"
            self._save_config()
            yield event.plain_result(
                "✅ 已切到 cpolar（国内节点）。\n"
                "下次发 /图鉴隧道 开 或重启插件时生效。"
            )
            return
        if arg in ("自动", "auto"):
            self.config["tunnel_mode"] = "auto"
            self._save_config()
            yield event.plain_result(
                "✅ 已设为自动：配了 cpolar token 就用 cpolar，否则用快隧道。"
            )
            return
        if not arg or arg not in ("开", "开启", "on", "启动", "起"):
            yield event.plain_result(self._tunnel_status_text())
            return
        if self.server is None:
            yield event.plain_result("⚠️ 欢迎页服务没跑起来，先把 page_enabled 打开。")
            return
        async for line in self._start_tunnel_flow(event):
            yield line

    def _effective_tunnel_mode(self) -> str:
        """实际会用哪种隧道。auto = 有 token 用 cpolar，否则快隧道。"""
        mode = self._cfg_str("tunnel_mode", "quick").lower()
        if mode == "auto":
            return "cpolar" if TunnelManager.has_token() else "quick"
        if mode not in ("quick", "cpolar"):
            return "quick"
        if mode == "cpolar" and not TunnelManager.has_token():
            return "quick"
        return mode

    async def _start_tunnel_flow(self, event: AstrMessageEvent):
        """拉起隧道 + 探测 + 回写配置。供「令牌」「开」两条路复用。"""
        mode = self._effective_tunnel_mode()
        if mode == "quick":
            if find_cloudflared():
                yield event.plain_result("正在拉起 cloudflared 快隧道，最多等 60 秒…")
            else:
                yield event.plain_result(
                    "首次运行：正在自动下载 cloudflared 并拉起隧道，最多等两三分钟…\n"
                    "（这一步不用你注册、不用你登录）"
                )
        else:
            yield event.plain_result("正在拉起 cpolar 隧道，最多等 45 秒…")
        try:
            url = await self._tunnel.start(self.server.port, mode=mode)
        except TunnelError as exc:
            yield event.plain_result(f"❌ 没开成：\n{exc}")
            return
        except Exception as exc:
            logger.error(f"[command_handbook] 拉起隧道异常: {exc}")
            yield event.plain_result(f"❌ 没开成：{exc}")
            return
        self.config["public_base_url"] = url
        self._save_config()
        self._probe_ok = None
        self._probed_at = 0.0
        # 走和守护进程同一条路：地址变更 → 回写 + 挂后台探测预热。
        # 少了这一步，用户手发 /图鉴隧道 开 拿到的仍是「探测不通」，
        # 于是他会一直手发——那就不叫自启。
        self._on_tunnel_url_changed(url)
        link = await self._resolve_link(force=True)
        if link:
            yield event.plain_result(
                f"✅ 地址已就绪：\n{url}\n\n{self._tunnel_status_text()}"
            )
        else:
            yield event.plain_result(
                f"✅ 隧道已经起来了：\n{url}\n\n"
                "新域名的 DNS 还在全球 CDN 上铺开，本机探测暂时不通，"
                "过十几秒再发 /图鉴链接 就是通的。\n"
                "（期间入群欢迎语照样会带这条链接发出去，不会等你）"
            )

    @staticmethod
    def _token_guide_text() -> str:
        return (
            "📝 cpolar 要注册一次、粘一次 token。\n"
            "\n"
            "1. 手机或电脑打开 https://www.cpolar.com 注册（免费，邮箱就行）\n"
            "2. 登录后找左侧「验证」页，复制那串 authtoken\n"
            "3. 回来发：/图鉴隧道 令牌 <粘上那串>\n"
            "\n"
            "粘完会自动切到 cpolar 并拉起隧道。\n"
            "免费版：1Mbps 带宽，地址会周期性重置（插件会自动适配）。\n"
            "\n"
            "嫌注册麻烦就不用它——默认的 cloudflared 快隧道\n"
            "不需要账号、不需要登录、不需要实名。发 /图鉴隧道 快 切回去。"
        )

    def _tunnel_status_text(self) -> str:
        token, problem = TunnelManager.token_status()
        mode = self._effective_tunnel_mode()
        lines = ["🚇 隧道状态："]
        if problem:
            lines.append("❗ " + problem)
        mode_label = {
            "quick": "cloudflared 快隧道（不用注册）",
            "cpolar": "cpolar（国内节点）",
        }.get(mode, mode)
        lines.append(f"模式：{mode_label}")
        if mode == "quick":
            if find_cloudflared():
                lines.append("cloudflared 已就绪")
            else:
                lines.append("cloudflared 还没装——不用管，开的时候会自动下载。")
        else:
            lines.append("cloudflared 不用管（当前走 cpolar）")
        if self._tunnel.running() and self._tunnel.url:
            lines.append(f"运行中：{self._tunnel.url}")
        else:
            lines.append("没开")
        if token:
            masked = token[:4] + "…" + token[-4:] if len(token) > 10 else "已配置"
            lines.append(f"\ncpolar token：{masked}（已保存）")
        else:
            lines.append("\ncpolar token：没配（不影响默认的快隧道）")
        lines.append("\n开：/图鉴隧道 开　关：/图鉴隧道 关")
        lines.append("切模式：/图鉴隧道 快｜国内｜自动")
        lines.append("⚠️ 开隧道等于把欢迎页开到全互联网（带密钥），链接在群里发过就能被转发。")
        lines.append("隧道只指欢迎页端口，不碰面板 6185。")
        return "\n".join(lines)

    def _framework_traps(self) -> List[str]:
        """框架侧会让入群监听彻底静默失效的三个配置。

        这三个都不是本插件能改的，只能检测出来告诉用户。
        全部来自 AstrBot 源码核实。
        """
        getter = getattr(self.context, "get_config", None)
        if not callable(getter):
            return ["读不到 AstrBot 全局配置，跳过检查"]
        try:
            cfg = getter()
        except Exception as exc:
            return ["读 AstrBot 全局配置失败：{}".format(exc)]
        lines: List[str] = []
        # 陷阱 A：唤醒前缀里有空字符串。群通知事件的消息链是空的，
        # 框架判断 "".startswith("") 为真后去取 messages[0] 会越界崩溃，
        # 整条 pipeline 挂掉，所有插件都不会被调用——而且只在日志里留一行。
        wake = [str(item) for item in (cfg.get("wake_prefix") or [])]
        if any(item.strip() == "" for item in wake):
            lines.append("❌ 框架配置问题：唤醒前缀里有空字符串「」。")
            lines.append("   群通知事件的消息链是空的，框架处理时会越界崩溃，")
            lines.append("   结果是所有插件都不会被调用。去面板把那个空的删掉。")
        platform = cfg.get("platform_settings") or {}
        # 陷阱 B：进群通知的 user_id 就是机器人自己，
        # 打开这个开关会命中框架里最早的那个 return，连 handler 筛选都进不去。
        if platform.get("ignore_bot_self_message"):
            lines.append("❌ 框架配置问题：开启了「忽略机器人自己发送的消息」。")
            lines.append("   进群通知里的 user_id 就是机器人自己，会被这条直接丢掉。")
        # 陷阱 C：非空白名单会把不在名单里的会话整条拦掉
        allow = [str(x).strip() for x in (platform.get("id_whitelist") or []) if str(x).strip()]
        if platform.get("enable_id_white_list") and allow:
            lines.append("⚠️ 框架会话白名单已启用（{} 项）。".format(len(allow)))
            lines.append("   新群不在名单里的事件会被框架丢掉，插件看不见。把群号加进去。")
        # 静默钩子只在 local agent 路径上被调用
        runner = (cfg.get("agent_runner") or {}).get("runner_type", "local")
        if runner != "local":
            lines.append("⚠️ agent_runner 是 {}，静默用的钩子在那条路径上不会被调用。".format(runner))
        if not lines:
            lines.append("✅ 框架配置这边没发现会拦截入群监听的问题")
        return lines

    @filter.command("图鉴轮询")
    async def poll_now(self, event: AstrMessageEvent):
        """手动拉一次群列表，看轮询到底能不能用（所有人可用）"""
        insts = self._platform_instances()
        lines = ["🔍 群列表轮询自检："]
        lines.append("平台实例：{} 个".format(len(insts)))
        lines.append("轮询开关：{}".format(
            "开" if self._cfg_bool("group_poll", True) else "❌ 关着"
        ))
        lines.append("本机服务端口：{}".format(
            self.server.port if self.server is not None else "没跑"
        ))
        lines.append("已记录基线：{} 个群".format(len(self._known_groups)))
        for inst in insts:
            bot = getattr(inst, "bot", None)
            lines.append("  实例 {}：bot={}，有 call_api={}，有 call_action={}".format(
                self._platform_id(inst) or "?",
                type(bot).__name__,
                callable(getattr(bot, "call_api", None)),
                callable(getattr(bot, "call_action", None)),
            ))
        rows = await self._fetch_groups_per_instance()
        if not rows:
            lines.append("")
            lines.append("❌ 拉不到群列表：{}".format(
                self._last_poll_error or "原因不明"
            ))
            lines.append("入群检测现在只剩通知和陌生群号两条路了。")
        else:
            groups = set()
            for row in rows:
                groups |= row["groups"]
            lines.append("")
            lines.append("✅ 拉到了，当前在 {} 个群（{} 个 bot）：{}".format(
                len(groups), len(rows), "、".join(sorted(groups)[:20]) or "（空）"
            ))
            if len(rows) > 1:
                lines.append("多 bot：各自记基线，谁进群由谁发欢迎：")
                for row in rows:
                    lines.append(
                        "  bot {}：{} 个群 {}".format(
                            row["key"], len(row["groups"]),
                            "、".join(sorted(row["groups"])[:12]) or "（无群）",
                        )
                    )
            fresh = groups - self._known_groups
            if self._known_groups:
                lines.append("基线里有 {} 个群，比对差集：{}".format(
                    len(self._known_groups),
                    "、".join(sorted(fresh)) if fresh else "无新增",
                ))
            else:
                lines.append("还没有基线，下一轮轮询会建立（不会误报新群）")
        yield event.plain_result("\n".join(lines))

    @filter.command("图鉴诊断")
    async def diagnose(self, event: AstrMessageEvent):
        """排查进群为什么不发链接（所有人可用）"""
        enabled = self._cfg_bool("welcome_enabled", True)
        try:
            quiet = self._cfg_int("welcome_quiet_seconds", 60)
        except (TypeError, ValueError):
            quiet = 60
        lines = ["🔧 图鉴诊断"]
        lines.append("")
        lines.append("【开关】")
        lines.append("进群引导：{}".format("开" if enabled else "❌ 关着"))
        lines.append("静默（只压制自动回话）：{}{}".format(
            "开" if self._cfg_bool("quiet_enabled", True) else "关",
            "，{} 秒".format(quiet) if quiet else "",
        ))
        lines.append("判定方式：{}".format(_DETECT_LABELS.get(
            self._cfg_str("welcome_detect", "both").lower(),
            self._cfg_str("welcome_detect", "both"))))

        lines.append("")
        lines.append("【链接】")
        lines.append("隧道：{}".format(
            "在跑，地址 {}".format(self._tunnel.url or "（还没就绪）")
            if self._tunnel.running() else "❌ 没跑"
        ))
        base = self._base_url()
        lines.append("对外地址：{}".format(base or "❌ 没配（会退回发图鉴，不发死链）"))

        lines.append("")
        lines.append("【检测】")
        lines.append("群列表轮询：{}".format(
            "开，已知 {} 个群".format(len(self._known_groups))
            if (self._poller is not None and self._cfg_bool("group_poll", True))
            else "❌ 没开"
        ))
        lines.append("已触发过的群：{} 个".format(len(self._seen_groups)))
        if self._seen_groups:
            lines.append("  " + "、".join(sorted(self._seen_groups)[:12]))
            lines.append("  想让某群重新触发：/图鉴入群 允许 <群号>")
        live = {g: s for g, s in self._quiet.items() if s > 0}
        if live:
            lines.append("静默进行中：{}".format(
                "、".join("{}剩{:.0f}秒".format(g, s) for g, s in live.items())))

        lines.append("")
        if self._recent:
            lines.append("【最近 10 条群事件】")
            for row in self._recent[-10:]:
                mark = ""
                if row["notice"] == "group_increase" and row["self"]:
                    mark = "（机器人自己）"
                lines.append("  {} 群{}  {}{}".format(
                    row["at"], row["group"], row["notice"], mark))
        else:
            lines.append("【❌ 一条群事件都没收到】")
            lines.append("说明框架在插件之前就把事件丢了，插件根本没机会看见。")
            lines.append("去面板 → 配置 → 会话白名单，把群号加进去，或关掉白名单。")

        lines.append("")
        lines.append("【框架配置】")
        lines.extend("  " + item for item in self._framework_traps())
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴页面")
    async def show_group_page(self, event: AstrMessageEvent):
        """查看某个群的网页专属配置（管理员）"""
        arg = _arg_after(event.message_str, "图鉴页面")
        group_id = arg.split()[0] if arg else self._group_of(event)
        if not group_id:
            yield event.plain_result("用法：/图鉴页面 <群号>（在群里发就默认看当前群）")
            return
        override = parse_group_override(self.config, group_id)
        link = self._public_link(group_id)
        yield event.plain_result(
            f"群 {group_id} 的网页：\n{describe_override(override)}\n\n"
            f"专属地址：{link or '（还没配对外访问地址）'}\n"
            "改法：插件配置里的「按群定制页面」，一行一条，"
            "格式是 群号|标题|简介|规则1;规则2;规则3，留空的那项不覆盖。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("图鉴规则")
    async def set_rules(self, event: AstrMessageEvent):
        """改网页顶部的使用规则（管理员）"""
        arg = _arg_after(event.message_str, "图鉴规则")
        if arg in ("重置", "复位", "清空"):
            self.config["page_rules"] = []
            self._save_config()
            yield event.plain_result("✅ 网页使用规则已清空。")
            return
        current = [str(line) for line in (self._cfg("page_rules", []) or [])]
        if not arg:
            listing = "\n".join(f"{i}. {line}" for i, line in enumerate(current, 1))
            yield event.plain_result(
                "用法：/图鉴规则 <文字>，一行一条\n"
                f"当前规则：\n{listing or '（空）'}"
            )
            return
        rules = [line.strip() for line in arg.splitlines() if line.strip()]
        self.config["page_rules"] = rules
        self._save_config()
        yield event.plain_result(f"✅ 已写入 {len(rules)} 条规则，刷新网页就能看到。")

    # -------------------- 图片来源 --------------------
    async def _resolve_image_source(
        self, event: AstrMessageEvent, arg: str, command_name: str
    ) -> Tuple[Optional[str], Optional[str], bool]:
        """返回 (图片本地路径, 错误提示, 是否为临时文件)，前两者互斥。

        第三项为 True 表示路径是本插件下载到临时目录的，调用方用完要删掉。
        """
        for comp in _image_components(event):
            try:
                path = await comp.convert_to_file_path()
            except Exception as exc:
                logger.warning(f"[command_handbook] 图片转存失败: {exc}")
                continue
            if path and os.path.isfile(path):
                return str(path), None, False
        url_match = _URL_RE.search(arg)
        if url_match:
            url = url_match.group(0).rstrip("，。！？!?,.")
            downloaded = await self._download_image(url)
            if downloaded:
                return downloaded, None, True
            return None, "❌ 图片下载失败，请检查链接（限 http/https，不超过 20MB）。", False
        return None, NO_IMAGE_TIP.format(command_name), False

    async def _download_image(self, url: str) -> Optional[str]:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                    if resp.status != 200:
                        return None
                    content_type = resp.headers.get("Content-Type", "")
                    data = await resp.read()
        except Exception as exc:
            logger.warning(f"[command_handbook] 下载图片失败: {exc}")
            return None
        if len(data) > _MAX_DOWNLOAD_BYTES or not data:
            return None
        ext = ".png"
        if content_type.startswith("image/"):
            subtype = content_type.split("/", 1)[1].split(";")[0].strip().lower()
            if subtype in ("jpeg", "jpg", "png", "webp", "gif", "bmp"):
                ext = ".jpg" if subtype == "jpeg" else f".{subtype}"
        else:
            for signature, sig_ext in _IMAGE_SIGNATURES:
                if data.startswith(signature):
                    ext = sig_ext
                    break
        fd, path = tempfile.mkstemp(suffix=ext, prefix="command_handbook_")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        except Exception:
            os.unlink(path)
            return None
        return path

    # -------------------- 样式状态 --------------------
    def _style_status(self, bot_id: Optional[str] = None) -> str:
        lines = ["🎨 当前图鉴自定义状态："]
        own_bg = bool(bot_id) and (self.style.data_dir / background_file_name(bot_id)).is_file()
        global_bg = (self.style.data_dir / "background.img").is_file()
        customized = bool(self.style.colors) or self.style.has_any_background() or self.style.logo_path()
        if bot_id:
            if own_bg:
                lines.append(f"背景图：本 bot（{bot_id}）有专属背景")
            elif global_bg:
                lines.append(f"背景图：本 bot 用全局背景（发图可直接给本 bot 设专属的）")
            else:
                lines.append("背景图：未设置（默认浅色渐变）")
        else:
            lines.append(
                "背景图：{}".format("已设置全局默认" if global_bg else "未设置（默认浅色渐变）")
            )
        others = [b for b in self.style.list_bot_backgrounds() if b != bot_id]
        if others:
            lines.append("其他 bot 的专属背景：{} 个".format(len(others)))
        lines.append(f"Logo：{'已设置' if self.style.logo_path() else '未设置'}")
        changed = [key for key in COLOR_KEYS if key in self.style.colors]
        lines.append(f"自定义颜色：{('、'.join(changed)) if changed else '无'}")
        lines.append(f"标题：{self.style.title_override or '默认'}")
        lines.append(f"简介：{self.style.subtitle_override or '默认'}")
        lines.append(
            f"基调：{self.style.tone_label()}"
            + (
                "（背景蒙版 {}）".format(self.style.bg_overlay_strength)
                if self.style.tone != "auto"
                else ""
            )
        )
        lines.append("调颜色（有色块+实时预览）：")
        lines.append("  " + self._panel_url_line().replace("\n", "\n  "))
        lines.append("全部恢复默认可用 /图鉴重置" if customized else "全部都是默认样式，用 /图鉴帮助 看怎么装扮～")
        lines.append("")
        lines.extend(self._collect_diagnostic())
        return "\n".join(lines)

    def _collect_diagnostic(self) -> List[str]:
        """到底识别到了什么、漏了什么。

        「图鉴里怎么没有 XX」这类问题，光看图猜不出来，得把扫描结果摊开。
        """
        lines = ["🔍 识别结果："]
        try:
            stars = [star for star in self.context.get_all_stars() if star.activated]
        except Exception as exc:
            return lines + [f"读插件列表失败：{exc}"]

        table = self.collect_commands()
        total = sum(len(rows) for rows in table.values())
        public = {k: [r for r in v if r.get("permission") != "admin"] for k, v in table.items()}
        public = {k: v for k, v in public.items() if v}
        shown = sum(len(v) for v in public.values())
        lines.append(f"已启用插件 {len(stars)} 个，扫描到 {len(table)} 个可列的")
        lines.append(f"图鉴（图片）共 {total} 条；网页只显示非管理员指令 {shown} 条")
        blacked = sorted(
            {
                (getattr(s, "display_name", "") or getattr(s, "name", "") or "?")
                for s in stars
                if (getattr(s, "name", "") or "") in SKIP_STARS
            }
        )
        if blacked:
            lines.append("框架本体不列：" + "、".join(blacked))
        blacklisted = [
            (getattr(s, "display_name", "") or getattr(s, "name", "") or "?")
            for s in stars
            if (getattr(s, "name", "") or getattr(s, "display_name", "")) in set(
                self._cfg("plugin_blacklist", []) or []
            )
        ]
        if blacklisted:
            lines.append("被黑名单挡住：" + "、".join(sorted(set(blacklisted))))
        if not table:
            lines.append("⚠️ 一条指令都没扫到，确认装了别的插件，且没全被黑名单挡了。")
        return lines

    # -------------------- 指令收集 --------------------
    def _permission_level(self, handler: StarHandlerMetadata) -> str:
        for event_filter in handler.event_filters:
            if isinstance(event_filter, PermissionTypeFilter):
                return (
                    "admin"
                    if event_filter.permission_type == PermissionType.ADMIN
                    else "member"
                )
        return "everyone"

    def _display_name_map(self) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        raw = self._cfg("plugin_display_names", []) or []
        if not isinstance(raw, list):
            return mapping
        for item in raw:
            if not isinstance(item, str):
                continue
            text = item.strip()
            for sep in (":", "："):
                if sep in text:
                    left, right = text.split(sep, 1)
                    left, right = left.strip(), right.strip()
                    if left and right:
                        mapping[left] = right
                    break
        return mapping

    def collect_commands(self, show_admin: Optional[bool] = None) -> Dict[str, List[dict]]:
        """收集所有已激活插件的指令。

        返回 {插件显示名: [{command, desc, permission, aliases}]}。
        command 是完整路径（指令组的子指令带组名前缀），aliases 是其余命令名/别名。
        show_admin 传 None 时按配置「显示管理员指令」决定；搜索时由调用方显式指定。
        """
        result: Dict[str, List[dict]] = {}
        try:
            stars = [star for star in self.context.get_all_stars() if star.activated]
        except Exception as exc:
            logger.error(f"[command_handbook] 获取插件列表失败: {exc}")
            return {}

        name_map = self._display_name_map()
        show_all = (
            self._cfg_bool("show_all_cmds", False)
            if show_admin is None
            else bool(show_admin)
        )
        show_builtin = self._cfg_bool("show_builtin_cmds", True)
        blacklist = set(self._cfg("plugin_blacklist", []) or [])
        seen: Dict[tuple, dict] = {}

        for star in stars:
            star_name = getattr(star, "name", "") or ""
            if star_name in SKIP_STARS:
                continue
            if star_name == "builtin_commands" and not show_builtin:
                continue
            module_path = getattr(star, "module_path", None)
            star_cls = getattr(star, "star_cls", None)
            if not star_name or not module_path or star_cls is None:
                continue

            display_name = (
                (getattr(star, "display_name", "") or "").strip()
                or name_map.get(star_name, "")
                or star_name
            )
            if star_name in blacklist or display_name in blacklist:
                continue

            for handler in star_handlers_registry:
                if not isinstance(handler, StarHandlerMetadata):
                    continue
                if handler.handler_module_path != module_path:
                    continue
                names: List[str] = []
                for event_filter in handler.event_filters:
                    if not isinstance(event_filter, (CommandFilter, CommandGroupFilter)):
                        continue
                    try:
                        candidates = event_filter.get_complete_command_names()
                    except Exception:
                        candidates = []
                    for name in candidates or []:
                        text = str(name or "").strip()
                        if text and text not in names:
                            names.append(text)
                if not names:
                    continue
                command_name = names[0]
                # 别名在框架里存在 set 中，遍历顺序不稳定；排序保证每次显示一致。
                aliases = sorted(names[1:])
                permission = self._permission_level(handler)
                if permission == "admin" and not show_all:
                    continue
                desc = (handler.desc or "").strip().splitlines()[0].strip() if handler.desc else ""
                key = (display_name, command_name, desc, permission)
                existing = seen.get(key)
                if existing is not None:
                    for alias in aliases:
                        if alias not in existing["aliases"]:
                            existing["aliases"].append(alias)
                    continue
                item = {
                    "command": command_name,
                    "desc": desc,
                    "permission": permission,
                    "aliases": aliases,
                }
                seen[key] = item
                result.setdefault(display_name, []).append(item)
        return result
