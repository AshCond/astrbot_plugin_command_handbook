import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

# 背景图拍平时衬在底下的颜色。为什么是白：用户传的图绝大多数是给浅色版面
# 用的，白底最不容易把画面整体压暗；而且拍平后的图仍会被蒙版和卡片覆盖，
# 这层底色只在透明区域露出。
FLATTEN_BACKDROP = (255, 255, 255)

# 拍平后的最大边长。原图动辄 4K，全尺寸存既费磁盘又拖慢每次渲染
# （渲染时要缩放 + 求亮度）。900px 是图鉴图片的宽度，2 倍留出余量。
MAX_FLATTEN_EDGE = 2048

# 部位名 -> (默认值, 是否渐变双值)。
# 默认浅色亮蓝风：近白底 + 鲜艳蓝点缀，简洁不花哨。
COLOR_KEYS: Dict[str, Tuple[List[str], bool]] = {
    "背景": (["#EEF5FF", "#D9E7FF"], True),
    "标题": (["#0C1B33"], False),
    "副标题": (["#54658A"], False),
    "区块": (["#1E2F55"], False),
    "指令": (["#2563EB"], False),
    "描述": (["#5A6B85"], False),
    "强调": (["#3B82F6"], False),
    "卡片": (["#FFFFFF"], False),
    "边框": (["#C9DCF7"], False),
    "页脚": (["#8794B3"], False),
}

BACKGROUND_FILE = "background.img"


def background_file_name(bot_id: Optional[str]) -> str:
    """每个 bot 一份背景图：background-<bot>.img；全局背景是 background.img。

    bot_id 只保留字母数字下划线连字符，其余字符剔除（防路径穿越）；
    剔完为空就当全局处理。
    """
    if not bot_id:
        return BACKGROUND_FILE
    safe = re.sub(r"[^0-9A-Za-z_-]", "", str(bot_id))
    if not safe:
        return BACKGROUND_FILE
    return f"background-{safe}.img"
LOGO_FILE = "logo.img"
STYLE_FILE = "style.json"

VALID_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


def parse_hex(value: str) -> Optional[Tuple[int, int, int, int]]:
    """把 #RGBHex / #RRGGBBAA 解析成 RGBA 元组，不合法返回 None。"""
    text = (value or "").strip()
    match = _HEX_RE.match(text)
    if not match:
        return None
    hex_str = match.group(1)
    r, g, b = int(hex_str[0:2], 16), int(hex_str[2:4], 16), int(hex_str[4:6], 16)
    a = int(hex_str[6:8], 16) if len(hex_str) == 8 else 255
    return (r, g, b, a)


def flatten_to_opaque(src_path: Path, dst_path: Path) -> Optional[str]:
    """把图片拍平为**不透明**后另存。

    背景图一律不透明：QQ 里对带 alpha 的 PNG 渲染不可控（有的客户端把透明
    显示成黑块、有的显示成灰棋盘），而图鉴背景本来就是要铺满整张图的，
    透明区域没有任何意义。所以上传这一刻就把它拍平，之后所有渲染路径
    拿到的都是普通 RGB 图，不需要再判断有没有 alpha。

    拍平方式：透明区域衬白底，不透明区域原样保留。**不做任何抠图/去白**——
    以前那套「自动去近白像素」会把白眼球、白色装饰一起抠掉，很怪。

    Logo 不走这里：Logo 需要保留透明通道（它是贴在角落的小图，
    透明才能和背景融合）。
    """
    try:
        image = Image.open(src_path)
    except Exception as exc:
        return f"打不开这张图片：{exc}"

    try:
        if image.mode in ("RGBA", "LA", "PA"):
            image = image.convert("RGBA")
            backdrop = Image.new("RGB", image.size, FLATTEN_BACKDROP)
            backdrop.paste(image, mask=image.split()[-1])
            image = backdrop
        elif image.mode == "P":
            # 调色板模式可能带透明索引，先转 RGBA 再判
            image = image.convert("RGBA")
            backdrop = Image.new("RGB", image.size, FLATTEN_BACKDROP)
            backdrop.paste(image, mask=image.split()[-1])
            image = backdrop
        elif image.mode != "RGB":
            image = image.convert("RGB")

        # 过大的图先缩小：磁盘和每次渲染都受益，而图鉴只有 900px 宽
        width, height = image.size
        longest = max(width, height)
        if longest > MAX_FLATTEN_EDGE:
            scale = MAX_FLATTEN_EDGE / longest
            image = image.resize(
                (max(1, int(width * scale)), max(1, int(height * scale))),
                Image.Resampling.LANCZOS,
            )

        # 存 PNG：无损，且文件体积比 BMP 小得多
        image.save(dst_path, format="PNG", optimize=True)
    except Exception as exc:
        return f"处理图片失败：{exc}"
    finally:
        try:
            image.close()
        except Exception:
            pass
    return None


class StyleStore:
    """管理帮助图的自定义样式：颜色、标题、背景图、Logo。

    数据落在 data/plugin_data/astrbot_plugin_command_handbook/，插件升级不会丢失。
    """

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.colors: Dict[str, List[str]] = {}
        self.title_override: Optional[str] = None
        self.subtitle_override: Optional[str] = None
        # 明暗基调：auto（跟背景图明暗走）/ light（强制浅色）/ dark（强制深色）。
        # 以前只有 auto，而用户传一张深色背景图 + 低卡片不透明度时，
        # 整张图就是「黑黑的一片」，文字还糊。现在可以强制锁在浅色。
        self.tone: str = "auto"
        # 背景图蒙版强度 0~100。只在有背景图时生效：
        # light 下叠白、dark 下叠深，强度越高背景越淡、文字越清晰。
        self.bg_overlay_strength: int = 60
        self._load()

    # -------------------- 持久化 --------------------
    def _style_path(self) -> Path:
        return self.data_dir / STYLE_FILE

    def _load(self) -> None:
        try:
            raw = json.loads(self._style_path().read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        colors = raw.get("colors") or {}
        if isinstance(colors, dict):
            for key in COLOR_KEYS:
                value = colors.get(key)
                if isinstance(value, list) and value:
                    self.colors[key] = [str(v) for v in value]
        title = raw.get("title")
        self.title_override = str(title) if isinstance(title, str) and title.strip() else None
        subtitle = raw.get("subtitle")
        self.subtitle_override = (
            str(subtitle) if isinstance(subtitle, str) and subtitle.strip() else None
        )
        tone = str(raw.get("tone") or "").strip().lower()
        if tone in ("auto", "light", "dark"):
            self.tone = tone
        try:
            strength = int(raw.get("bg_overlay_strength", 60))
        except (TypeError, ValueError):
            strength = 60
        self.bg_overlay_strength = max(0, min(100, strength))

    def _save(self) -> None:
        payload = {
            "colors": self.colors,
            "title": self.title_override,
            "subtitle": self.subtitle_override,
            "tone": self.tone,
            "bg_overlay_strength": self.bg_overlay_strength,
        }
        self._style_path().write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # -------------------- 明暗基调 --------------------
    def set_tone(self, tone: Optional[str]) -> Optional[str]:
        """设明暗基调。返回错误信息，None 表示成功。"""
        cleaned = str(tone or "").strip().lower()
        if not cleaned or cleaned in ("重置", "复位", "默认", "auto"):
            self.tone = "auto"
        elif cleaned in ("light", "浅色", "亮", "浅"):
            self.tone = "light"
        elif cleaned in ("dark", "深色", "暗", "深"):
            self.tone = "dark"
        else:
            return "基调只支持 auto（跟随背景）/ light（强制浅色）/ dark（强制深色）"
        self._save()
        return None

    def set_bg_overlay_strength(self, value) -> Optional[str]:
        """设背景图蒙版强度 0~100。"""
        try:
            strength = int(value)
        except (TypeError, ValueError):
            return "蒙版强度要填 0~100 的整数"
        self.bg_overlay_strength = max(0, min(100, strength))
        self._save()
        return None

    def tone_label(self) -> str:
        return {
            "auto": "跟随背景明暗",
            "light": "强制浅色",
            "dark": "强制深色",
        }.get(self.tone, self.tone)

    # -------------------- 颜色 --------------------
    def get_color(self, key: str) -> Tuple[int, int, int, int]:
        values = self.colors.get(key) or COLOR_KEYS[key][0]
        parsed = parse_hex(values[0])
        return parsed if parsed else (0, 0, 0, 255)

    def get_gradient(self) -> Tuple[Tuple[int, int, int], Tuple[int, int, int]]:
        defaults = COLOR_KEYS["背景"][0]
        values = self.colors.get("背景") or defaults
        start = parse_hex(values[0]) or parse_hex(defaults[0])
        end = parse_hex(values[1]) if len(values) > 1 else None
        end = end or parse_hex(defaults[1]) or start
        return start[:3], end[:3]

    def set_color(self, key: str, values: List[str]) -> Optional[str]:
        """设置颜色。返回错误信息，None 表示成功。"""
        if key not in COLOR_KEYS:
            return f"没有「{key}」这个部位"
        _, gradient = COLOR_KEYS[key]
        values = [v for v in (s.strip() for s in values) if v]
        if not values:
            return "缺少颜色值"
        if not gradient and len(values) > 1:
            return f"「{key}」只接受一个颜色值"
        if gradient and len(values) > 2:
            return "「背景」最多两个颜色值（渐变起点/终点）"
        parsed_all = [parse_hex(v) for v in values]
        if any(p is None for p in parsed_all):
            return "颜色格式不对，请用 #RRGGBB 或 #RRGGBBAA（如 #7C5CFF）"
        if gradient and len(values) == 1:
            values = values * 2
        self.colors[key] = values
        self._save()
        return None

    def reset_color(self, key: Optional[str] = None) -> None:
        if key is None:
            self.colors.clear()
        else:
            self.colors.pop(key, None)
        self._save()

    def color_summary(self) -> str:
        lines = []
        for key in COLOR_KEYS:
            values = self.colors.get(key)
            if values:
                lines.append(f"{key}：{' → '.join(values)}")
            else:
                defaults = COLOR_KEYS[key][0]
                lines.append(f"{key}：{' → '.join(defaults)}（默认）")
        return "\n".join(lines)

    def color_summary_line(self, key: str) -> str:
        """单个部位的当前色值，一行。

        helpA~helpJ 那十条指令用：用户问「现在是啥」时直接答一个值，
        不用把 10 个部位全列一遍——那条路有 /图鉴预览。
        """
        if key not in COLOR_KEYS:
            return "（没有这个部位）"
        values = self.colors.get(key)
        if values:
            return " → ".join(values)
        return " → ".join(COLOR_KEYS[key][0]) + "（默认）"

    # -------------------- 标题 / 简介 --------------------
    def effective_title(self, config_default: str) -> str:
        return self.title_override or config_default

    def effective_subtitle(self, config_default: str) -> str:
        return self.subtitle_override or config_default

    def set_title(self, text: Optional[str]) -> None:
        cleaned = (text or "").strip()
        self.title_override = cleaned or None
        self._save()

    def set_subtitle(self, text: Optional[str]) -> None:
        cleaned = (text or "").strip()
        self.subtitle_override = cleaned or None
        self._save()

    # -------------------- 背景图 / Logo --------------------
    def _store_image(self, src: str, filename: str) -> Optional[str]:
        """存图片。**不校验后缀**：拍平时会重新用 PIL 打开并识别真实格式。

        以前这里按后缀白名单校验（png/jpg/webp/gif/bmp），于是
        「没有后缀的图片链接」直接被拒——而下载下来的临时文件本来就会
        按 Content-Type 或魔数补上后缀，真正传不上来的多半是内容不是图。
        那种情况由 flatten_to_opaque 打开失败时报出来，信息更准。
        """
        src_path = Path(src)
        if not src_path.is_file():
            return "找不到这张图片"
        try:
            # 先拍平到临时文件，成功再替换——拍扁一半失败不会留下半个文件
            tmp_path = self.data_dir / (filename + ".part")
            error = flatten_to_opaque(src_path, tmp_path)
            if error:
                tmp_path.unlink(missing_ok=True)
                return error
            if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
                tmp_path.unlink(missing_ok=True)
                return "处理后图片是空的"
            tmp_path.replace(self.data_dir / filename)
        except Exception as exc:
            return f"保存图片失败：{exc}"
        return None

    def set_background(self, src: str, bot_id: Optional[str] = None) -> Optional[str]:
        """存背景图。bot_id 为空存全局（所有没单独设过的 bot 的兜底）。"""
        return self._store_image(src, background_file_name(bot_id))

    def background_path(self, bot_id: Optional[str] = None) -> Optional[Path]:
        """取背景图。先看这个 bot 自己的，没有就回落到全局。"""
        if bot_id:
            path = self.data_dir / background_file_name(bot_id)
            if path.is_file():
                return path
        path = self.data_dir / BACKGROUND_FILE
        return path if path.is_file() else None

    def clear_background(self, bot_id: Optional[str] = None) -> bool:
        """删背景图，返回是否真的删掉了。bot_id 为空删全局。"""
        path = self.data_dir / background_file_name(bot_id)
        if path.is_file():
            path.unlink(missing_ok=True)
            return True
        return False

    def list_bot_backgrounds(self) -> List[str]:
        """已单独设过背景图的 bot 列表。"""
        found = []
        for path in sorted(self.data_dir.glob("background-*.img")):
            found.append(path.name[len("background-"):-len(".img")])
        return found

    def has_any_background(self) -> bool:
        return (self.data_dir / BACKGROUND_FILE).is_file() or bool(
            self.list_bot_backgrounds()
        )

    def clear_all_backgrounds(self) -> None:
        (self.data_dir / BACKGROUND_FILE).unlink(missing_ok=True)
        for path in self.data_dir.glob("background-*.img"):
            path.unlink(missing_ok=True)

    def set_logo(self, src: str) -> Optional[str]:
        """存 Logo。**保留透明通道**——和背景图相反。

        Logo 是贴在右上角的小图，透明底才能和背景融合；把它拍平会在
        浅色背景上留一块白底方块。所以 Logo 只做缩放、不拍平、不抠图。
        """
        src_path = Path(src)
        if not src_path.is_file():
            return "找不到这张图片"
        try:
            image = Image.open(src_path)
            if image.mode not in ("RGBA", "LA", "PA", "P"):
                image = image.convert("RGBA")
            else:
                image = image.convert("RGBA")
            # 过大的 Logo 缩到 512px 高以内：网页要内嵌成 data URI，
            # 一张 2MB 原图会把整页拖慢
            width, height = image.size
            if height > 512:
                scale = 512 / height
                image = image.resize(
                    (max(1, int(width * scale)), 512), Image.Resampling.LANCZOS
                )
            image.save(self.data_dir / LOGO_FILE, format="PNG", optimize=True)
            image.close()
        except Exception as exc:
            return f"处理 Logo 失败：{exc}"
        return None

    def logo_path(self) -> Optional[Path]:
        path = self.data_dir / LOGO_FILE
        return path if path.is_file() else None

    def clear_logo(self) -> None:
        (self.data_dir / LOGO_FILE).unlink(missing_ok=True)

    def reset_all(self) -> None:
        self.colors.clear()
        self.title_override = None
        self.subtitle_override = None
        self.tone = "auto"
        self.bg_overlay_strength = 60
        self._save()
        self.clear_all_backgrounds()
        self.clear_logo()
