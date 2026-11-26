import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def reset_stub_star_tools():
    """每个测试都从干净的合成事件记录开始，避免互相看到上一轮的发送。"""
    from scripts import astrbot_stub

    astrbot_stub.install()
    astrbot_stub.StarTools.reset()
    yield
    astrbot_stub.StarTools.reset()
