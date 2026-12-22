"use strict";

const $ = id => document.getElementById(id);
const draft = $("draft");
const feed = $("feed");
const composer = $("composer");
const log = $("messages");
const labels = {hotel_name:"酒店", room_type:"房型", check_in:"入住", check_out:"离店", nights:"晚数", room_count:"间数", guest_count:"人数"};
const stages = {active:"对话中", collecting:"补充信息", review_image:"待核对", choose_hotel:"选择门店",
    choose_room:"选择房型", quoted:"已报价", awaiting_final:"待确认", pending_manual:"待人工处理",
    manual:"已转人工", cancelled:"已取消"};
const sources = {model:"模型生成", local:"本地 Qwen", fallback:"备用文案", direct:"直接回复", silent:"未发送回复"};
const intents = {info_update:"补充订房信息", no_reply:"取消预订", confirm_booking:"确认预订"};
const photos = new Map();
let chat = "", timer, revision = 0, posting = false, online = false, file = null;

function controls() {
    $("send").disabled = posting || !online || (!file && !draft.value.trim());
    $("reset").disabled = !online || posting;
    $("choose").disabled = $("remove").disabled = draft.readOnly = posting;
}
function resize() {
    draft.style.height = "auto";
    draft.style.height = draft.scrollHeight + "px";
    controls();
}
function attach(next) {
    if (posting) return;
    $("error").textContent = "";
    if (next && (!["image/jpeg","image/png","image/webp"].includes(next.type) ||
            !next.size || next.size > 8 * 1024 * 1024)) {
        $("error").textContent = "未添加图片。请选择 8 MiB 以内的 PNG、JPG 或 WebP 截图。";
        return;
    }
    if (file) URL.revokeObjectURL($("preview").src);
    file = next;
    $("attachment").hidden = !file;
    if (file) $("preview").src = URL.createObjectURL(file);
    else $("preview").removeAttribute("src");
    controls();
    draft.focus();
}
function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
}
function message(m) {
    if (m.role === "notice") return element("p", "notice", m.text);
    const buyer = m.role === "user";
    const row = element("div", "row " + m.role);
    const content = element("div", "content");
    const avatar = buyer ? element("div", "avatar", "我") : document.querySelector(".chat-head .avatar").cloneNode(true);
    avatar.setAttribute("aria-hidden", "true");
    const bubble = element("div", "bubble");
    if (m.image) {
        if (photos.has(m.id)) {
            const button = element("button");
            const img = element("img");
            img.alt = "放大查看订房截图";
            img.src = photos.get(m.id);
            button.append(img);
            button.onclick = () => {
                $("viewer").querySelector("img").src = img.src;
                $("viewer").showModal();
            };
            bubble.append(button);
        } else {
            bubble.append(element("span", "", "[图片]"));
        }
    }
    if (m.text) bubble.append(element("p", "", m.text));
    content.append(element("div", "byline", (buyer ? "买家" : "酒店预订客服") + " · " + m.time), bubble);
    row.append(avatar, content);
    return row;
}
function rows(id, values) {
    const list = $(id);
    for (const [key, value] of Object.entries(values)) {
        let item = list.querySelector('[data-key="' + key + '"]');
        if (!item) {
            item = element("dd");
            item.dataset.key = key;
            list.append(element("dt", "", key), item);
        }
        const text = String(value ?? "");
        if (item.textContent !== text) item.textContent = text;
    }
}
function inspect(d) {
    $("stage").textContent = stages[d.stage] || "待填写";
    $("stage").classList.toggle("active", !!d.stage);
    $("warning").hidden = !d.handoff;
    $("warning").textContent = d.handoff ? "后台已接管 · " + d.handoff : "";
    const fields = {...d.fields};
    const nights = (Date.parse(fields.check_out) - Date.parse(fields.check_in)) / 86400000;
    if (Number.isInteger(nights) && nights > 0) fields.nights = String(nights);
    rows("fields", Object.fromEntries(Object.entries(labels).map(([key,label]) => [label,fields[key]])));
    rows("metrics", {
        "意图识别":intents[d.intent] || d.intent, "回复措辞":sources[d.source],
        "本轮消息":d.batch ? d.batch + " 条" : "",
        "处理耗时":d.elapsed == null ? "" : d.elapsed + " 秒"
    });
    $("recognition").textContent = d.ocr
        ? Object.entries(labels).filter(([key]) => d.ocr[key]).map(([key,label]) => label + " " + d.ocr[key]).join("，") || "未识别出订房信息"
        : "尚未收到截图";
}
function render(state, sentFile) {
    online = true;
    const changed = state.chat !== chat;
    const follow = changed || posting || atBottom;
    if (changed) {
        chat = state.chat;
        $("trace-link").href = "/traces?chat=" + encodeURIComponent(chat);
        log.replaceChildren();
        for (const url of photos.values()) URL.revokeObjectURL(url);
        photos.clear();
    }
    const messages = state.messages;
    if (sentFile) photos.set(messages.at(-1).id, URL.createObjectURL(sentFile));
    const first = messages[0]?.id || 0;
    while (log.firstChild && Number(log.firstChild.dataset.id) < first) {
        const id = Number(log.firstChild.dataset.id);
        if (photos.has(id)) URL.revokeObjectURL(photos.get(id));
        photos.delete(id);
        log.firstChild.remove();
    }
    $("welcome").hidden = !!messages.length;
    const last = Number(log.lastChild?.dataset.id || 0);
    for (const m of messages) {
        if (m.id <= last) continue;
        const row = message(m);
        row.dataset.id = m.id;
        log.append(row);
        const img = row.querySelector("img");
        if (img && follow) img.onload = () => { feed.scrollTop = feed.scrollHeight; };
    }
    const status = state.phase || "在线";
    if ($("status").textContent !== status) $("status").textContent = status;
    $("status").classList.add("online");
    $("typing").hidden = !state.phase;
    $("typing").querySelector("span").textContent = state.phase;
    const timing = state.window ? "文字 " + state.window + " 秒 · 图片 " + state.image_window + " 秒" : "逐条处理";
    $("window").textContent = timing;
    $("window").title = "修改合并设置，每批最多 " + state.max_seconds + " 秒或 " + state.max_messages + " 条";
    inspect(state.details);
    if (follow) scrollToLatest();
    controls();
    clearTimeout(timer);
    timer = setTimeout(poll, state.phase ? 400 : 2500);
}
async function request(action, data) {
    const options = {cache:"no-store", signal:AbortSignal.timeout(10000)};
    if (data) Object.assign(options, {method:"POST", body:data, headers:{"X-Chat-Simulation":"1"}});
    const response = await fetch("/api/simulation/" + action, options);
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "请求失败，请重试。");
    return result;
}
async function poll() {
    if (posting) return;
    const token = ++revision;
    try {
        const result = await request("state");
        if (revision === token) render(result);
    } catch {
        if (revision !== token) return;
        online = false;
        $("status").classList.remove("online");
        $("status").textContent = "连接中断，正在重连";
        $("typing").hidden = true;
        controls();
        timer = setTimeout(poll, 2500);
    }
}
async function post(action) {
    if (posting || !online) return;
    posting = true;
    revision++;
    clearTimeout(timer);
    controls();
    const data = new FormData();
    data.set("chat", chat);
    const sending = action === "message";
    if (sending) {
        data.set("text", draft.value.trim());
        if (file) data.set("image", file);
    }
    try {
        const result = await request(action, data);
        render(sending ? result.state : result, sending && file);
        posting = false;
        draft.value = "";
        attach(null);
        resize();
        scrollToLatest();
    } catch (err) {
        $("error").textContent = err instanceof TypeError || err.name === "TimeoutError"
            ? "连接异常，请先核对聊天记录再重试。" : err.message;
        timer = setTimeout(poll, 300);
    } finally {
        posting = false;
        controls();
    }
}

let atBottom = true;
function scrollToLatest() {
    atBottom = true;
    feed.scrollTop = feed.scrollHeight;
}
feed.onscroll = () => { atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 35; };
new ResizeObserver(() => { if (atBottom) scrollToLatest(); }).observe(feed);
draft.oninput = resize;
draft.onkeydown = e => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        if (!e.repeat) composer.requestSubmit();
    }
};
composer.onsubmit = e => {
    e.preventDefault();
    if (!$("send").disabled) post("message");
};
$("reset").onclick = () => post("new");
$("choose").onclick = () => $("upload").click();
$("upload").onchange = e => {
    if (e.target.files.length) attach(e.target.files[0]);
    e.target.value = "";
};
$("remove").onclick = () => attach(null);
$("suggestions").onclick = e => {
    if (e.target.tagName === "BUTTON" && !posting) {
        draft.value = e.target.textContent;
        resize();
        draft.focus();
    }
};
document.onpaste = e => {
    if (e.clipboardData.files.length) {
        e.preventDefault();
        attach(e.clipboardData.files[0]);
    }
};
document.ondragover = e => {
    if (e.dataTransfer.types.includes("Files")) {
        e.preventDefault();
        $("drop").hidden = false;
    }
};
document.ondragleave = e => { if (!e.relatedTarget) $("drop").hidden = true; };
document.ondrop = e => {
    e.preventDefault();
    $("drop").hidden = true;
    if (e.dataTransfer.files.length) attach(e.dataTransfer.files[0]);
};
$("inspect").onclick = () => {
    $("details").append($("info"));
    $("details").showModal();
};
$("details").onclose = () => $("side").append($("info"));
$("viewer").onclose = () => $("viewer").querySelector("img").removeAttribute("src");
for (const dialog of document.querySelectorAll("dialog")) {
    dialog.querySelector("button").onclick = () => dialog.close();
    dialog.onclick = e => { if (e.target === dialog) dialog.close(); };
}
resize();
poll();
