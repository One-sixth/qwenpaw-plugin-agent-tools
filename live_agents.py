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

# session_id -> 运行中的 agent 实例（只存运行中；FINALLY 注销）
_LIVE: dict = {}
_LOCK = asyncio.Lock()


async def register(session_id: str, agent) -> None:
    """注册运行中 agent（POST_AGENT_BUILD）。空 session / 空 agent 忽略。"""
    if not session_id or agent is None:
        return
    async with _LOCK:
        _LIVE[session_id] = agent


async def unregister(session_id: str, agent=None) -> None:
    """注销。传 agent 时仅实例匹配才删，防跨 run 误删；不传则删该 session。

    ⚠️ FINALLY hook 在 skip-agent 的 run 里 ctx.agent 为 None（PRE_AGENT_BUILD
    短路未 build），此时**不能调本函数**（会误删同 session 正在运行的注册）——
    该判断在 _LiveAgentFinishHook.run 里做，本函数保持通用语义（复审 MEDIUM-2）。
    """
    if not session_id:
        return
    async with _LOCK:
        current = _LIVE.get(session_id)
        if current is None:
            return
        if agent is not None and current is not agent:
            return
        del _LIVE[session_id]


async def get_agent(session_id: str):
    """取运行中 agent；未注册返回 None。"""
    async with _LOCK:
        return _LIVE.get(session_id)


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

if HookBase is not None:

    class _LiveAgentBuildHook(HookBase):
        """POST_AGENT_BUILD：agent 构造完成，按 session_id 注册。"""

        phase = Phase.POST_AGENT_BUILD
        name = "agent_tools_live_agent_build"
        priority = 90  # 靠后，确保 ctx.agent 已就绪

        async def run(self, ctx):
            try:
                await register(ctx.session_id, ctx.agent)
            except Exception:  # noqa: BLE001  绝不影响 run 生命周期
                logger.debug("live agent 注册失败（session=%s）",
                             getattr(ctx, "session_id", "")[:30],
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
                await unregister(ctx.session_id, ctx.agent)
            except Exception:  # noqa: BLE001
                logger.debug("live agent 注销失败（session=%s）",
                             getattr(ctx, "session_id", "")[:30],
                             exc_info=True)
            return HookResult()

    HOOKS = (_LiveAgentBuildHook(), _LiveAgentFinishHook())
else:
    HOOKS = ()
