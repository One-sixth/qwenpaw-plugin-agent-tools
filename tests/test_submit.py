# -*- coding: utf-8 -*-
"""submit 层测试：注册字段派生 / SSE 错误信号 / 消费者终态状态机。"""

import asyncio

import pytest

import session_reader
from helpers import MockTracker, MockWorkspace

from manager import SpawnRecord, TurnRecord, get_manager
from submit import (
    SubmitResult,
    consume_and_track,
    derive_registration_fields,
    extract_error_signal,
)


def test_derive_registration_fields_spawn():
    rc = {"_spawn_subagent": True, "parent_session_id": "p-1",
          "root_session_id": "r-1"}
    fields = derive_registration_fields(rc)
    assert fields == {"source": "subagent", "parent_session_id": "p-1",
                      "root_session_id": "r-1"}


def test_derive_registration_fields_none_or_plain():
    assert derive_registration_fields(None) == {}
    assert derive_registration_fields({"other": 1}) == {}
    # 空字符串 parent/root → None（宿主端点同款）
    fields = derive_registration_fields({"_spawn_subagent": True})
    assert fields["parent_session_id"] is None
    assert fields["root_session_id"] is None


def test_extract_error_signal():
    assert extract_error_signal('data: {"type": "rate_limited", "error": "x"}') == (
        "rate_limited: x"
    )
    assert extract_error_signal('data: {"error": "boom"}') == "error: boom"
    assert extract_error_signal('data: {"type": "message"}') == ""
    assert extract_error_signal("event: x") == ""
    assert extract_error_signal("data: [DONE]") == ""
    assert extract_error_signal("data: not-json") == ""


def _make_record(chat_id="chat-c", session_id="sub-c0000001"):
    mgr = get_manager()
    turn = TurnRecord()
    record = SpawnRecord(
        agent_id="child", session_id=session_id, user_id="u",
        channel="console", chat_id=chat_id, turns=[turn],
    )
    mgr.register_spawn(record)
    mgr.register_active("child", session_id, chat_id, parent=None, turn=turn)
    return record, turn


def test_consume_completed():
    async def body():
        tracker = MockTracker()
        tracker.consumed = ['data: {"type": "message"}']
        tracker.next_queue = None
        workspace = MockWorkspace(agent_id="child", task_tracker=tracker)
        record, turn = _make_record()

        async def fake_fetch(w, sid, uid, ch):
            return [
                __import__("helpers").StubMsg(
                    "user", "message",
                    [__import__("helpers").StubContent(text="问")],
                ),
                __import__("helpers").StubMsg(
                    "assistant", "message",
                    [__import__("helpers").StubContent(text="答案")],
                ),
            ]

        orig = session_reader.fetch_normalized_messages
        session_reader.fetch_normalized_messages = fake_fetch
        try:
            result = SubmitResult("chat-c", True, asyncio.Queue(), {
                "producer_cancelled": False, "producer_error": None,
            })
            # 队列预填事件 + sentinel
            result.queue.put_nowait('data: {"type": "message"}')
            result.queue.put_nowait(None)
            await consume_and_track(workspace, record, turn, result)
        finally:
            session_reader.fetch_normalized_messages = orig

        assert turn.status == "completed", turn.status
        assert turn.result_text == "答案"
        assert turn.finished_at is not None
        # 活跃表已移除
        assert not get_manager().is_active("child", "sub-c0000001")

    asyncio.run(body())


def test_consume_producer_cancelled():
    async def body():
        tracker = MockTracker()
        workspace = MockWorkspace(agent_id="child", task_tracker=tracker)
        record, turn = _make_record("chat-x", "sub-x0000001")
        result = SubmitResult("chat-x", True, asyncio.Queue(), {
            "producer_cancelled": True, "producer_error": None,
        })
        result.queue.put_nowait(None)
        await consume_and_track(workspace, record, turn, result)
        assert turn.status == "cancelled"
        assert not get_manager().is_active("child", "sub-x0000001")

    asyncio.run(body())


def test_consume_error_signal_failed():
    async def body():
        tracker = MockTracker()
        workspace = MockWorkspace(agent_id="child", task_tracker=tracker)
        record, turn = _make_record("chat-f", "sub-f0000001")
        result = SubmitResult("chat-f", True, asyncio.Queue(), {
            "producer_cancelled": False, "producer_error": None,
        })
        result.queue.put_nowait('data: {"type": "rate_limited", "error": "额度"}')
        result.queue.put_nowait(None)
        await consume_and_track(workspace, record, turn, result)
        assert turn.status == "failed"
        assert "rate_limited" in turn.error

    asyncio.run(body())


def test_consume_producer_error_failed():
    async def body():
        tracker = MockTracker()
        workspace = MockWorkspace(agent_id="child", task_tracker=tracker)
        record, turn = _make_record("chat-e", "sub-e0000001")
        result = SubmitResult("chat-e", True, asyncio.Queue(), {
            "producer_cancelled": False, "producer_error": RuntimeError("boom"),
        })
        result.queue.put_nowait(None)
        await consume_and_track(workspace, record, turn, result)
        assert turn.status == "failed"
        assert "boom" in turn.error

    asyncio.run(body())


# ── Windows 文件占用竞态重试（PermissionError 治标） ──


def test_is_file_contention():
    import ctypes

    from submit import _is_file_contention

    # 用户报错的两参数形态（无 winerror）→ errno 13 兜底
    assert _is_file_contention(PermissionError(13, "拒绝访问。")) is True
    # 真实 Windows 句柄占用/共享冲突 → winerror 5/32/33
    assert _is_file_contention(ctypes.WinError(5)) is True
    assert _is_file_contention(ctypes.WinError(32)) is True
    assert _is_file_contention(ctypes.WinError(33)) is True
    # 只读介质/ACL 永久拒绝：errno 13 但 winerror 不在占用集合 → 不重试
    perm = PermissionError(13, "Read-only file system")
    perm.winerror = 1
    assert _is_file_contention(perm) is False
    # 非 PermissionError / 其他 errno → 不重试
    assert _is_file_contention(PermissionError(1, "not permitted")) is False
    assert _is_file_contention(RuntimeError("boom")) is False


def test_permission_retry_succeeds_on_second_attempt(monkeypatch):
    """首次 PermissionError → 退避 → 第二次成功；只重试一次。"""
    import submit as submit_mod

    monkeypatch.setattr(submit_mod, "PERMISSION_RETRY_DELAYS", (0.0, 0.0))
    calls = []

    class Flaky:
        async def get_or_create_chat(self, *args, **kwargs):
            calls.append((args, kwargs))
            if len(calls) == 1:
                raise PermissionError(13, "拒绝访问。")
            return "chat-ok"

    async def body():
        return await submit_mod._get_or_create_chat_with_retry(
            Flaky(), "sid", "u", "console",
        )

    assert asyncio.run(body()) == "chat-ok"
    assert len(calls) == 2


def test_permission_retry_exhausted_reraises(monkeypatch):
    """持续 PermissionError → 共 3 次尝试后原样抛出。"""
    import submit as submit_mod

    monkeypatch.setattr(submit_mod, "PERMISSION_RETRY_DELAYS", (0.0, 0.0))
    calls = []

    class AlwaysDenied:
        async def get_or_create_chat(self, *args, **kwargs):
            calls.append(1)
            raise PermissionError(13, "拒绝访问。")

    async def body():
        return await submit_mod._get_or_create_chat_with_retry(
            AlwaysDenied(), "sid", "u", "console",
        )

    with pytest.raises(PermissionError):
        asyncio.run(body())
    assert len(calls) == 3


def test_permission_retry_ignores_non_contention_errors(monkeypatch):
    """非占用类 PermissionError 不重试（堵住「去掉 _is_file_contention 门」突变）。"""
    import submit as submit_mod

    monkeypatch.setattr(submit_mod, "PERMISSION_RETRY_DELAYS", (0.0, 0.0))
    calls = []

    class NoPermission:
        async def get_or_create_chat(self, *args, **kwargs):
            calls.append(1)
            raise PermissionError(1, "not permitted")

    async def body():
        return await submit_mod._get_or_create_chat_with_retry(
            NoPermission(), "sid", "u", "console",
        )

    with pytest.raises(PermissionError, match="not permitted"):
        asyncio.run(body())
    assert len(calls) == 1

    # 非 PermissionError 同样不重试
    class Boom:
        async def get_or_create_chat(self, *args, **kwargs):
            raise RuntimeError("boom")

    async def body2():
        return await submit_mod._get_or_create_chat_with_retry(
            Boom(), "sid", "u", "console",
        )

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(body2())


def test_submit_turn_wires_retry_into_chat_creation(monkeypatch):
    """端到端接线：_submit_turn 内建 chat 遇一次性 PermissionError 仍成功。"""
    import submit as submit_mod
    from helpers import MockChatManager

    monkeypatch.setattr(submit_mod, "PERMISSION_RETRY_DELAYS", (0.0, 0.0))
    calls = []

    class FlakyChatManager(MockChatManager):
        async def get_or_create_chat(self, session_id, user_id, channel,
                                     name="New Chat", **reg):
            calls.append(session_id)
            if len(calls) == 1:
                raise PermissionError(13, "拒绝访问。")
            return await super().get_or_create_chat(
                session_id, user_id, channel, name=name, **reg,
            )

    workspace = MockWorkspace(chat_manager=FlakyChatManager())

    async def body():
        return await submit_mod._submit_turn(
            workspace, "sub-retry01", "u", "console", "task",
        )

    result = asyncio.run(body())
    assert result.is_new_run is True
    assert len(calls) == 2


def test_permission_retry_uses_configured_backoff(monkeypatch):
    """退避真被调用、参数等于配置值；默认常量锁定（堵 M11/M12 逃逸）。"""
    import submit as submit_mod

    sleeps = []

    async def spy(delay):
        sleeps.append(delay)

    monkeypatch.setattr(submit_mod.asyncio, "sleep", spy)
    calls = []

    class AlwaysDenied:
        async def get_or_create_chat(self, *args, **kwargs):
            calls.append(1)
            raise PermissionError(13, "拒绝访问。")

    async def body():
        return await submit_mod._get_or_create_chat_with_retry(
            AlwaysDenied(), "sid", "u", "console",
        )

    with pytest.raises(PermissionError, match="拒绝访问"):
        asyncio.run(body())

    assert sleeps == list(submit_mod.PERMISSION_RETRY_DELAYS)
    assert submit_mod.PERMISSION_RETRY_DELAYS == (0.05, 0.10)
    assert len(calls) == 3
