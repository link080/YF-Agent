let editorState = {};
let editingTaskId = null;
let editorRevision = 0;
let lastSubmittedTaskId = null;
let sequence = 0;
let pollTimer = null;
let polling = false;
let screenshotGeneration = 0;
let screenshotUrl = null;
let screenshotRequest = null;
let screenshotFields = null;
const tasks = new Map();
const $ = (id) => document.getElementById(id);
const fieldNames = ['hotel_name', 'room_type', 'check_in', 'check_out'];
const active = task => ['submitting', 'queued', 'running'].includes(task.status);
const statusText = {submitting: '正在提交', queued: '排队中', running: '查询中', success: '已取得报价', needs_input: '待补充条件', select_hotel: '待选择门店', not_found: '未找到门店', unavailable: '暂无匹配报价', error: '查询失败', failed: '查询失败'};
function node(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}
function taskNumber(task) { return String(task.number).padStart(3, '0'); }
function syncFields() { fieldNames.forEach(k => { $(k).value = editorState[k] || ''; }); updateStaySummary(); }
function updateStaySummary() {
  $('stay-summary').textContent = $('check_in').value && $('check_out').value ? `${$('check_in').value} → ${$('check_out').value}` : '未指定离店日期时，默认查询 1 晚。';
}
function readFields() {
  const changed = {};
  fieldNames.forEach(k => { const value = $(k).value.trim(); if (value !== (editorState[k] || '')) changed[k] = value; });
  return changed;
}
function updateEditorTarget() {
  const task = tasks.get(editingTaskId);
  $('editor-target').textContent = task ? `正在补充查询 #${taskNumber(task)}` : '每次提交一条查询，可连续提交';
  $('leave-task').hidden = !task;
}
function resetEditor() {
  removeScreenshot();
  editingTaskId = null; editorState = {}; editorRevision++;
  $('message').value = ''; syncFields(); updateEditorTarget(); $('message').focus();
}
function editTask(task) {
  if (active(task)) return;
  editingTaskId = task.id; editorState = structuredClone(task.state || task.payload.state || {});
  editorRevision++; syncFields(); updateEditorTarget(); $('message').focus();
}
function updateSummary() {
  const pending = [...tasks.values()].filter(active);
  const queued = pending.filter(task => task.status === 'queued').length;
  $('progress').hidden = pending.length === 0;
  $('progress-text').textContent = `${pending.length} 条查询处理中${queued ? `，其中 ${queued} 条排队` : ''}；可以继续提交下一条。`;
  $('task-count').textContent = `${tasks.size} 条查询 · ${pending.length} 条处理中`;
}
function newTask(label) {
  $('welcome')?.remove(); $('board-heading').hidden = false; $('task-grid').hidden = false;
  const task = {id: ++sequence, number: sequence, status: 'submitting', label, state: {}, payload: {}};
  task.element = node('article', 'query-task'); task.element.setAttribute('aria-label', `查询 #${taskNumber(task)}`);
  $('task-grid').append(task.element); tasks.set(task.id, task); return task;
}
function renderCandidates(container, task, candidates) {
  const list = node('div', 'candidate-list');
  for (const candidate of candidates) {
    const button = node('button', 'candidate'); button.type = 'button';
    const info = node('span'); info.append(node('strong', '', candidate.hotel_name), node('small', '', `${candidate.city} · ${candidate.brand}`));
    button.append(info, node('span', '', '选择 ↗'));
    button.addEventListener('click', () => { if (!active(task)) startTask({state: structuredClone(task.state), selected_hotel_id: candidate.hotel_id}, `选择：${candidate.hotel_name}`, task); });
    list.append(button);
  }
  container.append(list);
}
function renderResult(container, result) {
  const card = node('div', 'result'); const head = node('div', 'result-head'); const label = node('div', 'result-label');
  label.append(node('span', '', result.matched ? '● 已取得官网报价' : '○ 暂无匹配报价'), node('span', '', `${result.nights} 晚`));
  head.append(label, node('h3', '', result.hotel_name), node('div', 'result-meta', `${result.city} · ${result.brand}\n${result.check_in} 入住 — ${result.check_out} 离店`));
  card.append(head);
  for (const room of result.rooms) {
    const row = node('div', 'room-row'); const info = node('div');
    info.append(node('div', 'room-name', room['房型名']), node('div', 'room-description', result.matched ? '符合所选房型 · 官网展示价' : '官网返回的房型 · 请核对需求'));
    const price = String(room['价格'] || '').trim();
    const displayPrice = formatHotelPrice(price);
    row.append(info, node('div', price ? 'price price-triple' : 'price empty', displayPrice || '未展示价格')); card.append(row);
  }
  const footer = node('div', 'result-footer'); const queried = new Date(result.queried_at);
  footer.append(node('span', '', `查询于 ${isNaN(queried) ? result.queried_at : queried.toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai', hour12: false})} · 北京时间`));
  if (result.source_url) {
    try {
      const url = new URL(result.source_url);
      if (url.protocol === 'https:' && url.hostname === 'hrewards.huazhu.com') {
        const a = node('a', '', '前往官网核对 ↗'); a.href = url.href; a.target = '_blank'; a.rel = 'noopener noreferrer'; footer.append(a);
      }
    } catch (_) { /* Ignore malformed source links. */ }
  }
  card.append(footer); container.append(card);
  container.append(node('div', 'notice', '价格顺序：官网价 / 85折 / 再92折。早餐、会员政策及多晚计价口径请在官网核对。'));
}
function renderTask(task) {
  const head = node('div', 'task-heading');
  head.append(node('span', 'task-number', `查询 #${taskNumber(task)}`), node('span', `task-status ${task.status}`, statusText[task.status] || task.status));
  const body = node('div', 'task-body');
  if (active(task)) {
    const loading = node('div', 'task-loading');
    loading.append(node('span', 'spinner'), node('span', '', task.status === 'queued' ? `等待开始${task.queuePosition ? ` · 排队第 ${task.queuePosition} 位` : ''}` : task.status === 'submitting' ? '正在加入查询队列…' : '正在解析条件并查询官网，网络较慢时会自动重试…'));
    body.append(loading);
  } else if (task.response) {
    const data = task.response; body.append(node('div', 'message-text', data.reply));
    if (data.notice) body.append(node('div', 'notice', data.notice));
    if (task.state.checkout_defaulted) body.append(node('div', 'notice', '未指定离店日期，本次默认查询 1 晚。'));
    if (data.candidates) renderCandidates(body, task, data.candidates);
    if (data.result) renderResult(body, data.result);
  } else { body.append(node('div', 'message-text', task.error || '查询未完成，请重试。')); }
  task.element.replaceChildren(head, node('div', 'task-question', task.label), body);
  if (!active(task)) {
    const actions = node('div', 'task-actions');
    const edit = node('button', '', ['needs_input', 'select_hotel', 'not_found'].includes(task.status) ? '补充此查询' : '基于此查询修改');
    edit.type = 'button'; edit.addEventListener('click', () => editTask(task)); actions.append(edit);
    if (['failed', 'error'].includes(task.status)) {
      const retry = node('button', '', '重新查询'); retry.type = 'button';
      retry.addEventListener('click', () => { if (!active(task)) startTask(task.payload, task.label, task); }); actions.append(retry);
    }
    task.element.append(actions);
  }
  updateSummary();
}
function schedulePoll() {
  if (pollTimer || polling || ![...tasks.values()].some(task => active(task) && task.jobId)) return;
  pollTimer = setTimeout(pollJobs, 900);
}
async function pollJobs() {
  pollTimer = null; polling = true;
  try {
    const pending = [...tasks.values()].filter(task => active(task) && task.jobId);
    for (let offset = 0; offset < pending.length; offset += 50) {
      const chunk = pending.slice(offset, offset + 50);
      const response = await fetch(`/api/jobs?ids=${chunk.map(task => task.jobId).join(',')}`, {cache: 'no-store'}); const data = await response.json();
      if (!response.ok) throw new Error(data.error || '状态获取失败');
      $('connection-notice').hidden = true; $('worker-count').textContent = `最多 ${data.workers} 条同时查询`;
      for (const job of data.jobs) {
        const task = chunk.find(item => item.jobId === job.id);
        if (!task || !active(task)) continue;
        if (job.status === 'completed') {
          task.response = job.response; task.state = structuredClone(job.response.state || {}); task.status = job.response.status;
          // 用户继续输入后，旧响应不能覆盖新草稿。
          if (lastSubmittedTaskId === task.id && editorRevision === task.editorRevision && editingTaskId === null) { editorState = structuredClone(task.state); syncFields(); }
        } else if (job.status === 'failed' || job.status === 'expired') {
          task.status = 'failed'; task.error = job.error || '服务已重启或任务已过期，请重新查询。';
        } else { task.status = job.status; task.queuePosition = job.queue_position; }
        renderTask(task);
      }
    }
  } catch (_) {
    $('connection-notice').hidden = false; $('connection-notice').textContent = '任务状态暂时连接中断，正在自动重连；已提交的查询会继续执行。';
  } finally { polling = false; schedulePoll(); }
}
async function startTask(payload, label, existingTask = null, editorVersion = null) {
  const task = existingTask || newTask(label);
  task.payload = structuredClone(payload); task.label = label; task.status = 'submitting';
  task.state = structuredClone({...payload.state, ...payload.fields}); task.response = null; task.error = null; task.jobId = null; task.editorRevision = editorVersion;
  if (editorVersion !== null) lastSubmittedTaskId = task.id;
  renderTask(task);
  try {
    const response = await fetch('/api/jobs', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(task.payload)}); const data = await response.json();
    if (!response.ok) throw new Error(data.error || '提交失败，请重试。');
    task.jobId = data.id; task.status = data.status;
  } catch (error) { task.status = 'failed'; task.error = `提交未完成：${error.message}`; }
  renderTask(task); schedulePoll();
}
function submitFromEditor(extra, label) {
  const existing = tasks.get(editingTaskId);
  if (existing && active(existing)) return;
  const payload = {state: structuredClone(editorState), fields: readFields(), ...extra};
  removeScreenshot();
  editingTaskId = null; editorRevision++; updateEditorTarget(); startTask(payload, label, existing || null, editorRevision);
}
$('chat-form').addEventListener('submit', event => {
  event.preventDefault(); const message = $('message').value.trim(); if (!message) return;
  $('message').value = ''; submitFromEditor({message}, message); $('message').focus();
});
$('message').addEventListener('keydown', event => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); $('chat-form').requestSubmit(); } });
$('details-form').addEventListener('submit', event => {
  event.preventDefault(); const text = `${$('hotel_name').value} · ${$('room_type').value} · ${$('check_in').value} 入住${$('check_out').value ? `，${$('check_out').value} 离店` : ''}`; submitFromEditor({}, text);
});
[$('message'), ...fieldNames.map($)].forEach(input => input.addEventListener('input', () => { editorRevision++; updateStaySummary(); }));
document.querySelectorAll('.example').forEach(button => button.addEventListener('click', () => { $('message').value = button.dataset.message; editorRevision++; $('message').focus(); }));
$('new-chat').addEventListener('click', resetEditor); $('leave-task').addEventListener('click', resetEditor); updateEditorTarget();

function removeScreenshot() {
  screenshotGeneration++;
  screenshotRequest?.abort(); screenshotRequest = null; screenshotFields = null;
  if (screenshotUrl) URL.revokeObjectURL(screenshotUrl);
  screenshotUrl = null;
  $('screenshot-image').removeAttribute('src'); $('screenshot-panel').hidden = true;
  $('screenshot-file').value = ''; $('apply-screenshot').hidden = true;
}
function applyScreenshot() {
  if (!screenshotFields) return;
  editorState = editingTaskId ? {...editorState, ...screenshotFields} : {...screenshotFields};
  delete editorState.hotel_id;
  editorRevision++; syncFields();
  $('screenshot-status').textContent = '已填入查询条件，请核对后点击“提交查询”；缺失的信息可手动补充。';
  $('apply-screenshot').hidden = true;
}
async function recognizeScreenshot(file) {
  removeScreenshot();
  $('screenshot-panel').hidden = false;
  if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type) || !file.size || file.size > 8 * 1024 * 1024) {
    $('screenshot-status').textContent = '请选择 8 MB 以内的 PNG、JPG 或 WebP 截图。'; return;
  }
  const generation = screenshotGeneration, revision = editorRevision, target = editingTaskId;
  screenshotUrl = URL.createObjectURL(file); $('screenshot-image').src = screenshotUrl;
  $('screenshot-status').textContent = '正在本地识别截图，可继续输入或提交其他查询…';
  const controller = new AbortController(); screenshotRequest = controller;
  try {
    const response = await fetch('/api/screenshot/preview', {method: 'POST', headers: {'Content-Type': file.type}, body: file, signal: controller.signal});
    const data = await response.json();
    if (generation !== screenshotGeneration) return;
    if (!response.ok) throw new Error(data.error || '截图识别失败');
    screenshotFields = data.fields;
    if (!Object.keys(screenshotFields).length) { $('screenshot-status').textContent = data.reply; return; }
    if (editorRevision === revision && editingTaskId === target) applyScreenshot();
    else {
      $('screenshot-status').textContent = '截图已识别。你正在修改条件，点击下方按钮填入识别结果。';
      $('apply-screenshot').hidden = false;
    }
  } catch (error) {
    if (generation === screenshotGeneration && error.name !== 'AbortError') $('screenshot-status').textContent = error.message;
  } finally { if (generation === screenshotGeneration) screenshotRequest = null; }
}
$('upload-screenshot').addEventListener('click', () => $('screenshot-file').click());
$('screenshot-file').addEventListener('change', event => { const file = event.target.files[0]; if (file) recognizeScreenshot(file); });
$('remove-screenshot').addEventListener('click', removeScreenshot);
$('apply-screenshot').addEventListener('click', applyScreenshot);
document.addEventListener('paste', event => {
  const image = [...(event.clipboardData?.items || [])].find(item => item.type.startsWith('image/'));
  if (image) { event.preventDefault(); const file = image.getAsFile(); if (file) recognizeScreenshot(file); }
});
