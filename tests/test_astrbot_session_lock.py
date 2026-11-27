"""用 AstrBot 4.29.4 的真实 session_lock_manager 跑 hold_lock 与 wake_send。

仓库里的桩测试把 ``session_lock_manager.acquire_lock`` 换成了替身；这里在
``--network none`` 的临时容器里用镜像自己的实现，防止把 async context
manager 当成 ``asyncio.Lock`` 这类错误在替身里蒙混过去。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "astrbot:4.29.4-dev"

DRIVER = r"""
import asyncio
import json
import sys
import types
from pathlib import Path

package = types.ModuleType("astrbot_plugin_whale_wake")
package.__path__ = ["/plugin"]
sys.modules["astrbot_plugin_whale_wake"] = package

from astrbot_plugin_whale_wake.core.session_lock import hold_lock  # noqa: E402
from astrbot_plugin_whale_wake.main import WhaleWakePlugin  # noqa: E402


class FakeConversation:
    def __init__(self, history):
        self.history = json.dumps(history, ensure_ascii=False)


class FakeConversationManager:
    def __init__(self):
        self.cid = "conv-1"
        self.history = []

    async def get_conversations(self, unified_msg_origin=None, platform_id=None):
        return [object()]

    async def get_curr_conversation_id(self, umo):
        return self.cid

    async def new_conversation(self, umo, platform_id=None, **kwargs):
        return self.cid

    async def get_conversation(self, umo, cid):
        return FakeConversation(self.history)

    async def update_conversation(self, umo, conversation_id=None, history=None, **kwargs):
        self.history = list(history or [])


class FakeContext:
    def __init__(self):
        self.conversation_manager = FakeConversationManager()
        self.platform_manager = None
        self.sent = []
        self.routes = []

    def get_config(self, umo=None):
        return {
            "provider_settings": {},
            "platform_settings": {"segmented_reply": {"enable": False}},
        }

    async def send_message(self, session, message_chain):
        self.sent.append(
            (str(session), "".join(part.text for part in message_chain.chain))
        )
        return True

    def register_web_api(self, route, view, methods, desc):
        self.routes.append(route)


class FakeEvent:
    unified_msg_origin = "aiocqhttp:FriendMessage:123"
    message_obj = types.SimpleNamespace(message_id="1")
    role = "member"

    def is_private_chat(self):
        return True

    def get_platform_name(self):
        return "aiocqhttp"

    def get_platform_id(self):
        return "aiocqhttp"

    def get_sender_id(self):
        return "123"

    def get_sender_name(self):
        return "小周"

    def get_self_id(self):
        return "10000"

    def get_message_str(self):
        return ""


async def probe_lock_timeout():
    started = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with hold_lock("aiocqhttp:FriendMessage:200", 5):
            started.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await started.wait()
    try:
        async with hold_lock("aiocqhttp:FriendMessage:200", 0.1):
            return "acquired"
    except TimeoutError:
        return "timeout"
    finally:
        release.set()
        await task


async def main():
    context = FakeContext()
    plugin = WhaleWakePlugin(context, {})
    reply = await plugin.wake_send(FakeEvent(), "200", "你好。再见！")
    print(
        "WAKE_JSON "
        + json.dumps(
            {
                "reply": reply,
                "sent": context.sent,
                "history": context.conversation_manager.history,
                "routes": context.routes,
                "timeout": await probe_lock_timeout(),
            },
            ensure_ascii=False,
        )
    )


asyncio.run(main())
"""


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        completed = subprocess.run(
            ["docker", "image", "inspect", IMAGE],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


@pytest.mark.skipif(
    not _docker_ready(), reason="需要 docker 与 astrbot:4.29.4-dev 镜像"
)
def test_wake_send_with_real_session_lock():
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-v",
            f"{ROOT}:/plugin:ro",
            "--entrypoint",
            "python",
            IMAGE,
            "-c",
            DRIVER,
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    lines = [
        line
        for line in completed.stdout.splitlines()
        if line.startswith("WAKE_JSON ")
    ]
    assert lines, completed.stdout + completed.stderr
    payload = json.loads(lines[-1][len("WAKE_JSON ") :])

    assert payload["reply"] == "已发给200。"
    assert payload["sent"] == [["aiocqhttp:FriendMessage:200", "你好。再见！"]]
    assert payload["history"][-1]["role"] == "assistant"
    assert payload["history"][-1]["content"] == [
        {"type": "text", "text": "（主动发的）你好。再见！"}
    ]
    assert len(payload["routes"]) == 4
    assert payload["timeout"] == "timeout"
