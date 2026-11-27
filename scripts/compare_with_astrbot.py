#!/usr/bin/env python3
"""把同一批样例文字交给插件的拆分函数和 AstrBot 自己的代码，逐条比对结果。

AstrBot 那边在 ``docker run --rm --network none`` 起的 ``astrbot:4.29.4-dev``
临时容器里执行：构造一个 ``ResultDecorateStage``，直接跑它的 ``process``，
从而走的就是 AstrBot 4.29.4 的 ``core/pipeline/result_decorate/stage.py``。

用法（在仓库根目录）::

    .venv/bin/python scripts/compare_with_astrbot.py

退出码：0 表示全部一致，1 表示有不一致或容器运行失败。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_segmentation():
    """按文件路径加载 core/segmentation.py；它不依赖 AstrBot，也不用装桩。"""
    path = REPO_ROOT / "core" / "segmentation.py"
    spec = importlib.util.spec_from_file_location("whale_wake_segmentation", path)
    module = importlib.util.module_from_spec(spec)
    # dataclass 处理注解时会从 sys.modules 按模块名反查；先登记再执行
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


segmentation = _load_segmentation()

IMAGE = "astrbot:4.29.4-dev"

# 样例覆盖：中英文、各种标点、表情、超过字数阈值、正则/按字数两种拆分方式、
# 内容清理规则（含非法正则的兜底）。
CASES = [
    {
        "name": "中文句号问号感叹号",
        "text": "你好。今天天气不错！你说呢？",
        "settings": {},
    },
    {
        "name": "中文省略号和波浪号",
        "text": "让我想想…好吧~就这么办！",
        "settings": {},
    },
    {
        "name": "单个短句",
        "text": "只有一句。",
        "settings": {},
    },
    {
        "name": "没有标点",
        "text": "这句话没有标点符号",
        "settings": {},
    },
    {
        "name": "英文句子",
        "text": "Hello. How are you? I am fine!",
        "settings": {"regex": r".*?[.!?]+|.+$"},
    },
    {
        "name": "超过字数阈值",
        "text": "这是一段用来测试字数阈值的文字，" * 10 + "结束。",
        "settings": {"words_count_threshold": 150},
    },
    {
        "name": "字数刚好等于阈值",
        "text": "甲" * 74 + "。" + "乙" * 74 + "！",
        "settings": {"words_count_threshold": 150},
    },
    {
        "name": "表情符号",
        "text": "开心😊。难过😢！",
        "settings": {},
    },
    {
        "name": "中英混排和数字",
        "text": "我今天 run 了 5km。累！",
        "settings": {},
    },
    {
        "name": "换行分隔",
        "text": "第一行。\n第二行！",
        "settings": {},
    },
    {
        "name": "前后空格",
        "text": "  你好。 再见！  ",
        "settings": {},
    },
    {
        "name": "按字数拆分-中文句号感叹号",
        "text": "一。二！三",
        "settings": {"split_mode": "words", "split_words": ["。", "！"]},
    },
    {
        "name": "按字数拆分-省略号和波浪号",
        "text": "等等…好的~走吧",
        "settings": {"split_mode": "words", "split_words": ["…", "~"]},
    },
    {
        "name": "按字数拆分-没有分段词",
        "text": "一。二！三",
        "settings": {"split_mode": "words", "split_words": []},
    },
    {
        "name": "非法正则退回默认",
        "text": "你好。再见！",
        "settings": {"regex": "(["},
    },
    {
        "name": "正则匹配不到内容",
        "text": "你好。再见！",
        "settings": {"regex": "ZZZ"},
    },
    {
        "name": "清理标点",
        "text": "你好。今天！",
        "settings": {"content_cleanup_rule": "[。！？]"},
    },
    {
        "name": "清理语气词",
        "text": "好啊。走啊！",
        "settings": {"content_cleanup_rule": "啊"},
    },
    {
        "name": "非法清理正则跳过清理",
        "text": "你好。再见！",
        "settings": {"content_cleanup_rule": "(["},
    },
    {
        "name": "清理规则删空全部分段",
        "text": "你好。",
        "settings": {"content_cleanup_rule": ".*"},
    },
    {
        "name": "连续标点",
        "text": "真的吗？？？好的！！！",
        "settings": {},
    },
    {
        "name": "英文小数点不拆",
        "text": "我买了 3.5kg 苹果。好吃！",
        "settings": {},
    },
    {
        "name": "纯表情",
        "text": "😀😀😀",
        "settings": {},
    },
    {
        "name": "逗号不拆",
        "text": "你好，世界。再见！",
        "settings": {},
    },
    {
        "name": "按字数拆分-句尾没有标点的尾巴",
        "text": "一句。没有标点的尾巴",
        "settings": {"split_mode": "words", "split_words": ["。"]},
    },
]

# 在容器里执行：用 AstrBot 自己的 ResultDecorateStage.process 处理每一条样例。
# 下面的 DRIVER 是字符串，只在一次性容器里由 AstrBot 自己的解释器执行；
# 插件运行时不 import 这些非公开模块（J0 允许的只有 core/session_lock.py
# 里的 session_lock_manager）。
DRIVER = r"""
import asyncio
import json
import re
import sys
from types import SimpleNamespace

from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import ResultContentType
from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage


class FakeResult:
    def __init__(self, text):
        self.chain = [Plain(text)]
        self.result_content_type = ResultContentType.LLM_RESULT
        self.use_t2i_ = False

    def is_llm_result(self):
        return True

    def is_model_result(self):
        return True

    def get_plain_text(self):
        return " ".join(c.text for c in self.chain if isinstance(c, Plain))


class FakeEvent:
    def __init__(self, result):
        self._result = result
        self.extra = {}
        self.plugins_name = None
        self.unified_msg_origin = "slack:FriendMessage:u1"

    def get_result(self):
        return self._result

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    def get_platform_name(self):
        return "slack"

    def get_message_type(self):
        return "FriendMessage"

    def get_self_id(self):
        return "1"

    def get_sender_id(self):
        return "1"

    def get_sender_name(self):
        return "u"

    def is_stopped(self):
        return False


async def _no_tts(*args, **kwargs):
    return None


def make_stage(settings):
    # 等价于 ResultDecorateStage.initialize 里与分段有关的初始化
    stage = ResultDecorateStage.__new__(ResultDecorateStage)
    stage.reply_prefix = ""
    stage.reply_with_mention = False
    stage.reply_with_quote = False
    stage.t2i_word_threshold = 150
    stage.t2i_strategy = "local"
    stage.t2i_use_network = False
    stage.t2i_active_template = "default"
    stage.forward_threshold = 10**9
    stage.tts_trigger_probability = 0.0
    stage.words_count_threshold = int(settings.get("words_count_threshold", 150))
    stage.enable_segmented_reply = bool(settings.get("enable", True))
    stage.only_llm_result = bool(settings.get("only_llm_result", True))
    stage.split_mode = settings.get("split_mode", "regex")
    stage.regex = settings.get("regex", ".*?[。？！~…]+|.+$")
    stage.split_words = settings.get("split_words", ["。", "？", "！", "~", "…"])
    if stage.split_words:
        escaped_words = sorted(
            [re.escape(word) for word in stage.split_words], key=len, reverse=True
        )
        stage.split_words_pattern = re.compile(
            f"(.*?({'|'.join(escaped_words)})|.+$)", re.DOTALL
        )
    else:
        stage.split_words_pattern = None
    stage.content_cleanup_rule = settings.get("content_cleanup_rule", "")
    stage.content_safe_check_reply = False
    stage.content_safe_check_stage = None
    stage.show_reasoning = False
    stage.ctx = SimpleNamespace(
        astrbot_config={
            "provider_tts_settings": {"enable": False},
            "t2i": False,
        },
        plugin_manager=SimpleNamespace(
            context=SimpleNamespace(get_using_tts_provider_async=_no_tts)
        ),
    )
    return stage


async def run_case(case):
    stage = make_stage(case["settings"])
    result = FakeResult(case["text"])
    event = FakeEvent(result)
    async for _ in stage.process(event):
        pass
    return [comp.text for comp in result.chain if isinstance(comp, Plain)]


async def main():
    cases = json.loads(sys.stdin.read())
    results = []
    for case in cases:
        try:
            results.append(await run_case(case))
        except Exception as exc:
            results.append({"error": f"{type(exc).__name__}: {exc}"})
    print("__RESULT_START__")
    print(json.dumps(results, ensure_ascii=False))
    print("__RESULT_END__")


asyncio.run(main())
"""


def run_astrbot_side() -> list:
    payload = json.dumps(
        [{"text": case["text"], "settings": case["settings"]} for case in CASES],
        ensure_ascii=False,
    )
    command = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "-i",
        "--entrypoint",
        "python",
        IMAGE,
        "-c",
        DRIVER,
    ]
    print(
        "运行 AstrBot 侧：docker run --rm --network none -i --entrypoint python "
        f"{IMAGE} -c <驱动>"
    )
    completed = subprocess.run(
        command,
        input=payload,
        text=True,
        capture_output=True,
    )
    if completed.returncode != 0:
        print("容器运行失败：", file=sys.stderr)
        print(completed.stderr, file=sys.stderr)
        raise SystemExit(1)

    output = completed.stdout
    try:
        body = output.split("__RESULT_START__\n", 1)[1].split(
            "\n__RESULT_END__", 1
        )[0]
        return json.loads(body)
    except (IndexError, json.JSONDecodeError):
        print("无法从容器输出里解析比对结果：", file=sys.stderr)
        print(output, file=sys.stderr)
        print(completed.stderr, file=sys.stderr)
        raise SystemExit(1)


def main() -> int:
    astrbot_results = run_astrbot_side()
    if len(astrbot_results) != len(CASES):
        print(
            f"结果数量不一致：样例 {len(CASES)}，AstrBot 返回 {len(astrbot_results)}",
            file=sys.stderr,
        )
        return 1

    failures = 0
    for case, expected in zip(CASES, astrbot_results):
        actual = segmentation.split_text(case["text"], case["settings"])
        if isinstance(expected, dict) and "error" in expected:
            print(f"[FAIL] {case['name']}：AstrBot 侧报错 {expected['error']}")
            failures += 1
            continue
        if actual == expected:
            print(f"[ OK ] {case['name']}：{actual!r}")
        else:
            print(f"[FAIL] {case['name']}")
            print(f"       AstrBot: {expected!r}")
            print(f"       插件   : {actual!r}")
            failures += 1

    total = len(CASES)
    print(f"\n共 {total} 条样例，{total - failures} 条一致，{failures} 条不一致")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
