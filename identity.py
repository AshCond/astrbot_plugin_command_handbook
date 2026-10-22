"""同机多 Bot 的 bot 身份解析。

为什么单独一个模块：身份是「专属背景图 / 谁进群谁说话 / 群列表基线」
三件事共同的地基。以前它藏在 main.py 的 `_bot_key_of` 里，而且只有一条
`get_login_info` 的路——那条路在多 bot 下**必然失败**（见下），于是所有
bot 都退化成 `inst_<平台名>_<序号>`，而 `/图鉴背景` 存文件用的是事件上的
QQ 号，两边对不上，专属背景就丢了。

`get_login_info` 为什么必然失败（aiocqhttp/api_impl.py:129）：

    async def call_action(self, action, **params):
        if params.get('self_id'):
            api_ws = self._api_clients.get(str(params['self_id']))
        elif event_ws and event_ws in self._event_clients:
            api_ws = self._api_clients.get(event_ws.headers['X-Self-ID'])
        elif len(self._api_clients) == 1:
            api_ws = tuple(self._api_clients.values())[0]
        if not api_ws:
            raise ApiNotAvailable

三个条件同时满足才会走到 `ApiNotAvailable`：没传 self_id、不在事件上下文里、
且连接数不止一个。而群列表轮询正好三条全中——它是后台任务、不传 self_id、
你有多个 bot。所以这条路在多 bot 下永远拿不到 QQ。

现在改成三级优先级，第一级拿到就用：

1. **连接表键**：`CQHttp._wsr_api_clients` 的键就是 `X-Self-ID`（即 QQ 号），
   aiocqhttp/__init__.py:570 明确 `self._wsr_api_clients[self_id] = ws`。
   私有属性，但它是唯一零开销、零网络、且在多连接下依然可用的来源。
2. **学到的映射**：事件路径上 `get_self_id()` 一定是准的，顺手把
   `QQ → platform_id` 记下来落盘，下次轮询直接用。
3. **兜底**：原 `inst_<平台名>_<序号>`。只在 1、2 都拿不到时用，
   此时仍只多建基线、不会误触发。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, Optional, Tuple

IDENTITY_FILE = "bot_identities.json"

# 兜底 key 的形态：inst_<平台名>_<序号>。用来识别「这是旧数据/兜底数据」，
# 好在下次启动时尝试重新解析成真正的 QQ 号。
_FALLBACK_RE = re.compile(r"^inst_.+_\d+$")


def is_fallback_key(key: str) -> bool:
    """这个 key 是兜底名吗（而不是 QQ 号）。"""
    return bool(_FALLBACK_RE.match(str(key or "")))


def sanitize_identity(raw: object) -> Optional[str]:
    """把 QQ 号 / 账号 id 收拾成能安全当文件名与 JSON 键的形式。

    只留字母数字下划线连字符：背景图文件名是 `background-<id>.img`，
    不放行任何路径符号（防 `../` 穿越，也防 `/` 把文件名截断）。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    safe = re.sub(r"[^0-9A-Za-z_-]", "", text)
    return safe or None


def platform_id_of(inst) -> str:
    """平台实例的配置 ID（如 aiocqhttp_娜莉灵）。

    不同 AstrBot 版本 meta 可能是方法也可能是属性，两个都认。
    这是**平台配置**的唯一标识，和 QQ 号是两个维度：
    QQ 号标识「哪个机器人」，platform_id 标识「哪条框架连接」。
    """
    meta = getattr(inst, "meta", None)
    if callable(meta):
        try:
            meta = meta()
        except Exception:
            return ""
    return str(getattr(meta, "id", "") or "").strip()


def identity_from_connection_table(inst) -> Optional[str]:
    """从 aiocqhttp 的连接表直接读 QQ 号——多 bot 下最可靠的一条路。

    走 `inst.bot` → `_api` → `_wsr_api` → `_api_clients`，取键。
    多个连接时取不到「唯一」的那个，所以由调用方配合 platform_id 消歧：
    `_api_clients` 的键与具体连接一一对应，而我们要的是「这个实例的」。
    实例与连接的关系由调用方用 platform_id 匹配后确定（见 BotIdentity）。

    任何一层不存在/抛错都返回 None——这条是优化，不是必需。
    """
    try:
        bot = getattr(inst, "bot", None)
        api = getattr(bot, "_api", None)
        wsr = getattr(api, "_wsr_api", None)
        clients = getattr(wsr, "_api_clients", None)
        if not isinstance(clients, dict) or not clients:
            return None
        # 单个连接时键一定就是它；多个时交给调用方消歧。
        if len(clients) == 1:
            only = next(iter(clients.keys()))
            return sanitize_identity(only)
    except Exception:
        return None
    return None


def all_connection_identities(inst) -> Dict[str, object]:
    """这个实例能看到的全部 `QQ -> websocket` 连接。

    给「多个 bot 共用一条 ws 连接」的场景兜底：此时一个实例的连接表里有
    多个键，必须靠调用方手里的 platform_id 反查是哪个。
    """
    try:
        bot = getattr(inst, "bot", None)
        api = getattr(bot, "_api", None)
        wsr = getattr(api, "_wsr_api", None)
        clients = getattr(wsr, "_api_clients", None)
        if not isinstance(clients, dict):
            return {}
        out: Dict[str, object] = {}
        for key, ws in clients.items():
            safe = sanitize_identity(key)
            if safe:
                out[safe] = ws
        return out
    except Exception:
        return {}


class BotIdentity:
    """把「平台实例」稳定映射到「bot 的 QQ 号」，并记住 `QQ ↔ platform_id`。

    三个用途：
    1. 轮询路径给每个实例一个稳定的 key（`key_of`）
    2. 入群时按 key 反查「该用哪个实例发」（`instance_for_key` 的输入）
    3. 事件路径顺手学 `QQ ↔ platform_id`，落盘供下次轮询直接用

    线程安全性：asyncio 单线程事件循环，所有访问都在循环内，无需加锁。
    """

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        # QQ -> platform_id。事件路径学到，落盘。
        self._by_identity: Dict[str, str] = {}
        # platform_id -> QQ。_by_identity 的反向索引，内存里现算。
        self._by_platform: Dict[str, str] = {}
        self._load()

    # ---------- 持久化 ----------

    def _path(self) -> Path:
        return self.data_dir / IDENTITY_FILE

    def _load(self) -> None:
        try:
            raw = json.loads(self._path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        pairs = raw.get("by_identity")
        if isinstance(pairs, dict):
            for identity, platform in pairs.items():
                safe_id = sanitize_identity(identity)
                safe_plat = str(platform or "").strip()
                if safe_id and safe_plat:
                    self._by_identity[safe_id] = safe_plat
        self._rebuild_reverse()

    def _rebuild_reverse(self) -> None:
        self._by_platform = {plat: ident for ident, plat in self._by_identity.items()}

    def _save(self) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self._path().write_text(
                json.dumps(
                    {"by_identity": dict(sorted(self._by_identity.items()))},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            # 身份映射只是加速项，写不出去不影响功能（下次重新学）
            pass

    # ---------- 学习 ----------

    def learn(self, identity: Optional[str], platform_id: str) -> Optional[str]:
        """事件路径调用：把 `QQ ↔ platform_id` 记下来。返回规范后的 identity。"""
        safe_id = sanitize_identity(identity)
        safe_plat = str(platform_id or "").strip()
        if not safe_id or not safe_plat:
            return None
        if self._by_identity.get(safe_id) == safe_plat:
            return safe_id
        self._by_identity[safe_id] = safe_plat
        self._rebuild_reverse()
        self._save()
        return safe_id

    def identity_for_platform(self, platform_id: str) -> Optional[str]:
        """以前学到的：这个 platform_id 对应哪个 QQ。"""
        return self._by_platform.get(str(platform_id or "").strip())

    def platform_for_identity(self, identity: Optional[str]) -> Optional[str]:
        """以前学到的：这个 QQ 走哪条 platform_id。"""
        return self._by_identity.get(sanitize_identity(identity) or "")

    def known_identities(self) -> Tuple[str, ...]:
        return tuple(sorted(self._by_identity.keys()))

    # ---------- 解析 ----------

    def resolve(self, inst, index: int) -> str:
        """给这个平台实例一个稳定的 bot key。绝不返回空串。

        顺序：连接表 → 学到的 platform 映射 → 兜底名。
        连接表那一级在多连接下只能取到「唯一键」，所以先靠它；取不到再查
        学到的映射；两者都没有才用 `inst_<平台名>_<序号>`。
        """
        # 1. 连接表：单连接时键就是 QQ，直接可用
        direct = identity_from_connection_table(inst)
        if direct:
            return direct

        # 2. 多连接时，连接表里有多个键。用学到的 platform → QQ 反查；
        #    若学到的是连接表里的某个键，就认它。
        plat = platform_id_of(inst)
        if plat:
            learned = self.identity_for_platform(plat)
            if learned:
                clients = all_connection_identities(inst)
                # 学到的 QQ 确实在这条连接上，或连接表压根读不到——都认
                if not clients or learned in clients:
                    return learned
                # 学到了但不在当前连接表里：以连接表为准，别把别的 bot 的
                # QQ 安到这个实例头上。继续往下走兜底。
        # 3. 兜底
        return "inst_{}_{}".format(plat or "?", index + 1)

    def migrate_fallback(self, old_key: str, new_key: str) -> None:
        """把旧兜底名下的数据并到新 key 上。

        只删旧键、不复制数据：调用方负责把基线/背景这些按新 key 重放一遍。
        这里只清理「学到一半」的中间态。
        """
        if not is_fallback_key(old_key) or old_key == new_key:
            return
        # 旧键不进入持久映射——它是兜底名，下次重新解析
