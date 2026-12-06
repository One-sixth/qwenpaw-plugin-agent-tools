# -*- coding: utf-8 -*-
"""通知气泡事件驱动刷新（原样套用 process-tools v0.8.0）回归用例。

覆盖气泡三行格式 / chat_id 反查成功用父会话真 UUID / 反查失败写 unknown
不降级 session_id / 唤醒 prompt 全文不进气泡（只取摘要行）/ sticky=True。
前端 index.js 的 T1/T2 双检查与单次闸为纯 JS，见插件内注释与 process-tools
同款测试；此处只测后端气泡文本契约。
"""

import asyncio
import sys
import types

from helpers import MockPushStore


REAL_UUID = "d1f37ada-d32b-45a0-9d04-a9dcfbdc63f8"
TEXT = (
    "[Agent会话通知]\nagent_id=child\nchat_id=child-chat\n"
    "状态：completed\n—— 结果正文 ——\n这是很长的正文第一行\n正文第二行"
)


def _install_fake_modules(monkeypatch, matches, push_append, *, boom=False):
    """注入最小 qwenpaw 模块树（resolver + push_store），不依赖真实安装。

    用 monkeypatch.setitem 而非直接写 sys.modules——后者会污染全局，
    全套回归时假 qwenpaw 会顶掉真模块（test_sdk_host 等需要真 qwenpaw）。
    """
    utils = types.ModuleType("qwenpaw.config.utils")
    utils.load_config = lambda: object()
    resolver = types.ModuleType("qwenpaw.app.chats.resolver")

    async def fake_find(cfg, sid, aid):
        if boom:
            raise RuntimeError("resolver down")
        return matches

    resolver.find_chat_matches = fake_find
    cps = types.ModuleType("qwenpaw.app.console_push_store")
    cps.append = push_append
    for name, mod in (
        ("qwenpaw", types.ModuleType("qwenpaw")),
        ("qwenpaw.config", types.ModuleType("qwenpaw.config")),
        ("qwenpaw.config.utils", utils),
        ("qwenpaw.app", types.ModuleType("qwenpaw.app")),
        ("qwenpaw.app.chats", types.ModuleType("qwenpaw.app.chats")),
        ("qwenpaw.app.chats.resolver", resolver),
        ("qwenpaw.app.console_push_store", cps),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


def _push(monkeypatch, matches, *, boom=False, text=TEXT):
    """跑一次 _push_bubble，返回 (append 记录列表, 返回值)。"""
    from notifier import AgentToolsNotifier

    store = MockPushStore()
    _install_fake_modules(monkeypatch, matches, store.append, boom=boom)
    result = asyncio.run(AgentToolsNotifier._push_bubble(
        "parent-agent", "wake-session-123", text,
    ))
    return store.appended, result


def test_bubble_three_line_format(monkeypatch):
    """气泡三行：固定前缀 / 摘要行 / chat_id 尾行；sticky=True。"""
    appended, _ = _push(monkeypatch, [types.SimpleNamespace(
        chat=types.SimpleNamespace(id=REAL_UUID),
    )])
    assert len(appended) == 1
    session_id, text, sticky = appended[0]
    assert session_id == "wake-session-123"
    assert sticky is True, "气泡 sticky=True（更持久）"
    lines = text.split("\n")
    assert lines[0] == "[Agent会话通知]", "首行固定前缀，与 process-tools 区分"
    assert lines[1] == "agent_id=child", "摘要行跳过前缀取有信息量的行，不重复前缀"
    assert lines[2] == f"chat_id={REAL_UUID}", "尾行真 chat UUID"


def test_bubble_chat_id_uses_resolved_parent_uuid(monkeypatch):
    """反查成功时尾行是父会话真 UUID，不是子会话 chat_id（防误刷关键）。"""
    appended, _ = _push(monkeypatch, [types.SimpleNamespace(
        chat=types.SimpleNamespace(id=REAL_UUID),
    )])
    text = appended[0][1]
    assert f"chat_id={REAL_UUID}" in text
    assert "chat_id=child-chat" not in text, "子会话 chat_id 不得进气泡尾行"


def test_bubble_fallback_unknown_on_empty_matches(monkeypatch):
    """反查无匹配 → 写 unknown，绝不降级 session_id。"""
    appended, _ = _push(monkeypatch, [])
    text = appended[0][1]
    assert text.split("\n")[-1] == "chat_id=unknown"
    assert "wake-session-123" not in text, "降级的 session_id 不得进气泡"


def test_bubble_fallback_unknown_on_resolver_exception(monkeypatch):
    """resolver 抛异常 → 写 unknown，气泡仍投出（不阻断）。"""
    appended, result = _push(monkeypatch, [], boom=True)
    assert result == "气泡✅", "反查异常不阻断气泡投递"
    assert appended[0][1].split("\n")[-1] == "chat_id=unknown"


def test_bubble_body_not_leaked(monkeypatch):
    """唤醒 prompt 全文（正文/结果）不进气泡——气泡只有三行。"""
    appended, _ = _push(monkeypatch, [types.SimpleNamespace(
        chat=types.SimpleNamespace(id=REAL_UUID),
    )])
    text = appended[0][1]
    assert len(text.split("\n")) == 3, "气泡严格三行"
    assert "很长的正文第一行" not in text, "正文不进气泡"
    assert "状态：completed" not in text, "结果/状态细节不进气泡"
    assert text.split("\n")[1] == "agent_id=child", "摘要只取 agent_id 行，不塞全文"


def test_bubble_aggregate_summary_is_first_agent(monkeypatch):
    """手动拼接的多条 text（无聚合头）场景：摘要取第一条 agent_id 行。

    真实 notice 聚合路径由 _join_notice_text 加 `×N` 头，气泡摘要会取
    聚合头（见 test_multi_chat_id.py::test_deliver_uses_aggregation_header_e2e）。
    此例覆盖的是「text 直接流入 _push_bubble 且无聚合头」的兜底形态。
    """
    from manager import NoticeRecord
    from notifier import build_notice_text

    r1 = NoticeRecord(
        target_chat_id="sub-A", target_agent_id="child-A",
        target_session_id="sa", wake_agent_id="parent", wake_user_id="u",
        wake_session_id="wake-s", wake_channel="console",
    )
    r2 = NoticeRecord(
        target_chat_id="sub-B", target_agent_id="child-B",
        target_session_id="sb", wake_agent_id="parent", wake_user_id="u",
        wake_session_id="wake-s", wake_channel="console",
    )
    agg_text = "\n\n".join([
        build_notice_text(r1, "completed", "正文A"),
        build_notice_text(r2, "failed", ""),
    ])
    appended, _ = _push(monkeypatch, [types.SimpleNamespace(
        chat=types.SimpleNamespace(id=REAL_UUID),
    )], text=agg_text)
    text = appended[0][1]
    assert len(text.split("\n")) == 3, "聚合气泡仍严格三行"
    assert text.split("\n")[1] == "agent_id=child-A", "聚合摘要取第一条的 agent_id 行"
    assert "child-B" not in text, "后续通知的 agent 不进摘要"
    assert "正文A" not in text, "正文不进气泡"
