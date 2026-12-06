# -*- coding: utf-8 -*-
"""notice v6 改造新用例：六轮复审缺陷防复发 + 新能力验收。

覆盖：每轮通知（turn_id 闸）/ 同轮双发 / 陈旧 finished_at 人工启停 /
跨 agent 分组 / workspace 忙等 / meta read-modify-write / 恢复吞异常 /
TTL 不删 / 三条移除出口（含 3 次判定）/ 统一 completed。
"""

import asyncio
from datetime import datetime, timedelta

import notifier as notifier_mod
import persistence as persistence_mod
import tools.notice as notice_mod
from helpers import MockTracker, MockWorkspace, make_turn

from manager import NoticeRecord, TurnRecord, get_manager
from notifier import _PollState, get_notifier


# ── 基座 ────────────────────────────────────────────────────

def _reg(cid="chat-v6", agent="child", wake="parent", **kw):
    """注册一条 notice 并返回 record（不写磁盘，测试内存态）。"""
    rec = NoticeRecord(
        target_chat_id=cid, target_agent_id=agent,
        target_session_id="sub-v6", wake_agent_id=wake,
        wake_user_id="u", wake_session_id="ps", wake_channel="console",
        **kw,
    )
    get_manager().register_notice(rec)
    return rec


def _book(cid="chat-v6", agent="child", turns=None):
    return get_manager().inject_spawn_record(
        cid, agent_id=agent, session_id="sub-v6",
        user_id="u", channel="console", turns=turns or [],
    )


def _loc(book, cid="chat-v6"):
    return type("Loc", (), {
        "agent_id": book.agent_id, "session_id": book.session_id,
        "user_id": book.user_id, "channel": book.channel,
        "chat_id": cid, "book": book,
    })()


def _acc_texts():
    """当前所有累积器里的通知正文（扁平）。"""
    return [
        p.text for a in get_notifier()._accumulators.values() for p in a.items
    ]


# ── 幂等闸 / 每轮通知 ───────────────────────────────────────

def test_turn_id_gate_same_round_only_one():
    """同一轮（同 turn_id）只入队一条；不同 turn_id 再放行（决策 2）。"""
    rec = _reg()
    ntf = get_notifier()

    async def _body():
        assert ntf.on_turn_finished("chat-v6", "completed", "R1", "t1") is True
        assert ntf.on_turn_finished("chat-v6", "completed", "R1-dup", "t1") is False
        assert len(_acc_texts()) == 1
        assert rec.fired_turn_id == "t1"
        # 新一轮：turn_id 不同 → 放行
        assert ntf.on_turn_finished("chat-v6", "completed", "R2", "t2") is True
        assert len(_acc_texts()) == 2
        assert rec.fired_turn_id == "t2"

    asyncio.run(_body())


def test_turn_id_gate_none_degrades_to_bool():
    """turn_id=None 退化为旧 bool 语义（兼容 3 参调用点）。"""
    rec = _reg()
    ntf = get_notifier()

    async def _body():
        assert ntf.on_turn_finished("chat-v6", "completed", "R1") is True
        assert ntf.on_turn_finished("chat-v6", "completed", "R1-dup") is False
        assert rec.fired_turn_id is None

    asyncio.run(_body())


def test_stale_turn_late_terminal_not_swallow_new_round():
    """旧回合迟到终态（turn_id 不同）不吞新回合通知（第四轮 HIGH）。"""
    rec = _reg()
    ntf = get_notifier()

    async def _body():
        assert ntf.on_turn_finished("chat-v6", "completed", "R1", "t1") is True
        # 新回合已开（t2），但旧回合 t1 的迟到终态到达 → 不覆盖
        assert ntf.on_turn_finished("chat-v6", "completed", "t1-late", "t1") is False
        assert ntf.on_turn_finished("chat-v6", "completed", "R2", "t2") is True
        assert any("R2" in t for t in _acc_texts())

    asyncio.run(_body())


def test_consumer_calls_pass_completed_literal():
    """决策 3：消费者两处调用点的 status 实参都是 "completed" 字面量。

    用 AST 精确检查（复审 M2：原版 src.count('"completed",') >= 2 脆弱，
    某个调用点改回 turn.status 也不会红）。
    """
    import ast
    import inspect
    import submit as submit_mod

    tree = ast.parse(inspect.getsource(submit_mod.consume_and_track))
    found = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "on_turn_finished"
                and len(node.args) >= 2):
            status_arg = node.args[1]
            found.append(
                isinstance(status_arg, ast.Constant)
                and status_arg.value == "completed"
            )
    assert len(found) == 2, f"期望 2 处 on_turn_finished 调用，实际 {len(found)}"
    assert all(found), f"有调用点未传 'completed' 字面量：{found}"

    # 行为侧：传 completed 的文本渲染为「状态：completed」
    _reg()

    async def _body():
        get_notifier().on_turn_finished("chat-v6", "completed", "结果", "t1")

    asyncio.run(_body())
    assert any("状态：completed" in t for t in _acc_texts())


# ── 轮询器：running→idle 补位 ───────────────────────────────

def test_poll_one_running_to_idle_triggers(monkeypatch):
    """轮询器见 running→idle 后补位读正文触发（completed）。"""
    book = _book(turns=[make_turn(status="running")])
    rec = _reg()
    ws = MockWorkspace(agent_id="child")

    monkeypatch.setattr(notifier_mod, "get_workspace", lambda aid: ws)
    monkeypatch.setattr(notifier_mod, "locate_chat", _fake_loc(book))
    import session_reader
    async def _body(w, record):
        return "补位正文"
    monkeypatch.setattr(session_reader, "read_latest_turn_body", _body)

    # 设置轮询状态为「已见 running」（下一 tick 见 idle → 走补位）
    get_notifier()._poll_state["chat-v6"] = _PollState(
        seen_running=True,
        round_started_at=datetime.now() - timedelta(seconds=1),
    )

    async def _trigger():
        # running 集合不含本 chat → 触发 running→idle 迁移补位
        await get_notifier()._poll_one(rec, {"other-chat"})

    asyncio.run(_trigger())
    assert any("补位正文" in t for t in _acc_texts())
    assert rec.fired_turn_id is not None


def test_poll_one_fresh_finished_at_skips(monkeypatch):
    """消费者已为本轮写终态（finished_at >= round_started_at）→ 轮询器跳过。

    真调 _poll_one：哨兵正文若被读入队即失败（防「自证测试」——
    复审 H1：原版只断言夹具值、被测分支从未执行）。
    """
    book = _book(turns=[make_turn(
        status="completed", finished=datetime.now(),
    )])
    rec = _reg()
    ws = MockWorkspace(agent_id="child")
    monkeypatch.setattr(notifier_mod, "get_workspace", lambda aid: ws)
    monkeypatch.setattr(notifier_mod, "locate_chat", _fake_loc(book))
    import session_reader
    sentinel_called = []

    async def _sentinel(w, record):
        sentinel_called.append(True)
        return "不应入队的哨兵正文"

    monkeypatch.setattr(session_reader, "read_latest_turn_body", _sentinel)

    ntf = get_notifier()
    ntf._poll_state["chat-v6"] = _PollState(
        seen_running=True,
        round_started_at=datetime.now() - timedelta(seconds=5),
    )
    asyncio.run(ntf._poll_one(rec, set()))
    assert not sentinel_called       # 判定分支跳过，正文根本没读
    assert not rec.completion_sent
    assert len(_acc_texts()) == 0


def test_poll_one_stale_finished_at_manual_webui(monkeypatch):
    """陈旧 finished_at（人工 WebUI 启停不追加 TurnRecord）仍补位通知（第五轮）。"""
    stale = datetime.now() - timedelta(hours=1)
    book = _book(turns=[make_turn(
        status="completed", finished=stale, result_text="旧结果",
    )])
    _reg()
    ws = MockWorkspace(agent_id="child")
    monkeypatch.setattr(notifier_mod, "get_workspace", lambda aid: ws)
    monkeypatch.setattr(notifier_mod, "locate_chat", _fake_loc(book))

    import session_reader
    async def _body(w, record):
        return "人工启停后正文"
    monkeypatch.setattr(session_reader, "read_latest_turn_body", _body)

    ntf = get_notifier()
    ntf._poll_state["chat-v6"] = _PollState(
        seen_running=True,
        round_started_at=datetime.now() - timedelta(seconds=1),
    )
    asyncio.run(ntf._poll_one(get_manager().get_notice("chat-v6"), set()))
    assert any("人工启停后正文" in t for t in _acc_texts())


def test_poll_one_empty_body_no_enqueue(monkeypatch):
    """正文为空不入队（闸未置位，下 tick 重试）。"""
    book = _book(turns=[make_turn(status="running")])
    rec = _reg()
    monkeypatch.setattr(notifier_mod, "get_workspace",
                        lambda aid: MockWorkspace(agent_id="child"))
    monkeypatch.setattr(notifier_mod, "locate_chat", _fake_loc(book))
    import session_reader
    async def _empty(w, record):
        return ""
    monkeypatch.setattr(session_reader, "read_latest_turn_body", _empty)

    ntf = get_notifier()
    ntf._poll_state["chat-v6"] = _PollState(
        seen_running=True,
        round_started_at=datetime.now() - timedelta(seconds=1),
    )
    asyncio.run(ntf._poll_one(rec, set()))
    assert not rec.completion_sent
    assert len(_acc_texts()) == 0


def test_poll_idle_resets_seen_running(monkeypatch):
    """idle 分支复位 seen_running（第三轮 MEDIUM 防复发）。

    真调 _poll_one（复审 H2：原版 x=False; assert x is False 纯自证）。
    """
    rec = _reg()
    ws = MockWorkspace(agent_id="child")
    monkeypatch.setattr(notifier_mod, "get_workspace", lambda aid: ws)
    # locate 返回 None → _poll_one 在补位判定前就返回，但 seen_running 已复位
    async def _none(cid):
        return None
    monkeypatch.setattr(notifier_mod, "locate_chat", _none)

    ntf = get_notifier()
    st = _PollState(seen_running=True,
                    round_started_at=datetime.now() - timedelta(seconds=1))
    ntf._poll_state["chat-v6"] = st
    asyncio.run(ntf._poll_one(rec, set()))   # cid 不在 running → idle 迁移分支
    assert ntf._poll_state["chat-v6"].seen_running is False


# ── 跨 agent 分组（H1 防复发） ──────────────────────────────

def test_poller_groups_by_agent(monkeypatch):
    """多 target_agent_id 时逐组取 tracker 后合并（非全局单 tracker）。"""
    _reg("c-a", agent="agent-a")
    _reg("c-b", agent="agent-b")
    calls = []

    class _T(MockTracker):
        async def list_active_tasks(self):
            calls.append("called")
            return set()

    wa = MockWorkspace(agent_id="agent-a", task_tracker=_T())
    wb = MockWorkspace(agent_id="agent-b", task_tracker=_T())
    monkeypatch.setattr(notifier_mod, "get_workspace",
                        lambda aid: {"agent-a": wa, "agent-b": wb}.get(aid))

    async def _none(cid):
        return None   # _poll_one 早退，不碰宿主 resolver/session_reader
    monkeypatch.setattr(notifier_mod, "locate_chat", _none)

    async def _one_tick():
        # 真跑生产 _poller_loop 一整 tick（复审 H3：原版在测试里复刻逻辑、
        # 生产轮询器从未执行）。wait/sleep 3.2s 跑过 FLUSH_WINDOW 后 cancel。
        task = asyncio.create_task(get_notifier()._poller_loop())
        await asyncio.sleep(3.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_one_tick())
    assert calls == ["called", "called"]   # 两个 agent 各被查一次


# ── 忙等 / workspace None ────────────────────────────────────

def test_deliver_workspace_none_retries_not_drops(monkeypatch):
    """投递期 workspace None → 忙等（False），不丢弃（决策 5）。

    真调 _deliver（复审 M1：原版只读源码文本，逻辑改坏不会红）。
    """
    rec = _reg()
    acc = get_notifier()._get_or_create_acc(rec)
    batch = [__import__('notifier').PendingNotice(record=rec, text="待发")]

    async def _not_gone(*a, **k):
        return False, 0   # 绕过主会话删除出口，专测 workspace None
    monkeypatch.setattr(notifier_mod, "_wake_chat_gone", _not_gone)
    monkeypatch.setattr(notifier_mod, "get_workspace", lambda aid: None)

    async def _call():
        return await get_notifier()._deliver(
            ("default", "u", "ps", "console"), acc, batch,
        )

    result = asyncio.run(_call())
    assert result is False   # 忙等：flusher 会把 batch 放回队首
    assert len(acc.items) == 0   # 批次未被自动消费（由 flusher 放回）


# ── 持久化 / 恢复 ────────────────────────────────────────────

def test_notice_meta_keeps_spawn_siblings(monkeypatch):
    """notice 写入保留 spawn 身份兄弟键（H4 防复发）。"""
    saved = {}

    class _Repo:
        async def get_chat(self, cid):
            return type("C", (), {
                "meta": {"agent_tools": {"agent_id": "child", "depth": 1}},
                "model_copy": lambda self, update: type("C2", (), {
                    "meta": update["meta"], "updated_at": None,
                })(),
            })()

        async def upsert_chat(self, c):
            saved["meta"] = c.meta

    class _CM:
        _lock = asyncio.Lock()
        _repo = _Repo()

    ws = MockWorkspace(agent_id="child", chat_manager=_CM())
    rec = _reg()
    assert asyncio.run(persistence_mod.persist_notice_identity(ws, rec))
    bucket = saved["meta"]["agent_tools"]
    assert bucket["agent_id"] == "child"   # spawn 身份保留
    assert "notice" in bucket               # notice 子键写入


def test_erase_notice_meta_keeps_spawn(monkeypatch):
    """擦除只删 notice 子键，保留 spawn 身份。"""
    saved = {}

    class _Repo:
        async def get_chat(self, cid):
            return type("C", (), {
                "meta": {"agent_tools": {
                    "agent_id": "child",
                    "notice": {"target_chat_id": "chat-v6"},
                }},
                "model_copy": lambda self, update: type("C2", (), {
                    "meta": update["meta"], "updated_at": None,
                })(),
            })()

        async def upsert_chat(self, c):
            saved["meta"] = c.meta

    class _CM:
        _lock = asyncio.Lock()
        _repo = _Repo()

    ws = MockWorkspace(agent_id="child", chat_manager=_CM())
    assert asyncio.run(persistence_mod.erase_notice_identity(ws, "chat-v6"))
    bucket = saved["meta"]["agent_tools"]
    assert bucket["agent_id"] == "child"
    assert "notice" not in bucket


def test_spawn_write_keeps_notice_siblings():
    """先 notice 后 spawn 再恢复——两边字段都在（复审 HIGH-2 防复发）。"""
    saved = {}

    class _Repo:
        async def get_chat(self, cid):
            return type("C", (), {
                "meta": {"agent_tools": {
                    "notice": {"target_chat_id": "chat-v6"},
                }},
                "model_copy": lambda self, update: type("C2", (), {
                    "meta": update["meta"], "updated_at": None,
                })(),
            })()

        async def upsert_chat(self, c):
            saved["meta"] = c.meta

    class _CM:
        _lock = asyncio.Lock()
        _repo = _Repo()

    ws = MockWorkspace(agent_id="child", chat_manager=_CM())
    rec = _book("chat-v6", turns=[])
    assert asyncio.run(
        persistence_mod.persist_spawn_identity(ws, rec, "parent-chat")
    )
    bucket = saved["meta"]["agent_tools"]
    assert bucket["agent_id"] == "child"        # spawn 身份写入
    assert "notice" in bucket                    # notice 兄弟键保留（HIGH-2）


def test_wake_chat_gone_three_misses(monkeypatch):
    """主会话删除出口：连续 3 次查无 wake chat 才判删除（复审 HIGH-1）。"""
    calls = []

    class _Repo:
        async def load(self):
            return type("CF", (), {"chats": ["other-chat"]})()

        @property
        def path(self):
            return type("P", (), {"exists": lambda self: True})()

    class _CM:
        _repo = _Repo()

        async def get_chat_id_by_session(self, sid, channel, uid=None):
            calls.append((sid, channel, uid))
            return None   # 查无 wake chat

    ws = MockWorkspace(agent_id="default", chat_manager=_CM())
    args = ("default", "wake-session", "console", "default")
    gone, miss = asyncio.run(notifier_mod._wake_chat_gone(*args, ws, 0))
    assert (gone, miss) == (False, 1)
    gone, miss = asyncio.run(notifier_mod._wake_chat_gone(*args, ws, miss))
    assert (gone, miss) == (False, 2)
    gone, miss = asyncio.run(notifier_mod._wake_chat_gone(*args, ws, miss))
    assert (gone, miss) == (True, 3)   # 第 3 次确认删除
    assert calls and calls[0][0] == "wake-session"


def test_restore_swallows_load_config_error(monkeypatch):
    """恢复入口吞异常不外抛（宿主 on_activate 会 propagate 回滚）。"""
    def _bad_load():
        raise RuntimeError("config down")

    import qwenpaw.config.utils as cu
    monkeypatch.setattr(cu, "load_config", _bad_load)
    restored, failures = persistence_mod.restore_notices_from_chats()
    assert restored == 0 and failures == []   # 吞异常，不抛


def test_restore_from_chats_file(tmp_path, monkeypatch):
    """从 chats.json 还原注册关系（身份字段齐全，投递状态初值）。"""
    import json
    chats = {"chats": [{
        "id": "restored-1", "session_id": "sub-r", "user_id": "u",
        "channel": "console", "meta": {"agent_tools": {"notice": {
            "target_chat_id": "restored-1", "target_agent_id": "child",
            "target_session_id": "sub-r", "wake_agent_id": "parent",
            "wake_user_id": "u", "wake_session_id": "ps",
            "wake_channel": "console",
            "registered_at": datetime.now().isoformat(),
        }}}},
    ]}
    p = tmp_path / "chats.json"
    p.write_text(json.dumps(chats), encoding="utf-8")

    class _Profile:
        enabled = True
        workspace_dir = str(tmp_path)

    class _Cfg:
        agents = type("A", (), {"profiles": {"child": _Profile()}})()

    import qwenpaw.config.utils as cu
    monkeypatch.setattr(cu, "load_config", lambda: _Cfg())
    restored, failures = persistence_mod.restore_notices_from_chats()
    assert restored == 1 and failures == []
    rec = get_manager().get_notice("restored-1")
    assert rec is not None
    assert rec.wake_agent_id == "parent"
    assert rec.completion_sent is False and rec.fired_turn_id is None


# ── 清理出口 ─────────────────────────────────────────────────

def test_ttl_never_keeps_notice():
    """TTL 清理不删 notice（H3 防复发，决策 7）。"""
    rec = _reg()
    rec.registered_at = datetime.now() - timedelta(hours=48)
    rec.completion_sent = True
    get_manager().sweep_expired(ttl_hours=24)
    assert get_manager().get_notice("chat-v6") is rec


def test_cancel_physically_removes(monkeypatch):
    """主动 cancel 物理移除 + 擦 meta（三步同序）。"""
    rec = _reg()
    monkeypatch.setattr(notifier_mod, "get_workspace", lambda aid: None)
    removed = asyncio.run(get_notifier().cancel("chat-v6"))
    assert get_manager().get_notice("chat-v6") is None
    assert rec.cancelled is True
    assert removed == 0   # 无在途条目


def test_delete_exit_requires_three_misses(monkeypatch):
    """子会话删除出口：连续 3 次查无此 chat 才移除（防误擦）。"""
    rec = _reg()
    state = _PollState()

    class _Repo:
        async def load(self):
            # chat 需带 .id（删除扫描从 load 结果直接查，省一次 get_chat I/O）
            return type("CF", (), {"chats": [
                type("Chat", (), {"id": "other-chat"})(),
            ]})()

        @property
        def path(self):
            return type("P", (), {"exists": lambda self: True})()

    class _CM:
        _repo = _Repo()
        calls = 0

    ws = MockWorkspace(agent_id="child", chat_manager=_CM())
    monkeypatch.setattr(notifier_mod, "get_workspace", lambda aid: ws)
    monkeypatch.setattr("persistence.erase_notice_identity",
                        _async_true, raising=False)

    asyncio.run(get_notifier()._check_target_deleted(rec, state))
    assert state.miss_count == 1
    assert get_manager().get_notice("chat-v6") is rec   # 第 1 次不删
    asyncio.run(get_notifier()._check_target_deleted(rec, state))
    assert state.miss_count == 2
    assert get_manager().get_notice("chat-v6") is rec   # 第 2 次不删
    asyncio.run(get_notifier()._check_target_deleted(rec, state))
    assert get_manager().get_notice("chat-v6") is None  # 第 3 次移除


def test_delete_exit_repo_unavailable_no_erase(monkeypatch):
    """repo.load 失败 → 未知 → 不误擦（K 次不累积）。"""
    rec = _reg()
    state = _PollState()

    class _Repo:
        async def load(self):
            raise RuntimeError("repo down")

    class _CM:
        _repo = _Repo()

    ws = MockWorkspace(agent_id="child", chat_manager=_CM())
    monkeypatch.setattr(notifier_mod, "get_workspace", lambda aid: ws)
    asyncio.run(get_notifier()._check_target_deleted(rec, state))
    assert state.miss_count == 0
    assert get_manager().get_notice("chat-v6") is rec


# ── helpers ──────────────────────────────────────────────────

def _fake_loc(book, cid="chat-v6"):
    async def _loc(cid_):
        return _loc_obj(book, cid)
    return _loc


def _loc_obj(book, cid="chat-v6"):
    return type("Loc", (), {
        "agent_id": book.agent_id, "session_id": book.session_id,
        "user_id": book.user_id, "channel": book.channel,
        "chat_id": cid, "book": book,
    })()


async def _async_true(*a, **k):
    return True
