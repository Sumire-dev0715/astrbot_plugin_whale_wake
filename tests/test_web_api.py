"""鲸醒管理页接口：状态、解封（逃生口）、取消待唤醒、行动记录筛选。"""

from __future__ import annotations

import importlib
import sys
import time

from support import FakeContext, FakeEvent, PluginClass, make_plugin, run, store

PACKAGE = "whale_wake_under_test"


class FakeRequest:
    def __init__(self):
        self.query: dict = {}
        self.body = None

    async def json(self, default=None):
        return default if self.body is None else self.body


REQUEST = FakeRequest()
web_api = importlib.import_module(f"{PACKAGE}.web_api")


def setup(tmp_path):
    """真实插件实例 + 管理页接口；请求对象换成可控的假请求。"""
    web_api._plugin_request = REQUEST
    REQUEST.query = {}
    REQUEST.body = None
    plugin = make_plugin(tmp_path)
    return plugin, web_api.WakeDashboard(plugin)


def call(dashboard, endpoint):
    """像 AstrBot 一样调用注册后的视图（异常在这里转成 error 回执）。"""
    routes = {
        path: handler for path, _method, handler, _desc in dashboard._routes()
    }
    return run(dashboard._wrap(routes[endpoint])())


def test_plugin_init_registers_routes_and_unregister_keeps_others():
    """插件加载时真的挂上四个路由；卸载只摘掉自己前缀下的接口。"""
    context = FakeContext()
    context.registered_web_apis.append(
        ("/another_plugin/thing", None, ["GET"], "别人的接口")
    )
    plugin = PluginClass(context, {})

    routes = [item[0] for item in context.registered_web_apis]
    assert routes == [
        "/another_plugin/thing",
        web_api.ROUTE_PREFIX + "overview",
        web_api.ROUTE_PREFIX + "unblock",
        web_api.ROUTE_PREFIX + "wake/cancel",
        web_api.ROUTE_PREFIX + "actions",
    ]

    plugin.dashboard.unregister()

    assert [item[0] for item in context.registered_web_apis] == [
        "/another_plugin/thing"
    ]


def test_registers_four_routes(tmp_path):
    plugin, dashboard = setup(tmp_path)
    plugin.context.registered_web_apis.clear()

    dashboard.register()

    routes = {
        (route, tuple(methods))
        for route, _view, methods, _desc in plugin.context.registered_web_apis
    }
    assert routes == {
        (web_api.ROUTE_PREFIX + "overview", ("GET",)),
        (web_api.ROUTE_PREFIX + "unblock", ("POST",)),
        (web_api.ROUTE_PREFIX + "wake/cancel", ("POST",)),
        (web_api.ROUTE_PREFIX + "actions", ("GET",)),
    }
    # 再注册一次不会留下重复路由
    dashboard.register()
    assert len(plugin.context.registered_web_apis) == 4
    dashboard.unregister()
    assert plugin.context.registered_web_apis == []


def test_overview_reports_sleep_pending_and_blocks(tmp_path):
    plugin, dashboard = setup(tmp_path)
    plugin.store.add_block("Bot-A", "123", "小林", "骚扰")
    plugin.store.add_pending(
        "Bot-A",
        "Bot-A:FriendMessage:200",
        time.time() + 600,
        note="喝水",
        ts=time.time(),
    )
    plugin.wake_runtime.sleep(None, platform_id="Bot-A", umo="Bot-A:FriendMessage:123", peer_name="小林")

    result = call(dashboard, "overview")

    assert result["status"] == "ok"
    data = result["data"]
    assert data["sleeping"] is True
    assert data["sleepUntil"] == ""
    assert data["pendingCount"] == 1
    assert data["blockedCount"] == 1
    assert data["pending"][0]["note"] == "喝水"
    assert data["pending"][0]["peerName"] == ""
    assert data["blocked"][0]["senderId"] == "123"
    assert data["blocked"][0]["peerName"] == "小林"
    assert data["actionLabels"]["send"] == "主动发消息"


def test_unblock_is_the_escape_hatch(tmp_path, monkeypatch):
    """管理页解封后，门卫不再拦这个人的消息。"""
    plugin, dashboard = setup(tmp_path)
    plugin.store.add_block("Bot-A", "123", "小林", "骚扰")

    blocked = FakeEvent(platform_id="Bot-A", sender_id="123", name="小林")
    run(plugin.gate_blocked(blocked))
    assert blocked.is_stopped() is True

    async def unexpected_tool(*args, **kwargs):
        raise AssertionError("管理页解封不经过 LLM 工具")

    monkeypatch.setattr(plugin, "whale_unblock_contact", unexpected_tool)
    REQUEST.body = {"platformId": "Bot-A", "senderId": "123"}
    result = call(dashboard, "unblock")

    assert result["status"] == "ok"
    assert "已解除" in result["data"]["message"]
    assert plugin.store.is_blocked("Bot-A", "123") is False
    record, = call(dashboard, "actions")["data"]["records"]
    assert (record["action"], record["peerId"], record["actorName"]) == ("unblock", "123", "管理页")

    released = FakeEvent(platform_id="Bot-A", sender_id="123", name="小林")
    run(plugin.gate_blocked(released))
    assert released.is_stopped() is False


def test_unblock_missing_block_is_an_error(tmp_path):
    plugin, dashboard = setup(tmp_path)
    REQUEST.body = {"platformId": "Bot-A", "senderId": "123"}

    result = call(dashboard, "unblock")

    assert result["status"] == "error"
    assert "没有这个人" in result["message"]


def test_unblock_requires_both_ids(tmp_path):
    plugin, dashboard = setup(tmp_path)
    REQUEST.body = {"platformId": "Bot-A"}

    result = call(dashboard, "unblock")

    assert result["status"] == "error"
    assert "都要填" in result["message"]


def test_cancel_pending(tmp_path):
    plugin, dashboard = setup(tmp_path)
    pending_id = plugin.store.add_pending(
        "Bot-A", "Bot-A:FriendMessage:01234567890123456789", time.time() + 600, note="喝水"
    )
    REQUEST.body = {"id": pending_id}

    result = call(dashboard, "wake/cancel")

    assert result["status"] == "ok"
    assert plugin.store.list_pending() == []
    record, = call(dashboard, "actions")["data"]["records"]
    assert record["action"] == "wake_cancel"
    assert record["peerId"] == "01234567890123456789"
    assert record["actorName"] == "管理页"


def test_cancel_rejects_bad_or_missing_ids(tmp_path):
    plugin, dashboard = setup(tmp_path)

    REQUEST.body = {"id": "abc"}
    assert call(dashboard, "wake/cancel")["status"] == "error"
    REQUEST.body = {"id": 99999}
    missing = call(dashboard, "wake/cancel")
    assert missing["status"] == "error"
    assert "没有这个唤醒" in missing["message"]


def test_actions_filter_by_time_and_action(tmp_path):
    plugin, dashboard = setup(tmp_path)
    base = 1_700_000_000.0
    for platform, action, offset in (
        ("Bot-A", "skip", 0),
        ("Bot-A", "block", 60),
        ("Bot-A", "skip", 120),
        ("Bot-B", "skip", 180),
    ):
        plugin.store.record_action(
            action,
            ts=base + offset,
            platform_id=platform,
            umo=f"{platform}:FriendMessage:1",
            peer_name="小林",
        )
    REQUEST.query = {
        "start": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(base + 30)),
        "end": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(base + 150)),
        "action": "skip",
        "limit": "50",
    }

    result = call(dashboard, "actions")

    assert result["status"] == "ok"
    records = result["data"]["records"]
    assert [record["action"] for record in records] == ["skip"]
    assert records[0]["peerName"] == "小林"
    assert records[0]["peerId"] == "1"
    assert records[0]["actorName"] == ""
    assert result["data"]["labels"]["skip"] == "不回"
    # 页面用这个值显示「仅显示近 N 天」；默认 365 天。
    assert result["data"]["keepDays"] == 365

    plugin.config["action_keep_days"] = 0
    assert call(dashboard, "actions")["data"]["keepDays"] == 0


def test_dashboard_exposes_and_filters_both_call_only_actions(tmp_path):
    plugin, dashboard = setup(tmp_path)
    for action, label in (
        (store.ACTION_HANDOFF_QUEUED, "交接已排队"),
        (store.ACTION_LIST_ACTIONS, "查询行动"),
    ):
        plugin.store.record_action(action, platform_id="Bot-A", reason="简短原因")
        REQUEST.query = {"action": action}
        result = call(dashboard, "actions")
        assert result["status"] == "ok"
        records = result["data"]["records"]
        assert [item["action"] for item in records] == [action]
        assert records[0]["reason"] == "简短原因"
        assert result["data"]["labels"][action] == label
        assert call(dashboard, "overview")["data"]["actionLabels"][action] == label


def test_actions_rejects_bad_filters(tmp_path):
    plugin, dashboard = setup(tmp_path)

    REQUEST.query = {"action": "不存在的动作"}
    assert call(dashboard, "actions")["status"] == "error"

    REQUEST.query = {"start": "昨天"}
    bad_time = call(dashboard, "actions")
    assert bad_time["status"] == "error"
    assert "看不懂" in bad_time["message"]

    REQUEST.query = {"start": "2026-11-28", "end": "2026-11-27"}
    reversed_range = call(dashboard, "actions")
    assert reversed_range["status"] == "error"
    assert "晚于" in reversed_range["message"]


def test_actions_limit_is_capped_at_50(tmp_path):
    plugin, dashboard = setup(tmp_path)
    for index in range(60):
        plugin.store.record_action(
            "skip", ts=1_700_000_000.0 + index, platform_id="Bot-A"
        )
    REQUEST.query = {"limit": "999"}

    result = call(dashboard, "actions")

    assert result["status"] == "ok"
    assert len(result["data"]["records"]) == 50
    assert result["data"]["limit"] == 50


def test_wrapper_turns_unexpected_errors_into_error_payload(tmp_path):
    plugin, dashboard = setup(tmp_path)

    def boom():
        raise RuntimeError("database is locked")

    view = dashboard._wrap(boom)
    result = run(view())

    assert result["status"] == "error"
    assert "服务器内部错误" in result["message"]
