/* 鲸醒管理页：睡眠状态、黑名单/解封、待唤醒/取消、行动记录筛选。
 *
 * 页面由 AstrBot WebUI 的「插件页面」放在沙箱 iframe 里加载：接口经桥接对象
 * （window.AstrBotPluginView，旧名 AstrBotPluginPage）调用，深浅主题由桥接
 * 写在 <html data-theme> 上。全部用原生 DOM 构建，用户内容只当文字放进页面。
 */
(function () {
  "use strict";

  var bridge = window.AstrBotPluginView || window.AstrBotPluginPage || null;

  var state = {
    loading: false,
    error: "",
    overview: null,
    actions: [],
    labels: {},
    filters: { start: "", end: "", action: "", limit: "20" },
    confirm: null
  };

  // ------------------------------------------------------------ DOM

  function h(tag, attrs, children) {
    var element = document.createElement(tag);
    var key;
    var value;
    attrs = attrs || {};
    for (key in attrs) {
      if (!Object.prototype.hasOwnProperty.call(attrs, key)) {
        continue;
      }
      value = attrs[key];
      if (value === null || value === undefined || value === false) {
        continue;
      }
      if (key === "class") {
        element.className = String(value);
      } else if (key === "text") {
        element.textContent = String(value);
      } else if (key === "onclick") {
        element.addEventListener("click", value);
      } else if (key === "oninput") {
        element.addEventListener("input", value);
      } else if (key === "onchange") {
        element.addEventListener("change", value);
      } else {
        element.setAttribute(key, String(value));
      }
    }
    (children || []).forEach(function (child) {
      if (child === null || child === undefined || child === false) {
        return;
      }
      element.append(child.nodeType ? child : document.createTextNode(String(child)));
    });
    return element;
  }

  function replace(node, child) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
    node.append(child);
  }

  function td(text, className) {
    return h("td", { class: className || "" }, [text]);
  }

  function table(headers, rows, emptyText) {
    var bodyRows = rows.length
      ? rows
      : [h("tr", {}, [h("td", { class: "empty", colspan: String(headers.length) }, [emptyText])])];
    return h("div", { class: "table-wrap" }, [
      h("table", {}, [
        h("thead", {}, [h("tr", {}, headers.map(function (item) {
          return h("th", {}, [item]);
        }))]),
        h("tbody", {}, bodyRows)
      ])
    ]);
  }

  // ------------------------------------------------------------ 接口

  function cleanParams(params) {
    var out = {};
    Object.keys(params || {}).forEach(function (key) {
      var value = params[key];
      if (value !== undefined && value !== null) {
        out[key] = String(value);
      }
    });
    return out;
  }

  function apiGet(endpoint, params) {
    return bridge.apiGet(endpoint, cleanParams(params));
  }

  function apiPost(endpoint, body) {
    return bridge.apiPost(endpoint, body || {});
  }

  function errorText(err) {
    return err && err.message ? String(err.message) : String(err || "请求失败");
  }

  function toast(message, kind) {
    var box = document.getElementById("toasts");
    if (!box) {
      return;
    }
    var item = h("div", { class: "toast " + (kind || "ok") }, [message]);
    box.append(item);
    window.setTimeout(function () {
      if (item.parentNode) {
        item.parentNode.removeChild(item);
      }
    }, 3200);
  }

  // ------------------------------------------------------------ 加载

  async function loadOverview() {
    var data = await apiGet("overview");
    state.overview = data || {};
    if (data && data.actionLabels) {
      state.labels = data.actionLabels;
    }
  }

  async function loadActions() {
    var data = await apiGet("actions", state.filters);
    state.actions = (data && data.records) || [];
    if (data && data.labels) {
      state.labels = data.labels;
    }
  }

  async function reload() {
    state.loading = true;
    state.error = "";
    render();
    try {
      await Promise.all([loadOverview(), loadActions()]);
    } catch (err) {
      state.error = errorText(err);
    }
    state.loading = false;
    render();
  }

  // ------------------------------------------------------------ 操作

  function requestUnblock(block) {
    state.confirm = {
      kind: "unblock",
      platformId: block.platformId,
      senderId: block.senderId,
      label: block.peerName || block.senderId
    };
    render();
  }

  async function doUnblock() {
    var target = state.confirm;
    if (!target) {
      return;
    }
    state.confirm = null;
    try {
      await apiPost("unblock", {
        platformId: target.platformId,
        senderId: target.senderId
      });
      toast("已解除 " + target.label + " 的拉黑");
      await reload();
    } catch (err) {
      toast(errorText(err), "error");
      render();
    }
  }

  function requestCancel(pending) {
    state.confirm = {
      kind: "cancel",
      id: pending.id,
      label: pending.peerName || pending.umo
    };
    render();
  }

  async function doCancel() {
    var target = state.confirm;
    if (!target) {
      return;
    }
    state.confirm = null;
    try {
      await apiPost("wake/cancel", { id: target.id });
      toast("已取消编号 " + target.id + " 的唤醒");
      await reload();
    } catch (err) {
      toast(errorText(err), "error");
      render();
    }
  }

  function cancelConfirm() {
    state.confirm = null;
    render();
  }

  // ------------------------------------------------------------ 渲染

  function render() {
    var root = document.getElementById("app");
    if (!root) {
      return;
    }
    var children = [renderHeader()];
    if (state.error) {
      children.push(h("div", { class: "notice error" }, [state.error]));
    }
    children.push(renderStatus());
    children.push(renderBlocks());
    children.push(renderPending());
    children.push(renderActions());
    replace(root, h("div", { class: "shell" }, children));
    root.removeAttribute("aria-busy");
  }

  function renderHeader() {
    return h("header", { class: "topbar" }, [
      h("div", { class: "brand" }, [
        h("h1", { class: "brand-title" }, ["鲸醒管理"]),
        h("p", { class: "brand-sub" }, ["私聊门卫、睡眠、唤醒与主动消息"])
      ]),
      h("button", {
        type: "button",
        class: "btn",
        disabled: state.loading,
        onclick: function () { reload(); }
      }, [state.loading ? "刷新中…" : "刷新"])
    ]);
  }

  function renderStatus() {
    var overview = state.overview || {};
    var sleeping = Boolean(overview.sleeping);
    var status = sleeping ? "睡着" : "醒着";
    if (sleeping && overview.sleepUntil) {
      status += "（睡到 " + overview.sleepUntil + "）";
    } else if (sleeping) {
      status += "（等叫醒）";
    }
    return h("section", { class: "card" }, [
      h("h2", {}, ["当前状态"]),
      h("p", { class: "status-line" }, [
        h("span", { class: "dot " + (sleeping ? "sleep" : "awake"), "aria-hidden": "true" }),
        status,
        " · 挂着 " + String(overview.pendingCount || 0) + " 个唤醒",
        " · 黑名单 " + String(overview.blockedCount || 0) + " 人"
      ])
    ]);
  }

  function confirmButtons(label) {
    return h("span", { class: "confirm" }, [
      label,
      h("button", {
        type: "button",
        class: "btn btn-danger btn-sm",
        onclick: function () {
          if (state.confirm && state.confirm.kind === "unblock") {
            doUnblock();
          } else {
            doCancel();
          }
        }
      }, ["确定"]),
      h("button", { type: "button", class: "btn btn-sm", onclick: cancelConfirm }, ["取消"])
    ]);
  }

  function renderBlocks() {
    var overview = state.overview || {};
    var blocks = overview.blocked || [];
    var rows = blocks.map(function (block) {
      var confirming =
        state.confirm &&
        state.confirm.kind === "unblock" &&
        state.confirm.platformId === block.platformId &&
        state.confirm.senderId === block.senderId;
      return h("tr", {}, [
        td(block.platformId),
        td(block.senderId),
        td(block.peerName || "—"),
        td(block.reason || "—"),
        td(block.createdAt),
        h("td", { class: "actions" }, [
          confirming
            ? confirmButtons("确认解封？")
            : h("button", {
                type: "button",
                class: "btn btn-sm",
                onclick: function () { requestUnblock(block); }
              }, ["解封"])
        ])
      ]);
    });
    return h("section", { class: "card" }, [
      h("h2", {}, ["拉黑名单"]),
      h("p", { class: "hint" }, ["解封是逃生口：聊天里没有对应指令，解除后对方的消息会照常处理。"]),
      table(["平台", "QQ", "称呼", "原因", "拉黑时间", "操作"], rows, "黑名单是空的。")
    ]);
  }

  function renderPending() {
    var overview = state.overview || {};
    var pending = overview.pending || [];
    var rows = pending.map(function (item) {
      var confirming =
        state.confirm && state.confirm.kind === "cancel" && state.confirm.id === item.id;
      var repeat = String(item.repeatDone) + "/" + String(item.repeatTotal);
      var windowText = item.windowEnd ? "区间到 " + item.windowEnd : "不定时";
      return h("tr", {}, [
        td(String(item.id)),
        td(item.platformId),
        td(item.peerName || item.umo),
        td(item.kind === "window" ? windowText : "定时"),
        td(item.dueAt),
        td(repeat),
        td(item.note || "—"),
        h("td", { class: "actions" }, [
          confirming
            ? confirmButtons("确认取消？")
            : h("button", {
                type: "button",
                class: "btn btn-sm",
                onclick: function () { requestCancel(item); }
              }, ["取消"])
        ])
      ]);
    });
    return h("section", { class: "card" }, [
      h("h2", {}, ["待唤醒"]),
      table(
        ["编号", "平台", "对方/会话", "类型", "到点", "次数", "备注", "操作"],
        rows,
        "没有挂着的唤醒。"
      )
    ]);
  }

  function actionOptions() {
    var options = [h("option", { value: "" }, ["全部动作"])];
    Object.keys(state.labels).forEach(function (key) {
      options.push(
        h("option", { value: key, selected: state.filters.action === key }, [state.labels[key]])
      );
    });
    return options;
  }

  function renderFilters() {
    return h("div", { class: "filters" }, [
      h("label", {}, [
        "起始",
        h("input", {
          type: "text",
          value: state.filters.start,
          placeholder: "2026-11-27",
          oninput: function (event) { state.filters.start = event.target.value; }
        })
      ]),
      h("label", {}, [
        "结束",
        h("input", {
          type: "text",
          value: state.filters.end,
          placeholder: "2026-11-27",
          oninput: function (event) { state.filters.end = event.target.value; }
        })
      ]),
      h("label", {}, [
        "动作",
        h("select", {
          onchange: function (event) { state.filters.action = event.target.value; }
        }, actionOptions())
      ]),
      h("label", {}, [
        "条数",
        h("select", {
          onchange: function (event) { state.filters.limit = event.target.value; }
        }, [
          h("option", { value: "20", selected: state.filters.limit === "20" }, ["20"]),
          h("option", { value: "50", selected: state.filters.limit === "50" }, ["50"])
        ])
      ]),
      h("button", {
        type: "button",
        class: "btn",
        onclick: function () {
          state.error = "";
          loadActions()
            .then(render)
            .catch(function (err) {
              state.error = errorText(err);
              render();
            });
        }
      }, ["筛选"])
    ]);
  }

  function renderActions() {
    var rows = state.actions.map(function (item) {
      return h("tr", {}, [
        td(item.time),
        td(item.label),
        td(item.platformId),
        td(item.actorName || "—"),
        td(item.peerId || "—"),
        td(item.target || "—"),
        td(item.reason || "—"),
        td(item.umo || "—")
      ]);
    });
    return h("section", { class: "card" }, [
      h("h2", {}, ["行动记录"]),
      h("p", { class: "hint" }, ["记录操作人、对方 QQ 号及行动结果。"]),
      renderFilters(),
      table(["时间", "动作", "平台", "操作人", "对方", "目标", "原因", "会话"], rows, "没有符合条件的记录。")
    ]);
  }

  // ------------------------------------------------------------ 启动

  function boot() {
    var root = document.getElementById("app");
    if (!bridge || typeof bridge.apiGet !== "function") {
      replace(
        root,
        h("div", { class: "boot" }, [
          "请在 AstrBot 管理面板的「插件页面」里打开这个页面。"
        ])
      );
      root.removeAttribute("aria-busy");
      return;
    }
    reload();
  }

  boot();
})();
