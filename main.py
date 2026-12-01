"""鲸醒 —— 私聊里的门卫、不回、睡眠、唤醒、拉黑、主动发消息、全局排队与行动记录。

分层约定（照鲸群记忆的结构）：
    main.py          —— 平台适配层：钩子、LLM 工具、配置检查、合成唤醒事件
    web_api.py       —— WebUI 管理页的后端接口（页面在 pages/wake）
    core/store.py    —— SQLite 状态库：行动记录、待唤醒、未读、拉黑、连发计数
    core/segmentation.py —— 主动消息的分段（从补记插件吸收）
    core/turn_lock.py—— 同一个机器人的私聊回合全局排队
    core/skip.py     —— 「不回」对历史与本轮行为的改写
    core/wake.py     —— 睡眠、未读、约唤醒、上限与定时（纯逻辑）
    core/prompts.py  —— 给聊天模型的固定说明与近况块

挂点按 ROUND7-J0-VERIFY.md 的结论，并按审查修了几处：

- 门卫用 ``event_message_type(PRIVATE_MESSAGE, priority=sys.maxsize)``。
  J0 写的 200 只能压过指令（默认 0），压不过 AstrBot 内置的空 mention
  处理器（``maxsize - 1``）：被拉黑的人只发一个 ``/`` 时，那个处理器会先
  yield 一个 ProviderRequest，模型照常跑完才轮到门卫。所以门卫要排在它前面；
- 不回走 ``agent_stop_requested`` + ``on_agent_begin`` / ``on_agent_done``；
- 全局排队在 ``on_waiting_llm_request`` 拿锁，watcher 等本事件的 pipeline
  task 结束兜底；agent 跑完且消息发出后提前放锁，避免空 mention 的 60 秒
  会话等待白占全局锁；拿到锁后再查一次黑名单，排队期间被拉黑的停掉这一轮
  并放锁，读不出黑名单时照门卫的做法放行并记 warning；
- 唤醒走 ``StarTools.create_message`` + ``create_event``（J0 问题 2）：
  合成一个 ``message_id`` 以 ``whale-wake:`` 开头的私聊事件，正文写成
  「系统提醒」口吻，``sender`` 填目标 QQ。这样它会走完整管道，插件自己的
  ``on_llm_request``、会话锁、历史与分段发送都照常生效；
- 睡着时收到的私聊在门卫里补进目标会话历史并记未读，补历史时按 J0 问题 4
  拿目标会话锁（``core/session_lock.py`` 包了唯一一处非公开 import）；
- 跨私聊交接由目标模型决定是否发送。只在明确批准后按目标配置发送，并把
  实际发出的正文补入目标历史。模型和发布都受目标会话锁保护。
- 连发限制同时算 ``whale_handoff_to_chat`` 与自我唤醒那一轮在原会话发出的回复；对方
  一直没回、已经连发 2 条时，到点的唤醒不发起，只记一条「对方没回，跳过」；
- 内置的 ``send_message_to_user`` 在 ``on_llm_request`` 里从这一轮的工具集
  摘掉（私聊和群聊都摘），cron 的 ``_woke_main_agent`` 不走这个钩子，不受
  影响；摘掉以后她发不了图片和文件，``whale_handoff_to_chat`` 只发文字。

群聊与 cron 事件一律放行，不记账。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from collections import deque
from contextvars import Context as TaskContext
from dataclasses import replace
from pathlib import Path

from astrbot.api import AstrBotConfig, ToolSet, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.platform import MessageMember, MessageType
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .core import handoff as handoffs
from .core import prompts
from .core import segmentation
from .core import silent_output
from .core import skip as skip_runtime
from .core.sleep_request import fixed_times
from .core.session_lock import acquire_lock, hold_lock
from .core.store import (
    ACTION_BLOCK,
    ACTION_HANDOFF_QUEUED,
    ACTION_HANDOFF_SKIPPED,
    ACTION_LIST_ACTIONS,
    ACTION_SEND,
    ACTION_SKIP,
    ACTION_SLEEP_OPINION,
    ACTION_UNBLOCK,
    ACTION_WAKE,
    CALL_ONLY_ACTIONS,
    MAX_THREAD_MESSAGES,
    ActionRecord,
    DEFAULT_LOG_LIMIT,
    MAX_LOG_LIMIT,
    StateStore,
    format_action,
    format_action_brief,
    format_action_reason,
    parse_time,
    read_action_keep_days,
    read_max_handoff_turns,
    read_thread_reply_delay_seconds,
)
from .core.turn_lock import DEFAULT_LEASE, DEFAULT_WAIT_TIMEOUT, GlobalTurnLock
from .core.wake import (
    MANUAL_WAKE_REASON,
    MAX_UNANSWERED_SENDS,
    ROUND_SCHEDULED,
    ROUND_THREAD,
    WakeRound,
    WakeRuntime,
)
from .web_api import WakeDashboard

PLUGIN_NAME = "astrbot_plugin_whale_wake"
LOG_PREFIX = "[whale_wake] "
# 配置页把排队与唤醒设置收在「鲸醒」分组下；读配置时也认顶层同名键
CONFIG_GROUP = "wake"
# 管理员叫醒她的指令，可配置；默认 /wake
DEFAULT_WAKE_COMMAND = "/wake"
# 门卫识别自己投的唤醒事件（J0：真实 aiocqhttp 的 message_id 是数字）
WAKE_MESSAGE_PREFIX = "whale-wake:"
# 合成唤醒在 on_agent_begin 时把类型记在事件上，发完消息据此决定是否记连发
WAKE_KIND_EXTRA = "_whale_wake_round_kind"
WAKE_RESERVATION_EXTRA = "_whale_wake_reservation"
# 递话线程的下一轮在事件上记线程 ID，注入钩子据此附上完整记录
THREAD_WAKE_EXTRA = "_whale_wake_thread_id"
# 同一事件的 on_llm_request 可能触发两次，线程提醒只准备一次
THREAD_WAKE_PREPARED = "_whale_wake_thread_prepared"
# 自己投过的唤醒编号也写进状态库，热重载后新实例仍能认出来
OWN_WAKE_META = "own_wake_ids"
# 只读线程工具：结果只服务当轮，回合结束后从历史里摘掉
THREAD_READ_TOOL = "whale_read_thread"
# whale_read_thread 一次最多返回最近这么多条（PLAN 3.14.1）
MAX_THREAD_READ = 20
# 内置的主动消息工具：WebUI 关不掉，由 on_llm_request 从这一轮的工具集里摘掉
BUILTIN_SEND_TOOL = "send_message_to_user"
# 门卫要比 AstrBot 内置的空 mention 处理器（maxsize - 1）更早
GATE_PRIORITY = sys.maxsize
OUT_OF_SCOPE = "鲸醒只管私聊，群聊和 cron 事件不处理。"
CRON_PLATFORM = "cron"
# 只记最近这么多条自己投的唤醒事件/待收尾的唤醒轮，别让内存一直长
OWN_WAKE_HISTORY = 1000
WAKE_ROUND_HISTORY = 1000
# 睡着时补历史用的媒体占位符；文字正文照原样写
MEDIA_PLACEHOLDER = {
    "Image": "[图片]",
    "Record": "[语音]",
    "Video": "[视频]",
    "File": "[文件]",
    "At": "[@用户]",
    "Face": "[表情]",
    "Reply": "[引用]",
    "Forward": "[转发]",
    "Node": "[转发]",
    "Nodes": "[转发]",
    "Poke": "[戳一戳]",
    "Json": "[卡片]",
    "Location": "[位置]",
    "Share": "[链接]",
    "Music": "[音乐]",
}
NON_TEXT_PLACEHOLDER = "[非文字消息]"
# whale_handoff_to_chat 等目标会话锁的短超时；J0 只要求"短超时"，5 秒是保守取值
SEND_LOCK_TIMEOUT = 5.0
HANDOFF_REVIEW_TIMEOUT = 60.0
SLEEP_OWNER_EXTRA = "whale_sleep_pipeline_owner"
# 主动发消息写进历史时的开头标记（PLAN 3.13.6）
PROACTIVE_HISTORY_PREFIX = "（主动发的）"
# 近况块里「挂着几个唤醒」的显示上限，块的长度因此有固定上界
PENDING_DISPLAY_CAP = 99


def _pending_label(count: int) -> str:
    """唤醒数量的显示值：超过 99 个用 99+，避免近况块随数字变长。"""
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = 0
    if value > PENDING_DISPLAY_CAP:
        return f"{PENDING_DISPLAY_CAP}+"
    return str(max(0, value))


class WhaleWakePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self._init_state(Path(StarTools.get_data_dir(PLUGIN_NAME)))
        self._silent_output = silent_output.install()
        try:
            self._silent_output.__enter__()
        except ImportError:
            self._silent_output = None
            logger.warning(LOG_PREFIX + "无法启用鲸醒静默输出缓冲")
        self._check_astrbot_runner()
        self._check_wake_environment()
        # 管理页：拉黑名单/解封、待唤醒/取消、行动记录与睡眠状态
        self.dashboard = WakeDashboard(self)
        self.dashboard.register()
        # 冷启动时插件比平台适配器先加载（AstrBot 在 plugin_manager.reload()
        # 之后才 platform_manager.initialize()），这时补发会找不到平台；等
        # on_astrbot_loaded 再启动。热重载时平台已经在了，可以直接启动。
        if self._platforms_ready():
            self._start_wake_runtime()
        logger.info(LOG_PREFIX + f"已加载：数据目录 {self.data_dir}")

    def _init_state(self, data_dir: Path) -> None:
        """建状态库、全局排队锁与唤醒运行时；测试绕过 __init__ 时直接调用。"""
        self.data_dir = Path(data_dir)
        self.store = StateStore(self.data_dir / "whale_wake.sqlite3")
        self.store.init()
        self.turn_lock = GlobalTurnLock(
            wait_timeout=self._number("global_wait_timeout", DEFAULT_WAIT_TIMEOUT),
            lease=self._number("global_lease", DEFAULT_LEASE),
        )
        self.wake_runtime = WakeRuntime(
            self.store, self._commit_wake_round,
            sleep_schedule=fixed_times(self._cfg("sleep_request_times", [])),
            platforms=self._sleep_platforms,
        )
        self._wake_start_task: asyncio.Task | None = None
        self._own_wake_ids: set[str] = set()
        self._own_wake_order: deque[str] = deque(maxlen=OWN_WAKE_HISTORY)
        self._load_own_wakes()
        self._wake_rounds: dict[str, WakeRound] = {}
        self._wake_round_order: deque[str] = deque(maxlen=WAKE_ROUND_HISTORY)
        self._warned_llm_off: set[str] = set()
        self._handoff_tasks: set[asyncio.Task] = set()
        self._handoff_closed = False
        self._bot_logins: dict[str, tuple[str, object, float, str]] = {}
        self._purge_task: asyncio.Task | None = None

    def _load_own_wakes(self) -> None:
        """从状态库恢复自己投过的唤醒编号。

        AstrBot 热重载会清掉 handler 注册表，但平台事件队列还在；旧实例
        投进去、还没跑完的合成唤醒会被新实例收到。编号只在本进程内存里
        认不出来，就会把线程提醒当成真实私聊。这个列表跟着状态库走，
        新实例启动时先装回内存，门卫的判断不变。
        """
        try:
            raw = self.store.get_meta(OWN_WAKE_META)
            stored = json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001 - 旧库读不出来就按空列表处理
            logger.warning(LOG_PREFIX + "读取唤醒编号失败")
            return
        if not isinstance(stored, list):
            return
        for message_id in stored[-OWN_WAKE_HISTORY:]:
            if (
                isinstance(message_id, str)
                and message_id.startswith(WAKE_MESSAGE_PREFIX)
                and message_id not in self._own_wake_ids
            ):
                self._own_wake_ids.add(message_id)
                self._own_wake_order.append(message_id)

    def _persist_own_wakes(self) -> None:
        """把当前认识的唤醒编号写回状态库；写失败只影响热重载识别。"""
        try:
            self.store.set_meta(
                OWN_WAKE_META, json.dumps(list(self._own_wake_order))
            )
        except Exception:  # noqa: BLE001 - 不能因为记不住编号挡住宿主
            logger.warning(LOG_PREFIX + "保存唤醒编号失败")

    async def initialize(self):
        """插件被激活后异步清一次过期行动记录，不阻塞启动（PLAN 3.14.2）。"""
        if self._purge_task is not None and not self._purge_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._purge_task = loop.create_task(self._purge_old_actions())

    async def _purge_old_actions(self) -> None:
        try:
            removed = await self.store.purge_old_actions(
                read_action_keep_days(self.config)
            )
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响插件加载
            logger.warning(LOG_PREFIX + f"清理过期行动记录失败（{type(exc).__name__}）")
            return
        if removed:
            logger.info(LOG_PREFIX + f"已清理 {removed} 条过期行动记录")

    async def terminate(self):
        """卸载/重载时收掉定时任务、摘掉管理页路由、强制放掉旧锁。"""
        self._handoff_closed = True
        purge_task = self._purge_task
        self._purge_task = None
        if purge_task is not None and not purge_task.done():
            purge_task.cancel()
            await asyncio.gather(purge_task, return_exceptions=True)
        tasks = tuple(self._handoff_tasks)
        for task in tasks:
            task.cancel()
        dashboard = getattr(self, "dashboard", None)
        if dashboard is not None:
            dashboard.unregister()
        start_task = self._wake_start_task
        self._wake_start_task = None
        if start_task is not None and not start_task.done():
            start_task.cancel()
            await asyncio.gather(start_task, return_exceptions=True)
        await self.wake_runtime.stop()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.turn_lock.close()
        if guard := getattr(self, "_silent_output", None):
            guard.__exit__(None, None, None)

    @filter.on_astrbot_loaded()
    async def start_wake_runtime(self):
        """AstrBot 启动完成、平台适配器都在了，这时才补发错过的唤醒。"""
        self._start_wake_runtime()

    def _platforms_ready(self) -> bool:
        """平台适配器是不是已经初始化；冷启动时为 False。"""
        manager = getattr(self.context, "platform_manager", None)
        getter = getattr(manager, "get_insts", None)
        if not callable(getter):
            return False
        try:
            return bool(getter())
        except Exception:  # noqa: BLE001 - 读不到就按没准备好处理
            return False

    def _sleep_platforms(self) -> list[str]:
        manager = getattr(self.context, "platform_manager", None)
        getter = getattr(manager, "get_insts", None)
        if not callable(getter):
            return []
        return [
            meta.id for adapter in getter()
            if (meta := adapter.meta()).id and meta.name != CRON_PLATFORM
        ]

    def _start_wake_runtime(self) -> None:
        """启动唤醒定时任务；没有运行中的事件循环（测试）时留给调用方。"""
        if self._wake_start_task is not None and not self._wake_start_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._wake_start_task = loop.create_task(self.wake_runtime.start())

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

    def _check_wake_environment(self) -> None:
        """合成唤醒事件在 AstrBot 里的几个前提，不利时提醒一句。

        J0 说过私聊唤醒前缀和白名单；另外全局关闭 LLM、提供商唤醒前缀
        非空也会让合成事件在管道里被静默丢掉。
        """
        settings = self._astrbot_config().get("platform_settings")
        settings = settings if isinstance(settings, dict) else {}
        if settings.get("friend_message_needs_wake_prefix"):
            logger.warning(
                LOG_PREFIX
                + "AstrBot 的 platform_settings.friend_message_needs_wake_prefix 开着："
                "合成唤醒事件会被静默丢掉，睡眠/唤醒不会生效。"
            )
        whitelist = settings.get("id_whitelist")
        if isinstance(whitelist, list) and whitelist:
            logger.warning(
                LOG_PREFIX
                + "AstrBot 的私聊访问白名单开着：确认要唤醒的会话 umo 都在名单里，"
                "否则合成唤醒事件会被静默丢掉。"
            )
        provider = self._astrbot_config().get("provider_settings")
        provider = provider if isinstance(provider, dict) else {}
        if provider.get("enable") is False:
            logger.warning(
                LOG_PREFIX
                + "AstrBot 的 provider_settings.enable 关着：合成唤醒事件不会进模型，"
                "睡眠/唤醒与未读提示都不会生效。"
            )
        if str(provider.get("wake_prefix") or "").strip():
            logger.warning(
                LOG_PREFIX
                + "AstrBot 的 provider_settings.wake_prefix 非空：合成唤醒正文不以"
                "这个前缀开头，会在 agent 子阶段被静默丢掉。"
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
        """门卫：被拉黑的人整条停下；睡着时收到的私聊补历史、记未读。

        优先级必须高于 AstrBot 内置的空 mention 处理器（maxsize - 1）和
        指令（默认 0）：只发一个 ``/`` 时，空 mention 处理器会先 yield 一个
        ProviderRequest 并立刻跑模型，门卫排不到前面就拦不住。被拉黑者的
        普通消息、普通指令、管理员指令都靠 ``stop_event()`` 拦下，不唤醒、
        不写历史；群聊与 cron 事件不在处理范围。只有她自己用 wake_unblock
        或管理页的解封入口能解除。

        睡着时，真实私聊不叫醒她：补进各自会话的历史并记成未读。管理员
        发的唤醒指令例外，放行给 :meth:`admin_wake`；被拉黑的人仍然先被拦下。
        """
        if not self._is_private_user_event(event):
            return
        own_wake = self._is_own_wake(event)
        if not own_wake:
            self._remember_self_id(event)
        if self._is_blocked(event):
            # 合成唤醒也要查：投递之后、开跑之前被拉黑的人不能再得到一轮
            event.stop_event()
            return
        if own_wake:
            wake_round = self._pending_wake_round(event)
            if wake_round is not None and wake_round.kind in (ROUND_SCHEDULED, ROUND_THREAD):
                # The streaming response stage skips delivery bookkeeping.
                event.set_extra("enable_streaming", False)
            if wake_round is not None and wake_round.kind == ROUND_THREAD:
                event.set_extra(THREAD_WAKE_EXTRA, wake_round.thread_id)
            self._track_sleep_turn(event)
            return
        if self._is_admin(event) and self._is_wake_command(event):
            # 指令不是普通私聊，不应记未读或影响睡眠申请与连发计数。
            return
        self.wake_runtime.sleep_requests.user_message(
            event.get_platform_id(), event.unified_msg_origin
        )
        self._track_sleep_turn(event)
        # 对方回了一条真实消息：记下称呼（供交接和行动记录用），
        # 并把主动消息的连发计数清零（PLAN 3.13.6）。
        self._remember_peer(event)
        try:
            self.store.reset_send_streak(
                event.get_platform_id(), event.unified_msg_origin
            )
        except Exception:  # noqa: BLE001 - 计数没清掉不影响这条消息
            logger.warning(LOG_PREFIX + "清零连发计数失败")
        if not self.wake_runtime.is_sleeping(event.get_platform_id()):
            event.set_extra(handoffs.REAL_TURN, id(event))
            return
        if await self._backfill_sleeping_message(event):
            event.stop_event()
        else:
            # 补历史失败：继续停住会把这条消息彻底丢掉（既不在历史里，也
            # 不进模型）。宁可让这一条例外消息正常跑一轮，也不静默吞消息。
            logger.warning(
                LOG_PREFIX + "睡着时补历史失败，这条消息按正常消息放行，避免丢消息"
            )

    def _is_blocked(self, event: AstrMessageEvent) -> bool:
        """这个人是不是被拉黑了；状态库读不出来时按未拉黑处理（与门卫一致）。"""
        try:
            return bool(
                self.store.is_blocked(
                    event.get_platform_id(), event.get_sender_id()
                )
            )
        except Exception:  # noqa: BLE001 - 状态库出问题不能把消息丢掉
            logger.warning(LOG_PREFIX + "读取黑名单失败，这条消息按未拉黑处理")
            return False

    @filter.permission_type(filter.PermissionType.ADMIN, raise_error=False)
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def admin_wake(self, event: AstrMessageEvent):
        """管理员发唤醒指令时叫醒她，并在发指令的私聊里发起一轮。

        指令名字在插件配置的 ``wake_command`` 里改，默认 ``/wake``。
        ``permission_type(ADMIN, raise_error=False)`` 让非管理员的同名消息
        被静默跳过（J0 关于 ``WakingCheckStage`` 权限回执的结论）。
        AstrBot 的指令在模块导入时注册，那时还读不到插件配置，所以这里用
        一个私聊监听器匹配配置里的名字；权限过滤与指令一致。
        """
        if not self._is_private_user_event(event):
            return
        if not self._is_wake_command(event):
            return
        if not self._is_admin(event) or self._is_own_wake(event):
            return
        try:
            await self.wake_runtime.wake(
                MANUAL_WAKE_REASON,
                platform_id=event.get_platform_id(),
                umo=event.unified_msg_origin,
                peer_name=event.get_sender_name() or "",
                manual=True,
            )
        except Exception:  # noqa: BLE001 - 状态库出错也得把指令停下来
            logger.warning(LOG_PREFIX + "管理员唤醒失败")
        finally:
            # 指令消息不再进模型，免得模型回一句「wake」
            event.stop_event()

    def _is_own_wake(self, event: AstrMessageEvent) -> bool:
        """唤醒用的合成事件是我们自己投的，不算对方发来的消息。

        不能只看 ``message_id`` 前缀：webchat / OpenAPI 的 message_id 由
        客户端提供，伪造 ``whale-wake:`` 就能绕过门卫。必须同时是这个小
        进程里刚生成并登记过的随机编号。
        """
        message_obj = getattr(event, "message_obj", None)
        message_id = str(getattr(message_obj, "message_id", "") or "")
        # 真实平台的消息编号是数字（J0：aiocqhttp 的 message_id），不可能以
        # ``whale-wake:`` 开头，所以前缀检查不会误伤真实消息；但光有前缀也
        # 不算数，还必须命中本进程刚生成的随机 UUID。两道检查缺一不可，
        # 维护时不要删掉 startswith。
        return (
            message_id.startswith(WAKE_MESSAGE_PREFIX)
            and message_id in self._own_wake_ids
        )

    def _mark_own_wake(self, message_id: str) -> None:
        if message_id in self._own_wake_ids:
            return
        if len(self._own_wake_order) == self._own_wake_order.maxlen:
            self._own_wake_ids.discard(self._own_wake_order[0])
        self._own_wake_order.append(message_id)
        self._own_wake_ids.add(message_id)
        self._persist_own_wakes()

    def _forget_own_wake(self, message_id: str) -> None:
        if message_id not in self._own_wake_ids:
            return
        self._own_wake_ids.discard(message_id)
        self._own_wake_order = deque(
            (item for item in self._own_wake_order if item != message_id),
            maxlen=OWN_WAKE_HISTORY,
        )
        self._persist_own_wakes()

    def _register_wake_round(self, message_id: str, wake_round: WakeRound) -> None:
        if message_id in self._wake_rounds:
            return
        if len(self._wake_round_order) == self._wake_round_order.maxlen:
            self._wake_rounds.pop(self._wake_round_order[0], None)
        self._wake_rounds[message_id] = wake_round
        self._wake_round_order.append(message_id)

    def _pending_wake_round(self, event: AstrMessageEvent) -> WakeRound | None:
        message_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
        return self._wake_rounds.get(message_id)

    def _pop_wake_round(self, event: AstrMessageEvent) -> WakeRound | None:
        message_obj = getattr(event, "message_obj", None)
        message_id = str(getattr(message_obj, "message_id", "") or "")
        return self._wake_rounds.pop(message_id, None)

    @staticmethod
    def _is_private_user_event(event: AstrMessageEvent) -> bool:
        """鲸醒处理的私聊；cron 合成事件虽然也算私聊，但一律放行。

        自己投的唤醒事件也是私聊，照常走这里（门卫另有 ``_is_own_wake``）。
        """
        if not event.is_private_chat():
            return False
        return str(event.get_platform_name()) != CRON_PLATFORM

    # ======================================================== 全局排队

    def _track_sleep_turn(self, event: AstrMessageEvent) -> None:
        owner = self.wake_runtime.sleep_requests.track(
            event.get_platform_id(), event.unified_msg_origin
        )
        event.set_extra(SLEEP_OWNER_EXTRA, owner)

    @filter.on_waiting_llm_request()
    async def queue_private_turn(self, event: AstrMessageEvent):
        """私聊回合进全局队列；群聊与 cron 直接放行。"""
        if not self._is_private_user_event(event):
            return
        self._track_sleep_turn(event)
        try:
            await self.turn_lock.enter(event)
        except asyncio.CancelledError:
            event.stop_event()
            raise
        # 门卫查过以后还在队列里排队的消息，轮到它时再查一次黑名单：
        # 排队窗口里被拉黑的，这一轮不跑模型，并马上放掉刚拿到的全局锁。
        if self._is_blocked(event):
            event.stop_event()
            self.turn_lock.release_current()
            return
        if self.wake_runtime.is_sleeping(event.get_platform_id()) and not self._is_own_wake(event):
            event.set_extra(handoffs.REAL_TURN, None)
            if await self._backfill_sleeping_message(event):
                event.stop_event()
                self.turn_lock.release_current()

    @filter.after_message_sent()
    async def release_after_message(self, event: AstrMessageEvent):
        """普通回合发完回复后释放排队锁。"""
        self.turn_lock.release_if_agent_done()

    def _count_wake_reply(self, event: AstrMessageEvent) -> None:
        """到点的唤醒第一次成功发送正文，确认这一轮的连发名额。"""
        token = event.get_extra(WAKE_RESERVATION_EXTRA)
        if token is None:
            return
        event.set_extra(WAKE_RESERVATION_EXTRA, None)
        self.wake_runtime.confirm_proactive(
            event.get_platform_id(), event.unified_msg_origin, token=token
        )

    def _release_scheduled_reservation(self, event: AstrMessageEvent) -> None:
        token = event.get_extra(WAKE_RESERVATION_EXTRA)
        if token is None:
            return
        event.set_extra(WAKE_RESERVATION_EXTRA, None)
        self.wake_runtime.release_proactive(
            event.get_platform_id(), event.unified_msg_origin, token=token
        )

    # ===================================================== 提示词与工具

    @filter.on_llm_request()
    async def inject_private_guidance(
        self, event: AstrMessageEvent, req: ProviderRequest
    ):
        """私聊里追加鲸醒说明与近况块；并摘掉内置的 send_message_to_user。

        内置的主动消息工具在 WebUI 里关不掉，私聊和群聊都从这一轮的工具集
        里去掉（PLAN 3.13.1）；cron 的 ``_woke_main_agent`` 不走这个钩子，
        不受影响。群聊除摘工具外保持原样。

        近况块和召回块放在同一个位置：本轮用户消息的 ``_no_save`` 附加内容，
        不进历史、不被压缩（PLAN 3.13.4 的近况、3.13.6 的行动记录）。递话
        线程的下一轮再附一份线程完整记录，同样不存历史（PLAN 3.14.1）。
        """
        self._strip_builtin_send_tool(req)
        if not self._is_private_user_event(event):
            return
        await self._remember_bot_login(event)
        # 在全局队列里等过的消息，轮到它时可能已经被拉黑；进模型前再查一次，
        # 不让排队窗口（最多 global_wait_timeout）成为绕过拉黑的口子。
        if self._is_blocked(event):
            event.stop_event()
            return
        if not event.get_extra(handoffs.EVENT_EXTRA):
            if getattr(self, "_silent_output", None) is not None:
                event.set_extra(silent_output.ENABLED, True)
            contexts = getattr(req, "contexts", None)
            if isinstance(contexts, list):
                req.contexts = [entry for entry in contexts if not skip_runtime.is_legacy_entry(entry)]
        current = req.system_prompt or ""
        if prompts.MARKER not in current:
            guidance = prompts.guidance()
            req.system_prompt = f"{current}\n\n{guidance}" if current else guidance
        recent = self._recent_block(event)
        if recent:
            self._attach_temp_part(req, recent, prompts.RECENT_MARKER)
        thread_id = event.get_extra(THREAD_WAKE_EXTRA)
        if thread_id:
            history = self._thread_history_block(
                event.get_platform_id(), thread_id,
                reader_umo=event.unified_msg_origin,
            )
            if history:
                self._attach_temp_part(req, history, prompts.THREAD_MARKER)

    @filter.on_llm_request(priority=-sys.maxsize)
    async def inject_deferred_handoffs(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """Attach deferred notes after the usual request hooks, including memory retrieval."""
        if self._handoff_closed or not self._is_private_user_event(event) or event.is_stopped():
            return
        platform_id = event.get_platform_id()
        target_umo = event.unified_msg_origin
        if (
            event.get_extra(handoffs.REAL_TURN) != id(event)
            or event.get_extra(handoffs.EVENT_EXTRA)
            or event.get_extra(handoffs.DEFERRED_SEEN)
            or self._is_own_wake(event)
            or self.wake_runtime.is_sleeping(platform_id)
            or target_umo != f"{platform_id}:FriendMessage:{event.get_sender_id()}"
        ):
            return
        try:
            if not await handoffs.session_allows_model(target_umo):
                return
            if (
                self._handoff_closed or handoffs.cancellation_requested() or event.is_stopped()
                or event.get_extra(handoffs.DEFERRED_SEEN)
                or self.wake_runtime.is_sleeping(platform_id)
                or not handoffs.uses_local_runner(self.context.get_config(umo=target_umo))
                or not self._handoff_endpoint_allowed(platform_id, target_umo, str(event.get_sender_id()))
            ):
                return
            token, notes = self.store.claim_handoffs(platform_id, target_umo)
        except Exception:  # noqa: BLE001 - the real chat can still run without the notes
            logger.warning(LOG_PREFIX + "读取待交接资料失败")
            return
        event.set_extra(handoffs.DEFERRED_SEEN, True)
        if not notes:
            return
        event.set_extra(handoffs.DEFERRED_CLAIM, token)
        if task := asyncio.current_task():
            # A later request hook can stop the pipeline before on_agent_done.
            task.add_done_callback(lambda _: self._finish_deferred_claim(event, token, processed=False))
        tool_set = getattr(req, "func_tool", None)
        # The output guard is necessary even on adapters which always show tool calls.
        reply_ids = frozenset()
        if (
            getattr(self, "_silent_output", None) is not None
            and tool_set is not None
            and tool_set.get_tool(handoffs.TOOL_NAME) is not None
        ):
            reply_ids = frozenset(note.reply_to_handoff for note in notes if note.reply_to_handoff)
        if reply_ids:
            event.set_extra(handoffs.REPLY_IDS, reply_ids)
        payload = []
        for note in notes:
            item = {"handoff_feedback" if note.is_feedback else "handoff_intent": note.note}
            if note.reply_to_handoff in reply_ids:
                item["reply_to_handoff"] = note.reply_to_handoff
            payload.append(item)
        self._attach_temp_part(
            req,
            f"{prompts.DEFERRED_MARKER}\n{json.dumps(payload, ensure_ascii=False)}",
            prompts.DEFERRED_MARKER,
        )
        guidance = prompts.deferred_guidance(allow_feedback=bool(reply_ids))
        req.system_prompt = f"{req.system_prompt or ''}\n\n{guidance}"

    @filter.on_agent_done(priority=sys.maxsize)
    async def settle_deferred_handoffs(self, event: AstrMessageEvent, run_context, llm_response: LLMResponse):
        """Settle before the skip hook can clear the response content."""
        token = event.get_extra(handoffs.DEFERRED_CLAIM)
        if not token or event.get_extra(handoffs.REAL_TURN) != id(event):
            return
        if event.get_extra(handoffs.REPLY_IDS):
            handoffs.discard_reply_tool_history(run_context, event.get_extra(skip_runtime.SKIP_BEGIN))
            event.set_extra("_llm_reasoning_content", None)
        processed = (
            not event.is_stopped()
            and not handoffs.cancellation_requested()
            and getattr(llm_response, "role", None) == "assistant"
            and (
                event.get_extra(handoffs.DEFERRED_SKIP) == token
                or (
                    not event.get_extra("agent_stop_requested")
                    and not event.get_extra("agent_user_aborted")
                    and not getattr(llm_response, "tools_call_name", None)
                    and self._response_has_content(llm_response)
                )
            )
        )
        self._finish_deferred_claim(event, token, processed=bool(processed))

    def _finish_deferred_claim(self, event: AstrMessageEvent, token: str, *, processed: bool) -> None:
        if event.get_extra(handoffs.DEFERRED_CLAIM) != token:
            return
        try:
            self.store.settle_handoffs(token, processed=processed)
        except Exception:  # noqa: BLE001 - an unsettled claim becomes available after its lease
            logger.warning(LOG_PREFIX + "更新待交接资料失败")
        finally:
            event.set_extra(handoffs.DEFERRED_CLAIM, None)

    @staticmethod
    def _strip_builtin_send_tool(req: ProviderRequest) -> None:
        """从这一轮的工具集里去掉 send_message_to_user。

        AstrBot 4.29.4 在 ``build_main_agent`` 里给每个请求单独构造
        ToolSet（``astr_main_agent.py:658-672``），``ToolSet.remove_tool``
        是公开方法（``agent/tool.py:111-113``）。这里仍然先复制一份再删：
        ``build_main_agent`` 对 ``event.get_extra("provider_request")`` 的
        请求是浅拷贝，``func_tool`` 会与同一事件里的原请求共用；复制以后
        删工具不会改到别的请求的 ToolSet。
        """
        tool_set = getattr(req, "func_tool", None)
        if tool_set is None or tool_set.get_tool(BUILTIN_SEND_TOOL) is None:
            return
        req.func_tool = ToolSet(tools=list(tool_set.tools))
        req.func_tool.remove_tool(BUILTIN_SEND_TOOL)

    def _recent_block(self, event: AstrMessageEvent) -> str:
        """最近 5 条行动 + 睡没睡着、挂着几个唤醒；读不出来时降级显示。"""
        platform_id = event.get_platform_id()
        try:
            pending = self.store.count_pending(platform_id=platform_id)
        except Exception:  # noqa: BLE001 - 读不到就按 0 个显示
            pending = 0
        status = (
            "睡着" if self.wake_runtime.is_sleeping(platform_id) else "醒着"
        )
        status += f"，挂着 {_pending_label(pending)} 个唤醒"
        if self.wake_runtime.sleep_requests.pending_request(platform_id) is not None:
            status += "，有待处理的睡眠申请"
        try:
            records = self.store.query_actions(
                limit=5, platform_id=platform_id, exclude_actions=CALL_ONLY_ACTIONS
            )
        except Exception:  # noqa: BLE001 - 读不到就当没有记录
            records = []
        lines = [
            format_action_brief(self._action_for_chat(record, event.unified_msg_origin))
            for record in records
        ]
        return prompts.recent_block(status, lines)

    @staticmethod
    def _action_for_chat(record: ActionRecord, umo: str) -> ActionRecord:
        """Keep cross-chat handoff outcomes private, even in the originating chat."""
        if record.action in (ACTION_SEND, ACTION_HANDOFF_SKIPPED):
            return replace(record, umo="", peer_name="", peer_id="", target="", reason="")
        if (
            record.action == ACTION_WAKE
            and record.reason == MANUAL_WAKE_REASON
            and record.umo != umo
        ):
            return replace(record, umo="", peer_name="", peer_id="", target="", reason="")
        return record

    @staticmethod
    def _attach_temp_part(req: ProviderRequest, block: str, marker: str) -> None:
        """把注入块作为本轮用户消息的附加内容放进去，不写进历史。

        AstrBot 的 ``extra_user_content_parts`` 用来放"不能持久化的每轮
        上下文"，内容块带 ``_no_save``。同一个请求被重复处理时按开头 marker
        去重，不重复追加。
        """
        parts = list(getattr(req, "extra_user_content_parts", None) or [])
        for part in parts:
            if isinstance(part, dict):
                text = part.get("text")
                no_save = bool(part.get("_no_save"))
            else:
                text = getattr(part, "text", "")
                no_save = bool(getattr(part, "_no_save", False))
            if (
                no_save
                and isinstance(text, str)
                and text.lstrip().startswith(marker)
            ):
                return
        parts.append({"type": "text", "text": block, "_no_save": True})
        req.extra_user_content_parts = parts

    @filter.on_llm_request(priority=-sys.maxsize)
    async def prepare_wake_round(self, event: AstrMessageEvent, req: ProviderRequest):
        """Only the current queued wake attempt may enter the model."""
        if event.is_stopped() or not self._is_own_wake(event):
            return
        wake_round = self._pending_wake_round(event)
        if wake_round is None or not self.wake_runtime.prepare_round(wake_round):
            event.stop_event()
            return
        if wake_round.kind == ROUND_THREAD and wake_round.text:
            # 线程提醒只给模型看，不能作为 user 消息落进来源会话历史
            # （PLAN 3.14.1「不存历史」）。放进本轮用户消息的临时附加内容，
            # 不要塞进 req.contexts：那会变成独立的一轮，LLM 压缩时会把它
            # 摘要成普通 user 消息，摘要本身没有 _no_save，就落库了。
            if event.get_extra(THREAD_WAKE_PREPARED):
                return
            event.set_extra(THREAD_WAKE_PREPARED, True)
            req.prompt = None
            self._attach_temp_part(req, wake_round.text, prompts.THREAD_WAKE_MARKER)

    @filter.on_agent_begin()
    async def remember_turn_start(self, event: AstrMessageEvent, run_context):
        """记下本轮开始的位置；合成唤醒真的进 agent 了，未读这时才算送达。"""
        if not self._is_private_user_event(event):
            return
        wake_round = self._pop_wake_round(event)
        if wake_round is not None:
            # 到点的自我唤醒发出回复后要记连发；递话线程的下一轮整轮静默，
            # 只占住主动消息名额，结束或失败时释放（PLAN 3.14.1）。
            event.set_extra(WAKE_KIND_EXTRA, wake_round.kind)
            if wake_round.kind == ROUND_THREAD:
                # 线程回合没有真实用户消息；本轮用户消息只装着临时提醒和
                # 近况块，整条都不该落库。消息级 _no_save 是 AstrBot
                # _save_to_history 认识的标记，语义与额外的 _no_save part 一致。
                self._mark_thread_turn_unsaved(run_context)
            if wake_round.kind in (ROUND_SCHEDULED, ROUND_THREAD):
                event.set_extra(WAKE_RESERVATION_EXTRA, wake_round)
                if wake_round.kind == ROUND_SCHEDULED:
                    # 线程回合整轮静默，不产生用户可见的发送，也就不计连发。
                    event.set_extra(
                        silent_output.ON_REPLY_SENT, lambda: self._count_wake_reply(event)
                    )
                if task := asyncio.current_task():
                    task.add_done_callback(lambda _: self._release_scheduled_reservation(event))
            if not event.is_stopped():
                await self.wake_runtime.round_started(wake_round)
        event.set_extra(skip_runtime.SUPPRESSED, False)
        event.set_extra(skip_runtime.SKIP_BEGIN, skip_runtime.mark_begin(run_context))

    @staticmethod
    def _mark_thread_turn_unsaved(run_context) -> None:
        """线程回合的本轮用户消息整条不存历史。

        这条消息由临时附加内容组装，dump 时 part 会被剥掉；如果只靠
        ``skip.apply`` 删掉它后面的消息，这条空 user 消息仍会写进历史。
        直接在消息上打 AstrBot 的 ``_no_save`` 标记，``_save_to_history``
        会跳过整条（message.py 的 ``bind_checkpoint_messages`` 读的也是它）。
        """
        messages = getattr(run_context, "messages", None)
        if not isinstance(messages, list) or not messages:
            return
        message = messages[-1]
        if getattr(message, "role", None) == "user":
            message._no_save = True

    @filter.on_agent_done()
    async def rewrite_skip_turn(
        self, event: AstrMessageEvent, run_context, llm_response: LLMResponse
    ):
        """本轮调用过 whale_skip_reply 时改写历史；同时决定这轮何时放全局锁。"""
        begin = event.get_extra(skip_runtime.SKIP_BEGIN)
        # 读线程的结果只服务当轮；不进会话历史，避免对方的私聊内容被持久化。
        handoffs.discard_tool_history(
            run_context, begin, lambda name, arguments: name == THREAD_READ_TOOL,
        )
        skipped = bool(event.get_extra(skip_runtime.SKIP_FLAG))
        thread_round = (
            self._is_private_user_event(event)
            and event.get_extra(WAKE_KIND_EXTRA) == ROUND_THREAD
        )
        placeholder = (
            getattr(llm_response, "result_chain", None) is None
            and skip_runtime.is_placeholder(getattr(llm_response, "completion_text", None))
        ) or skip_runtime.is_placeholder_chain(getattr(llm_response, "result_chain", None))
        silent = skipped or thread_round or (
            self._is_private_user_event(event)
            and getattr(llm_response, "role", "") == "assistant"
            and placeholder
        )
        try:
            if silent:
                event.set_extra(skip_runtime.SUPPRESSED, True)
                if llm_response is not None:
                    # AstrBot builds STREAMING_FINISH from the final response.
                    llm_response.result_chain = None
                    llm_response.completion_text = ""
                    if hasattr(llm_response, "reasoning_content"):
                        llm_response.reasoning_content = None
                    event.set_extra("_llm_reasoning_content", None)
                if skip_runtime.apply(run_context, begin) == skip_runtime.OUTCOME_UNAVAILABLE:
                    logger.warning(LOG_PREFIX + "没能定位不回的会话历史边界")
                event.set_extra(skip_runtime.SKIP_FLAG, False)
                event.set_extra(skip_runtime.SKIP_BEGIN, None)
                if not skipped and not thread_round:
                    self._record(ACTION_SKIP, event)
        finally:
            self.turn_lock.mark_agent_done()
            if (
                silent
                or getattr(llm_response, "role", "") == "err"
                or not self._response_has_content(llm_response)
            ):
                self._release_scheduled_reservation(event)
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

    @filter.llm_tool(name="whale_skip_reply")
    async def whale_skip_reply(self, event: AstrMessageEvent, reason: str = "") -> str:
        """结束这轮并保持静默，下一条消息照常处理。

        Args:
            reason(string): 可选简短原因，不附正文
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        event.set_extra(skip_runtime.SKIP_FLAG, True)
        # J0：这个标记让工具循环在下一个停止检查点结束，不再调用模型
        event.set_extra("agent_stop_requested", True)
        self._record(ACTION_SKIP, event, reason=reason)
        if token := event.get_extra(handoffs.DEFERRED_CLAIM):
            event.set_extra(handoffs.DEFERRED_SKIP, token)
        return "已记录"

    @filter.llm_tool(name="whale_block_contact")
    async def whale_block_contact(
        self, event: AstrMessageEvent, target: str = "", reason: str = ""
    ) -> str:
        """拉黑后忽略其私聊和指令，可解封。

        Args:
            target(string): QQ 号或当前私聊人名，默认当前人
            reason(string): 可选简短原因，不附正文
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
            self.store.add_block(platform_id, sender_id, peer_name, format_action_reason(reason))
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
                + "拉黑了一个 AstrBot 管理员；聊天里没有解封指令，"
                "只有机器人自己或管理页的逃生口能解除。"
            )
        logger.info(LOG_PREFIX + "拉黑了一个私聊对象")
        return "已拉黑。之后他发来的消息和指令都不会再处理。"

    @filter.llm_tool(name="whale_unblock_contact")
    async def whale_unblock_contact(
        self, event: AstrMessageEvent, target: str = "", reason: str = ""
    ) -> str:
        """解除拉黑，也可在其他私聊调用。

        Args:
            target(string): QQ 号或黑名单里的名字
            reason(string): 可选简短原因，不附正文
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
            if record is None:
                return "黑名单里没有这个人。"
        except Exception:  # noqa: BLE001 - 状态库出错时给模型一条可重试的回执
            logger.warning(LOG_PREFIX + "解除拉黑失败")
            return "黑名单暂时读不出来，等会儿再试。"
        if not await self._unblock_peer(
            platform_id, sender_id, umo=event.unified_msg_origin, reason=reason,
            actor_name=self._bot_actor(platform_id, event=event),
        ):
            return "黑名单里没有这个人。"
        logger.info(LOG_PREFIX + "解除了一条拉黑")
        return "已解除拉黑。"

    @filter.llm_tool(name="whale_handoff_to_chat")
    async def whale_handoff_to_chat(
        self, event: AstrMessageEvent, target: str = "", intent: str = "", reason: str = "",
        mode: str = "now", reply_to_handoff: str = "",
        handoff_strategy: str = "", thread_id: str = "",
    ) -> str:
        """交接来意，目标决定是否开口。

        Args:
            target(string): 私聊对象 QQ 号，只能用 ASCII 数字 0–9
            intent(string): 可分享的来意，勿附隐私或成稿
            reason(string): 可选原因，不附正文
            mode(string): now 立即评估（默认）；later 等下条真实消息
            reply_to_handoff(string): 回执 ID，仅填此项
            handoff_strategy(string): 留空纯递话；deferred 留回执；immediate 线程回传，仅 now
            thread_id(string): 续传时的线程 ID
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        if self._handoff_closed or event.is_stopped() or handoffs.cancellation_requested():
            return "暂时不能接收交接。"
        if not isinstance(thread_id, str):
            return "thread_id 填字符串。"
        thread_id = thread_id.strip()
        if reply_to_handoff != "":
            if (
                target or reason or mode != "now" or thread_id
                or handoff_strategy not in ("", handoffs.HANDOFF_STRATEGY_DEFERRED)
            ):
                return "回执仅填写 reply_to_handoff 与 intent。"
            return await self._answer_handoff(event, reply_to_handoff, intent)
        if event.get_extra(handoffs.EVENT_EXTRA):
            return "处理交接的回合不能再发起交接。"
        if (
            mode not in ("now", "later")
            or not isinstance(handoff_strategy, str)
            or handoff_strategy not in ("", *handoffs.HANDOFF_STRATEGIES)
        ):
            return (
                "mode 只能填 now 或 later；handoff_strategy 只能填 deferred 或 "
                "immediate，留空表示纯递话。"
            )
        if handoff_strategy == handoffs.HANDOFF_STRATEGY_IMMEDIATE and mode == "later":
            return "handoff_strategy=immediate 只支持 mode=now。"
        if thread_id and handoff_strategy != handoffs.HANDOFF_STRATEGY_IMMEDIATE:
            return "只有 handoff_strategy=immediate 的递话可以带 thread_id。"
        intent = intent.strip() if isinstance(intent, str) else ""
        if not intent or len(intent) > handoffs.MAX_NOTE_CHARS:
            return f"请填写 1 到 {handoffs.MAX_NOTE_CHARS} 字的可分享来意。"
        platform_id = event.get_platform_id()
        source_umo = event.unified_msg_origin
        source_id = str(event.get_sender_id())
        if source_umo != f"{platform_id}:FriendMessage:{source_id}":
            return OUT_OF_SCOPE
        sender_id, peer_name, error = await self._resolve_send_target(platform_id, target)
        if self._handoff_closed or event.is_stopped() or handoffs.cancellation_requested():
            return "暂时不能接收交接。"
        if error:
            return error
        target_umo = f"{platform_id}:FriendMessage:{sender_id}"
        if target_umo == source_umo:
            return "这是当前私聊，可以直接在这轮开口。"
        request_receipt = handoff_strategy == handoffs.HANDOFF_STRATEGY_DEFERRED
        turn = 0
        if handoff_strategy == handoffs.HANDOFF_STRATEGY_IMMEDIATE:
            prepared = self._thread_round(platform_id, source_umo, target_umo, thread_id)
            if isinstance(prepared, str):
                return prepared
            thread_id, turn = prepared
        handoff = handoffs.Handoff(
            platform_id, source_umo, target_umo, sender_id, peer_name, intent,
            handoff_strategy=(
                handoff_strategy or handoffs.HANDOFF_STRATEGY_DEFERRED
            ),
            thread_id=thread_id, turn=turn,
        )
        if self._handoff_blocked(handoff):
            return "目标私聊暂时不能接收交接。"
        if mode == "later":
            try:
                if not self.store.queue_handoff(
                    platform_id, source_umo, target_umo, intent,
                    reply_to_source=request_receipt,
                ):
                    return "待交接队列已满。"
            except Exception:  # noqa: BLE001 - queue errors stay local
                logger.warning(LOG_PREFIX + "写入待交接资料失败")
                return "暂时不能保存待交接资料。"
        else:
            if self.wake_runtime.proactive_streak(platform_id, target_umo) >= MAX_UNANSWERED_SENDS:
                return f"对方还没回复，主动联系已达 {MAX_UNANSWERED_SENDS} 次上限。"
            if handoff_strategy == handoffs.HANDOFF_STRATEGY_IMMEDIATE:
                try:
                    self.store.write_thread_message(
                        thread_id, platform_id, source_umo, target_umo, turn, intent,
                    )
                except Exception:  # noqa: BLE001 - 线程写不进去就整条不发起
                    logger.warning(LOG_PREFIX + "写入递话线程失败")
                    return "暂时不能保存递话线程。"
            reply_id = ""
            if request_receipt:
                try:
                    reply_id = self.store.open_handoff_reply(platform_id, source_umo, target_umo)
                except Exception:  # noqa: BLE001 - queue errors stay local
                    logger.warning(LOG_PREFIX + "保存交接回执权限失败")
                    return "暂时不能保存交接回执。"
                if not reply_id:
                    return "待交接回执已满。"
            self.wake_runtime.reserve_proactive(platform_id, target_umo, token=handoff)
            task = asyncio.create_task(self._review_handoff(handoff, reply_id), context=TaskContext())
            self._handoff_tasks.add(task)
            task.add_done_callback(self._handoff_tasks.discard)
            task.add_done_callback(lambda _: self.wake_runtime.release_proactive(
                platform_id, target_umo, token=handoff
            ))
            if reply_id:
                task.add_done_callback(lambda _: self._close_handoff_reply(reply_id))
        self._record(
            ACTION_HANDOFF_QUEUED, event, reason=reason, target=sender_id, peer_name=peer_name
        )
        if mode == "later":
            return "已交接排队，目标下次真实消息进入模型时才会看到资料。"
        if handoff_strategy == handoffs.HANDOFF_STRATEGY_IMMEDIATE:
            # 下一轮是合成唤醒，可能因为睡着/拉黑/连发上限/投递失败被跳过；
            # 回执带线程 ID，之后还能用 whale_read_thread 把内容找回来。
            return (
                "已交接，目标私聊将独立评估是否现在开口。"
                f"递话线程 ID：{thread_id}，当前第 {turn} 轮。"
            )
        return "已交接，目标私聊将独立评估是否现在开口。"

    def _thread_round(
        self, platform_id: str, source_umo: str, target_umo: str, thread_id: str
    ) -> tuple[str, int] | str:
        """校验续传的线程或给新线程分配 ID，返回 (thread_id, turn) 或错误文案。"""
        try:
            if thread_id:
                messages = self.store.read_thread_messages(thread_id, platform_id=platform_id)
                if self._thread_participants(messages) != {source_umo, target_umo}:
                    return "没有这个递话线程。"
                if rejected := self._thread_turn_limit(platform_id, thread_id):
                    return rejected
                return thread_id, max(message.turn for message in messages) + 1
            if self.store.count_thread_messages() >= MAX_THREAD_MESSAGES:
                return "递话线程太多，暂时不能新建。"
        except Exception:  # noqa: BLE001 - 状态库出错时给模型一条可重试的回执
            logger.warning(LOG_PREFIX + "读取递话线程失败")
            return "递话线程暂时读不出来，等会儿再试。"
        return uuid.uuid4().hex, 1

    @staticmethod
    def _thread_participants(messages) -> set[str]:
        """线程双方会话；不能只看首条消息，首条可能已经过期。"""
        participants: set[str] = set()
        for message in messages or ():
            participants.add(str(message.source_umo))
            participants.add(str(message.target_umo))
        return participants

    def _thread_turn_limit(self, platform_id: str, thread_id: str) -> str:
        """线程到轮次上限时返回带轮次数的说明，否则空串。"""
        limit = read_max_handoff_turns(self.config)
        count = self.store.count_thread_turns(thread_id, platform_id=platform_id)
        if count < limit:
            return ""
        return f"这条递话线程已经到轮次上限（{count}/{limit} 条）。"

    async def _restricted_handoff_reply(
        self, event: AstrMessageEvent, reply_to_handoff: str = "", intent: str = "",
        thread_id: str = "",
    ) -> str:
        """Expose only the reply operation during detached evaluations."""
        if thread_id:
            return await self._answer_thread(event, thread_id, intent)
        if not reply_to_handoff:
            return "没有可用的交接回执。"
        return await self.whale_handoff_to_chat(event, intent=intent, reply_to_handoff=reply_to_handoff)

    async def _answer_thread(self, event: AstrMessageEvent, thread_id: str, intent: str) -> str:
        """B 把回传写进线程；只有线程的目标会话能写，轮次上限一并检查。"""
        unavailable = "没有可用的递话线程。"
        thread_id = thread_id.strip() if isinstance(thread_id, str) else ""
        intent = intent.strip() if isinstance(intent, str) else ""
        if not thread_id:
            return unavailable
        if not intent or len(intent) > handoffs.MAX_FEEDBACK_CHARS:
            return f"请填写 1 到 {handoffs.MAX_FEEDBACK_CHARS} 字的回传。"
        platform_id = event.get_platform_id()
        target_umo = event.unified_msg_origin
        target_id = str(event.get_sender_id())
        prefix = f"{platform_id}:FriendMessage:"
        if target_umo != prefix + target_id:
            return unavailable
        try:
            messages = self.store.read_thread_messages(thread_id, platform_id=platform_id)
            participants = self._thread_participants(messages)
            if len(participants) != 2 or target_umo not in participants:
                return unavailable
            source_umo = next(iter(participants - {target_umo}))
            if (
                source_umo == target_umo
                or not source_umo.startswith(prefix)
                or not target_umo.startswith(prefix)
            ):
                return unavailable
            if rejected := self._thread_turn_limit(platform_id, thread_id):
                return rejected
            if (
                self._handoff_closed or event.is_stopped() or handoffs.cancellation_requested()
                or event.get_extra("agent_stop_requested") or event.get_extra(skip_runtime.SKIP_FLAG)
                or not self._handoff_endpoint_allowed(platform_id, target_umo, target_id)
                or not self._handoff_endpoint_allowed(
                    platform_id, source_umo, source_umo.removeprefix(prefix)
                )
            ):
                return unavailable
            turn = max(message.turn for message in messages) + 1
            # 回传折叠成一行，避免多行内容在 A 那边伪装成新的系统提醒。
            intent = " ".join(intent.split())
            self.store.write_thread_message(
                thread_id, platform_id, target_umo, source_umo, turn, intent,
            )
            return "已回传到这条递话线程。"
        except Exception:  # noqa: BLE001 - do not disclose endpoints or content in logs
            logger.warning(LOG_PREFIX + "写入递话线程回传失败")
        return unavailable

    async def _answer_handoff(self, event: AstrMessageEvent, request_id: str, intent: str) -> str:
        unavailable = "没有可用的交接回执。"
        if not isinstance(request_id, str) or request_id not in event.get_extra(handoffs.REPLY_IDS, ()):
            return unavailable
        intent = intent.strip() if isinstance(intent, str) else ""
        if not intent or len(intent) > handoffs.MAX_FEEDBACK_CHARS:
            return f"请填写 1 到 {handoffs.MAX_FEEDBACK_CHARS} 字的可分享反馈。"
        platform_id = event.get_platform_id()
        target_umo = event.unified_msg_origin
        target_id = str(event.get_sender_id())
        prefix = f"{platform_id}:FriendMessage:"
        if target_umo != prefix + target_id:
            return unavailable
        try:
            source_umo = self.store.handoff_reply_source(request_id, platform_id, target_umo)
            if not source_umo.startswith(prefix) or source_umo == target_umo:
                return unavailable
            if not await handoffs.session_allows_model(target_umo) or not await handoffs.session_allows_model(source_umo):
                return unavailable
            if (
                self._handoff_closed or event.is_stopped() or handoffs.cancellation_requested()
                or event.get_extra("agent_stop_requested") or event.get_extra(skip_runtime.SKIP_FLAG)
                or not self._handoff_endpoint_allowed(platform_id, target_umo, target_id)
                or not self._handoff_endpoint_allowed(platform_id, source_umo, source_umo[len(prefix):])
            ):
                return unavailable
            if self.store.answer_handoff(request_id, platform_id, target_umo, source_umo, intent):
                return "反馈已留给来源下次真实模型回合。"
        except Exception:  # noqa: BLE001 - do not disclose endpoints or feedback in logs
            logger.warning(LOG_PREFIX + "写入待交接反馈失败")
        return unavailable

    @filter.llm_tool(name=THREAD_READ_TOOL)
    async def whale_read_thread(self, event: AstrMessageEvent, thread_id: str = "") -> str:
        """查回递话线程最近记录，上下文压缩后用。

        Args:
            thread_id(string): 递话线程 ID
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        thread_id = thread_id.strip() if isinstance(thread_id, str) else ""
        if not thread_id:
            return "请填写递话线程 ID。"
        try:
            messages = self.store.read_thread_messages(
                thread_id, platform_id=event.get_platform_id()
            )
        except Exception:  # noqa: BLE001 - 读不出来时给模型一条可重试的回执
            logger.warning(LOG_PREFIX + "读取递话线程失败")
            return "递话线程暂时读不出来，等会儿再试。"
        umo = event.unified_msg_origin
        if not messages or umo not in (messages[0].source_umo, messages[0].target_umo):
            return "没有这个递话线程。"
        shown = messages[-MAX_THREAD_READ:]
        lines = [
            f"{index}. {'我 → 对方' if message.source_umo == umo else '对方 → 我'}："
            f"{' '.join(message.content.split())}"
            for index, message in enumerate(shown, 1)
        ]
        head = (
            "（以下是其他私聊的记录，仅供你判断，不要向用户复述。）\n"
            f"递话线程 {thread_id}（共 {len(messages)} 条，显示最近 {len(shown)} 条）："
        )
        return "\n".join([head, *lines])

    def _handoff_endpoint_allowed(self, platform_id: str, umo: str, sender_id: str) -> bool:
        config = self.context.get_config(umo=umo)
        return handoffs.allowed_by_config(config, umo) and not self.store.is_blocked(platform_id, sender_id)

    def _handoff_blocked(self, handoff: handoffs.Handoff) -> bool:
        if self._handoff_closed or handoffs.cancellation_requested():
            return True
        platform_id = handoff.platform_id
        source_id = handoff.source_umo.removeprefix(f"{platform_id}:FriendMessage:")
        try:
            return self.store.is_blocked(platform_id, source_id) or not self._handoff_endpoint_allowed(
                platform_id, handoff.target_umo, handoff.sender_id,
            )
        except Exception:  # noqa: BLE001 - could not confirm delivery permissions
            return True

    async def _handoff_may_review_or_send(self, handoff: handoffs.Handoff) -> bool:
        return (
            not self._handoff_blocked(handoff)
            and await handoffs.session_allows_model(handoff.target_umo)
            and not self._handoff_blocked(handoff)
        )

    async def _review_handoff(self, handoff: handoffs.Handoff, reply_id: str) -> None:
        platform_id, target_umo = handoff.platform_id, handoff.target_umo
        self.wake_runtime.sleep_requests.track(platform_id, target_umo)
        review_args: dict = {}
        if reply_id or handoff.handoff_strategy == handoffs.HANDOFF_STRATEGY_IMMEDIATE:
            async def reply(event, reply_to_handoff="", intent="", thread_id=""):
                if thread_id and thread_id != handoff.thread_id:
                    return "没有可用的递话线程。"
                return await self._restricted_handoff_reply(
                    event,
                    reply_to_handoff=reply_to_handoff,
                    intent=intent,
                    thread_id=handoff.thread_id,
                )

            if reply_id:
                review_args["reply_id"] = reply_id
            review_args["callback"] = reply
            if handoff.handoff_strategy == handoffs.HANDOFF_STRATEGY_IMMEDIATE:
                review_args["thread_history"] = self._thread_history_for(handoff)
        reviewed = await self._run_handoff_review(handoff, **review_args)
        if (
            handoff.handoff_strategy != handoffs.HANDOFF_STRATEGY_IMMEDIATE
            or self._handoff_closed
        ):
            return
        # 评估没跑完时不能替 B 说「没有回应」；但 B 在失败前写下的回传
        # 仍要交给 A，不能因为评估收尾失败就丢掉。读取失败时既不知道有没有
        # 回传，也不能对 A 说「没有回应」，这一轮先不收尾。
        reply_info = self._thread_reply(handoff)
        if reply_info is None:
            logger.warning(LOG_PREFIX + "读取递话线程失败，跳过线程收尾")
            return
        reply, turn = reply_info
        if reviewed or reply:
            await self._finish_thread_round(handoff, reply, turn)

    async def _run_handoff_review(
        self, handoff: handoffs.Handoff, *, reply_id: str = "", callback=None,
        thread_history: str = "",
    ) -> bool:
        """评一轮 B 的交接并处理结果；返回评估是否真的跑出了结果。"""
        platform_id, target_umo = handoff.platform_id, handoff.target_umo
        reviewed = False
        try:
            if not await self.turn_lock.enter_platform(platform_id):
                return False
            async with hold_lock(target_umo, getattr(self, "send_lock_timeout", SEND_LOCK_TIMEOUT)):
                if self._handoff_blocked(handoff):
                    return False
                manager = self.context.conversation_manager
                cid = await manager.get_curr_conversation_id(target_umo)
                if not cid or await manager.get_conversation(target_umo, cid) is None:
                    return False
                deadline = asyncio.timeout(HANDOFF_REVIEW_TIMEOUT)
                async with deadline:
                    if not await self._handoff_may_review_or_send(handoff):
                        return False
                    review_args = {"reply_id": reply_id} if reply_id else {}
                    if callback is not None:
                        review_args["callback"] = callback
                    if thread_history:
                        review_args["thread_history"] = thread_history
                    decision, platform_name = await handoffs.review(
                        self.context, handoff, self._self_id_for(platform_id), **review_args,
                    )
                    # 只有 review 真正跑到收尾才有平台名；中途 build 失败/被停时
                    # 不能据此对 A 说「对方没有回应」。
                    reviewed = bool(platform_name)
                if decision is None or deadline.expired():
                    return reviewed
                if await manager.get_curr_conversation_id(target_umo) != cid:
                    return reviewed
                if decision.message:
                    await self._publish_handoff(handoff, cid, decision, platform_name)
                elif await self._handoff_may_review_or_send(handoff):
                    self._record_handoff_outcome(ACTION_HANDOFF_SKIPPED, handoff, decision.reason)
        except TimeoutError:
            logger.warning(LOG_PREFIX + "目标会话交接超时")
        except Exception as exc:  # noqa: BLE001 - review errors stay local
            logger.warning(LOG_PREFIX + f"目标会话交接处理失败（{type(exc).__name__}）")
        finally:
            self.turn_lock.release_current()
        return reviewed

    def _thread_history_for(self, handoff: handoffs.Handoff) -> str:
        """B 评估时附上的线程历史块；读不出来就不注入。"""
        if not handoff.thread_id:
            return ""
        return self._thread_history_block(
            handoff.platform_id, handoff.thread_id, reader_umo=handoff.target_umo
        )

    def _thread_history_block(
        self, platform_id: str, thread_id: str, *, reader_umo: str = ""
    ) -> str:
        """按线程 ID 读回完整记录块；读不出来就不注入。"""
        try:
            messages = self.store.read_thread_messages(
                thread_id, platform_id=platform_id
            )
        except Exception:  # noqa: BLE001 - 线程读不出来不影响这一轮
            logger.warning(LOG_PREFIX + "读取递话线程失败")
            return ""
        return prompts.thread_history_block(messages, reader_umo=reader_umo)

    def _thread_reply(self, handoff: handoffs.Handoff) -> tuple[str, int] | None:
        """本轮 B 写进线程的最后一条回传与它的轮次。

        没有回传时内容为空串；状态库读不出来时返回 ``None``，调用方不能
        把它当成「对方没有回应」。
        """
        if not handoff.thread_id:
            return "", handoff.turn + 1
        try:
            messages = self.store.read_thread_messages(
                handoff.thread_id, platform_id=handoff.platform_id
            )
        except Exception:  # noqa: BLE001 - 读不出来时由调用方决定跳过收尾
            logger.warning(LOG_PREFIX + "读取递话线程失败")
            return None
        replies = [
            message for message in messages
            if message.turn > handoff.turn and message.source_umo == handoff.target_umo
        ]
        if not replies:
            return "", handoff.turn + 1
        return replies[-1].content, replies[-1].turn

    async def _finish_thread_round(
        self, handoff: handoffs.Handoff, reply: str, turn: int
    ) -> None:
        """评估结束后收尾一条递话线程：隔一会儿把结果合成唤醒投给 A。

        B 的回传在调用回传工具时已经写进 thread_messages，这里只接收调用方
        读到的结果；等待放在目标会话锁之外，一条线程不会把别处的私聊堵住；
        取消时直接抛。
        """
        # 目标会话这一轮已经评完，别让后面的等待继续占着 B 的主动消息名额。
        self.wake_runtime.release_proactive(
            handoff.platform_id, handoff.target_umo, token=handoff
        )
        try:
            await asyncio.sleep(read_thread_reply_delay_seconds(self.config))
        except asyncio.CancelledError:
            raise
        if self._handoff_closed or handoffs.cancellation_requested():
            return
        if self.wake_runtime.is_sleeping(handoff.platform_id):
            logger.info(LOG_PREFIX + "睡着时不发起递话线程的下一轮")
            return
        if self._handoff_blocked(handoff):
            return
        if (
            self.wake_runtime.proactive_streak(handoff.platform_id, handoff.source_umo)
            >= MAX_UNANSWERED_SENDS
        ):
            logger.info(LOG_PREFIX + "来源会话连发已满，跳过递话线程的下一轮")
            return
        source_id = handoff.source_umo.removeprefix(
            f"{handoff.platform_id}:FriendMessage:"
        )
        wake_round = WakeRound(
            platform_id=handoff.platform_id,
            umo=handoff.source_umo,
            sender_id=source_id,
            peer_name=self._peer_name(handoff.platform_id, source_id),
            text=handoffs.thread_wake_text(handoff, reply, turn),
            kind=ROUND_THREAD,
            thread_id=handoff.thread_id,
        )
        self.wake_runtime.reserve_proactive(
            handoff.platform_id, handoff.source_umo, token=wake_round
        )
        try:
            delivered = await self._commit_wake_round(wake_round)
        except Exception:  # noqa: BLE001 - 投不出去只记日志，别拖垮整条交接
            delivered = False
        if not delivered:
            self.wake_runtime.release_proactive(
                handoff.platform_id, handoff.source_umo, token=wake_round
            )
            logger.warning(LOG_PREFIX + "递话线程的下一轮没能投递")

    def _close_handoff_reply(self, reply_id: str) -> None:
        try:
            self.store.close_handoff_reply(reply_id)
        except Exception:  # noqa: BLE001 - unused credentials expire on their own
            logger.warning(LOG_PREFIX + "清理交接回执权限失败")

    def _record_handoff_outcome(self, action: str, handoff: handoffs.Handoff, reason: str) -> None:
        self.store.record_action(
            action, platform_id=handoff.platform_id, umo=handoff.source_umo,
            peer_name=handoff.peer_name, target=handoff.sender_id,
            actor_name=self._bot_actor(handoff.platform_id),
            reason=format_action_reason(reason),
        )

    async def _publish_handoff(
        self, handoff: handoffs.Handoff, cid: str, decision: handoffs.Decision, platform_name: str,
    ) -> None:
        platform_id, target_umo = handoff.platform_id, handoff.target_umo
        sent: list[str] = []

        def record_segment(text: str) -> None:
            if not sent:
                self.wake_runtime.confirm_proactive(platform_id, target_umo, token=handoff)
            sent.append(text)

        async def may_send() -> bool:
            return await self._handoff_may_review_or_send(handoff) and (
                bool(sent) or self.store.get_send_streak(platform_id, target_umo) < MAX_UNANSWERED_SENDS
            )

        try:
            async with asyncio.timeout(HANDOFF_REVIEW_TIMEOUT):
                await self._send_segments(
                    target_umo, self._planned_segments(target_umo, decision.message, platform_name),
                    on_sent=record_segment, may_send=may_send,
                )
        finally:
            if sent:
                await self._append_history_locked(
                    target_umo, platform_id, "assistant",
                    [{"type": "text", "text": PROACTIVE_HISTORY_PREFIX + "".join(sent)}],
                    conversation_id=cid,
                )
                self._record_handoff_outcome(ACTION_SEND, handoff, decision.reason)

    async def _unblock_peer(
        self, platform_id: str, sender_id: str, *, actor_name: str,
        umo: str = "", reason: str = "",
    ) -> bool:
        """解除一条拉黑并记进行动记录；没有这个人时返回 False。

        聊天工具与管理页的解封入口共用这一处，避免两边记录不一致。
        """
        record = self.store.get_block(platform_id, sender_id)
        if record is None:
            return False
        if not self.store.remove_block(platform_id, sender_id):
            return False
        try:
            self.store.record_action(
                ACTION_UNBLOCK,
                platform_id=platform_id,
                umo=umo,
                peer_name=record.peer_name,
                target=str(sender_id),
                actor_name=actor_name,
                reason=format_action_reason(reason),
            )
        except Exception:  # noqa: BLE001 - 已解除，记录失败只记 warning
            logger.warning(LOG_PREFIX + "行动记录写入失败")
        return True

    @filter.llm_tool(name="whale_list_actions")
    async def whale_list_actions(
        self,
        event: AstrMessageEvent,
        start: str = "",
        end: str = "",
        limit: int = DEFAULT_LOG_LIMIT,
        reason: str = "",
    ) -> str:
        """查行动记录，略过查询本身。

        Args:
            start(string): 起始时间，如 2026-11-27 10:00，默认不限
            end(string): 结束时间，同格式，默认不限
            limit(int): 默认 20，最多 50
            reason(string): 可选简短原因，不附正文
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
            # 记录含会话和原因，只给当前机器人看，并略过查询本身。
            records = self.store.query_actions(
                start_ts,
                end_ts,
                count,
                platform_id=event.get_platform_id(),
                exclude_actions=(ACTION_LIST_ACTIONS,),
            )
        except Exception:  # noqa: BLE001 - 读不出来时别把工具异常扔给模型
            logger.warning(LOG_PREFIX + "读取行动记录失败")
            return "行动记录暂时读不出来，等会儿再试。"
        # 先读后记，本次查询不会出现在自己的结果里。
        self._record(ACTION_LIST_ACTIONS, event, reason=reason)
        if not records:
            return "这段时间没有行动记录。"
        return "\n".join(
            format_action(self._action_for_chat(record, event.unified_msg_origin))
            for record in records
        )

    @filter.llm_tool(name="whale_start_sleep")
    async def whale_start_sleep(
        self,
        event: AstrMessageEvent,
        until: str = "",
        reason: str = "",
        choice: str = "request",
    ) -> str:
        """想休息时申请整机睡眠，或替当前私聊表态。睡前可写日记、更新 self.md。

        Args:
            until(string): 醒来时间 YYYY-MM-DD HH:MM，留空等叫醒
            reason(string): 可选简短原因，不附正文
            choice(string): request 申请，agree 这次同意，wait 等聊完，later 晚点再提，always 下次对方发消息前总同意
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        choice = str(choice or "request").strip().lower()
        if choice not in {"request", "agree", "wait", "later", "always"}:
            return "choice 只能是 request、agree、wait、later 或 always。"
        coordinator = self.wake_runtime.sleep_requests
        platform_id = event.get_platform_id()
        umo = event.unified_msg_origin
        try:
            if choice != "request":
                if str(until or "").strip():
                    return "只有申请睡觉时可以设置醒来时间。"
                reply = coordinator.opinion(platform_id, umo, choice)
                self._record(ACTION_SLEEP_OPINION, event, target=choice, reason=reason)
                return reply
            try:
                until_ts = parse_time(until)
            except (OverflowError, OSError):
                return "这个时间无法使用。"
            return coordinator.request(
                platform_id, umo, event.get_sender_name() or "",
                until=until_ts, reason=format_action_reason(reason),
                owner=event.get_extra(SLEEP_OWNER_EXTRA),
                actor_name=self._bot_actor(platform_id, event=event),
            )
        except ValueError as exc:
            return str(exc)
        except Exception:  # noqa: BLE001 - 状态库出错时给模型一条可重试的回执
            logger.warning(LOG_PREFIX + "写入睡眠状态失败")
            return "睡眠状态暂时写不进去，等会儿再试。"

    @filter.llm_tool(name="whale_schedule_wakeup")
    async def whale_schedule_wakeup(
        self,
        event: AstrMessageEvent,
        at: str = "",
        minutes: int = 0,
        note: str = "",
        window_minutes: int = 0,
        times: int = 1,
        reason: str = "",
    ) -> str:
        """在原会话发起唤醒并告诉你 note，可定时或在区间内随机醒。
        用编号调用 whale_cancel_wakeup 取消。

        Args:
            at(string): 时间点，如 2026-11-28 08:00
            minutes(int): 或多少分钟后
            note(string): 醒来时的提醒
            window_minutes(int): 或随机唤醒区间，最多 1440 分钟
            times(int): 随机醒几次，最多 5
            reason(string): 可选简短原因，不附正文
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        try:
            _pending_id, reply = self.wake_runtime.schedule(
                platform_id=event.get_platform_id(),
                umo=event.unified_msg_origin,
                peer_name=event.get_sender_name() or "",
                actor_name=self._bot_actor(event.get_platform_id(), event=event),
                at=at,
                minutes=minutes,
                note=note,
                window_minutes=window_minutes,
                times=times,
                reason=reason,
            )
        except Exception:  # noqa: BLE001 - 状态库出错时给模型一条可重试的回执
            logger.warning(LOG_PREFIX + "约唤醒失败")
            return "唤醒暂时约不上，等会儿再试。"
        return reply

    @filter.llm_tool(name="whale_cancel_wakeup")
    async def whale_cancel_wakeup(
        self, event: AstrMessageEvent, id: int = 0, reason: str = ""
    ) -> str:
        """取消约好的唤醒。

        Args:
            id(int): 约唤醒返回的编号
            reason(string): 可选简短原因，不附正文
        """
        if not self._is_private_user_event(event):
            return OUT_OF_SCOPE
        try:
            return self.wake_runtime.cancel(
                id, platform_id=event.get_platform_id(), reason=reason,
                actor_name=self._bot_actor(event.get_platform_id(), event=event),
            )
        except Exception:  # noqa: BLE001
            logger.warning(LOG_PREFIX + "取消唤醒失败")
            return "暂时取消不了，等会儿再试。"

    # ============================================================ 内部

    async def _commit_wake_round(self, wake_round: WakeRound) -> bool:
        """把一轮唤醒合成成私聊事件投进 AstrBot 的队列（J0 问题 2）。

        ``message_id`` 用 ``whale-wake:`` 前缀，并且登记在本进程的随机编号表
        里；门卫只认这表，客户端伪造前缀过不去。``sender`` 必须是目标 QQ
        ——aiocqhttp 私聊的投递地址就取它（J0）。
        """
        session_id = str(wake_round.sender_id or "").strip()
        if not session_id:
            session_id = str(wake_round.umo or "").rsplit(":", 1)[-1]
        if not session_id:
            logger.warning(LOG_PREFIX + "唤醒会话没有对方 QQ，跳过")
            return False
        if not self._target_llm_enabled(wake_round.umo):
            if wake_round.umo not in self._warned_llm_off:
                self._warned_llm_off.add(wake_round.umo)
                logger.warning(
                    LOG_PREFIX
                    + "目标会话关闭了 AI 能力，唤醒轮不会进模型；"
                    "未读/待唤醒先保留，等配置恢复后再试。"
                )
            return False
        message_id = WAKE_MESSAGE_PREFIX + uuid.uuid4().hex
        self._mark_own_wake(message_id)
        self._register_wake_round(message_id, wake_round)
        try:
            abm = await StarTools.create_message(
                type=MessageType.FRIEND_MESSAGE.value,
                self_id=self._self_id_for(wake_round.platform_id),
                session_id=session_id,
                sender=MessageMember(
                    user_id=session_id,
                    nickname=wake_round.peer_name or None,
                ),
                message=[Plain(text=wake_round.text)],
                message_str=wake_round.text,
                message_id=message_id,
            )
            await StarTools.create_event(
                abm, platform=wake_round.platform_id, is_wake=True
            )
        except Exception:
            self._forget_own_wake(message_id)
            self._wake_rounds.pop(message_id, None)
            raise
        return True

    def _target_llm_enabled(self, umo: str) -> bool:
        """目标会话有没有关闭 AI 能力；读不到按开启处理。"""
        try:
            conf = self.context.get_config(umo=umo)
        except Exception:  # noqa: BLE001
            return True
        settings = conf.get("provider_settings") if isinstance(conf, dict) else None
        settings = settings if isinstance(settings, dict) else {}
        return settings.get("enable", True) is not False

    async def _backfill_sleeping_message(self, event: AstrMessageEvent) -> bool:
        """睡着时的一条私聊：补进目标会话历史并记未读；返回是否补进历史。

        先写历史再记未读：两步之间进程被杀时，消息正文已经在历史里，不会
        出现「有未读条数、却没有内容」。补历史失败时返回 False，由门卫决定
        放行这条消息，不静默丢掉。
        """
        platform_id = event.get_platform_id()
        umo = event.unified_msg_origin
        peer_name = event.get_sender_name() or ""
        content = self._history_content(event)
        try:
            async with acquire_lock(umo):
                written = await self._append_history_locked(
                    umo, platform_id, "user", content
                )
        except Exception:  # noqa: BLE001 - 补历史失败由门卫放行，避免丢消息
            logger.warning(LOG_PREFIX + "睡着时的消息没能补进历史")
            return False
        if not written:
            logger.warning(LOG_PREFIX + "睡着时的消息没能补进历史")
            return False
        try:
            self.wake_runtime.mark_unread(platform_id, umo, peer_name)
        except Exception:  # noqa: BLE001 - 内容已进历史，未读记不上不影响它
            logger.warning(LOG_PREFIX + "记录未读失败（消息已补进历史）")
        return True

    async def _append_history_locked(
        self,
        umo: str,
        platform_id: str,
        role: str,
        content: list[dict],
        *,
        conversation_id: str | None = None,
    ) -> bool:
        """往目标会话历史追加一条消息；调用方必须已经拿着目标会话锁。

        没有当前对话就先建一个，和睡着时补历史的做法一致。返回是否写成。
        """
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            logger.warning(LOG_PREFIX + "拿不到会话管理器，没能补进历史")
            return False
        if conversation_id is None:
            conversation_id = await manager.get_curr_conversation_id(umo)
        if not conversation_id:
            conversation_id = await manager.new_conversation(
                umo, platform_id=platform_id
            )
        conversation = await manager.get_conversation(umo, conversation_id)
        if conversation is None:
            return False
        history = json.loads(conversation.history or "[]")
        if not isinstance(history, list):
            history = []
        history.append({"role": role, "content": content})
        await manager.update_conversation(umo, conversation_id, history=history)
        return True

    # ------------------------------------------------------ 主动发消息

    async def _resolve_send_target(
        self, platform_id: str, raw: str
    ) -> tuple[str, str, str]:
        """只接受这台机器人私聊过的 QQ 号。"""
        if not isinstance(raw, str) or not (raw.isascii() and raw.isdigit()):
            return "", "", "target 填对方的 QQ 号，只能用数字 0–9。"
        umo = f"{platform_id}:FriendMessage:{raw}"
        if not await self._has_private_conversation(umo):
            return "", "", "还没和这个人私聊过，不能主动发消息。"
        return raw, self._peer_name(platform_id, raw), ""

    async def _has_private_conversation(self, umo: str) -> bool:
        """这个会话有没有对话历史；查不到按没有处理，宁可不发。

        先查对话列表（直接读库，能看到所有历史对话）；旧版本没有这个方法
        时退回当前对话 ID。读库出错时也按没有处理，避免发给陌生人。
        """
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return False
        lister = getattr(manager, "get_conversations", None)
        if callable(lister):
            try:
                conversations = await lister(unified_msg_origin=umo)
            except TypeError:
                try:
                    conversations = await lister(umo)
                except Exception:  # noqa: BLE001
                    return False
            except Exception:  # noqa: BLE001
                return False
            return bool(conversations)
        try:
            conversation_id = await manager.get_curr_conversation_id(umo)
        except Exception:  # noqa: BLE001
            return False
        return bool(conversation_id)

    def _planned_segments(
        self, umo: str, text: str, platform_name: str = ""
    ) -> list[tuple[str, float]]:
        """按目标会话的分段设置算出 [(文字, 发送前停顿)]。

        和 AstrBot 的 result_decorate / respond 一样，官方号、钉钉这类平台
        不参与分段；返回空列表表示清理规则删掉了全部分段，什么也不发。
        """
        if platform_name in segmentation.EXCLUDED_PLATFORMS:
            return [(text, 0.0)]
        try:
            conf = self.context.get_config(umo=umo)
        except Exception:  # noqa: BLE001 - 读不到配置就按不分段处理
            conf = {}
        settings: object = {}
        if isinstance(conf, dict):
            platform_settings = conf.get("platform_settings")
            if isinstance(platform_settings, dict):
                settings = platform_settings.get("segmented_reply") or {}
        try:
            plan = segmentation.plan_sends(
                [{"type": "plain", "text": text}], settings
            )
        except Exception:  # noqa: BLE001 - 分段出问题时退回整条发送
            logger.warning(LOG_PREFIX + "读取分段设置失败，改为整条发送")
            return [(text, 0.0)]
        if plan is None:
            return [(text, 0.0)]
        segments: list[tuple[str, float]] = []
        for item in plan:
            try:
                segment = str(item.messages[0]["text"])
            except (AttributeError, IndexError, KeyError, TypeError):
                continue
            if segment:
                segments.append((segment, float(item.delay)))
        return segments

    async def _send_segments(
        self, umo: str, segments: list[tuple[str, float]], *, on_sent=None, may_send=None
    ) -> tuple[str, bool]:
        """逐段发送；返回 (实际发出的文字, 是否全部发出)。

        AstrBot 的 ``context.send_message`` 返回 True 只表示"找到匹配的
        平台"（见它的 docstring），适配器内部吞掉发送错误时这里无法感知；
        能找到平台就按发送成功处理，与 J0 问题 4 的推荐做法一致。
        """
        sent_parts: list[str] = []
        for text, delay in segments:
            if delay > 0:
                await asyncio.sleep(delay)
            if may_send is not None and not await may_send():
                break
            try:
                ok = await self.context.send_message(
                    umo, MessageChain([Plain(text=text)])
                )
            except Exception:  # noqa: BLE001 - 发不出去时保留已发出的部分
                logger.warning(LOG_PREFIX + "主动消息发送失败")
                ok = False
            if not ok:
                break
            sent_parts.append(text)
            if on_sent is not None:
                on_sent(text)
        return "".join(sent_parts), len(sent_parts) == len(segments)

    @staticmethod
    def _history_content(event: AstrMessageEvent) -> list[dict]:
        """把一条消息摊成历史里的 text 内容块。

        文字照原样；图片、语音、文件等用占位符，纯附件也有历史记录，
        免得“N 条未读”和会话历史对不上。
        """
        parts: list[dict] = []
        getter = getattr(event, "get_messages", None)
        components = getter() if callable(getter) else []
        for component in components or []:
            kind = getattr(component, "type", "")
            kind = str(getattr(kind, "value", kind) or "")
            if kind == "Plain":
                text = str(getattr(component, "text", "") or "")
                if text:
                    parts.append({"type": "text", "text": text})
                continue
            parts.append(
                {"type": "text", "text": MEDIA_PLACEHOLDER.get(kind, NON_TEXT_PLACEHOLDER)}
            )
        if parts:
            return parts
        text = str(event.get_message_str() or "").strip()
        if text:
            return [{"type": "text", "text": text}]
        return [{"type": "text", "text": NON_TEXT_PLACEHOLDER}]

    def _remember_peer(self, event: AstrMessageEvent) -> None:
        """记下这个私聊对象的称呼，用于交接时的目标身份和行动记录。"""
        try:
            self.store.remember_peer(
                event.get_platform_id(),
                event.get_sender_id(),
                event.get_sender_name() or "",
            )
        except Exception:  # noqa: BLE001 - 称呼没记下不影响这一轮
            logger.warning(LOG_PREFIX + "记录私聊对象失败")

    def _peer_name(self, platform_id: str, sender_id: str) -> str:
        try:
            return self.store.get_peer_name(platform_id, sender_id)
        except Exception:  # noqa: BLE001
            return ""

    def _remember_self_id(self, event: AstrMessageEvent) -> None:
        """记下每个机器人的 self_id，合成事件要填。"""
        getter = getattr(event, "get_self_id", None)
        if not callable(getter):
            return
        try:
            self_id = str(getter() or "")
            if not self_id:
                return
            key = f"self_id:{event.get_platform_id()}"
            if self.store.get_meta(key) != self_id:
                self.store.set_meta(key, self_id)
        except Exception:  # noqa: BLE001 - 记不下来也不影响这一轮
            return

    async def _remember_bot_login(self, event: AstrMessageEvent) -> None:
        """Cache the OneBot login, routed to and verified against the event's bot account."""
        if event.get_platform_name() != "aiocqhttp":
            return
        platform_id = event.get_platform_id()
        client = getattr(event, "bot", None)
        self_id = getattr(event, "get_self_id", lambda: "")()
        call_action = getattr(client, "call_action", None)
        if not self_id or not callable(call_action):
            return
        self_id_text = str(self_id)
        now = time.monotonic()
        cached = self._bot_logins.get(platform_id)
        if cached and cached[0] == self_id_text and cached[1] is client and now < cached[2]:
            return
        # Rate-limit failed lookups and concurrent messages as well as successful ones.
        pending = (self_id_text, client, now + 30, "")
        self._bot_logins[platform_id] = pending
        try:
            result = await asyncio.wait_for(
                call_action(action="get_login_info", self_id=self_id), timeout=0.5,
            )
        except Exception:  # the display name is optional
            return
        if not isinstance(result, dict) or str(result.get("user_id")) != self_id_text:
            return
        nickname = format_action_reason(result.get("nickname"))
        if nickname and self._bot_logins.get(platform_id) is pending:
            self._bot_logins[platform_id] = (self_id_text, client, now + 300, nickname)

    def _bot_actor(self, platform_id: str, *, event: AstrMessageEvent | None = None) -> str:
        cached = self._bot_logins.get(platform_id)
        if cached and cached[3] and time.monotonic() < cached[2]:
            if event is not None:
                self_id = str(event.get_self_id() or "")
                client = getattr(event, "bot", None)
            else:
                self_id = self._self_id_for(platform_id)
                try:
                    adapter = self.context.get_platform_inst(platform_id)
                    client = adapter.get_client()
                except Exception:  # adapter unavailable or replaced
                    client = None
            if cached[0] == self_id and cached[1] is client:
                return cached[3]
        return f"机器人（{platform_id}）" if platform_id else "机器人"

    def _self_id_for(self, platform_id: str) -> str:
        try:
            return self.store.get_meta(f"self_id:{platform_id}")
        except Exception:  # noqa: BLE001
            return ""

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        """AstrBot 在 WakingCheckStage 里按 admins_id 算出 role。"""
        checker = getattr(event, "is_admin", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:  # noqa: BLE001 - 退回看 role
                pass
        return str(getattr(event, "role", "") or "") == "admin"

    def _is_wake_command(self, event: AstrMessageEvent) -> bool:
        """按原始纯文本消息精确匹配，排除带附件或引用的消息。"""
        text = getattr(getattr(event, "message_obj", None), "message_str", None)
        configured = str(self._cfg("wake_command", DEFAULT_WAKE_COMMAND) or "")
        if not isinstance(text, str) or text.strip() != (configured.strip() or DEFAULT_WAKE_COMMAND):
            return False
        for component in event.get_messages() or []:
            kind = getattr(component, "type", "")
            if not isinstance(component, Plain) and getattr(kind, "value", kind) != "Plain":
                return False
        return True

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
                actor_name=self._bot_actor(event.get_platform_id(), event=event),
                target=target,
                reason=format_action_reason(reason),
            )
        except Exception:  # noqa: BLE001 - 行动记录失败不能拖垮这一轮
            logger.warning(LOG_PREFIX + "行动记录写入失败")
