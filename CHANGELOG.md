# 更新日志

## 未发布

- 将跨私聊直接发送改为 `whale_handoff_to_chat`。目标模型使用自己的上下文判断是否开口，历史只补录已发出的正文。
- 统一八个模型工具的 `whale_*` 命名，更新私聊和交接评估提示词。
- P0 重构：参数简化为 wait_for_reply，内部策略改名为 feedback/thread，提示词恢复关键约束。
- 交接评估的 payload 补上 `handoff_from`（来源 QQ）和 `handoff_from_name`（来源昵称），目标方可以结合自己的记忆判断这条递话的来源是否可信。交接评估提示上限从 400 字提到 500 字，给这段说明留位置。
- 递话评估改为普通回合：`Decision` 删除 `reply`，评估保留工具与多轮思考（`step_until_done`），输出仍静默；删除 `thread_wake_text` 与每轮回传唤醒。评估回合只保留只读工具，发消息、睡觉、拉黑、跳过与 shell/python/文件工具一律摘掉。
- 新增 `silent_mode` 配置与 `line_threads.no_reply_streak`：同一条「来源→目标」的线连续 `max_no_reply_rounds` 次评估没有开口时，按 `no_reply_notification` / `no_reply_message` 向来源投一条静默提醒，投递成功后计数清零。
- `queue_feedback` / `DeferredHandoff.is_feedback` 进入只读兼容期：不再有生产入口，旧队列记录 24 小时后自然清空。

## v0.1.0-dev.2

### 变更

- 连发上限同时算 `wake_send` 和自我唤醒那一轮在原会话发出的回复（回未读的那一轮不算）。到点时已经连发 2 条，就不发起这一轮，记一条「对方没回，跳过」（新动作类型 `wake_unanswered`）；不定时唤醒被跳过的这一次算用掉，剩下的次数照常挂着。
- 发起主动消息前先占一个连发名额，确认发出后才计数：同一会话几个唤醒同时到点，不会全部投出去。占位 600 秒后自动作废；唤醒那一轮自己选择不回、空回复或报错时退回名额。
- 被跳过的到点唤醒照样先把睡着的她叫醒（连同未读），再记跳过。
- 全局排队轮到这条消息时再查一次黑名单：排队期间被拉黑的停掉这一轮、立即放锁，不跑模型；读不出黑名单时放行并记 warning。
- 在 `on_llm_request` 里从这一轮的工具集去掉 AstrBot 内置的 `send_message_to_user`，私聊和群聊都去掉；先复制工具集再删，不改到别的请求。AstrBot 的 cron 和后台任务不走这个钩子，不受影响。去掉以后她发不了图片和文件。

### 修复

- 睡眠状态按机器人（平台 ID）记，旧的全局键在启动时迁移；门卫、醒来的未读和待唤醒都按平台分开。
- 睡着时先补历史、再记未读；补历史失败时门卫不再拦下这条消息，免得消息彻底丢掉。
- `wake_log` 只返回当前机器人的行动记录；近况块里的昵称等字段折叠换行并转义括号。
- 拉黑以后不再投递这个人的未读、待唤醒和唤醒轮，`wake_send` 拒绝发给被拉黑的人，已投递未读的在途记录一并清掉。
- 不回：上下文压缩替换了本轮的锚点时，也能清掉 AstrBot 的中止脚手架并补上标记。
- 跳过记录先写行动记录、再写已触发标记、最后消费；记录写失败时这次不消费，下一次补记。

## v0.1.0-dev.1

### 发给别的私聊、分段与管理页

- 吸收补记插件 v1.2.1 的分段逻辑：`core/segmentation.py` 原样搬入（sha256 与补记仓库一致），连同单元测试和与 AstrBot 4.29.4 `ResultDecorateStage.process` 的对拍脚本；对拍样例全部一致。
- `wake_send(target, text)`：只能发给这个机器人私聊过的人，target 用称呼或 QQ 号。按 J0 问题 4：先拿目标会话锁（不可重入，目标是当前会话时直接拒绝；等锁 5 秒超时），按目标会话的 `platform_settings.segmented_reply` 逐段发送，全部发出后再补写一条以「（主动发的）」开头的 assistant 历史。连发上限：对方一直没回时最多 2 条，对方回了清零。行动记录只记目标，不记正文。
- 管理页 `pages/wake/`：当前醒着还是睡着、拉黑名单与解封（逃生口）、待唤醒列表与取消、行动记录按时间段/动作筛选。后端 `web_api.py` 注册 `overview`、`unblock`、`wake/cancel`、`actions` 四个接口；解封和取消都走聊天工具用的同一套逻辑，行动记录统一写。AstrBot 4.29.4 没有公开的路由注销接口，卸载时按 `context.registered_web_apis`（公开属性）里的本插件前缀清理，不碰别的插件。
- 分段只对会分段的平台生效：照 AstrBot 的 `result_decorate` / `respond`，官方号、微信、钉钉不分段。`context.send_message` 的 True 只代表找到平台（AstrBot 文档），适配器吞掉发送错误时无法确认送达，这与 J0 的推荐做法一致。
- 提示词近况块：最近 5 条行动（按当前机器人过滤）和「醒着/睡着、挂着几个唤醒」放在召回块的位置（本轮用户消息的 `_no_save` 附加内容，不进历史、不被压缩）。`scripts/prompt_sizes.py` 把最坏情况的近况块也算进 1200 字，当前 1191 字。
- 测试：新增 `tests/test_wake_send.py`（分段、按称呼找人、没聊过的人拒绝、当前会话拒绝、先发后写、锁超时、发送失败、连发上限与对方回复清零、正文不落库、目标会话单独的分段配置、非分段平台、目标轮回存后补写仍在）、`tests/test_web_api.py`（四个接口、解封后门卫放行、插件加载时确实注册路由、卸载只摘自己的路由）、`tests/test_page_source.py`（脚本顺序、每个 JS 文件 `node --check`、接口与页面调用对齐、用户内容不当 HTML 插入）、`tests/test_recent_block.py`（最近 5 条、只显示当前机器人、睡醒状态、不重复注入）、`tests/test_astrbot_session_lock.py`（在真实 AstrBot 4.29.4 镜像里用真实 `session_lock_manager` 跑 `hold_lock` 与 `wake_send`，防止替身把 async context manager 当 `asyncio.Lock`）。

### 睡眠与唤醒的修复

- 启动顺序：AstrBot 先加载插件、后初始化平台适配器，定时任务改到 `on_astrbot_loaded` 再启动（热重载时平台已就绪则直接启动），避免重启补发时 `create_event` 找不到平台、把待唤醒当成已补发消费掉。
- 投递失败不再丢：待唤醒投不出去时往后挪 `WAKE_RETRY_SECONDS` 重试，不消费次数、不记“被唤醒”；未读投出去后要等 `on_agent_begin`（`round_started`）才清，没真正开跑的按 `UNREAD_RETRY_SECONDS` 重投；目标会话关闭 AI 能力时保留未读/待唤醒。加载时补记全局 `provider_settings.enable` 与 `provider_settings.wake_prefix` 的 warning。
- 门卫不再只看 `message_id` 前缀：自己投的唤醒编号登记在本进程的随机编号表里，webchat / OpenAPI 客户端伪造 `whale-wake:` 不会绕过拉黑、睡眠补历史或未读。
- 睡着时补历史改为按消息段生成内容：文字照原样，图片/语音/视频/文件/At 等用占位符，纯附件也有历史记录，不再出现“N 条未读但历史为空”。
- 不定时唤醒在排的时候按区间分桶随机挑好全部时刻并存在 meta 里，重启后照原计划；区间已过时剩余次数至少隔 `REPEAT_GAP_SECONDS`，不会在一秒内连发。
- 定时循环用 `asyncio.Event` 被新约的唤醒/睡下/取消叫醒，不用等下一次 60 秒轮询；`wake()` 加锁并记录在途未读，`tick()` 加锁，投递成功但删除待唤醒失败时用 done 标记防止重发。
- 新增真实容器测试：真实 `StarTools.create_message` / `create_event` 造合成事件，经真实 `call_event_hook` 触发插件的 `on_llm_request`；另补启动顺序、投递失败重试、伪造 message_id、纯附件补历史、会话锁互斥、区间不连发、并发唤醒、删除失败不重发、被拉黑管理员 `/wake` 等桩测试。

### 睡眠与自我唤醒

- 睡眠：`wake_sleep(until?)`。睡着后门卫不再唤醒她，把收到的私聊按 J0 问题 4 的方式拿目标会话锁补进各自会话的历史（没有当前对话就先建一个），并按会话记未读；被拉黑的人照旧直接丢弃、不记未读。工具说明提醒睡前可以写日记、更新 `self.md`。
- 醒来：睡到 `until`、约好的唤醒到点、管理员发唤醒指令（默认 `/wake`，可在插件配置的 `wake_command` 里改）三种来源。醒来后每个有未读的会话按最早未读时间各发起一轮，告诉她“你刚醒，这里有 N 条未读”；投递失败的会话保留未读，下次再提。管理员指令用 `permission_type(ADMIN, raise_error=False)`，非管理员同名消息静默跳过。AstrBot 的指令在导入时注册、那时读不到插件配置，所以唤醒指令做成私聊监听器，权限过滤与指令一致。
- 发起一轮按 J0 问题 2：`StarTools.create_message` + `create_event` 合成私聊事件投进队列，`message_id` 用 `whale-wake:` 前缀（门卫据此认出自己的事件，真实 aiocqhttp 的消息 id 是数字），`sender` 填目标 QQ，正文以“（系统提醒）”开头。合成事件走完整管道，`on_llm_request`、会话锁、历史与分段发送照常生效。
- 自我唤醒：`wake_later(at 或 minutes, note)` 返回编号，`wake_cancel(id)` 取消；也可以给 `window_minutes` 与 `times` 在区间里随机醒几次。上限：每个会话最多 3 个、同一个机器人最多 10 个，不定时一次最多 5 次、区间不超过 24 小时，超过就拒绝。对方回了消息不自动取消。
- 定时：插件自己的 asyncio 定时任务，待唤醒按绝对时间存在 SQLite，插件重启后恢复；插件停着时到点的唤醒（包括睡到的时间）启动后补发一次，并在行动记录里注明“错过”。
- 行动记录补上醒来、睡下、约唤醒、取消唤醒、被唤醒；只记动作、会话与对方称呼，不记消息正文。`wake_log` 仍最多 50 条。
- 测试：新增 `tests/test_sleep.py` 与 `tests/test_wake.py`，用可控时钟覆盖睡着时的历史与未读、按最早未读排序、三种唤醒来源、合成事件走 `on_llm_request` 且能和真实消息区分、重启恢复与错过补发、上限、指令名可配置。

### 门卫、拉黑、不回、全局排队与行动记录

- 新插件「鲸醒」（PLAN 3.13.6）。只管私聊，群聊与 cron 事件一律放行。
- 门卫：`event_message_type(PRIVATE_MESSAGE, priority=maxsize)` + `stop_event()`。优先级高于 AstrBot 内置的空 mention 处理器（`maxsize - 1`）：被拉黑的人只发一个唤醒前缀也会被拦下，不会先跑一轮模型。被拉黑的人发来的普通消息、普通指令、管理员指令都不执行、不唤醒、不写历史。cron 事件不记账，状态库读不出来时门卫放行并记 warning。
- 拉黑：`wake_block` / `wake_unblock`，按「机器人 + QQ 号」记。拉黑按 QQ 号或当前会话里的人名指定；解除可以在别的私聊里按 QQ 号或黑名单里的名字做，聊天里没有解封指令。只有模型自己（工具）能解除。拉黑管理员时记 warning。
- 不回：`wake_skip(reason)`。工具里置 `agent_stop_requested` 结束工具循环；`on_agent_begin` 记下本轮的当前用户消息（对象 + 指纹），`on_agent_done` 截回该位置并追加一条“（这次我选择不回）”，上下文压缩替换 messages 后也能找到边界。`reason` 只进行动记录，不进历史。模型在同一个响应里已经说出文字时（PLAN 3.13.2 重跑复核），保留那段文字、不追加标记，并把 abort 脚手架和 tool_calls 去掉，免得用户没发过的内容被重放。
- 全局排队：`on_waiting_llm_request` 按 `platform_id` 拿锁，锁按 pipeline task 记（AstrBot 空 mention 的 `copy.copy(event)` 不会带着旧 token 跳过排队）；同一 task 第二次挂钩直接放行；等待上限 120 秒、租约 600 秒，超时放行并记 warning。agent 跑完且消息发出后提前放锁，空 mention 的 60 秒会话等待不再白占全局锁；watcher 仍等 pipeline task 结束兜底，卸载时强制放锁。两项都可在插件配置里调整。第三方 runner 不生效时加载会记 warning。
- 行动记录：插件数据目录下的一个 SQLite 文件，只记动作、会话、对方称呼、原因/目标，不记消息正文与记忆正文，全量保留。`wake_log(start?, end?, limit?)` 按时间段查，每次最多 50 条；时间参数也接受秒级时间戳。按 QQ 号拉黑/解除别人时，“对方”记被拉黑的人，不把当前对话者写错。
- 状态库同时建好待唤醒、未读、连发计数与睡眠状态的表。版本对不上时拒绝加载但不动数据；短连接超时 1 秒，读写失败只记 warning，不拖垮本轮。
- 加载时检查 AstrBot 的 `show_tool_use_status` 与 `streaming_response`，开着时记 warning（这两个开关会破坏“这轮什么都不发”）；检测到 webchat 平台时也记 warning（AstrBot 会直接发工具状态）。
- 加载完成打一行 `[whale_wake] 已加载`。
- `scripts/prompt_sizes.py`：提示词与工具说明合计上限 1200 字，`--json` 输出 `{"total": N, "within_limit": bool}`，超出时返回 1。
- 测试：除桩测试外，另有真实 AstrBot 4.29.4 容器里的加载测试，以及真实 `WakingCheckStage` / `StarRequestSubStage` 管道测试（被拉黑者发指令、只发唤醒前缀都不执行）。
