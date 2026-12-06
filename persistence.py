# -*- coding: utf-8 -*-
"""簿记身份持久化（v0.1.8，作者拍板混合方案）。

- 「身份账」持久化：spawn 完成时把 agent_id / depth / parent / spawned_at
  写入宿主 ``chat.meta["agent_tools"]``——跟随宿主 chats.json 落盘，
  重启/热装清簿记后短 id 匹配、祖先链防误用可重建。
- 「易变账」留内存：turns / queues / active / notices 不持久化（回合
  历史本就在会话文件里，恢复无意义）。
- 恢复即缓存：resolve miss 时扫各 enabled agent workspace 的 chats.json，
  把带 agent_tools meta 的会话回填为轻量 SpawnRecord（restored=True）；
  回填后续 resolve 走内存命中，天然节流。

写入事务模式对齐宿主 ChatManager.set_session_model（lock 下
read-modify-write + upsert，只合并自己命名空间键，不动兄弟键）。
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

try:
    from .manager import NoticeRecord, SpawnRecord, get_manager
except ImportError:  # 兼容 pytest 直接以项目根导入
    from manager import NoticeRecord, SpawnRecord, get_manager

logger = logging.getLogger(__name__)

META_KEY = "agent_tools"


def build_spawn_meta(record: SpawnRecord, parent_chat_id) -> dict:
    """SpawnRecord → chat.meta["agent_tools"] 身份字段（终身不变，一次写入）。"""
    parent_agent_id, parent_session_id = record.parent or (None, None)
    return {
        "agent_id": record.agent_id,
        "depth": int(record.depth),
        "parent_agent_id": parent_agent_id,
        "parent_session_id": parent_session_id,
        "parent_chat_id": parent_chat_id,
        "spawned_at": record.created_at.isoformat(timespec="seconds"),
    }


async def persist_spawn_identity(workspace, record: SpawnRecord,
                                 parent_chat_id=None) -> bool:
    """spawn 成功后把身份字段写入 chat.meta["agent_tools"]。

    Args:
        workspace: 模板 agent 的 workspace（chat 建在它名下，chat_manager
            从它取）。
        record: spawn 刚登记的 SpawnRecord。
        parent_chat_id: 发起者宿主 chat_id（调试/审计用；祖先链恢复用
            parent_agent_id + parent_session_id 即可）。

    Returns:
        True = 写入成功；False = chat_manager/chat 缺失（调用方容错，
        不影响 spawn 主流程）。
    """
    # v6 §3.9：走公共 read-modify-write 骨架，只更新自己的 spawn 身份字段，
    # 保留已存在的 notice 兄弟子键（整键覆盖会抹掉 notice 注册关系——
    # 复审 HIGH-2 实测复现）
    return await _mutate_agent_tools_meta(
        workspace, record.chat_id,
        lambda bucket: bucket.update(build_spawn_meta(record, parent_chat_id)),
    )


def restore_ledger_from_chats(mgr=None) -> int:
    """扫各 enabled agent workspace 的 chats.json，回填带身份 meta 的会话。

    仅在 resolve miss 时调用（同步毫秒级本地 JSON 读；回填即缓存，
    同一 miss 不重复扫）。跳过内存已有记录（正常注册过 / 已恢复过）。

    Returns:
        本次回填条数。
    """
    if mgr is None:
        mgr = get_manager()
    try:
        from qwenpaw.config.utils import load_config

        profiles = load_config().agents.profiles
    except Exception:  # noqa: BLE001  qwenpaw 不可导入/配置异常 → 恢复跳过
        logger.warning("load_config 不可用，meta 恢复跳过", exc_info=True)
        return 0

    restored = 0
    for _agent_id, profile in profiles.items():
        if not getattr(profile, "enabled", False):
            continue
        workspace_dir = getattr(profile, "workspace_dir", None)
        if not workspace_dir:
            continue
        chats_path = Path(workspace_dir).expanduser() / "chats.json"
        try:
            with open(chats_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            continue
        except Exception:  # noqa: BLE001
            logger.warning("chats.json 读取失败（%s），该 agent 跳过",
                           chats_path, exc_info=True)
            continue
        for chat in data.get("chats", []):
            identity = (chat.get("meta") or {}).get(META_KEY)
            if not isinstance(identity, dict):
                continue
            cid = chat.get("id")
            if not cid or cid in mgr.spawn_records:
                continue
            parent_a = identity.get("parent_agent_id")
            parent_s = identity.get("parent_session_id")
            aid = str(identity.get("agent_id") or identity.get("template")
                      or _agent_id)
            try:
                depth = int(identity.get("depth") or 1)
            except (TypeError, ValueError):
                depth = 1
            spawned = identity.get("spawned_at")
            try:
                created = (datetime.fromisoformat(spawned)
                           if spawned else datetime.now())
            except (TypeError, ValueError):
                created = datetime.now()
            mgr.spawn_records[cid] = SpawnRecord(
                agent_id=aid,
                session_id=str(chat.get("session_id") or ""),
                user_id=str(chat.get("user_id") or ""),
                channel=str(chat.get("channel") or "console"),
                chat_id=cid,
                depth=depth,
                parent=(parent_a, parent_s) if parent_a and parent_s else None,
                created_at=created,
                restored=True,
            )
            restored += 1
    if restored:
        logger.info("meta 恢复回填 %d 条 spawn 簿记", restored)
    return restored


# ── notice 注册关系持久化（v6，与 spawn 身份共用 agent_tools 命名空间） ──

NOTICE_SUBKEY = "notice"


def build_notice_meta(record: NoticeRecord) -> dict:
    """NoticeRecord → chat.meta["agent_tools"]["notice"] 持久字段。

    只含注册关系身份；投递状态（completion_sent/fired_turn_id/cancelled/
    seen_running）一律不落盘——重启清空=重启后等下一次 running→idle。
    """
    return {
        "target_chat_id": record.target_chat_id,
        "target_agent_id": record.target_agent_id,
        "target_session_id": record.target_session_id,
        "wake_agent_id": record.wake_agent_id,
        "wake_user_id": record.wake_user_id,
        "wake_session_id": record.wake_session_id,
        "wake_channel": record.wake_channel,
        "registered_at": record.registered_at.isoformat(timespec="seconds"),
    }


async def _mutate_agent_tools_meta(workspace, chat_id: str, mutate,
                                   repo=None) -> bool:
    """chat.meta["agent_tools"] 子键 read-modify-write 公共骨架。

    mutate(bucket) 原地改子键字典（写入 notice / pop notice）；绝不整键覆盖，
    保留 spawn 身份兄弟键。返回 True=写入成功。

    Args:
        workspace: 目标 chat 所属 agent 的 workspace（chat_manager 从它取）
        chat_id: 目标 chat id（notice 的 target_chat_id）
        mutate: callable，接收 agent_tools bucket dict，原地修改
        repo: workspace 未加载时的 fallback repo（调用方从 workspace_dir 构造）
    """
    chat_manager = getattr(workspace, "chat_manager", None)
    if chat_manager is not None:
        async with chat_manager._lock:  # noqa: SLF001 对齐宿主 setter 内部模式
            existing = await chat_manager._repo.get_chat(chat_id)
            if existing is None:
                logger.warning("chat %s 不在 chats repo，meta 未更新",
                               chat_id[:8])
                return False
            meta = dict(existing.meta or {})
            bucket = dict(meta.get(META_KEY) or {})
            mutate(bucket)
            meta[META_KEY] = bucket
            updated = existing.model_copy(update={"meta": meta})
            updated.updated_at = datetime.now(timezone.utc)
            await chat_manager._repo.upsert_chat(updated)
        return True

    if repo is None:
        logger.warning("workspace/repo 不可用，meta 未更新（chat=%s）",
                       chat_id[:8])
        return False
    # fallback：workspace 未加载（冷启动/卸载窗口）——直接读写 repo
    cf = await repo.load()
    found = None
    for chat in cf.chats:
        if chat.id == chat_id:
            found = chat
            break
    if found is None:
        logger.warning("chat %s 不在 fallback repo，meta 未更新", chat_id[:8])
        return False
    meta = dict(found.meta or {})
    bucket = dict(meta.get(META_KEY) or {})
    mutate(bucket)
    meta[META_KEY] = bucket
    updated = found.model_copy(update={"meta": meta})
    updated.updated_at = datetime.now(timezone.utc)
    cf.chats = [updated if c.id == chat_id else c for c in cf.chats]
    await repo.save(cf)
    return True


async def persist_notice_identity(workspace, record: NoticeRecord) -> bool:
    """注册成功时把 notice 子键写入 chat.meta["agent_tools"]。"""
    fields = build_notice_meta(record)
    return await _mutate_agent_tools_meta(
        workspace, record.target_chat_id,
        lambda bucket: bucket.update({NOTICE_SUBKEY: fields}),
    )


async def erase_notice_identity(workspace, target_chat_id: str,
                                repo=None) -> bool:
    """cancel / 删除出口：擦除 notice 子键，保留 spawn 身份兄弟键。

    workspace 未加载时传 repo（从 workspace_dir 构造）避免重启复活。
    """
    return await _mutate_agent_tools_meta(
        workspace, target_chat_id,
        lambda bucket: bucket.pop(NOTICE_SUBKEY, None),
        repo=repo,
    )


def restore_notices_from_chats(mgr=None) -> tuple:
    """扫各 enabled agent 的 chats.json，还原 notice 注册关系到内存簿记。

    重启/热装后调用：只还原注册关系（__NoticeRecord 身份字段），投递状态
    一律内存初值（completion_sent=False/fired_turn_id=None/cancelled=False）。
    恢复后不投递，等下一次 running→idle（决策 6）。

    全程吞异常 + WARNING + 失败清单，绝不外抛——宿主 on_activate 异常会
    propagate 并回滚整个插件激活。幂等：已存在的注册跳过。

    Returns:
        (restored_count, failures)：failures 为失败 agent_id 列表，供
        workspace-created hook 回调重试（冷启动 chats.json 尚未就绪场景）。
    """
    if mgr is None:
        mgr = get_manager()
    try:
        from qwenpaw.config.utils import load_config
        profiles = load_config().agents.profiles
    except Exception:  # noqa: BLE001
        logger.warning("load_config 不可用，notice 恢复跳过", exc_info=True)
        return 0, []

    restored = 0
    failures = []
    for agent_id, profile in profiles.items():
        if not getattr(profile, "enabled", False):
            continue
        workspace_dir = getattr(profile, "workspace_dir", None)
        if not workspace_dir:
            continue
        chats_path = Path(workspace_dir).expanduser() / "chats.json"
        try:
            with open(chats_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            # 冷启动 chats.json 尚未就绪 —— 记 failure 供 hook 重试
            # （原「非失败直接跳过」导致最需要重试的场景不注册 hook，
            #   复审 MEDIUM-1）
            failures.append(agent_id)
            continue
        except Exception:  # noqa: BLE001
            logger.warning("notice 恢复：chats.json 读取失败（%s），待 hook 重试",
                           chats_path, exc_info=True)
            failures.append(agent_id)
            continue

        for chat in data.get("chats", []):
            cid = chat.get("id")
            if not cid or cid in mgr.notice_records:
                continue
            identity = ((chat.get("meta") or {}).get(META_KEY) or {})
            fields = identity.get(NOTICE_SUBKEY)
            if not isinstance(fields, dict) or not fields.get("target_chat_id"):
                continue
            try:
                registered = (datetime.fromisoformat(fields["registered_at"])
                              if fields.get("registered_at") else datetime.now())
            except (TypeError, ValueError):
                registered = datetime.now()
            try:
                mgr.register_notice(NoticeRecord(
                    target_chat_id=str(fields.get("target_chat_id") or cid),
                    target_agent_id=str(fields.get("target_agent_id") or agent_id),
                    target_session_id=str(fields.get("target_session_id") or ""),
                    wake_agent_id=str(fields.get("wake_agent_id") or ""),
                    wake_user_id=str(fields.get("wake_user_id") or ""),
                    wake_session_id=str(fields.get("wake_session_id") or ""),
                    wake_channel=str(fields.get("wake_channel") or "console"),
                    registered_at=registered,
                ))
                restored += 1
            except Exception:  # noqa: BLE001  单条损坏不影响其余
                logger.warning("notice 恢复：单条损坏（chat=%s）", str(cid)[:8],
                               exc_info=True)
    if restored:
        logger.info("notice 恢复回填 %d 条注册关系", restored)
    return restored, failures
