"""把拆分结果与 AstrBot 4.29.4 的真实代码对照（PLAN 阶段 F 第 4 条）。

对照脚本需要 ``docker`` 和本地镜像 ``astrbot:4.29.4-dev``；环境里没有时
跳过，而不是把脚本留在测试套件之外。脚本在 ``--network none`` 的临时
容器里跑 AstrBot 自己的 ``ResultDecorateStage.process``，插件这边直接
调用 ``segmentation.split_text``，逐条比较。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "compare_with_astrbot.py"
IMAGE = "astrbot:4.29.4-dev"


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
def test_split_text_matches_astrbot_code():
    completed = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, (
        "插件与 AstrBot 的拆分结果不一致：\n"
        f"{completed.stdout}\n{completed.stderr}"
    )
