"use strict";

const byId = (id) => document.getElementById(id);
const text = (id, value) => { byId(id).textContent = value; };
const queryField = byId("hotel-query");
const accountScope = byId("account-scope");
const accountDialog = byId("account-dialog");
const accountForm = byId("account-form");
const rulesForm = byId("rules-form");
const rulesFields = ["normal_block", "listen_list", "listen_members"];
const templateForm = byId("trigger-template-form");
const templateFields = byId("trigger-template-fields");
const templatePicker = byId("trigger-template");
const templateName = templateForm.elements.template_name;
const templateWords = templateForm.elements.template_words;
const templateSave = byId("save-trigger-template");
const templateActivate = byId("activate-trigger-template");
const viewNames = {cd: "酒店 CD 查询", accounts: "账户管理", rules: "词条与监听"};
const cdLabels = {active: "CD 中", expired: "CD 已满", review: "日期待核对", no_record: "无匹配记录", unreadable: "记录表未读取"};
const listenerLabels = {stopped: "已停止", starting: "正在启动", running: "正在监听", stopping: "正在停止", error: "监听失败"};
const saveToken = document.querySelector('meta[name="wx-save-token"]').content;
const pageSize = 12;
let config;
let activeView = "cd";
let editingId = null;
let accountSaving = false;
let selectedTemplateId = "";
let currentResults = null;
let pageIndex = 0;
let searchSequence = 0;
let listenerStatus = null;
let listenerSequence = 0;
let listenerBusy = false;
let listenerPollError = "";
let listenerActionError = "";
let configSaves = 0;

function api(url, options = {}) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(options.method || "GET", url);
    xhr.timeout = 15000;
    for (const name of Object.keys(options.headers || {})) xhr.setRequestHeader(name, options.headers[name]);
    xhr.onload = () => {
      let data;
      try { data = JSON.parse(xhr.responseText); } catch (error) { data = null; }
      if (xhr.status < 200 || xhr.status >= 300) {
        reject(new Error((data && data.error) || `请求失败（HTTP ${xhr.status}）`));
      } else if (!data) {
        reject(new Error("管理台接口返回了无法读取的内容"));
      } else {
        resolve(data);
      }
    };
    xhr.onerror = () => reject(new Error("连接管理台失败，请确认启动窗口还在运行"));
    xhr.ontimeout = () => reject(new Error("管理台响应超时，请刷新页面后重试"));
    xhr.send(options.body || null);
  });
}

function newId() {
  const bytes = window.crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (value) => ("0" + value.toString(16)).slice(-2)).join("");
}

function showAccountDialog() {
  if (typeof accountDialog.showModal === "function") {
    accountDialog.showModal();
  } else {
    accountDialog.classList.add("dialog-fallback");
    accountDialog.setAttribute("open", "");
    document.body.classList.add("legacy-dialog-open");
  }
}

function closeAccountDialog() {
  if (typeof accountDialog.close === "function") accountDialog.close();
  else {
    accountDialog.removeAttribute("open");
    document.body.classList.remove("legacy-dialog-open");
  }
}

function banner(id, message = "", kind = "") {
  const element = byId(id);
  element.textContent = message;
  element.classList.toggle("error", kind === "error");
  element.hidden = !message;
}

function renderListener() {
  const state = listenerStatus ? listenerStatus.state : "";
  const status = byId("listener-status");
  const label = listenerLabels[state] || "正在读取状态…";
  if (status.textContent !== label) status.textContent = label;
  status.classList.toggle("enabled", state === "running");
  status.classList.toggle("review", state === "error");
  const disabled = listenerBusy || Boolean(listenerPollError);
  byId("start-listener").disabled = disabled || !config || configSaves > 0 || (state !== "stopped" && state !== "error");
  byId("stop-listener").disabled = disabled || (state !== "starting" && state !== "running");
  const detail = listenerActionError || listenerPollError || (listenerStatus && listenerStatus.detail) || "";
  if (byId("listener-message").textContent !== detail) banner("listener-message", detail, "error");
}

async function pollListener() {
  const seq = listenerSequence;
  try {
    if (listenerBusy) return;
    const state = await api("/api/listener");
    if (seq !== listenerSequence) return;
    listenerStatus = state;
    listenerPollError = "";
    renderListener();
  } catch (error) {
    if (seq !== listenerSequence) return;
    listenerPollError = error.message;
    renderListener();
  } finally {
    window.setTimeout(pollListener, 1000);
  }
}

async function changeListener(action) {
  listenerBusy = true;
  listenerSequence += 1;
  listenerActionError = "";
  renderListener();
  try {
    listenerStatus = await api(`/api/listener/${action}`, {
      method: "POST",
      headers: {"X-WX-Manager-Token": saveToken},
    });
    listenerPollError = "";
  } catch (error) {
    listenerActionError = error.message;
  } finally {
    listenerBusy = false;
    renderListener();
  }
}

function make(tag, value, className = "") {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  if (className) element.className = className;
  return element;
}

function pill(value, state) {
  return make("span", value, `pill ${state}`);
}

function showView(name) {
  activeView = name;
  for (const view of Object.keys(viewNames)) byId(`view-${view}`).hidden = view !== name;
  for (const button of Array.from(document.querySelectorAll("[data-view]"))) {
    if (button.dataset.view === name) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  text("page-name", viewNames[name]);
  banner("global-message");
  if (name === "cd" && config && !currentResults) void search();
}

function renderConfig(fillRules = false) {
  const linked = config.notebook_linked;
  const indicator = byId("link-state");
  indicator.classList.toggle("ready", linked);
  indicator.classList.toggle("warn", !linked);
  indicator.lastElementChild.textContent = linked ? "监听脚本已接入" : "监听脚本待接入";
  text("revision", `本机配置 v${config.revision}`);
  byId("add-account").disabled = false;
  rulesForm.querySelector('[type="submit"]').disabled = false;

  const selected = accountScope.value;
  accountScope.options.length = 0;
  accountScope.add(new Option("全部账户", ""));
  for (const account of config.accounts) {
    const label = account.enabled ? account.name : `${account.name}（已停用）`;
    accountScope.add(new Option(label, account.id));
  }
  if (config.accounts.some((account) => account.id === selected)) accountScope.value = selected;

  if (fillRules) {
    for (const key of rulesFields) rulesForm.elements[key].value = config[key].join("\n");
    rulesForm.elements.assistant.value = config.assistant;
  }
  renderAccounts();
  const enabled = config.accounts.filter((account) => account.enabled).length;
  text("active-accounts", enabled);
  text("account-metric-note", `共 ${config.accounts.length} 个账户`);
}

function selectedTemplate() {
  return config.trigger_templates.find((template) => template.id === selectedTemplateId);
}

function templateChanged() {
  const template = selectedTemplate();
  return template
    ? templateName.value.trim() !== template.name || templateWords.value !== template.words.join("\n")
    : Boolean(templateName.value || templateWords.value);
}

function updateTemplateButtons() {
  const changed = templateChanged();
  templateSave.disabled = !changed;
  templateActivate.disabled = !selectedTemplateId || changed || selectedTemplateId === config.active_trigger_template_id;
}

function showTemplate(id) {
  selectedTemplateId = id;
  const activeId = config.active_trigger_template_id;
  const active = config.trigger_templates.find((template) => template.id === activeId);
  templatePicker.options.length = 0;
  for (const template of config.trigger_templates) {
    const label = template.id === activeId ? `${template.name}（已启用）` : template.name;
    templatePicker.add(new Option(label, template.id));
  }
  if (!id) templatePicker.add(new Option("新模板（未保存）", ""));
  templatePicker.value = id;
  text("active-trigger-template", `当前启用「${active.name}」 · ${active.words.length} 条`);
  const template = selectedTemplate();
  templateName.value = template ? template.name : "";
  templateWords.value = template ? template.words.join("\n") : "";
  templateFields.disabled = false;
  updateTemplateButtons();
}

function discardTemplateChanges() {
  return !templateChanged() || window.confirm("要放弃当前模板中未保存的修改吗？");
}

templatePicker.addEventListener("change", () => {
  if (discardTemplateChanges()) {
    showTemplate(templatePicker.value);
    banner("template-message");
  } else {
    templatePicker.value = selectedTemplateId;
  }
});
byId("new-trigger-template").addEventListener("click", () => {
  if (!discardTemplateChanges()) return;
  showTemplate("");
  banner("template-message");
  templateName.focus();
});
templateForm.addEventListener("input", updateTemplateButtons);
templateForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (templateFields.disabled || templateSave.disabled) return;
  const isNew = !selectedTemplateId;
  const entry = {id: selectedTemplateId || newId(), name: templateName.value.trim(), words: templateWords.value};
  const templates = isNew ? config.trigger_templates.concat(entry)
    : config.trigger_templates.map((template) => template.id === entry.id ? entry : template);
  templateFields.disabled = true;
  banner("template-message");
  try {
    await save(Object.assign({}, config, {trigger_templates: templates}));
    renderConfig();
    showTemplate(entry.id);
    banner("template-message", entry.id === config.active_trigger_template_id
      ? "已保存，运行中的监听会自动更新词条。" : "已保存。点击「立即启用」可切换到此模板。");
  } catch (error) {
    banner("template-message", error.message, "error");
  } finally {
    templateFields.disabled = false;
  }
});
templateActivate.addEventListener("click", async () => {
  if (templateFields.disabled || templateActivate.disabled) return;
  templateFields.disabled = true;
  banner("template-message");
  try {
    await save(Object.assign({}, config, {active_trigger_template_id: selectedTemplateId}));
    renderConfig();
    showTemplate(selectedTemplateId);
    banner("template-message", "模板已启用。运行中的监听会自动切换。");
  } catch (error) {
    banner("template-message", error.message, "error");
  } finally {
    templateFields.disabled = false;
  }
});

function renderAccounts() {
  const body = byId("accounts-body");
  body.textContent = "";
  let enabledIndex = 0;
  for (const account of config.accounts) {
    const row = document.createElement("tr");
    const accountCell = document.createElement("td");
    accountCell.append(make("strong", account.name));
    if (account.enabled) accountCell.append(make("span", `当前配置中的指令编号 ${enabledIndex++}`, "subline"));
    const status = document.createElement("td");
    status.append(pill(account.enabled ? "启用" : "已停用", account.enabled ? "enabled" : "disabled"));
    const file = make("td", undefined, "workbook");
    file.title = account.workbook;
    file.append(make("span", account.workbook.split(/[\\/]/).pop()));
    if (!account.workbook_exists) file.append(make("span", "未找到记录表", "subline"));
    const action = document.createElement("td");
    const edit = make("button", "编辑", "button quiet row-button");
    edit.type = "button";
    edit.setAttribute("aria-label", `编辑账户 ${account.name}`);
    edit.addEventListener("click", () => openAccount(account));
    action.append(edit);
    row.append(accountCell, make("td", account.level), status, make("td", `${account.task_keywords.length} 条`), file, action);
    body.append(row);
  }
  text("account-note", `共 ${config.accounts.length} 个账户，${enabledIndex} 个启用`);
  byId("accounts-table-box").hidden = !config.accounts.length;
  byId("accounts-empty").hidden = Boolean(config.accounts.length);
}

function openAccount(account = null) {
  editingId = account ? account.id : null;
  accountForm.reset();
  accountForm.querySelector("details").open = false;
  text("dialog-title", account ? "编辑账户" : "添加账户");
  text("workbook-help", account ? "修改显示名称时会继续使用这里的记录表。" : "留空时使用桌面同名 .xlsx 文件。");
  byId("create-row").hidden = Boolean(account);
  banner("account-message");
  if (account) {
    for (const key of ["name", "level", "workbook", "card", "phone"]) accountForm.elements[key].value = account[key];
    for (const key of ["task_keywords", "block"]) accountForm.elements[key].value = account[key].join("\n");
    for (const key of ["enabled", "inherit_common_block"]) accountForm.elements[key].checked = account[key];
  }
  showAccountDialog();
  accountForm.elements.name.focus();
}

async function save(updated, createWorkbooks = []) {
  configSaves += 1;
  renderListener();
  try {
    const saved = await api("/api/config", {
      method: "PUT",
      headers: {"Content-Type": "application/json", "X-WX-Manager-Token": saveToken},
      body: JSON.stringify({config: updated, create_workbooks: createWorkbooks}),
    });
    config = Object.assign({}, saved, {notebook_linked: config.notebook_linked});
    searchSequence += 1;
    currentResults = null;
    if (activeView === "cd") void search();
  } finally {
    configSaves -= 1;
    renderListener();
  }
}

accountForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!config || accountSaving) return;
  const fields = accountForm.elements;
  const submit = accountForm.querySelector('[type="submit"]');
  const entry = {id: editingId || newId()};
  for (const key of ["name", "level", "workbook", "task_keywords", "block", "card", "phone"]) entry[key] = fields[key].value.trim();
  for (const key of ["enabled", "inherit_common_block"]) entry[key] = fields[key].checked;
  const accounts = editingId ? config.accounts.map((item) => item.id === editingId ? entry : item) : config.accounts.concat(entry);
  const create = !editingId && fields.create.checked ? [entry.id] : [];
  accountSaving = true;
  submit.disabled = true;
  banner("account-message");
  try {
    await save(Object.assign({}, config, {accounts}), create);
    renderConfig();
    closeAccountDialog();
    banner("global-message", "账户已保存。下次开始监听时使用新配置。");
  } catch (error) {
    banner("account-message", error.message, "error");
  } finally {
    accountSaving = false;
    submit.disabled = false;
  }
});

rulesForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!config) return;
  const submit = rulesForm.querySelector('[type="submit"]');
  const updated = Object.assign({}, config, {assistant: rulesForm.elements.assistant.value.trim()});
  for (const key of rulesFields) updated[key] = rulesForm.elements[key].value;
  submit.disabled = true;
  banner("rules-message");
  try {
    await save(updated);
    renderConfig(true);
    banner("rules-message", "词条与监听配置已保存。下次开始监听时生效。");
  } catch (error) {
    banner("rules-message", error.message, "error");
  } finally {
    submit.disabled = false;
  }
});

async function search() {
  if (!config) return;
  const seq = ++searchSequence;
  const query = queryField.value.trim();
  const filter = new URLSearchParams({q: query, account: accountScope.value});
  text("results-title", query ? "搜索结果" : "当前 CD");
  text("results-note", "正在读取记录表…");
  text("active-cd", "—");
  text("needs-review", "—");
  byId("results-table-box").hidden = true;
  byId("results-empty").hidden = true;
  byId("pager").hidden = true;
  try {
    const result = await api(`/api/cd?${filter}`);
    if (seq !== searchSequence) return;
    currentResults = result;
    pageIndex = 0;
    text("local-date", `北京时间 · ${result.today}`);
    text("active-cd", result.counts.active);
    text("needs-review", result.counts.review + result.counts.unreadable);
    const matched = result.counts.active + result.counts.review + result.counts.expired;
    const description = query ? `「${result.query}」匹配 ${matched} 条酒店记录` : `共 ${matched} 条 CD 中或待核对的酒店`;
    const readErrors = result.counts.unreadable ? `，${result.counts.unreadable} 个账户的记录表未读到` : "";
    text("results-note", description + readErrors);
    renderResults();
  } catch (error) {
    if (seq !== searchSequence) return;
    currentResults = null;
    text("results-note", "查询失败");
    text("results-empty", error.message);
    byId("results-empty").hidden = false;
    text("active-cd", "—");
    text("needs-review", "—");
  }
}

function renderResults() {
  const {rows, query} = currentResults;
  const body = byId("results-body");
  body.textContent = "";
  for (const result of rows.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize)) {
    const row = document.createElement("tr");
    const hotel = make("td", result.hotel || (result.state === "no_record" ? query : "—"), "hotel");
    if (result.detail) hotel.append(make("span", result.detail, "subline"));
    const account = make("td", result.account);
    account.append(make("span", result.enabled ? result.level : `${result.level} · 已停用`, "subline"));
    const state = document.createElement("td");
    state.append(pill(cdLabels[result.state], result.state));
    row.append(hotel, account, state, make("td", result.latest || "—", "date"),
      make("td", result.state === "review" ? "待核对" : result.available_on || "—", "date"),
      make("td", result.remaining === undefined || result.remaining === null ? "—" : `${result.remaining} 天`, "date"));
    body.append(row);
  }
  const pages = Math.ceil(rows.length / pageSize);
  byId("results-table-box").hidden = !rows.length;
  byId("results-empty").hidden = Boolean(rows.length);
  text("results-empty", config.accounts.length ? "当前没有 CD 中或待核对的酒店。输入酒店名可查询历史记录。" : "请先在账户管理中添加账户。");
  byId("pager").hidden = pages <= 1;
  text("page-count", `${pageIndex + 1} / ${pages}`);
  byId("prev-page").disabled = pageIndex === 0;
  byId("next-page").disabled = pageIndex >= pages - 1;
}

for (const button of Array.from(document.querySelectorAll("[data-view]"))) {
  button.addEventListener("click", () => showView(button.dataset.view));
}
for (const button of Array.from(accountDialog.querySelectorAll("[data-cancel]"))) {
  button.addEventListener("click", () => { if (!accountSaving) closeAccountDialog(); });
}
accountDialog.addEventListener("cancel", (event) => { if (accountSaving) event.preventDefault(); });
byId("add-account").addEventListener("click", () => openAccount());
byId("start-listener").addEventListener("click", () => void changeListener("start"));
byId("stop-listener").addEventListener("click", () => void changeListener("stop"));
byId("search-form").addEventListener("submit", (event) => { event.preventDefault(); void search(); });
byId("refresh-cd").addEventListener("click", () => void search());
accountScope.addEventListener("change", () => void search());
byId("prev-page").addEventListener("click", () => { pageIndex -= 1; renderResults(); });
byId("next-page").addEventListener("click", () => { pageIndex += 1; renderResults(); });

async function start() {
  try {
    config = await api("/api/config");
    renderListener();
    renderConfig(true);
    showTemplate(config.active_trigger_template_id);
    if (activeView === "cd") await search();
  } catch (error) {
    byId("link-state").lastElementChild.textContent = "配置读取失败";
    text("account-note", "配置读取失败");
    text("results-note", "读取失败");
    banner("global-message", error.message, "error");
  }
}

byId("script-status").hidden = true;
void start();
void pollListener();
