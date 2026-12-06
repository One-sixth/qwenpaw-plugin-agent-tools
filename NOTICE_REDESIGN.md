# Notice 机制改进方案（定稿 v6 · 待实施）

> 状态：作者逐项拍板 + 五轮对抗复审。v1→v2 修四条架构级 HIGH；v2→v3 修三条文档层阻断；v3→v4 修 API 写错 + 状态机细节；v4→v5 修 turn_id 闸字段归属/取值/签名；v5→v6 修陈旧 finished_at 误挡人工启停 + 文档瑕疵。
> **v6 已把设计层所有判断定死，无"实施时确认/待定"项**（版本号除外，LOW）。测试断言按实施后实测维护，属测试维护动作、不构成设计未决。
> 作者压缩上下文后再推进实施。本文档是实施的唯一依据。挂起任务见 §5（不设计、不实施）。

## 修订记录（累积）

| 轮次 | 发现 | v6 定稿修法 |
|---|---|---|
| 一 | 共享轮询器误把 per-agent tracker 当全局 | §3.2 按 `target_agent_id` 分组各取一次后合并 |
| 一 | `completion_sent` 一次性闩锁挡住每轮通知 | §3.3 唯一闸；解锁双入口（回合身份相关） |
| 一 | `sweep_expired` 是第 4 条移除出口 | §3.5 明确跳过 notice 注册表 |
| 一 | 整键覆盖抹掉 notice 子键 | §3.9 读写双方 read-modify-write；擦除走 bucket.pop |
| 二 | 幂等闸置位时刻两种读法都坏 | §3.3 定死入队即置位；空正文不入队 |
| 二 | 删除判定未决、resolver 空结果歧义 | §3.5 定死 repo get_chat + 连续 3 次 + 异常忙等 |
| 二 | cancelled 字段删/留矛盾 | §3.1 磁盘不含、内存保留 |
| 二 | workspace-ready 回调未定死 | §3.7 定死 hook + 冷启动分支 |
| 三 | `round_started_at` 用 UTC naive，与本地 naive 的 finished_at 比较恒真 | §3.2/§3.3 改 `datetime.now()` 本地 naive，全文统一 |
| 三 | 回合起点无条件解锁与迟到终态相撞 → 漏发 | §3.3 闸改为按回合身份（turn_id）；解锁=标记"当前活跃回合"，防旧回合迟到 |
| 三 | wake chat 出口用 get_chat(chat_id) 但 NoticeRecord 无 wake_chat_id | §3.4/§3.5 改 `get_chat_id_by_session()`（manager.py:775） |
| 三 | `context.register_workspace_created_hook` 不在 SDK PluginContext 上 | §3.7 改 `context._api.register_workspace_created_hook(...)`（sdk.py:81） |
| 三 | 冷启动 hook 引用错 | §3.7 改 `multi_agent_manager.py:404-411, 499` |
| 三 | `seen_running` idle 分支未复位，入口①一次性锁 | §3.2 idle 分支补 `seen_running=False` |
| 三 | 测试清单漏 `test_notice_reregister_after_delivery` | §5 补为第 12 个 |
| 三 | "无未决项"与"先跑基线再决定"冲突 | §5 改措辞；§3.3 异常分支也传 completed；锚点修正 |
| 四 | `fired_turn_id` 存放位置自相矛盾（轮询状态 vs NoticeRecord） | §3.1 定死为 NoticeRecord 字段；§3.3 删"不新增字段" |
| 四 | 消费者/轮询器 turn_id 不同值 → 同轮双发 | §3.3 定死两者都取 `TurnRecord.started_at`，book=None 才回退 |
| 四 | `on_turn_finished` 扩展签名无默认值 | §3.3 定死 `turn_id: str \| None = None`，兼容 3 参调用点 |
| 四 | "先跑基线再决定"措辞残留 | 文档头定性为"测试维护动作，不构成设计未决" |
| 五 | 陈旧 finished_at 挡掉人工 WebUI 启停（有簿记会话第2轮起零通知） | §3.3 补位判定恢复回合归属比较 `finished_at >= round_started_at`；陈旧 turn 回退 round_started_at 作 turn_id |
| 五 | `turn_id=None` 语义与公式矛盾、`submit.py:250` 未升级 | §3.3 定死 None 分支语义；§6 步骤 3 要求两处调用点同源传 started_at |
| 五 | 文档 v4 残留标题、repo 方法名未点名 | 标题改 v6；§3.4 补 `get_chat_by_id`(`repo/base.py:48-53`) |

---

## 0. 范围与不变项

- 目标插件：`qwenpaw-plugin-agent-tools` v0.2.6，路径 `D:\Data\github_repo\qwenpaw-plugin-agent-tools`
- 宿主：QwenPaw 2.3.0+，源码 `D:\Software\miniconda3\envs\qwenpaw\Lib\site-packages\qwenpaw`
- **级联停止问题不碰**：作者自行决定发 issue 或绕过，本方案完全不涉及。
- 只改 notice 的：触发、持久化、恢复、清理、监视机制。
- 基线：`167 passed`（三轮复审实测），实施后须保持全绿 + 新增用例。
- **无未决项**（版本号除外，LOW）。

---

## 1. 背景与问题

### 1.1 问题 A：子 agent 意外停下时通知不发（bug，必修）

消费者路径 `cancelled_now=True` 时跳过终态 + notice（`submit.py:255-306`）；监视协程仅在注册时簿记缺失才启动（`tools/notice.py:112-117`）——消费者被取消后无触发路径。

### 1.2 问题 B：重启后通知关联丢失（需新增）

v0.1.8 只落身份账，notices 不持久化（`CHANGELOG.md:142` / `DESIGN.md:312`）。重启后重新注册走不通：restored record 无 turns（`turn=None`）+ tracker 新实例 idle → 守卫 `tools/notice.py:93-94` 拒绝注册；即使绕过，迁移门见不到 running，24h 超时放弃。

---

## 2. 拍板决策（8 项，不变）

| # | 决策点 | 结论 |
|---|---|---|
| 1 | idle 会话注册 | 允许注册，挂常驻轮询，等"启动后再停止"才触发（不立即投递） |
| 2 | 触发次数 | 选项 3：每轮启停都通知，同一轮只发一条 |
| 3 | 监视状态 | 统一报 `"completed"`（含消费者路径所有分支） |
| 4 | 命名空间 | `meta["agent_tools"]["notice"]` |
| 5 | 恢复投递时机 | 延迟到 workspace 就绪（忙等重试） |
| 6 | 卸载/重启致停 | 通知静默消失，注册关系保留 |
| 7 | 注册关系移除 | 仅：子会话删除／主会话删除／主动 cancel |
| 8 | 级联停止 | 完全不碰 |

---

## 3. 详细设计（v6 定稿）

### 3.1 数据模型：注册关系（持久） vs 投递状态（运行时）分离

```
磁盘 chats.json → meta["agent_tools"]["notice"]（长期保留）
    target_chat_id, target_agent_id, target_session_id
    wake_agent_id, wake_user_id, wake_session_id, wake_channel
    registered_at (ISO)
    ← 磁盘不含 cancelled（cancel = 物理擦除）

内存 NoticeRecord 字段（重启即清空，均加在 manager.py:145-146 的 NoticeRecord 上）：
    cancelled       : bool   保留；cancel 先置 True 供 is_alive()/在途复查，再物理移除
    completion_sent : bool   幂等闸；语义 = "已为 fired_turn_id 回合入队"
    fired_turn_id   : str | None   已入队的回合标识（turn.started_at ISO 串）；
                                  与 completion_sent 同对象（NoticeRecord），不放轮询状态
内存 per-target 轮询状态（重启即清空）：
    seen_running      : bool
    round_started_at  : datetime   本地 naive（datetime.now()），与 finished_at 同基准
```

时间口径全文统一：**本地 naive `datetime.now()`**（与项目既有约定一致，`manager.py:47` / `submit.py:292`）。

### 3.2 共享轮询器（per-agent 分组）

宿主事实（已抽验）：`TaskTracker` per-agent（`task_tracker.py:74`），每 workspace 各建一个（`workspace.py:199`）；`list_active_tasks()` async，只返回本 tracker 的 run_key（`:146-157`）；run_key = chat_id（`submit.py:156`）。

```
共享轮询器（每 3s，notifier 创建、manager.spawn_managed 托管）
  ├─ distinct target_agent_id 分组
  │    └─ 每组：await get_workspace(id).task_tracker.list_active_tasks()
  │            · workspace None → 本轮跳过该组，下轮重试（不视为删除）
  ├─ 合并为全局 running 集合
  └─ 对每个注册关系：
       · chat_id ∈ running 且 not seen_running
             → seen_running=True；round_started_at=datetime.now()
       · chat_id ∉ running 且 seen_running
             → §3.3 补位判定；判定后 seen_running=False（复位，防入口①一次性锁）
       · 删除扫描（§3.5）独立进行
```

成本：每涉及 agent 一次/3s，无僵尸协程。

已知边界（接受）：3s 采样间启停的短回合轮询器全程只见 idle → 由消费者路径覆盖（§3.3 入口② + 回合身份闸），不会因闸滞留漏通知。

### 3.3 双路触发、幂等与解锁（v6 定死）

两路都汇入 `on_turn_finished`（`notifier.py:132-154`）。**闸 = `completion_sent` + `fired_turn_id`**（两字段都在 `NoticeRecord` 上，见 §3.1）：

- `on_turn_finished(chat_id, status, text, turn_id=None)`——扩展签名，`turn_id: str | None = None`（默认值定死）。**`None` 语义定死（单一分支，无歧义）**：`None` = 无回合身份 → 闸退化为旧 bool 语义 `if record.completion_sent: return False`（兼容无法提供 turn_id 的调用点，如 `notifier.py:211` 与测试直调）。非 `None` 才启用 turn_id 归属判定。
- **turn_id 唯一来源定死**：两路都取**同一个 `TurnRecord.started_at` 的 ISO 串**——消费者路径的两处调用（`submit.py:250` 异常分支、`submit.py:301` 终态分支）**都传 `turn.started_at.isoformat()`**（同源，防异常分支漏发）；轮询器补位传 `book.latest_turn.started_at.isoformat()`（`book` 非空时）。仅 `book=None`（重启恢复/无簿记，无消费者 turn）才回退 `round_started_at.isoformat()`——此时无消费者路径，无需去重。**绝不出现"同一轮两路 turn_id 不同"**（防双发）。
- 闸逻辑（定死公式，与上面 prose 一致）：
  ```
  if record.completion_sent and (turn_id is None or record.fired_turn_id == turn_id):
      return False
  record.completion_sent = True; record.fired_turn_id = turn_id; 入队
  ```
  旧回合迟到终态（turn_id 不同）不被误吞，同一回合重复触发（turn_id 相同）被挡；`None` 调用点按旧 bool 幂等。

置位时刻：**入队即置位**（保留 `notifier.py:142`）。忙等无上限（`:284-285`），"投出后置位"会产生通知风暴。

**空正文**：轮询器补位先 `locate_chat(cid)` 拿 `_Loc`（`utils.py:395-452`）→ `get_workspace(loc.agent_id)` → `read_latest_turn_body`（`session_reader.py:202-214`，先例 `notifier.py:195-204`）；正文非空才 `on_turn_finished`，空则下 tick 重试（闸未置位）。

**补位判定**：

```
book = loc.book                       # 可能 None（重启恢复/无簿记）
turn = book.latest_turn if book and book.turns else None
# 回合归属判定：finished_at 必须属于本轮（>= 轮询器见 running 的时刻）
if turn and turn.finished_at is not None and turn.finished_at >= round_started_at:
    跳过                              # 消费者已为本轮写终态，它自己会调 on_turn_finished
else:
    # turn 不存在，或 finished_at 是上一轮的陈旧值（人工 WebUI 启停不追加 TurnRecord）
    # → 视为无本轮 turn，turn_id 回退 round_started_at，走补位
    turn_id = (turn.started_at.isoformat()
               if turn and turn.finished_at is None      # 慢正文：当前 turn 还没写 finished_at
               else round_started_at.isoformat())         # 无 turn / 陈旧 turn
    if not (record.completion_sent and record.fired_turn_id == turn_id):
        读正文 → 非空则 on_turn_finished("completed", 正文, turn_id)
```

`book=None` → `turn=None` → `finished_at` 视为缺失 → 直接补位（turn_id 取 round_started_at）。慢正文读取场景（`submit.py:283 await` 未写完 `finished_at`）轮询器用同一个 `turn.started_at` 作 turn_id，与随后消费者的 turn_id 相同 → 同轮第二次被闸挡住，不双发。

**解锁双入口**（turn_id 闸下无需清 completion_sent）：

- 入口①：轮询器见 chat 重新出现在 running（`seen_running` False→True）——仅更新 `round_started_at`
- 入口②：消费者回合起点（`consume_and_track` 开始，`submit.py:198`）——turn_id 自然区分新旧回合

已知边界（接受）：**短回合 + 消费者被取消**（`submit.py:238-240` 不写终态、不发通知）时，轮询器全程未见 running（`seen_running=False`，§3.2 判定分支根本不进补位）→ 无触发。此支为已知未覆盖边界，v6 接受（消费者被取消 = 宿主 shutdown/插件卸载场景，通知本就应静默，见决策 6）。

**统一 completed（决策 3）**：消费者路径的 `on_turn_finished` 调用（`submit.py:250, 301-303`）一律传 `"completed"`；补位路径也传 `"completed"`。`build_notice_text` 的 failed/cancelled 分支（`notifier.py:99-105`）不再被 notice 使用，`last_error` 呈现是可接受退化（作者拍板）。

### 3.4 投递与忙等（决策 5）

- `workspace is None`（agent 未加载/卸载）→ 忙等放回队首，不丢弃（改 `notifier.py:315-318`）
- session busy → 沿用现有忙等
- 注册期目标 workspace None → 明确报错（`tools/notice.py:81-83` 保留）；投递期唤醒 workspace None → 忙等（语义不同）
- wake chat 存在性：`NoticeRecord` 无 wake_chat_id，用 `chat_manager.get_chat_id_by_session(wake_session_id, wake_channel, wake_user_id)`（`manager.py:775-780`）拿 chat_id，再查存在性；唤醒 workspace None 时从 `load_config().agents.profiles[wake_agent_id].workspace_dir` 直接构造 `JsonChatRepository`（`json_repo.py:19`，照 `resolver.py:48-51` 的 `JsonChatRepository(Path(...) / "chats.json")`）用 `get_chat_by_id(session_id, user_id, channel)`（`repo/base.py:48-53`）读（避免循环依赖）

### 3.5 清理路径（定死，仅三条）

| 出口 | 判定 | 动作 |
|---|---|---|
| 子会话删除 | `target_agent_id` 的 workspace `chat_manager.get_chat(cid)`（`manager.py:132` → `repo/base.py:33`，不走 resolver 过滤）连续 3 次（间隔 3s）返回 None，且显式 `repo.load()` 成功、`repo.path.exists()`、`cf.chats` 非空 catalog → 确认删除；异常/不可用 → 未知→忙等，绝不擦 | 移除 + 擦磁盘 notice 子键 |
| 主会话删除 | 投递前用 `get_chat_id_by_session()`（§3.4）拿 wake chat_id，同 3 次规则确认不存在 | 移除 + 擦磁盘 notice 子键 |
| 主动 cancel | `notice(cancel=True)` → `notifier.cancel()` 置 `cancelled=True` + 撤在途 → `manager.notice_records.pop(cid)` 物理移除 → 擦磁盘 notice 子键（三步同序） | — |

`sweep_expired`（`manager.py:349-355`）跳过 notice 注册表（原 TTL 删除是第 4 出口，冲突决策 7）。`registered_at` 仅审计。K=3 定死。

### 3.6 卸载 / 重启语义（托管归属定死）

- 轮询器由 **notifier 创建**，走 `manager.spawn_managed()`（`manager.py:170-176`）→ SDK `ResourceScope.task`（`plugins/resources.py:160-187`）自动取消。
- flusher 已托管（`notifier.py:261-263`）；**删除 `plugin.py:136-141` 手动 cancel flusher 旧代码**。
- `_shutdown_tasks`（`plugin.py:120-145`）只对 `background_tasks` 与 queue flusher 的未托管任务 `cancel()` 后 `await asyncio.gather(*tasks, return_exceptions=True)` 再 `reset_manager()`；托管任务收尾由 `ResourceScope.close`（defer LIFO，`:233-245`）保证。
- 约束：`manager.resources` 先注入（`plugin.py:115`）再挂恢复轮询器；轮询器不可在构造期（`:114`）启动。
- 卸载/重启致停静默；磁盘注册保留，恢复后等下一次 running→idle。

### 3.7 恢复入口（hook 定死）

`plugin._activate` 调 `restore_notices_from_chats`：扫 enabled agent chats.json 还原 `NoticeRecord` 注册进 manager，恢复后不投递只挂轮询器。

- 扫盘吞异常 + WARNING + 失败清单，**绝不外抛**（loader 中 on_activate 异常会 propagate 回滚插件，`loader.py:5571-5579`；回滚在 `:5366+`）
- 注册 hook：`context._api.register_workspace_created_hook("agent_tools_notice_restore", cb, reload_safe=True)`（方法在 `PluginApi`，`api.py:1444-1449`；`PluginContext` 只有私有 `_api`，`sdk.py:81`）；回调里重试失败清单
- 冷启动已有 workspace 走 `_fire_workspace_created_hooks`（`multi_agent_manager.py:404-411, 499`），`reload_safe=True` hook 在全量集合里（`registry.py:698-710`），行为上覆盖
- workspace 未就绪轮询器忙等（§3.2）；`registered_at` 取磁盘原值仅审计

### 3.8 注册入口改造

`tools/notice.py`：

- 删 `:91-94` 两处终态/idle 守卫
- `:68-71` 前置幂等检查改为"只要未取消就回幂等文案"（不再看 completion_sent，因每轮都通知）
- `:81-83` workspace None 拒绝：保留（注册期语义）
- 改为：只要 `locate_chat` 定位到 chat 且 workspace 就绪，就正常注册 + 写磁盘 + 挂轮询器（不立即投递）
- 文案沿用 5 句体系

### 3.9 meta 写入契约

`meta["agent_tools"]` 下共存 spawn 身份与 notice 子键，**写入与擦除都 read-modify-write 保留兄弟键**：

```
写入：async with chat_manager._lock:
        existing = await _repo.get_chat(cid); meta = dict(existing.meta or {})
        bucket = dict(meta.get("agent_tools") or {})
        bucket.update(<自己字段>); meta["agent_tools"] = bucket
        model_copy + upsert_chat
擦除：同锁内 bucket.pop("notice", None)，保留 spawn 身份
```

禁止 `meta["agent_tools"] = <新 dict>` 整键覆盖与 `meta.pop("agent_tools")` 整键删除。往返测试：先 notice 后 spawn 再恢复两边都在；擦除后 spawn 仍在。

---

## 4. 挂起任务（本轮不设计、不实施）

作者要求记录两项，日后单独研究：

### 4.1 `agent_tools_communicate` 新增 action=`new`
目标 agent 下开全新会话。需研究：与 spawn 边界、chat_id 返回形态、注册关系是否继承。

### 4.2 `agent_tools_communicate` 新增 action=`compact`
对目标会话执行上下文压缩。需研究：宿主入口、等待完成、chat_id 变化、与 context_read 联动。

> 与本方案解耦，不得顺手实现。实施后 `git diff --name-only` 守住 `tools/communicate.py` 与 `schemas.py`。

---

## 5. 测试计划（待实施阶段执行）

基线 167 全绿。**12 个现有测试需维护**（前 6 个语义直接推翻必改，后 6 个为兼容性核对——实施后按 v6 语义跑基线，仅更新确实变红的断言；这是测试维护动作，不构成设计未决）：

| 测试 | 失效原因 |
|---|---|
| `test_notice_already_terminal`（test_notice_wait.py:147） | idle+terminal 不再拒绝注册 |
| `test_notice_single_idle_no_turn`（test_multi_chat_id.py:525） | turn=None+idle 不再拒绝注册 |
| `test_notice_single_terminal_exact`（test_multi_chat_id.py:381） | 终态守卫删除 |
| `test_notice_cancel`（test_notice_wait.py:165） | cancel 后物理移除，get_notice 返回 None |
| `test_notice_multi_cancel`（test_multi_chat_id.py:181） | 同上 |
| `test_notice_registry`（test_manager.py:99） | TTL 不再删 notice 记录 |
| `test_notice_register_success`（test_notice_wait.py:117） | cancelled 字段保留，断言按实测更新 |
| `test_notice_reregister_after_delivery`（test_regression_fixes.py:855） | 注册关系长期保留，r1/r2 语义变化 |
| `test_notice_wired_to_consumer_terminal`（test_regression_fixes.py:55） | completion_sent 语义变化，按实测更新 |
| `test_consumer_failed_terminal_also_notifies`（:98） | 同上 |
| `test_consumer_exception_triggers_notice`（:337） | 同上 |
| `test_consumer_task_cancel_never_writes_terminal`（:689） | 同上 |

新增约 15~20 用例（以下为固定清单，实施时按此写测试）：

| 组 | 用例 |
|---|---|
| 重启恢复 | 恢复后不立即投递；重新 running→idle 才触发；扫盘异常不冒泡、hook 重试成功；**恢复注册后连续两轮人工启停都收到通知** |
| 每轮通知 | 第 1 轮投出；新回合 turn_id 不同→第 2 轮再投；第二轮 3s 内完成也收到；同一轮只一条；**旧回合迟到终态不吞新回合通知** |
| 双路互斥 | 消费者已写终态时跳过；消费者缺失时补位；补位正文为空下 tick 重试且不重复；**慢正文读取（消费者 await 读正文期间轮询器补位）不双发——两路 turn_id 同源**；**有簿记会话人工 WebUI 启停（旧 finished_at 陈旧）仍收到通知** |
| 持久化 | meta 字段完整；spawn/notice 共存往返；擦除后 spawn 仍在；三条移除出口；sweep 不删 |
| 跨 agent | 两 agent 各有 running，分组取 tracker 后合并 |
| 忙等 | workspace None 不丢弃、就绪后投出；chat 真删（3 次 get_chat=None）才移除；load 失败不误擦；wake chat 用 get_chat_id_by_session 定位 |
| 静默 | 卸载/重启不投递不触发；cancel 后 await 收尾再 reset；时间基准一致（本地 naive） |

环境：`D:\Software\miniconda3\envs\qwenpaw\python.exe -m pytest tests/ -q`（`PYTHONIOENCODING=utf-8`）。

---

## 6. 实施顺序（上下文压缩后推进）

**原子单元（一次性完成、一次性跑测试，不可拆）**：

1. `persistence.py`：notice 读写（§3.9）+ `restore_notices_from_chats`（吞异常 + hook 重试）
2. `manager.py`：`NoticeRecord` 新增 `fired_turn_id: str | None` 字段（与 completion_sent 同对象）；`sweep_expired` 跳过 notice；三条移除出口
3. `notifier.py`：共享轮询器（per-agent、spawn_managed）；`on_turn_finished(chat_id, status, text, turn_id=None)` 扩展签名（默认值 None 仅供无需回合身份的调用点：`notifier.py:211` 与测试直调；`submit.py:250`/`:301` 按下一行改为 4 参）；闸按 turn_id；空正文不入队；workspace 忙等；统一 completed
   - 配套：`submit.py:250`（异常分支）与 `submit.py:301`（终态分支）**都**传 `turn.started_at.isoformat()`；轮询器补位传 `book.latest_turn.started_at.isoformat()`（book=None 才回退 round_started_at）
4. `tools/notice.py`：删守卫、idle 注册；cancel 擦 meta
5. `plugin.py`：`_activate` 挂恢复 + `context._api` hook；`_shutdown_tasks` 删旧手动 cancel、改 await 收尾

**收尾**：

6. 测试（12 个旧断言 + 15~20 新增）+ 快照 + 热装验收
7. CHANGELOG / MEMORY / DESIGN 同步（版本号待定，LOW）
