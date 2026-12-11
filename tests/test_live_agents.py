# -*- coding: utf-8 -*-
"""live_agents 注册表 + 内存态优先读取测试。

覆盖：register/unregister/get/clear、实例匹配防误删、hook 生命周期、
fetch_normalized_messages 内存命中优先 / 未命中回退磁盘 / 空结果回退。

归一化依赖（agentscope / qwenpaw.app.chats.utils）在测试环境不存在，
用 patch.dict(sys.modules) 注入 stub——只满足 _from_state_dict 的调用契约。
"""

import asyncio
import sys
import types
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from helpers import StubContent, StubMsg


# ── 注册表基础 ──


@pytest.mark.asyncio
async def test_register_get_unregister():
    import live_agents

    await live_agents.clear()
    agent = object()
    await live_agents.register("sub-a", agent)
    assert await live_agents.get_agent("sub-a") is agent
    assert live_agents.live_count() == 1

    await live_agents.unregister("sub-a")
    assert await live_agents.get_agent("sub-a") is None
    assert live_agents.live_count() == 0


@pytest.mark.asyncio
async def test_unregister_agent_match_guard():
    """传 agent 时仅实例匹配才删，防同 session 跨 run 误删。"""
    import live_agents

    await live_agents.clear()
    a1, a2 = object(), object()
    await live_agents.register("sub-a", a1)
    await live_agents.unregister("sub-a", a2)  # 实例不符 → 不删
    assert await live_agents.get_agent("sub-a") is a1
    await live_agents.unregister("sub-a", a1)  # 匹配 → 删
    assert await live_agents.get_agent("sub-a") is None


@pytest.mark.asyncio
async def test_register_empty_ignored():
    import live_agents

    await live_agents.clear()
    await live_agents.register("", object())
    await live_agents.register("sub-a", None)
    assert live_agents.live_count() == 0


@pytest.mark.asyncio
async def test_clear():
    import live_agents

    await live_agents.register("sub-a", object())
    await live_agents.register("sub-b", object())
    await live_agents.clear()
    assert live_agents.live_count() == 0


# ── hook 生命周期 ──


@pytest.mark.asyncio
async def test_hooks_register_and_unregister(monkeypatch):
    """两 hook 激活后：build 注册、finish 注销。

    测试环境无 qwenpaw.runtime.hooks → 注入 stub 后 reload 激活 HOOKS，
    避免永久 skip 导致 hook 逻辑零覆盖（复审 MEDIUM-1）。
    """
    import importlib
    import live_agents

    if not live_agents.HOOKS:
        # 注入最小 hook stub 并 reload，让 HOOKS 构造出来
        hooks_mod = types.ModuleType("qwenpaw.runtime.hooks")

        class _Phase:
            POST_AGENT_BUILD = "POST_AGENT_BUILD"
            FINALLY = "FINALLY"

        class _HookBase:
            # 不设实例属性：子类以类属性定义 phase/name/priority（同真实 HookBase）
            pass

        class _HookResult:
            pass

        hooks_mod.HookBase = _HookBase
        hooks_mod.HookResult = _HookResult
        hooks_mod.Phase = _Phase
        # 需要 qwenpaw.runtime 包存在才能 import 子模块
        pkg = sys.modules.setdefault("qwenpaw", types.ModuleType("qwenpaw"))
        rt = sys.modules.setdefault("qwenpaw.runtime",
                                    types.ModuleType("qwenpaw.runtime"))
        rt.hooks = hooks_mod
        with patch.dict(sys.modules, {
            "qwenpaw.runtime.hooks": hooks_mod,
            "qwenpaw.runtime": rt,
            "qwenpaw": pkg,
        }):
            live_agents = importlib.reload(live_agents)
            if not live_agents.HOOKS:
                pytest.skip("hook stub 注入后仍无 HOOKS")
            await live_agents.clear()
            build_hook, finish_hook = live_agents.HOOKS

            class Ctx:
                session_id = "sub-hook"
                agent = object()

            assert build_hook.phase == "POST_AGENT_BUILD"
            assert finish_hook.phase == "FINALLY"
            await build_hook.run(Ctx())
            assert await live_agents.get_agent("sub-hook") is Ctx.agent
            await finish_hook.run(Ctx())
            assert await live_agents.get_agent("sub-hook") is None
        # reload 回真实环境（HOOKS=()），避免污染其他测试
        importlib.reload(live_agents)
        return

    await live_agents.clear()
    build_hook, finish_hook = live_agents.HOOKS

    class Ctx:
        session_id = "sub-hook"
        agent = object()

    await build_hook.run(Ctx())
    assert await live_agents.get_agent("sub-hook") is Ctx.agent
    await finish_hook.run(Ctx())
    assert await live_agents.get_agent("sub-hook") is None


# ── 归一化 stub（代替真实 agentscope / qwenpaw.app.chats.utils） ──


class _FakeAgentState:
    """AgentState.model_validate 的 stub 返回：.context = 原始 msg dict 列表。"""

    def __init__(self, context):
        self.context = context


class _StubAgentStateCls:
    @staticmethod
    def model_validate(state_raw):
        return _FakeAgentState(list(state_raw.get("context") or []))


def _stub_msg_to_message(memories, truncate_oversized_outputs=False):
    """把 msg dict 列表 → StubMsg（满足 session_reader 的读取契约）。"""
    out = []
    for m in memories:
        if isinstance(m, StubMsg):
            out.append(m)
            continue
        role = m.get("role", "")
        blocks = []
        for c in m.get("content") or []:
            if c.get("type") == "text":
                blocks.append(StubContent(text=c.get("text", "")))
        out.append(StubMsg(role, "message", blocks,
                           m.get("metadata", {}).get("timestamp")))
    return out


@contextmanager
def _stub_normalization_deps():
    """patch sys.modules：让 fetch_normalized_messages 内部 import 拿到 stub。"""
    agentscope = types.ModuleType("agentscope")
    state_mod = types.ModuleType("agentscope.state")
    state_mod.AgentState = _StubAgentStateCls
    agentscope.state = state_mod

    qwenpaw = types.ModuleType("qwenpaw")
    app = types.ModuleType("qwenpaw.app")
    chats = types.ModuleType("qwenpaw.app.chats")
    utils = types.ModuleType("qwenpaw.app.chats.utils")
    utils.agentscope_msg_to_message = _stub_msg_to_message
    utils.parse_legacy_memory_state = lambda *a, **k: ([], "")

    mods = {
        "agentscope": agentscope,
        "agentscope.state": state_mod,
        "qwenpaw": qwenpaw,
        "qwenpaw.app": app,
        "qwenpaw.app.chats": chats,
        "qwenpaw.app.chats.utils": utils,
    }
    with patch.dict(sys.modules, mods):
        yield


def _state_dict(*texts):
    """构造与 agent.state.model_dump(mode='json') 同结构的 state dict。"""
    msgs = [{"role": "user", "content": [{"type": "text", "text": "问题X"}],
             "metadata": {}}]
    for t in texts:
        msgs.append({"role": "assistant",
                     "content": [{"type": "text", "text": t}],
                     "metadata": {}})
    return {"session_id": "sub-test", "context": msgs}


class _FakeState:
    def __init__(self, raw):
        self._raw = raw

    def model_dump(self, mode="json"):
        assert mode == "json"
        return self._raw


class _FakeAgent:
    def __init__(self, raw):
        self.state = _FakeState(raw)


class _FakeSession:
    def __init__(self, state_raw):
        # 磁盘 session 文件结构：{"agent": {"state": <state dict>}}
        self.raw = {"agent": {"state": state_raw}} if state_raw else {}
        self.calls = 0

    async def get_session_state_dict(self, session_id, user_id, channel):
        self.calls += 1
        return self.raw


class _FakeWorkspace:
    def __init__(self, raw):
        self.session = _FakeSession(raw)


def _texts(msgs):
    return [c.text for m in msgs for c in (m.content or [])
            if getattr(c, "text", None)]


@pytest.mark.asyncio
async def test_fetch_memory_hit_wins_over_disk(monkeypatch):
    """内存命中 → 返回内存消息，磁盘读不被调用。"""
    import live_agents
    import session_reader

    agent = _FakeAgent(_state_dict("实时回答X"))
    ws = _FakeWorkspace(_state_dict("磁盘旧内容"))

    async def fake_get(sid):
        return agent if sid == "sub-mem" else None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    with _stub_normalization_deps():
        msgs = await session_reader.fetch_normalized_messages(
            ws, "sub-mem", "default", "console")
    texts = _texts(msgs)
    assert "实时回答X" in texts
    assert "磁盘旧内容" not in texts
    assert ws.session.calls == 0  # 磁盘未读


@pytest.mark.asyncio
async def test_fetch_disk_fallback_when_no_agent(monkeypatch):
    """未注册 agent → 回退磁盘。"""
    import live_agents
    import session_reader

    ws = _FakeWorkspace(_state_dict("磁盘内容"))

    async def fake_get(sid):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    with _stub_normalization_deps():
        msgs = await session_reader.fetch_normalized_messages(
            ws, "sub-disk", "default", "console")
    texts = _texts(msgs)
    assert "磁盘内容" in texts
    assert ws.session.calls == 1


@pytest.mark.asyncio
async def test_fetch_memory_empty_falls_back_to_disk(monkeypatch):
    """内存命中但归一化为空 → 回退磁盘（不算命中）。"""
    import live_agents
    import session_reader

    # context=[] → raw 非空 dict（过 L96），但归一化结果为空（触发 L102 的
    # `if msgs:` 假分支回退）；用 {} 会被 L96 短路，测不到 L102（复审 HIGH-1）
    empty_agent = _FakeAgent({"session_id": "x", "context": []})
    ws = _FakeWorkspace(_state_dict("磁盘兜底"))

    async def fake_get(sid):
        return empty_agent

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    with _stub_normalization_deps():
        msgs = await session_reader.fetch_normalized_messages(
            ws, "sub-empty", "default", "console")
    texts = _texts(msgs)
    assert "磁盘兜底" in texts
    assert ws.session.calls == 1


@pytest.mark.asyncio
async def test_fetch_get_agent_error_falls_back_to_disk(monkeypatch):
    """注册表 get_agent 抛异常 → 吞掉并回退磁盘（复审 MEDIUM-2a）。"""
    import live_agents
    import session_reader

    ws = _FakeWorkspace(_state_dict("磁盘兜底2"))

    async def boom(sid):
        raise RuntimeError("registry broken")

    monkeypatch.setattr(live_agents, "get_agent", boom)
    with _stub_normalization_deps():
        msgs = await session_reader.fetch_normalized_messages(
            ws, "sub-err1", "default", "console")
    assert "磁盘兜底2" in _texts(msgs)
    assert ws.session.calls == 1


@pytest.mark.asyncio
async def test_fetch_memory_model_dump_error_falls_back(monkeypatch):
    """内存 agent.state.model_dump 抛异常 → 回退磁盘（复审 MEDIUM-2b）。"""
    import live_agents
    import session_reader

    class _BrokenState:
        def model_dump(self, mode="json"):
            raise RuntimeError("state broken")

    class _BrokenAgent:
        state = _BrokenState()

    ws = _FakeWorkspace(_state_dict("磁盘兜底3"))

    async def fake_get(sid):
        return _BrokenAgent()

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    with _stub_normalization_deps():
        msgs = await session_reader.fetch_normalized_messages(
            ws, "sub-err2", "default", "console")
    assert "磁盘兜底3" in _texts(msgs)
    assert ws.session.calls == 1


@pytest.mark.asyncio
async def test_finish_hook_none_agent_does_not_unregister(monkeypatch):
    """skip-agent 的 FINALLY（ctx.agent=None）不得误删同 session 正在运行的
    注册（复审 MEDIUM-2；防线在 _LiveAgentFinishHook.run）。
    """
    import importlib
    import live_agents

    # 确保 HOOKS 激活（测试环境需注入 stub + reload）
    if not live_agents.HOOKS:
        hooks_mod = types.ModuleType("qwenpaw.runtime.hooks")

        class _Phase:
            POST_AGENT_BUILD = "POST_AGENT_BUILD"
            FINALLY = "FINALLY"

        class _HookBase:
            pass

        hooks_mod.HookBase = _HookBase
        hooks_mod.HookResult = type("HookResult", (), {})
        hooks_mod.Phase = _Phase
        pkg = sys.modules.setdefault("qwenpaw", types.ModuleType("qwenpaw"))
        rt = sys.modules.setdefault("qwenpaw.runtime",
                                    types.ModuleType("qwenpaw.runtime"))
        rt.hooks = hooks_mod
        with patch.dict(sys.modules, {
            "qwenpaw.runtime.hooks": hooks_mod,
            "qwenpaw.runtime": rt, "qwenpaw": pkg,
        }):
            la = importlib.reload(live_agents)
        try:
            await _run_skip_assertion(la)
        finally:
            importlib.reload(live_agents)
        return
    await _run_skip_assertion(live_agents)


async def _run_skip_assertion(la):
    await la.clear()
    live_agent = object()
    await la.register("sub-skip", live_agent)
    finish_hook = la.HOOKS[1]

    class SkipCtx:
        session_id = "sub-skip"
        agent = None  # skip-agent 的 run 未 build

    await finish_hook.run(SkipCtx())
    assert await la.get_agent("sub-skip") is live_agent  # 未被误删

