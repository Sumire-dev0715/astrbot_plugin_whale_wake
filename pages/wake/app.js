/* 鲸醒管理页。AstrBot 在沙箱 iframe 内提供接口桥接和主题。
 * 所有用户内容均作为纯文本放入 DOM。
 */
(function () {
  "use strict";

  var bridge = window.AstrBotPluginView || window.AstrBotPluginPage || null;
  var state = {
    loading: false,
    filtering: false,
    mutating: false,
    overview: null,
    overviewError: "",
    actions: null,
    actionError: "",
    actionKeepDays: 0,
    labels: {},
    filters: { start: "", end: "", action: "", limit: "20" },
    confirm: null
  };

  function h(tag, attrs, children) {
    var element = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      var value = attrs[key];
      if (value === null || value === undefined || value === false) {
        return;
      }
      if (key === "class") {
        element.className = value;
      } else if (["onclick", "oninput", "onchange", "onsubmit", "onkeydown"].includes(key)) {
        element.addEventListener(key.slice(2), value);
      } else {
        element.setAttribute(key, String(value));
      }
    });
    (children || []).forEach(function (child) {
      if (child !== null && child !== undefined && child !== false) {
        element.append(child.nodeType ? child : document.createTextNode(String(child)));
      }
    });
    return element;
  }

  function icon(name) {
    return h("span", { class: "icon icon-" + name, "aria-hidden": "true" });
  }

  function time(value, className) {
    return value
      ? h("time", { class: className, datetime: value.replace(" ", "T") }, [value])
      : "—";
  }

  function errorText(err) {
    return err && err.message ? String(err.message) : String(err || "请求失败");
  }

  function toast(message, kind) {
    var item = h("div", { class: "toast " + (kind || "ok") }, [message]);
    document.getElementById("toasts").append(item);
    window.setTimeout(function () { item.remove(); }, 3200);
  }

  function apiGet(endpoint, params) {
    return bridge.apiGet(endpoint, params || {});
  }

  function apiPost(endpoint, body) {
    return bridge.apiPost(endpoint, body);
  }

  async function loadOverview() {
    state.overviewError = "";
    try {
      var data = await apiGet("overview");
      state.overview = data || null;
      if (data && data.actionLabels) {
        state.labels = data.actionLabels;
      }
    } catch (err) {
      state.overviewError = errorText(err);
    }
  }

  async function loadActions() {
    state.actionError = "";
    try {
      var data = await apiGet("actions", Object.assign({}, state.filters));
      state.actions = (data && data.records) || [];
      state.actionKeepDays = data && typeof data.keepDays === "number" ? data.keepDays : 0;
      if (data && data.labels) {
        state.labels = data.labels;
      }
    } catch (err) {
      state.actionError = errorText(err);
    }
  }

  async function reload() {
    state.loading = true;
    state.overviewError = "";
    state.actionError = "";
    render();
    await Promise.all([loadOverview(), loadActions()]);
    state.loading = false;
    render();
  }

  function busy() {
    return state.loading || state.filtering || state.mutating;
  }

  async function applyFilters(event) {
    event.preventDefault();
    if (busy()) {
      return;
    }
    state.filtering = true;
    state.actionError = "";
    render();
    await loadActions();
    state.filtering = false;
    render();
  }

  async function confirmOperation(operation) {
    if (busy()) {
      return;
    }
    state.mutating = true;
    render();
    try {
      if (operation.kind === "unblock") {
        await apiPost("unblock", { platformId: operation.platformId, senderId: operation.senderId });
        toast("已解除 " + operation.label + " 的拉黑");
      } else {
        await apiPost("wake/cancel", { id: operation.id });
        toast("已取消编号 " + operation.id + " 的唤醒");
      }
      state.confirm = null;
      await reload();
    } catch (err) {
      toast(errorText(err), "error");
    } finally {
      state.mutating = false;
      render();
    }
  }

  function render(focusKey) {
    var root = document.getElementById("app");
    var previous = document.activeElement;
    var previousKey = previous && previous.getAttribute("data-focus");
    var fallback = previous && previous.getAttribute("data-focus-fallback");
    var selection = previous && previous.tagName === "INPUT" ? [previous.selectionStart, previous.selectionEnd] : null;

    root.replaceChildren(h("main", { class: "shell" }, [
      renderHeader(),
      state.overviewError && h("div", { class: "notice", role: "alert" }, [state.overviewError]),
      renderOverview(),
      h("div", { class: "management" }, [renderPending(), renderBlocks()]),
      renderActions()
    ]));
    root.removeAttribute("aria-busy");

    var targets = Array.from(root.querySelectorAll("[data-focus]"));
    var target = targets.find(function (element) {
      return element.getAttribute("data-focus") === (focusKey || previousKey);
    }) || (fallback && document.getElementById(fallback));
    if (target) {
      target.focus({ preventScroll: true });
      if (selection && target.tagName === "INPUT") {
        target.setSelectionRange(selection[0], selection[1]);
      }
    }
  }

  function renderHeader() {
    var serverTime = state.overview && state.overview.serverTime;
    return h("header", { class: "topbar" }, [
      h("div", { class: "brand" }, [
        h("h1", {}, ["鲸醒管理"]),
        serverTime && h("p", { class: "server-time" }, ["服务器时间 ", time(serverTime)])
      ]),
      h("button", {
        type: "button", class: "btn", "aria-disabled": busy() ? "true" : null,
        "data-focus": "refresh", onclick: function () { if (!busy()) { reload(); } }
      }, [icon("refresh"), state.loading ? "刷新中…" : "刷新"])
    ]);
  }

  function renderOverview() {
    var overview = state.overview;
    // The overview API returns pending wakes in due-time order.
    var next = overview && (overview.pending || [])[0];
    var sleeping = overview && overview.sleeping;
    var status = overview ? (sleeping ? "睡着" : "醒着") : (state.loading ? "加载中…" : "状态未知");
    var tone = overview ? (sleeping ? "amber" : "mint") : "neutral";
    var sleepDetail = sleeping && (overview.sleepUntil
      ? ["睡眠结束 ", time(overview.sleepUntil)]
      : ["等待唤醒"]);
    return h("section", { class: "overview", "aria-labelledby": "overview-heading", "aria-busy": String(state.loading) }, [
      h("div", { class: "overview-state" }, [
        h("h2", { id: "overview-heading" }, ["当前状态"]),
        h("p", { class: "state-value" }, [h("span", { class: "state-dot " + tone, "aria-hidden": "true" }), status]),
        sleepDetail && h("p", { class: "state-detail" }, sleepDetail)
      ]),
      h("dl", { class: "metrics" }, [
        h("div", { class: "metric next-wake" }, [
          h("dt", {}, ["下次唤醒"]),
          h("dd", { class: "next-value" }, [next ? time(next.dueAt) : (overview ? "暂无安排" : "—")]),
          next && h("dd", { class: "next-peer" }, [next.peerName || next.umo])
        ]),
        h("div", { class: "metric" }, [
          h("dt", {}, ["待唤醒"]),
          h("dd", { class: "metric-value" }, [overview ? overview.pendingCount : "—"])
        ]),
        h("div", { class: "metric" }, [
          h("dt", {}, ["已拉黑"]),
          h("dd", { class: "metric-value" }, [overview ? overview.blockedCount : "—"])
        ])
      ])
    ]);
  }

  function panelHeading(id, title, kind, count, hint) {
    return h("header", { class: "panel-heading" }, [
      h("div", { class: "panel-title" }, [
        h("span", { class: "panel-icon " + kind, "aria-hidden": "true" }, [icon(kind)]),
        h("h2", { id: id, tabindex: "-1", "data-focus": id }, [title])
      ]),
      count !== null && h("span", { class: "count " + kind }, [count, " 条"]),
      hint && h("p", { class: "hint" }, [hint])
    ]);
  }

  function emptyState(kind, text) {
    return h("div", { class: "empty-state", role: "status" }, [
      h("span", { class: "empty-icon", "aria-hidden": "true" }, [icon(kind)]),
      h("p", {}, [text])
    ]);
  }

  function field(label, content, className) {
    return h("div", { class: className }, [h("dt", {}, [label]), h("dd", {}, [content])]);
  }

  function recordSummary(dateLabel, date, name, badge) {
    return h("div", { class: "record-top" }, [
      h("p", { class: "record-date" }, [h("span", { class: "visually-hidden" }, [dateLabel, " "]), time(date)]),
      h("h3", {}, [name]),
      badge
    ]);
  }

  function recordControl(operation, fallback) {
    var key = JSON.stringify([operation.kind, operation.id, operation.platformId, operation.senderId]);
    var cancel = operation.kind === "cancel";
    var label = cancel ? "取消" : "解封";
    var confirming = state.confirm === key;
    if (!confirming) {
      return h("button", {
        type: "button", class: "btn btn-small", "data-focus": key, "data-focus-fallback": fallback,
        "aria-label": cancel ? "取消唤醒 " + operation.id : "解封 " + operation.label,
        "aria-disabled": state.mutating ? "true" : null,
        onclick: function () {
          if (!state.mutating) {
            state.confirm = key;
            render(key + ":back");
          }
        }
      }, [label]);
    }
    function dismiss() {
      if (!state.mutating) {
        state.confirm = null;
        render(key);
      }
    }
    return h("div", {
      class: "confirm", role: "group", "aria-labelledby": "confirmation-label",
      onkeydown: function (event) { if (event.key === "Escape") { dismiss(); } }
    }, [
      h("span", { id: "confirmation-label" }, [cancel ? "确认取消唤醒？" : "确认解封？解封后消息会照常处理。"]),
      h("div", { class: "confirm-buttons" }, [
        h("button", {
          type: "button", class: "btn btn-small", "data-focus": key + ":back", "data-focus-fallback": fallback,
          "aria-disabled": state.mutating ? "true" : null, onclick: dismiss
        }, ["返回"]),
        h("button", {
          type: "button", class: "btn btn-small btn-danger", "data-focus": key + ":confirm", "data-focus-fallback": fallback,
          "aria-disabled": busy() ? "true" : null,
          onclick: function () { confirmOperation(operation); }
        }, [state.mutating ? "处理中…" : "确定"])
      ])
    ]);
  }

  function recordList(items, kind, renderItem, emptyText) {
    if (!state.overview) {
      return emptyState(kind, state.loading ? "加载中…" : "暂时无法读取数据。");
    }
    return items.length
      ? h("ul", { class: "record-list", role: "list" }, items.map(renderItem))
      : emptyState(kind, emptyText);
  }

  function renderPending() {
    var overview = state.overview;
    var id = "pending-heading";
    var items = (overview && overview.pending) || [];
    return h("section", { class: "panel", "aria-labelledby": id, "aria-busy": String(state.loading) }, [
      panelHeading(id, "待唤醒", "schedule", overview ? overview.pendingCount : null),
      recordList(items, "schedule", function (item) {
        var name = item.peerName || item.umo || "—";
        var isWindow = item.kind === "window";
        return h("li", { class: "record" }, [
          recordSummary("到点时间", item.dueAt, name,
            h("span", { class: "badge " + (isWindow ? "amber" : "mint") }, [isWindow ? "区间" : "定时"])),
          h("dl", { class: "record-fields" }, [
            field("完成次数", item.repeatDone + " / " + item.repeatTotal),
            field("平台", item.platformId || "—"),
            field("编号", String(item.id)),
            isWindow && field("区间结束", item.windowEnd ? time(item.windowEnd) : "不定时"),
            item.note && field("备注", item.note, "record-detail")
          ]),
          recordControl({ kind: "cancel", id: item.id, label: name }, id)
        ]);
      }, "没有待唤醒任务。")
    ]);
  }

  function renderBlocks() {
    var overview = state.overview;
    var id = "blocked-heading";
    var items = (overview && overview.blocked) || [];
    return h("section", { class: "panel", "aria-labelledby": id, "aria-busy": String(state.loading) }, [
      panelHeading(id, "拉黑名单", "blocked", overview ? overview.blockedCount : null),
      recordList(items, "blocked", function (block) {
        var name = block.peerName || block.senderId || "—";
        return h("li", { class: "record" }, [
          recordSummary("拉黑时间", block.createdAt, name),
          h("dl", { class: "record-fields" }, [
            field("QQ", block.senderId || "—"),
            field("平台", block.platformId || "—"),
            block.reason && field("原因", block.reason, "record-detail")
          ]),
          recordControl({ kind: "unblock", platformId: block.platformId, senderId: block.senderId, label: name }, id)
        ]);
      }, "黑名单是空的。")
    ]);
  }

  function dateFilter(key, label) {
    return h("label", {}, [
      label,
      h("input", {
        type: "text", name: key, value: state.filters[key], placeholder: "YYYY-MM-DD", "data-focus": key,
        oninput: function (event) { state.filters[key] = event.target.value; }
      })
    ]);
  }

  function selectFilter(key, label, values) {
    return h("label", {}, [
      label,
      h("select", {
        name: key, "data-focus": key,
        onchange: function (event) { state.filters[key] = event.target.value; }
      }, values.map(function (value) {
        return h("option", { value: value[0], selected: state.filters[key] === value[0] }, [value[1]]);
      }))
    ]);
  }

  function renderFilters() {
    var actionOptions = Object.keys(state.labels).map(function (key) { return [key, state.labels[key]]; });
    return h("form", { class: "filters", "aria-label": "筛选行动记录", onsubmit: applyFilters }, [
      dateFilter("start", "起始时间"),
      dateFilter("end", "结束时间"),
      selectFilter("action", "动作", [["", "全部动作"]].concat(actionOptions)),
      selectFilter("limit", "条数", [["20", "20"], ["50", "50"]]),
      h("button", {
        type: "submit", class: "btn btn-primary", "data-focus": "filter", "aria-disabled": busy() ? "true" : null
      }, [icon("filter"), state.filtering ? "筛选中…" : "筛选"])
    ]);
  }

  function actionBadge(item) {
    var tone = "neutral";
    if (["wake", "woken", "send", "unblock"].includes(item.action)) {
      tone = "mint";
    } else if (["sleep", "block", "wake_cancel", "wake_unanswered"].includes(item.action)) {
      tone = "amber";
    }
    return h("span", { class: "badge " + tone }, [item.label]);
  }

  function actionTable(items) {
    var headers = ["时间", "动作", "平台", "操作人", "对方", "目标", "原因", "会话"];
    return h("table", { class: "action-table", role: "table", "aria-labelledby": "actions-heading" }, [
      h("thead", { role: "rowgroup" }, [h("tr", { role: "row" }, headers.map(function (label) {
        return h("th", { role: "columnheader", scope: "col" }, [label]);
      }))]),
      h("tbody", { role: "rowgroup" }, items.map(function (item) {
        var values = [time(item.time), actionBadge(item), item.platformId, item.actorName, item.peerId, item.target, item.reason, item.umo];
        return h("tr", { role: "row" }, values.map(function (value, index) {
          var empty = value == null || value === "";
          return h("td", { class: empty ? "cell-empty" : null, role: "cell" }, [
            h("span", { class: "cell-label", "aria-hidden": "true" }, [headers[index]]),
            h("span", { class: "cell-value" }, [empty ? "—" : value])
          ]);
        }));
      }))
    ]);
  }

  function renderActions() {
    var count = state.actions ? state.actions.length : null;
    var loading = state.loading || state.filtering;
    var emptyText = state.actions ? "没有符合条件的记录。" : (loading ? "加载中…" : "暂时无法读取记录。");
    var hint = "记录操作人、对方 QQ 号及行动结果。";
    if (state.actionKeepDays > 0) {
      hint += "仅显示近 " + state.actionKeepDays + " 天。";
    }
    return h("section", { class: "panel actions-panel", "aria-labelledby": "actions-heading" }, [
      panelHeading("actions-heading", "行动记录", "history", count, hint),
      renderFilters(),
      state.actionError && h("div", { class: "notice", role: "alert" }, [state.actionError]),
      h("div", { class: "action-results", "aria-busy": String(loading) }, [count
        ? actionTable(state.actions)
        : emptyState("history", emptyText)])
    ]);
  }

  if (!bridge || typeof bridge.apiGet !== "function") {
    var root = document.getElementById("app");
    root.replaceChildren(h("div", { class: "boot", role: "status" }, ["请在 AstrBot 管理面板的「插件页面」里打开这个页面。"]));
    root.removeAttribute("aria-busy");
  } else {
    reload();
  }
})();
