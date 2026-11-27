"""OpenList 共享插件 - AstrBot

功能：
- 上传：群成员引用（回复）一条文件消息并发送 /ol up [目录]，插件会先交给 LLM 审核，
  审核通过后上传到 OpenList，文件名备注上传者信息，并在群里 @ 上传者告知结果；
  私聊会话（例如个人微信 weixin_oc）不需要 @，直接回复上传结果。
- 查询：/ol ls 列出文件并返回分享链接（不下载文件本体），支持搜索与详情。
- 权限：插件设置中可配置允许使用的群（多群）与是否允许私聊；OpenList 用户名/密码等
  敏感信息只存在插件设置里，绝不会在群聊中展示。

灵感与 API 参考：https://github.com/Foolllll-J/astrbot_plugin_openlistfile
"""

import asyncio
import json
import posixpath
import re
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, File, Image, Plain, Reply, Video
from astrbot.api.star import Context, Star, StarTools

from .client import OpenlistAuthError, OpenlistClient
from .store import RecordStore

# 支持 At 组件的平台（其余平台降级为纯文本 @昵称，避免发送时适配器报错）
AT_SUPPORTED_PLATFORMS = {
    "aiocqhttp",
    "qq_official",
    "qq_official_webhook",
    "satori",
    "telegram",
    "discord",
    "kook",
    "matrix",
    "misskey",
}

# 引用消息缓存有效期（秒）与单会话最大条数
CACHE_MAX_PER_SESSION = 100
DEFAULT_PENDING_TTL_MINUTES = 5

# 文件内容缓存默认值：平台给的是临时文件，被清理后引用历史消息就取不到内容，
# 因此收到文件时复制一份到插件数据目录，供之后引用上传使用。
DEFAULT_CONTENT_CACHE_MAX_FILE_MB = 50
DEFAULT_CONTENT_CACHE_MAX_TOTAL_MB = 300


# 适合送给 LLM 审核内容预览的文本类扩展名
TEXT_PREVIEW_EXTS = {
    ".txt", ".md", ".log", ".json", ".xml", ".yaml", ".yml", ".ini", ".conf",
    ".cfg", ".toml", ".py", ".js", ".java", ".c", ".cpp", ".h", ".go", ".rs",
    ".php", ".rb", ".sh", ".bash", ".html", ".htm", ".css", ".sql", ".csv",
    ".properties", ".env", ".ts", ".vue", ".jsx",
}

# 默认 LLM 审核系统提示词（可在插件设置中覆盖）
DEFAULT_REVIEW_SYSTEM_PROMPT = (
    "你是一个网盘文件上传审核员。你会收到待上传文件的信息（文件名、大小、类型、"
    "上传者）以及可能的部分文本内容预览。请判断该文件是否适合上传到共享网盘，"
    "主要检查：\n"
    "1. 是否包含违法、色情、暴力、恐怖、赌博、毒品等违禁内容；\n"
    "2. 是否包含明显的恶意代码、病毒、木马、钓鱼脚本；\n"
    "3. 文件名或内容是否包含诈骗、侵权、泄露隐私等不当信息；\n"
    "4. 文本预览是否包含敏感或违规内容。\n"
    "请只输出一行 JSON，格式为："
    '{"approved": true或false, "reason": "简短原因"}。approved 为 true 表示允许上传。'
)

DEFAULT_UPLOAD_PATH = "/"


def _fmt_size(size: Optional[int]) -> str:
    """格式化文件大小。"""
    if size is None:
        return "未知"
    try:
        size = int(size)
    except (TypeError, ValueError):
        return "未知"
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f}MB"
    return f"{size / (1024 * 1024 * 1024):.2f}GB"


def _sanitize_filename(name: str) -> str:
    """清理文件名中的非法字符。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name or "")
    return cleaned.strip(" .") or "file"


class OpenListSharePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self.plugin_name = "astrbot_plugin_openlist_share"
        self.records = RecordStore(self.plugin_name)
        self._upload_sem = asyncio.Semaphore(3)
        # 引用消息缓存：session_key -> {message_id: entry}，用于微信等
        # 无法展开引用消息内容（Reply.chain 为空）的平台兜底定位被引用的文件
        self._file_cache: Dict[str, Dict[str, Dict]] = {}
        self._temp_dir = Path(tempfile.gettempdir()) / self.plugin_name
        self._temp_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._cache_dir = Path(StarTools.get_data_dir(self.plugin_name)) / "file_cache"
        except Exception:
            self._cache_dir = self._temp_dir / "file_cache"
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    # ================= 配置读取 =================

    def _c(self, section: str, key: str, default=None):
        try:
            sec = self.config.get(section)
            if isinstance(sec, dict):
                return sec.get(key, default)
        except Exception:
            pass
        return default

    def _openlist_url(self) -> str:
        return str(self._c("connection", "openlist_url", "") or "").strip()

    def _public_url(self) -> str:
        return str(self._c("connection", "public_openlist_url", "") or "").strip()

    def _username(self) -> str:
        return str(self._c("connection", "username", "") or "").strip()

    def _password(self) -> str:
        return str(self._c("connection", "password", "") or "").strip()

    def _allowed_groups(self) -> List[str]:
        raw = self._c("permission", "allowed_groups", []) or []
        return [str(g).strip() for g in raw if str(g).strip()]

    def _allow_private(self) -> bool:
        return bool(self._c("permission", "allow_private_chat", False))

    def _default_upload_path(self) -> str:
        return self._norm_path(self._c("upload", "default_upload_path", DEFAULT_UPLOAD_PATH))

    def _max_upload_size_mb(self) -> int:
        try:
            return max(0, int(self._c("upload", "max_upload_size_mb", 100)))
        except (TypeError, ValueError):
            return 100

    def _allowed_extensions(self) -> List[str]:
        raw = str(self._c("upload", "allowed_extensions", "") or "").strip()
        return [e.strip().lower().lstrip(".") for e in raw.split(",") if e.strip()]

    def _rename_enabled(self) -> bool:
        return bool(self._c("upload", "rename_with_uploader", True))

    def _fallback_recent_file(self) -> bool:
        """引用无法解析时，是否允许用同会话最近的文件兜底。"""
        return bool(self._c("upload", "fallback_recent_file", True))

    def _content_cache_enabled(self) -> bool:
        """是否把收到的文件复制到插件目录，避免平台临时文件被清理后引用失效。"""
        return bool(self._c("upload", "cache_file_content", True))

    def _cache_ttl_seconds(self) -> int:
        """发文件后的待上传窗口（秒），同时也是文件内容缓存保留时长。"""
        try:
            minutes = int(
                self._c("upload", "cache_ttl_minutes", DEFAULT_PENDING_TTL_MINUTES)
            )
        except (TypeError, ValueError):
            minutes = DEFAULT_PENDING_TTL_MINUTES
        return max(1, minutes) * 60

    def _content_cache_ttl_seconds(self) -> int:
        return self._cache_ttl_seconds()

    def _content_cache_max_file_bytes(self) -> int:
        try:
            mb = int(self._c("upload", "cache_max_file_mb", DEFAULT_CONTENT_CACHE_MAX_FILE_MB))
        except (TypeError, ValueError):
            mb = DEFAULT_CONTENT_CACHE_MAX_FILE_MB
        return max(0, mb) * 1024 * 1024

    def _content_cache_max_total_bytes(self) -> int:
        try:
            mb = int(
                self._c("upload", "cache_max_total_mb", DEFAULT_CONTENT_CACHE_MAX_TOTAL_MB)
            )
        except (TypeError, ValueError):
            mb = DEFAULT_CONTENT_CACHE_MAX_TOTAL_MB
        return max(0, mb) * 1024 * 1024

    def _prune_content_cache(self) -> None:
        """按过期时间与总量上限清理文件内容缓存。"""
        try:
            if not self._cache_dir.exists():
                return
            now = time.time()
            ttl = self._content_cache_ttl_seconds()
            files = []
            for f in self._cache_dir.iterdir():
                if not f.is_file():
                    continue
                try:
                    if now - f.stat().st_mtime > ttl:
                        f.unlink()
                        continue
                    files.append(f)
                except OSError:
                    continue
            total_cap = self._content_cache_max_total_bytes()
            if total_cap <= 0 or not files:
                return
            total = sum(f.stat().st_size for f in files)
            for f in sorted(files, key=lambda x: x.stat().st_mtime):
                if total <= total_cap:
                    break
                try:
                    total -= f.stat().st_size
                    f.unlink()
                except OSError:
                    continue
        except Exception as e:
            logger.debug(f"清理文件内容缓存失败: {e}")

    def _store_content_copy(self, src_path: str, name: str = "") -> Optional[str]:
        """把平台给的临时文件复制一份到插件目录，返回副本路径。

        副本按消息里的原始文件名命名，便于重载后按文件名找回。
        """
        try:
            src = Path(src_path)
            if not src.exists() or not src.is_file():
                return None
            try:
                if src.parent == self._cache_dir:
                    return str(src)
            except Exception:
                pass
            max_file = self._content_cache_max_file_bytes()
            if max_file and src.stat().st_size > max_file:
                return None
            self._prune_content_cache()
            display_name = _sanitize_filename(Path(str(name or "")).name or src.name)
            dst = self._cache_dir / f"{time.time_ns()}_{display_name}"
            dst.write_bytes(src.read_bytes())
            self._prune_content_cache()
            return str(dst)
        except Exception as e:
            logger.debug(f"缓存文件内容失败: {e}")
            return None

    def _recover_from_cache_by_name(self, name: str) -> Optional[str]:
        """按文件名从缓存目录找回副本。

        用于平台临时文件已被清理、且插件重启过（内存索引丢失）的场景：
        缓存副本文件名形如 `<时间戳>_<原文件名>`，按原文件名后缀匹配，取最新一份。
        """
        try:
            base = _sanitize_filename(Path(str(name or "")).name)
            if not base or not self._cache_dir.exists():
                return None
            self._prune_content_cache()
            candidates = [
                p
                for p in self._cache_dir.iterdir()
                if p.is_file() and (p.name == base or p.name.endswith(f"_{base}"))
            ]
            if not candidates:
                return None
            newest = max(candidates, key=lambda p: p.stat().st_mtime)
            return str(newest)
        except Exception:
            return None

    def _discard_content_copy(self, path: str) -> None:
        """删除文件内容缓存中的副本（仅限缓存目录内）。"""
        try:
            p = Path(path)
            if p.parent == self._cache_dir and p.exists():
                p.unlink()
        except Exception:
            pass

    def _rename_template(self) -> str:
        return str(self._c("upload", "rename_template", "[{uploader}]{filename}") or "")

    def _review_enabled(self) -> bool:
        return bool(self._c("llm_review", "enable", True))

    def _review_provider(self) -> str:
        return str(self._c("llm_review", "provider", "") or "").strip()

    def _review_system_prompt(self) -> str:
        p = str(self._c("llm_review", "system_prompt", "") or "").strip()
        if not p or p == "<default>":
            return DEFAULT_REVIEW_SYSTEM_PROMPT
        return p

    def _review_preview_chars(self) -> int:
        try:
            return max(0, int(self._c("llm_review", "text_preview_chars", 2000)))
        except (TypeError, ValueError):
            return 2000

    def _max_list_items(self) -> int:
        try:
            return max(1, min(100, int(self._c("display", "max_list_items", 30))))
        except (TypeError, ValueError):
            return 30

    # ================= 通用工具 =================

    def _norm_path(self, path: str) -> str:
        raw = (path or "").strip().replace("\\", "/")
        if not raw:
            return "/"
        if not raw.startswith("/"):
            raw = "/" + raw
        normalized = posixpath.normpath(raw)
        if normalized in ("", "."):
            return "/"
        if not normalized.startswith("/"):
            normalized = "/" + normalized.lstrip("/")
        return normalized

    def _join_path(self, parent: str, name: str) -> str:
        parent = self._norm_path(parent)
        name = (name or "").strip()
        if parent == "/":
            return f"/{name}"
        return f"{parent.rstrip('/')}/{name}"

    def _get_group_id(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_group_id() or "")
        except Exception:
            return ""

    def _check_permission(self, event: AstrMessageEvent) -> Tuple[bool, str]:
        """校验当前会话是否允许使用插件。返回 (是否允许, 拒绝原因)。"""
        group_id = self._get_group_id(event)
        if group_id:
            allowed = self._allowed_groups()
            if allowed and group_id not in allowed:
                return False, "❌ 本群未授权使用该插件，请联系管理员在插件设置中添加群号。"
            return True, ""
        if self._allow_private():
            return True, ""
        return False, (
            "❌ 本插件仅限授权群聊使用。\n"
            "如需私聊使用（例如个人微信 weixin_oc 只有私聊），"
            "请在插件设置中开启「允许私聊使用」。"
        )

    def _get_sender_name(self, event: AstrMessageEvent) -> str:
        """获取发送者昵称（带兜底）。"""
        try:
            name = event.get_sender_name()
            if name:
                return str(name)
        except Exception:
            pass
        try:
            return str(event.get_sender_id())
        except Exception:
            return "未知用户"

    def _create_client(self) -> OpenlistClient:
        return OpenlistClient(
            base_url=self._openlist_url(),
            public_base_url=self._public_url(),
            username=self._username(),
            password=self._password(),
        )

    # ================= 平台兼容 =================

    def _platform_name(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_platform_name() or "")
        except Exception:
            return ""

    def _mention_components(
        self, event: AstrMessageEvent, user_id: str, display_name: str
    ) -> List:
        """构造 @ 提醒：支持 At 的平台用 At，其余（微信/企微/公众号等）
        降级为纯文本，避免适配器不支持 At 组件导致发送报错。

        私聊会话（无群号，例如个人微信 weixin_oc）里 @ 自己没有意义，
        直接返回空列表，由 _notify 改用纯文本通知。"""
        if not self._get_group_id(event):
            return []
        if user_id and self._platform_name(event) in AT_SUPPORTED_PLATFORMS:
            try:
                return [At(qq=user_id)]
            except Exception:
                pass
        name = display_name or user_id or "上传者"
        return [Plain(f"@{name} ")]

    async def _notify(
        self,
        event: AstrMessageEvent,
        text: str,
        user_id: str,
        display_name: str,
    ):
        """发送带 @ 的通知；链路发送失败时退回纯文本，避免整条消息丢失。
        私聊会话不需要 @，直接用纯文本通知。"""
        mentions = self._mention_components(event, user_id, display_name)
        if not mentions:
            yield event.plain_result(text.lstrip("\n"))
            return
        try:
            yield event.chain_result(mentions + [Plain(text)])
            return
        except Exception as e:
            logger.warning(f"带 @ 的通知发送失败，改为纯文本: {e}")
        yield event.plain_result(text)

    # ================= 引用消息解析 =================

    def _session_key(self, event: AstrMessageEvent) -> str:
        """会话缓存键：优先群，其次会话 ID。"""
        group_id = self._get_group_id(event)
        try:
            session_id = str(event.get_session_id() or "")
        except Exception:
            session_id = ""
        return f"{self._platform_name(event)}:{group_id or session_id}"

    def _prune_cache(self, key: str) -> None:
        """清理超出待上传窗口或数量上限的记录，并删除对应的内容副本。"""
        now = time.time()
        ttl = self._cache_ttl_seconds()
        entries = self._file_cache.get(key, {})
        expired = [
            mid for mid, e in entries.items() if now - e.get("time", 0) > ttl
        ]
        for mid in expired:
            entry = entries.pop(mid, None)
            self._drop_entry_copies(entry)
        overflow = len(entries) - CACHE_MAX_PER_SESSION
        if overflow > 0:
            for mid, _ in sorted(entries.items(), key=lambda kv: kv[1].get("time", 0))[
                :overflow
            ]:
                self._drop_entry_copies(entries.pop(mid, None))
        if not entries:
            self._file_cache.pop(key, None)

    def _drop_entry_copies(self, entry: Optional[Dict]) -> None:
        """删除某条缓存记录对应的文件内容副本。"""
        if not entry:
            return
        for snap in entry.get("components", []) or []:
            if snap.get("cached"):
                self._discard_content_copy(str(snap.get("file", "") or ""))

    def _snapshot_component(self, comp) -> Optional[Dict]:
        """把消息组件转成可长期保存的轻量快照。

        不直接保存组件对象：其本地临时文件可能在后续被清理，
        保留 URL 与路径以便用到时重新获取。
        """
        kind = "file"
        if isinstance(comp, Image):
            kind = "image"
        elif isinstance(comp, Video):
            kind = "video"
        name = str(getattr(comp, "name", "") or "")
        url = str(getattr(comp, "url", "") or "")
        if kind == "file":
            file_path = str(getattr(comp, "file_", "") or "")
        else:
            file_path = str(
                getattr(comp, "path", "") or getattr(comp, "file", "") or ""
            )
        if not (name or url or file_path):
            return None
        return {"kind": kind, "name": name, "url": url, "file": file_path}

    def _component_from_snapshot(self, snap: Dict):
        """按快照重建消息组件。"""
        kind = snap.get("kind", "file")
        name = snap.get("name", "")
        url = snap.get("url", "")
        file_path = snap.get("file", "")
        if kind == "image":
            return Image(file=file_path or url, url=url, path=file_path)
        if kind == "video":
            return Video(file=file_path or url, url=url, path=file_path)
        return File(name=name, file=file_path, url=url)

    def _cache_file_message(self, event: AstrMessageEvent) -> None:
        """记录收到的文件/图片/视频消息，供平台无法展开引用内容时兜底定位。"""
        try:
            components = [
                c
                for c in event.get_messages()
                if isinstance(c, (File, Image, Video))
            ]
            if not components:
                return
            message_id = ""
            try:
                message_id = str(getattr(event.message_obj, "message_id", "") or "")
            except Exception:
                message_id = ""
            if not message_id:
                return
            snapshots = [s for s in (self._snapshot_component(c) for c in components) if s]
            if not snapshots:
                return
            # 平台给的是临时文件，稍后可能被清理；复制一份到插件目录，
            # 这样之后引用这条消息（哪怕过了很久）仍能取到文件内容。
            if self._content_cache_enabled():
                for snap in snapshots:
                    fp = str(snap.get("file", "") or "")
                    if not fp:
                        continue
                    cached = self._store_content_copy(
                        fp, str(snap.get("name", "") or "")
                    )
                    if cached:
                        snap["file"] = cached
                        snap["cached"] = True
            key = self._session_key(event)
            self._file_cache.setdefault(key, {})[message_id] = {
                "id": message_id,
                "sender_id": event.get_sender_id(),
                "sender_name": self._get_sender_name(event),
                "time": time.time(),
                "components": snapshots,
            }
            self._prune_cache(key)
        except Exception as e:
            logger.debug(f"缓存文件消息失败: {e}")

    def _cache_lookup(
        self, event: AstrMessageEvent, reply: Optional[Reply]
    ) -> Tuple[Optional[Dict], str]:
        """查找被引用的文件缓存。

        策略：
        - 引用消息带 ID 且命中缓存 → 精确命中；
        - 引用消息带 ID 但未命中 → 不再猜测（说明引用的是别的消息）；
        - 引用消息没有 ID（部分微信适配器）→ 按同发送者在有效期内最近的文件兜底。
        """
        key = self._session_key(event)
        self._prune_cache(key)
        entries = self._file_cache.get(key, {})
        if not entries:
            return None, "empty"

        reply_id = ""
        reply_sender = ""
        if reply is not None:
            reply_id = str(getattr(reply, "id", "") or "")
            reply_sender = str(getattr(reply, "sender_id", "") or "")

        if reply_id:
            if reply_id in entries:
                return entries[reply_id], "id"
            return None, "id-miss"

        if not self._fallback_recent_file():
            return None, "no-fallback"

        now = time.time()
        ttl = self._cache_ttl_seconds()
        recent = [e for e in entries.values() if now - e.get("time", 0) <= ttl]
        if reply_sender:
            recent = [e for e in recent if str(e.get("sender_id")) == reply_sender]
        if not recent:
            return None, "no-candidate"
        return max(recent, key=lambda e: e.get("time", 0)), "recent"

    def _pending_lookup(self, event: AstrMessageEvent) -> Optional[Dict]:
        """无引用时查找该发送者在上传窗口内发送的最近一个文件。"""
        key = self._session_key(event)
        self._prune_cache(key)
        entries = self._file_cache.get(key, {})
        if not entries:
            return None
        sender = str(event.get_sender_id())
        ttl = self._cache_ttl_seconds()
        now = time.time()
        recent = [
            e
            for e in entries.values()
            if now - e.get("time", 0) <= ttl
            and str(e.get("sender_id")) == sender
            and e.get("components")
        ]
        if not recent:
            return None
        return max(recent, key=lambda e: e.get("time", 0))

    def _invalidate_cache(self, event: AstrMessageEvent, entry: Optional[Dict]) -> None:
        """上传成功后移除对应缓存，避免重复使用旧文件，并清理内容副本。"""
        if not entry:
            return
        self._drop_entry_copies(entry)
        key = self._session_key(event)
        entries = self._file_cache.get(key, {})
        if entries.pop(str(entry.get("id")), None):
            if not entries:
                self._file_cache.pop(key, None)

    def _components_from_raw_item(self, item) -> List:
        """兼容引用链中以 dict 形式出现的消息段。"""
        result: List = []
        if isinstance(item, (File, Image, Video)):
            return [item]
        if isinstance(item, dict):
            seg_type = str(item.get("type") or "").lower()
            data = item.get("data") if isinstance(item.get("data"), dict) else item
            if seg_type in ("file", "image", "video"):
                name = str(data.get("name") or data.get("file") or "")
                url = str(data.get("url") or "")
                file_path = str(data.get("file") or data.get("path") or "")
                if seg_type == "file":
                    result.append(File(name=name, file=file_path, url=url))
                elif seg_type == "image":
                    result.append(Image(file=file_path, url=url))
                else:
                    result.append(Video(file=file_path, url=url))
        return result

    def _resolve_upload_components(
        self, event: AstrMessageEvent
    ) -> Tuple[List, str, str, Optional[Dict]]:
        """解析本次上传要用的文件组件。

        返回 (组件列表, 来源, 失败原因, 命中的缓存条目)。
        来源：quote / cache / direct。
        """
        components: List = []
        replies: List[Reply] = []

        for msg in event.get_messages():
            if isinstance(msg, Reply):
                replies.append(msg)
                chain = getattr(msg, "chain", None) or []
                for item in chain:
                    components.extend(self._components_from_raw_item(item))

        if components:
            return components, "quote", "", None

        # 当前消息本身携带文件（无需引用）
        direct = [
            c
            for c in event.get_messages()
            if isinstance(c, (File, Image, Video))
        ]
        if direct:
            return direct, "direct", "", None

        reply = replies[0] if replies else None

        # 没有引用时：按「先发文件、再在有效期内发 /ol up」的用法，
        # 取同一发送者最近上传窗口内的文件
        if not reply:
            pending = self._pending_lookup(event)
            if pending and pending.get("components"):
                rebuilt = [
                    self._component_from_snapshot(s)
                    for s in pending["components"]
                    if isinstance(s, dict)
                ]
                if rebuilt:
                    return rebuilt, "pending", "", pending

        cached, reason = self._cache_lookup(event, reply)
        if cached and cached.get("components"):
            rebuilt = [
                self._component_from_snapshot(s)
                for s in cached["components"]
                if isinstance(s, dict)
            ]
            if rebuilt:
                return rebuilt, "cache", "", cached

        if not reply:
            minutes = self._cache_ttl_seconds() // 60
            return [], "", (
                f"没有找到待上传的文件。请先发送要上传的文件，然后在 {minutes} 分钟内"
                "发送 /ol up（超时后文件会自动清理，需要重新发送）。"
                "也可以引用（回复）包含文件的消息后再发送指令。"
            ), None
        if reason == "id-miss":
            return [], "", (
                "引用的消息不在消息缓存中（可能已超过 30 分钟或机器人刚重启），"
                "请重新发送文件，或直接把文件与本指令一起发送"
            ), None
        if reason == "no-fallback":
            return [], "", (
                "无法确定引用消息里的文件，且插件设置关闭了「最近文件兜底」；"
                "可开启该设置，或直接把文件与本指令一起发送"
            ), None
        return [], "", (
            "未能在消息缓存中找到可用的文件记录，"
            "请确认引用的是包含文件的消息，或直接把文件与本指令一起发送"
        ), None

    async def _download_component(self, comp) -> Optional[str]:
        """把文件组件下载到本地，返回本地路径；失败返回 None。

        兼容只提供 URL、没有本地路径的平台（如微信系适配器）。
        """
        try:
            if isinstance(comp, File):
                path = await comp.get_file()
                if path and Path(path).exists():
                    return path
                url = str(getattr(comp, "url", "") or "")
                if not url:
                    # 平台临时文件已失效时，按文件名从插件自己的缓存目录找回
                    recovered = self._recover_from_cache_by_name(
                        str(getattr(comp, "name", "") or "")
                    )
                    if recovered:
                        logger.info(f"平台临时文件已失效，改用缓存副本: {recovered}")
                        return recovered
            else:
                path = await comp.convert_to_file_path()
                if path and Path(path).exists():
                    return path
                url = str(getattr(comp, "url", "") or "")
            if url:
                return await self._download_url(url, getattr(comp, "name", "") or "")
        except Exception as e:
            logger.error(f"下载文件组件失败: {e}")
        return None

    async def _download_url(self, url: str, name: str) -> Optional[str]:
        """按 URL 下载文件到插件临时目录（微信文件常只给 URL）。

        保留原始文件名，避免后续用临时文件名上传。
        """
        from urllib.parse import unquote, urlparse

        orig = (name or "").strip()
        if not orig:
            orig = Path(unquote(urlparse(url).path)).name
        orig = _sanitize_filename(orig) if orig else "file.bin"
        if not Path(orig).suffix:
            url_suffix = Path(unquote(urlparse(url).path)).suffix
            orig = f"{orig}{url_suffix}" if url_suffix else "file.bin"
        work_dir = self._temp_dir / f"dl_{int(time.time_ns())}"
        work_dir.mkdir(parents=True, exist_ok=True)
        target = work_dir / orig
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
            )
        }
        try:
            timeout = aiohttp.ClientTimeout(total=300)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as resp:
                    if resp.status != 200:
                        logger.error(f"下载文件失败: HTTP {resp.status}, url={url[:200]}")
                        return None
                    disposition = resp.headers.get("Content-Disposition", "")
                    if not (name or "") and "filename=" in disposition:
                        cd_name = disposition.split("filename=")[-1].strip('"; ')
                        if cd_name:
                            target = work_dir / _sanitize_filename(unquote(cd_name))
                    with open(target, "wb") as f:
                        async for chunk in resp.content.iter_chunked(1024 * 256):
                            f.write(chunk)
            if target.exists() and target.stat().st_size > 0:
                return str(target)
            logger.error("下载文件失败: 空文件")
            return None
        except Exception as e:
            logger.error(f"下载文件失败: {e}")
            try:
                target.unlink()
            except OSError:
                pass
            return None

    def _resolve_filename(self, comp, local_path: str) -> str:
        """从组件或本地路径解析出原始文件名。"""
        name = str(getattr(comp, "name", "") or "").strip()
        if name:
            return name
        url = str(getattr(comp, "url", "") or "")
        if url:
            from urllib.parse import unquote, urlparse

            url_name = Path(unquote(urlparse(url).path)).name
            if url_name:
                return url_name
        file_ = str(getattr(comp, "file_", "") or "").strip()
        if file_:
            return Path(file_).name
        if local_path:
            return Path(local_path).name
        return f"file_{int(time.time())}"

    # ================= LLM 审核 =================

    def _parse_review_result(self, text: str) -> Tuple[bool, str]:
        """解析 LLM 审核结果 JSON。解析失败时默认拒绝（安全侧）。"""
        if not text:
            return False, "审核结果为空"
        cleaned = text.strip()
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            return False, "审核结果格式无法解析"
        try:
            data = json.loads(match.group(0))
            approved = bool(data.get("approved", False))
            reason = str(data.get("reason", "") or "").strip() or ("通过" if approved else "未通过")
            return approved, reason
        except Exception:
            return False, "审核结果格式无法解析"

    async def _llm_review(
        self, event: AstrMessageEvent, filename: str, file_size: int, preview: str
    ) -> Tuple[bool, str]:
        """调用 LLM 审核文件。返回 (是否通过, 原因)。"""
        try:
            provider_id = self._review_provider()
            if not provider_id:
                provider_id = await self.context.get_current_chat_provider_id(
                    umo=event.unified_msg_origin
                )
            if not provider_id:
                return False, "LLM 审核模型不可用，请联系管理员检查配置"

            system_prompt = self._review_system_prompt()
            user_prompt = (
                f"文件名：{filename}\n"
                f"大小：{_fmt_size(file_size)}\n"
                f"类型：{Path(filename).suffix.lower() or '未知'}\n"
                f"上传者：{self._get_sender_name(event)}\n"
                f"目标目录：{self._default_upload_path()}"
            )
            if preview:
                user_prompt += f"\n\n文件内容预览（前 {len(preview)} 字）：\n{preview}"
            user_prompt += (
                '\n\n请只输出一行 JSON：{"approved": true或false, "reason": "简短原因"}'
            )

            llm_resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=user_prompt,
                system_prompt=system_prompt,
            )
            text = getattr(llm_resp, "completion_text", "") or ""
            return self._parse_review_result(text)
        except Exception as e:
            logger.error(f"LLM 审核调用失败: {e}")
            return False, f"LLM 审核调用出错：{e}"

    # ================= 上传流程 =================

    async def _process_upload(
        self,
        event: AstrMessageEvent,
        comp,
        target_path: str,
        source: str = "quote",
        cache_entry: Optional[Dict] = None,
    ):
        """单个文件的审核 + 上传流程。"""
        user_id = event.get_sender_id()
        uploader = self._get_sender_name(event)

        yield event.plain_result("📋 已收到文件，正在审核，请稍候……")

        # 1. 下载文件
        local_path = await self._download_component(comp)
        if not local_path or not Path(local_path).exists():
            comp_name = str(getattr(comp, "name", "") or "未命名文件")
            hint = ""
            if isinstance(comp, File):
                file_path = str(getattr(comp, "file_", "") or "")
                url = str(getattr(comp, "url", "") or "")
                if file_path and not url:
                    hint = (
                        "（平台给的临时文件已不存在，可能已被清理。若该文件是在插件"
                        "更新/重载之前收到的，插件没有它的副本，请重新发送一次）"
                    )
                elif not url and not file_path:
                    hint = "（平台未提供该文件的可下载地址，可能是适配器不支持文件消息）"
            logger.error(
                f"获取上传文件失败: name={comp_name}, platform={self._platform_name(event)}, "
                f"source={source}, has_url={bool(getattr(comp, 'url', '') )}, "
                f"file_exists={Path(str(getattr(comp, 'file_', '') or '')).exists() if getattr(comp, 'file_', '') else False}"
            )
            yield event.plain_result(
                f"❌ 无法获取文件内容：{comp_name}{hint}\n"
                f"当前平台：{self._platform_name(event) or '未知'}\n"
                "请尝试直接发送文件并附带本指令，或联系管理员查看后台日志。"
            )
            return

        try:
            filename = self._resolve_filename(comp, local_path)
            file_size = Path(local_path).stat().st_size
            if source == "cache":
                logger.info(
                    f"引用消息未展开，已通过消息缓存定位文件: {filename} "
                    f"platform={self._platform_name(event)}"
                )

            # 2. 扩展名 / 大小限制
            ext = Path(filename).suffix.lower().lstrip(".")
            allowed = self._allowed_extensions()
            if allowed and ext and ext not in allowed:
                async for r in self._notify(
                    event,
                    f"\n❌ 文件类型不允许上传：{filename}\n允许的扩展名：{', '.join(allowed)}",
                    user_id,
                    uploader,
                ):
                    yield r
                return
            max_size = self._max_upload_size_mb()
            if max_size > 0 and file_size > max_size * 1024 * 1024:
                async for r in self._notify(
                    event,
                    f"\n❌ 文件过大：{_fmt_size(file_size)} > 上限 {max_size}MB",
                    user_id,
                    uploader,
                ):
                    yield r
                return

            # 3. LLM 审核
            preview = ""
            if (
                self._review_preview_chars() > 0
                and Path(filename).suffix.lower() in TEXT_PREVIEW_EXTS
                and file_size <= 64 * 1024  # 仅预览 64KB 以内的文本
            ):
                try:
                    preview = Path(local_path).read_text(
                        encoding="utf-8", errors="ignore"
                    )[ : self._review_preview_chars()]
                except Exception:
                    preview = ""

            if self._review_enabled():
                approved, reason = await self._llm_review(
                    event, filename, file_size, preview
                )
                if not approved:
                    async for r in self._notify(
                        event,
                        f"\n❌ 文件审核未通过：{filename}\n原因：{reason}",
                        user_id,
                        uploader,
                    ):
                        yield r
                    return

            # 4. 上传到 OpenList
            final_name = filename
            if self._rename_enabled():
                template = self._rename_template()
                if template:
                    try:
                        final_name = template.format(
                            uploader=_sanitize_filename(uploader),
                            filename=filename,
                        )
                    except KeyError:
                        final_name = f"[{uploader}]{filename}"
            final_name = _sanitize_filename(final_name)
            full_path = self._join_path(target_path, final_name)

            async with self._upload_sem:
                try:
                    async with self._create_client() as client:
                        if not await client.ensure_dir(target_path):
                            yield event.plain_result("❌ 无法创建目标目录，请检查 OpenList 权限。")
                            return
                        if not await client.upload_file(
                            local_path, target_path, final_name
                        ):
                            async for r in self._notify(
                                event,
                                f"\n❌ 上传失败：{filename}\n请稍后重试或联系管理员。",
                                user_id,
                                uploader,
                            ):
                                yield r
                            return
                        share_link = await client.get_share_link(full_path)
                except OpenlistAuthError as e:
                    logger.error(f"OpenList 认证失败: {e}")
                    yield event.plain_result("❌ 上传失败：OpenList 连接配置异常，请联系管理员。")
                    return
                except Exception as e:
                    logger.error(f"上传异常: {e}")
                    yield event.plain_result("❌ 上传失败：发生未知错误，请稍后重试。")
                    return

            # 5. 记录上传者信息（本地持久化）
            self.records.add({
                "path": full_path,
                "name": final_name,
                "original_name": filename,
                "uploader_id": user_id,
                "uploader_name": uploader,
                "size": file_size,
                "time": int(time.time()),
                "group_id": self._get_group_id(event),
            })
            self._invalidate_cache(event, cache_entry)

            # 6. 通知上传者（群内 @，私聊直接回复），告知成功
            link_text = f"🔗 分享链接：{share_link}" if share_link else ""
            async for r in self._notify(
                event,
                f"\n✅ 上传成功！\n📄 文件：{final_name}\n"
                f"📂 目录：{full_path}\n{link_text}",
                user_id,
                uploader,
            ):
                yield r
            logger.info(
                f"文件上传成功: user={uploader}({user_id}) path={full_path} "
                f"review={'通过' if self._review_enabled() else '关闭'}"
            )
        finally:
            # 只清理本插件下载的临时文件；平台临时文件和缓存副本不能删
            try:
                path_obj = Path(local_path)
                is_own_temp = (
                    self._temp_dir in path_obj.parents
                    and path_obj.parent != self._cache_dir
                )
                if is_own_temp and path_obj.exists():
                    path_obj.unlink()
                    parent = path_obj.parent
                    if parent != self._temp_dir and self._temp_dir in parent.parents:
                        parent.rmdir()
            except OSError:
                pass

    # ================= 查询渲染 =================

    async def _render_items(
        self, items: List[Dict], base_path: str, title: str = None
    ) -> str:
        """把文件列表渲染成文本（含分享链接与上传者备注）。

        base_path 是计算文件完整路径用的真实路径；title 是展示标题（默认同 base_path）。
        """
        lines = [f"📁 {title or base_path}（共 {len(items)} 项）"]
        client = self._create_client()
        try:
            async with client:
                for i, item in enumerate(items[: self._max_list_items()], 1):
                    name = str(item.get("name") or "")
                    if not name:
                        continue
                    is_dir = bool(item.get("is_dir", False))
                    parent = str(item.get("parent") or base_path)
                    full = self._join_path(parent, name)
                    if is_dir:
                        lines.append(f"{i}. 📁 {name}/")
                        continue
                    size = item.get("size")
                    rec = self.records.find(full)
                    note = f" ｜上传者：{rec['uploader_name']}" if rec else ""
                    lines.append(f"{i}. 📄 {name}（{_fmt_size(size)}）{note}")
                    link = await client.get_share_link(full)
                    if link:
                        lines.append(f"   🔗 {link}")
        except Exception as e:
            logger.error(f"渲染文件列表失败: {e}")
            lines.append("（部分文件分享链接获取失败）")
        if len(items) > self._max_list_items():
            lines.append(f"（仅显示前 {self._max_list_items()} 项）")
        return "\n".join(lines)

    # ================= 命令组 =================

    @filter.command_group("ol", alias=["网盘", "openlist"])
    def ol_group(self):
        """OpenList 共享命令组。"""
        pass

    @ol_group.command("help", alias=["帮助"])
    async def help_cmd(self, event: AstrMessageEvent):
        ok, reason = self._check_permission(event)
        if not ok:
            yield event.plain_result(reason)
            return
        in_group = bool(self._get_group_id(event))
        notify_desc = "并在群里 @ 你告知结果" if in_group else "并直接回复你上传结果"
        minutes = self._cache_ttl_seconds() // 60
        yield event.plain_result(
            "📦 OpenList 共享插件\n\n"
            "📤 上传：先发送文件（机器人会静默接收，不回复）\n"
            f"　{minutes} 分钟内发送 /ol up [目标目录] 即可上传\n"
            "　也支持引用（回复）文件消息后再发送本指令。\n"
            f"　文件会先经 LLM 审核，通过后自动上传，{notify_desc}。\n\n"
            "📂 查询：\n"
            "　/ol ls [路径]　　　列出文件与分享链接\n"
            "　/ol search 关键词　搜索文件\n"
            "　/ol info 路径　　　查看文件详情与分享链接\n\n"
            "🔗 查询结果直接返回分享链接，不下载文件。"
        )

    @ol_group.command("up", alias=["上传", "upload"])
    async def up_cmd(self, event: AstrMessageEvent, target: str = ""):
        """引用文件后上传（需 LLM 审核）。"""
        ok, reason = self._check_permission(event)
        if not ok:
            yield event.plain_result(reason)
            return
        if not self._openlist_url():
            yield event.plain_result("❌ OpenList 地址未配置，请联系管理员在插件设置中配置。")
            return

        target_path = self._norm_path(target) if (target or "").strip() else self._default_upload_path()
        components, source, fail_reason, cache_entry = self._resolve_upload_components(event)
        if not components:
            yield event.plain_result(
                f"❌ {fail_reason}\n"
                "用法：引用文件 + /ol up [目标目录]，或直接把文件与本指令一起发送。"
            )
            return
        if source == "direct":
            logger.info("未引用消息，直接使用本条消息里的文件")
        for comp in components:
            async for result in self._process_upload(
                event, comp, target_path, source=source, cache_entry=cache_entry
            ):
                yield result

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def cache_file_messages(self, event: AstrMessageEvent):
        """被动记录文件消息，供无法展开引用内容的平台（如微信）兜底定位。"""
        self._cache_file_message(event)
        return

    @ol_group.command("ls", alias=["列表", "list"])
    async def ls_cmd(self, event: AstrMessageEvent, path: str = ""):
        """列出目录内容，文件附带分享链接。"""
        ok, reason = self._check_permission(event)
        if not ok:
            yield event.plain_result(reason)
            return
        if not self._openlist_url():
            yield event.plain_result("❌ OpenList 地址未配置，请联系管理员在插件设置中配置。")
            return
        path = self._norm_path(path)
        try:
            async with self._create_client() as client:
                data = await client.list_files(path, per_page=self._max_list_items())
                if data is None:
                    yield event.plain_result(f"❌ 无法访问目录：{path}")
                    return
                items = data.get("content") or []
        except Exception as e:
            logger.error(f"列目录失败: {e}")
            yield event.plain_result(f"❌ 列目录失败：{path}")
            return
        rendered = await self._render_items(items, path)
        yield event.plain_result(rendered)

    @ol_group.command("search", alias=["搜索"])
    async def search_cmd(self, event: AstrMessageEvent, keyword: str):
        """按关键词搜索文件。"""
        ok, reason = self._check_permission(event)
        if not ok:
            yield event.plain_result(reason)
            return
        if not self._openlist_url():
            yield event.plain_result("❌ OpenList 地址未配置，请联系管理员在插件设置中配置。")
            return
        keyword = (keyword or "").strip()
        if not keyword:
            yield event.plain_result("用法：/ol search 关键词")
            return
        try:
            async with self._create_client() as client:
                items = await client.search_files(keyword, per_page=self._max_list_items())
        except Exception as e:
            logger.error(f"搜索失败: {e}")
            yield event.plain_result("❌ 搜索失败，请稍后重试。")
            return
        if not items:
            yield event.plain_result(f"未找到与「{keyword}」相关的文件。")
            return
        # 搜索结果的真实路径根为 "/"，展示标题单独设置
        rendered = await self._render_items(
            items, "/", title=f"搜索结果：{keyword}"
        )
        yield event.plain_result(rendered)

    @ol_group.command("info", alias=["信息"])
    async def info_cmd(self, event: AstrMessageEvent, path: str):
        """查看文件详情与分享链接。"""
        ok, reason = self._check_permission(event)
        if not ok:
            yield event.plain_result(reason)
            return
        if not self._openlist_url():
            yield event.plain_result("❌ OpenList 地址未配置，请联系管理员在插件设置中配置。")
            return
        path = (path or "").strip()
        if not path:
            yield event.plain_result("用法：/ol info /目录/文件名")
            return
        path = self._norm_path(path)
        try:
            async with self._create_client() as client:
                info = await client.get_file_info(path)
                if not info:
                    yield event.plain_result(f"❌ 未找到：{path}")
                    return
                link = None if info.get("is_dir", False) else await client.get_share_link(path)
        except Exception as e:
            logger.error(f"获取文件信息失败: {e}")
            yield event.plain_result("❌ 获取信息失败，请稍后重试。")
            return
        rec = self.records.find(path)
        lines = [
            f"📄 {info.get('name', '')}",
            f"路径：{path}",
            f"类型：{'📁 目录' if info.get('is_dir', False) else '📄 文件'}",
            f"大小：{_fmt_size(info.get('size'))}",
            f"修改时间：{info.get('modified') or '未知'}",
        ]
        if rec:
            lines.append(f"上传者：{rec['uploader_name']}（{rec['uploader_id']}）")
            lines.append(f"上传时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime(rec['time']))}")
        if link:
            lines.append(f"🔗 分享链接：{link}")
        yield event.plain_result("\n".join(lines))

    async def terminate(self):
        """插件卸载清理。"""
        self.records = None
        logger.info("OpenList 共享插件已卸载")
