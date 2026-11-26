# 更新日志

## v0.1.0-dev.1

### 新增

- 新插件「鲸醒」（PLAN 3.13.6）。只管私聊，群聊与 cron 事件一律放行；睡眠、唤醒、发给别的私聊和管理页在后续版本提供。
- 门卫：`event_message_type(PRIVATE_MESSAGE, priority=maxsize)` + `stop_event()`。优先级高于 AstrBot 内置的空 mention 处理器（`maxsize - 1`）：被拉黑的人只发一个唤醒前缀也会被拦下，不会先跑一轮模型。被拉黑的人发来的普通消息、普通指令、管理员指令都不执行、不唤醒、不写历史。cron 事件不记账，状态库读不出来时门卫放行并记 warning。
- 拉黑：`wake_block` / `wake_unblock`，按「机器人 + QQ 号」记。拉黑按 QQ 号或当前会话里的人名指定；解除可以在别的私聊里按 QQ 号或黑名单里的名字做，聊天里没有解封指令。只有模型自己（工具）能解除。拉黑管理员时记 warning（管理页解封入口还没做）。
- 不回：`wake_skip(reason)`。工具里置 `agent_stop_requested` 结束工具循环；`on_agent_begin` 记下本轮的当前用户消息（对象 + 指纹），`on_agent_done` 截回该位置并追加一条“（这次我选择不回）”，上下文压缩替换 messages 后也能找到边界。`reason` 只进行动记录，不进历史。模型在同一个响应里已经说出文字时（PLAN 3.13.2 重跑复核），保留那段文字、不追加标记，并把 abort 脚手架和 tool_calls 去掉，免得用户没发过的内容被重放。
- 全局排队：`on_waiting_llm_request` 按 `platform_id` 拿锁，锁按 pipeline task 记（AstrBot 空 mention 的 `copy.copy(event)` 不会带着旧 token 跳过排队）；同一 task 第二次挂钩直接放行；等待上限 120 秒、租约 600 秒，超时放行并记 warning。agent 跑完且消息发出后提前放锁，空 mention 的 60 秒会话等待不再白占全局锁；watcher 仍等 pipeline task 结束兜底，卸载时强制放锁。两项都可在插件配置里调整。第三方 runner 不生效时加载会记 warning。
- 行动记录：插件数据目录下的一个 SQLite 文件，只记动作、会话、对方称呼、原因/目标，不记消息正文与记忆正文，全量保留。`wake_log(start?, end?, limit?)` 按时间段查，每次最多 50 条；时间参数也接受秒级时间戳。按 QQ 号拉黑/解除别人时，“对方”记被拉黑的人，不把当前对话者写错。
- 状态库同时建好待唤醒、未读、连发计数与睡眠状态的位置，供后续版本使用。版本对不上时拒绝加载但不动数据；短连接超时 1 秒，读写失败只记 warning，不拖垮本轮。
- 加载时检查 AstrBot 的 `show_tool_use_status` 与 `streaming_response`，开着时记 warning（这两个开关会破坏“这轮什么都不发”）；检测到 webchat 平台时也记 warning（AstrBot 会直接发工具状态）。
- 加载完成打一行 `[whale_wake] 已加载`。
- `scripts/prompt_sizes.py`：提示词与工具说明合计上限 1200 字，`--json` 输出 `{"total": N, "within_limit": bool}`，超出时返回 1。
- 测试：除桩测试外，另有真实 AstrBot 4.29.4 容器里的加载测试，以及真实 `WakingCheckStage` / `StarRequestSubStage` 管道测试（被拉黑者发指令、只发唤醒前缀都不执行）。
