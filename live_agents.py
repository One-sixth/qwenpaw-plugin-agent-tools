# -*- coding: utf-8 -*-
"""运行中 agent 注册表：runtime hook 注册/注销 + 内存态读取入口。

背景：QwenPaw 宿主是「整轮结束才一次性写盘」，运行中的会话文件为空，
导致 communicate.recv / context_read 读不到实时上下文（尤其自言自语）。
本模块让插件在 run 生命周期内持有 agent 实例，读取时优先从 agent.state
（内存态）拿消息——与磁盘 JSON 的 agent.state 同结构，复用 session_reader
的归一化路径，正文/monologue 判定零改动。

- POST_AGENT_BUILD：ctx.agent 就绪后按 session_id 注册
- FINALLY：run 结束注销（ON_ERROR 在 CancelledError 时会被宿主跳过，
  故注销必须放 FINALLY）
- 注销带 agent 实例校验：仅当实例匹配才删，防同 session 跨 run 串线误删

注意：只影响「最新轮/可见区」读取；context_read 的历史轮（负 idx）走
宿主 history DB（fetch_evicted_rows），不经过本注册表。
"""

import asyncio
import logging

logger = logging.getLogger(__name__)

# (agent_id, user_id, session_id, channel) -> 运行中的 agent 实例
# 四元组身份键：session_id 单键会让"读 A 却拿到 B 的内存态"（串线），
# 磁盘回退路径本来就是四元组定位，内存态必须对齐同一口径。
_LIVE: dict = {}
_LOCK = asyncio.Lock()

# session_id 哨兵：get_current_context() 取不到身份时回落 "default"，
# 该值绝不允许进注册表/查内存态（否则成为全局共享槽）。
_IDENTITY_SENTINEL = "default"


def _key(agent_id, user_id, session_id, channel) -> tuple:
    """身份四元组 → 注册表 key（缺项统一空串，保证注册/查询同形）。"""
    return (
        str(agent_id or ""), str(user_id or ""),
        str(session_id or ""), str(channel or ""),
    )


def _usable_session(session_id) -> bool:
    """session_id 是否可用于内存态：非空且非 'default' 哨兵。"""
    sid = str(session_id or "")
    return bool(sid) and sid != _IDENTITY_SENTINEL


async def register(agent_id, user_id, session_id, channel, agent) -> None:
    """注册运行中 agent（POST_AGENT_BUILD）。session 不可用 / 空 agent 忽略。"""
    if not _usable_session(session_id) or agent is None:
        return
    key = _key(agent_id, user_id, session_id, channel)
    async with _LOCK:
        _LIVE[key] = agent


async def unregister(agent_id, user_id, session_id, channel, agent=None) -> None:
    """注销。传 agent 时仅实例匹配才删，防跨 run 误删；不传则删该身份。

    ⚠️ FINALLY hook 在 skip-agent 的 run 里 ctx.agent 为 None（PRE_AGENT_BUILD
    短路未 build），此时**不能调本函数**（会误删同 session 正在运行的注册）——
    该判断在 _LiveAgentFinishHook.run 里做，本函数保持通用语义（复审 MEDIUM-2）。
    """
    if not _usable_session(session_id):
        return
    key = _key(agent_id, user_id, session_id, channel)
    async with _LOCK:
        current = _LIVE.get(key)
        if current is None:
            return
        if agent is not None and current is not agent:
            return
        del _LIVE[key]


async def get_agent(agent_id, user_id, session_id, channel):
    """取运行中 agent；未注册或 session_id 为哨兵返回 None。"""
    if not _usable_session(session_id):
        return None
    key = _key(agent_id, user_id, session_id, channel)
    async with _LOCK:
        return _LIVE.get(key)


async def clear() -> None:
    """清空注册表（插件卸载）。"""
    async with _LOCK:
        _LIVE.clear()


def live_count() -> int:
    """当前注册数（诊断用，无需 await）。"""
    return len(_LIVE)


# ── runtime hooks（两个 phase 各一个 HookBase 子类） ──
try:
    from qwenpaw.runtime.hooks import HookBase, HookResult, Phase
except ImportError:  # 测试环境无宿主：HOOKS 为空，注册表仍可单测
    HookBase = None  # type: ignore[assignment]
    Phase = None  # type: ignore[assignment]

def _ctx_identity(ctx) -> tuple:
    """从 HookContext 取 (agent_id, user_id, session_id, channel)。

    HookContext 显式身份字段只有 session_id / agent_id；user_id / channel
    来自 ctx.request（与宿主 contextvars_hook 同款来源），取不到再读
    contextvar。缺项统一空串，注册/查询两侧经 _key 归一后同形。
    """
    agent_id = str(getattr(ctx, "agent_id", "") or "")
    session_id = str(getattr(ctx, "session_id", "") or "")
    request = getattr(ctx, "request", None)
    user_id = str(getattr(request, "user_id", None) or "") if request is not None else ""
    channel = str(getattr(request, "channel", None) or "") if request is not None else ""
    # 缺项回落必须与读取侧哨兵一致（utils.get_current_context → "default"、
    # current_channel → "console"），否则四元组恒不匹配 → 内存态静默失效
    # （复审 HIGH-8：宿主 AgentRequest 常无 channel 字段）。
    if not user_id:
        try:
            from qwenpaw.app.agent_context import get_current_user_id
            user_id = str(get_current_user_id() or "default")
        except Exception:  # noqa: BLE001
            user_id = "default"
    if not channel:
        try:
            from qwenpaw.app.agent_context import get_current_channel
            channel = str(get_current_channel() or "console")
        except Exception:  # noqa: BLE001
            channel = "console"
    return agent_id, user_id, session_id, channel


if HookBase is not None:

    class _LiveAgentBuildHook(HookBase):
        """POST_AGENT_BUILD：agent 构造完成，按身份四元组注册。"""

        phase = Phase.POST_AGENT_BUILD
        name = "agent_tools_live_agent_build"
        priority = 90  # 靠后，确保 ctx.agent 已就绪

        async def run(self, ctx):
            try:
                ident = _ctx_identity(ctx)
                await register(*ident, ctx.agent)
            except Exception:  # noqa: BLE001  绝不影响 run 生命周期
                # warning 级（非 debug）：注册失败 = 内存态读取静默降级为磁盘，
                # 症状与修复前相同（读不到实时正文），必须可见（复审 MEDIUM-1 同款）
                logger.warning("live agent 注册失败（session=%s），"
                               "该会话运行中将退化为磁盘读",
                               str(getattr(ctx, "session_id", "") or "")[:30],
                               exc_info=True)
            return HookResult()

    class _LiveAgentFinishHook(HookBase):
        """FINALLY：run 结束注销（CancelledError 时唯一可靠钩子）。"""

        phase = Phase.FINALLY
        name = "agent_tools_live_agent_finish"
        priority = 10  # 靠前，尽早释放

        async def run(self, ctx):
            try:
                # skip-agent 的 run（PRE_AGENT_BUILD 短路未 build）ctx.agent 为
                # None，此时不可注销——否则误删同 session 正在运行的注册。
                if getattr(ctx, "agent", None) is None:
                    return HookResult()
                ident = _ctx_identity(ctx)
                await unregister(*ident, ctx.agent)
            except Exception:  # noqa: BLE001
                # warning 级：注销失败 → _LIVE 残留该 agent 实例，
                # 后续同身份读取可能拿到已结束 run 的陈旧内存态，必须可见
                logger.warning("live agent 注销失败（session=%s），"
                               "注册表可能残留陈旧实例",
                               str(getattr(ctx, "session_id", "") or "")[:30],
                               exc_info=True)
            return HookResult()

    HOOKS = (_LiveAgentBuildHook(), _LiveAgentFinishHook())
else:
    HOOKS = ()
