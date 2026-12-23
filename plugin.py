"""麦麦要换头像（cateye_mai_set_avatar）— MaiBot 插件入口。

功能：
- 每天在配置的触发时间（默认 08:30）叠加随机漂移后，从头像库随机抽取一张
  更换 bot 的 QQ 头像（经适配器的 set_qq_avatar 接口）。
- 插件首次运行时自动捕获 bot 当前头像入库（失败则每次启动重试直到成功）。
- /msa bot：捕获 bot 当前头像入库（**管理员**）。
- /msa list [组号]：按添加时间序号合并转发查看头像（每组 20 张，单张压缩到
  500KB 以内；缩略图缓存 5 小时，每次重启清空）（**管理员**）。
- /msa remove 序号：移除指定序号的头像（**管理员**）。
- /msa add [名称]：引用一条含图片的消息，把图片加入头像库（**管理员**）。
- /msa debug random：强制立即随机换一次头像（**管理员**）。
- 管理员 = 宿主管理员（plugin.permission）∪ 插件配置 core.admins，按纯 ID 归一
  去重（宿主读取失败降级为仅插件配置；本地控制台天然放行）。
- 更换头像后按配置向 planner / replyer 注入提醒（「你在 …… 更换了一次头像」），
  保留时长可配置（默认 24 小时），持久化存储，超时自动失效。
- LLM 工具 change_avatar：供 bot 主动换头像；每日上限 + 冷却，不可用时自动隐藏。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import random
import re
import shutil
import socket
import time
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
import yarl
from maibot_sdk import Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import (
    CONFIG_RELOAD_SCOPE_SELF,
    ErrorPolicy,
    HookMode,
    HookOrder,
)

from .avatar_store import (
    AvatarStoreError,
    add_image_bytes,
    compress_jpeg,
    find_entry_by_path,
    find_entry_by_seq,
    list_avatar_files,
    load_registry,
    load_square_png,
    remove_entry_by_seq,
    save_registry,
    sync_registry,
)
from .config import SetAvatarPluginConfig, SUPPORTED_CONFIG_VERSION
from .schedule import (
    DEFAULT_DRIFT_SPEC,
    DEFAULT_TRIGGER_TIME,
    format_drift_minutes,
    parse_drift_spec,
    parse_trigger_time,
    roll_planned_datetime,
)

try:  # 管理员判定统一模块（复制自 cateye_common，随插件分发）
    from .admin_util import collect_admins, plain_id
except ImportError:  # 平铺目录加载时无包上下文
    from admin_util import collect_admins, plain_id

# 与 _manifest.json 的 id 一致；工具组件全名 = PLUGIN_ID.TOOL_NAME。
PLUGIN_ID = "github.cateye.mai.set_avatar"
TOOL_NAME = "change_avatar"

# 适配器提供的换头像 API：SnowLuma（合并版）与 NapCat 适配器使用同一命名空间。
# 无硬性插件依赖，运行时按「短名 → 全名候选」自动探测（两者都装时短名歧义，回退全名）。
API_SET_QQ_AVATAR_SHORT = "adapter.napcat.account.set_qq_avatar"
API_SET_QQ_AVATAR_CANDIDATES = (
    API_SET_QQ_AVATAR_SHORT,
    "maibot-team.snowluma-adapter.adapter.napcat.account.set_qq_avatar",
    "maibot-team.napcat-adapter.adapter.napcat.account.set_qq_avatar",
)
# get_login_info：取 bot 自己的 QQ 号，用于拼接 QQ 头像下载地址（文档 §13-11：
# 不要反查历史消息取机器人信息，用适配器 API 查询并缓存）。
API_GET_LOGIN_INFO_CANDIDATES = (
    "adapter.napcat.system.get_login_info",
    "maibot-team.snowluma-adapter.adapter.napcat.system.get_login_info",
    "maibot-team.napcat-adapter.adapter.napcat.system.get_login_info",
)

# QQ 头像下载地址（多域名兜底；s=640 为大图）。
QQ_AVATAR_URL_TEMPLATES = (
    "https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640",
    "https://q2.qlogo.cn/g?b=qq&nk={qq}&s=640",
)

TICK_SECONDS = 30
MAX_DAILY_ATTEMPTS = 3
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
IMAGE_DIR_NAME = "image"
STATE_FILE_NAME = "state.json"
REGISTRY_FILE_NAME = "avatar_index.json"
THUMB_CACHE_DIR_NAME = "thumb_cache"

# 首次运行捕获 bot 头像：适配器可能比插件晚就绪，按固定节奏重试。
INITIAL_CAPTURE_MAX_ATTEMPTS = 10
INITIAL_CAPTURE_RETRY_SECONDS = 30

# /msa list：每组张数（宿主单帧 16MB 上限：20 张 × 500KB → base64 后约 13.4MB）。
LIST_PAGE_SIZE = 20
# 缩略图缓存有效期；每次启动整个缓存目录直接清空（防缓存遗留）。
THUMB_TTL_SECONDS = 5 * 3600

# 图片下载（SSRF 护栏，见开发文档 §7.1「工具参数安全」/§14 陷阱 14）：
# 只允许 http/https，且解析后的目标地址不得落在环回/私网/链路本地/保留网段
# （含云元数据地址 169.254.169.254）。重定向逐跳重新校验。
ALLOWED_URL_SCHEMES = ("http", "https")
DOWNLOAD_TIMEOUT_SECONDS = 30
MAX_DOWNLOAD_REDIRECTS = 3
DOWNLOAD_USER_AGENT = "MaiBot-SetAvatar/0.1"

# 命令匹配：宿主用 re.search；回复场景下命令不在文本开头，
# 用 (?<!\S) 负向前瞻代替行首锚点（文档 §7.2）。
MSA_COMMAND_PATTERN = r"(?<!\S)/?msa(?:\s+(?P<sub>add|debug|bot|list|remove)(?:\s+(?P<arg>.+))?)?\s*$"

_MSA_USAGE = (
    "用法（仅管理员）：\n"
    "- 引用一条含图片的消息发送 /msa add [名称] —— 把图片加入头像库\n"
    "  （/msa add 用哈希命名且按内容去重；/msa add 头像1 按名称保存，同名覆盖）\n"
    "- /msa bot —— 捕获 bot 当前头像入库\n"
    "- /msa list [组号] —— 合并转发查看头像（按添加时间序号排列，每组 20 张；"
    "省略组号 = 第 1 组，/msa list 2 从序号 21 继续）\n"
    "- /msa remove 序号 —— 移除指定序号的头像\n"
    "- /msa debug random —— 强制立即随机换一次头像（不影响每日计划与工具配额）"
)
_MSA_DEBUG_USAGE = "未知的 debug 子命令，可用：/msa debug random（强制随机换一次头像）。"

# 更换提醒的时间戳键（state.json，持久化，重启保留）。
NOTICE_LAST_TS_KEY = "notice_last_ts"


# CGNAT 网段：Python 3.12 的 ipaddress.is_private 不覆盖该段（与 cateye_common
# url_guard 的黑名单口径一致），云主机/CGNAT 组网下单独拦截。
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def _ip_is_forbidden(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or ip in _CGNAT_NETWORK
    )


# 解析器基类按 aiohttp 版本兼容取用：顶层导出（旧版）/ aiohttp.abc（新版），
# 都没有时退化为普通类（TCPConnector 对 resolve/close 是鸭子类型调用）。
try:
    from aiohttp.abc import AbstractResolver as _AiohttpResolverBase
except ImportError:  # pragma: no cover - 取决于 aiohttp 版本
    try:
        from aiohttp.resolver import AbstractResolver as _AiohttpResolverBase
    except ImportError:
        _AiohttpResolverBase = object  # type: ignore[assignment,misc]


class _GuardedResolver(_AiohttpResolverBase):
    """SSRF 加固解析器：让地址校验与实际连接使用同一组解析结果。

    aiohttp 默认在建立连接时重新解析域名，与下载前的 getaddrinfo 校验之间存在
    TOCTOU 窗口（域名可在此间隙切到内网 IP，即 DNS rebinding）。这里把解析收口：
    只向连接器提供复查通过的地址，避免连到解析过程中出现的内网地址。
    基类按 aiohttp 版本兼容取用（顶层导出 / aiohttp.abc），都没有时退化为鸭子类型。
    """

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_UNSPEC
    ) -> list[dict[str, str | int]]:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=family, type=socket.SOCK_STREAM
        )
        result: list[dict[str, str | int]] = []
        for fam, _type, proto, _canonname, sockaddr in infos:
            try:
                ip = ipaddress.ip_address(str(sockaddr[0]).split("%")[0])
            except ValueError:
                continue
            if _ip_is_forbidden(ip):
                continue
            result.append({
                "hostname": host,
                "host": str(ip),
                "port": sockaddr[1],
                "family": fam,
                "proto": proto,
                "flags": socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
            })
        if not result:
            raise OSError(f"no safe address to connect for {host!r}")
        return result

    async def close(self) -> None:
        return None


def _is_forbidden_target(host: str) -> bool:
    """判断主机名是否指向本机/内网/元数据等不应访问的地址。"""
    raw = str(host or "").strip().strip("[]").rstrip(".").lower()
    if not raw:
        return True
    if raw in ("localhost", "localhost.localdomain") or raw.endswith(".localhost"):
        return True
    infos = socket.getaddrinfo(raw, None, proto=socket.IPPROTO_TCP)
    if not infos:
        raise socket.gaierror("没有解析到地址")
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except ValueError:
            return True
        if _ip_is_forbidden(ip):
            return True
    return False


async def _validate_download_url(url: str) -> str:
    """校验图片下载地址；不合法时抛 RuntimeError（异常文本不回显 HTTP 状态码）。

    DNS 解析是同步阻塞调用，移入 asyncio.to_thread 执行（不阻塞事件循环线程）。
    """
    candidate = str(url or "").strip()
    if not candidate:
        raise RuntimeError("图片链接为空")
    try:
        parts = urlsplit(candidate)
    except ValueError as exc:
        raise RuntimeError("图片链接格式不合法") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_URL_SCHEMES:
        raise RuntimeError("仅支持 http/https 图片链接")
    host = parts.hostname or ""
    if not host:
        raise RuntimeError("图片链接缺少主机名")
    try:
        forbidden = await asyncio.to_thread(_is_forbidden_target, host)
    except OSError as exc:
        raise RuntimeError(f"图片链接域名解析失败：{host}") from exc
    if forbidden:
        raise RuntimeError("图片链接指向本机或内网地址，已拒绝下载")
    return candidate


# 常见图片格式的文件头魔数（WEBP 为 RIFF 容器，单独判 8-12 字节）。
_IMAGE_MAGIC_PREFIXES = (
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"\xff\xd8\xff",  # JPEG
    b"GIF87a",  # GIF
    b"GIF89a",  # GIF
    b"BM",  # BMP
)


def _response_is_image(content_type: str, data: bytes) -> bool:
    """下载响应的图片内容校验：Content-Type 须为 image/*。

    Content-Type 缺失或为通用二进制类型（application/octet-stream）时按文件
    魔数兜底嗅探；其余非 image/* 类型直接拒绝（减少无效下载）。
    """
    head = (data or b"")[:16]
    if not head:
        return False
    if content_type.startswith("image/"):
        return True
    if content_type and content_type != "application/octet-stream":
        return False
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    return head.startswith(_IMAGE_MAGIC_PREFIXES)


def _find_image_segment(node: Any) -> dict[str, Any] | None:
    """在消息段结构中寻找第一张图片段（image / emoji），要求带二进制或链接。"""
    if isinstance(node, dict):
        if str(node.get("type") or "") in ("image", "emoji"):
            has_binary = bool(str(node.get("binary_data_base64") or "").strip())
            if has_binary or _segment_image_url(node):
                return node
        for value in node.values():
            found = _find_image_segment(value)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_image_segment(item)
            if found is not None:
                return found
    return None


def _find_reply_target_id(message: dict[str, Any]) -> str:
    """从消息结构中提取被回复消息的 message_id（reply 段 data.target_message_id）。"""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if str(node.get("type") or "") == "reply":
                data = node.get("data")
                if isinstance(data, dict):
                    target = str(data.get("target_message_id") or "").strip()
                    if target:
                        found.append(target)
                elif data:
                    found.append(str(data).strip())
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(message)
    return found[0] if found else ""


def _segment_image_url(segment: dict[str, Any]) -> str:
    """读取图片段上的 url（段顶层或 data 内）。"""
    for source in (segment, segment.get("data")):
        if isinstance(source, dict):
            url = str(source.get("url") or "").strip()
            if url:
                return url
    return ""


def _positive_index(value: str) -> int | None:
    """Parse bounded positive integer command arguments without Unicode/int overflow."""
    if not value.isdecimal() or len(value) > 18:
        return None
    parsed = int(value)
    return parsed if parsed > 0 else None

class SetAvatarPlugin(MaiBotPlugin):
    """每日随机头像插件。"""

    config_model: ClassVar[type[SetAvatarPluginConfig] | None] = SetAvatarPluginConfig

    def __init__(self) -> None:
        super().__init__()
        self._scheduler_task: asyncio.Task[None] | None = None
        self._initial_capture_task: asyncio.Task[None] | None = None
        self._state_lock = asyncio.Lock()
        self._tool_visible: bool | None = None  # None = 尚未确认（组件注册后默认可见）
        self._daily_attempts = 0
        self._set_avatar_api_name = ""  # 已探测到的换头像 API 名（空 = 未解析）
        self._login_api_name = ""  # 已探测到的 get_login_info API 名（空 = 未解析）
        self._notice_last_ts = 0.0  # 上次更换头像的时间戳（内存缓存，持久化见 state.json）

    # ==================== 生命周期 ====================

    async def on_load(self) -> None:
        self.ctx.logger.info(
            "麦麦要换头像插件已加载（version=%s，enabled=%s，每日随机=%s，工具=%s）",
            SUPPORTED_CONFIG_VERSION,
            self.config.plugin.enabled,
            self.config.daily.enabled,
            self.config.tool.allow_bot,
        )
        try:
            self._image_dir().mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.ctx.logger.warning("创建头像库目录失败：%s", exc)
        self._clear_thumb_cache()  # 每次启动清空缩略图缓存，防缓存遗留
        self._sync_registry(save=True)
        state = self._load_state()
        self._notice_last_ts = float(state.get(NOTICE_LAST_TS_KEY) or 0.0)
        self._ensure_daily_plan(state)
        self._sync_scheduler()
        await self._refresh_tool_visibility()
        if not bool(state.get("initial_avatar_captured")):
            if bool(self.config.plugin.enabled):
                self._initial_capture_task = asyncio.create_task(self._initial_capture_loop())
            else:
                self.ctx.logger.info(
                    "插件未启用，跳过首次运行头像捕获（启用后重启会再次自动尝试）"
                )

    async def on_unload(self) -> None:
        for task in (self._scheduler_task, self._initial_capture_task):
            if task:
                task.cancel()
        self._scheduler_task = None
        self._initial_capture_task = None
        self.ctx.logger.info("麦麦要换头像插件已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        if scope != CONFIG_RELOAD_SCOPE_SELF:
            return
        self.ctx.logger.info("配置已热更新（version=%s）", version)
        # 与 _tick/工具路径共用状态锁：_ensure_daily_plan 可能写 state.json。
        async with self._state_lock:
            state = self._load_state()
            daily = state.get("daily")
            reshuffle = isinstance(daily, dict) and daily.get("date") == self._today_str() and not daily.get("result")
            self._ensure_daily_plan(state, reshuffle=reshuffle)
        self._sync_scheduler()
        await self._refresh_tool_visibility()

    # ==================== 定时调度 ====================

    def _sync_scheduler(self) -> None:
        """按插件启用状态启动/停止调度循环。"""
        should_run = bool(self.config.plugin.enabled)
        running = self._scheduler_task is not None and not self._scheduler_task.done()
        if should_run and not running:
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())
        elif not should_run and running:
            self._scheduler_task.cancel()
            self._scheduler_task = None

    async def _scheduler_loop(self) -> None:
        self.ctx.logger.info("定时调度器已启动（每 %d 秒检查一次）", TICK_SECONDS)
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ctx.logger.error("调度检查异常：%s", exc)
            try:
                await self._refresh_tool_visibility()
            except Exception as exc:
                self.ctx.logger.warning("刷新工具可见性异常：%s", exc)
            await asyncio.sleep(TICK_SECONDS)

    async def _tick(self) -> None:
        if not self.config.plugin.enabled or not self.config.daily.enabled:
            return
        # 全程持有状态锁（含 _ensure_daily_plan 的写路径），消除与工具/命令
        # 路径并发读写 state.json 的丢更新窗口。
        async with self._state_lock:
            state = self._load_state()
            self._ensure_daily_plan(state)
            daily = state.get("daily")
            if not isinstance(daily, dict) or daily.get("result"):
                return
            if time.time() < float(daily.get("planned_ts") or 0):
                return
            skip_probability = float(self.config.daily.skip_probability)
            if random.random() < skip_probability:
                daily["result"] = "skipped_random"
                self._save_state(state)
                self.ctx.logger.info("今日掷中跳过概率（%.2f），今天不换头像", skip_probability)
                return
            self._daily_attempts += 1
            ok, detail = await self._change_avatar_randomly(source="每日随机")
            # _change_avatar_randomly 内部会写入提醒时间戳（_record_change_notice），
            # 必须重新加载状态再写 result，否则旧副本会把时间戳覆盖回滚。
            state = self._load_state()
            daily = state.get("daily") if isinstance(state.get("daily"), dict) else {}
            if ok:
                daily["result"] = "changed"
            elif self._daily_attempts >= MAX_DAILY_ATTEMPTS:
                daily["result"] = "failed"
            self._save_state(state)

    def _ensure_daily_plan(self, state: dict[str, Any], reshuffle: bool = False) -> None:
        """确保状态里存在今天的换头像计划；配置变化时（当天未完成）可重排。"""
        daily = state.get("daily")
        if not isinstance(daily, dict):
            daily = {}
            state["daily"] = daily
        today = self._today_str()
        has_plan = daily.get("date") == today and bool(daily.get("planned_ts"))
        if has_plan and daily.get("result"):
            return  # 今天已出结果（更换/跳过/失败放弃），保持不动
        if has_plan and not reshuffle:
            return
        trigger = parse_trigger_time(self.config.daily.trigger_time)
        if trigger is None:
            self.ctx.logger.warning(
                "trigger_time 配置非法：%r（应为 HH:MM），回退 %s",
                self.config.daily.trigger_time,
                DEFAULT_TRIGGER_TIME,
            )
            trigger = parse_trigger_time(DEFAULT_TRIGGER_TIME)
        drift = parse_drift_spec(self.config.daily.drift_spec)
        if drift is None:
            self.ctx.logger.warning(
                "drift_spec 配置非法（缺少引号或中间的 - ）：%r，回退 %s",
                self.config.daily.drift_spec,
                DEFAULT_DRIFT_SPEC,
            )
            drift = parse_drift_spec(DEFAULT_DRIFT_SPEC)
        planned, drift_minutes = roll_planned_datetime(trigger, drift)
        daily["date"] = today
        daily["planned_ts"] = planned.timestamp()
        daily["result"] = None
        self._daily_attempts = 0
        self._save_state(state)
        self.ctx.logger.info(
            "今日换头像计划时间：%s（触发 %s，漂移 %s）",
            planned.strftime("%Y-%m-%d %H:%M:%S"),
            trigger.strftime("%H:%M"),
            format_drift_minutes(drift_minutes),
        )

    # ==================== 更换头像 ====================

    async def _change_avatar_randomly(self, source: str) -> tuple[bool, str]:
        """从头像库随机抽一张，处理后经适配器设置为 QQ 头像。"""
        files = list_avatar_files(self._image_dir(), self._extra_dir())
        if not files:
            self.ctx.logger.warning("头像库为空（数据目录 image 子目录与额外路径均无图片），无法更换头像")
            return False, "头像库为空"
        path = random.choice(files)
        square_mode = str(self.config.core.square_mode)
        try:
            png_bytes = await asyncio.to_thread(load_square_png, path, square_mode)
            await self._set_avatar_bytes(png_bytes)
        except Exception as exc:
            self.ctx.logger.error("[%s] 更换头像失败（%s）：%s", source, path.name, exc)
            return False, str(exc)
        self.ctx.logger.info(
            "[%s] 已从 %d 张头像中抽取「%s」并更换 QQ 头像", source, len(files), path.name
        )
        self._record_change_notice()
        return True, path.stem

    async def _set_avatar_bytes(self, png_bytes: bytes) -> None:
        """探测并调用适配器的 set_qq_avatar（file 支持 base64:// 前缀内联）。"""
        api_name = await self._resolve_set_avatar_api()
        payload = "base64://" + base64.b64encode(png_bytes).decode("ascii")
        response = await self.ctx.api.call(api_name, params={"file": payload})
        if isinstance(response, dict) and response.get("success") is False:
            # 适配器可能已被更换，清掉缓存下次重新探测。
            self._set_avatar_api_name = ""
            raise RuntimeError(str(response.get("error") or "适配器返回失败"))

    async def _probe_api(self, candidates: tuple[str, ...], what: str) -> str:
        """按候选顺序探测已注册的适配器 API 名，找不到时抛 RuntimeError。"""
        problems: list[str] = []
        for name in candidates:
            try:
                meta = await self.ctx.api.get(name)
            except Exception as exc:
                meta = None
                problems.append(f"{name}: 探测异常 {exc}")
            if meta:
                return name
            problems.append(f"{name}: 未注册")
        raise RuntimeError(
            f"未找到可用的{what}接口，请安装 maibot-team.snowluma-adapter 或 "
            f"maibot-team.napcat-adapter 适配器之一（{'；'.join(problems)}）"
        )

    async def _resolve_set_avatar_api(self) -> str:
        """解析当前环境可用的 set_qq_avatar API 名（成功结果缓存）。

        短名在恰好安装一个适配器时命中；两个适配器并存导致短名歧义
        （或短名未注册）时，按全名候选依次探测。
        """
        if self._set_avatar_api_name:
            return self._set_avatar_api_name
        name = await self._probe_api(API_SET_QQ_AVATAR_CANDIDATES, "换头像")
        self._set_avatar_api_name = name
        self.ctx.logger.info("换头像接口已解析：%s", name)
        return name

    async def _resolve_login_api(self) -> str:
        """解析当前环境可用的 get_login_info API 名（成功结果缓存）。"""
        if self._login_api_name:
            return self._login_api_name
        name = await self._probe_api(API_GET_LOGIN_INFO_CANDIDATES, "获取登录信息")
        self._login_api_name = name
        self.ctx.logger.info("登录信息接口已解析：%s", name)
        return name

    # ==================== 捕获 bot 头像 ====================

    async def _initial_capture_loop(self) -> None:
        """首次运行自动捕获 bot 当前头像入库（适配器晚就绪时按节奏重试）。"""
        for attempt in range(1, INITIAL_CAPTURE_MAX_ATTEMPTS + 1):
            try:
                ok, detail = await self._capture_bot_avatar(source="首次运行")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                ok, detail = False, str(exc)
            if ok:
                state = self._load_state()
                state["initial_avatar_captured"] = True
                self._save_state(state)
                self.ctx.logger.info("首次运行头像捕获完成：%s", detail)
                return
            self.ctx.logger.warning(
                "首次运行头像捕获失败（第 %d/%d 次）：%s",
                attempt,
                INITIAL_CAPTURE_MAX_ATTEMPTS,
                detail,
            )
            await asyncio.sleep(INITIAL_CAPTURE_RETRY_SECONDS)
        self.ctx.logger.warning(
            "首次运行头像捕获在 %d 次尝试后放弃；重启插件后可再次自动尝试，"
            "或用 /msa bot 手动捕获",
            INITIAL_CAPTURE_MAX_ATTEMPTS,
        )

    async def _capture_bot_avatar(self, source: str) -> tuple[bool, str]:
        """下载 bot 当前 QQ 头像并加入头像库（哈希命名，同图去重）。"""
        try:
            qq = await self._get_bot_qq()
            errors: list[str] = []
            for template in QQ_AVATAR_URL_TEMPLATES:
                url = template.format(qq=qq)
                host = urlsplit(url).hostname
                try:
                    data = await self._download_bytes(url)
                except Exception as exc:
                    errors.append(f"{host} 下载失败：{exc}")
                    continue
                try:
                    path, md5_hex, status = await asyncio.to_thread(
                        add_image_bytes, data, self._image_dir(), None
                    )
                except AvatarStoreError as exc:
                    errors.append(f"{host} 图片校验失败：{exc}")
                    continue
                break
            else:
                last_error = "\n".join(errors) or "没有可用的头像下载地址"
                self.ctx.logger.error("[%s] 捕获 bot 头像失败：%s", source, last_error)
                return False, last_error
            registry = self._sync_registry(save=True)
            entry = find_entry_by_path(registry, path)
            seq = int(entry["seq"]) if entry else 0
            if status == "duplicate":
                text = f"bot 当前头像已在库中：「{path.name}」（序号 {seq}，md5={md5_hex}）"
            else:
                text = f"已捕获 bot 当前头像入库：「{path.name}」（序号 {seq}，md5={md5_hex}）"
            self.ctx.logger.info("[%s] %s", source, text)
            return True, text
        except Exception as exc:
            self.ctx.logger.error("[%s] 捕获 bot 头像失败：%s", source, exc)
            return False, str(exc)

    async def _get_bot_qq(self) -> str:
        """经适配器 get_login_info 取 bot 自己的 QQ 号。"""
        api_name = await self._resolve_login_api()
        response = await self.ctx.api.call(api_name)
        if isinstance(response, dict) and response.get("success") is False:
            self._login_api_name = ""
            raise RuntimeError(str(response.get("error") or "适配器返回失败"))
        payload = response
        if isinstance(response, dict) and isinstance(response.get("data"), dict):
            payload = response["data"]
        qq = str((payload or {}).get("user_id") or "").strip()
        if not qq:
            raise RuntimeError("get_login_info 未返回 user_id，无法定位 bot QQ 号")
        return qq

    # ==================== 工具（LLM） ====================

    def _tool_unavailable_reason(self) -> str:
        """工具当前不可用的原因；可用时返回空串。"""
        tool = self.config.tool
        if not self.config.plugin.enabled or not tool.allow_bot:
            return "功能已在配置中关闭"
        state = self._load_state()
        tool_state = state.get("tool")
        tool_state = tool_state if isinstance(tool_state, dict) else {}
        today = self._today_str()
        count = int(tool_state.get("count") or 0) if tool_state.get("date") == today else 0
        if count >= int(tool.daily_limit):
            return f"今日次数已用完（{count}/{tool.daily_limit}）"
        cooldown_seconds = float(tool.cooldown_hours) * 3600.0
        last_ts = float(tool_state.get("last_ts") or 0.0)
        if cooldown_seconds > 0 and last_ts > 0:
            remaining = cooldown_seconds - (time.time() - last_ts)
            if remaining > 0:
                return f"冷却中，约 {int(remaining // 60) + 1} 分钟后可再次调用"
        return ""

    async def _refresh_tool_visibility(self) -> None:
        """按配置与配额状态启用/禁用工具组件（不可用即不暴露给模型）。"""
        if self._tool_visible is None:
            self._tool_visible = True
        should_show = bool(self.config.plugin.enabled) and not self._tool_unavailable_reason()
        if should_show == self._tool_visible:
            return
        full_name = f"{PLUGIN_ID}.{TOOL_NAME}"
        try:
            if should_show:
                await self.ctx.component.enable_component(full_name, "tool", scope="global")
            else:
                await self.ctx.component.disable_component(full_name, "tool", scope="global")
        except Exception as exc:
            self.ctx.logger.warning("切换工具可见性失败（目标：%s）：%s", "显示" if should_show else "隐藏", exc)
            return
        self._tool_visible = should_show
        self.ctx.logger.info("换头像工具已%s", "暴露" if should_show else "隐藏")

    @Tool(
        TOOL_NAME,
        brief_description="更换你自己的QQ头像",
        detailed_description=(
            "从头像库中随机抽取一张图片，处理后设置为你的 QQ 头像。\n"
            "仅当用户明确要求「换头像 / 更换头像 / 随机换个头像」等时才调用；"
            "不要在其他话题下调用。本工具无需参数，也无法指定具体图片或图片名。"
        ),
    )
    async def tool_change_avatar(self, **kwargs: Any) -> dict[str, Any]:
        reason = self._tool_unavailable_reason()
        if reason:
            return {"success": False, "content": f"当前无法更换头像：{reason}"}
        async with self._state_lock:
            reason = self._tool_unavailable_reason()
            if reason:
                return {"success": False, "content": f"当前无法更换头像：{reason}"}
            ok, detail = await self._change_avatar_randomly(source="工具")
            if not ok:
                return {"success": False, "content": f"换头像失败：{detail}"}
            state = self._load_state()
            tool_state = state.get("tool")
            tool_state = tool_state if isinstance(tool_state, dict) else {}
            today = self._today_str()
            count = int(tool_state.get("count") or 0) if tool_state.get("date") == today else 0
            state["tool"] = {"date": today, "count": count + 1, "last_ts": time.time()}
            self._save_state(state)
        await self._refresh_tool_visibility()
        return {"success": True, "content": f"已从头像库随机抽取并换上新头像「{detail}」。"}

    # ==================== 命令 ====================

    @Command(
        "msa",
        description=(
            "头像库命令（管理员）：/msa bot 捕获当前头像入库；/msa list [组号] 查看头像；"
            "/msa remove 序号 移除头像；/msa add [名称] 添加头像；/msa debug random 强制换头像"
        ),
        pattern=MSA_COMMAND_PATTERN,
        # 鉴权走插件自管（文档 §7.2 方式二）：管理员 = 宿主管理员
        # （plugin.permission）∪ 配置 core.admins，按纯 ID 归一去重；
        # 本地控制台（is_local_operator）天然放行。
    )
    async def cmd_msa(self, **kwargs: Any) -> tuple[bool, str, bool]:
        stream_id = str(kwargs.get("stream_id") or "")
        groups = kwargs.get("matched_groups")
        groups = groups if isinstance(groups, dict) else {}
        sub = str(groups.get("sub") or "").strip().lower()

        if not sub:
            # 裸 msa（无子命令）：仅显示用法，不触发任何动作，也不要求管理员
            # （帮助文案本身已注明各命令仅管理员可用）；带子命令时才走鉴权。
            await self.ctx.send.text(_MSA_USAGE, stream_id)
            return True, "msa usage", True

        if not await self._is_admin(kwargs):
            await self.ctx.send.text("权限不足：/msa 仅管理员可用。", stream_id)
            return False, "msa permission denied", True
        arg = str(groups.get("arg") or "").strip()
        index = _positive_index(arg)

        if sub == "debug":
            debug_cmd = arg.split()[0].lower() if arg else ""
            if debug_cmd != "random":
                await self.ctx.send.text(_MSA_DEBUG_USAGE, stream_id)
                return True, "msa debug usage", True
            # 与每日/工具路径共用 _state_lock：防止并发读写 state.json 互相丢更新。
            async with self._state_lock:
                ok, detail = await self._change_avatar_randomly(source="调试")
            if ok:
                await self.ctx.send.text(f"已强制随机更换头像：「{detail}」。", stream_id)
                return True, "debug random ok", True
            await self.ctx.send.text(f"强制换头像失败：{detail}", stream_id)
            return False, f"debug random failed: {detail}", True

        if sub == "bot":
            # /msa bot 捕获当前头像入库；/msa bot <组号> 等效 /msa <组号>（查看）。
            if arg:
                if index is None:
                    await self.ctx.send.text(
                        "用法：/msa bot（捕获当前头像入库）或 /msa bot 组号（查看对应组）",
                        stream_id,
                    )
                    return True, "msa bot usage", True
                return await self._handle_list(stream_id, index)
            ok, detail = await self._capture_bot_avatar(source="命令")
            await self.ctx.send.text(
                detail if ok else f"捕获失败：{detail}", stream_id
            )
            return ok, ("bot captured" if ok else "bot capture failed"), True

        if sub == "list":
            page = 1
            if arg:
                if index is None:
                    await self.ctx.send.text(
                        "用法：/msa list [组号]（组号为正整数，省略时为第 1 组）", stream_id
                    )
                    return True, "msa list usage", True
                page = index
            return await self._handle_list(stream_id, page)

        if sub == "remove":
            if index is None:
                await self.ctx.send.text("用法：/msa remove 序号（可用 /msa list 查看序号）", stream_id)
                return True, "msa remove usage", True
            return await self._handle_remove(stream_id, index)

        if sub != "add":
            await self.ctx.send.text(_MSA_USAGE, stream_id)
            return True, "msa usage", True

        name = arg

        data, source_desc = await self._collect_image_bytes(kwargs)
        if data is None:
            await self.ctx.send.text(f"添加失败：{source_desc}", stream_id)
            return False, source_desc, True

        try:
            path, md5_hex, status = await asyncio.to_thread(
                add_image_bytes, data, self._image_dir(), name or None
            )
        except AvatarStoreError as exc:
            await self.ctx.send.text(f"添加失败：{exc}", stream_id)
            return False, str(exc), True

        registry = self._sync_registry(save=True)
        entry = find_entry_by_path(registry, path)
        seq = int(entry["seq"]) if entry else 0

        if status == "duplicate":
            text = f"该图片已在头像库中（{path.name}，序号 {seq}，md5={md5_hex}），未重复添加。"
        elif status == "overwritten":
            text = f"已用{source_desc}的图片覆盖头像库中的「{path.stem}」（序号 {seq}）。"
        elif name:
            text = f"已把{source_desc}的图片加入头像库：「{path.stem}」（序号 {seq}）。"
        else:
            text = f"已把{source_desc}的图片加入头像库（哈希命名：{path.stem}，序号 {seq}）。"
        await self.ctx.send.text(text, stream_id)
        return True, "added", True

    # ==================== 管理员（宿主 ∪ 配置，纯 ID 去重） ====================

    async def _is_admin(self, kwargs: dict[str, Any]) -> bool:
        """命令鉴权：本地操作员天然放行；其余按纯 ID 比对管理员名单。"""
        if bool(kwargs.get("is_local_operator")):
            return True  # 本地控制台（bot_console 等）天然放行，与宿主规则一致
        # 触发者 ID 归一为纯数字（'qq:10001' 与 '10001' 视为同一人）后比对。
        return plain_id(str(kwargs.get("user_id") or "")) in await self._collect_admins()

    async def _collect_admins(self) -> list[str]:
        """管理员名单 = 宿主 `plugin.permission` ∪ 插件配置 core.admins，按纯 ID 去重。

        带平台前缀（'qq:10001'）与裸号（'10001'）视为同一人；宿主名单读取失败
        时降级为仅插件配置（debug 日志，不抛异常）；名单为空时一律拒绝（fail-closed）。
        """
        try:
            perms = await self.ctx.config.get("plugin.permission", None)
        except Exception as exc:
            self.ctx.logger.debug("读取宿主 plugin.permission 失败，降级为仅插件配置管理员：%s", exc)
            perms = None
        return collect_admins(perms, self.config.core.admins)

    # ==================== 更换提醒注入 ====================

    def _record_change_notice(self) -> None:
        """每次成功更换头像后刷新提醒时间戳（持久化，重启保留）。"""
        self._notice_last_ts = time.time()
        state = self._load_state()
        state[NOTICE_LAST_TS_KEY] = self._notice_last_ts
        self._save_state(state)

    def _notice_text(self) -> str:
        """当前应注入的提醒文案；不在保留期内返回空串。"""
        core = self.config.core
        if not core.change_notice_enabled or self._notice_last_ts <= 0:
            return ""
        duration = float(core.change_notice_hours) * 3600.0
        if duration <= 0 or time.time() - self._notice_last_ts > duration:
            return ""  # 超出保留时长且未再次更换 → 取消注入
        changed_at = datetime.fromtimestamp(self._notice_last_ts)
        return f"你在{changed_at.strftime('%Y-%m-%d %H:%M:%S')}更换了一次头像"

    def _inject_into_system_items(self, items: Any, text: str) -> list[Any] | None:
        """在系统开头的 SystemMessageItem 之后插入提醒条目，返回新条目列表。

        宿主 1.2.x+ 的 planner 载荷是 ContextItem 快照投影（``item_type``/
        ``meta``/``parts``），且宿主对 Hook 返回的 items 做**逐条强 schema
        校验**：任一条目不合法（meta 缺失/非字典等）都会让**整份修改**被
        静默丢弃并回退原文（v1.3.0 文档 §9.7.1）——连带同链其他插件的
        注入一起失效。因此快照投影下必须构造结构完整的 SystemMessageItem
        （meta 含唯一 item_id、继承的 logical_turn_id、ISO timestamp）；
        旧 role/content 投影则构造 {"role": "system", "content": ...}。
        找不到 system 条目时插到列表开头。返回 None 表示无法注入。
        """
        if not isinstance(items, list) or not items:
            return None
        insert_at = 0
        template: dict | None = None
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or item.get("item_type") or "").lower()
            if "system" in kind:
                template = item
                insert_at = index + 1
                break
        if template is not None and str(template.get("item_type") or ""):
            # ContextItem 快照投影：构造带完整 meta 的合法条目。
            # 此前实现是"复制模板后把所有键置 None"——meta 被置成 None，
            # 在宿主强校验下整份 items 修改被静默丢弃（v1.0.2 修复）。
            template_meta = template.get("meta")
            meta_base = dict(template_meta) if isinstance(template_meta, dict) else {}
            notice: dict[str, Any] = {
                "item_type": str(template.get("item_type") or "SystemMessageItem"),
                "meta": {
                    **meta_base,
                    "item_id": f"avatar-notice-{uuid4().hex}",
                    "logical_turn_id": meta_base.get("logical_turn_id"),
                    "timestamp": datetime.now().astimezone().isoformat(),
                },
                "parts": [{"type": "text", "text": text}],
            }
        elif template is not None:
            # 旧 role/content 投影：沿用模板的键结构，只替换内容
            notice = dict(template)
            content_key = "text" if ("content" not in notice and "text" in notice) else "content"
            notice[content_key] = text
        else:
            notice = {"type": "system", "content": text}
        new_items = list(items)
        new_items.insert(insert_at, notice)
        return new_items

    @HookHandler(
        "maisaka.planner.before_request",
        name="avatar_change_notice_planner",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
        timeout_ms=0,
    )
    async def hook_planner_change_notice(self, **kwargs: Any) -> dict[str, Any] | None:
        """planner 注入：在系统开头的 SystemMessageItem 后插入更换提醒条目。"""
        if not self.config.core.change_notice_to_planner:
            return None
        text = self._notice_text()
        if not text:
            return None
        new_items = self._inject_into_system_items(kwargs.get("items"), text)
        if new_items is None:
            return None
        modified = dict(kwargs)
        modified["items"] = new_items
        return {"action": "continue", "modified_kwargs": modified}

    @HookHandler(
        "maisaka.replyer.before_request",
        name="avatar_change_notice_replyer",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
        timeout_ms=0,
    )
    async def hook_replyer_change_notice(self, **kwargs: Any) -> dict[str, Any] | None:
        """replyer 注入：把更换提醒追加到附加提示词。"""
        if not self.config.core.change_notice_to_replyer:
            return None
        text = self._notice_text()
        if not text:
            return None
        modified = dict(kwargs)
        extra = str(kwargs.get("extra_prompt") or "").strip()
        modified["extra_prompt"] = f"{extra}\n{text}" if extra else text
        return {"action": "continue", "modified_kwargs": modified}

    # ==================== 列表 / 移除 ====================

    async def _handle_list(self, stream_id: str, page: int) -> tuple[bool, str, bool]:
        """按序号分组合并转发头像（每组 LIST_PAGE_SIZE 张，单张压缩 ≤500KB）。"""
        registry = self._sync_registry(save=True)
        entries = sorted(registry.get("entries", []), key=lambda e: int(e.get("seq") or 0))
        total = len(entries)
        if total == 0:
            await self.ctx.send.text("头像库是空的，可先用 /msa add 或 /msa bot 添加。", stream_id)
            return True, "list empty", True
        pages = (total + LIST_PAGE_SIZE - 1) // LIST_PAGE_SIZE
        if page < 1:
            page = 1
        if page > pages:
            await self.ctx.send.text(
                f"头像库共 {total} 张，只有 {pages} 组（/msa list {pages} 是最后一组）。", stream_id
            )
            return True, "list page overflow", True
        chunk = entries[(page - 1) * LIST_PAGE_SIZE : page * LIST_PAGE_SIZE]

        nodes: list[dict[str, Any]] = []
        next_hint = (
            "" if page >= pages
            else f"/msa list {page + 1} 查看下一组（序号从 {chunk[-1]['seq'] + 1} 继续）；"
        )
        header = (
            f"头像库共 {total} 张 ｜ 第 {page}/{pages} 组"
            f"（序号 {chunk[0]['seq']}–{chunk[-1]['seq']}）\n"
            "序号按添加时间紧凑排列，增删头像后会自动重排；" + next_hint
            + "/msa remove 序号 可移除对应头像"
        )
        nodes.append(
            {
                "user_id": "0",
                "nickname": "头像库",
                "segments": [{"type": "text", "content": header}],
            }
        )
        missing: list[int] = []
        for entry in chunk:
            path = Path(str(entry.get("path") or ""))
            seq = int(entry.get("seq") or 0)
            caption = f"序号 {seq} ｜ {path.name}"
            thumb = await self._thumb_for(path)
            segments: list[dict[str, str]] = [{"type": "text", "content": caption}]
            if thumb is not None:
                segments.append({"type": "image", "content": base64.b64encode(thumb).decode("ascii")})
            else:
                missing.append(seq)
            nodes.append({"user_id": "0", "nickname": "头像库", "segments": segments})

        sent = False
        try:
            sent = bool(await self.ctx.send.forward(nodes, stream_id))
        except Exception as exc:
            self.ctx.logger.warning("合并转发头像列表失败，回退纯文本：%s", exc)
        if not sent:
            lines = [f"{int(e.get('seq') or 0)}. {Path(str(e.get('path') or '')).name}" for e in chunk]
            await self.ctx.send.text(
                "头像库第 "
                f"{page}/{pages} 组（合并转发不可用，仅列名称）：\n" + "\n".join(lines),
                stream_id,
            )
            return True, "list fallback text", True
        if missing:
            await self.ctx.send.text(
                f"以下序号的缩略图生成失败，未附图：{'、'.join(str(s) for s in missing)}", stream_id
            )
        return True, "list sent", True

    async def _handle_remove(self, stream_id: str, seq: int) -> tuple[bool, str, bool]:
        registry = self._sync_registry(save=True)
        entry = find_entry_by_seq(registry, seq)
        if entry is None:
            await self.ctx.send.text(f"没有序号为 {seq} 的头像（/msa list 查看现有序号）。", stream_id)
            return True, "remove not found", True
        path = Path(str(entry.get("path") or ""))
        name = path.name
        # 目录边界校验：注册表文件在数据目录下，若被手工/外部篡改，可能携带
        # 头像库目录之外的路径。删除前解析真实路径并确认落在头像库目录内，
        # 越界一律拒绝（防借管理员命令删除任意可写路径的文件）。
        try:
            resolved = path.resolve()
            allowed_roots = [self._image_dir().resolve()]
            extra_dir = self._extra_dir()
            if extra_dir is not None:
                allowed_roots.append(extra_dir.resolve())
            inside = any(resolved.is_relative_to(root) for root in allowed_roots)
        except OSError as exc:
            await self.ctx.send.text("移除失败：头像路径无法定位，已拒绝删除", stream_id)
            self.ctx.logger.warning("移除头像 %s 前解析路径失败：%s", path, exc)
            return False, "remove path resolve failed", True
        if not inside:
            await self.ctx.send.text("移除失败：该头像不在头像库目录内，已拒绝删除", stream_id)
            self.ctx.logger.warning("移除头像被拒绝：路径 %s 不在头像库目录内", path)
            return False, "remove path outside library", True
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            await self.ctx.send.text(f"移除失败：无法删除文件「{name}」", stream_id)
            self.ctx.logger.warning("移除头像 %s 失败：%s", path, exc)
            return False, "remove unlink failed", True
        remove_entry_by_seq(registry, seq)
        # 紧凑重排：删除序号 N 后，N 之后的条目前移补位（缓存按图片内容哈希
        # 命名、动态映射到新序号，无需失效）。
        sync_registry(registry, self._image_dir(), self._extra_dir())
        if not save_registry(self._registry_path(), registry):
            self.ctx.logger.warning("写入序号注册表失败，移除结果未持久化（下次读取将回退）")
        text = f"已移除头像「{name}」（原序号 {seq}），后续头像序号已自动前移。"
        await self.ctx.send.text(text, stream_id)
        return True, "removed", True

    # ==================== 缩略图缓存 ====================

    def _thumb_cache_dir(self) -> Path:
        return Path(self.ctx.paths.data_dir) / THUMB_CACHE_DIR_NAME

    def _clear_thumb_cache(self) -> None:
        """每次启动清空缩略图缓存（防缓存遗留）；缓存条目另有 5 小时 TTL。"""
        shutil.rmtree(self._thumb_cache_dir(), ignore_errors=True)

    async def _thumb_for(self, path: Path) -> bytes | None:
        """取列表用缩略图（≤500KB JPEG），带 5 小时 TTL 的磁盘缓存。"""
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            self.ctx.logger.warning("读取头像 %s 失败：%s", path.name, exc)
            return None
        digest = hashlib.md5(data).hexdigest()
        cache_path = self._thumb_cache_dir() / f"{digest}.jpg"
        try:
            if cache_path.is_file() and time.time() - cache_path.stat().st_mtime <= THUMB_TTL_SECONDS:
                return cache_path.read_bytes()
        except OSError:
            pass
        try:
            thumb = await asyncio.to_thread(compress_jpeg, data)
        except Exception as exc:
            self.ctx.logger.warning("生成缩略图失败（%s）：%s", path.name, exc)
            return None
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(thumb)
        except OSError:
            pass
        return thumb

    async def _collect_image_bytes(self, kwargs: dict[str, Any]) -> tuple[bytes | None, str]:
        """解析命令上下文，取出图片字节。返回 (字节, 来源描述)；失败时字节为 None。"""
        message = kwargs.get("message")
        message = message if isinstance(message, dict) else {}
        own_message_id = str(message.get("message_id") or "")

        segment = _find_image_segment(message.get("raw_message"))
        source_desc = "本条消息"
        fetched_remote = False
        if segment is None:
            target_id = _find_reply_target_id(message)
            if not target_id:
                return None, "没有引用图片（请引用一条含图片的消息发送 /msa add，或在本条消息中直接带图）"
            remote = await self._fetch_message_with_binary(target_id)
            fetched_remote = True
            if remote is None:
                return None, f"无法读取被引用的消息（id={target_id}）"
            segment = _find_image_segment(remote.get("raw_message"))
            source_desc = "引用消息"
            if segment is None:
                return None, "引用的消息里没有图片"

        assert segment is not None
        binary = str(segment.get("binary_data_base64") or "").strip()
        url = _segment_image_url(segment)
        if not binary and not url and not fetched_remote and own_message_id:
            # 命令上下文里的消息不含二进制：回读完整消息再取一次。
            own_full = await self._fetch_message_with_binary(own_message_id)
            if own_full is not None:
                segment = _find_image_segment(own_full.get("raw_message")) or segment
                binary = str(segment.get("binary_data_base64") or "").strip()
                url = _segment_image_url(segment)

        if binary:
            try:
                return base64.b64decode(re.sub(r"\s+", "", binary)), source_desc
            except Exception as exc:
                return None, f"图片数据解码失败：{exc}"
        if url:
            try:
                return await self._download_bytes(url), source_desc
            except Exception as exc:
                return None, f"图片下载失败：{exc}"
        return None, "消息中的图片没有可用的二进制数据或链接"

    async def _fetch_message_with_binary(self, message_id: str) -> dict[str, Any] | None:
        """按 ID 读取消息（含二进制数据）。"""
        try:
            msg = await self.ctx.message.get_by_id(message_id, include_binary_data=True)
        except Exception as exc:
            self.ctx.logger.warning("message.get_by_id(%s) 失败：%s", message_id, exc)
            return None
        if isinstance(msg, list):
            msg = msg[0] if msg else None
        return msg if isinstance(msg, dict) and msg else None

    async def _download_bytes(self, url: str) -> bytes:
        """下载图片链接（SSRF 护栏：仅 http/https + 拒绝内网/元数据地址 + 逐跳重定向校验）。

        失败原因只返回可读的中文说明，不回显 HTTP 状态码等远端细节。
        """
        timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT_SECONDS)
        target = await _validate_download_url(url)
        async with aiohttp.ClientSession(
            timeout=timeout,
            headers={"User-Agent": DOWNLOAD_USER_AGENT},
            # 自定义解析器把 SSRF 校验与连接固定在同一组地址上（防 DNS rebinding）。
            connector=aiohttp.TCPConnector(resolver=_GuardedResolver()),
        ) as session:
            for _ in range(MAX_DOWNLOAD_REDIRECTS + 1):
                # allow_redirects=False：每一跳都重新做一次地址校验，避免被重定向到内网。
                async with session.get(target, allow_redirects=False) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        location = str(resp.headers.get("Location") or "").strip()
                        if not location:
                            raise RuntimeError("图片下载失败：重定向缺少目标地址")
                        # Location 可能是相对路径：先按 RFC 3986 拼成绝对地址再校验。
                        try:
                            absolute = str(yarl.URL(target).join(yarl.URL(location)))
                        except (ValueError, TypeError) as exc:
                            raise RuntimeError("图片下载失败：重定向目标不合法") from exc
                        target = await _validate_download_url(absolute)
                        continue
                    if resp.status != 200:
                        raise RuntimeError("图片下载失败：服务器未返回图片内容")
                    # read(n) 可能只返回当前可用的数据，读到空块才表示响应结束。
                    buffer = bytearray()
                    while chunk := await resp.content.read(min(64 * 1024, MAX_DOWNLOAD_BYTES + 1 - len(buffer))):
                        buffer.extend(chunk)
                        if len(buffer) > MAX_DOWNLOAD_BYTES:
                            raise RuntimeError(f"图片超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)}MB 限制")
                    # Content-Type 闸：须为 image/*；缺失或通用类型时按文件魔数兜底。
                    content_type = str(resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    data = bytes(buffer)
                    if not _response_is_image(content_type, data):
                        raise RuntimeError("图片下载失败：响应内容不是图片")
                    return data
            else:
                raise RuntimeError("图片下载失败：重定向次数过多")

    # ==================== 路径与状态 ====================

    def _today_str(self) -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def _image_dir(self) -> Path:
        """头像库目录：插件数据文件夹下的 image 子文件夹。"""
        return Path(self.ctx.paths.data_dir) / IMAGE_DIR_NAME

    def _extra_dir(self) -> Path | None:
        """额外读取路径（绝对路径；正反斜杠均由 pathlib 识别）。"""
        raw = str(self.config.core.extra_dir or "").strip().strip('"').strip()
        if not raw:
            return None
        path = Path(raw)
        if not path.is_absolute():
            self.ctx.logger.warning("额外读取路径不是绝对路径，已忽略：%r", raw)
            return None
        return path

    def _state_path(self) -> Path:
        return Path(self.ctx.paths.data_dir) / STATE_FILE_NAME

    def _registry_path(self) -> Path:
        return Path(self.ctx.paths.data_dir) / REGISTRY_FILE_NAME

    def _sync_registry(self, save: bool = False) -> dict:
        """读取注册表并与头像库目录对账（补登记新文件、清掉已消失的文件）。"""
        registry = load_registry(self._registry_path())
        changed = sync_registry(registry, self._image_dir(), self._extra_dir())
        if changed or save:
            if not save_registry(self._registry_path(), registry):
                self.ctx.logger.warning("写入序号注册表失败，序号变更未持久化（下次读取将回退）")
        return registry

    def _load_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self._state_path().read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            pass
        except Exception as exc:
            self.ctx.logger.warning("读取状态文件失败：%s", exc)
        return {}

    def _save_state(self, state: dict[str, Any]) -> None:
        try:
            path = self._state_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
        except Exception as exc:
            self.ctx.logger.warning("写入状态文件失败：%s", exc)


def create_plugin() -> SetAvatarPlugin:
    """Runner 加载入口。"""
    return SetAvatarPlugin()
