# -*- coding: utf-8 -*-
"""会话文件读取：宿主归一化适配 + 轮/块分类 + 正文/monologue 判定。

复用宿主归一化（决策 11）：``session.get_session_state_dict`` →
``AgentState.model_validate`` → ``agentscope_msg_to_message``（chats/api.py
同款路径），一次性解决 tool_use/tool_call 双形态、timestamp 归一、hint 块
排除、data 媒体块映射、scroll 占位过滤。插件只在归一化结果上做轮/块分类。
"""

import logging
from dataclasses import dataclass, field
from typing import List

logger = logging.getLogger(__name__)

# 块 kind（设计 §3.6 块时间线）：
#   user / body（正文，恒可见）/ monologue（自言自语）/ think / tool_call /
#   tool_result / media


@dataclass
class Block:
    """分类后的块（context 时间线最小单元，列表顺序即时间序）。"""

    kind: str
    role: str
    timestamp: str = ""       # 归一化 timestamp 原样（ISO 字符串）
    text: str = ""            # user / body / monologue / think 内容
    tool_name: str = ""       # tool_call / tool_result
    tool_payload: str = ""    # tool_call: arguments 原样；tool_result: output 原样


@dataclass
class Turn:
    """一轮：user 消息开启，到下一条 user 消息前。"""

    blocks: List[Block] = field(default_factory=list)

    @property
    def body_text(self) -> str:
        """最新一轮最终正文（body 块按序拼接）。"""
        return "\n".join(b.text for b in self.blocks if b.kind == "body")


def _role_str(role) -> str:
    """Role 枚举/字符串 → 小写字符串（str, Enum 可直接比较，防御归一）。"""
    value = getattr(role, "value", role)
    return str(value or "").lower()


def _type_str(mtype) -> str:
    """MessageType 枚举 → 字符串。"""
    value = getattr(mtype, "value", mtype)
    return str(value or "").lower()


def _msg_text(message) -> str:
    """提取一条归一化 Message 的全部 text 块内容（按序拼接）。"""
    parts = []
    for content in message.content or []:
        text = getattr(content, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    return "\n".join(parts)


async def fetch_normalized_messages(workspace, session_id: str, user_id: str,
                                    channel: str) -> list:
    """读取会话消息并归一化（chats/api.py:876-930 同款归一化路径）。

    内存态优先（运行中实时上下文）：会话正在 run 时宿主力口磁盘为空，
    改从 live_agents 注册表中取 agent.state（与磁盘 JSON 的 agent.state
    同结构），复用 _from_state_dict 归一化。未命中 / 解析失败 / 空结果
    回退磁盘。返回 List[Message]（qwenpaw.schemas 归一化形态）。
    """
    from agentscope.state import AgentState
    from qwenpaw.app.chats.utils import (
        agentscope_msg_to_message,
        parse_legacy_memory_state,
    )

    # 内存态优先：命中运行中 agent → agent.state 归一化
    # 四元组身份键（与注册侧 HookContext 同口径）：workspace 自带 agent_id，
    # user_id/channel 由调用方传入；get_agent 内部对 session_id="default"
    # 哨兵 fail-closed 返回 None → 自然回退磁盘。
    # 双导入路径：包内相对 / 测试扁平绝对（root 在 sys.path）
    try:
        try:
            from .live_agents import get_agent
        except ImportError:
            from live_agents import get_agent
        agent_id = str(getattr(workspace, "agent_id", "") or "")
        agent = await get_agent(agent_id, user_id, session_id, channel)
    except Exception:  # noqa: BLE001  注册表不可用 → 走磁盘
        agent = None
    if agent is not None:
        try:
            st = getattr(agent, "state", None)
            raw = st.model_dump(mode="json") if st is not None else None
            if isinstance(raw, dict) and raw:
                msgs = _from_state_dict(
                    {"agent": {"state": raw}}, session_id,
                    AgentState, agentscope_msg_to_message,
                    parse_legacy_memory_state,
                )
                if msgs:  # 空结果不算命中，继续走磁盘兜底
                    return msgs
        except Exception:  # noqa: BLE001  内存态损坏 → 回退磁盘
            # warning 级（非 debug）：降级后用户症状与修复前相同（读不到），
            # 若为宿主结构变化导致必须可见，不能静默吞掉（复审 MEDIUM-1）
            logger.warning(
                "内存态归一化失败（session=%s），回退磁盘（运行中读取可能为空）",
                str(session_id or "")[:30], exc_info=True,
            )

    # 回退：磁盘 session 文件
    state = await workspace.session.get_session_state_dict(
        session_id, user_id, channel,
    )
    return _from_state_dict(
        state, session_id,
        AgentState, agentscope_msg_to_message, parse_legacy_memory_state,
    )


def _from_state_dict(state, session_id, AgentState,
                     agentscope_msg_to_message, parse_legacy_memory_state):
    """state dict → 归一化消息列表（chats/api.py:907-930 同款解析）。"""
    if not state:
        return []
    agent_raw = state.get("agent", {})
    memories = []
    state_raw = agent_raw.get("state") if isinstance(agent_raw, dict) else None
    if isinstance(state_raw, dict):
        try:
            agent_state = AgentState.model_validate(state_raw)
            memories = list(agent_state.context)
        except Exception:  # noqa: BLE001
            logger.debug(
                "AgentState 解析失败（session=%s），回退 legacy",
                str(session_id or "")[:30], exc_info=True,
            )
    if not memories:
        memory_raw = agent_raw.get("memory", {}) if isinstance(agent_raw, dict) else {}
        if memory_raw:
            memories, _summary = parse_legacy_memory_state(memory_raw)
    if not memories:
        return []
    return agentscope_msg_to_message(
        memories, truncate_oversized_outputs=True,
    )


def classify_messages(messages) -> List[Turn]:
    """归一化消息 → 轮列表（每轮为时间序块列表，正文/monologue 已判定）。

    轮边界：user 消息开启，到下一条 user 消息前。
    正文判定（设计 §2.3）：轮内最后一条带 text 的 assistant 消息 → 正文
    （其全部 text 段按序拼接）；其余 assistant 消息的 text → monologue。
    """
    turns: List[Turn] = []
    current: Turn = Turn()
    opened = False

    for message in messages or []:
        role = _role_str(message.role)
        mtype = _type_str(message.type)
        timestamp = ""
        metadata = message.metadata or {}
        if isinstance(metadata, dict):
            timestamp = str(metadata.get("timestamp") or "")

        if role == "user" and mtype == "message":
            # user 消息开启新轮
            if opened:
                turns.append(current)
            current = Turn()
            opened = True
            current.blocks.append(Block(
                kind="user", role="user", timestamp=timestamp,
                text=_msg_text(message),
            ))
            continue

        if role not in ("assistant", "tool"):
            continue  # system 等非对话角色跳过

        # assistant 消息：按 Message.type 分类
        if mtype == "message":
            text = _msg_text(message)
            if text:
                # 暂记为 body 候选；轮闭合时最后一条留 body，其余改 monologue
                current.blocks.append(Block(
                    kind="body", role=role, timestamp=timestamp, text=text,
                ))
        elif mtype == "reasoning":
            for content in message.content or []:
                text = getattr(content, "text", None)
                if isinstance(text, str) and text:
                    current.blocks.append(Block(
                        kind="think", role=role, timestamp=timestamp, text=text,
                    ))
        elif mtype == "plugin_call":
            for content in message.content or []:
                data = getattr(content, "data", None)
                if isinstance(data, dict):
                    current.blocks.append(Block(
                        kind="tool_call", role=role, timestamp=timestamp,
                        tool_name=str(data.get("name") or ""),
                        tool_payload=str(data.get("arguments") or ""),
                    ))
        elif mtype == "plugin_call_output":
            for content in message.content or []:
                data = getattr(content, "data", None)
                if isinstance(data, dict):
                    current.blocks.append(Block(
                        kind="tool_result", role=role, timestamp=timestamp,
                        tool_name=str(data.get("name") or ""),
                        tool_payload=str(data.get("output") or ""),
                    ))
        elif mtype in ("image", "audio", "video", "file"):
            current.blocks.append(Block(
                kind="media", role=role, timestamp=timestamp,
                text=f"[{mtype}]",
            ))

    if opened:
        turns.append(current)

    # 正文回填：每轮内最后一条 body 候选留 body，其余降级 monologue
    for turn in turns:
        body_indexes = [
            i for i, b in enumerate(turn.blocks) if b.kind == "body"
        ]
        for i in body_indexes[:-1]:
            turn.blocks[i].kind = "monologue"
    return turns


async def read_latest_turn_body(workspace, record) -> str:
    """最新一轮最终正文（消费者终态 / wait stale 分支共用）。

    record 需带 session_id / user_id / channel（SpawnRecord 或等价对象）。
    无会话/无正文返回空字符串。
    """
    messages = await fetch_normalized_messages(
        workspace, record.session_id, record.user_id, record.channel,
    )
    turns = classify_messages(messages)
    if not turns:
        return ""
    return turns[-1].body_text


async def read_latest_turn_sections(workspace, record):
    """最新一轮的 (正文, 自言自语列表, 块计数)（communicate recv 用）。

    正文 = 轮内最后一条带 text 的 assistant 消息；自言自语 = 该轮更早
    assistant 消息的 text 块（按时间序）。
    块计数 stats = {"think": N, "tool": N, "monologue": N}（最新轮各块数，
    供 recv 状态行显示）。无会话返回 ("", [], 全零 stats)。
    """
    messages = await fetch_normalized_messages(
        workspace, record.session_id, record.user_id, record.channel,
    )
    turns = classify_messages(messages)
    stats = {"think": 0, "tool": 0, "monologue": 0}
    if not turns:
        return "", [], stats
    last = turns[-1]
    body = last.body_text
    monologues = [b.text for b in last.blocks if b.kind == "monologue"]
    stats = {
        "think": sum(1 for b in last.blocks if b.kind == "think"),
        # 只数 tool_call（真实调用次数）；tool_result 是同一调用的返回，
        # 二者真数据恒 1:1，双计会把 42 次调用显示成 84 条。
        "tool": sum(1 for b in last.blocks if b.kind == "tool_call"),
        "monologue": len(monologues),
    }
    return body, monologues, stats
