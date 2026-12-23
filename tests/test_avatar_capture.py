"""Offline coverage for streamed downloads and alternate avatar sources."""

import asyncio
import importlib
import io
from pathlib import Path
import socket
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

from aiohttp import StreamReader, TCPConnector
from PIL import Image
import pytest


package = ModuleType("avatar_capture_fixture")
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[package.__name__] = package
avatar = importlib.import_module(f"{package.__name__}.plugin")


class AsyncScope:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_):
        return None


@pytest.fixture
def jpeg():
    with io.BytesIO() as buffer:
        Image.linear_gradient("L").resize((96, 96)).save(buffer, format="JPEG")
        return buffer.getvalue()


def mock_download(monkeypatch):
    protocol = SimpleNamespace(connected=True, _reading_paused=False, pause_reading=Mock(), resume_reading=Mock())
    reader = StreamReader(protocol, limit=65536)
    read = asyncio.Event()

    async def observe_read(size):
        part = await reader.read(size)
        read.set()
        return part

    response = SimpleNamespace(
        status=200, headers={"Content-Type": "application/octet-stream"},
        content=SimpleNamespace(read=observe_read),
    )
    session = SimpleNamespace(get=lambda *_args, **_kwargs: AsyncScope(response))
    monkeypatch.setattr(avatar, "_validate_download_url", AsyncMock(return_value="https://example.org/avatar.jpg"))
    monkeypatch.setattr(avatar.aiohttp, "ClientSession", lambda **_kwargs: AsyncScope(session))
    monkeypatch.setattr(avatar.aiohttp, "TCPConnector", lambda **_kwargs: None)
    return reader, read


@pytest.mark.asyncio
async def test_guarded_resolver_returns_connector_records_for_allowed_addresses(monkeypatch):
    def address(ip):
        return socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443)

    lookup = AsyncMock(return_value=[address("8.8.8.8"), address("127.0.0.1")])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    async with TCPConnector(resolver=avatar._GuardedResolver(), use_dns_cache=False) as connector:
        records = await connector._resolve_host("avatar.example", 443)
        assert records == [{
            "hostname": "avatar.example", "host": "8.8.8.8", "port": 443, "family": socket.AF_INET,
            "proto": socket.IPPROTO_TCP, "flags": socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
        }]
        lookup.return_value = [address("127.0.0.1")]
        with pytest.raises(OSError, match="no safe address"):
            await connector._resolve_host("avatar.example", 443)


@pytest.mark.asyncio
async def test_validate_download_distinguishes_dns_failure_from_local_address(monkeypatch):
    lookup = Mock(side_effect=socket.gaierror("测试域名无解析记录"))
    monkeypatch.setattr(avatar.socket, "getaddrinfo", lookup)
    with pytest.raises(RuntimeError, match=r"域名解析失败：avatar\.example"):
        await avatar._validate_download_url("https://avatar.example/image")

    lookup.side_effect = None
    lookup.return_value = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 0))]
    with pytest.raises(RuntimeError, match="本机或内网地址"):
        await avatar._validate_download_url("https://avatar.example/image")


@pytest.mark.asyncio
async def test_download_waits_for_remaining_chunks(monkeypatch, jpeg):
    reader, read = mock_download(monkeypatch)
    cut = len(jpeg) // 2
    reader.feed_data(jpeg[:cut])
    task = asyncio.create_task(avatar.SetAvatarPlugin._download_bytes(None, "https://example.org/avatar.jpg"))
    await asyncio.wait_for(read.wait(), timeout=1)
    reader.feed_data(jpeg[cut:])
    reader.feed_eof()
    assert await task == jpeg


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [0, 1])
async def test_download_checks_full_body_against_size_limit(monkeypatch, jpeg, extra):
    reader, _ = mock_download(monkeypatch)
    monkeypatch.setattr(avatar, "MAX_DOWNLOAD_BYTES", len(jpeg))
    reader.feed_data(jpeg + b"x" * extra)
    reader.feed_eof()
    fetch = avatar.SetAvatarPlugin._download_bytes(None, "https://example.org/avatar.jpg")
    if extra:
        with pytest.raises(RuntimeError, match="图片超过"):
            await fetch
    else:
        assert await fetch == jpeg


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["truncated", "download_error", "none"])
async def test_capture_tries_backup_only_if_first_source_fails(tmp_path, jpeg, failure):
    result = {
        "truncated": jpeg[:-64],
        "download_error": RuntimeError("下载失败"),
        "none": jpeg,
    }[failure]
    if failure == "truncated":
        with pytest.raises(OSError, match="truncated"):
            with Image.open(io.BytesIO(result)) as image:
                image.load()
    fetch = AsyncMock(side_effect=[result, jpeg])
    folder = tmp_path / "image"
    plugin = SimpleNamespace(
        _download_bytes=fetch, _get_bot_qq=AsyncMock(return_value="123456"),
        _image_dir=lambda: folder, _sync_registry=Mock(return_value={}),
        ctx=SimpleNamespace(logger=Mock()),
    )
    ok, _ = await avatar.SetAvatarPlugin._capture_bot_avatar(plugin, "回归测试")
    assert ok
    expected = 1 if failure == "none" else 2
    assert [urlsplit(args.args[0]).hostname for args in fetch.await_args_list] == [
        "q1.qlogo.cn", "q2.qlogo.cn",
    ][:expected]
    stored, = folder.iterdir()
    assert stored.read_bytes() == jpeg


@pytest.mark.asyncio
async def test_capture_reports_both_mirror_failures(tmp_path):
    folder = tmp_path / "image"
    plugin = SimpleNamespace(
        _download_bytes=AsyncMock(side_effect=[RuntimeError("连接失败"), RuntimeError("域名解析失败")]),
        _get_bot_qq=AsyncMock(return_value="123456"), _image_dir=lambda: folder,
        ctx=SimpleNamespace(logger=Mock()),
    )
    ok, detail = await avatar.SetAvatarPlugin._capture_bot_avatar(plugin, "回归测试")
    assert not ok
    assert detail.splitlines() == ["q1.qlogo.cn 下载失败：连接失败", "q2.qlogo.cn 下载失败：域名解析失败"]
    assert not folder.exists()

@pytest.mark.asyncio
async def test_download_can_cancel_waiting_for_eof(monkeypatch, jpeg):
    reader, read = mock_download(monkeypatch)
    reader.feed_data(jpeg[:10])
    task = asyncio.create_task(avatar.SetAvatarPlugin._download_bytes(None, "https://example.org/avatar.jpg"))
    await asyncio.wait_for(read.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_capture_empty_primary_tries_backup(tmp_path, jpeg):
    fetch = AsyncMock(side_effect=[b"", jpeg])
    plugin = SimpleNamespace(
        _download_bytes=fetch, _get_bot_qq=AsyncMock(return_value="123456"),
        _image_dir=lambda: tmp_path / "image", _sync_registry=Mock(return_value={}),
        ctx=SimpleNamespace(logger=Mock()),
    )
    ok, _ = await avatar.SetAvatarPlugin._capture_bot_avatar(plugin, "回归测试")
    assert ok
    assert fetch.await_count == 2


@pytest.mark.asyncio
async def test_capture_cancellation_does_not_fallback(tmp_path):
    fetch = AsyncMock(side_effect=asyncio.CancelledError)
    plugin = SimpleNamespace(_download_bytes=fetch, _get_bot_qq=AsyncMock(return_value="123456"),
                             _image_dir=lambda: tmp_path/"image", ctx=SimpleNamespace(logger=Mock()))
    with pytest.raises(asyncio.CancelledError):
        await avatar.SetAvatarPlugin._capture_bot_avatar(plugin, "回归测试")
    assert fetch.await_count == 1

@pytest.mark.asyncio
@pytest.mark.parametrize("sub", ["list", "bot", "remove"])
@pytest.mark.parametrize("arg", ["²", "9"*5000, "0", "-1"])
async def test_msa_invalid_index_fails_without_dispatch(sub, arg):
    fake = SimpleNamespace(_is_admin=AsyncMock(return_value=True),
                           _handle_list=AsyncMock(), _handle_remove=AsyncMock(),
                           _capture_bot_avatar=AsyncMock(), ctx=SimpleNamespace(send=SimpleNamespace(text=AsyncMock())))
    ok, _, consumed = await avatar.SetAvatarPlugin.cmd_msa(fake, stream_id="fixture", matched_groups={"sub":sub,"arg":arg})
    assert ok and consumed
    fake.ctx.send.text.assert_awaited_once()
    fake._handle_list.assert_not_awaited()
    fake._handle_remove.assert_not_awaited()
    fake._capture_bot_avatar.assert_not_awaited()


@pytest.mark.asyncio
async def test_msa_nonadmin_cannot_dispatch():
    fake = SimpleNamespace(_is_admin=AsyncMock(return_value=False), _handle_remove=AsyncMock(),
                           ctx=SimpleNamespace(send=SimpleNamespace(text=AsyncMock())))
    ok, _, consumed = await avatar.SetAvatarPlugin.cmd_msa(fake, stream_id="fixture", matched_groups={"sub":"remove","arg":"1"})
    assert not ok and consumed
    fake._handle_remove.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_plugin_rejects_stale_tool():
    fake = SimpleNamespace(config=SimpleNamespace(plugin=SimpleNamespace(enabled=False), tool=SimpleNamespace(allow_bot=True)),
                           _change_avatar_randomly=AsyncMock())
    fake._tool_unavailable_reason=lambda: avatar.SetAvatarPlugin._tool_unavailable_reason(fake)
    result=await avatar.SetAvatarPlugin.tool_change_avatar(fake)
    assert not result["success"]
    fake._change_avatar_randomly.assert_not_awaited()


def test_store_dedup_and_persist(tmp_path, jpeg):
    from avatar_capture_fixture import avatar_store as store
    folder=tmp_path/"image"; registry_path=tmp_path/"registry.json"
    path, digest, status=store.add_image_bytes(jpeg, folder, None)
    assert status=="created"
    assert store.add_image_bytes(jpeg, folder, None)[2]=="duplicate"
    registry=store.load_registry(registry_path)
    assert store.sync_registry(registry, folder, folder)
    assert len(registry["entries"])==1
    assert store.save_registry(registry_path, registry)
    restored=store.load_registry(registry_path)
    assert store.find_entry_by_seq(restored, 1)["path"]==str(path)
    with Image.open(io.BytesIO(store.load_square_png(path,"居中裁切"))) as im:
        assert im.width==im.height
    assert len(store.compress_jpeg(jpeg)) <= store.THUMB_MAX_BYTES

@pytest.mark.asyncio
async def test_avatar_api_rejects_failure_and_uses_inline_bytes(jpeg):
    fake = SimpleNamespace(_resolve_set_avatar_api=AsyncMock(return_value="avatar.test"),
                           _set_avatar_api_name="avatar.test",
                           ctx=SimpleNamespace(api=SimpleNamespace(call=AsyncMock(return_value={"success":False,"error":"fixture failure"}))))
    with pytest.raises(RuntimeError, match="fixture failure"):
        await avatar.SetAvatarPlugin._set_avatar_bytes(fake, jpeg)
    assert fake._set_avatar_api_name == ""
    assert fake.ctx.api.call.await_args.kwargs["params"]["file"].startswith("base64://")
    fake.ctx.api.call.return_value={"success":True}
    await avatar.SetAvatarPlugin._set_avatar_bytes(fake, jpeg)


@pytest.mark.asyncio
async def test_concurrent_tool_invocation_does_not_exceed_daily_limit():
    import copy
    state={}
    fake=SimpleNamespace(config=SimpleNamespace(plugin=SimpleNamespace(enabled=True),
                         tool=SimpleNamespace(allow_bot=True,daily_limit=1,cooldown_hours=0)),
                         _state_lock=asyncio.Lock(),_today_str=lambda:"fixture",_load_state=lambda:copy.deepcopy(state),
                         _save_state=lambda s:state.update(s),_change_avatar_randomly=AsyncMock(return_value=(True,"fixture")),
                         _refresh_tool_visibility=AsyncMock())
    fake._tool_unavailable_reason=lambda:avatar.SetAvatarPlugin._tool_unavailable_reason(fake)
    first, second=await asyncio.gather(avatar.SetAvatarPlugin.tool_change_avatar(fake),avatar.SetAvatarPlugin.tool_change_avatar(fake))
    assert sum([first["success"],second["success"]])==1
    assert state["tool"]["count"]==1
    fake._change_avatar_randomly.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_result_keeps_notice_from_latest_state():
    import copy
    state={"daily":{"date":"fixture","planned_ts":1,"result":None}}
    async def change(**kwargs):
        state[avatar.NOTICE_LAST_TS_KEY]=12345
        return True,"fixture"
    fake=SimpleNamespace(config=SimpleNamespace(plugin=SimpleNamespace(enabled=True),
                         daily=SimpleNamespace(enabled=True,skip_probability=0)),
                         _state_lock=asyncio.Lock(),_load_state=lambda:copy.deepcopy(state),
                         _save_state=lambda s:state.update(s),_ensure_daily_plan=Mock(),
                         _change_avatar_randomly=AsyncMock(side_effect=change),_daily_attempts=0,
                         ctx=SimpleNamespace(logger=Mock()))
    await avatar.SetAvatarPlugin._tick(fake)
    assert state[avatar.NOTICE_LAST_TS_KEY]==12345
    assert state["daily"]["result"]=="changed"
    await avatar.SetAvatarPlugin._tick(fake)
    fake._change_avatar_randomly.assert_awaited_once()
