"""鲸醒管理页的源码层面断言：脚本顺序、node --check、接口与后端对得上。

页面只有一个原生 JS 文件（pages/wake/app.js），由 index.html 加载。点击、
刷新这类运行时行为由 test_web_api.py 直接调接口覆盖；这里锁住接线与
"用户内容不能当 HTML 插进页面"。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import test_web_api as api_test

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "pages" / "wake"

SCRIPT_ORDER = ["app.js"]


def _page(name: str) -> str:
    return (PAGE / name).read_text("utf-8")


def _all_js() -> dict[str, str]:
    return {path.name: path.read_text("utf-8") for path in sorted(PAGE.glob("*.js"))}


def _strip_comments(source: str) -> str:
    """去掉 /* */ 与 // 注释（只为查源码里有没有某个写法）。"""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"(?m)(^|[^:\"'\\])//.*$", r"\1", source)


# ------------------------------------------------------------ 页面骨架


def test_index_html_loads_scripts_in_dependency_order_without_external_resources():
    html = _page("index.html")
    sources = re.findall(r'<script[^>]*\ssrc="([^"]+)"', html)
    # 桥接脚本必须是这个固定路径：AstrBot 按它改写成带令牌与主题的地址
    assert sources[0] == "/api/plugin/page/bridge-sdk.js"
    assert sources[1:] == ["./" + name for name in SCRIPT_ORDER]
    for name in SCRIPT_ORDER:
        assert (PAGE / name).is_file(), name
    # 没有内联脚本、内联事件，也没有外链字体、CDN
    assert not re.search(r"<script(?![^>]*\ssrc=)", html)
    assert not re.search(r"\son[a-z]+\s*=", html)
    assert "<style" not in html
    for name in ["index.html", "style.css", *SCRIPT_ORDER]:
        code = _strip_comments(_page(name))
        urls = set(
            re.findall(r"(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s\"')]*", code)
        )
        assert urls == set(), (name, urls)
    css = _page("style.css")
    assert "@import" not in css and "url(" not in css
    assert 'id="app"' in html
    assert 'id="toasts"' in html


def test_page_title_is_localized():
    """AstrBot 从 .astrbot-plugin/i18n/<locale>.json 的 pages.wake.title 取页面标题。"""
    for locale in ("zh-CN", "en-US"):
        path = ROOT / ".astrbot-plugin" / "i18n" / f"{locale}.json"
        data = json.loads(path.read_text("utf-8"))
        assert data["pages"]["wake"]["title"]


def test_actions_panel_shows_the_retention_hint_when_limited():
    """PLAN 3.14.2：设了 action_keep_days 上限时，行动记录面板要提示只显示近 N 天。"""
    source = _page("app.js")
    assert "data.keepDays" in source
    assert "仅显示近 " in source


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")
def test_every_js_file_passes_node_check():
    for name in SCRIPT_ORDER:
        result = subprocess.run(
            ["node", "--check", str(PAGE / name)], capture_output=True, text=True
        )
        assert result.returncode == 0, (name, result.stderr)


def test_page_never_builds_html_from_strings():
    """称呼、原因、备注、会话都是用户内容：只能当文字放进页面。"""
    forbidden = [
        r"\.innerHTML",
        r"outerHTML",
        r"insertAdjacentHTML",
        r"document\.write",
        r"\beval\s*\(",
        r"new\s+Function",
        r"srcdoc",
        r"DOMParser",
        r"createContextualFragment",
        # 沙箱 iframe 没有 allow-same-origin / allow-modals
        r"localStorage",
        r"sessionStorage",
        r"window\.(?:prompt|alert|confirm)\b",
        r"(?<![\w.])(?:prompt|alert)\s*\(",
        r"javascript:",
        r"setAttribute\(\s*[\"']on",
    ]
    for name, source in _all_js().items():
        code = _strip_comments(source)
        for pattern in forbidden:
            assert not re.search(pattern, code), (name, pattern)


# ------------------------------------------------------------ 接口对得上


def _used_endpoints() -> set[tuple[str, str]]:
    used = set()
    for _name, source in _all_js().items():
        code = _strip_comments(source)
        for endpoint in re.findall(r'apiGet\(\s*"([^"]+)"', code):
            used.add((endpoint, "GET"))
        for endpoint in re.findall(r'apiPost\(\s*"([^"]+)"', code):
            used.add((endpoint, "POST"))
    return used


def test_every_endpoint_the_page_calls_is_a_registered_route(tmp_path):
    _plugin, dashboard = api_test.setup(tmp_path)
    routes = {(path, method) for path, method, _handler, _desc in dashboard._routes()}
    used = _used_endpoints()
    assert used, "没有从页面源码里读到任何接口调用"
    assert used <= routes, sorted(used - routes)


def test_every_registered_route_has_an_entry_in_the_page(tmp_path):
    """后端注册的每个管理页接口，页面里都有调用。"""
    _plugin, dashboard = api_test.setup(tmp_path)
    routes = {(path, method) for path, method, _handler, _desc in dashboard._routes()}
    assert routes <= _used_endpoints(), sorted(routes - _used_endpoints())
