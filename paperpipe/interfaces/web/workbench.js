"use strict";
const $ = (id) => document.getElementById(id);
const views = ["library", "discover", "attention", "subscriptions", "settings"];
const state = {view:"library", jobs:[], challenges:[], job:"", archiveKey:"", topicKey:"", page:0, query:"", paper:"", opener:null, topics:[], runs:[]};
const narrow = matchMedia("(max-width: 820px)");
const iconPaths = {
  brand:'<rect x="4" y="7" width="13" height="15" rx="2"/><path d="M8 4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v13M8 12h5m-5 4h5"/>',
  paper:'<path d="M6 3h8l4 4v14H6zM14 3v5h4M9 12h6m-6 4h6"/>',
  compass:'<circle cx="12" cy="12" r="9"/><path d="m15 9-2 4-4 2 2-4z"/>',
  check:'<rect x="4" y="5" width="16" height="14" rx="3"/><path d="m8 12 3 3 5-6"/>',
  bell:'<path d="M18 9a6 6 0 0 0-12 0c0 5-2 5-2 7h16c0-2-2-2-2-7m-8 10a2 2 0 0 0 4 0"/>',
  settings:'<circle cx="12" cy="12" r="3"/><path d="M10 3h4l1 3 3 1 3 2-1 3 1 3-3 2-3 1-1 3h-4l-1-3-3-1-3-2 1-3-1-3 3-2 3-1z"/>',
  link:'<path d="m10 13 4-4m-5 7-2 2a3 3 0 0 1-4-4l4-4a3 3 0 0 1 4 0m2-2 2-2a3 3 0 0 1 4 4l-4 4a3 3 0 0 1-4 0"/>',
  search:'<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/>',
  close:'<path d="m6 6 12 12M6 18 18 6"/>',
  next:'<path d="m9 5 7 7-7 7"/>',
};
const icon = (key) => '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">'+iconPaths[key]+'</svg>';
document.querySelectorAll("[data-icon]").forEach((el) => { el.innerHTML=icon(el.dataset.icon); });
function h(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
const enc = encodeURIComponent;
const text = (el, content) => { el.textContent=content; };
const labels = {
  queued:["已加入队列","active"], working:["正在处理","active"], paused:["已暂停",""],
  waiting:["等待自动继续",""], attention:["需要你处理","warn"], done:["任务已结束",""],
  failed:["未获取全文",""], cancelled:["已结束",""], archived:["已归档","good"], needs_human_auth:["需要机构登录","warn"],
  deferred_window:["等待机构服务开放",""], no_entitlement:["机构未订阅",""],
  external_blocked:["来源暂不可用",""], screened_out:["未通过筛选",""], unverified:["等级未核验",""], outside_rank:["未达到等级条件",""],
  discovered:["已收录题录",""], downloading:["正在获取","active"],
};
const pill = (status) => {
  const [name, tone] = labels[status] || ["待核对",""];
  return '<span class="pill '+tone+'" data-status="'+h(status)+'">'+name+'</span>';
};
function stamp(raw) {
  if (!raw) return "";
  const date = new Date(raw);
  return Number.isFinite(date.getTime()) ?
    new Intl.DateTimeFormat("zh-CN",{month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"}).format(date) : "";
}
function announce(message) { text($("feedback"),message); }
function alertMessage(message="") {
  text($("error"),message);
  $("error").hidden=!message;
  if (message) announce(message);
}
async function api(path, opt={}) {
  const response = await fetch(path,opt);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "请求未完成，请稍后重试。");
  }
  return response.json();
}
const post = (path, body={}) => api(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
function setTheme(mode) {
  $("theme").value=mode;
  if (mode==="system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme=mode;
}
try { setTheme(localStorage.getItem("paperpipe-theme") || "system"); } catch (_) { setTheme("system"); }
$("theme").addEventListener("change",(event) => {
  const value=event.target.value;
  setTheme(value);
  try { localStorage.setItem("paperpipe-theme",value); } catch (_) {}
});
function goto(view, {focus=true, hash=true}={}) {
  if (!views.includes(view)) view="library";
  closeDetail(false);
  alertMessage();
  state.view=view;
  for (const name of views) $("view-"+name).hidden=name!==view;
  document.querySelectorAll(".rail [data-view]").forEach((btn) => {
    if (btn.dataset.view===view) btn.setAttribute("aria-current","page");
    else btn.removeAttribute("aria-current");
  });
  if (hash && location.hash!=="#"+view) history.replaceState(null,"","#"+view);
  if (focus) { window.scrollTo(0,0); $("main").focus({preventScroll:true}); }
  if (view==="library") loadLibrary();
  if (view==="subscriptions") loadTopics();
  if (view!=="settings") paintJobs();
}
window.addEventListener("hashchange",() => goto(location.hash.slice(1),{hash:false}));
document.querySelector(".skip").addEventListener("click",ev=>{ev.preventDefault();$("main").focus();});
function controlButton(id, op, name, arg="") {
  return '<button type="button" data-control="'+h(op)+'" data-job-id="'+h(id)+'" data-choice="'+h(arg)+'">'+h(name)+'</button>';
}
function workMeta(job) {
  if (job.next_at) return "已安排重试 · "+stamp(job.next_at);
  if (job.kind==="subscribe" && job.state==="done") return "已建立订阅";
  if (job.state==="done") return (job.kind==="discover" ? "题录 "+job.metadata_count+" 篇 · 等级合格 "+job.qualified_count+" 篇 · " : "")+"归档 "+job.archived_count+" 篇";
  return stamp(job.created_at);
}
function formatReason(result) {
  const reasons = {
    no_entitlement:"机构没有订阅此论文的全文。题录已保留。",
    external_blocked:"当前来源不能提供全文。题录已保留。",
    deferred_window:"机构通道暂未开放，系统已安排重试。",
    needs_human_auth:"请在机构页面完成登录，PaperPipe 会核验后继续。",
    failed:"没有获取到可用 PDF。题录已保留。",
  };
  return reasons[result.status]||"";
}
function resultRow(result, jobId) {
  const evidence=result.evidence;
  let evidenceHtml="";
  if (evidence) {
    let url="";
    try { const u=new URL(evidence.url); if (u.protocol==="https:") url=u.href; } catch (_) {}
    const basis=h(evidence.source+" · "+evidence.version+" · "+evidence.venue+" "+evidence.rank);
    evidenceHtml='<details><summary>查看等级依据</summary><p class="meta">'+(url ? '<a rel="noopener noreferrer" target="_blank" href="'+h(url)+'">'+basis+'</a>' : basis)+'</p></details>';
  }
  const name=h(result.title);
  const title=result.status==="archived" ? '<button class="text-button title" type="button" data-paper="'+h(result.canonical_id)+'">'+name+'</button>' : '<p class="title">'+name+'</p>';
  return '<div class="row" data-stable="'+h(result.canonical_id)+'"><div>'+title+'<p class="meta">'+h([result.venue,result.year,formatReason(result) || result.reason].filter(Boolean).join(" · "))+'</p>'+evidenceHtml+'</div><div class="tools">'+pill(result.status)+(result.status==="needs_human_auth"&&jobId?authButtons(jobId, result):"")+'</div></div>';
}
function authButtons(id, result) {
  const login=controlButton(id,"login",(result.channel||"").startsWith("webvpn")?"打开 WebVPN 登录":"打开机构登录");
  return login+controlButton(id,"check_login","已登录，检查并继续");
}
function jobRow(job) {
  const lead=job.results[0]?.title || job.input;
  const active=["queued","working","waiting"].includes(job.state);
  let jump="";
  if (job.kind==="discover"||job.attention_count) {
    jump='<button class="text-button" type="button" data-job="'+h(job.id)+'">查看任务</button>';
  } else if (job.results[0]?.status==="archived") {
    jump='<button class="text-button" type="button" data-paper="'+h(job.results[0].canonical_id)+'">查看文献</button>';
  }
  return '<div class="row" data-stable="'+h(job.id)+'"><div><p class="title">'+h(lead)+'</p><p class="meta">'+h(job.note||workMeta(job))+'</p></div><div class="tools">'+pill(job.state==="done" && job.kind==="fetch" ? (job.results[0]?.status||"done") : job.state)+jump+(active?controlButton(job.id,"pause","暂停"):"")+(job.state==="paused"?controlButton(job.id,"resume","恢复"):"")+'</div></div>';
}
function updatePanel(id, html) {
  const node=$(id);
  if (node.dataset.markup===html) return;
  const key = (el) => [el.closest("[data-stable]")?.dataset.stable||"",
    el.id||el.dataset.paper||el.dataset.job||el.dataset.control||el.dataset.editTopic||
    el.dataset.subscribe||el.dataset.toggleTopic||el.dataset.runTopic||el.name||el.getAttribute("href")||el.textContent.trim(),
    el.dataset.jobId||el.dataset.choice||"",el.tagName].join("|");
  const open = new Set([...node.querySelectorAll("details[open] summary")].map(key));
  const oldStatus = new Map([...node.querySelectorAll("[data-status]")].map(el=>
    [el.closest("[data-stable]")?.dataset.stable,el.dataset.status]));
  const input = new Map([...node.querySelectorAll("input,textarea")].filter(el=>el.value!==el.defaultValue).map(el=>[key(el),el.value]));
  const focused=document.activeElement;
  const focusKey=focused&&node.contains(focused)?key(focused):"";
  const anchor=window.scrollY>0?[...node.querySelectorAll("[data-stable]")].find(el=>{
    const rect=el.getBoundingClientRect();
    return rect.bottom>0&&rect.top<window.innerHeight;
  }):null;
  const anchorKey=anchor?.dataset.stable;
  const top=anchor?.getBoundingClientRect().top;
  node.dataset.markup=html;
  node.innerHTML=html;
  for (const el of node.querySelectorAll("[data-status]")) {
    const item=el.closest("[data-stable]")?.dataset.stable;
    if(item && oldStatus.has(item) && oldStatus.get(item)!==el.dataset.status)el.classList.add("status-change");
  }
  for (const el of node.querySelectorAll("details summary")) {
    if (open.has(key(el))) el.parentElement.open=true;
  }
  for (const el of node.querySelectorAll("input,textarea")) if(input.has(key(el)))el.value=input.get(key(el));
  if(anchorKey) {
    const next=[...node.querySelectorAll("[data-stable]")].find(el=>el.dataset.stable===anchorKey);
    if(next && top!==undefined) window.scrollBy(0,next.getBoundingClientRect().top-top);
  }
  if (focusKey) {
    const target=[...node.querySelectorAll("button,summary,input,textarea,a")].find(el=>key(el)===focusKey);
    if (target) target.focus({preventScroll:true});
    else {
      const fallback = node.querySelector("button");
      if (fallback) fallback.focus({preventScroll:true});
      else { node.tabIndex=-1; node.focus({preventScroll:true}); }
    }
  }
}
function alternatives(job) {
  if (!job.needs_choice) return "";
  const cancel=controlButton(job.id,"cancel","结束这次任务");
  if (!job.alternatives.length) return '<form class="intake" data-clarify="'+h(job.id)+'" data-stable="'+h(job.id)+'-clarification"><label class="sr-only" for="clarify-'+h(job.id)+'">补充研究范围</label><input id="clarify-'+h(job.id)+'" name="detail" placeholder="补充研究范围" required maxlength="500"><button class="primary" type="submit">继续查找</button>'+cancel+'</form>';
  return '<section class="status-group" data-group="attention"><h3>请选择要获取的论文</h3><div class="lines">'+job.alternatives.map((r)=>'<div class="row" data-stable="'+h(r.canonical_id)+'"><div><p class="title">'+h(r.title)+'</p><p class="meta">'+h([r.venue,r.year,r.authors.join("、")].filter(Boolean).join(" · "))+'</p></div>'+controlButton(job.id,"choose","获取此篇",r.canonical_id)+'</div>').join("")+'</div><div>'+cancel+'</div></section>';
}
function paintJobs() {
  const jobs=state.jobs;
  const known=new Set(jobs.flatMap(j=>j.results.flatMap(r=>[r.identifier,r.canonical_id])));
  const legacy=state.challenges.filter(r=>!known.has(r.identifier)&&!jobs.some(j=>j.id==="auth-"+r.id));
  const uniqueLegacy=[...new Map(legacy.map(r=>[r.channel+":"+r.identifier,r])).values()];
  const count=jobs.reduce((total,j)=>total+j.attention_count,0)+uniqueLegacy.length;
  text($("attention-count"),count);
  $("attention-count").hidden=!count;
  if (state.view==="library") {
    updatePanel("fetch-jobs",jobs.filter(j=>j.kind==="fetch").slice(0,3).map(jobRow).join(""));
  } else if (state.view==="subscriptions") {
    updatePanel("topic-jobs",jobs.filter(j=>j.kind==="subscribe" && (j.state!=="done"||j.note)).slice(0,3).map(jobRow).join(""));
  } else if (state.view==="discover") {
    const history=jobs.filter(j=>j.kind==="discover");
    const selected=history.find(j=>j.id===state.job) || history[0];
    updatePanel("discover-jobs",history.length?history.map(jobRow).join(""):'<p class="empty">还没有发现任务。</p>');
    if (!selected) { updatePanel("discovery-results",""); return; }
    const verified=selected.results.filter(r=>!["unverified","outside_rank"].includes(r.status));
    const unknown=selected.results.filter(r=>["unverified","outside_rank"].includes(r.status));
    const plan=selected.plan;
    const active=["queued","working","waiting"].includes(selected.state);
    const status=selected.state==="done" ? workMeta(selected) : labels[selected.state]?.[0] || "已加入队列";
    let html=plan ? '<div class="scope"><h3>本次检索范围</h3><span class="pill active">'+h(plan.scope)+'</span><button class="text-button" type="button" id="refine" data-input="'+h(selected.input)+'">调整范围</button><details class="meta"><summary>查看检索词与来源</summary><p>'+h(plan.queries.join(" · "))+'</p><p>'+h(plan.sources.join(" · "))+'</p></details></div>' : "";
    html+='<div class="progress-line" data-stable="'+h(selected.id)+'-progress"><span role="status" data-status="'+h(selected.state)+'">'+h(status)+(selected.next_at?' · '+h(stamp(selected.next_at)):'')+'</span>'+(active?controlButton(selected.id,"pause","暂停"):"")+(selected.state==="paused"?controlButton(selected.id,"resume","恢复"):"")+'</div>';
    if (selected.note) html+='<p class="notice">'+h(selected.note)+'</p>';
    if (Number.isInteger(selected.rank_coverage)) html+='<details class="meta"><summary>等级目录覆盖</summary><p>此学科可核验目录含 '+h(selected.rank_coverage)+' 项入选期刊或会议。目录外的论文单列。</p></details>';
    if (selected.needs_choice) html+=alternatives(selected);
    if (verified.length) html+='<section><h2>已核验的顶刊顶会 · '+verified.length+'</h2><div class="lines">'+verified.map(r=>resultRow(r,selected.id)).join("")+'</div></section>';
    if (unknown.length) html+='<section><h2>其他相关论文</h2><div class="lines">'+unknown.map(r=>resultRow(r,selected.id)).join("")+'</div></section>';
    if (selected.rank_policy?.length && !selected.needs_choice) html+='<div><button type="button" data-subscribe="'+h(selected.id)+'">保存为订阅</button></div>';
    updatePanel("discovery-results",html);
  } else if (state.view==="attention") {
    let html="";
    const groups=[
      ["attention","需要你确认",jobs.filter(j=>j.attention_count)],
      ["working","自动处理中",jobs.filter(j=>["queued","working","waiting","paused"].includes(j.state)&&!j.attention_count)],
      ["missing","未获取全文",jobs.filter(j=>j.state==="failed"||j.results.some(r=>["no_entitlement","external_blocked","failed"].includes(r.status)))],
    ];
    for (const [key, title, selected] of groups) {
      if (!selected.length && !(key==="attention"&&uniqueLegacy.length)) continue;
      html+='<section class="status-group" data-group="'+key+'"><h2>'+title+'</h2><div class="lines">'+selected.map(j=>{
        if (key==="attention") return j.needs_choice ? jobRow(j)+alternatives(j):
          j.results.filter(r=>r.status==="needs_human_auth").map(r=>resultRow(r,j.id)).join("");
        if (key==="missing"&&j.state!=="failed") return j.results.filter(r=>["no_entitlement","external_blocked","failed"].includes(r.status)).map(r=>resultRow(r,j.id)).join("");
        return jobRow(j);
      }).join("")+(key==="attention"?uniqueLegacy.map(t=>'<div class="row" data-stable="'+h(t.id)+'"><div><h3>'+h(t.identifier)+'</h3><p class="meta">'+h(t.publisher||t.channel)+' · 需要机构登录</p></div><button type="button" data-adopt-auth="'+h(t.id)+'">继续获取</button></div>').join(""):"")+'</div></section>';
    }
    updatePanel("task-groups",html||'<p class="empty">目前没有需要处理的任务。</p>');
  }
}
let polling=false;
let jobRevision=0;
async function loadJobs() {
  if (polling) return;
  polling=true;
  const revision=jobRevision;
  try {
    const data=await api("/api/workbench/jobs");
    if (revision!==jobRevision) return;
    state.jobs=data.jobs;
    state.challenges=data.challenges||[];
    paintJobs();
    const archiveKey=data.jobs.filter(j=>j.archived_count).map(j=>j.id+":"+j.archived_count).join("|");
    if (archiveKey!==state.archiveKey) {
      state.archiveKey=archiveKey;
      if (state.view==="library") loadLibrary();
    }
    const topicKey=data.jobs.filter(j=>j.topic_slug).map(j=>j.topic_slug).join("|");
    if (topicKey!==state.topicKey) {
      state.topicKey=topicKey;
      if(state.view==="subscriptions")loadTopics();
    }
  } catch(e) {
    if (state.view==="attention" || state.view==="discover") alertMessage(e.message);
  } finally { polling=false; }
}
async function submitJob(event, kind, input) {
  event.preventDefault();
  const button=event.submitter || event.currentTarget.querySelector('button[type=submit]');
  const value=input.value.trim();
  if (!value || button.disabled) return;
  button.disabled=true;
  alertMessage();
  try {
    const job=await post("/api/workbench/jobs",{kind,text:value});
    jobRevision++;
    state.jobs=[job,...state.jobs.filter(j=>j.id!==job.id)];
    if (kind==="discover") state.job=job.id;
    if (input.value.trim()===value) input.value="";
    paintJobs();
    announce("已加入队列");
  } catch(e) { alertMessage(e.message); }
  finally { button.disabled=false; }
}
$("paper-form").addEventListener("submit",e=>submitJob(e,"fetch",$("paper-input")));
$("discover-form").addEventListener("submit",e=>submitJob(e,"discover",$("discover-input")));
let libraryRequest;
async function loadLibrary() {
  libraryRequest?.abort();
  const controller=new AbortController();
  libraryRequest=controller;
  $("papers").setAttribute("aria-busy","true");
  try {
    const args=new URLSearchParams({limit:"51",offset:String(state.page*50)});
    if (state.query) args.set("q",state.query);
    const data=await api("/api/papers?"+args,{signal:controller.signal});
    if (controller.signal.aborted) return;
    $("page-prev").disabled=state.page===0;
    $("page-next").disabled=data.papers.length<=50;
    text($("page-label"),"第 "+(state.page+1)+" 页");
    const markup=data.papers.slice(0,50).map(p=>'<button type="button" class="row-button" data-paper="'+h(p.canonical_id)+'" aria-current="'+(p.canonical_id===state.paper)+'">'+icon("paper")+'<span class="row-main"><span class="title">'+h(p.title)+'</span><span class="meta">'+h([p.authors?.slice(0,3).join("、"),p.year,p.journal].filter(Boolean).join(" · "))+'</span></span>'+pill(p.status)+icon("next")+'</button>').join("");
    updatePanel("papers",markup||'<p class="empty">'+(state.query?"没有匹配的文献。":"还没有文献。获取一篇论文，或按研究方向开始发现。")+'</p>');
  } catch (e) {
    if (e.name!=="AbortError"&&state.view==="library") alertMessage(e.message);
  } finally {
    if (libraryRequest===controller) $("papers").setAttribute("aria-busy","false");
  }
}
$("search-form").addEventListener("submit",(e)=>{e.preventDefault();state.query=$("library-query").value.trim();state.page=0;loadLibrary();});
let typing;
$("library-query").addEventListener("input",()=>{clearTimeout(typing);typing=setTimeout(()=>{$("search-form").requestSubmit();},220);});
function paginate(delta) {
  state.page=Math.max(0,state.page+delta);
  $("page-label").scrollIntoView({block:"nearest"});
  loadLibrary();
}
$("page-prev").addEventListener("click",()=>paginate(-1));
$("page-next").addEventListener("click",()=>paginate(1));
let detailRequest;
let detailExit;
const reduceMotion=matchMedia("(prefers-reduced-motion: reduce)");
function syncDetail() {
  const block=narrow.matches && !$("detail").hidden && !$("detail").inert;
  $("main").inert=block;
  document.querySelector(".rail").inert=block;
  if (block) { $("detail").setAttribute("role","dialog");$("detail").setAttribute("aria-modal","true"); }
  else { $("detail").removeAttribute("role");$("detail").removeAttribute("aria-modal"); }
}
narrow.addEventListener("change",syncDetail);
function closeDetail(restore=true) {
  detailRequest?.abort();
  if ($("detail").hidden) return;
  if(detailExit&&restore)return;
  const pane=$("detail");
  detailExit?.cancel();
  detailExit=null;
  const id=state.paper;
  state.paper="";
  pane.inert=true;
  syncDetail();
  const finish=()=>{
    pane.hidden=true;
    pane.inert=false;
    $("workspace").classList.remove("detail-open");
    syncDetail();
  };
  if(!restore||reduceMotion.matches)finish();
  else {
    const mobile=narrow.matches;
    const move=mobile?"translateY(8px)":"translateX(-7px)";
    const exit=pane.animate([{opacity:getComputedStyle(pane).opacity,transform:getComputedStyle(pane).transform},{opacity:mobile?1:0,transform:move}],
      {duration:135,easing:"cubic-bezier(.4,0,.2,1)",fill:"forwards"});
    detailExit=exit;
    exit.finished.then(()=>{
      if(detailExit!==exit)return;
      detailExit=null;
      finish();
      exit.cancel();
    }).catch(()=>{});
  }
  document.querySelectorAll("#papers [aria-current=true]").forEach(el=>el.setAttribute("aria-current","false"));
  if (restore) {
    const replacement=[...document.querySelectorAll("[data-paper]")].find(el=>el.dataset.paper===id&&!el.closest("[hidden]"));
    (state.opener?.isConnected?state.opener:replacement||$("main")).focus({preventScroll:true});
  }
}
async function openDetail(id, opener) {
  detailRequest?.abort();
  detailExit?.cancel();
  detailExit=null;
  const controller=new AbortController();
  detailRequest=controller;
  state.paper=id;
  state.opener=opener;
  $("detail").hidden=false;
  $("detail").inert=false;
  $("workspace").classList.add("detail-open");
  syncDetail();
  document.querySelectorAll("#papers [data-paper]").forEach((el)=>el.setAttribute("aria-current",String(el.dataset.paper===id)));
  $("detail-body").innerHTML='<h2 id="detail-heading">正在读取文献</h2>';
  $("close-detail").focus({preventScroll:true});
  $("detail").scrollTop=0;
  try {
    const data=await api("/api/papers/"+enc(id),{signal:controller.signal});
    if (controller.signal.aborted || state.paper!==id) return;
    const p=data.paper;
    const route="/api/papers/"+enc(p.canonical_id);
    let links="";
    if (p.status==="archived"&&p.pdf_path) links='<a class="button primary" href="'+'/api/workbench/papers/'+enc(p.canonical_id)+'/pdf" target="_blank" rel="noopener">打开 PDF</a>';
    $("detail-body").innerHTML='<h2 id="detail-heading" class="stage-in">'+h(p.title)+'</h2><div class="meta">'+h([p.authors?.join("、"),p.year,p.journal].filter(Boolean).join(" · "))+'</div><div>'+pill(p.status)+'</div><div class="tools">'+links+'</div><div><h3>摘要</h3><p class="abstract">'+h(p.abstract||"暂无摘要。")+'</p></div><details><summary>导出与归档文件</summary><div class="tools">'+(p.md_path?'<a class="button" href="'+route+'/file/md">Markdown</a>':"")+["bibtex","ris","csl-json"].map(f=>'<a class="button" href="'+route+'/export?format='+f+'">'+f.toUpperCase()+'</a>').join("")+'</div>'+(data.bibtex?'<pre class="citation">'+h(data.bibtex)+'</pre>':"")+'</details><details><summary>获取记录</summary><p class="meta">'+h([p.doi,p.download_channel,p.error_code].filter(Boolean).join(" · ")||"暂无获取记录。")+'</p></details>';
  } catch (e) {
    if(e.name!=="AbortError") $("detail-body").innerHTML='<h2 id="detail-heading">未能打开文献</h2><p class="notice">'+h(e.message)+'</p>';
  }
}
$("close-detail").addEventListener("click",()=>closeDetail());
document.addEventListener("keydown",(event)=>{
  if (event.key==="Escape"&&!$("detail").hidden) {event.preventDefault();closeDetail();}
  if (event.key==="Tab"&&narrow.matches&&!$("detail").hidden&&!$("detail").inert) {
    const items=[...$("detail").querySelectorAll("button,a,summary")].filter(el=>el.getClientRects().length);
    if (!items.length) return;
    if (event.shiftKey&&document.activeElement===items[0]) {event.preventDefault();items.at(-1).focus();}
    else if(!event.shiftKey&&document.activeElement===items.at(-1)) {event.preventDefault();items[0].focus();}
  }
});
let topicRequest;
async function loadTopics() {
  topicRequest?.abort();
  const request=new AbortController();
  topicRequest=request;
  try {
    const options={signal:request.signal};
    const [topics,runs]=await Promise.all([api("/api/topics",options),api("/api/runs",options)]);
    if(request.signal.aborted) return;
    state.topics=topics.topics;
    state.runs=runs.runs;
    updatePanel("topics",topics.topics.length?topics.topics.map(renderTopic).join(""):'<p class="empty">还没有订阅。新建订阅，或把一次发现任务保存为订阅。</p>');
  } catch(e) { if(e.name!=="AbortError"&&state.view==="subscriptions") alertMessage(e.message); }
}
function renderTopic(t) {
  const rows=state.runs.filter(r=>r.topic_slug===t.slug);
  const interval=t.schedule_hours===24?"每天":"每 "+t.schedule_hours+" 小时";
  const last=rows.find(r=>r.status==="completed");
  const summary=t.enabled?interval+(last?" · 上次归档 "+last.downloaded_count+" 篇":""):"已暂停";
  const fields=[
    ["queries","检索词（分号分隔）",t.queries.join("；")],
    ["sources","来源（逗号分隔）",t.sources.join(", ")],
    ["schedule_hours","采集间隔（小时）",t.schedule_hours],
    ["rss_boolean_filter","RSS 筛选表达式",t.rss_boolean_filter],
    ["min_if","最低影响因子",t.min_if??""],
    ["cas_tiers","中科院分区（逗号分隔）",t.cas_tiers.join(", ")],
  ];
  return '<article><div class="row"><div><h3>'+h(t.name)+'</h3><p class="meta">'+h(summary)+'</p></div><div class="tools"><button type="button" data-toggle-topic="'+h(t.slug)+'">'+(t.enabled?"暂停订阅":"恢复订阅")+'</button><button type="button" data-run-topic="'+h(t.slug)+'">现在查找</button></div></div><details><summary>查看记录与高级选项</summary>'+rows.slice(0,5).map(r=>'<p class="meta">'+h(stamp(r.started_at)+" · "+(r.status==="running"?"正在查找":("发现 "+r.discovered_count+" 篇 · 归档 "+r.downloaded_count+" 篇 · 待登录 "+r.needs_auth_count+" 篇 · 延后 "+r.deferred_window_count+" 篇 · 失败 "+r.failed_count+" 篇")))+'</p>').join("")+'<form class="flow" data-edit-topic="'+h(t.slug)+'">'+fields.map(([key,label,val])=>'<label>'+label+' <input name="'+key+'" class="config-input" value="'+h(val)+'"></label>').join("")+'<div><button type="submit">保存高级选项</button></div></form></details></article>';
}
$("new-topic").addEventListener("click",()=>{$("topic-form").hidden=false;$("topic-input").focus();});
$("cancel-topic").addEventListener("click",()=>{$("topic-form").hidden=true;$("new-topic").focus();});
$("topic-form").addEventListener("submit",async (e)=>{
  e.preventDefault();
  await act(e.submitter,async()=>{
    const job=await post("/api/workbench/topics",{title:$("topic-input").value});
    jobRevision++;
    state.jobs=[job,...state.jobs];
    $("topic-form").reset();
    $("topic-form").hidden=true;
    $("new-topic").focus();
    paintJobs();
    announce("已受理，正在建立订阅");
  });
});
document.addEventListener("submit",async(e)=>{
  if(e.target.dataset.clarify) {
    e.preventDefault();
    const id=e.target.dataset.clarify;
    await act(e.submitter,async()=>{
      const job=await post("/api/workbench/jobs/"+enc(id)+"/control",{action:"clarify",text:new FormData(e.target).get("detail")});
      jobRevision++;
      state.jobs=state.jobs.map(j=>j.id===job.id?job:j);
      state.job=id;
      goto(job.kind==="subscribe"?"subscriptions":"discover");
    });
    return;
  }
  const slug=e.target.dataset.editTopic;
  if(!slug)return;
  e.preventDefault();
  const current=state.topics.find(t=>t.slug===slug);
  if(!current)return;
  const vals=new FormData(e.target);
  const split=(v,pattern)=>String(v).split(pattern).map(x=>x.trim()).filter(Boolean);
  await act(e.submitter,async()=>{
    await post("/api/topics",{...current,queries:split(vals.get("queries"),/[;；]/),sources:split(vals.get("sources"),/[,，]/),
      schedule_hours:Number(vals.get("schedule_hours")),rss_boolean_filter:String(vals.get("rss_boolean_filter")),
      min_if:vals.get("min_if")?Number(vals.get("min_if")):null,cas_tiers:split(vals.get("cas_tiers"),/[,，]/).map(Number)});
    announce("已保存高级选项");
    await loadTopics();
  });
});
$("diagnostics").addEventListener("toggle",async()=>{
  if (!$("diagnostics").open) return;
  $("diagnostics-body").innerHTML='<p class="meta">正在读取诊断信息…</p>';
  try {
    const [doctor,matrix,auth,entitlements,sinks]=await Promise.all([
      api("/api/doctor"),api("/api/publishers/matrix"),api("/api/auth/queue"),api("/api/entitlements"),api("/api/sinks/records"),
    ]);
    const rows=matrix.publishers.map(r=>'<div class="matrix-row"><strong>'+h(r.name||r.publisher_id)+'</strong><span class="meta">'+h([r.channel,r.last_status].filter(Boolean).join(" · "))+'</span></div>').join("");
    const authRows=(auth.tasks||[]).slice(0,25).map(t=>'<p class="meta">'+h([t.publisher,t.channel,t.status].filter(Boolean).join(" · "))+'</p>').join("");
    $("diagnostics-body").innerHTML='<section><h3>机构通道</h3><p class="meta">'+h([doctor.institution?.name,doctor.carsi_window?.window_label,doctor.auth_isolation?.carsi_profile_distinct_from_webvpn?"双配置隔离":"",doctor.proxy?.source].filter(Boolean).join(" · "))+'</p></section><section><h3>认证记录</h3>'+(authRows||'<p class="meta">暂无认证记录。</p>')+'</section><section><h3>获取诊断</h3><p class="meta">无权限记忆 '+(entitlements.count||0)+' 条 · 知识库同步 '+(sinks.count||0)+' 条</p></section>';
    $("view-matrix").innerHTML='<h3>出版商 · '+matrix.count+'</h3><div class="matrix">'+rows+'</div>';
  } catch(e) { $("diagnostics-body").innerHTML='<p class="notice">'+h(e.message)+'</p>'; }
});
async function act(button, fn) {
  if (!button || button.disabled) return;
  button.disabled=true;
  alertMessage();
  try { await fn(); }
  catch(e) { alertMessage(e.message); }
  finally { button.disabled=false; }
}
document.addEventListener("click",async (event)=>{
  const button=event.target.closest("button");
  if (!button) return;
  const d=button.dataset;
  if(d.view) { goto(d.view); return; }
  if(d.paper) { await openDetail(d.paper,button); return; }
  if(button.id==="refine") { $("discover-input").value=d.input||"";$("discover-input").focus();return; }
  if(d.job) {
    const selected=state.jobs.find(j=>j.id===d.job);
    if(!selected)return;
    state.job=d.job;
    if(selected.kind==="discover"&&!selected.attention_count)goto("discover");
    else goto("attention");
    return;
  }
  if(d.control) await act(button,async()=>{
    const job=await post("/api/workbench/jobs/"+enc(d.jobId)+"/control",{action:d.control,choice:d.choice});
    jobRevision++;
    state.jobs=state.jobs.map(j=>j.id===job.id?job:j);
    paintJobs();
    announce(d.control==="pause"?"已暂停":d.control==="resume"?"任务已恢复":"处理中");
  });
  if(d.adoptAuth) await act(button,async()=>{
    const job=await post("/api/workbench/auth/"+enc(d.adoptAuth)+"/adopt");
    jobRevision++;
    state.jobs=[job,...state.jobs.filter(j=>j.id!==job.id)];
    paintJobs();
    announce("已恢复待认证的文献任务");
  });
  if(d.subscribe) await act(button,async()=>{
    await post("/api/workbench/jobs/"+enc(d.subscribe)+"/subscribe");
    announce("已保存为订阅");
    goto("subscriptions");
  });
  if(d.toggleTopic) await act(button,async()=>{
    const topic=state.topics.find(t=>t.slug===d.toggleTopic);
    if(!topic)return;
    await post("/api/topics",{...topic,enabled:!topic.enabled});
    announce(topic.enabled?"已暂停订阅":"已恢复订阅");
    await loadTopics();
  });
  if(d.runTopic) await act(button,async()=>{
    await post("/api/topics/"+enc(d.runTopic)+"/run",{});
    announce("本次采集已受理");
    await loadTopics();
  });
});
goto(location.hash.slice(1),{focus:false,hash:false});
loadJobs();
setInterval(()=>{if(!document.hidden)loadJobs();},1500);
document.addEventListener("visibilitychange",()=>{if(!document.hidden)loadJobs();});
