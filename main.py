"""鲸醒 —— 私聊里的门卫、不回、拉黑、全局排队与行动记录。

分层约定（照鲸群记忆的结构）：
    main.py          —— 平台适配层：钩子、LLM 工具、配置检查
    core/store.py    —— SQLite 状态库：行动记录、待唤醒、未读、拉黑、连发计数
    core/turn_lock.py—— 同一个机器人的私聊回合全局排队
    core/skip.py     —— 「不回」对历史与本轮行为的改写
    core/prompts.py  —— 给聊天模型的固定说明

挂点按 ROUND7-J0-VERIFY.md 的结论，并按审查修了几处：

- 门卫用 ``event_message_type(PRIVATE_MESSAGE, priority=sys.maxsize)``。
  J0 写的 200 只能压过指令（默认 0），压不过 AstrBot 内置的空 mention
  处理器（``maxsize - 1``）：被拉黑的人只发一个 ``/`` 时，那个处理器会先
  yield 一个 ProviderRequest，模型照常跑完才轮到门卫。所以门卫要排在它前面；
- 不回走 ``agent_stop_requested`` + ``on_agent_begin`` / ``on_agent_done``；
- 全局排队在 ``on_waiting_llm_request`` 拿锁，watcher 等本事件的 pipeline
  task 结束兜底；agent 跑完且消息发出后提前放锁，避免空 mention 的 60 秒
  会话等待白占全局锁。

这一版只做门卫、拉黑、不回、全局排队与行动记录。睡眠、唤醒、发给别的
私聊和管理页是后面两项，状态库已经为它们留好表；群聊与 cron 事件一律
放行，不记账。
"""

from __future__ import annotations

import sys
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .core import prompts
from .core import skip as skip_runtime
from .core.store import (
    ACTION_BLOCK,
    ACTION_SKIP,
    ACTION_UNBLOCK,
    DEFAULT_LOG_LIMIT,
    MAX_LOG_LIMIT,
    StateStore,
    format_action,
    parse_time,
)
from .core.turn_lock import DEFAULT_LEASE, DEFAULT_WAIT_TIMEOUT, GlobalTurnLock

PLUGIN_NAME = "astrbot_plugin_whale_wake"
LOG_PREFIX = "[whale_wake] "
# 配置页把两项排队设置收在「鲸醒」分组下；读配置时也认顶层同名键
CONFIG_GROUP = "wake"
# 门卫识别自己投的唤醒事件（J0：真实 aiocqhttp 的 message_id 是数字）
WAKE_MESSAGE_PREFIX = "whale-wake:"
# 门卫要比 AstrBot 内置的空 mention 处理器（maxsize - 1）更早
GATE_PRIORITY = sys.maxsize
OUT_OF_SCOPE = "鲸醒只管私聊，群聊和 cron 事件不处理。"
CRON_PLATFORM = "cron"


class WhaleWakePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self._init_state(Path(StarTools.get_data_dir(PLUGIN_NAME)))
        self._check_astrbot_switches()
        self._check_astrbot_runner()
        logger.info(LOG_PREFIX + f"已加载：数据目录 {self.data_dir}")

    def _init_state(self, data_dir: Path) -> None:
        """建状态库与全局排队锁；测试绕过 __init__ 时直接调用。"""
        self.data_dir = Path(data_dir)
        self.store = StateStore(self.data_dir / "whale_wake.sqlite3")
        self.store.init()
        self.turn_lock = GlobalTurnLock(
            wait_timeout=self._number("global_wait_timeout", DEFAULT_WAIT_TIMEOUT),
            lease=self._number("global_lease", DEFAULT_LEASE),
        )

    async def terminate(self):
        """卸载/重载时强制放掉旧锁并收掉 watcher，别让等待者永远卡住。"""
        await self.turn_lock.close()

    # ============================================================ 配置

    def _cfg(self, key: str, default):
        cfg = self.config or {}
        group = cfg.get(CONFIG_GROUP)
        if isinstance(group, dict) and key in group:
            return group[key]
        return cfg.get(key, default)

    def _number(self, key: str, default: float) -> float:
        try:
            value = float(self._cfg(key, default))
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    def _astrbot_config(self) -> dict:
        """读 AstrBot 的全局配置；取不到按空字典处理。"""
        try:
            getter = getattr(self.context, "get_config", None)
            if not callable(getter):
                return {}
            conf = getter()
            return conf if isinstance(conf, dict) else {}
        except Exception:  # noqa: BLE001 - 配置结构随版本变化，读不到就不管
            return {}

    def _check_astrbot_switches(self) -> None:
        """不回的前提：工具状态与流式响应都关着（J0）。

        工具状态打开时会多发一条「调用工具」，流式响应打开时已经流出去的
        片段收不回来，两种情况都会让「这轮什么都不发」不成立。插件只记
        warning，不改 AstrBot 的配置。
        """
        settings = self._astrbot_config().get("provider_settings")
        settings = settings if isinstance(settings, dict) else {}
        for key, label in (
            ("show_tool_use_status", "工具调用状态"),
            ("streaming_response", "流式响应"),
        ):
            if settings.get(key):
                logger.warning(
                    LOG_PREFIX
                    + f"AstrBot 的「{label}」开着：wake_skip 无法保证这轮什么都不发，"
                    "建议在 AstrBot 配置里关掉。"
                )
        platforms = self._astrbot_config().get("platform")
        if isinstance(platforms, list) and any(
            isinstance(item, dict) and str(item.get("type")) == "webchat"
            for item in platforms
        ):
            logger.warning(
                LOG_PREFIX
                + "检测到 webchat 平台：AstrBot 会直接发送工具状态，"
                "wake_skip 在那个平台上无法保证这轮完全静默。"
            )

    def _check_astrbot_runner(self) -> None:
        """第三方 runner 没有 on_waiting_llm_request，全局排队不会生效。"""
        runner = self._astrbot_config().get("agent_runner")
        runner = runner if isinstance(runner, dict) else {}
        runner_type = str(runner.get("runner_type") or "local")
        if runner_type != "local":
            logger.warning(
                LOG_PREFIX
                + f"AstrBot 的 agent_runner.runner_type 是「{runner_type}」："
                "第三方 runner 不走 on_waiting_llm_request，全局排队不会生效。"
            )

    # ============================================================ 门卫

    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE, priority=GATE_PRIORITY
    )
    async def gate_blocked(self, event: AstrMessageEvent):
        """门卫：被拉黑的人发来的私聊整条停下，指令也一样。

        优先级必须高于 AstrBot 内置的空 mention 处理器（maxsize - 1）和
        指令（默认 0）：只发一个 ``/`` 时，空 mention 处理器会先 yield 一个
        ProviderRequest 并立刻跑模型，门卫排不到前面就拦不住。被拉黑者的
        普通消息、普通指令、管理员指令都靠 ``stop_event()`` 拦下，不唤醒、
        不写历史；群聊与 cron 事件不在处理范围。只有她自己用 wake_unblock
        或以后的管理页解封入口能解除。
        """
        if not self._is_private_user_event(event):
            return
        if self._is_own_wake(event):
            return
        try:
            blocked = self.store.is_blocked(
                event.get_platform_id(), event.get_sender_id()
            )
        except Exception:  # noqa: BLE001 - 状态库出问题不能把消息丢掉
            logger.warning(LOG_PREFIX + "读取黑名单失败，这条消息按未拉黑处理")
            return
        if blocked:
            event.stop_event()

    @staticmethod
    def _is_own_wake(event: AstrMessageEvent) -> bool:
        """唤醒用的合成事件是我们自己投的，不算对方发来的消息。"""
        message_obj = getattr(event, "message_obj", None)
        message_id = str(getattr(message_obj, "message_id", "") or "")
        return message_id.startswith(WAKE_MESSAGE_PREFIX)

    @staticmethod
    def _is_private_user_event(event: AstrMessageEvent) -> bool:
        """只处理真实用户发来的私聊；cron 合成事件虽然也算私聊，但一律放行。"""
        if not event.is_private_chat():
            return False
        return str(event.get_platform_name()) != CRON_PLATFORM

    # ======================================================== 全局排队

    @filter.on_waiting_llm_request()
    async def queue_private_turn(self, event: AstrMessageEvent):
        """私聊回合进全局队列；群聊与 cron 直接放行。"""
        if not self._is_private_user_event(event):
            return
        await self.turn_lock.enter(event)

    @filter.after_message_sent()
    async def release_after_message(self, event: AstrMessageEvent):
        """消息发出后放掉全局锁；本轮 agent 还没跑完时不动。"""
        self.turn_lock.release_if_agent_done()

    # ===================================================== 提示词与工具

    @filter.on_llm_request()
    async def inject_private_guidance(
        self, event: AstrMessageEvent, req: ProviderRequest
    ):
        """私聊的系统提示词后面追加鲸醒说明；群聊与 cron 保持不变。"""
        if not self._is_private_user_event(event):
            return
        current = req.system_prompt or ""
        if prompts.MARKER in current:
            return
        guidance = prompts.guidance()
        req.system_prompt = f"{current}\n\n{guidance}" if current else guidance

    @filter.on_agent_begin()
    async def remember_turn_start(self, event: AstrMessageEvent, run_context):
        """记下本轮开始的消息位置，供 wake_skip 收尾时截回。"""
        if not self._is_private_user_event(event):
            return
        event.set_extra(skip_runtime.SKIP_BEGIN, skip_runtime.mark_begin(run_context))

    @filter.on_agent_done()
    async def rewrite_skip_turn(
        self, event: AstrMessageEvent, run_context, llm_response: LLMResponse
    ):
        """本轮调用过 wake_skip 时改写历史；同时决定这轮何时放全局锁。"""
        skipped = bool(event.get_extra(skip_runtime.SKIP_FLAG))
        try:
            if skipped:
                begin = event.get_extra(skip_runtime.SKIP_BEGIN)
                outcome = skip_runtime.apply(run_context, begin)
                if outcome == skip_runtime.OUTCOME_UNAVAILABLE:
                    logger.warning(LOG_PREFIX + "没能在历史里补上「这次我选择不回」")
                # 一个事件可能再次进入 agent，处理完就清掉，别让下一轮误改历史
                event.set_extra(skip_runtime.SKIP_FLAG, False)
                event.set_extra(skip_runtime.SKIP_BEGIN, None)
        finally:
            self.turn_lock.mark_agent_done()
            # 不回、模型报错或这轮本来就没有可发的正文：agent 结束就是这轮结束；
            # 正常回复要等消息发完再放锁（release_after_message）。
            if (
                skipped
                or getattr(llm_response, "role", "") == "err"
                or not self._response_has_content(llm_response)
            ):
                self.turn_lock.release_current()

    @staticmethod
    def _response_has_content(llm_response) -> bool:
        """这一轮的最终回复会不会发出内容；空回复/None 不会走发送阶段。"""
        if llm_response is None:
            return False
        if getattr(llm_response, "completion_text", ""):
            return True
        chain = getattr(llm_response, "result_chain", None)
        return bool(getattr(chain, "chain", None))

    @filter.llm_tool(name="wake_skip")
    async def wake_skip(self, event: AstrMessageEvent, reason: str = "") -> str:
        """这轮什么都不发，先结束工具调用循环；下一条消息照常处理。

        调用时不要同时说话：同一个响应里已经说出的文字会先发出去。
        reason 只写进行动记录，不会进对话历史。

        Args:
            reason(string): 这次不回的原因，只记进行动记录
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        event.set_extra(skip_runtime.SKIP_FLAG, True)
        # J0：这个标记让工具循环在下一个停止检查点结束，不再调用模型
        event.set_extra("agent_stop_requested", True)
        self._record(ACTION_SKIP, event, reason=reason)
        return "（已记录：这轮不回）"

    @filter.llm_tool(name="wake_block")
    async def wake_block(
        self, event: AstrMessageEvent, target: str = "", reason: str = ""
    ) -> str:
        """把某个人拉进黑名单，之后他发来的私聊消息和指令都不执行，也不唤醒你。

        拉黑按机器人和 QQ 号记。只有你能解除，用 wake_unblock。

        Args:
            target(string): QQ 号，或当前会话里对方的名字；留空表示当前会话的这个人
            reason(string): 拉黑的原因，记进行动记录
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        platform_id = event.get_platform_id()
        sender_id = str(event.get_sender_id())
        peer_name = event.get_sender_name() or ""
        target = str(target or "").strip()
        if target and target != sender_id and target != peer_name:
            if not target.isdigit():
                return "只能拉黑 QQ 号，或当前私聊里的这个人。"
            sender_id, peer_name = target, ""
        try:
            if self.store.is_blocked(platform_id, sender_id):
                return "这个人已经在黑名单里。"
            self.store.add_block(platform_id, sender_id, peer_name, reason)
        except Exception:  # noqa: BLE001 - 状态库出错时给模型一条可重试的回执
            logger.warning(LOG_PREFIX + "写入黑名单失败")
            return "黑名单暂时写不进去，等会儿再试。"
        self._record(
            ACTION_BLOCK, event, reason=reason, target=sender_id, peer_name=peer_name
        )
        admins = self._astrbot_config().get("admins_id")
        if isinstance(admins, list) and sender_id in {str(item) for item in admins}:
            logger.warning(
                LOG_PREFIX
                + "拉黑了一个 AstrBot 管理员；管理页解封入口还没做，"
                "聊天里也没有解封指令，只有机器人自己能解除。"
            )
        logger.info(LOG_PREFIX + "拉黑了一个私聊对象")
        return "已拉黑。之后他发来的消息和指令都不会再处理。"

    @filter.llm_tool(name="wake_unblock")
    async def wake_unblock(self, event: AstrMessageEvent, target: str = "") -> str:
        """解除拉黑。在别的私聊里也可以，按 QQ 号或黑名单里的名字指定。

        只有你能调用；聊天里没有对应的解封指令。

        Args:
            target(string): QQ 号，或黑名单里的名字
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        platform_id = event.get_platform_id()
        target = str(target or "").strip()
        if not target:
            return "target 填 QQ 号，或黑名单里的名字。"
        sender_id = target if target.isdigit() else ""
        try:
            record = None
            if not sender_id:
                matches = self.store.find_blocks_by_name(platform_id, target)
                if len(matches) > 1:
                    return "黑名单里有不止一个人叫这个名字，请改用 QQ 号。"
                if matches:
                    record = matches[0]
                    sender_id = record.sender_id
            if not sender_id:
                return "黑名单里没有这个人。"
            if record is None:
                record = self.store.get_block(platform_id, sender_id)
            if not self.store.remove_block(platform_id, sender_id):
                return "黑名单里没有这个人。"
        except Exception:  # noqa: BLE001 - 状态库出错时给模型一条可重试的回执
            logger.warning(LOG_PREFIX + "解除拉黑失败")
            return "黑名单暂时读不出来，等会儿再试。"
        blocked_name = record.peer_name if record is not None else ""
        self._record(
            ACTION_UNBLOCK, event, target=sender_id, peer_name=blocked_name
        )
        logger.info(LOG_PREFIX + "解除了一条拉黑")
        return "已解除拉黑。"

    @filter.llm_tool(name="wake_log")
    async def wake_log(
        self,
        event: AstrMessageEvent,
        start: str = "",
        end: str = "",
        limit: int = DEFAULT_LOG_LIMIT,
    ) -> str:
        """查看你自己的行动记录：醒来、睡下、不回、约唤醒、拉黑等，只记动作不记内容。

        Args:
            start(string): 起始时间，如 2026-11-27 或 2026-11-27 10:00，留空表示不限
            end(string): 结束时间，格式同上，留空表示不限
            limit(int): 最多返回几条，默认 20，最多 50
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        try:
            start_ts = parse_time(start)
            end_ts = parse_time(end, end_of_day=True)
        except ValueError as exc:
            return str(exc)
        if start_ts is not None and end_ts is not None and start_ts > end_ts:
            return "开始时间晚于结束时间。"
        try:
            count = int(limit)
        except (TypeError, ValueError):
            count = DEFAULT_LOG_LIMIT
        count = max(1, min(count, MAX_LOG_LIMIT))
        try:
            records = self.store.query_actions(start_ts, end_ts, count)
        except Exception:  # noqa: BLE001 - 读不出来时别把工具异常扔给模型
            logger.warning(LOG_PREFIX + "读取行动记录失败")
            return "行动记录暂时读不出来，等会儿再试。"
        if not records:
            return "这段时间没有行动记录。"
        return "\n".join(format_action(record) for record in records)

    # ============================================================ 内部

    def _record(
        self,
        action: str,
        event: AstrMessageEvent,
        *,
        reason: str = "",
        target: str = "",
        peer_name: str | None = None,
    ) -> None:
        """记一条行动：只写动作、会话、对方称呼与调用方给的原因/目标。"""
        try:
            self.store.record_action(
                action,
                platform_id=event.get_platform_id(),
                umo=event.unified_msg_origin,
                peer_name=event.get_sender_name() if peer_name is None else peer_name,
                target=target,
                reason=reason,
            )
        except Exception:  # noqa: BLE001 - 行动记录失败不能拖垮这一轮
            logger.warning(LOG_PREFIX + "行动记录写入失败")
