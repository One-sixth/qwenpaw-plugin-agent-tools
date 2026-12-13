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
    await live_agents.register("a", "u", "sub-a", "console", agent)
    assert await live_agents.get_agent("a", "u", "sub-a", "console") is agent
    assert live_agents.live_count() == 1

    # 四元组隔离（串线回归）：session_id 相同但任一身份维度不同 → 查不到
    assert await live_agents.get_agent("a", "other-u", "sub-a", "console") is None
    assert await live_agents.get_agent("a", "u", "sub-a", "other-ch") is None
    assert await live_agents.get_agent("other-a", "u", "sub-a", "console") is None

    await live_agents.unregister("a", "u", "sub-a", "console")
    assert await live_agents.get_agent("a", "u", "sub-a", "console") is None
    assert live_agents.live_count() == 0


@pytest.mark.asyncio
async def test_unregister_agent_match_guard():
    """传 agent 时仅实例匹配才删，防同 session 跨 run 误删。"""
    import live_agents

    await live_agents.clear()
    a1, a2 = object(), object()
    await live_agents.register("a", "u", "sub-a", "console", a1)
    await live_agents.unregister("a", "u", "sub-a", "console", a2)  # 实例不符 → 不删
    assert await live_agents.get_agent("a", "u", "sub-a", "console") is a1
    await live_agents.unregister("a", "u", "sub-a", "console", a1)  # 匹配 → 删
    assert await live_agents.get_agent("a", "u", "sub-a", "console") is None


@pytest.mark.asyncio
async def test_register_empty_and_sentinel_ignored():
    """空 session / 'default' 哨兵 / 空 agent 一律不进注册表（fail-closed）。"""
    import live_agents

    await live_agents.clear()
    await live_agents.register("a", "u", "", "console", object())
    await live_agents.register("a", "u", "sub-a", "console", None)
    await live_agents.register("a", "u", "default", "console", object())
    assert live_agents.live_count() == 0
    assert await live_agents.get_agent("a", "u", "default", "console") is None


@pytest.mark.asyncio
async def test_clear():
    import live_agents

    await live_agents.register("a", "u", "sub-a", "console", object())
    await live_agents.register("a", "u", "sub-b", "console", object())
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
                agent_id = "a"
                session_id = "sub-hook"
                agent = object()
                # 填真实 user/channel：_ctx_identity 的提取逻辑必须被覆盖
                request = types.SimpleNamespace(user_id="u-real", channel="ch-real")

            assert build_hook.phase == "POST_AGENT_BUILD"
            assert finish_hook.phase == "FINALLY"
            await build_hook.run(Ctx())
            key = ("a", "u-real", "sub-hook", "ch-real")
            assert await live_agents.get_agent(*key) is Ctx.agent
            assert await live_agents.get_agent("a", "wrong-u", "sub-hook", "ch-real") is None
            await finish_hook.run(Ctx())
            assert await live_agents.get_agent(*key) is None
        # reload 回真实环境（HOOKS=()），避免污染其他测试
        importlib.reload(live_agents)
        return

    await live_agents.clear()
    build_hook, finish_hook = live_agents.HOOKS

    class Ctx:
        agent_id = "a"
        session_id = "sub-hook"
        agent = object()
        request = types.SimpleNamespace(user_id="u-real", channel="ch-real")

    await build_hook.run(Ctx())
    key = ("a", "u-real", "sub-hook", "ch-real")
    assert await live_agents.get_agent(*key) is Ctx.agent
    assert await live_agents.get_agent("a", "wrong-u", "sub-hook", "ch-real") is None
    await finish_hook.run(Ctx())
    assert await live_agents.get_agent(*key) is None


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

    async def fake_get(agent_id, user_id, sid, channel):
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

    async def fake_get(agent_id, user_id, sid, channel):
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

    async def fake_get(agent_id, user_id, sid, channel):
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

    async def boom(agent_id, user_id, sid, channel):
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

    async def fake_get(agent_id, user_id, sid, channel):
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
    await la.register("a", "u-real", "sub-skip", "ch-real", live_agent)
    finish_hook = la.HOOKS[1]

    class SkipCtx:
        agent_id = "a"
        session_id = "sub-skip"
        agent = None  # skip-agent 的 run 未 build
        request = types.SimpleNamespace(user_id="u-real", channel="ch-real")

    await finish_hook.run(SkipCtx())
    # 未被误删（同身份）；且身份不同的查询本就查不到
    assert await la.get_agent("a", "u-real", "sub-skip", "ch-real") is live_agent
    assert await la.get_agent("a", "other", "sub-skip", "ch-real") is None

@pytest.mark.asyncio
async def test_fetch_identity_mismatch_falls_back_to_disk():
    """串线回归：真实注册表 + 跨身份读取 → 不读 A 的内存态。

    不 patch get_agent（复审 HIGH 假绿修复）：若 _LIVE 退回 session_id
    单键，本用例必 RED——会读到 A 的机密内存态。
    """
    import live_agents
    import session_reader

    await live_agents.clear()
    agent_a = _FakeAgent(_state_dict("A的机密内存态"))
    await live_agents.register("a", "u", "sub-x", "console", agent_a)

    ws = _FakeWorkspace(_state_dict("B的磁盘内容"))
    ws.agent_id = "a"

    with _stub_normalization_deps():
        msgs = await session_reader.fetch_normalized_messages(
            ws, "sub-x", "other-u", "console")   # user 不匹配
    texts = _texts(msgs)
    assert "A的机密内存态" not in texts
    assert "B的磁盘内容" in texts
    assert ws.session.calls == 1
    await live_agents.clear()


@pytest.mark.asyncio
async def test_fetch_default_session_never_hits_memory():
    """'default' 哨兵 session 永不命中内存态（全局共享槽堵死）。

    双重闸门：register 拒绝 + get_agent 拒绝（后者直接注入 _LIVE 验证，
    复审 MEDIUM 假绿修复——单删 get_agent 守卫必 RED）。
    """
    import live_agents
    import session_reader

    await live_agents.clear()
    await live_agents.register("a", "u", "default", "console",
                               _FakeAgent(_state_dict("不该被读到")))
    assert live_agents.live_count() == 0  # 闸门一：register 拒绝

    # 绕过 register 直接塞哨兵键，get_agent 仍须拒绝
    live_agents._LIVE[("a", "u", "default", "console")] = _FakeAgent(
        _state_dict("不该被读到2"))
    assert await live_agents.get_agent("a", "u", "default", "console") is None

    ws = _FakeWorkspace(_state_dict("磁盘兜底"))
    ws.agent_id = "a"
    with _stub_normalization_deps():
        msgs = await session_reader.fetch_normalized_messages(
            ws, "default", "u", "console")
    assert "磁盘兜底" in _texts(msgs)
    assert ws.session.calls == 1
    await live_agents.clear()
def test_ctx_identity_defaults_match_reader_sentinels():
    """复审 HIGH-8：缺项回落必须与读取侧 default/console 同哨兵。

    宿主 AgentRequest 常无 channel 字段；若注册侧回落 "" 而读取侧
    current_channel() 回落 "console"，四元组恒不匹配 → 内存态静默失效。
    """
    import live_agents

    acct = types.ModuleType("qwenpaw.app.agent_context")
    acct.get_current_user_id = lambda: None
    acct.get_current_channel = lambda: None
    qwenpaw = sys.modules.get("qwenpaw") or types.ModuleType("qwenpaw")
    app = sys.modules.get("qwenpaw.app") or types.ModuleType("qwenpaw.app")
    with patch.dict(sys.modules, {
        "qwenpaw": qwenpaw,
        "qwenpaw.app": app,
        "qwenpaw.app.agent_context": acct,
    }):
        class Ctx:
            agent_id = "a"
            session_id = "sub-defaults"
            agent = object()
            request = types.SimpleNamespace()  # 无 user_id / channel

        assert live_agents._ctx_identity(Ctx()) == (
            "a", "default", "sub-defaults", "console")
