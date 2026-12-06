# -*- coding: utf-8 -*-
"""通知系统：注册制 + 完成通知（每轮启停都触发、统一报 completed）+ 会话聚合投递。

照抄 process-tools 通知设计（决策 6）并去掉周期通知——只要完成通知。
核心语义：

- **opt-in**：子会话不自动推送任何东西，必须显式 agent_tools_notice 注册；
  cancel=True 取消注册并撤回待发通知；
- **触发源双路**（v6 改造）：
  1. 簿记路径：消费者（submit.consume_and_track）写终态后调
     ``on_turn_finished`` → 入队聚合器（传 turn.started_at 作 turn_id）；
  2. 共享轮询器（单一协程，替代每条一个 watch_task）：每 3s 按
     target_agent_id 分组取 running（宿主 tracker per-agent），观察
     running→idle 迁移后补位读正文触发，统一报 completed。
  幂等闸 = completion_sent + fired_turn_id（按回合身份：同一轮只一条，
  每轮启停都通知）；idle 注册也允许（等下一次 running→idle 才触发）。
- **注册关系持久化**：chat.meta["agent_tools"]["notice"]（与 spawn 身份
  兄弟键共存，read-modify-write）；投递状态全内存，重启清零。
- **会话聚合投递**（swap-and-clear 同款）：
    1. 首条通知启动 flusher，睡 FLUSH_WINDOW_SECONDS（3s）聚合；
    2. 窗口到点原子拿走全部累积 → 过滤已取消 → 空则退出；
    3. 会话忙（唤醒提交 is_new_run=False / 信使 busy）→ 存活条目放回
       队首再等 3s，**忙等无上限、永不放弃**（忙等期间不发气泡）；
    4. 空闲 → 聚合为一条文本投出（文本注册时已冻结，撤回靠 cancelled
       过滤 + 3s 窗口）。
   真失败不重试记日志；busy 是唯一重试态。无锁设计：单线程事件循环 +
   全同步原子段。
- **console 双投递**：唤醒成功才发气泡（busy 重试期间不重复刷屏） +
   _submit_turn 唤醒父会话（唤醒提交不建消费者，is_new_run=True 后直接
   detach——fire-and-forget）；唤醒真失败时仍尽力发气泡（通知文本至少可见）；
- **非 console 信使路由**：in-process ``await run_wake``（决策 18，无 HTTP）。
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Optional

try:
    from .manager import NoticeRecord, get_manager
    from .utils import (AGG_SEPARATOR, get_agent_workspace_dir,
                        save_truncated_body, truncate_tail, truncate_text)
except ImportError:  # 兼容 pytest 直接以项目根导入
    from manager import NoticeRecord, get_manager
    from utils import (AGG_SEPARATOR, get_agent_workspace_dir,
                       save_truncated_body, truncate_tail, truncate_text)

logger = logging.getLogger(__name__)


def get_workspace(agent_id):
    """现取 agent workspace（宿主 never-cached-pointers；模块级可 monkeypatch）。

    内部 import 避免与 submit 的循环依赖（submit 顶部 import notifier）。
    """
    try:
        from .submit import get_workspace as _get_workspace
    except ImportError:  # 兼容直接导入
        from submit import get_workspace as _get_workspace
    return _get_workspace(agent_id)


def locate_chat(chat_id):
    """现取 chat 定位（模块级可 monkeypatch；内部 import 避免循环依赖）。"""
    try:
        from .utils import locate_chat as _locate_chat
    except ImportError:  # 兼容直接导入
        from utils import locate_chat as _locate_chat
    return _locate_chat(chat_id)


def _wake_repo(agent_id, workspace):
    """取 agent 的 chat repo：workspace 就绪用其 chat_manager，否则从
    load_config 的 workspace_dir 构造 JsonChatRepository（避免循环依赖，
    对齐设计 §3.4 的 fallback）。返回 (repo, chat_manager) 或 (None, None)。
    """
    if workspace is not None:
        cm = getattr(workspace, "chat_manager", None)
        if (cm is not None
                and hasattr(cm, "_repo")
                and hasattr(cm, "get_chat_id_by_session")):
            return cm._repo, cm  # noqa: SLF001
        # mock/精简 chat_manager（测试基座）缺必要方法 → 视为未知，不判删除
    try:
        from pathlib import Path
        from qwenpaw.config.utils import load_config
        from qwenpaw.app.chats.repo.json_repo import JsonChatRepository
        profile = load_config().agents.profiles.get(agent_id)
        if profile is None:
            return None, None
        wd = getattr(profile, "workspace_dir", None)
        if not wd:
            return None, None
        return JsonChatRepository(Path(wd).expanduser() / "chats.json"), None
    except Exception:  # noqa: BLE001
        return None, None


async def _wake_chat_gone(wake_agent_id, wake_session_id, wake_channel,
                          wake_user_id, workspace, miss_count: int) -> tuple:
    """主会话删除出口：连续 3 次确认 wake chat 不存在 + repo 可读。

    返回 (is_gone, new_miss_count)。repo 不可用/异常 → (False, 0) 忙等，
    绝不误判删除（对齐 §3.5 fail-closed 纪律）。
    """
    repo, cm = _wake_repo(wake_agent_id, workspace)
    if repo is None:
        return False, 0
    try:
        cf = await repo.load()
        if not repo.path.exists() or not cf.chats:
            return False, 0  # 仓库不可用/空 → 未知
        if cm is not None:
            cid = await cm.get_chat_id_by_session(
                wake_session_id, wake_channel, wake_user_id,
            )
            if cid is not None:
                return False, 0  # 会话仍在
        else:
            # fallback repo：直接按四元组查
            spec = await repo.get_chat_by_id(
                wake_session_id, wake_user_id, wake_channel,
            )
            if spec is not None:
                return False, 0
    except Exception:  # noqa: BLE001
        return False, 0
    miss_count += 1
    return (miss_count >= 3), miss_count


# 聚合窗口（秒）：首条通知后至少等这么久；会话忙时同粒度忙等（无上限）
FLUSH_WINDOW_SECONDS = 3.0

# 通知正文截断上限（2026-11-20 作者拍板：通知可能多条聚合同气泡，收小）
NOTIFY_BODY_LIMIT = 4000


@dataclass
class _NoticeAccumulator:
    """一个唤醒目标会话的通知累积器（key = wake 四元组）。

    仅内存态：宿主关闭/崩溃即丢，无恢复语义。
    """

    channel: str = "console"   # 首条通知的频道快照（同 key 恒定）
    items: list = field(default_factory=list)
    flusher_task: Optional[asyncio.Task] = None


@dataclass
class _PollState:
    """共享轮询器 per-target 运行时状态（重启即清空，不持久化）。"""

    seen_running: bool = False
    round_started_at: datetime = field(default_factory=datetime.now)  # 本地 naive
    miss_count: int = 0        # 子会话连续查无次数（≥3 判删除）
    wake_miss_count: int = 0   # 主会话连续查无次数（≥3 判删除）


@dataclass(eq=False)
class PendingNotice:
    """聚合缓存条目：注册引用（可撤回）+ 已冻结文本。

    eq=False：flusher/cancel 按对象身份过滤（swap-and-clear 拿走即
    消费，不做字段相等比较）。
    """

    record: NoticeRecord
    text: str

    def is_alive(self) -> bool:
        """渲染/投递前的存活检查（cancel 三道闸之一）。"""
        return not self.record.cancelled


def build_notice_text(record: NoticeRecord, status: str,
                      result_text: str) -> str:
    """构建完成通知文本（终态时冻结；completed 带正文截断）。"""
    head = (f"[Agent会话通知]\n"
            f"agent_id={record.target_agent_id}\n"
            f"chat_id={record.target_chat_id}")
    if status == "completed":
        body = result_text or ""
        if len(body) > NOTIFY_BODY_LIMIT:
            # 超限：全文落盘唤醒会话 workspace tool_results（QwenPaw 同款）
            ws_dir = get_agent_workspace_dir(record.wake_agent_id)
            file_path = save_truncated_body(body, ws_dir)
            tail = truncate_tail(NOTIFY_BODY_LIMIT, file_path,
                                 body[:NOTIFY_BODY_LIMIT].count("\n") + 1,
                                 body.count("\n") + 1)
            body = truncate_text(body, NOTIFY_BODY_LIMIT, tail=tail)
        return f"{head}\n状态：completed\n—— 结果正文 ——\n{body}"
    reason = f"\n原因：{record.last_error}" if record.last_error else ""
    hint = "" if status == "failed" else "\n（会话被 stop 停止）"
    return (
        f"{head}\n状态：{status}{reason}{hint}\n"
        "结果正文：无（可用 agent_tools_communicate(chat_id, action='recv') "
        "尝试读取会话文件）。"
    )


class AgentToolsNotifier:
    """通知系统单例（纯内存态）。"""

    def __init__(self) -> None:
        self._accumulators: dict = {}
        self._poller_task: Optional[object] = None    # 共享轮询器（懒启动）
        self._poll_state: Dict[str, _PollState] = {}   # per-target 轮询状态

    def ensure_polling(self) -> None:
        """确保共享轮询器已启动（注册/恢复入口调用；幂等）。"""
        self._ensure_poller()

    def reset_poll_state(self, chat_id: str) -> None:
        """cancel/删除出口清理轮询状态（防陈旧状态残留）。"""
        self._poll_state.pop(chat_id, None)

    @staticmethod
    async def _erase_notice_meta(record: NoticeRecord) -> bool:
        """擦 notice meta：target agent workspace 未加载时用 repo fallback。

        统一 cancel / 子会话删除 / 主会话删除三条出口，防 workspace None
        跳过擦除导致重启后已取消注册复活（复审 MEDIUM）。
        """
        try:
            from .persistence import erase_notice_identity
        except ImportError:  # 兼容直接导入
            from persistence import erase_notice_identity
        workspace = get_workspace(record.target_agent_id)
        repo, _cm = _wake_repo(record.target_agent_id, workspace)
        return await erase_notice_identity(
            workspace, record.target_chat_id, repo=repo,
        )

    # ── 累积器管理 ──

    def _acc_key(self, record: NoticeRecord) -> tuple:
        return (
            record.wake_agent_id, record.wake_user_id,
            record.wake_session_id, record.wake_channel,
        )

    def _get_or_create_acc(self, record: NoticeRecord) -> _NoticeAccumulator:
        key = self._acc_key(record)
        acc = self._accumulators.get(key)
        if acc is None:
            acc = _NoticeAccumulator(channel=record.wake_channel)
            self._accumulators[key] = acc
        return acc

    # ── 触发（消费者终态 / 监视协程共用入口） ──

    def on_turn_finished(self, chat_id: str, status: str,
                         result_text: str = "",
                         turn_id: Optional[str] = None) -> bool:
        """回合终态通知入队（幂等闸 = completion_sent + fired_turn_id，v6）。

        Args:
            turn_id: 回合身份（turn.started_at ISO）。None=无回合身份 →
                退化为旧 bool 语义（兼容 notifier.py:211/测试直调）；
                非 None → 同一 turn_id 只入队一次，旧回合迟到终态不误吞新回合。

        Returns: True = 已入队。
        """
        manager = get_manager()
        record = manager.get_notice(chat_id)
        if record is None or record.cancelled:
            return False
        # 幂等闸（v6 定死公式）：None 退化旧 bool；非 None 按回合身份
        if record.completion_sent and (
            turn_id is None or record.fired_turn_id == turn_id
        ):
            return False
        record.completion_sent = True
        record.fired_turn_id = turn_id
        if status == "failed":
            record.last_error = manager.latest_error(chat_id)

        text = build_notice_text(record, status, result_text)
        acc = self._get_or_create_acc(record)
        acc.items.append(PendingNotice(record=record, text=text))
        self._ensure_flusher(acc, key=self._acc_key(record))
        logger.info(
            "完成通知入队：chat=%s status=%s turn=%s wake=%s",
            chat_id, status, str(turn_id)[:8], record.wake_session_id[:30],
        )
        return True

    # ── 共享轮询器（v6：取代每条一个 watch_task） ──

    def _ensure_poller(self) -> None:
        """懒启动单一共享轮询器（manager.spawn_managed 托管，卸载自动取消）。"""
        if self._poller_task is not None and not self._poller_task.done():
            return
        self._poller_task = get_manager().spawn_managed(
            self._poller_loop(), "notice_poller",
        )

    async def _poller_loop(self) -> None:
        """每 3s：按 target_agent_id 分组取 running 集合，逐条判定补位/删除。

        宿主 TaskTracker 是 per-agent（task_tracker.py:74 / workspace.py:199），
        list_active_tasks() 只返回本 tracker 的 run_key（= chat_id）；故按
        agent 分组各取一次后合并（成本 O(agent 数)/3s，复审 H1 修法）。
        """
        try:
            while True:
                # watchdog：循环体整体兜底，非 CancelledError 异常不杀死协程
                # （轮询器是 notice 唯一长期监视路径，死了只能靠新注册拉起——
                #  复审 MEDIUM-1：加自动续命）
                try:
                    await asyncio.sleep(FLUSH_WINDOW_SECONDS)
                    manager = get_manager()
                    notices = list(manager.notice_records.values())
                    if not notices:
                        continue

                    # 按 agent 分组取 running（workspace None → 跳过，下轮重试）
                    running: set = set()
                    agents = {n.target_agent_id for n in notices}
                    for agent_id in agents:
                        workspace = get_workspace(agent_id)
                        if workspace is None:
                            continue  # 未就绪/卸载 → 本组跳过（不视为删除）
                        try:
                            running.update(
                                await workspace.task_tracker.list_active_tasks()
                            )
                        except Exception:  # noqa: BLE001
                            logger.warning("轮询器取 running 失败（agent=%s）",
                                           agent_id, exc_info=True)

                    for record in notices:
                        if record.cancelled:
                            continue
                        try:
                            await self._poll_one(record, running)
                        except asyncio.CancelledError:
                            raise
                        except Exception:  # noqa: BLE001  单条异常不影响其他
                            logger.warning("轮询器处理单条失败（chat=%s）",
                                           record.target_chat_id[:8], exc_info=True)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001  watchdog：记日志后继续下一 tick
                    logger.warning("轮询器本轮异常（下轮重试）", exc_info=True)
        except asyncio.CancelledError:
            pass  # 卸载/插件关闭

    async def _poll_one(self, record: NoticeRecord, running: set) -> None:
        """单条 notice 的 running→idle 迁移判定（v6 §3.2/§3.3）。"""
        state = self._poll_state.setdefault(
            record.target_chat_id,
            _PollState(),
        )
        cid = record.target_chat_id
        if cid in running:
            if not state.seen_running:
                state.seen_running = True
                state.round_started_at = datetime.now()
            state.miss_count = 0   # 见 running → 删除怀疑复位
            return

        if not state.seen_running:
            # idle 分支复位（防入口①一次性锁，复审第三轮）
            state.seen_running = False
            # 删除扫描见 §3.5：连续 3 次查无此 chat 才确认删除
            await self._check_target_deleted(record, state)
            return

        # running→idle 迁移：补位判定
        state.seen_running = False
        await self._check_target_deleted(record, state)
        if record.cancelled:
            return
        loc = await locate_chat(cid)
        if loc is None:
            return  # 定位不到，不补位（删除扫描另判）
        workspace = get_workspace(loc.agent_id)
        if workspace is None:
            return  # 本轮跳过，下轮重试

        # 回合归属判定（v6 §3.3 定死）
        book = loc.book
        turn = book.latest_turn if book is not None and book.turns else None
        if (turn is not None and turn.finished_at is not None
                and turn.finished_at >= state.round_started_at):
            return  # 消费者已为本轮写终态，它自己会调 on_turn_finished

        if (turn is not None and turn.finished_at is None):
            turn_id = turn.started_at.isoformat()   # 慢正文：与消费者同源
        else:
            turn_id = state.round_started_at.isoformat()  # 无 turn/陈旧 turn

        if (record.completion_sent
                and record.fired_turn_id == turn_id):
            return  # 同轮已入队

        # 空正文不入队：先读正文，非空才调 on_turn_finished
        try:
            try:
                from . import session_reader
            except ImportError:  # 兼容直接导入
                import session_reader
            result_text = await session_reader.read_latest_turn_body(
                workspace, loc,
            )
        except Exception:  # noqa: BLE001
            logger.warning("轮询器正文读取失败（chat=%s）", cid[:8],
                           exc_info=True)
            return
        if not result_text:
            return  # 空正文下 tick 重试（闸未置位）
        self.on_turn_finished(cid, "completed", result_text, turn_id)

    async def _check_target_deleted(
        self, record: NoticeRecord, state: "_PollState",
    ) -> None:
        """子会话删除出口（v6 §3.5）：连续 3 次查无此 chat 才确认删除。

        显式 repo.load() 成功 + repo.path.exists() + cf.chats 非空 catalog
        才判"真删"；任何异常/不可用 → 未知 → 忙等，绝不误擦。
        """
        workspace = get_workspace(record.target_agent_id)
        if workspace is None:
            state.miss_count = 0
            return
        chat_manager = getattr(workspace, "chat_manager", None)
        if chat_manager is None:
            state.miss_count = 0
            return
        try:
            cf = await chat_manager._repo.load()
            if not chat_manager._repo.path.exists() or not cf.chats:
                state.miss_count = 0  # 仓库不可用/空 → 未知，不判删除
                return
            # 一次 load 结果直接查（原 get_chat 内部再 load → 2N 次 I/O/3s）
            spec = next((c for c in cf.chats
                         if c.id == record.target_chat_id), None)
        except Exception:  # noqa: BLE001
            state.miss_count = 0
            return
        if spec is not None:
            state.miss_count = 0
            return
        state.miss_count += 1
        if state.miss_count < 3:
            return
        # 确认删除：物理移除 + 擦磁盘 notice 子键 + 清轮询状态
        get_manager().remove_notice(record.target_chat_id)
        self.reset_poll_state(record.target_chat_id)
        try:
            await self._erase_notice_meta(record)
        except Exception:  # noqa: BLE001
            logger.warning("删除出口擦 notice meta 失败（chat=%s）",
                           record.target_chat_id[:8], exc_info=True)
        logger.info("注册关系移除：子会话已删除 chat=%s",
                    record.target_chat_id[:8])

    # ── cancel ──

    async def cancel(self, chat_id: str) -> int:
        """主动 cancel 出口（v6 决策 7）：置位 + 物理移除 + 撤在途 + 擦 meta。

        三步同序：cancel_notice 物理移除并返回记录 → 置 cancelled=True
        （在途批次复查用）→ 撤在途 → 擦磁盘 notice 子键（保留 spawn 兄弟键）。
        """
        manager = get_manager()
        record = manager.cancel_notice(chat_id)   # 已物理移除
        removed = 0
        if record is not None:
            record.cancelled = True
            self.reset_poll_state(chat_id)
            # 兼容残留 watch_task（新方案不再启动私有协程）
            task = record.watch_task
            if task is not None and not task.done():
                task.cancel()
            for acc in self._accumulators.values():
                before = len(acc.items)
                acc.items = [
                    p for p in acc.items if p.record is not record
                ]
                removed += before - len(acc.items)
            # 擦磁盘 notice 子键（保留 spawn 身份；workspace None 用 repo fallback）
            try:
                await self._erase_notice_meta(record)
            except Exception:  # noqa: BLE001
                logger.warning("cancel 擦 notice meta 失败（chat=%s）",
                               chat_id[:8], exc_info=True)
        return removed

    # ── flusher ──

    def _ensure_flusher(self, acc: _NoticeAccumulator, key: tuple) -> None:
        """懒启动 flusher（每唤醒目标会话一个）。"""
        if acc.flusher_task is not None and not acc.flusher_task.done():
            return
        acc.flusher_task = get_manager().spawn_managed(
            self._flusher(acc, key), "notice_flusher",
        )

    async def _flusher(self, acc: _NoticeAccumulator, key: tuple) -> None:
        """聚合投递循环（swap-and-clear + 忙等放回，无上限）。"""
        while True:
            await asyncio.sleep(FLUSH_WINDOW_SECONDS)
            # 窗口到点原子拿走全部累积并清空队列（拿走即消费）
            batch, acc.items = acc.items, []
            batch = [p for p in batch if p.is_alive()]  # 过滤已取消
            if not batch:
                if not acc.items:
                    self._accumulators.pop(key, None)
                    return
                continue  # 投递期间新通知直接入队、不受本批影响

            # 外层兜底：_deliver 抛异常（如 run_wake 未捕获）时 batch 放回队首，
            # 不静默丢失、flusher 不死（复审 LOW-3）
            try:
                ok = await self._deliver(key, acc, batch)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning("投递异常（batch 放回重试，chat 组=%s）",
                               str(key)[:60], exc_info=True)
                acc.items[:0] = batch
                continue
            if ok:
                if not acc.items:
                    self._accumulators.pop(key, None)
                    return
                continue
            # busy：存活条目放回队首（保持顺序），忙等无上限
            acc.items[:0] = batch

    # ── 投递 ──

    @staticmethod
    def _join_notice_text(items: list) -> str:
        """多条通知聚合为一条文本；单条原样直通（process-tools 同款）。

        多条时加聚合头 `【Agent会话通知聚合 ×N】` 并用统一分隔线隔开，
        让 LLM 明确知道这是 N 条独立结果而非一段连续正文。
        """
        if not items:
            return ""  # 防御：空列表不拼出 ×0 头（生产 _flusher 保证非空）
        if len(items) == 1:
            return items[0]
        return (f"【Agent会话通知聚合 ×{len(items)}】\n\n"
                + AGG_SEPARATOR.join(items))

    @staticmethod
    async def _push_bubble(agent_id: str, session_id: str, text: str) -> str:
        """投一条 console 气泡（尽力，失败不阻断）。Returns 描述。

        气泡格式（2026-12-07，原样套用 process-tools v0.8.0）：三行——
        ``[Agent会话通知]`` 固定前缀 + 摘要行 +
        ``chat_id=<真 chat UUID>``。固定前缀让前端区分本插件气泡与其他
        程序的通知；命令/正文/唤醒 prompt 全文只走 _submit_turn 的 text，
        不进 UI 气泡。

        ⚠️ chat_id 必须是**父会话（wake chat）**的 UUID——前端拿它匹配
        当前页面。绝不能用 build_notice_text 里的 record.target_chat_id
        （那是子会话，页面 UUID 对不上，必然不刷/误刷）。用宿主 resolver
        从 session_id 反查（process-tools 同款）。

        ⚠️ 反查失败（无匹配 / 异常）**不降级用 session_id**（那会静默错
        数据）：写 ``unknown`` + WARNING 留痕待查；前端解析到 unknown 与
        页面 UUID 对不上会自然略过，绝不误刷。
        """
        chat_id = "unknown"
        try:
            from qwenpaw.config.utils import load_config
            from qwenpaw.app.chats.resolver import find_chat_matches

            matches = await find_chat_matches(load_config(), session_id, agent_id)
            for m in matches:
                if getattr(getattr(m, "chat", None), "id", None):
                    chat_id = str(m.chat.id)
                    break
            else:
                logger.warning(
                    "气泡 chat_id 反查无匹配：session=%s agent=%s（气泡写 unknown，待查）",
                    session_id[:40], agent_id,
                )
        except Exception as e:  # noqa: BLE001  反查异常不阻断气泡
            logger.warning(
                "气泡 chat_id 反查异常：%s（session=%s，气泡写 unknown，待查）",
                type(e).__name__, session_id[:40], exc_info=True,
            )
        try:
            from qwenpaw.app.console_push_store import append as push_append

            # 摘要行：通知文本里第一个非前缀、有信息量的行（通常是
            # agent_id=... 或状态行）。跳过首行前缀本身，避免气泡出现
            # 「前缀+重复前缀」的空摘要；正文/结果全文不进气泡。
            lines = (text or "").split("\n")
            summary = next(
                (ln.strip() for ln in lines
                 if ln.strip() and ln.strip() != "[Agent会话通知]"),
                "Agent会话通知",
            )
            bubble_text = f"[Agent会话通知]\n{summary}\nchat_id={chat_id}"
            await push_append(session_id, bubble_text, sticky=True)
            return "气泡✅"
        except Exception as e:  # noqa: BLE001
            logger.debug("agent-tools 通知气泡投递失败: %s", e)
            return f"气泡❌({type(e).__name__})"

    async def _deliver(self, key: tuple, acc: _NoticeAccumulator,
                       batch: list) -> bool:
        """聚合文本一口气投出。True=投出（含真失败放弃）；False=busy 重试。"""
        try:
            from .submit import _submit_turn, get_workspace
            from .messenger import run_wake
        except ImportError:  # 兼容直接导入
            from submit import _submit_turn, get_workspace
            from messenger import run_wake

        wake_agent_id, wake_user_id, wake_session_id, wake_channel = key
        text = self._join_notice_text([p.text for p in batch])
        # 投递前存活复查（复审 C-M2：撤回落在渲染后→投递 await 窗口）
        if not all(p.is_alive() for p in batch):
            logger.info("通知撤回生效于投递窗口（%d 条丢弃）", len(batch))
            return True  # 已取消批次自然消失

        # 主会话删除出口（v6 §3.5）：投递前连续 3 次确认 wake chat 不存在
        # → 物理移除注册关系 + 擦 meta（防 _submit_turn 自动重建已删会话）
        state = self._poll_state.setdefault(key, _PollState())
        gone, state.wake_miss_count = await _wake_chat_gone(
            wake_agent_id, wake_session_id, wake_channel, wake_user_id,
            get_workspace(wake_agent_id), state.wake_miss_count,
        )
        if gone:
            manager = get_manager()
            # batch 里所有 record 的 wake 四元组都等于 key → 全部移除
            for p in batch:
                cid = p.record.target_chat_id
                manager.remove_notice(cid)
                self.reset_poll_state(cid)
                try:
                    await self._erase_notice_meta(p.record)
                except Exception:  # noqa: BLE001
                    logger.warning("主会话删除出口擦 meta 失败（chat=%s）",
                                   cid[:8], exc_info=True)
            logger.info("注册关系移除：主会话已删除（wake=%s）",
                        wake_session_id[:30])
            return True

        workspace = get_workspace(wake_agent_id)
        if workspace is None:
            # 决策 5：workspace 未就绪/卸载 → 忙等放回队首，不丢弃（v6）
            logger.info("唤醒目标 workspace 暂不可用（agent=%s），忙等重试",
                        wake_agent_id)
            return False

        if wake_channel == "console":
            # 双投递②先行：唤醒父会话（busy 时不发气泡——process-tools
            # 同款语义「唤醒成功才发气泡」，防 busy 重试反复刷屏）
            try:
                result = await _submit_turn(
                    workspace, wake_session_id, wake_user_id, "console", text,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("唤醒提交异常：%r", exc)
                # 真失败：尽力发气泡（通知文本至少可见），不重试
                await self._push_bubble(wake_agent_id, wake_session_id, text)
                return True  # 真失败不重试
            if not result.is_new_run:
                return False  # 父会话忙 → flusher 忙等重试无上限（不发气泡）
            # 双投递①：唤醒成功后才发气泡
            await self._push_bubble(wake_agent_id, wake_session_id, text)
            await workspace.task_tracker.detach_subscriber(
                result.chat_id, result.queue,
            )
            logger.info("通知已投出：唤醒 %s（%d 条聚合）",
                        wake_session_id[:30], len(batch))
            return True

        # 非 console：信使路由（in-process 直调）
        result = await run_wake(
            workspace, channel=wake_channel, user_id=wake_user_id,
            session_id=wake_session_id, text=text,
        )
        if result.get("busy"):
            return False  # 忙等重试
        if not result.get("ok"):
            logger.warning("信使投递失败：%s", result.get("error"))
        return True  # ok/真失败批次自然消失


# ── 模块级单例 ────────────────────────────────────────────

_notifier: Optional[AgentToolsNotifier] = None


def get_notifier() -> AgentToolsNotifier:
    """获取通知单例（首次调用时创建）。"""
    global _notifier
    if _notifier is None:
        _notifier = AgentToolsNotifier()
    return _notifier


def reset_notifier() -> None:
    """测试钩子：清空单例与累积器（conftest autouse fixture 用）。"""
    global _notifier
    _notifier = None
    try:
        from .messenger import reset_gates
    except ImportError:  # 兼容 pytest 直接以项目根导入
        from messenger import reset_gates

    reset_gates()
