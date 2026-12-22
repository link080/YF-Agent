"use strict";

const $ = id => document.getElementById(id);
const chat = new URLSearchParams(location.search).get("chat");
const sources = {model:"模型措辞", local:"本地 Qwen", fallback:"备用文案", direct:"直接回复", silent:"静默接管"};
const ratings = {good:"有用",bad:"有误",corrected:"已修正"};
const intent = value => ({info_update:"补充订房信息", no_reply:"取消预订", confirm_booking:"确认预订"})[value] || value;
const waitNodes = new Set(["排队","合并消息","等待连续补充","模拟输入延迟"]);
const bad = t => ["bad","corrected"].includes(t.rating);
const failed = step => step.error || step.info.失败 || step.info.回退 || step.info.拒绝原因 || step.info.失败类型;
const format = n => n >= 1000 ? (n/1000).toFixed(2)+" 秒" : n < 0.1 ? "<0.1 ms" : n.toFixed(1)+" ms";
const average = a => a.reduce((x,y)=>x+y,0)/a.length;
const percentile = a => [...a].sort((x,y)=>x-y)[Math.ceil(a.length*0.95)-1];
const timestamp = t => new Date(t.started*1000).toLocaleString("zh-CN",{hour12:false});
const infoText = info => Object.entries(info).filter(([,v])=>v!=null).map(([k,v])=>
    k+" "+(typeof v==="object" ? infoText(v) || "无" : k==="意图" ? intent(v) : v)).join(" · ");
let data = [], selected, more = false, busy = false;

function add(parent, tag, text, cls) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (cls) el.className = cls;
    parent.append(el);
    return el;
}
function included(t) {
    switch ($("filter").value) {
        case "all": return true;
        case "bad": return bad(t);
        case "rated": return !!t.rating;
        case "flagged": return !!t.issue_node;
        case "manual": return !!t.handoff;
        case "failure": return !!t.error || t.outcome==="已中断" || t.steps.some(failed);
        default: return t.source===$("filter").value;
    }
}
function summarize(turns) {
    const groups = new Map();
    for (const t of turns) {
        const byName = new Map();
        for (const s of t.steps) byName.set(s.name,(byName.get(s.name)||0)+s.ms);
        for (const [name,duration] of byName) {
            if (!groups.has(name)) groups.set(name,{ms:[],good:0,bad:0,flagged:0});
            const group = groups.get(name);
            group.ms.push(duration);
            group.flagged += Number(t.issue_node===name);
            group.good += Number(t.rating==="good");
            group.bad += Number(bad(t));
        }
    }
    const total = turns.map(t=>t.total_ms);
    const stats = $("stats");
    stats.replaceChildren();
    for (const [label,value] of [
        ["平均全程耗时",format(average(total))],
        ["全程 P95",format(percentile(total))],
        ["平均合并等待",format(average(turns.map(t=>t.merge_ms)))],
        ["有误或修正 / 已评价",turns.filter(bad).length+" / "+turns.filter(t=>t.rating).length]
    ]) add(add(stats,"div",label),"strong",value);
    const tbody = $("aggregate");
    tbody.replaceChildren();
    for (const [name,g] of [...groups].sort((a,b)=>average(b[1].ms)-average(a[1].ms))) {
        const row = add(tbody,"tr");
        for (const v of [name,g.ms.length,format(average(g.ms)),format(percentile(g.ms)),g.good,g.bad,g.flagged]) add(row,"td",v);
    }
}
function show(t) {
    selected = t;
    for (const btn of $("rounds").children) btn.setAttribute("aria-pressed",String(Number(btn.dataset.id)===t.id));
    $("heading").textContent = "#"+t.id+" · "+timestamp(t);
    $("conversation").href = "/conv/"+encodeURIComponent(t.chat_id);
    const dialogue = $("dialogue");
    dialogue.replaceChildren();
    function line(who, content) {
        const row = add(dialogue,"div",null,"line");
        add(row,"b",who);
        add(row,"span",content);
    }
    for (const m of t.messages) line("买家",m);
    if (t.reply != null) line("客服",t.reply);
    else line("后台",t.handoff || t.error || t.outcome);
    $("feedback").hidden = !t.reply_id;
    $("rating-status").textContent = ratings[t.rating] || "未评价";
    for (const b of $("feedback").querySelectorAll("button")) b.setAttribute("aria-pressed",String(b.dataset.rate===t.rating));
    $("correction").hidden = !t.correction;
    $("correction").textContent = "建议回复　"+(t.correction || "");
    $("node").replaceChildren(new Option("未标注",""));
    for (const n of new Set(t.steps.map(s=>s.name))) $("node").add(new Option(n,n));
    $("node").value=t.issue_node||"";
    $("note").value=t.issue_note||"";
    $("saved").textContent="";
    $("total").textContent = "全程 "+format(t.total_ms);
    const work = t.steps.filter(s=>!s.depth && !waitNodes.has(s.name)).sort((a,b)=>b.ms-a.ms)[0];
    $("timing").textContent = [
        t.mode,t.outcome,intent(t.intent),t.task,sources[t.source],
        "末条消息后 "+format(Math.max(0,t.total_ms-t.last_ms)),
        work && "最慢处理节点 "+work.name+" "+format(work.ms)
    ].filter(Boolean).join(" · ");
    const steps = $("steps");
    steps.replaceChildren();
    for (const s of t.steps) {
        const cls = ["step",s.depth && "child",failed(s) && "warn",waitNodes.has(s.name) && "wait"].filter(Boolean).join(" ");
        const row = add(steps,"div",null,cls);
        add(row,"span",s.name);
        const bar = add(add(row,"div",null,"track"),"i");
        bar.style.left = Math.min(99.5,100*s.start/Math.max(t.total_ms,0.01))+"%";
        bar.style.width = 100*s.ms/Math.max(t.total_ms,0.01)+"%";
        add(row,"time",format(s.ms));
        const desc = [s.error, infoText(s.info)].filter(Boolean).join(" · ");
        if (desc) add(row,"small",desc);
    }
    const changes = $("changes");
    changes.replaceChildren();
    if (!t.after) {
        add(changes,"p","本轮未写入新的订房条件。");
        return;
    }
    for (const k of new Set([...Object.keys(t.before),...Object.keys(t.after)])) {
        const row = add(changes,"div");
        add(row,"b",k);
        add(row,"span",t.before[k]===t.after[k] ? t.before[k]+"（未变）" : (t.before[k]||"—")+" → "+(t.after[k]||"—"));
    }
    if (!changes.children.length) add(changes,"p","本轮没有订房字段。");
}
function render() {
    const turns = data.filter(included);
    $("range").textContent = (chat ? "当前会话" : "全部会话")+" · 显示 "+turns.length+" / 已载入 "+data.length+" 轮";
    $("more").hidden = !more;
    $("export").disabled = !turns.length;
    $("summary").hidden = $("workspace").hidden = !turns.length;
    $("status").textContent = !data.length ? "暂无记录。新消息处理完成后，点击刷新查看检查点。" :
        !turns.length ? "已载入的轮次中没有符合条件的记录。" : "";
    if (!turns.length) return;
    summarize(turns);
    const list = $("rounds");
    list.replaceChildren();
    for (const t of turns) {
        const btn = add(list,"button");
        btn.dataset.id = t.id;
        add(btn,"span","#"+t.id+" · "+timestamp(t)+" · "+format(t.total_ms));
        add(btn,"strong",t.messages.join(" / ") || "未记录消息");
        add(btn,"span",[t.task||intent(t.intent),t.handoff ? "静默接管" : sources[t.source] || t.outcome,ratings[t.rating],t.issue_node].filter(Boolean).join(" · "));
        btn.onclick = ()=>show(t);
    }
    show(turns.find(t=>t.id===selected?.id) || turns[0]);
}
async function load(older=false) {
    if (busy) return;
    busy = true;
    $("more").disabled = $("refresh").disabled = true;
    try {
        const q = new URLSearchParams();
        if (chat) q.set("chat",chat);
        if (older && data.length) q.set("before",data.at(-1).id);
        const response = await fetch("/api/traces?"+q);
        if (!response.ok) throw new Error();
        const result = await response.json();
        if (!older) selected=null;
        data = older ? data.concat(result.turns) : result.turns;
        more=result.more;
        render();
    } catch {
        $("status").textContent = "暂时无法加载回复记录，请刷新重试。";
    } finally {
        busy = false;
        $("more").disabled = $("refresh").disabled = false;
    }
}
$("feedback").onclick = async e => {
    const rating = e.target.dataset.rate;
    const t = selected;
    if (!rating || !t?.reply_id || busy) return;
    const correction = rating==="corrected" ? prompt("填写建议回复，仅保存反馈，不发送给客户",t.correction||"") : "";
    if (correction===null) return;
    busy = true;
    try {
        const res=await fetch("/api/conversations/"+encodeURIComponent(t.chat_id)+"/feedback/"+t.reply_id,{
            method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({rating,correction})
        });
        if (!res.ok) throw new Error();
        Object.assign(t,{rating,correction});
        render();
    } catch {
        $("rating-status").textContent = "未保存，请检查修正文本后重试。";
    } finally { busy=false; }
};
$("issue").onsubmit = async e => {
    e.preventDefault();
    if (busy || !selected) return;
    const t = selected, node = $("node").value, note = $("note").value.trim();
    if (!node && note && !t.issue_node) {
        $("saved").textContent = "请先选择问题节点。";
        return;
    }
    busy = true;
    try {
        const r = await fetch("/api/traces/"+t.id+"/issue", {
            method:"POST", headers:{"Content-Type":"application/json"},body:JSON.stringify({node,note})
        });
        if (!r.ok) throw new Error();
        t.issue_node=node;
        t.issue_note=node ? note : "";
        render();
        if (t===selected) $("saved").textContent = node ? "已保存" : "已清除";
    } catch {
        $("saved").textContent = "未能保存，请刷新重试。";
    } finally { busy=false; }
};
$("scope").hidden = !chat;
$("export").onclick = () => {
    const include = $("include-text").checked;
    const rows = data.filter(included).map(t => {
        const {chat_id,messages,reply,correction,issue_note,...metrics} = t;
        return include ? {...metrics,messages,reply,correction,issue_note} : metrics;
    });
    const blob = new Blob([JSON.stringify(rows,null,2)],{type:"application/json"});
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "回复分析-"+Date.now()+".json";
    link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),1000);
};
$("refresh").onclick = ()=>load();
$("more").onclick = ()=>load(true);
$("filter").onchange = render;
load();
