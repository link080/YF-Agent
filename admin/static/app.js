// 闲鱼客服后台前端逻辑
// 两个页面共用：看板(dashboard) / 对话详情(conversation)

const BOOKING_STATUS_LABELS = {
    active: "进行中", idle: "已超时", cancelled: "已放弃", manual: "人工处理",
    collecting: "补充信息", review_image: "待核对截图", quoted: "已报价",
    choose_hotel: "待选门店", choose_room: "待选房型", pending_manual: "待人工下单",
    confirming: "确认中",
    awaiting_final: "待确认",
    completed: "已完成",
};

function escapeHtml(s) {
    if (s == null) return "";
    return String(s).replace(/[&<>"']/g, c => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
}

function fmtKeyInfo(ki) {
    if (!ki) return "";
    const map = {
        hotel_name: "酒店", room_type: "房型", check_in: "入住",
        check_out: "离店", guest_count: "人数", room_count:"间数", nights:"晚数",
    };
    return Object.entries(map)
        .filter(([k]) => ki[k])
        .map(([k, label]) => `<span class="ki-item"><span class="ki-label">${label}:</span> <span class="ki-value">${escapeHtml(ki[k])}</span></span>`)
        .join("");
}

// ── 顶栏统计 ──────────────────────────────────────
async function refreshStats() {
    try {
        const r = await fetch("/api/stats").then(r => r.json());
        const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
        set("stat-needs-human", r.needs_human);
        set("stat-manual", r.manual_mode);
        set("stat-total", r.total_conversations);
        set("stat-quotes", r.quotes_today);
        set("stat-pending", r.pending);
        set("stat-feedback", r.feedback);
        set("runtime-summary", "处理队列 " + r.active_queues + " · 空闲 " + r.idle_minutes + " 分钟后清理");
    } catch (e) { /* ignore */ }
}

// ── SSE 连接 ──────────────────────────────────────
let sse = null;
function connectSSE(onEvent) {
    if (sse) sse.close();
    sse = new EventSource("/sse");
    const dot = document.getElementById("conn-dot");
    const txt = document.getElementById("conn-text");
    sse.onopen = () => {
        if (dot) { dot.classList.add("connected"); }
        if (txt) txt.textContent = "已连接";
    };
    sse.onerror = () => {
        if (dot) dot.classList.remove("connected");
        if (txt) txt.textContent = "重连中";
        // 自动重连由 EventSource 处理
    };
    sse.onmessage = (ev) => {
        try { onEvent(JSON.parse(ev.data)); } catch (e) { /* ignore */ }
    };
}

// ── 看板页面 ──────────────────────────────────────
async function loadDashboard() {
    const onlyHuman = document.getElementById("only-human")?.checked;
    let url = "/api/conversations";
    const r = await fetch(url).then(r => r.json());
    let convs = r.conversations || [];
    if (onlyHuman) convs = convs.filter(c => c.needs_human);

    const tbody = document.getElementById("conv-tbody");
    if (!convs.length) {
        tbody.innerHTML = '<tr><td colspan="10" class="empty">暂无对话</td></tr>';
        return;
    }
    tbody.innerHTML = convs.map(c => {
        const cls = c.needs_human ? "needs-human" :
                    (c.booking_status === "completed" || c.booking_status === "awaiting_final") ? "booking-done" :
                    c.is_manual ? "is-manual-row" : "";
        const statusLabel = BOOKING_STATUS_LABELS[c.booking_status] || c.booking_status;
        const alertTag = c.needs_human && c.alert_label
            ? `<span class="alert-tag">${escapeHtml(c.alert_label)}</span>` : "-";
        const mode = c.is_manual ? '<span class="badge manual-badge">人工</span>' : '<span class="badge active">自动</span>';
        return `<tr class="${cls}" data-chat="${escapeHtml(c.chat_id)}" onclick="location.href='/conv/'+encodeURIComponent(this.dataset.chat)">
            <td>${escapeHtml(c.user_id || c.chat_id)}</td>
            <td>${escapeHtml(c.user_name || "-")}</td>
            <td>${escapeHtml(c.item_id || "-")}</td>
            <td class="intent-tag">${escapeHtml(c.intent || "-")}</td>
            <td><span class="badge ${escapeHtml(c.booking_status)}">${escapeHtml(statusLabel)}</span></td>
            <td>${fmtKeyInfo(c.key_info) || "-"}</td>
            <td>${alertTag}</td>
            <td>${mode}</td>
            <td>${escapeHtml(c.last_active_str || "-")}</td>
            <td>
                <a class="btn btn-sm" href="${escapeHtml(c.chat_url)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${c.chat_url === "/simulation" ? "模拟聊天" : "闲鱼"}</a>
                <button class="btn btn-sm btn-del" onclick="event.stopPropagation(); deleteConv(this.closest('tr').dataset.chat)" style="background:#e74c3c;color:#fff;margin-left:4px;">✕</button>
            </td>
        </tr>`;
    }).join("");
}

function initScreenshotInput() {
    const input = document.getElementById("ocr-file");
    const result = document.getElementById("ocr-result");
    input.addEventListener("change", async () => {
        const file = input.files[0];
        if (!file) return;
        input.disabled = true;
        result.textContent = "正在识别…";
        try {
            const response = await fetch("/api/screenshot/preview", {method:"POST", body:file});
            const data = await response.json();
            if (!response.ok) throw new Error(data.error);
            result.innerHTML = fmtKeyInfo(data.fields) || "未识别出订房信息，请换一张清晰截图。";
        } catch (err) {
            result.textContent = err.message || "识别失败";
        } finally {
            input.value = "";
            input.disabled = false;
        }
    });
}

function initMergeSettings() {
    const panel = document.getElementById("merge-settings");
    const form = document.getElementById("merge-form");
    const result = document.getElementById("merge-result");
    const button = form.querySelector("button");
    function showCurrent(values) {
        const max = Number(values.CHAT_MERGE_MAX_SECONDS);
        const count = Number(values.CHAT_MERGE_MAX_MESSAGES);
        const text = Math.min(Number(values.CHAT_MERGE_SECONDS), max);
        const image = Math.min(Number(values.CHAT_IMAGE_MERGE_SECONDS), max);
        document.getElementById("merge-summary").textContent = text && count > 1
            ? `文字 ${text} 秒 · 图片 ${image} 秒 · 最多 ${max} 秒或 ${count} 条` : "逐条处理";
    }
    showCurrent(Object.fromEntries(new FormData(form)));
    if (location.hash === "#merge-settings") panel.open = true;
    form.oninput = () => { result.textContent = "尚未保存"; };
    form.onsubmit = async event => {
        event.preventDefault();
        const body = new FormData(form);
        for (const field of form.elements) field.disabled = true;
        result.textContent = "正在保存…";
        try {
            const response = await fetch("/api/settings/merge", {
                method: "POST", headers: {"X-Chat-Settings": "1"}, body
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.error);
            showCurrent(data.settings);
            result.textContent = "已保存，当前服务从下一批消息开始使用新设置。";
        } catch (err) {
            result.textContent = err.message || "未能保存，请重试。";
        } finally {
            for (const field of form.elements) field.disabled = false;
            button.focus();
        }
    };
}

function initDashboard() {
    initMergeSettings();
    initScreenshotInput();
    const cb = document.getElementById("only-human");
    if (cb) cb.addEventListener("change", loadDashboard);
    loadDashboard();
    refreshStats();
    setInterval(loadDashboard, 5000);
    setInterval(refreshStats, 5000);
    connectSSE((ev) => {
        // 收到任意事件都刷新看板
        loadDashboard();
        refreshStats();
    });
}

// ── 详情页面 ──────────────────────────────────────
async function loadConvDetail() {
    const chatId = window.CHAT_ID;
    try {
        const r = await fetch(`/api/conversations/${encodeURIComponent(chatId)}`).then(r => r.json());
        const c = r.conversation;
        if (!c) return;
        const bs = document.getElementById("d-booking-status");
        bs.textContent = BOOKING_STATUS_LABELS[c.booking_status] || c.booking_status;
        bs.className = `badge ${c.booking_status}`;
        document.getElementById("d-xianyu-link").href = c.chat_url;
        const nameEl = document.getElementById("d-user-name");
        if (nameEl) nameEl.textContent = c.user_name ? `(${c.user_name})` : "";
        document.getElementById("d-key-info").innerHTML = fmtKeyInfo(c.key_info) || '<span class="muted">无关键信息</span>';
        document.getElementById("d-summary").innerHTML = c.summary
            ? escapeHtml(c.summary).replace(/\n/g, "<br>")
            : '<span class="muted">暂无概括，点击"刷新概括"生成</span>';
        const panel = document.getElementById("d-screenshot");
        panel.hidden = !c.screenshot;
        panel.innerHTML = c.screenshot ? "<strong>待核对的截图信息</strong>" + fmtKeyInfo(c.screenshot) : "";
        document.getElementById("d-quotes").innerHTML = c.quotes.map(q => {
            const status = q.status === "valid" && q.expires*1000 <= Date.now() ? "expired" : q.status;
            const labels = {valid:"有效",invalid:"已失效",expired:"已过期",submitted:"待人工核实"};
            return '<div class="quote-item"><strong>¥' + escapeHtml(q.payload.price) +
                (q.payload.total ? '/间/晚 · 合计 ¥' + escapeHtml(q.payload.total) : '') + ' · ' +
                labels[status] + '</strong> · ' + new Date(q.payload.created*1000).toLocaleString() +
                fmtKeyInfo(q.payload.fields) + '</div>';
        }).join("") || "暂无实时报价";
        // 接管状态
        const manual = c.is_manual;
        const alert = document.getElementById("d-alert");
        alert.hidden = !c.needs_human;
        alert.textContent = c.needs_human ? "待处理 · " + (c.alert_reason || c.alert_label) : "";
        document.getElementById("d-manual").style.display = manual ? "inline-block" : "none";
        document.getElementById("d-takeover").style.display = manual ? "none" : "inline-block";
        document.getElementById("d-release").style.display = manual ? "inline-block" : "none";
        document.getElementById("d-clear-alert").style.display = c.needs_human ? "inline-block" : "none";
    } catch (e) { /* ignore */ }
}

async function loadConvHistory() {
    const chatId = window.CHAT_ID;
    const r = await fetch(`/api/conversations/${encodeURIComponent(chatId)}/history`).then(r => r.json());
    const hist = r.history || [];
    document.getElementById("d-msg-count").textContent = `${hist.length} 条`;
    const box = document.getElementById("d-history");
    if (!hist.length) {
        box.innerHTML = '<span class="muted">暂无对话记录</span>';
        return;
    }
    box.innerHTML = hist.map(m => {
        const role = m.role === "user" ? "客户" : "客服";
        const cls = m.role === "user" ? "user" : "assistant";
        const ts = m.timestamp ? m.timestamp.slice(11, 19) : "";
        return `<div class="msg ${cls}">
            <div class="msg-meta">${role} · ${escapeHtml(ts)}</div>
            <div class="msg-bubble">${escapeHtml(m.content)}</div>
            ${m.role === "assistant" ? feedbackButtons(m) : ""}
        </div>`;
    }).join("");
    box.scrollTop = 0;
}

function feedbackButtons(m) {
    const actions = {good:"有用",bad:"有误",corrected:"修正"};
    return '<div class="feedback">' + Object.entries(actions).map(([k,v]) =>
        '<button class="btn btn-sm" aria-pressed="' + (m.rating === k) + '" onclick="rateReply(' +
        Number(m.id) + ',\'' + k + '\')">' + v + '</button>').join(" ") +
        (m.correction ? '<div>建议回复：' + escapeHtml(m.correction) + '</div>' : "") + '</div>';
}

async function rateReply(mid, rating) {
    const correction = rating === "corrected" ? prompt("填写建议回复，仅记录反馈，不会发送给客户") : "";
    if (correction === null) return;
    const resp = await fetch("/api/conversations/" + encodeURIComponent(window.CHAT_ID) + "/feedback/" + mid,
        {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({rating,correction})});
    if (!resp.ok) return alert("未保存，请核对回复内容");
    loadConvHistory();
}

async function refreshSummary() {
    const chatId = window.CHAT_ID;
    const btn = document.getElementById("d-refresh-summary");
    btn.disabled = true; btn.textContent = "生成中...";
    document.getElementById("d-summary").innerHTML = '<span class="muted">正在生成概括...</span>';
    try {
        const r = await fetch(`/api/conversations/${encodeURIComponent(chatId)}/summary`, {
            method: "POST"
        }).then(r => r.json());
        if (r.summary) {
            document.getElementById("d-summary").innerHTML = escapeHtml(r.summary).replace(/\n/g, "<br>");
        } else {
            document.getElementById("d-summary").innerHTML = `<span class="muted">${escapeHtml(r.error || "生成失败")}</span>`;
        }
    } catch (e) {
        document.getElementById("d-summary").innerHTML = '<span class="muted">请求失败</span>';
    } finally {
        btn.disabled = false; btn.textContent = "刷新概括";
    }
}

async function changeMode(action) {
    const chatId = window.CHAT_ID;
    try {
        const response = await fetch(`/api/conversations/${encodeURIComponent(chatId)}/${action}`, {
            method: "POST", headers: {"X-Chat-Simulation": "1"}
        });
        if (!response.ok) throw new Error((await response.json()).error);
        loadConvDetail();
        refreshStats();
    } catch (err) {
        alert(err.message || "切换失败，请刷新后重试。");
    }
}
function takeover() {
    return changeMode("takeover");
}
function release() {
    return changeMode("release");
}
async function clearAlert() {
    const chatId = window.CHAT_ID;
    await fetch(`/api/conversations/${encodeURIComponent(chatId)}/clear-alert`, { method: "POST" });
    loadConvDetail();
    refreshStats();
}

async function deleteConv(chatId) {
    if (!confirm(`确定删除会话 ${chatId} 的记录？`)) return;
    try {
        await fetch(`/api/conversations/${encodeURIComponent(chatId)}`, { method: "DELETE" });
        if (window.PAGE === "dashboard") {
            loadDashboard();
        } else if (window.PAGE === "conversation") {
            window.location.href = "/dashboard";
        }
        refreshStats();
    } catch(e) {
        alert("删除失败: " + e.message);
    }
}

function initConversation() {
    loadConvDetail();
    loadConvHistory();
    refreshStats();
    setInterval(() => { loadConvDetail(); loadConvHistory(); }, 8000);
    setInterval(refreshStats, 5000);
    document.getElementById("d-refresh-summary").addEventListener("click", refreshSummary);
    document.getElementById("d-takeover").addEventListener("click", takeover);
    document.getElementById("d-release").addEventListener("click", release);
    document.getElementById("d-clear-alert").addEventListener("click", clearAlert);
    const delBtn = document.getElementById("d-delete");
    if (delBtn) {
        delBtn.addEventListener("click", () => deleteConv(window.CHAT_ID));
    }
    connectSSE((ev) => {
        if (!ev.chat_id || ev.chat_id === window.CHAT_ID) {
            loadConvDetail();
            loadConvHistory();
        }
        refreshStats();
    });
}

// ── 启动 ──────────────────────────────────────────
document.addEventListener("DOMContentLoaded", () => {
    if (window.PAGE === "dashboard") initDashboard();
    else if (window.PAGE === "conversation") initConversation();
});
