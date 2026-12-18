# -*- coding: utf-8 -*-
"""live_agents 注册表 + 内存态优先读取测试。

覆盖：register/unregister/get/clear、实例匹配防误删、hook 生命周期、
fetch_normalized_messages 内存命中优先 / 未命中回退磁盘 / 空结果回退。

归一化依赖（agentscope / qwenpaw.app.chats.utils）在测试环境不存在，
用 patch.dict(sys.modules) 注入 stub——只满足 _from_state_dict 的调用契约。
"""

import asyncio
import logging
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
    def __init__(self, raw, transcript_store=None):
        self.session = _FakeSession(raw)
        self.transcript_store = transcript_store  # None=无 transcript（走 json）
        self.agent_id = "default"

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


# ── transcript db 回退专项（2.3+ 权威历史，新会话不落 json） ──


class _FakeTranscriptPage:
    def __init__(self, messages, next_before=None, has_more=False):
        self.messages = messages          # 页内时间正序（宿主真实契约）
        self.next_before = next_before
        self.has_more = has_more


class _FakeCursor:
    """模拟宿主 TranscriptCursor（frozen dataclass，按值 ==）。"""

    def __init__(self, n):
        self.n = n

    def __eq__(self, other):
        return isinstance(other, _FakeCursor) and self.n == other.n

    def __hash__(self):
        return hash(self.n)


class _FakeTranscriptStore:
    """catalog.get_page 的 fake：按 before 游标逐页返回预置页。"""

    def __init__(self, pages):
        self.pages = pages          # list[_FakeTranscriptPage]，index 0=最新页
        self.calls = []             # 记录 kwargs 验证翻页/预算参数

    def get_page(self, *, session_id, user_id, channel, before=None,
                 limit=20, **kw):
        self.calls.append({"before": before, "limit": limit, **kw})
        if before is None:
            return self.pages[0] if self.pages else None
        idx = before.n if isinstance(before, _FakeCursor) else 0
        return self.pages[idx] if idx < len(self.pages) else None


def _tr_msg(text, role="assistant", mtype="message"):
    return StubMsg(role, mtype, [StubContent(text=text)],
                   timestamp="2026-12-19T10:00:00")


@pytest.mark.asyncio
async def test_fetch_transcript_hit_beats_json(monkeypatch):
    """内存未命中 → transcript 命中 → 返回 transcript 消息，磁盘不读。"""
    import live_agents
    import session_reader

    page = _FakeTranscriptPage([_tr_msg("transcript正文")])
    store = _FakeTranscriptStore([page])
    ws = _FakeWorkspace(_state_dict("json旧内容"), transcript_store=store)

    async def fake_get(*a, **k):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    msgs = await session_reader.fetch_normalized_messages(
        ws, "sub-tr", "default", "console")
    assert "transcript正文" in _texts(msgs)
    assert "json旧内容" not in _texts(msgs)
    assert ws.session.calls == 0  # 磁盘未读
    assert len(store.calls) == 1
    assert store.calls[0]["limit"] == session_reader._TRANSCRIPT_PAGE_LIMIT
    # M3：必须传满预算，否则超 40 blocks 会切 fragment
    import sys
    assert store.calls[0]["max_bytes"] == sys.maxsize
    assert store.calls[0]["max_content_blocks"] == sys.maxsize


@pytest.mark.asyncio
async def test_fetch_transcript_paging_prepend_keeps_page_order(monkeypatch):
    """真实契约：页内正序 + 更早页 prepend；页内顺序不得被倒转（复审 M1）。"""
    import live_agents
    import session_reader

    # 最新页（index 0）页内正序 ["新a","新b"]；更早页（index 1）正序 ["旧"]
    p0 = _FakeTranscriptPage(
        [_tr_msg("新a"), _tr_msg("新b")],
        next_before=_FakeCursor(1), has_more=True)
    p1 = _FakeTranscriptPage([_tr_msg("旧")], next_before=None,
                             has_more=False)
    store = _FakeTranscriptStore([p0, p1])
    ws = _FakeWorkspace(None, transcript_store=store)

    async def fake_get(*a, **k):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    msgs = await session_reader.fetch_normalized_messages(
        ws, "sub-page", "default", "console")
    # prepend：更早页在前 → ["旧"] + ["新a","新b"]；页内保持正序
    assert _texts(msgs) == ["旧", "新a", "新b"]
    assert [c["before"] for c in store.calls] == [None, _FakeCursor(1)]


@pytest.mark.asyncio
async def test_fetch_transcript_body_is_last_in_turn(monkeypatch):
    """正文判定：最新一轮最后一条 assistant text 必须是 body（M1 回归）。"""
    import live_agents
    import session_reader

    # 单页、页内正序：user 提问 + 两条 assistant（前=自言自语，后=最终正文）
    page = _FakeTranscriptPage([
        _tr_msg("用户问题", role="user", mtype="message"),
        _tr_msg("中间自言自语"),
        _tr_msg("最终答案"),
    ])
    store = _FakeTranscriptStore([page])
    ws = _FakeWorkspace(None, transcript_store=store)

    async def fake_get(*a, **k):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    msgs = await session_reader.fetch_normalized_messages(
        ws, "sub-body", "default", "console")
    turns = session_reader.classify_messages(msgs)
    assert len(turns) == 1
    assert turns[0].body_text == "最终答案"       # 不是中间自言自语
    mono = [b.text for b in turns[0].blocks if b.kind == "monologue"]
    assert "中间自言自语" in mono


@pytest.mark.asyncio
async def test_fetch_transcript_empty_falls_back_to_json(monkeypatch):
    """transcript 返回空（会话未登记）→ 降级 session json。"""
    import live_agents
    import session_reader

    store = _FakeTranscriptStore([_FakeTranscriptPage([])])
    ws = _FakeWorkspace(_state_dict("json兜底"), transcript_store=store)

    async def fake_get(*a, **k):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    with _stub_normalization_deps():
        msgs = await session_reader.fetch_normalized_messages(
            ws, "sub-empty-tr", "default", "console")
    assert "json兜底" in _texts(msgs)
    assert ws.session.calls == 1


@pytest.mark.asyncio
async def test_fetch_transcript_error_falls_back_to_json(monkeypatch):
    """transcript.get_page 抛异常 → 吞掉降级 json（不静默失败）。"""
    import live_agents
    import session_reader

    class _BoomStore:
        def get_page(self, **kw):
            raise RuntimeError("transcript db locked")

    ws = _FakeWorkspace(_state_dict("json兜底2"), transcript_store=_BoomStore())

    async def fake_get(*a, **k):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    with _stub_normalization_deps():
        msgs = await session_reader.fetch_normalized_messages(
            ws, "sub-err-tr", "default", "console")
    assert "json兜底2" in _texts(msgs)
    assert ws.session.calls == 1


@pytest.mark.asyncio
async def test_fetch_transcript_cursor_stall_no_infinite_loop(monkeypatch):
    """游标不推进（next_before==before）→ 停，防死循环。"""
    import live_agents
    import session_reader

    class _StallStore:
        def __init__(self):
            self.calls = 0

        def get_page(self, *, before=None, limit=20, **kw):
            self.calls += 1
            stall = _FakeCursor(5)
            if before is None:
                return _FakeTranscriptPage(
                    [_tr_msg("X")], next_before=stall, has_more=True)
            # before 仍是同一个 5 → 应触发停止
            return _FakeTranscriptPage(
                [_tr_msg("Y")], next_before=stall, has_more=True)

    store = _StallStore()
    ws = _FakeWorkspace(None, transcript_store=store)

    async def fake_get(*a, **k):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    msgs = await session_reader.fetch_normalized_messages(
        ws, "sub-stall", "default", "console")
    assert store.calls == 2  # 两页即停，未死循环
    assert "X" in _texts(msgs) and "Y" in _texts(msgs)


# ── A1/A2 防御测试（复审第三轮建议修，2026-12-19） ──


def test_classify_messages_warns_unknown_type(caplog):
    """A1：未覆盖的 MessageType 不留静默——warning 留痕、内容不臆造。"""
    import session_reader

    # 宿主 10 种 MessageType 中 classify_messages 未覆盖的（function_call 系等）
    unknown = StubMsg("assistant", "function_call",
                      [StubContent(text="应被留痕")],
                      timestamp="2026-12-19T10:00:00")
    with caplog.at_level(logging.WARNING, logger="session_reader"):
        turns = session_reader.classify_messages([unknown])
    assert any("跳过未覆盖的消息类型" in r.getMessage() for r in caplog.records)
    # 不臆造映射：该消息不进时间线（turns 为空或被跳过）
    assert all(b.kind != "tool_call" for t in turns for b in t.blocks)


@pytest.mark.asyncio
async def test_transcript_cap_warning_guarded(caplog, monkeypatch):
    """A2：200 页 cap 跑满必须 warning 留痕（静音则此测试 RED）。"""
    import live_agents
    import session_reader

    class _EndlessStore:
        """永远 has_more=True、游标递增——迫使跑满 200 页上限。"""

        def __init__(self):
            self.calls = 0

        def get_page(self, *, before=None, limit=20, **kw):
            self.calls += 1
            n = 0 if before is None else before.n + 1
            return _FakeTranscriptPage(
                [_tr_msg(f"page{n}")], next_before=_FakeCursor(n),
                has_more=True,
            )

    store = _EndlessStore()
    ws = _FakeWorkspace(None, transcript_store=store)

    async def fake_get(*a, **k):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    with caplog.at_level(logging.WARNING, logger="session_reader"):
        msgs = await session_reader.fetch_normalized_messages(
            ws, "sub-cap", "default", "console")
    assert store.calls == session_reader._TRANSCRIPT_PAGE_CAP
    assert any("页上限" in r.getMessage() and "不完整" in r.getMessage()
               for r in caplog.records)


@pytest.mark.asyncio
async def test_transcript_no_cursor_warning_guarded(caplog, monkeypatch):
    """A2：has_more=True 却无 next_before 必须 warning（截断留痕）。"""
    import live_agents
    import session_reader

    # has_more=True 但 next_before=None → 触发 S1 的无游标 warning
    store = _FakeTranscriptStore([
        _FakeTranscriptPage([_tr_msg("X")], next_before=None, has_more=True),
    ])
    ws = _FakeWorkspace(None, transcript_store=store)

    async def fake_get(*a, **k):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    with caplog.at_level(logging.WARNING, logger="session_reader"):
        await session_reader.fetch_normalized_messages(
            ws, "sub-nocursor", "default", "console")
    assert any("has_more=True 但无 next_before" in r.getMessage()
               for r in caplog.records)


@pytest.mark.asyncio
async def test_transcript_cursor_stall_warning_guarded(caplog, monkeypatch):
    """A2：游标停滞必须 warning（防死循环分支留痕）。"""
    import live_agents
    import session_reader

    class _StallStore:
        def __init__(self):
            self.calls = 0

        def get_page(self, *, before=None, limit=20, **kw):
            self.calls += 1
            stall = _FakeCursor(5)
            if before is None:
                return _FakeTranscriptPage(
                    [_tr_msg("X")], next_before=stall, has_more=True)
            return _FakeTranscriptPage(
                [_tr_msg("Y")], next_before=stall, has_more=True)

    ws = _FakeWorkspace(None, transcript_store=_StallStore())

    async def fake_get(*a, **k):
        return None

    monkeypatch.setattr(live_agents, "get_agent", fake_get)
    with caplog.at_level(logging.WARNING, logger="session_reader"):
        await session_reader.fetch_normalized_messages(
            ws, "sub-stall-warn", "default", "console")
    assert any("游标停滞" in r.getMessage() for r in caplog.records)
