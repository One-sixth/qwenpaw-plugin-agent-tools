# -*- coding: utf-8 -*-
"""agent_tools_notice — 注册子会话完成通知（设计 §3.4 / v6）。

每轮启停都触发、同一轮只发一条（turn_id 幂等），统一报 completed；
idle/终态会话也允许注册，挂共享轮询器等下一次运行结束才通知。
通知只在会话空闲时投递，忙时暂存（process-tools 行为契约同款）。
"""

import logging

try:
    from ..manager import (
        NoticeRecord,
        get_manager,
    )
    from ..notifier import get_notifier
    from ..submit import get_workspace
    from ..utils import (
        current_channel,
        get_current_context,
        locate_chat,
        make_error,
        make_success,
    )
    from .common import check_chat_id, chunk_text, normalize_chat_id_list
except ImportError:  # 兼容 pytest 直接以项目根导入
    from manager import (
        NoticeRecord,
        get_manager,
    )
    from notifier import get_notifier
    from submit import get_workspace
    from utils import (
        current_channel,
        get_current_context,
        locate_chat,
        make_error,
        make_success,
    )
    from tools.common import check_chat_id, chunk_text, normalize_chat_id_list

logger = logging.getLogger(__name__)


async def _notice_one(chat_id, cancel: bool | str | int = False):
    """注册子会话完成通知（每轮启停都触发、同一轮只一条，统一报 completed）。通知在你停手（回合空闲）时投递，连续调工具期间暂存、停手补发。

    Args:
        chat_id: 子会话 id（完整 UUID，也支持其第一段 8 位 hex 短 id）。
        cancel: True=取消注册并撤回待发通知。
    """
    do_cancel = _to_bool(cancel)
    cid, err, healed = check_chat_id(chat_id)
    if err:
        return make_error(
            "目标会话未找到，取消失败" if do_cancel
            else "目标会话未找到，注册失败"
        )

    manager = get_manager()
    notifier = get_notifier()

    if do_cancel:
        if await locate_chat(cid) is None:
            return make_error("目标会话未找到，取消失败")
        await notifier.cancel(cid)
        return make_success("完成通知已取消")

    # 幂等：未取消的已有注册直接回「已注册」（决策 2：每轮通知靠同对象
    # register_notice 覆盖 + turn_id 闸，不再因 completion_sent 拒绝重注册）
    prior = manager.get_notice(cid)
    if prior is not None and not prior.cancelled:
        # 重复注册也顺手保活轮询器（幂等懒启动）——防轮询器异常退出后
        # 已注册关系永久失联，直到新注册才拉起（复审 MEDIUM）
        notifier.ensure_polling()
        return make_success("完成通知已注册")

    # 目标定位（不读终态守卫——v6 决策 1：idle/终态会话均允许注册，
    # 挂共享轮询器等下一次 running→idle 才触发，不立即投递快照）
    target = await locate_chat(cid)
    if target is None:
        return make_error("目标会话未找到，注册失败")
    workspace = get_workspace(target.agent_id)
    if workspace is None:
        return make_error("目标会话未找到，注册失败")

    # ── 注册（wake_* 身份注册时从当前上下文捕获） ──
    wake_agent, wake_user, wake_session = get_current_context()
    record = NoticeRecord(
        target_chat_id=cid,
        target_agent_id=target.agent_id,
        target_session_id=target.session_id,
        wake_agent_id=wake_agent,
        wake_user_id=wake_user,
        wake_session_id=wake_session,
        wake_channel=current_channel(),
    )
    manager.register_notice(record)
    notifier.reset_poll_state(cid)   # 新注册：清陈旧轮询状态

    # 持久化注册关系（read-modify-write 保留 spawn 兄弟键；失败不影响注册）
    try:
        from ..persistence import persist_notice_identity
    except ImportError:  # 兼容直接导入
        from persistence import persist_notice_identity
    try:
        await persist_notice_identity(workspace, record)
    except Exception:  # noqa: BLE001
        logger.warning("notice 注册关系持久化失败（chat=%s）", cid[:8],
                       exc_info=True)

    # 挂共享轮询器（单一协程；幂等懒启动）
    notifier.ensure_polling()
    return make_success("完成通知已注册")


async def agent_tools_notice(chat_id, cancel: bool | str | int = False):
    """注册一个或多个子会话的完成通知（每回合 completed/failed/cancelled 均触发）。
    通知在你停手（回合空闲）时投递，连续调工具期间暂存、停手补发。

    chat_id 可为单个字符串，或多个字符串组成的数组 / JSON 字符串数组。
    多个 id：存在的一个个注册 / 取消，不存在的逐个返回「id 不存在」，不整单失败。
    """
    ids, err = normalize_chat_id_list(chat_id)
    if err:
        return make_error("注册通知", err)
    if len(ids) == 1:
        return await _notice_one(ids[0], cancel)
    do_cancel = _to_bool(cancel)
    blocks, all_err = [], True
    for raw in ids:
        cid_, err_, _healed = check_chat_id(raw)
        full = cid_ if (not err_ and cid_) else raw
        try:
            ch = await _notice_one(raw, cancel)
        except Exception:  # noqa: BLE001
            blocks.append(
                f"chat_id={full}\n"
                + ("目标会话未找到，取消失败" if do_cancel
                   else "目标会话未找到，注册失败")
            )
            continue
        all_err = all_err and bool(getattr(ch, "is_error", False))
        blocks.append(f"chat_id={full}\n{chunk_text(ch)}")
    joined = "\n\n".join(blocks)
    return make_error(joined) if all_err else make_success(joined)


def _to_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("true", "1", "yes", "y")
