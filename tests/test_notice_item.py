"""头像更换提醒条目构造的回归测试（v1.0.2）。

背景：`_inject_into_system_items` 此前"复制模板后把所有键置 None"，构造出
``meta=None`` 的条目。宿主 1.3.x 对 Hook 返回的 items 做逐条强 schema 校验，
任一条目 ``meta`` 非字典都会让**整份修改**被静默丢弃——连带拖垮同一 Hook 链上
其他插件（mai-love 屏幕旁白/好感度、filter-assistant、better-post-processing、
自主规划日程）的全部注入（2026-09-30 线上事故）。

本测试锁定：快照投影下构造的条目必须带结构完整的 meta（字典、item_id 唯一、
timestamp 合法）与 parts 文本段；旧 role/content 投影行为不变。

测试自备 maibot_sdk stub（宿主 SDK 不随插件分发），不实例化插件、不触网。
"""

import sys
import uuid
from types import ModuleType
from typing import Any

import pytest


# ---------------------------------------------------------------------------
# maibot_sdk stub（仅覆盖 plugin.py / config.py 的 import 面即可导入）
# ---------------------------------------------------------------------------


def _install_sdk_stub() -> None:
    sdk = ModuleType("maibot_sdk")

    def _passthrough_decorator(*args: Any, **kwargs: Any):
        def _wrap(obj: Any) -> Any:
            return obj

        return _wrap

    sdk.Command = _passthrough_decorator
    sdk.Tool = _passthrough_decorator
    sdk.HookHandler = _passthrough_decorator

    class _MaiBotPlugin:  # noqa: D401 —— 仅为基类占位
        pass

    sdk.MaiBotPlugin = _MaiBotPlugin

    import pydantic

    sdk.Field = pydantic.Field
    sdk.PluginConfigBase = pydantic.BaseModel

    types_mod = ModuleType("maibot_sdk.types")
    types_mod.CONFIG_RELOAD_SCOPE_SELF = "self"

    class _FakeEnum:
        """任意属性访问都返回成员占位，凑够 plugin.py 的 import 面。"""

        def __init__(self, name: str) -> None:
            self._name = name

        def __getattr__(self, attr: str) -> Any:
            if attr.startswith("__"):
                raise AttributeError(attr)
            return _FakeMember(f"{self._name}.{attr}")

    class _FakeMember:
        def __init__(self, name: str) -> None:
            self.name = name

        def __repr__(self) -> str:  # pragma: no cover
            return f"<stub {name}>"

        def __eq__(self, other: Any) -> bool:
            return isinstance(other, _FakeMember) and self.name == other.name

        def __hash__(self) -> int:
            return hash(self.name)

    for name in ("ErrorPolicy", "HookMode", "HookOrder"):
        setattr(types_mod, name, _FakeEnum(name))

    sdk.types = types_mod
    sys.modules.setdefault("maibot_sdk", sdk)
    sys.modules.setdefault("maibot_sdk.types", types_mod)


_install_sdk_stub()

# 让 `from .config import ...` / `from .avatar_store import ...` 可解析：
# 插件目录没有 __init__.py（宿主用自己的加载器），这里手动注册成命名空间包。
import importlib  # noqa: E402
import pathlib  # noqa: E402

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
pkg = ModuleType("cateye_mai_set_avatar")
pkg.__path__ = [str(PLUGIN_DIR)]  # type: ignore[attr-defined]
sys.modules["cateye_mai_set_avatar"] = pkg

plugin_mod = importlib.import_module("cateye_mai_set_avatar.plugin")
SetAvatarPlugin = plugin_mod.SetAvatarPlugin


def _build_items_snapshot() -> list[dict[str, Any]]:
    """构造一个最小可用的宿主快照投影载荷（含 system 与 user 条目）。"""
    return [
        {
            "item_type": "SystemMessageItem",
            "meta": {
                "item_id": "sys-0001",
                "logical_turn_id": "turn-1",
                "timestamp": "2026-09-30T23:00:00+08:00",
            },
            "parts": [{"type": "text", "text": "你是阿米娅。"}],
        },
        {
            "item_type": "UserMessageItem",
            "meta": {
                "item_id": "usr-0001",
                "logical_turn_id": "turn-1",
                "timestamp": "2026-09-30T23:00:05+08:00",
            },
            "parts": [
                {"type": "text", "text": '<message msg_id="1" time="23:00:05" user="测试">\n你好'}
            ],
        },
    ]


def _inject(items: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    result = SetAvatarPlugin._inject_into_system_items(None, items, text)
    assert result is not None
    return result


# ---------------------------------------------------------------------------
# 快照投影：构造的条目必须通过宿主强校验（meta 为字典、item_id 唯一、parts 完整）
# ---------------------------------------------------------------------------


def test_snapshot_notice_has_dict_meta_and_parts() -> None:
    items = _build_items_snapshot()
    new_items = _inject(items, "你在2026-09-30 21:18:00更换了一次头像")

    assert len(new_items) == len(items) + 1
    notice = new_items[1]  # 插在第一条 system 之后
    assert notice["item_type"] == "SystemMessageItem"

    meta = notice["meta"]
    assert isinstance(meta, dict), "meta 必须是字典，否则宿主会丢弃整份 items 修改"
    assert isinstance(meta.get("item_id"), str) and meta["item_id"]
    assert meta.get("logical_turn_id") == "turn-1"  # 继承 system 条目的回合
    assert isinstance(meta.get("timestamp"), str) and meta["timestamp"]

    assert isinstance(notice.get("parts"), list)
    assert notice["parts"] == [
        {"type": "text", "text": "你在2026-09-30 21:18:00更换了一次头像"}
    ]


def test_snapshot_notice_does_not_mutate_original_items() -> None:
    items = _build_items_snapshot()
    before = uuid.UUID(int=0)
    _ = before  # 保持导入整洁
    original_sys_meta = items[0]["meta"]

    new_items = _inject(items, "提醒文本")

    # 原列表与原条目不被修改（浅拷贝语义）
    assert len(items) == 2
    assert items[0]["meta"] is original_sys_meta
    assert new_items[0] is items[0]
    assert new_items[2] is items[1]


def test_snapshot_notice_item_id_unique_across_calls() -> None:
    items = _build_items_snapshot()
    first = _inject(items, "第一次") [1]["meta"]["item_id"]
    second = _inject(items, "第二次") [1]["meta"]["item_id"]
    assert first != second


def test_snapshot_notice_meta_never_none_even_without_template_meta() -> None:
    """模板条目 meta 缺失时，新条目仍必须带字典 meta（兜底不继承任何键）。"""
    items = _build_items_snapshot()
    items[0].pop("meta")

    new_items = _inject(items, "提醒")
    notice = new_items[1]

    assert isinstance(notice["meta"], dict)
    assert notice["meta"]["item_id"]
    assert notice["meta"]["timestamp"]
    assert isinstance(notice["parts"], list) and notice["parts"]


# ---------------------------------------------------------------------------
# 旧 role/content 投影：行为保持不变
# ---------------------------------------------------------------------------


def test_role_content_projection_unchanged() -> None:
    """旧 role/content 投影（无 type/item_type 键 → 找不到模板）：保持原行为——前插最小条目。"""
    items = [
        {"role": "system", "content": "你是阿米娅。"},
        {"role": "user", "content": "你好"},
    ]
    new_items = _inject(items, "提醒文本")

    assert new_items[0] == {"type": "system", "content": "提醒文本"}
    assert new_items[1] is items[0]
    assert new_items[2] is items[1]


def test_no_system_template_inserts_at_front() -> None:
    items = [{"role": "user", "content": "你好"}]
    new_items = _inject(items, "提醒文本")
    assert new_items[0] == {"type": "system", "content": "提醒文本"}


def test_invalid_items_returns_none() -> None:
    _none_self = object()
    assert SetAvatarPlugin._inject_into_system_items(_none_self, None, "x") is None
    assert SetAvatarPlugin._inject_into_system_items(_none_self, [], "x") is None
    assert SetAvatarPlugin._inject_into_system_items(_none_self, "not-a-list", "x") is None
