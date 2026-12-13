# -*- coding: utf-8 -*-
"""Agent Tools 插件入口（SDK 形态，qwenpaw 2.3.0+）。

以 ToolSpec 注册 8 个 agent/子会话管理工具到 QwenPaw：
spawn / communicate / wait / notice / list_agent / list_session /
context_read / context_export。

- schema 来源：_TOOL_SCHEMAS 固化常量（schemas.py，**唯一正式 schema
  来源**，LLM 可见）——docstring / Args 注解只是代码注释，不参与 schema
  生成、不要求同步（作者拍板：不做双向锚定）；改 schema 只改 schemas.py，
  改完跑 show_tool_schema.py 刷新快照。
- handler 适配：SDK 以 (context, arguments dict) 调用——_wrap 解包回原签名
  kwargs，8 个工具函数本体零改动；ToolContext 注入 request-local
  contextvar（get_current_context 优先读，内部 API 回落）。
- 卸载清理：context.resources.defer（Registration 逆序执行），替代旧
  register_shutdown_hook（SDK HookPhase 无生命周期相位，设计 §7 语义不变：
  取消 flusher / 消费者 / notice 监视协程，防热重载孤儿）。
"""

import asyncio
import inspect
import logging

from qwenpaw.plugins import PluginContext
from qwenpaw.plugins.tools import ToolSpec

from .manager import get_manager
from .notifier import get_notifier
from .schemas import _TOOL_SCHEMAS
from .utils import _CALL_CTX
from .tools.spawn import agent_tools_spawn
from .tools.communicate import agent_tools_communicate
from .tools.wait import agent_tools_wait
from .tools.notice import agent_tools_notice
from .tools.list_agent import agent_tools_list_agent
from .tools.list_session import agent_tools_list_session
from .tools.context_read import agent_tools_context_read
from .tools.context_export import agent_tools_context_export

logger = logging.getLogger(__name__)


def _wrap(handler):
    """SDK handler 适配：arguments dict → 原签名 kwargs 解包。

    参数宽容归一（_to_bool/_to_float/str strip）由各 handler 内部完成，
    与旧路径行为一致；额外键由 schema additionalProperties=False 在
    jsonschema 校验层拦截。sync/async handler 均兼容（list_agent/
    list_session 为同步 def）。
    ToolContext 注入 _CALL_CTX（utils.get_current_context 优先读，
    agent_id/session_id 走 SDK 公共面），调用完 reset——工具函数本体
    零改动。
    """

    async def invoke(context, arguments):
        token = _CALL_CTX.set(context)
        try:
            result = handler(**dict(arguments))
            if inspect.isawaitable(result):
                result = await result
            return result
        finally:
            _CALL_CTX.reset(token)

    return invoke


# (name, handler, icon, tool_type, target_param)
_TOOLS = [
    ("agent_tools_spawn", agent_tools_spawn, "🚀", "internal", ""),
    ("agent_tools_communicate", agent_tools_communicate, "💬", "internal",
     "chat_id"),
    ("agent_tools_wait", agent_tools_wait, "⏳", "internal", ""),
    ("agent_tools_notice", agent_tools_notice, "🔔", "internal", ""),
    ("agent_tools_list_agent", agent_tools_list_agent, "🧭", "internal", ""),
    ("agent_tools_list_session", agent_tools_list_session, "📋", "internal",
     ""),
    ("agent_tools_context_read", agent_tools_context_read, "📖", "internal",
     ""),
    ("agent_tools_context_export", agent_tools_context_export, "📤",
     "internal", ""),
]


class AgentToolsPlugin:
    """Agent Tools 插件主类（SDK Plugin Protocol）。"""

    def register(self, context: PluginContext) -> None:
        logger.info("注册 Agent Tools 插件（8 个工具，SDK 形态）...")

        for name, handler, icon, tool_type, target_param in _TOOLS:
            spec = _TOOL_SCHEMAS[name]
            context.register_tool(ToolSpec(
                name=name,
                description=spec["description"],
                input_schema=spec["input_schema"],
                handler=_wrap(handler),
                enabled=True,
                tool_type=tool_type,
                target_param=target_param,
                icon=icon,
            ))

        # runtime hook 必须在 register 阶段注册（v0.2.9 hotfix）：
        # register_runtime_hook 会 schedule 一个 startup hook（projector.project），
        # 而 startup hooks 在加载事务里 fire。若放到 _activate（晚于加载事务），
        # intent 创建时 startup 已 fire 过 → 永不投影到 workspace（热装实测踩坑）。
        # 这不是 resources 操作，不受"资源必须在 on_activate"契约约束。
        self._register_live_agent_hooks(context)

        # ── 激活回调：资源创建必须在 on_activate（SDK 生命周期契约，
        #    register 仅声明——register 里碰 resources 会 ResourceError） ──
        context.on_activate(self._activate)

        logger.info("✓ Agent Tools 插件注册完成（8 个工具）")

    def _activate(self, context: PluginContext) -> None:
        """激活：单例预热 + 资源注入 + notice 恢复 + 卸载清理登记。"""
        manager = get_manager()
        notifier = get_notifier()
        manager.resources = context.resources  # flusher/轮询器托管（B3/v6）
        context.resources.defer(
            self._shutdown_tasks, "agent_tools_shutdown",
        )

        # notice 注册关系恢复（v6 §3.7）：吞异常不外抛，失败留待 hook 重试
        try:
            from .persistence import restore_notices_from_chats
            restored, failures = restore_notices_from_chats(manager)
            if restored:
                logger.info("notice 恢复：回填 %d 条注册关系", restored)
            if failures:
                self._register_restore_hook(context, failures)
            # 轮询器无条件挂（幂等懒启动）：即使 restored==0，也不影响
            # 后续 hook 重试恢复/新注册——防「死簿记」静默无通知（复审 MEDIUM）
            notifier.ensure_polling()
        except Exception:  # noqa: BLE001  绝不外抛（宿主 on_activate 回滚）
            logger.warning("notice 恢复入口异常（不影响插件激活）",
                           exc_info=True)

        # 运行中 agent 注册表 hook 已在 register 阶段注册（见 register）

    def _register_live_agent_hooks(self, context) -> None:
        """注册 runtime hook：POST_AGENT_BUILD 注册 agent、FINALLY 注销。

        API 在 PluginApi（context._api 私有面，同 _register_restore_hook）；
        register_runtime_hook 把 hook 下发到每个 workspace 的 HookRegistry。
        失败语义分两段：同步 API 不可用（本 try 能捕获）→ 仅日志、功能
        退化为纯磁盘读；真正投影（startup hook 阶段 apply）失败由宿主
        _projection_failed 抛 ProjectionError → 激活事务回滚（非本处能吞，
        终审核实 api.py:_projection_failed）。
        """
        api = getattr(context, "_api", None)
        if api is None:
            logger.warning("live agent hook 未注册：context._api 不可用")
            return
        try:
            from .live_agents import HOOKS
            if not HOOKS:
                logger.warning("live agent hook 未注册：宿主无 runtime hook API")
                return
            for hook in HOOKS:
                api.register_runtime_hook(hook)
            logger.info("live agent hook 已注册（%d 个）", len(HOOKS))
        except Exception:  # noqa: BLE001  宿主版本差异 → 静默降级
            logger.warning("live agent hook 注册失败（退化为磁盘读）",
                           exc_info=True)

    def _register_restore_hook(self, context, failures) -> None:
        """workspace-created 回调：冷启动 chats.json 未就绪时重试恢复。

        API 在 PluginApi（context._api 私有面）——PluginContext 只暴露
        _api（sdk.py:81）；reload_safe=True 使 hook 在全量集合里，
        冷启动已有 workspace 走 _fire_workspace_created_hooks 覆盖。
        """
        api = getattr(context, "_api", None)
        if api is None:
            return
        try:
            async def _retry(workspace_info=None, **kwargs):
                try:
                    from .persistence import restore_notices_from_chats
                    restored, _ = restore_notices_from_chats()
                    if restored:
                        # hook 恢复成功也必须挂轮询器（复审 MEDIUM：否则
                        # 冷启动恢复的注册关系成「死簿记」永不通知）
                        get_notifier().ensure_polling()
                except Exception:  # noqa: BLE001
                    logger.warning("notice 恢复 hook 重试异常", exc_info=True)

            api.register_workspace_created_hook(
                "agent_tools_notice_restore", _retry, reload_safe=True,
            )
        except Exception:  # noqa: BLE001  API 缺失/签名不符 → 静默降级
            logger.warning("notice 恢复 hook 注册失败（不影响插件激活）",
                           exc_info=True)

    async def _shutdown_tasks(self) -> None:
        """插件卸载：取消未托管任务并 await 收尾，再 reset_manager。

        v6：flusher/共享轮询器已走 spawn_managed（ResourceScope 自动取消，
        不在手动清单内，见 §3.6）；本方法只清 background_tasks 与 queue
        flusher 的未托管残留，cancel 后 await gather 防下个 await 前访问
        已清空的 record。
        """
        cancelled = 0
        to_wait = []

        manager = get_manager()
        for queue in list(manager.session_queues.values()):
            task = queue.flusher_task
            if task is not None and not task.done():
                task.cancel()
                to_wait.append(task)
                cancelled += 1
            queue.cancel_flag = True

        # 消费者 / 遗留协程（登记表统一取消）
        for task in list(manager.background_tasks):
            if not task.done():
                task.cancel()
                to_wait.append(task)
                cancelled += 1

        if to_wait:
            await asyncio.gather(*to_wait, return_exceptions=True)

        if cancelled:
            logger.info("Agent Tools 卸载：已取消 %d 个后台任务", cancelled)
        # 清空运行中 agent 注册表（否则热重载后残留陈旧实例）
        try:
            from .live_agents import clear
            await clear()
        except Exception:  # noqa: BLE001
            logger.debug("live agent 注册表清空失败", exc_info=True)
        manager.reset_manager()


plugin = AgentToolsPlugin()
