import { importShared } from './__federation_fn_import-JrT3xvdd.js';
import { l as logoUrl, _ as _export_sfc } from './_plugin-vue_export-helper-Bn-dbJMk.js';

const {defineComponent:_defineComponent} = await importShared('vue');

const {unref:_unref,createElementVNode:_createElementVNode,createTextVNode:_createTextVNode,resolveComponent:_resolveComponent,withCtx:_withCtx,createVNode:_createVNode,toDisplayString:_toDisplayString,openBlock:_openBlock,createBlock:_createBlock,createCommentVNode:_createCommentVNode,renderList:_renderList,Fragment:_Fragment,createElementBlock:_createElementBlock,normalizeClass:_normalizeClass} = await importShared('vue');

const _hoisted_1 = { class: "cd2p-shell" };
const _hoisted_2 = { class: "cd2p-header" };
const _hoisted_3 = { class: "cd2p-brand" };
const _hoisted_4 = ["src"];
const _hoisted_5 = { class: "cd2p-actions" };
const _hoisted_6 = { class: "cd2p-main" };
const _hoisted_7 = { class: "cd2p-stats" };
const _hoisted_8 = { class: "cd2p-stat" };
const _hoisted_9 = { class: "cd2p-stat-value" };
const _hoisted_10 = { class: "cd2p-stat-sub" };
const _hoisted_11 = { class: "cd2p-stat" };
const _hoisted_12 = { class: "cd2p-stat-value" };
const _hoisted_13 = { class: "cd2p-stat-sub" };
const _hoisted_14 = { class: "cd2p-stat" };
const _hoisted_15 = { class: "cd2p-stat-value" };
const _hoisted_16 = { class: "cd2p-stat-sub" };
const _hoisted_17 = { class: "cd2p-stat" };
const _hoisted_18 = { class: "cd2p-stat-value" };
const _hoisted_19 = { class: "cd2p-stat-sub" };
const _hoisted_20 = {
  key: 2,
  class: "cd2p-card"
};
const _hoisted_21 = { class: "cd2p-card-head" };
const _hoisted_22 = { class: "cd2p-card-title" };
const _hoisted_23 = { class: "d-flex ga-2" };
const _hoisted_24 = ["title"];
const _hoisted_25 = { class: "cd2p-file-name" };
const _hoisted_26 = {
  key: 0,
  class: "cd2p-file-dir"
};
const _hoisted_27 = { class: "cd2p-cell-detail" };
const _hoisted_28 = { class: "text-no-wrap" };
const _hoisted_29 = { class: "text-no-wrap" };
const _hoisted_30 = { class: "cd2p-card" };
const _hoisted_31 = { class: "cd2p-card-head" };
const _hoisted_32 = {
  class: "cd2p-tab-bar",
  role: "tablist",
  "aria-label": "日志视图切换"
};
const _hoisted_33 = ["aria-selected"];
const _hoisted_34 = { class: "cd2p-tab-count" };
const _hoisted_35 = ["aria-selected"];
const _hoisted_36 = { class: "cd2p-tab-count" };
const _hoisted_37 = { class: "cd2p-card-sub" };
const _hoisted_38 = { class: "cd2p-cell-time" };
const _hoisted_39 = {
  key: 0,
  class: "cd2p-time-sub"
};
const _hoisted_40 = ["title"];
const _hoisted_41 = { class: "cd2p-file-name" };
const _hoisted_42 = {
  key: 0,
  class: "cd2p-file-dir"
};
const _hoisted_43 = { class: "cd2p-cell-status" };
const _hoisted_44 = ["title"];
const _hoisted_45 = {
  key: 1,
  class: "cd2p-empty"
};
const _hoisted_46 = { class: "cd2p-cell-time" };
const _hoisted_47 = { class: "text-no-wrap" };
const _hoisted_48 = { class: "text-no-wrap" };
const _hoisted_49 = ["title"];
const _hoisted_50 = { class: "cd2p-file-name" };
const _hoisted_51 = {
  key: 0,
  class: "cd2p-file-dir"
};
const _hoisted_52 = { class: "cd2p-cell-status" };
const _hoisted_53 = ["title"];
const _hoisted_54 = {
  key: 1,
  class: "cd2p-empty"
};
const {computed,onMounted,ref} = await importShared('vue');
const _sfc_main = /* @__PURE__ */ _defineComponent({
  __name: "Page",
  props: {
    api: {},
    show_switch: { type: Boolean }
  },
  emits: ["switch", "close", "layout"],
  setup(__props, { emit: __emit }) {
    const props = __props;
    const emit = __emit;
    emit("layout", { maxWidth: "68rem" });
    const loading = ref(false);
    const actionBusy = ref(false);
    const activeLogTab = ref("upload");
    const feedback = ref(null);
    const detail = ref(null);
    const summary = computed(() => detail.value?.summary ?? null);
    const delayedJobs = computed(() => detail.value?.delayed_jobs ?? []);
    const uploadHistory = computed(() => detail.value?.upload_history ?? []);
    const cmsHistory = computed(() => detail.value?.cms_history ?? []);
    const statusColor = (status, ok) => {
      if (status === "秒传成功") return "success";
      if (status === "流量上传") return "info";
      if (status === "已跳过" || status === "CD2跳过") return "secondary";
      if (status === "上传失败" || status === "投递失败" || !ok) return "error";
      return "primary";
    };
    const splitPath = (raw) => {
      const s = String(raw || "").replace(/\\/g, "/").trim();
      if (!s) return { name: "-", dir: "" };
      const idx = s.lastIndexOf("/");
      if (idx === -1) return { name: s, dir: "" };
      return { name: s.slice(idx + 1) || s, dir: s.slice(0, idx) };
    };
    const formatDetail = (raw) => {
      const s = String(raw || "").trim();
      if (!s) return "-";
      if (s.includes("_InactiveRpcError")) {
        const codeMatch = s.match(/status\s*=\s*StatusCode\.([A-Z_]+)/);
        const detailMatch = s.match(/details\s*=\s*"([^"]+)"/);
        if (codeMatch?.[1] === "NOT_FOUND") {
          return "CD2 未找到源文件（NOT_FOUND），可能缓存未刷新或文件已被替换/删除";
        }
        if (codeMatch && detailMatch) {
          return `CD2 RPC 错误（${codeMatch[1]}）：${detailMatch[1]}`;
        }
        if (codeMatch) {
          return `CD2 RPC 错误（${codeMatch[1]}）`;
        }
      }
      return s;
    };
    const fetchDetail = async () => {
      if (!props.api) return;
      loading.value = true;
      try {
        const res = await props.api.get("plugin/CD2UploadNotify/detail");
        if (res?.success && res.data) {
          detail.value = res.data;
        } else if (res?.message) {
          feedback.value = { type: "error", text: res.message };
        }
      } catch {
        feedback.value = { type: "error", text: "读取详情数据失败，请稍后重试" };
      } finally {
        loading.value = false;
      }
    };
    const runDelayedAction = async (endpoint, jobId = "") => {
      if (!props.api?.post) return;
      actionBusy.value = true;
      feedback.value = null;
      try {
        const res = await props.api.post(`plugin/CD2UploadNotify/${endpoint}`, {
          job_id: jobId
        });
        feedback.value = {
          type: res?.success ? "success" : "error",
          text: res?.message || (res?.success ? "操作成功" : "操作失败")
        };
        await fetchDetail();
      } catch {
        feedback.value = { type: "error", text: "请求失败，请检查插件运行状态" };
      } finally {
        actionBusy.value = false;
      }
    };
    onMounted(() => {
      fetchDetail();
    });
    return (_ctx, _cache) => {
      const _component_v_btn = _resolveComponent("v-btn");
      const _component_v_alert = _resolveComponent("v-alert");
      const _component_v_table = _resolveComponent("v-table");
      const _component_v_chip = _resolveComponent("v-chip");
      return _openBlock(), _createElementBlock("div", _hoisted_1, [
        _createElementVNode("header", _hoisted_2, [
          _createElementVNode("div", _hoisted_3, [
            _createElementVNode("img", {
              src: _unref(logoUrl),
              alt: "洗版上传云盘",
              class: "cd2p-logo"
            }, null, 8, _hoisted_4),
            _cache[7] || (_cache[7] = _createElementVNode("div", null, [
              _createElementVNode("div", { class: "cd2p-breadcrumb" }, "MoviePilot › 插件 › 运行详情"),
              _createElementVNode("div", { class: "cd2p-title-row" }, [
                _createElementVNode("span", { class: "cd2p-title" }, "洗版上传云盘"),
                _createElementVNode("span", { class: "cd2p-badge" }, "v1.6.5")
              ])
            ], -1))
          ]),
          _createElementVNode("div", _hoisted_5, [
            _createVNode(_component_v_btn, {
              variant: "tonal",
              color: "primary",
              size: "small",
              "prepend-icon": "mdi-refresh",
              loading: loading.value,
              onClick: fetchDetail
            }, {
              default: _withCtx(() => [..._cache[8] || (_cache[8] = [
                _createTextVNode(" 刷新 ", -1)
              ])]),
              _: 1
            }, 8, ["loading"]),
            _createVNode(_component_v_btn, {
              variant: "tonal",
              size: "small",
              "prepend-icon": "mdi-cog-outline",
              onClick: _cache[0] || (_cache[0] = ($event) => emit("switch"))
            }, {
              default: _withCtx(() => [..._cache[9] || (_cache[9] = [
                _createTextVNode(" 插件配置 ", -1)
              ])]),
              _: 1
            }),
            _createVNode(_component_v_btn, {
              variant: "outlined",
              size: "small",
              "prepend-icon": "mdi-close",
              onClick: _cache[1] || (_cache[1] = ($event) => emit("close"))
            }, {
              default: _withCtx(() => [..._cache[10] || (_cache[10] = [
                _createTextVNode(" 关闭 ", -1)
              ])]),
              _: 1
            })
          ])
        ]),
        _createElementVNode("main", _hoisted_6, [
          feedback.value ? (_openBlock(), _createBlock(_component_v_alert, {
            key: 0,
            type: feedback.value.type,
            variant: "tonal",
            density: "compact",
            closable: "",
            class: "mb-4",
            "onClick:close": _cache[2] || (_cache[2] = ($event) => feedback.value = null)
          }, {
            default: _withCtx(() => [
              _createTextVNode(_toDisplayString(feedback.value.text), 1)
            ]),
            _: 1
          }, 8, ["type"])) : _createCommentVNode("", true),
          _createElementVNode("div", _hoisted_7, [
            _createElementVNode("div", _hoisted_8, [
              _cache[11] || (_cache[11] = _createElementVNode("div", { class: "cd2p-stat-label" }, "监控模式", -1)),
              _createElementVNode("div", _hoisted_9, _toDisplayString(summary.value?.mode || "读取中…"), 1),
              _createElementVNode("div", _hoisted_10, _toDisplayString(summary.value?.auth_mode || "-"), 1)
            ]),
            _createElementVNode("div", _hoisted_11, [
              _cache[12] || (_cache[12] = _createElementVNode("div", { class: "cd2p-stat-label" }, "活跃上传任务", -1)),
              _createElementVNode("div", _hoisted_12, _toDisplayString(summary.value?.active_count ?? 0), 1),
              _createElementVNode("div", _hoisted_13, "待通知文件 " + _toDisplayString(summary.value?.pending_count ?? 0) + " 个", 1)
            ]),
            _createElementVNode("div", _hoisted_14, [
              _cache[13] || (_cache[13] = _createElementVNode("div", { class: "cd2p-stat-label" }, "延迟待投递", -1)),
              _createElementVNode("div", _hoisted_15, _toDisplayString(summary.value?.delayed_count ?? 0), 1),
              _createElementVNode("div", _hoisted_16, "即时队列 " + _toDisplayString(summary.value?.queue_size ?? 0) + " 个", 1)
            ]),
            _createElementVNode("div", _hoisted_17, [
              _cache[14] || (_cache[14] = _createElementVNode("div", { class: "cd2p-stat-label" }, "防抖与洗版", -1)),
              _createElementVNode("div", _hoisted_18, _toDisplayString(summary.value?.debounce_seconds ?? 10) + "s / " + _toDisplayString(summary.value?.multi_debounce_seconds ?? 120) + "s ", 1),
              _createElementVNode("div", _hoisted_19, " Emby 洗版去重：" + _toDisplayString(summary.value?.emby_check_enabled ? "已开启" : "未开启"), 1)
            ])
          ]),
          detail.value?.last_check?.message ? (_openBlock(), _createBlock(_component_v_alert, {
            key: 1,
            type: detail.value.last_check.ok ? "success" : "warning",
            variant: "tonal",
            density: "compact",
            class: "mb-4"
          }, {
            default: _withCtx(() => [
              _createTextVNode(" 上次自检（" + _toDisplayString(detail.value.last_check.checked_at || "-") + "）：" + _toDisplayString(detail.value.last_check.message), 1)
            ]),
            _: 1
          }, 8, ["type"])) : _createCommentVNode("", true),
          delayedJobs.value.length > 0 ? (_openBlock(), _createElementBlock("section", _hoisted_20, [
            _createElementVNode("div", _hoisted_21, [
              _createElementVNode("div", null, [
                _createElementVNode("div", _hoisted_22, "延迟待投递队列（" + _toDisplayString(delayedJobs.value.length) + "）", 1),
                _cache[15] || (_cache[15] = _createElementVNode("div", { class: "cd2p-card-sub" }, "到期自动重跑 Emby 洗版去重，再提交至 CloudDrive2", -1))
              ]),
              _createElementVNode("div", _hoisted_23, [
                _createVNode(_component_v_btn, {
                  size: "x-small",
                  color: "primary",
                  variant: "tonal",
                  disabled: actionBusy.value,
                  onClick: _cache[3] || (_cache[3] = ($event) => runDelayedAction("flush_delayed"))
                }, {
                  default: _withCtx(() => [..._cache[16] || (_cache[16] = [
                    _createTextVNode(" 全部立即投递 ", -1)
                  ])]),
                  _: 1
                }, 8, ["disabled"]),
                _createVNode(_component_v_btn, {
                  size: "x-small",
                  color: "error",
                  variant: "text",
                  disabled: actionBusy.value,
                  onClick: _cache[4] || (_cache[4] = ($event) => runDelayedAction("cancel_delayed"))
                }, {
                  default: _withCtx(() => [..._cache[17] || (_cache[17] = [
                    _createTextVNode(" 全部取消 ", -1)
                  ])]),
                  _: 1
                }, 8, ["disabled"])
              ])
            ]),
            _createVNode(_component_v_table, {
              density: "compact",
              hover: "",
              class: "cd2p-table"
            }, {
              default: _withCtx(() => [
                _cache[20] || (_cache[20] = _createElementVNode("colgroup", null, [
                  _createElementVNode("col", { style: { "width": "42%" } }),
                  _createElementVNode("col", { style: { "width": "22%" } }),
                  _createElementVNode("col", { style: { "width": "20%" } }),
                  _createElementVNode("col", { style: { "width": "16%" } })
                ], -1)),
                _cache[21] || (_cache[21] = _createElementVNode("thead", null, [
                  _createElementVNode("tr", null, [
                    _createElementVNode("th", null, "CD2 源文件"),
                    _createElementVNode("th", null, "延迟原因"),
                    _createElementVNode("th", { class: "text-no-wrap" }, "预计投递时间"),
                    _createElementVNode("th", { class: "text-no-wrap" }, "操作")
                  ])
                ], -1)),
                _createElementVNode("tbody", null, [
                  (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(delayedJobs.value, (item) => {
                    return _openBlock(), _createElementBlock("tr", {
                      key: item.job_id
                    }, [
                      _createElementVNode("td", {
                        class: "cd2p-cell-path",
                        title: item.source
                      }, [
                        _createElementVNode("div", _hoisted_25, _toDisplayString(splitPath(item.source).name), 1),
                        splitPath(item.source).dir ? (_openBlock(), _createElementBlock("div", _hoisted_26, _toDisplayString(splitPath(item.source).dir), 1)) : _createCommentVNode("", true)
                      ], 8, _hoisted_24),
                      _createElementVNode("td", _hoisted_27, _toDisplayString(item.delay_reason), 1),
                      _createElementVNode("td", _hoisted_28, _toDisplayString(item.due_at) + "（剩 " + _toDisplayString(item.remaining_minutes) + " 分）", 1),
                      _createElementVNode("td", _hoisted_29, [
                        _createVNode(_component_v_btn, {
                          size: "x-small",
                          color: "primary",
                          variant: "tonal",
                          class: "mr-1",
                          disabled: actionBusy.value,
                          onClick: ($event) => runDelayedAction("flush_delayed", item.job_id)
                        }, {
                          default: _withCtx(() => [..._cache[18] || (_cache[18] = [
                            _createTextVNode(" 立即投递 ", -1)
                          ])]),
                          _: 1
                        }, 8, ["disabled", "onClick"]),
                        _createVNode(_component_v_btn, {
                          size: "x-small",
                          color: "error",
                          variant: "text",
                          disabled: actionBusy.value,
                          onClick: ($event) => runDelayedAction("cancel_delayed", item.job_id)
                        }, {
                          default: _withCtx(() => [..._cache[19] || (_cache[19] = [
                            _createTextVNode(" 取消 ", -1)
                          ])]),
                          _: 1
                        }, 8, ["disabled", "onClick"])
                      ])
                    ]);
                  }), 128))
                ])
              ]),
              _: 1
            })
          ])) : _createCommentVNode("", true),
          _createElementVNode("section", _hoisted_30, [
            _createElementVNode("div", _hoisted_31, [
              _createElementVNode("div", _hoisted_32, [
                _createElementVNode("button", {
                  type: "button",
                  role: "tab",
                  "aria-selected": activeLogTab.value === "upload",
                  class: _normalizeClass(["cd2p-tab-btn", { "is-active": activeLogTab.value === "upload" }]),
                  onClick: _cache[5] || (_cache[5] = ($event) => activeLogTab.value = "upload")
                }, [
                  _cache[22] || (_cache[22] = _createElementVNode("span", null, "MP 自动投递与上传结果", -1)),
                  _createElementVNode("span", _hoisted_34, _toDisplayString(uploadHistory.value.length), 1)
                ], 10, _hoisted_33),
                _createElementVNode("button", {
                  type: "button",
                  role: "tab",
                  "aria-selected": activeLogTab.value === "cms",
                  class: _normalizeClass(["cd2p-tab-btn", { "is-active": activeLogTab.value === "cms" }]),
                  onClick: _cache[6] || (_cache[6] = ($event) => activeLogTab.value = "cms")
                }, [
                  _cache[23] || (_cache[23] = _createElementVNode("span", null, "CMS 通知日志", -1)),
                  _createElementVNode("span", _hoisted_36, _toDisplayString(cmsHistory.value.length), 1)
                ], 10, _hoisted_35)
              ]),
              _createElementVNode("div", _hoisted_37, _toDisplayString(activeLogTab.value === "upload" ? "自动回填秒传成功 / 流量上传 / 已跳过 / 上传失败" : "上传静默防抖完成后自动通知 CMS 执行整理与增量同步"), 1)
            ]),
            activeLogTab.value === "upload" ? (_openBlock(), _createElementBlock(_Fragment, { key: 0 }, [
              uploadHistory.value.length > 0 ? (_openBlock(), _createBlock(_component_v_table, {
                key: 0,
                density: "compact",
                hover: "",
                class: "cd2p-table"
              }, {
                default: _withCtx(() => [
                  _cache[24] || (_cache[24] = _createElementVNode("colgroup", null, [
                    _createElementVNode("col", { style: { "width": "148px" } }),
                    _createElementVNode("col", { style: { "width": "39%" } }),
                    _createElementVNode("col", { style: { "width": "88px" } }),
                    _createElementVNode("col")
                  ], -1)),
                  _cache[25] || (_cache[25] = _createElementVNode("thead", null, [
                    _createElementVNode("tr", null, [
                      _createElementVNode("th", { class: "text-no-wrap" }, "时间（投递 / 完成）"),
                      _createElementVNode("th", null, "CD2 源文件"),
                      _createElementVNode("th", { class: "text-no-wrap" }, "结果"),
                      _createElementVNode("th", null, "详情")
                    ])
                  ], -1)),
                  _createElementVNode("tbody", null, [
                    (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(uploadHistory.value, (item, idx) => {
                      return _openBlock(), _createElementBlock("tr", { key: idx }, [
                        _createElementVNode("td", _hoisted_38, [
                          _createElementVNode("div", null, _toDisplayString(item.time), 1),
                          item.finished_at ? (_openBlock(), _createElementBlock("div", _hoisted_39, " 完成 " + _toDisplayString(item.finished_at), 1)) : _createCommentVNode("", true)
                        ]),
                        _createElementVNode("td", {
                          class: "cd2p-cell-path",
                          title: item.source
                        }, [
                          _createElementVNode("div", _hoisted_41, _toDisplayString(splitPath(item.source).name), 1),
                          splitPath(item.source).dir ? (_openBlock(), _createElementBlock("div", _hoisted_42, _toDisplayString(splitPath(item.source).dir), 1)) : _createCommentVNode("", true)
                        ], 8, _hoisted_40),
                        _createElementVNode("td", _hoisted_43, [
                          _createVNode(_component_v_chip, {
                            size: "x-small",
                            variant: "tonal",
                            color: statusColor(item.status, item.success)
                          }, {
                            default: _withCtx(() => [
                              _createTextVNode(_toDisplayString(item.status || (item.success ? "成功" : "失败")), 1)
                            ]),
                            _: 2
                          }, 1032, ["color"])
                        ]),
                        _createElementVNode("td", {
                          class: "cd2p-cell-detail",
                          title: item.detail
                        }, _toDisplayString(formatDetail(item.detail)), 9, _hoisted_44)
                      ]);
                    }), 128))
                  ])
                ]),
                _: 1
              })) : (_openBlock(), _createElementBlock("div", _hoisted_45, "暂无投递与上传记录"))
            ], 64)) : (_openBlock(), _createElementBlock(_Fragment, { key: 1 }, [
              cmsHistory.value.length > 0 ? (_openBlock(), _createBlock(_component_v_table, {
                key: 0,
                density: "compact",
                hover: "",
                class: "cd2p-table"
              }, {
                default: _withCtx(() => [
                  _cache[26] || (_cache[26] = _createElementVNode("colgroup", null, [
                    _createElementVNode("col", { style: { "width": "148px" } }),
                    _createElementVNode("col", { style: { "width": "82px" } }),
                    _createElementVNode("col", { style: { "width": "64px" } }),
                    _createElementVNode("col", { style: { "width": "36%" } }),
                    _createElementVNode("col", { style: { "width": "72px" } }),
                    _createElementVNode("col")
                  ], -1)),
                  _cache[27] || (_cache[27] = _createElementVNode("thead", null, [
                    _createElementVNode("tr", null, [
                      _createElementVNode("th", { class: "text-no-wrap" }, "时间"),
                      _createElementVNode("th", { class: "text-no-wrap" }, "方式"),
                      _createElementVNode("th", { class: "text-no-wrap" }, "文件数"),
                      _createElementVNode("th", null, "样例路径"),
                      _createElementVNode("th", { class: "text-no-wrap" }, "结果"),
                      _createElementVNode("th", null, "详情")
                    ])
                  ], -1)),
                  _createElementVNode("tbody", null, [
                    (_openBlock(true), _createElementBlock(_Fragment, null, _renderList(cmsHistory.value, (item, idx) => {
                      return _openBlock(), _createElementBlock("tr", { key: idx }, [
                        _createElementVNode("td", _hoisted_46, _toDisplayString(item.time), 1),
                        _createElementVNode("td", _hoisted_47, _toDisplayString(item.mode), 1),
                        _createElementVNode("td", _hoisted_48, _toDisplayString(item.file_count), 1),
                        _createElementVNode("td", {
                          class: "cd2p-cell-path",
                          title: item.sample
                        }, [
                          _createElementVNode("div", _hoisted_50, _toDisplayString(splitPath(item.sample).name), 1),
                          splitPath(item.sample).dir ? (_openBlock(), _createElementBlock("div", _hoisted_51, _toDisplayString(splitPath(item.sample).dir), 1)) : _createCommentVNode("", true)
                        ], 8, _hoisted_49),
                        _createElementVNode("td", _hoisted_52, [
                          _createVNode(_component_v_chip, {
                            size: "x-small",
                            variant: "tonal",
                            color: item.success ? "success" : "error"
                          }, {
                            default: _withCtx(() => [
                              _createTextVNode(_toDisplayString(item.success ? "成功" : "失败"), 1)
                            ]),
                            _: 2
                          }, 1032, ["color"])
                        ]),
                        _createElementVNode("td", {
                          class: "cd2p-cell-detail",
                          title: item.detail
                        }, _toDisplayString(formatDetail(item.detail)), 9, _hoisted_53)
                      ]);
                    }), 128))
                  ])
                ]),
                _: 1
              })) : (_openBlock(), _createElementBlock("div", _hoisted_54, "暂无 CMS 触发记录"))
            ], 64))
          ])
        ])
      ]);
    };
  }
});

const Page = /* @__PURE__ */ _export_sfc(_sfc_main, [["__scopeId", "data-v-6f3d9a7f"]]);

export { Page as default };
