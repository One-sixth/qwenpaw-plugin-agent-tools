# 更新日志

## v0.2.14（2026-12-20）

前端气泡探测降频 + 后台休眠，降低前端对后端的轮询请求量。

- **降频**：`frontend/index.js` 的 `PROBE_INTERVAL_MS` 由 1000ms 改为 6000ms。气泡在宿主 `console_push_store` 存活 60s，6s 轮询在存活窗内有 10 次机会、不会漏消息。两插件合计轮询频率由约 2.4 次/s 降到约 0.73 次/s（宿主自身 2.5s 轮询 0.4 + 两插件各 6s）。
- **后台休眠**：新增 `visibilitychange` 监听——页面切到后台（`document.hidden`）时 `stopProbe()` 清定时器（零请求），回前台立即补探一次并恢复定时。原 `setInterval` 改为可控启停 `startProbe/stopProbe`（幂等，反复切换不重复建定时器）。
- **未动**：气泡格式 `[Agent会话通知]`、`chat_id` 反查父会话、T1/T2 判据、两道安全闸、`reloadTriggered` 单次闸、sessionStorage 去重 key `qatBubbleProbeSeen`、SPA 标记——全部保留。后端无改动。
- **验证**：两路无上下文子代理复审（A 代码正确性 / B 运行时契约）均 PASS，无 HIGH/MEDIUM；节点语法检查、双文件 diff 对称、node:vm 定时器启停推演通过。实机：子会话完成通知投递成功、气泡 `chat_id` 经 resolver 反查为父会话 UUID（非子会话）、唤醒生效；internal-debug 探针实测前台约 0.79 次/s、后台 65s 内仅 0.18 次/s（出现 21s 大空白）、切回前台恢复 0.79 次/s。
- **已知边界**：气泡产生后页面在后台超过 60s，气泡被 TTL prune、前端补探拿不到、不触发刷新（通知仍经唤醒通道送达会话）——改动前同样存在，非本次引入。



## v0.2.13（2026-12-19）

可见区读取从「内存→json 两级回退」改为「**内存→transcript db→json 三级回退**」。

- **根因**：QwenPaw 2.3 起新会话由 DatabaseSession 持有、不落 `sessions/*.json`（实测当前会话无对应 json 文件，但 341 个老会话仍有）。`fetch_normalized_messages` 的 json 回退对新会话失效；而老会话的 agent 实例早随进程重启从 `_LIVE` 消失，内存也读不到——两端都缺一条可靠回退。
- **修复**：`session_reader.py` 新增中间级 `_from_transcript()`——走宿主公开 API `workspace.transcript_store.get_page(session_id, user_id, channel, before, limit)`，`before=page.next_before` 翻页至 `has_more=False`（200 页硬上限防死循环，游标不推进即停）。**关键时序（复审 M1/B-1 修复）**：宿主 `get_page` 是「页间最新在前、**页内时间正序**」两级结构，故按页收集 `pages[]` 后只 **prepend 页序列**（`for p in reversed(pages)`）、**页内保持宿主原序**，绝不整体 reverse 扁平列表（那样会倒转页内、正文错乱）。传 `max_bytes/max_content_blocks=sys.maxsize`（复审 M3）避免默认 40 blocks 把单条消息切成 fragment（metadata `qwenpaw_history_fragment` 会被 `classify_messages` 错判正文）。`get_page` 返回即 `qwenpaw.schemas.Message`，与 `classify_messages` 同形态、无需 `_from_state_dict` 解析。`_norm_deps()` 延迟 import 让 transcript 路径零依赖。json 级保留兼容但命中记 warning 留痕（择日废弃）。四个工具 `context_read/export/recv/wait` 共用此入口，均受益。
- **验证**：两路无上下文子代理复审（A 代码正确性 / B 宿主契约实测）首轮均抓出上述 M1/B-1 致命 bug——原实现整体 reverse 导致正文落在中间态自言自语、单页会话正文为空；作者实测确认后修复。6 新测试（命中压过 json / 页间 prepend 页内正序 / 最新轮 body 判定 / 空降级 / 异常降级 / 游标停滞）+ 14 原有全绿；qwenpaw 环境全量 231 passed。宿主内真机：读 `sub-f81812b4` 得 81 条消息、ordinal 0→80 单调、正文为"审计完成。以下是完整报告…"（正确）；抛错哨兵验证 transcript 命中时 json 路径零触碰。
- **复审第三轮建议修 A1/A2 已处理（2026-12-19）**：三轮复审双 PASS 后，把两条低优先级建议修一并做掉。A1：`classify_messages` 对未覆盖的宿主 `MessageType`（10 种中覆盖 6 种，function_call 系/mcp 系/progress/result 现网未触发）从静默跳过改为 `logger.warning` 留痕，不臆造映射——真机读 `sub-f81812b4` 81 条消息零 warning 误伤。A2：补 4 个 `caplog` 测试守护 S1 的三处提前 break warning（cap 跑满/has_more 无游标/游标停滞）+ A1 的 unknown_type warning；定点突变把 9 处 `logger.warning`→`logger.debug` 后 4 个测试全 RED、恢复后全绿。全量 235 passed（+4 新测试）。

- **文档**：DESIGN「消息历史」节改为三级回退说明；MEMORY 当前状态 + 主题同步。未 bump 版本（作者未要求发版）。


## v0.2.12（2026-12-17）

SDK 声明抬到 1.2.0；wait「取消友好文案」尝试后**撤回**（SDK 层送不到，见下）。

- **SDK 版本**：`plugin.json` 的 `sdk.version` 1.0.0 → 1.2.0（宿主 2.3.1 的 SDK 恰为 1.2.0），capabilities 保持 `["tools"]`（实际只用 PluginContext/ToolSpec/ToolResult，无需新增能力）。用宿主 `validate_sdk()` 实测 PASS。`README.md` 的 SDK 要求同步 1.2.0。`qwenpaw_version.min` 2.3.0 → 2.3.1（SDK 1.2.0 仅在 2.3.1+ 提供，低于此版本宿主加载会拒载），`README.md` 同步为 2.3.1+。
- **wait 取消尝试 → 撤回**：曾实现「宿主停止按钮 → 工具在轮询 await 点捕获 CancelledError → 返回『用户手动取消了 wait』友好文案」。四路无上下文复审 + 真实 SDK 流层实测确认**该文案物理上送不到用户**：工具调用必经 `sdk.py` 的 `_stream_tool → _managed_stream`，其 `produce()` 每次 yield 前检查 `asyncio.current_task().cancelling()`（sdk.py:390-391）即抛 CancelledError 丢弃结果事件；宿主停止 → consumer（invoke）取消 → finally `stop_task(producer)` → producer `cancelling()>0` → handler 即便捕获后返回 ToolResult 也被丢弃。裸 asyncio 实验（task.result() 拿到返回值）绕过 SDK 流层，给了错误信心——单测绿但真机无效。故**整体回退 wait.py / test_notice_wait.py 到改动前**；wait 保持原语义（超时不停止会话），宿主停止走默认取消行为，子会话不受影响。
- **官方「转入后台」按钮调研结论**：确实存在（前端 `useToolCallControl.ts` + `useBackgroundTaskWatcher.ts` + `toolCallsApi` 的 offload/kill），但属宿主 tool-call 生命周期治理，需 coordinator 登记条目、走内部 `/api/tool-calls/*`，**未在 SDK 27 个 capabilities 暴露**（实测 SDK_CAPABILITIES 长度 27）——插件无法声明「我的工具可 offload」。按作者决定不做（非"漏暴露"，是宿主不对插件开放的既有设计）。
- **验证**：撤回后全量测试无 failed；schema 快照一致。


## v0.2.11（2026-12-17）

Windows 下 spawn 子会话偶发 `PermissionError(13,'拒绝访问')` 的调用侧兜底（治标；上游根治 issue 已产出待发）。

- **根因**：QwenPaw 2.3.x 把 chat 元数据存为每 workspace 一份 `chats.json`，每次 CRUD 整文件 `os.replace` 原子替换；Windows 上目标文件被杀软/索引器/其他句柄攥住即抛 PermissionError（winerror 5/32/33）。宿主自带 `_replace_with_windows_retry` 但 `retry_windows_replace=True` 全项目仅 `config.py:4089` 一处启用，chat 存储路径裸奔。链路：`get_or_create_chat → upsert_chat → _save_sync → write_json_atomic → os.replace`。
- **修复**：`submit.py` 新增 `_get_or_create_chat_with_retry`——仅对占用类 PermissionError 短退避重试（0.05/0.10，对齐宿主节奏；`get_or_create_chat` 幂等故安全）；判据 winerror 5/32/33 优先、无 winerror 时 errno 13 兜底（避免只读介质/ACL 永久错误也被无效退避）；`_submit_turn` 的建 chat 改走它，communicate/notice 三条调用链一并受益。`tools/spawn.py` 提交失败处补 `exc_info=True`，traceback 不再丢失。
- **验证**：新增 6 条真测试（含退避 spy + 默认常量锁定 + winerror 白名单/反例）；定点突变 M3（去门）/M11（退避 no-op）/M12（常量改值）由逃逸转全 RED；两轮三路无上下文复审零 HIGH、零新增 MEDIUM；全量测试无 failed；schema 8 工具零漂移。
- **issue 草稿**：按官方 bug report 模板产出，中文正文 + 字段标题英文原文；路径一律占位符，三路复审确认事实/行号全对、敏感信息零命中、误导性 `get_sync_path_lock` 替代建议已删。问题已经独立实证（源码核对 + Windows `os.replace` 占用实验 + 端到端 `JsonChatRepository.save()` 复现），是否发送由作者决定。


## v0.2.10（2026-12-13）

recv 增强 + 内存态注册表安全修复 + runtime hook 注册位置修复 + 非 console 频道 channel 修复。

- **recv 增强**：返回首段恒为状态行「（最新轮状态：X条思考，Y条工具调用，Z条自言自语）」（独立段落显示在最前；工具只数真实 `tool_call`，避免 tool_call+tool_result 双计翻倍）。无正文且无自言自语时按目标会话状态分三档提示：非终态=原 `RECV_EMPTY`、completed=「已正常结束，但无任何自言自语和正文信息」、cancelled/failed=「可能已被意外停止」。终态取自 manager 簿记 `get_record(chat_id).status = latest_turn.status`（**不是** `task_tracker.get_status`——后者只返回 idle/running，中间版本误用导致终态提示永不触发，自查抓出并修）。`read_latest_turn_sections` 返回值从二元组扩为三元组（带 stats），`_do_recv` 兼容解包 2/3 元组（测试 fake 仍二元组）。schema/plugin.json 描述按作者要求保留原简洁版；DESIGN §3.9④ 同步。
- **注册表安全最小修复**：`_LIVE` key 从 session_id 单键改为身份四元组 `(agent_id,user_id,session_id,channel)`——PoC 实锤单键会串线（传 B 身份读到 A 的实时内存态）；session_id=`"default"` 哨兵三入口 fail-closed；缺项回落对齐读取侧（user=default/channel=console，复审 HIGH-8：不对称会让内存态静默失效）。两路复审抓 3 条假绿测试（stub 掉 get_agent / 短路掩盖 / 零覆盖 request 提取）均已改成真测试。user 为弱维度（本机 386 会话中 384 console、user 多为 default），不宜作安全边界，真正边界是 agent_id+session_id+祖先链。
- **runtime hook 注册位置**：从 `_activate` 移到 `register()`。根因=`register_runtime_hook` 登记的 startup hook 在加载事务 fire，`get_startup_hooks()` 返回快照；`_activate`（priority=100 startup hook）晚于本轮迭代，intent 永不投影到 workspace → 热装后 recv 运行中读不到（实机首测失败）。反事实探针实锤：挪回 `_activate` 后 load/reload 都不投影。补投影断言测试发现 TestHost 新建 workspace 由 workspace_created 补投影致假绿，已删，以真机为准。
- **非 console 频道 spawn**：`SpawnRecord.channel` 从父频道改为固定 `"console"`——实测所有子会话提交到 console channel、宿主存盘到 `sessions/console/`；父频道非 console 时读侧用父频道定位内存 key/磁盘文件会错位读不到。父 wake_channel/request_context 不动，不影响读其他频道父会话（后者走 resolver `spec.channel`）。
- **日志可见性**：hook 注册/注销失败 `logger.debug`→`warning`（静默降级必须可见）；`session_reader` 两处 `session_id[:30]` 加 `str(... or "")` 对称防御。
- **打包**：商店上传失败真因 = `Compress-Archive` 压扁子目录致两份 `__init__.py` casefold 重名触发宿主 Zip Slip 拒绝（非安全审核）；改 Python zipfile 逐 `git ls-files` 保留层级后热装通过。
- **验证**：宿主环境完整测试 219 passed；schema 快照一致；6 组定点突变（含 completed 措辞、channel 固定）验证新测试有牙；四路无上下文全面复审（代码逻辑/测试真实性/宿主契约/仓库卫生）零 HIGH 阻塞；多轮真机验收（运行中 recv/context_read 读实时内存态、状态行计数、三档终态提示、hook 自动投影）通过。



## 0.2.9（2026-12-12）

recv / context_read 运行中读内存态：子 agent 回复途中也能看到实时自言自语。

- **根因**：宿主 QwenPaw 整轮结束才一次性 `save_session_state`，运行中的会话文件全程为空——内部调试线程插桩实测：30s 会话在写盘前 3 次读均 nmsg=0，写盘后 0.26s 读立即见完整 9 条消息。旧版 recv/context_read 读磁盘，运行中必得「无正文可读」。
- **方案**：新增 runtime hook（`live_agents.py`）——`POST_AGENT_BUILD` 把 `ctx.agent` 按 session_id 注册进 `_LIVE`，`FINALLY` 注销（`ON_ERROR` 在 CancelledError 被跳过故不可用）；`fetch_normalized_messages` 内存命中优先——`agent.state.model_dump(mode="json")` 包成 `{"agent":{"state":raw}}` 喂 `_from_state_dict`（与磁盘 JSON 同结构，归一化与正文/monologue 判定零改动），未命中/空结果/异常三路回退磁盘。范围=recv + context_read 最新轮（可见区）；历史轮（负 idx→history DB）与 export 不受。FINALLY 对 skip-agent 的 `ctx.agent=None` 跳过注销，防误删同 session 正在运行的注册。
- **验证**：PoC（monkeypatch AgentBuilder.build + fetch）运行中 4 次读取全 src=MEM、消息 4→4→8→8 增长；单测 31 绿；两路无上下文对抗复审 + 抽验——测试路修 1 假绿测试（`{}` 被短路未触空结果回退分支）+ 2 零覆盖分支（hook 测试永久 skip→注入 stub+reload、异常回退补测），代码路修 MEDIUM-2（skip-agent FINALLY 误删）+ MEDIUM-1（降级可见性），LOW 两项未采纳。热装 v0.2.9 走 API active、hook intent 已 project 到 HookRegistry；两路终审（代码+真实 AgentState 端到端非 stub / 端到端实机）全过——运行中 4/10s 读到 E1 正文、16/23s 读到 E1 自言自语+E2 正文、终态 E1/E2 自言自语+E3 正文（对照修复前全程「无正文可读」）。
- **版本**：0.2.8 → 0.2.9。



## 0.2.8（2026-12-07）

前端伴生：原样套用 process-tools v0.8.0 的「通知气泡驱动自动刷新」（决策 19 从「观察后再定」升级为落地）。

- **背景**：notice 唤醒父会话落盘后 WebUI 不自动刷新，处理回复需手动刷新才可见。官方 QwenPaw 无主动刷新 API（前端桥只有 `chat.submit` 与 UI 槽），方案 A（改宿主 `ChatSessionInitializer` + 局部刷新）已否定——patch 够不到编译产物。锁定「整页 reload」为唯一手段，目标是减少无效刷新而非局部刷新。
- **后端气泡改造**（`notifier.py` `_push_bubble`）：签名 `(session_id, text)` → `(agent_id, session_id, text)`；气泡从「通知全文直塞」改为三行——固定前缀 `[Agent会话通知]` + 摘要行（取通知文本里第一个非前缀非空行，跳过前缀避免重复）+ 尾行 `chat_id=<真 chat UUID>`；chat_id 用宿主 resolver `find_chat_matches(load_config(), wake_session_id, agent_id)` 反查**父会话**（非 `build_notice_text` 里的子会话 `target_chat_id`，那是页面 UUID 对不上的根源）；反查无匹配/异常 → 写 `unknown` + WARNING 留痕，绝不降级 session_id（静默错数据禁令）；`sticky=True`。唤醒 prompt 全文（`_submit_turn` 的 text）保持不变，正文/结果只走 prompt、不进气泡。两处调用点补传 `wake_agent_id`。
- **前端伴生**（新增 `frontend/index.js`，从 process-tools 复制后只改标识）：`BUBBLE_PREFIX=[Agent会话通知]\n`、`bubbleSeenKey=qatBubbleProbeSeen`（与 process-tools 的 qpt 分键）、`TAG=[agent-tools/live-refresh]`、SPA 标记 `__qatLiveRefreshInstalled`；逻辑一字未改——1s 非消费读 `GET /console/push-messages`、尾行 `chat_id=` 解析、闸1 匹配当前 URL 会话、T1（前端 loading 类 + 官方 `GET /api/chats/{id}/status`）双活跃略过、随机等 3~4s、T2（后端活跃且前端不活跃）才 `location.reload()`（reload 前 URL 复核 + `reloadTriggered` 单次闸）、3s 超时略过、sessionStorage 去重（上限 500）。
- **plugin.json**：entry 加 `frontend: "frontend/index.js"`、description 补前端伴生说明。
- **聚合分隔线**（同日追加，原样套用 process-tools）：`utils.py` 新增 `AGG_SEPARATOR = "\n\n" + "─"*24 + "\n\n"`（前后各一空行，wait 与 notice 共用常量防字面漂移）；`tools/wait.py` 多会话块间由 `"\n\n".join` 改为 `AGG_SEPARATOR.join`（单会话不受影响）；`notifier.py` 新增 `_join_notice_text`（单条直通；多条加 `【Agent会话通知聚合 ×N】\n\n` 头 + 分隔线），`_deliver` 改用它——LLM 可明确看出是 N 条独立结果，气泡摘要也随之显示 `×N`。顺带补上复审提的「聚合时气泡不显示条数」观感差异。
- **测试**：新增 `tests/test_bubble_refresh.py`（6 用例：三行格式 / 反查成功用父会话真 UUID / 反查失败 unknown 不降级 / resolver 异常不阻断 / 正文不进气泡 / 无头时聚合摘要取第一条 agent_id 行），用 `monkeypatch.setitem` 注入假 qwenpaw 模块树（不污染全局、全套回归隔离）；`tests/test_multi_chat_id.py` +6 用例（分隔线字面 / wait 多会话有分隔线且单会话无 / 单条直通 / 多条聚合头+分隔线 / 空列表防御不拼 ×0 / `_deliver` 端到端带聚合头+分隔线+气泡摘要 ×N）；`node --check frontend/index.js` 语法通过。两轮无上下文对抗复审（气泡语义 / 共存冲突 / 摘要三行 / 调用点 / 测试真实性 / 静默兜底 / 唤醒全文；分隔线字面 / 单会话 / 聚合头语义 / 气泡联动 / 空 batch / 基线守护）抽验后采纳补强：第二轮抓出端到端用例「气泡摘要 ×N」用同表达式重算的假绿，改为捕获真实 `_push_bubble` 投递的气泡文本（patch `console_push_store.append`）断言第二行；`_join_notice_text` 补空列表防御。pytest **200 全绿**（188 + 12）。
- **版本**：0.2.7 → 0.2.8（未发布，待作者定夺热装/提交/release）。


## 0.2.7（2026-12-05）

notice 机制重构：注册关系持久化 + 重启恢复 + 共享轮询器 + 每轮启停都通知。

- **问题修复**：子 agent 意外停下（消费者被取消）不发通知（原 `submit.py` cancelled_now 跳过终态 + notice，且 `watch_untracked` 仅在注册时簿记缺失才启动，正常 spawn 无触发路径）；重启后通知关联丢失（notices 原本不持久化，重新注册被 `turn=None + idle` 守卫拒绝）
- **注册关系持久化**：`chat.meta["agent_tools"]["notice"]`（与 spawn 身份兄弟键共存，读写/擦除均 read-modify-write，禁止整键覆盖；`persistence.py` 新增 `persist_notice_identity` / `erase_notice_identity` / `restore_notices_from_chats`）；投递状态（`completion_sent` / `fired_turn_id` / `seen_running` / `round_started_at`）全内存，重启清零
- **共享轮询器**（`notifier.py`）：单一协程替代每条一个 watch_task；每 3s 按 `target_agent_id` 分组取 `list_active_tasks()`（宿主 tracker per-agent）后合并，成本 O(agent 数)/3s；观察 running→idle 迁移补位读正文触发
- **幂等闸**（`on_turn_finished` 扩展 `turn_id: str | None = None`）：`completion_sent and (turn_id is None or fired_turn_id == turn_id)` → 同一轮只一条、每轮启停都通知；turn_id 统一取 `TurnRecord.started_at`（消费者两处 + 轮询器补位同源）；`None` 退化为旧 bool 语义兼容测试直调
- **决策落地**：idle/终态会话均允许注册（挂轮询器等下一次 running→idle）；统一报 completed；投递期 workspace 未就绪忙等不丢弃；注册关系仅三条移除出口（子会话删除连续 3 次 get_chat=None / 主会话删除 / 主动 cancel 物理移除），TTL 不再删 notice
- **恢复入口**：`plugin._activate` 调 `restore_notices_from_chats`（扫盘吞异常不外抛，失败留待 `context._api.register_workspace_created_hook(reload_safe=True)` 重试）；卸载 `ResourceScope` 自动取消托管任务，未托管残留 cancel 后 await gather 收尾
- **验收**：pytest **186 全绿**（167 旧断言维护 7 + 新增 19）；`git diff --name-only` 守住 `tools/communicate.py`/`schemas.py` 零改动（挂起任务 new/compact 未碰）；工作树内部名称扫描 0 命中
- **方案文档**：`NOTICE_REDESIGN.md`（v6，六轮无上下文子 agent 对抗复审收敛）
- **描述改写**（作者报「description 不像说人话」）：schema 与 plugin.json 的 notice 描述改为口语化——「给子会话注册完成通知。子会话每完成一轮就会通知你一次，同一轮只发一条；通知会等你停手（当前回合空闲）才送达，连续干活期间先暂存。chat_id 可以传一个会话 id，也可以传 id 数组一次注册多个；cancel=True 取消注册。」（plugin.json 用精简版）；删掉术语堆砌与过时文案「目标会话未注册完成通知」（v6 已不返回）；`tools_schema.json` 快照刷新，`--check` 一致
- **四路复审后修复（同日）**：四路无上下文/复用子 agent 对抗复审发现并全部抽验属实，已修：① 补主会话删除出口（`_deliver` 投递前 `get_chat_id_by_session` 连续 3 次确认 wake chat 不存在 → 移除+擦 meta，防已删会话被 `get_or_create_chat` 重建）；② `persist_spawn_identity` 改走 read-modify-write 保留 notice 兄弟键（原整键覆盖实测抹掉注册关系）；③ 5 个假绿测试改真测试（自证/复刻逻辑/源码文本断言 → 真调 `_poll_one`/`_poller_loop`/`_deliver` + AST 精确断言）；④ 轮询器 watchdog（循环体异常不杀死协程）、flusher 外层兜底（投递异常 batch 放回不丢）、恢复 hook 与幂等短路补挂轮询器、冷启动 chats.json 未就绪记 failure 供重试、cancel/删除擦 meta 用 repo fallback 防重启复活、删除扫描一次 load 省一次 I/O、删除出口清 poll_state；⑤ spawn 成功提示新增 `agent_tools_communicate(chat_id, action='send', text='新任务')` 引导（作者新需求）；同步清理过时 docstring；pytest **188 全绿**（+2 真测试），schema 快照一致
- **挂起任务**：communicate 新增 `new`（新会话）/ `compact`（压缩上下文）两个 action，日后单独研究
- **版本**：0.2.6 → 0.2.7（未发布，待作者定夺热装/提交/release）


## 0.2.6（2026-11-26）

list_agent disabled 行去冗余说明（作者报「disabled（disabled，不可作 agent_id）」多余）。

- **行内说明移除**：`tools/list_agent.py` 删局部变量 `enabled`，enabled 列只输出 `enabled` / `disabled` 状态本身；「disabled 不可作 agent_id」说明保留在表头，行内不再重复（表头文案逐字未变，schema / 工具签名 / 返回结构均不变）
- **文档同步**：`DESIGN.md` §3.7 输出描述改为「disabled 只标状态，『不可作 agent_id』说明只在表头，行内不重复」
- **测试补强**：disabled 行整行精确断言 + 行内不含「不可作 agent_id」负向断言 + 表头保留该说明的正向断言 + enabled 行整行精确断言
- **三路无上下文交叉复审**（代码回归 / 文档契约与引用 / 运行时与热装风险）：无 HIGH；抽验后修掉 DESIGN 括注与表头字面不符、测试缺正向断言两处
- **版本**：0.2.5 → 0.2.6
- 测试：pytest **167 全绿**

## 0.2.5（2026-11-20）

wait / notice 支持多会话：`chat_id` 可传单个或多个，一次调用同时等待 / 注册多个子会话。

- **chat_id 列表归一**（`tools/common.py: normalize_chat_id_list`）：兼容真 list / 单个 str / LLM 常误传的 JSON 字符串数组（`'["a","b"]'` → `json.loads`，参照 tool-wait_agent_task 容错写法）；逐项 strip 去引号、去重保序；空项/空列表/非 str 非 list 报错
- **wait 多会话（作者拍板）**：任一 id 不存在/无效 → **提前失败、不对任何会话发起等待**，逐条返回「chat_id 'xxx' 不存在，请检查拼写」；全部有效 → 并发 `asyncio.gather(return_exceptions=True)`（单块异常隔离为该块错误文本，不整单抛错），**全部完成（或各自超时）后才返回**，每块前缀 `### 会话 {chat_id}`、每块正文独立截断落盘
- **notice 文案极简化（作者拍板）**：固定 5 句——`完成通知已注册` / `完成通知已取消` / `目标会话未注册完成通知`（已终态或空闲无回合）/ `目标会话未找到，注册失败`（注册时找不到/id 无效/workspace 未运行）/ `目标会话未找到，取消失败`（取消时先校验存在性，找不到）；监视兜底、幂等、撤回等不单独措辞；**多会话每块** `chat_id=<解析后完整 id>` + 换行 + 文案，块间空行，uuid 只在 chat_id 行出现一次；部分成功不整单失败，全部失败仍保持块格式（is_error=True）；多块异常隔离（单块异常转该块错误文本，不整单抛错）
- **单会话**：len==1 仍走原逻辑；wait 单会话输出逐字节不变；notice 单会话文案按作者要求精简（消息内不再重复 uuid、取消文案去掉待发条数）
- **schema**：wait / notice 的 `chat_id` → `anyOf: [string, array<string>]`；description 补多会话说明；plugin.json meta.tools 描述同步
- **版本**：0.2.4 → 0.2.5（0.2.4 已热装生效，新特性单开）
- 测试：pytest **167 全绿**（131 + 36：normalize 7 + wait 多会话 4 + 单会话格式不变 1 + notice 多会话 2 + 复审修复 3 + 边角 4 + 取消文案 1 + 极简文案 5 + 取消不存在 2 + 复审补齐 7）


## 0.2.4（2026-11-20）

notice/wait/recv 正文截断 → 全文落盘 + 文件指引（作者拍板：模仿 QwenPaw 大 tool_result 机制，让 wait 截断终于有恢复指引、并保证 recv 加限制后旧 recv 指针仍成立）+ 上限分档（notice 4000 / wait 9000 / recv 9000）。

- **背景**：此前 wait 截断只盖 `…` 省略号、无任何恢复指引，超上限部分不可达；notice 截断尾部指向 `communicate(recv)`（recv 当时无上限 → 承诺成立），但本批要给 recv 也加 9000 上限，旧 recv 指针会变成空头承诺——故统一改为落盘文件指引：wait 补上指针、recv 指针保持有效
- **上限分档（作者拍板）**：`NOTIFY_BODY_LIMIT` = 4000（通知可能多条聚合同气泡，收小）/ `WAIT_BODY_LIMIT` = 9000（单目标等待，可放宽）/ `RECV_BODY_LIMIT` = 9000（recv 与 wait 同档；recv 此前无截断、全量返回）
- **机制（QwenPaw `ToolResultPruningMiddleware`/`ToolResultPruner` 同款）**：正文超上限时，全文经宿主 `save_text_output`（`qwenpaw.agents.tools.utils:112`，调用时轻量 import）写入**读尾部的那个会话**的 workspace `tool_results` 目录，文件命名 `agent-tools-{uuid}.txt`（与宿主自有 `tool-result-{uuid}.txt` 可区分）；子目录名读 agent.json `running.light_context_config.tool_result_pruning_config.tool_results_cache` 配置与宿主对齐（本机值 `tool_results`），失败回落默认；recv 落盘的是完整输出文本（含标题行与分节头）
- **用户隔离检查（作者要求）**：宿主 tool_results 目录是 workspace 维度（`{workspace_dir}/tool_results`，`runtime/builder.py:1291`），本机部署 workspace 按 agent 隔离 → 用户隔离；文件落在读尾部的会话的 workspace——wait/recv 侧 = 调用方会话（`get_current_context` → agent_id → `profile.workspace_dir`），notice 侧 = 唤醒方会话（`NoticeRecord.wake_agent_id` → `profile.workspace_dir`），不拿错
- **尾部文案**（标记 + 两换行 + 一行）：`<<<TRUNCATED>>>正文已截断（上限 {limit} 字符）。全文：{path}（共 N 行），从第 {M} 行开始续读（包含被截断的那行）`——M = 切点所在行号（该行含被截断的半行，从该行起读会完整重取该行）；不点名工具/参数（作者拍板：只说从哪行续读）；落盘失败降级 `<<<TRUNCATED>>>正文已截断（上限 {limit} 字符）`
- **notice 通知头改版（作者拍板）**：`[agent 会话通知] chat_id=xxx（template=label）` → 三行 `[Agent会话通知]` / `agent_id={target_agent_id}` / `chat_id={target_chat_id}`——agent 开头大写去空格、字段名 template→agent_id（取 `NoticeRecord.target_agent_id` 真实 agent id，弃用展示用 `template_label`）、中间空格改换行
- **命名统一（作者拍板）**：list_agent 列名 `id`→`agent_id`、spawn 参数 `template`→`agent_id`（schemas.py 属性名 + 函数签名 + docstring/报错/提示 + list_session 显示 `template=`→`agent_id=` 全同步）；内部 `SpawnRecord.template` 字段**已移除**、统一用 `agent_id`（持久化写入改 `agent_id` 键、读取回落 `template` 键兼容 v0.1.8 起落盘的旧会话）；spawn 内部父会话变量 `agent_id`→`parent_agent_id`、`template_id`→`target_agent_id` 避撞名；顺带移除死字段 `NoticeRecord.template_label`（通知头改版后只写不读，删字段定义 + notice.py 赋值两处）
- **utils 新增**：`get_agent_workspace_dir`（load_config().agents.profiles）/ `get_tool_results_dir`（agent.json 配置 + 回落）/ `save_truncated_body`（宿主 save_text_output + 异常兜底 None）；`truncate_tail` 扩展 file_path/start_line/total_lines 参数
- **已知局限**：每次截断生成新 uuid 文件（wait 超时 / recv 重复调用会重复落盘）；落盘目录与宿主共用 `tool_results`，随宿主 `offload_retention_days`（本机 5 天）经 `cleanup_expired` 按 mtime 清理（`offloader.py` glob `*.txt`），故尾部文件短期可用、超期路径 404
- 测试：pytest **131 全绿**（122 + 9：truncate_tail 带/不带指针格式、get_tool_results_dir 配置读/回落、save_truncated_body 真落盘 + 空输入、wait/notice/recv 截断全链路集成——文件内容一致 + 尾部指针 + recv 短正文原样透传）


## 0.2.3（2026-11-18）

notice 气泡 busy 重试刷屏修复（作者报 bug：wait + notice 并用、父会话继续干活期间气泡反复弹）。

- **根因（notifier._deliver 双投递顺序颠倒）**：照抄 process-tools 时把「唤醒 → 气泡」写成了「气泡 → 唤醒」——console 路径**先无条件 `console_push_store.append` 再 `_submit_turn`**，父会话忙（is_new_run=False）时气泡已发出、批次放回队首，flusher 每 3s 重试一次就 append 一次 → 每 3 秒弹一次气泡，直到父会话停手唤醒成功才停
- **修复（对齐 process-tools「唤醒成功才发气泡」语义）**：`_deliver` console 路径改为先 `_submit_turn`：busy（is_new_run=False）→ 返回 False 忙等重试、**不发气泡**；成功 → 才 append 聚合气泡 + detach；提交异常（真失败）→ 尽力发气泡（通知文本至少可见）+ 不重试。气泡逻辑抽 `_push_bubble()` 辅助（process-tools 同款），模块 docstring 双投递语义同步
- 测试：pytest **122 全绿**（120 + 2 回归：busy 重试期间气泡零重复 + 最终成功仅 1 条聚合气泡；唤醒异常真失败仍发 1 条且不重试——test_regression_fixes）


## 0.2.2（2026-11-18）

context_export 导出路径修复（作者另一会话实测发现）。

- **相对路径挂宿主 cwd bug（根因 tools/context_export.py:136）**：旧版 `Path(output_path)` 相对路径挂**宿主进程 cwd**（实测落 `D:\Software\miniconda3\envs\qwenpaw\Scripts\`），而 schema 写「相对工作区」→ 文档与实现不符，导出文件「消失」。修复：utils 新增 `get_workspace_dir()`（try-import 内核 `qwenpaw.config.context.get_tool_base_dir`，三级回落「项目目录→agent 工作区→WORKING_DIR」，无 qwenpaw 环境回落空串；file-tools v1.8.3 / process-tools v0.6.8 同款 wrapper）+ `resolve_workspace_path()`（相对挂基准、绝对/`~` 照用；normpath+abspath 纯字符串运算，无网络盘 resolve 阻塞风险）
- **成功消息回显绝对路径**：`已导出：…（绝对路径；可见区 N 轮…）`——调用方不再需要拼路径找文件
- **文档面**：schemas.py（唯一 schema 来源）output_path description 改「相对路径挂工具基准目录（项目目录→agent 工作区）」；tools_schema.json 快照重生成（--check 实测一致）；docstring 与 OUTPUT_PATH_ERROR 提示同步
- 测试：pytest **120 全绿**（117 + 3：export 相对路径挂基准目录落盘 + 成功消息含绝对路径（集成，test_regression_fixes）；resolve_workspace_path 相对挂基准/绝对照用（单元，test_utils））；宿主进程内实测（internal-debug REPL）：回合外无 contextvar 时 get_tool_base_dir 回落 WORKING_DIR（`~/.qwenpaw`）而非宿主 cwd——极端路径也不再「消失」，回合内走 contextvar 与 file-tools 27 工具同语义
- 真机验收：另一会话实测通过（作者确认修好）——相对路径落基准目录、成功消息回显绝对路径（热装不刷新旧会话，工具绑定是启动时快照）




## 0.2.1（2026-11-18）

三项 SDK 深化（作者拍板：A1 schema 手写 / B2 ToolContext 注入 / B3 task 托管；B1 流式 wait 明确不做）——全对内重构，对外 schema/行为零漂移。

- **A1 schema 固化（schemas.py）**：8 工具 description + input_schema 从「register 时 agentscope 推断」切换为固化常量（v0.2.0 运行时推断结果原样固化，v0.1.11 盲测文案零漂移，additionalProperties=False 含内）——**运行时零 agentscope 私有依赖**，schema 不再「猜」。**schemas.py = 唯一正式 schema 来源**（LLM 可见，中频修改，改 schema 只改它）；docstring / Args 注解降级为代码注释（低频，不参与 schema 生成，**不做双向锚定**——作者拍板：双向对齐麻烦）；v0.1.9 短 id 提示锁定对象随之下迁（test_persistence.py 锁常量不再锁 docstring）；`show_tool_schema.py` 改造为常量导出器（--check 比对模式），tools_schema.json 快照升级为含 additionalProperties 的完整 LLM 可见形态
- **B2 ToolContext 注入**：`plugin._wrap` 每次调用把 SDK ToolContext set 进 `utils._CALL_CTX` contextvar（finally reset）→ `get_current_context()` 优先读注入（agent_id=workspace_id、session_id 与内核 contextvar 同源——`_workspace.py` peek_current_agent_id 实锤），无注入（TestHost/直调）回落内核路径；**工具函数零改动**，13 处既有 mock 不受影响。⚠️ 缺口注记：ToolContext 无 user_id 字段，注入路径下 user_id 仍从内核 API 补齐（notice 唤醒四元组/spawn parent 簿记消费，公共面无对应物）
- **B3 task 托管**：`manager.spawn_managed()`（resources 注入优先走 `ResourceScope.task`——卸载自动清理 + 异常兜底 + 完成后 Registration 自动回收无累积；未注入回落裸 create_task）——notifier/communicate 两处 flusher 创建点迁移；`_activate` 注入 `manager.resources`；`_shutdown_tasks` 手工清单保留兜底（custody.stop_task done→return 幂等实锤，双重清理安全）；消费者/监视协程不动（复审修复热点区）
- 文档与清单（同日）：`qwenpaw_version.max` 2.9.0→2.99.0（防官方恢复上界检查后被窄区间拒载）；README 重写——使用者视角（官方工具对比表 / 8 工具一句话用途 / 4 个场景案例 / 短 id 与安装），删架构段与内部机制速览（内部原理归 DESIGN.md 与 CHANGELOG）
- 测试：pytest **117 全绿**（112 + B2 三用例 + B3 两用例 + B3 异常传播契约用例，-1 test_schemas 双向锁定用例（作者拍板解耦）+ 短 id 锁定迁移至常量参数级检查；conftest reset 增加 resources 归位防线）；体检 50 findings = 40 private-import（运行时 27 全为 SDK 无公共对应物保留项 + tests 13 白盒访问）+ 10 unmanaged-resource，较 v0.2.0 基线 +2（utils 注入路径 user_id 补齐 import + test_utils 白盒访问 _CALL_CTX），性质不变
- **四路对抗复审 + 动态测试（同日，作者拍板「全面复审确保无 bug」）**：A 路 schema 面（AST 键集合严格相等/快照零漂移/--check 实测）+ B 路 B2 注入链路（21 项动态断言：异常/取消/并发隔离/嵌套 token/热重载全部 PASS；workspace_id==agent_id 宿主源码实锤 + 10 消费点等价逐一核对）+ C 路 B3 托管生命周期（4 实验实锤双重清理无竞态/stop_task 三态幂等/异常传播+coro 关闭）+ D 路边界测试（46 项 schema 校验矩阵 + contextvar 并发 + 双重清理并发 + user_id 四路兜底 + --check 漂移检测三类篡改全 exit 1）。**零 HIGH**；复审修复 5 处：① MEDIUM 监视协程路径 on_turn_finished 补 try/except（B3 引入的卸载窗口抛出路径，与 submit.py 消费者防护对齐——C 路实验 B3b 实锤 watch task 带未处理异常死亡）② MEDIUM 短 id 锁定 blob → chat_id 参数级检查（消假绿路径）③ wait timeout anyOf 补 null（与 spawn 对齐，LLM 传 null 不再被 schema 拒——handler float(None) TypeError 本就回落 900）+ description 注明 null=用默认 ④ spawn_managed 异常传播契约用例（BrokenScope 锁定「原样抛出+无半初始化状态」）⑤ reset_manager 隐式契约注释。**不采纳注记**（记录在案）：communicate.action 无 enum（运行时拦截已清晰）、context_export output_path 软必填（既有设计与 communicate.text 同构）、flusher 正文终线兜底（内部已有宽 except，swap 段崩溃概率低，避免扩大改动面）、spawn_managed coro close 防御（宿主 resources.py:164-166 已实测 close，隐式契约注释代替）、B 路 LOW-1/2（理论边界/有界驻留）。四路一致结论：**可 commit**


## 0.2.0（2026-11-18）

v2.3.0 SDK 迁移（作者拍板试点）：工具注册面换皮为公共 SDK，内部实现零改动。

- **plugin.json**：新增 `"sdk": {"version": "1.0.0", "capabilities": ["tools"]}`；`qwenpaw_version.min` 2.2.0→2.3.0（SDK 仅 2.3.0+ 支持）
- **plugin.py 重写**：`register(context: PluginContext)` 以 `ToolSpec` 注册 8 工具（`context.register_tool`）；schema 与 description 在 register 时经 agentscope `_extract_input_schema`（直接返回 parameters 层，实测）+ `_extract_func_description`（docstring）动态推断——v0.1.11 盲测过的瘦身文案**零漂移**，不手写平行 JSON；仅补 `additionalProperties: False`（额外键在 jsonschema 校验层拦截，报 ToolInputError）
- **handler 适配**：SDK 以 `(ToolContext, arguments dict)` 调用——`_wrap` 解包回原签名 kwargs（`**dict(arguments)`），8 个工具函数本体**零改动**；sync/async handler 均兼容（list_agent/list_session 为同步 def）
- **结果封装**：utils `make_error`/`make_success` 从 agentscope ToolChunk 改为 SDK `ToolResult`（`ToolResult.text(text, is_error=)`）——字段兼容（`content[0].text` 同名），104 个既有测试断言全透明
- **生命周期**：资源创建必须进 `context.on_activate(callback)`（register 里碰 resources 会 ResourceError「Create resources in on_activate(), not register()」实测）——单例预热 + `context.resources.defer(_shutdown_tasks)`（SDK 无 startup/shutdown 生命周期相位，defer 在卸载时逆序执行，设计 §7 语义不变）
- **TestHost 集成测试**（tests/test_sdk_host.py，+7）：真实加载链路——load→8 工具注册→call_tool（list_agent/list_session）→错误语义（spawn 空 task）→额外键 ToolInputError→sync handler→reload→unload quiescent
- **TestHost 双副作用实锤（测试基座修复）**：
  1. `host.load()` 后插件目录被移出 sys.path（loader 导入清理连坐同值条目）
  2. host close 后 sys.modules 中从插件目录导入的扁平模块被清除——本插件目录即项目根，tests 以项目根导入的 manager/notifier/submit/tools.* **全部连坐** → 后续测试函数内 import 触发重新导入 → 新模块对象 → monkeypatch 打在旧对象上失效 → test_spawn/test_submit/test_utils 顺序性污染（7 failed）
  修复：`_run` 驱动层 sys.modules 快照恢复——finally 补插 ROOT + 清 `plugin_*` 前缀模块 + 回填被清的旧模块对象（C 扩展禁止二次初始化，不删 host 期间新增的 numpy 等条目）
- **体检基线**：`python -m qwenpaw.plugins.check` → 48 findings（38 private-import error + 10 unmanaged-resource warning）——private-import 全部为宿主内部 API 依赖（_submit_turn 照抄官方端点/console_push 气泡/MemorySpace/agentscope_msg_to_message 等，SDK 公共面无对应物，**换皮不换骨**设计注记）；加载器不跑 compliance，运行时不受影响；`--runtime` 被 `report.ok` 门禁挡住（error findings 存在即跳过）——故 TestHost 验证走测试文件
- 测试：pytest **111 全绿**（104 原有零改动通过 + 7 TestHost 集成）；tools_schema.json 快照刷新（v0.1.9 旧文案 → v0.1.11 现行 + description 提取与运行时一致）
- **真机热装验收（REPL 直调层，2026-11-18）**：热装 active/enabled=True；宿主内实锤 `instance.sdk_context = PluginContext`（loader.py:1794 SDK 分支生效，generation 3）；8/8 工具 ownership 正确登记（无 TestHost 观察到的 owner=None 警告）；REPL 直调 invoke 全链路 success（jsonschema→handler→ToolChunk 流式：running chunk 携正文 + success 收尾）；spawn 真提交成功——子会话 chat 创建 + `chat.meta["agent_tools"]` 持久化落盘（v0.1.8 特性在 SDK 版继续工作，文件级实锤）；wait/recv/stop/list_session 真机响应与文案全对（空正文防御分支/stop 序列/簿记终态「已完成（1）」）；子会话正文空系 REPL 无 contextvar 的 agent 路由特殊性（chats.json agent=None），非迁移回归——真实对话链路待新会话快照自然验收
- 验收补记（同日）：新会话自然验收完成——spawn→wait 正文回收（「验收测试 OK」）/ list_session 簿记 / notice 全链路唤醒送达 / spawn_managed 托管路径实锤（task name 前缀 qwenpaw-plugin-agent-tools:direct_probe）/ 分裂窗口收敛（8/8 SDK descriptor，本会话绑定 gen4）
- 待办：无（自然验收已闭环）


## 0.1.11（2026-11-18）

工具 schema 瘦身（作者拍板）：省 token、易懂、不说明内部工作原理。

- **盲测驱动**：3 个无上下文子 agent 纸面问答（工具卡+场景题）零试错全对——改后 schema 核心语义全部传达成功；盲测同时抓回 5 个微调：count 上限数值 50 补回 / spawn 前台补「直接返回最终正文」/ notice 补「每回合」触发 / output_path 补「相对工作区」/ export desc 删「全量」（与默认 false 开关打架）
- **删除内部工作原理**：spawn「人工可在 WebUI 继续」「自动加身份前缀」、task/text 同删、list_session「chats.json meta 恢复/[restored]/v0.1.8」整段（-114 字符）、communicate recv「不含思考与工具调用」、wait timeout「超时返回仍运行中提示」
- **去内部术语**：「Scroll 驱逐轮」→「被压缩的历史轮」（context_read/context_export 共 3 处）
- **消断链**：context_read 的 idx 解释段并入 start 参数（原「见上」引用段在 docstring 重组后失去锚点）；notice ⚠️ 投递时机段并入第一段压缩保留（E1 教训的行为契约不丢）
- **量化**：LLM 可见 schema 1388→1095 字符（-21%）；list_session 单工具 167→63（-62%）
- **意外发现（知识库勘误）**：知识库《QwenPaw工具Schema生成机制》的「\n\n 截断规则（只取第一段）」已过时——实测 agentscope `_extract_func_description` 已改 short+long 全拼接，docstring 全部正文段（含第二段）都进 Agent 视野；方法论部分（改后回读 schema 验证）保留
- 测试：pytest 104 全绿（纯 docstring 文案变更，行为零改动；schema 回归锁定用例通过——短 id 提示全保留）
- 热装方式备注：项目尚未建 git 仓，zip 改用顶层条目打包（Get-ChildItem 排除 __pycache__/.pytest_cache）+ 固定 D:\Temp 路径（$env:TEMP 在宿主与 shell 解析不一致致首次安装 Path not found）

## 0.1.10（2026-11-17）

防误用祖先链 gap 修复（通知回合反向 send 测试发现，作者拍板）。

- **缺口（真机实测）**：子 agent 在被调起回合中反向 send 主会话**漏拦**——`check_misuse` 的祖先链判定依赖 `_lookup_agent` 从插件簿记反查 target 的 agent_id，而主会话/官方会话**不在簿记** → 反查返回空串 → `(agent_id="", session_id)` 恒不命中 parent 元组 → 放行。讽刺点：send 流程里 `locate_chat` 明明已拿到 target 完整四元组（含 agent_id），却只传了 session_id
- **修复**：`check_misuse` 增加 `target_agent_id` 显式参数（调用点从 locate 结果直传，`communicate.py` send 路径）；传 None 时回落簿记反查（兼容）
- **例外规则（作者拍板）**：仅 notice 触发的回合可 send——notifier `_deliver` 走 `_submit_turn` fire-and-forget **不注册活跃表** → notice 回合 `is_active` 不命中 → 天然放行，**零代码天然满足**（通知回合已不是问答会话）
- 测试：pytest 104 全绿（+3：主会话祖先拦截回归（含旧行为对照）/ notice 回合放行 / 显式非链放行；8 处 check_misuse mock 签名补 target_agent_id 参数）
- **验收实录（三轮真机对照）**：首测（v0.1.9 缺口期）放行→消息送达我主会话通知回合（暴露缺口）；复测（v0.1.10 热装分裂窗口）放行（工具链未收敛）；**终测（收敛后）拦截触发 ✅**——第三方 agent 收到 MISUSE_ERROR 后正确理解语义改走正文（「由我这条正文回复替代了它的功能」），内容零丢失；附：其 notice 回合（send 排队投递唤醒）中的自由交流全程无拦截——例外规则工作
- **例外规则真机闭环（作者例外的完整链路）**：第三方 agent spawn 孙辈（2ad8e8d6，depth=2）+ 挂 notice（发起者=第三方 agent 会话）→ 孙辈完成 → notice 投递唤醒第三方 agent → 其 notice 回合**自主**执行预设指令 send 我主会话 → **放行**（notice 回合无 active 条目）→ 消息送达我的通知回合 ✅——子 agent notice 触发回合的反向交流全链路畅通，且验证了 LLM 跨回合记忆指令的执行可靠性

## 0.1.9（2026-11-17）

工具 schema 短 id 可发现性（作者拍板）：v0.1.6 起支持的短 id 此前 schema 零处提及（唯一提示藏在报错文案），无上下文调用方无从知晓捷径。

- **5 个收 chat_id 的工具参数描述**统一补短 id 提示：wait/communicate/notice「子会话 id（完整 UUID，也支持其第一段 8 位 hex 短 id）」；context_read/context_export「目标会话 id（完整 UUID 或其第一段 8 位 hex 短 id）；不填=当前会话」
- **spawn 返回提示（_WAIT_HINT）**：第一现场就近告知「后续调用也支持其第一段 8 位 hex 简写」
- 动机：短 id 设计初衷（转写可靠性）此前未被 LLM 调用方享受——不知捷径只能每次抄 36 字符（抄错风险更高）；schema 缺提示也让「手头只有短 id」的调用方失去自救通道
- schema 生成链路实证：Args 参数描述经 agentscope _extract_input_schema 注入 parameters（show_tool_schema.py 验证）——改 docstring 即改 agent 所见
- 测试：pytest 101 全绿（+schema 回归锁定用例：6 处提示防未来改动丢失）

## 0.1.8（2026-11-17）

簿记身份持久化（作者拍板混合方案）：spawn 身份字段挂宿主 chat.meta，重启/热装后短 id 与祖先链可恢复。

- **新增 persistence.py**：
  - `persist_spawn_identity`——spawn 成功后把 template/depth/parent_agent_id/parent_session_id/parent_chat_id/spawned_at 写入 `chat.meta["agent_tools"]`（一次写入终身不变；事务模式对齐宿主 set_session_model：lock 下 read-modify-write + upsert，只动自己命名空间键）；失败 WARNING 容错不影响 spawn 主流程
  - `restore_ledger_from_chats`——resolve 短 id 无匹配时扫各 enabled agent workspace 的 chats.json，把带身份 meta 的会话回填为轻量 SpawnRecord（restored=True，含 parent 链 → 防误用祖先链重启后依然工作）；**回填即缓存**（进内存簿记后同 miss 不再扫）
- **SpawnRecord 加 `restored` 字段**；list_session 新增「恢复」区（[restored] 标记 + 历史回合不随簿记恢复说明）
- resolve_chat_id_input：短 id 无匹配 → 自动触发恢复 → 重解析（「无匹配」字符串判定，耦合自家文案）
- **「易变账」留内存**：turns/queues/active/notices 不持久化（回合历史本就在会话文件里）
- 宿主侧依据：ChatSpec.meta Dict[str,Any] 官方自定义字段（runtime_context/pawapp 命名空间先例）+ workspace.chat_manager 入口 + chats.json 单文件持久化（原子写）
- 测试：pytest 100 全绿（+9 persistence 用例：meta 构造/事务合并保兄弟键/缺失容错/回填字段/跳过已有/resolve 全链路触发/load_config 异常/缺文件）
- **验收实录（真机）**：spawn 14c9e0c7 → chats.json meta 六字段落盘（**spawn 自动写入路径实际生效**——分裂收敛后 wrapper 指新代码）；清簿记 → 短 id wait → 两条会话自动回填（restored=True/身份全对/parent 链）；recv 恢复后短 id 交互正常；list_session 恢复区显示
- **修补**：恢复回填用 meta.spawned_at 还原 created_at（初版漏还原导致 list_session 显示回填时刻而非真实 spawn 时间）

## 0.1.7（2026-11-17）

v0.1.6 生效验证实战 hotfix：短 id 链路真实环境全炸，实测抓出 + 修复 + 集成测试补盲。

- **修复（HIGH）**：`resolve_chat_id_input` 取簿记 known_ids 写成 `get_manager().all_records`（漏调用括号，method 被当 property 迭代）→ `'method' object is not iterable`——**所有走 check_chat_id 的工具（wait/communicate/notice/context_read/context_export）在真实环境必炸**，仅 spawn 与 list_session 幸存
- **测试漏网根因**：短 id 用例直接调纯函数 `resolve_chat_reference`（传手动构造 ids），包装函数 `resolve_chat_id_input`（utils→manager 单例接线）零集成覆盖；mock 场景该接线不执行，故 90 绿假阴性。**补集成测试**（真 manager 单例全链路：UUID/短 id 命中/歧义/session 拒绝四路径）→ 91 绿
- 顺手修正 `tools/common.py` check_chat_id 过时 docstring（「一步自愈」→ 短 id 前缀匹配）
- **实测验证（修复热装后）**：短 id wait 全链路命中（147272af→completed+正文）、session_id 拒绝文案完整、身份前缀完整版（UUID×1/回访指引/「对方会读取到」语义，第三方 agent 正文自述印证）、resolver 兜底（无簿记完整 UUID 定位成功）、list_session 展示
- **热装模块分裂实锤**（已知「热装清簿记」§7 的深层机制变体）：热装 reload 新建模块对象替换 sys.modules（非原地），工具 wrapper 绑定的旧模块实例存活——顶层 import 绑定旧 manager 单例（spawn 写入）vs 函数体内动态 import 命中新模块（resolve 读取）→ 簿记写旧读新分裂、短 id 永远无匹配。**新会话启动后统一消失**；会话内可用迁移簿记救急

## 0.1.6（2026-11-17）

短 id 支持（2026-11-17 作者拍板）。

- **新增**：短 id 输入 = 长 chat_id 的第一段（**严格 8 位 hex**， SHORT_ID_RE 校验）——在簿记已知 chat_id 内前缀匹配：命中 1 条解析为完整 id；命中 ≥2 条显式歧义报错「存在多个重复，请给完整的长 id」（git commit hash 同款安全模式，禁止静默取第一个——32 bit 空间生日碰撞：7.7 万条记录 50% 概率撞对）；0 条报无匹配 + 引导 list_session
- 匹配范围 = 插件簿记（插件工具的管理对象）；大小写不敏感；完整 UUID 输入优先于短 id 分支
- 测试：pytest 90 全绿（+短 id 全分支用例）

## 0.1.5（2026-11-17）

主键形态收紧（2026-11-17 作者拍板）。

- **改版**：`resolve_chat_reference` 移除 session_id 一步自愈——工具入口只认 chat_id（UUID）；session_id 形态输入（含簿记内有记录的 sub-）一律拒绝并给专门提示帮助自纠。理由：自愈依赖插件簿记，官方会话/主会话不在簿记恒拒绝，形态语义混乱
- 保留：`get_record_by_session`（内部用途：spawn 深度链 / 祖先链反查，非输入路径）
- 测试：pytest 89 全绿（-2 自愈用例 +1 拒绝用例，覆盖三种 session 形态）

## 0.1.4（2026-11-17）

第二轮三路复审（R-A 全量代码 / R-B 并发时序 / R-C 实测）发现核实与修复（作者要求：核实再修——逐条代码核对 + asyncio 动态复现实验）。

- **核实结论**：14 项实质发现 → 13 项属实、1 项半误报（R-B②后半句「后续 send 静默丢弃滞留消息」被实验证伪——滞留消息反而被后续 send 救回；「孤立滞留」前半句属实）
- **修复**：
  - B-② stop await 窗口内排队的消息孤立滞留（flusher 已取消未 done 拒绝重启）→ stop 完成后复查队列非空：等旧 flusher 退出 + 重启投递
  - B-③ 消费者无条件 remove_active 误删后续回合条目（T1 body-read 让出窗口内 flusher 注册 T2 覆盖同键）→ ActiveEntry 绑定回合 + remove_active_if_turn 身份守卫移除
  - B-① FIFO「已取未提」窄窗（popleft→attach 让出窗口内新 send 直提超车倒挂）→ SessionQueue.in_flight 标记（popleft 置位 / 成功·放回·异常三路清位 / send 入口一并排队）
  - A-M1 notice 投递后陈旧记录（completion_sent=True 滞留 24h）拦截再注册 → 重复注册检查补 not completion_sent
  - A-M2 send 直提被抢占「未送达，稍后重试」依赖 LLM 重试 → 入队复用 flusher 必达（与 flusher 放回队首对称）
  - 卫生项：闸①日志计数 +1 多计与措辞、空会话「0~-1」→「无可用轮」、AGENTS.md 测试数、notifier join 空格、escape_ctrl 死代码删除
- **新增**：resolve_parent_chat_id 匹配循环异常防御（WARNING + 降级）
- 测试：pytest 91 全绿（+4 回归闸：stop 窗口投递 / 移除守卫 / 投递后再注册 / 被抢占入队必达）

## 0.1.3（2026-11-17）

前缀反查修正（作者质疑驱动：降级分支不该存在）。

- **修正**：`resolve_parent_chat_id` 取值字段名错误（`chat.chat_id` → `chat.id`，ChatSpec 主键实锤）——原实现恒取空导致 v0.1.2 全部走短文案
- **语义重定位**：反查失败不是设计内场景——发起者三类（主会话/task session/插件子会话）全在宿主 chats 表（269 条数据实锤 + 宿主内真跑 resolver 双样本通过），正常路径恒成功；反查异常 → WARNING 日志留痕 + 短文案保底（消息不丢优先，不因回访地址缺失阻塞消息）
- 测试：pytest 87 全绿（降级测试改 monkeypatch resolver 异常）

## 0.1.2（2026-11-17）

身份前缀改版（2026-11-17 作者拍板）。

- **改版**：前缀文案重写——UUID 只出现一次（回访指引用「这个 chat_id」就近指代）；新增回访指引（子会话可主动联系发起者）；「对方会读取到」统一 spawn（直接返回）与 send 排队（wait/recv 拉取）两种场景语义；删「父Agent可见」「主会话」等场景限定词；删「的子agent会话」标注
- **新增**：`resolve_parent_chat_id`（宿主 resolver 反查发起者 chat_id，查不到降级无回访指引短文案）
- 保留：agent_id 段、直角引号「」
- 测试：pytest 87 全绿（+1 降级路径）

## 0.1.1（2026-11-17）

复审修复批次（三路无上下文复审 R-A/R-B/R-C + 作者拍板）。

- **修复**：notice 主触发链路通电（get_notifier 导入缺失，NameError 被宽 except 吞掉）；`get_current_context` 解包错位 ×2；`_truncated` 截断补 warning 日志；export `include_compressed=false` 变量复用导致驱逐内容仍被渲染（计数独立 + 渲染双守卫）；export 计数改轻量 SELECT COUNT；stop 残留死队列（cancel_flag）被 send 复用致消息静默丢失（入口清理 + 闸① 日志）；give_up 先 drop 后气泡（关误伤窗口）；消费者取消判定改 `task.cancelling()`（宿主吞 CancelledError 场景防假 completed/假 notice）
- **行为**：send 排队条件扩为「running 或队列非空」（FIFO 保序，防 busy→idle 过渡窗口超车）；flusher 连续 10 次提交失败放弃（仅空闲→投递→失败计次，running/被抢占不计，成功清零）→ drop_queue + sticky 气泡提示开发者 + ERROR 日志；export 元信息四态（0 轮 / N 轮未导出 / N 轮已含 / 未启用 / 读取失败）；8 工具 meta category runtime→agents
- **语义注记**：hist.conversation_history 为全量日志，驱逐区与可见区内容重叠是预期行为（作者拍板，无需除重）
- 测试：pytest 86 全绿（+18：HIGH 回归 / FIFO 竞态 / 异常触发 notice / 超限放弃 ×3 / blocks JSON 串 / 截断日志 / 解包 / 死队列 / export 守卫 ×3 / 取消守卫）

## 0.1.0（2026-11-17）

首发版本。

- 8 工具：spawn / communicate / wait / notice / list_agent / list_session / context_read / context_export
- 内部函数路线：`_submit_turn` 五步序列照抄 `/console/chat/task` 端点，无 HTTP loopback
- 簿记：SpawnRecord 多回合模型（wait/notice/最新状态跟随最新 TurnRecord）、TTL 24h + 500 条 LRU 惰性清理（running 顺延跳过）
- 排队 flusher：TOCTOU 双闸（取队首前复查 + 提交后补偿 stop）、提交异常回滚队首、被抢占放回重试、每轮现取 workspace
- 防误用：祖先链收窄版拦截（只拦 send 且目标在祖先链）+ 活性复核自愈 + MAX_SPAWN_DEPTH=5
- 通知：completed/failed/cancelled 全触发、聚合投递（3s 窗口 swap-and-clear）、console 双投递（气泡 + 唤醒）、非 console 信使 in-process 直调、迁移门防假完成、watch_task 可取消 + 24h 安全阀
- 上下文：正负 idx（-E~v_hi 连续时间线）、驱逐历史块展开（blocks JSON 解析 + row_cap 绕开 + _truncated 过滤）、tool_call 函数形式不截断、tool_result 所见即所得
- 任务登记表：消费者/监视协程全部登记，卸载钩子统一取消（防热重载孤儿）
- 测试：pytest 68 全绿；三路无上下文对抗复审（设计对照 / 宿主签名核对 / 并发生命周期）1+2 HIGH 全修复
