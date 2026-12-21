"use strict";
const $=id=>document.getElementById(id);
const h=x=>String(x??"—").replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;");
const when=s=>s?s.slice(0,19).replace("T"," "):"—";
const sourceName=s=>({eastmoney:"东方财富",tencent:"腾讯行情",ths:"同花顺",sina:"新浪行情"})[s]||s;
const hit=v=>v.endsWith("板");
const compact=d=>d.slice(5).replace("-","/");
const formatYuan=x=>x==null?"—":(x/100).toFixed(2);
const amount=x=>x==null?"—":x>=1e8?(x/1e8).toFixed(2)+" 亿":(x/1e4).toFixed(1)+" 万";
const pct=x=>x==null?"—":(x>0?"+":"")+x.toFixed(2)+"%";
const modes={plan:"盘后计划",replay:"历史回看"};
const choices={yes:"会晋级",no:"不晋级",skip:"放弃观察"};
const statusName={promoted:"晋级",broken:"炸板未封",not_closed:"有成交，未入两池",unknown:"不可判定"};
const gradeName={correct:"判断正确",wrong:"判断有误",pending:"待揭晓",unknown:"不可判定",skip:"主动放弃"};
const badge=(label,kind="")=>`<span class="badge ${kind}">${h(label)}</span>`;
const values=items=>'<div class="values">'+items.map(([k,v])=>`<div><small>${h(k)}</small><b>${h(v)}</b></div>`).join("")+"</div>";
const bullets=items=>"<ul>"+items.map(s=>"<li>"+h(s)+"</li>").join("")+"</ul>";
const empty=text=>'<div class="empty">'+h(text)+'</div>';
const form=$("form"),drafts=new Map();
let view=null,active=null,insights={},historyData=null,entry=null,revision=0,tab="write";
{% include "board_charts.js" %}

function message(value="",error=false){
 const el=$("message");
 el.hidden=!value;el.className=error?"error":"";el.textContent=value;
}
async function api(path,body){
 const config={cache:"no-store",credentials:"same-origin"};
 if(body!==undefined){
   config.method="POST";
   config.headers={"Content-Type":"application/json","X-Board-Practice":"1"};
   config.body=JSON.stringify(body);
 }
 const res=await fetch("./"+path,config);
 const result=await res.json();
 if(!res.ok)throw Object.assign(Error(res.status===422?"请补全判断依据和观察条件，并检查字数。":result.message||"请求未完成"),{key:result.error});
 return result;
}
function guard(work){
 return async event=>{
   try{await work(event)}
   catch(err){message(err instanceof TypeError?"页面连接中断，请确认本地服务仍在运行。未提交的文字保留在当前页。":err.message,true)}
 };
}
function selectTab(value){
 clearInterval(watchTimer);
 revision++;tab=value;
 for(const name of ["write","live","log","mistakes","stats"])$(name).hidden=name!==tab;
 document.querySelectorAll("[data-tab]").forEach(b=>{
   if(b.dataset.tab===tab)b.setAttribute("aria-current","page");else b.removeAttribute("aria-current");
 });
 message();window.scrollTo(0,0);
}
function setMode(){
 $("mode").textContent=modes[view.mode]+(view.is_backfill?" · 历史补采":"");
 $("mode").className="badge"+(view.mode==="replay"?" amber":"");
 $("cutoff").textContent=view.mode==="plan"?"次交易日 09:15 前锁定 · 收盘归档后手动揭晓":"仅使用截至复盘日的行情 · 历史回看单独统计";
 $("back").href="../board-review/report?run_id="+view.run_id;
}
async function openDay(run,code){
 const ticket=++revision;
 message();$("work").hidden=$("screening").hidden=true;$("intro").hidden=false;$("intro").textContent="正在读取盘后档案…";
 const data=await api("sheets/"+run);
 if(ticket!==revision)return;
 view=data;active=null;$("day").value=String(run);
 setMode();
 $("search").value="";$("scope").value="all";
 $("intro").hidden=view.cards.length>0;$("work").hidden=!view.cards.length;
 $("intro").textContent="该版本没有可练习的收盘涨停股。";
 const total=view.cards.filter(c=>c.screen.selected).length;
 $("scope").querySelector("[value=selected]").textContent="规则候选 "+total;
 screening(total);
 if(view.cards.length){
   choose(view.cards.find(c=>c.code===code)||view.cards[0]);
   listStocks();
   $("list").scrollTop=0;
   const highlighted=$("list").querySelector('[aria-pressed="true"]');
   if(code&&highlighted)$("list").scrollTop=highlighted.offsetTop-$("list").firstElementChild.offsetTop;
 }
}
let restriction="";
function screening(total){
 const counts=new Map();
 for(const c of view.cards)for(const reason of new Set(c.screen.reasons))counts.set(reason,(counts.get(reason)||0)+1);
 restriction="";
 $("selection").hidden=true;
 $("screening").hidden=!view.cards.length;
 $("summary").textContent="规则候选 "+total+" / "+view.cards.length+" 只"+(total?"":" · 可自主选股练习");
 $("restrictions").hidden=!counts.size;
 $("restrictions").open=false;
 $("limits").replaceChildren();
 for(const [reason,n] of [...counts].sort((a,b)=>b[1]-a[1])){
   const button=document.createElement("button");
   button.type="button";
   button.innerHTML=h(reason)+"<b>"+n+" 只</b>";
   button.onclick=()=>{restriction=reason;$("restrictions").open=false;$("scope").value="all";$("search").value="";listStocks()};
   $("limits").append(button);
 }
}
$("selection").querySelector("button").onclick=()=>{restriction="";listStocks()};
function listStocks(){
 $("selection").hidden=!restriction;
 $("selection").querySelector("span").textContent=restriction;
 const scope=$("scope").value,query=$("search").value.trim().toLowerCase();
 const filtered=view.cards.filter(c=>(scope==="all"||scope==="one"&&c.streak===1||scope==="multi"&&c.streak>1||scope==="selected"&&c.screen.selected)
   &&(!restriction||c.screen.reasons.includes(restriction))
   &&[c.name,c.code,c.reason,c.industry,...c.groups.map(g=>g.name)].join(" ").toLowerCase().includes(query));
 $("size").textContent=filtered.length+" / "+view.cards.length+" 只";
 if(filtered.length&&!filtered.includes(active))choose(filtered[0]);
 $("list").innerHTML=filtered.map(c=>`<button type="button" class="row" data-stock="${h(c.code)}" aria-pressed="${c===active}">
  <span class="between"><b>${h(c.name)} <small>${h(c.code)}</small></b>${badge(c.streak?c.streak+" 板":"板数未知",c.streak>1?"rose":"dim")}</span>
  <small class="line">${c.screen.selected?"候选 "+c.screen.rank+" · ":""}${h(c.reason||c.screen.theme)}</small></button>`).join("")||
  empty(scope==="selected"?"未找到符合全部条件的候选。可展开上方未入选原因，或切回全部涨停自主练习。":"没有匹配的股票。");
 $("decision").hidden=!filtered.length;$("facts").hidden=!filtered.length;
}
function groupPanel(index){
 const g=active.groups[index];
 if(!g)return;
 const peak=Math.max(1,...g.counts);
 $("groupFacts").innerHTML=`<div class="spark">${g.counts.map((n,i)=>`<div><b>${h(n)}</b>
  <i style="height:${n==null?0:Math.max(1,n*36/peak)}px"></i><small>${compact(active.dates[i])}</small></div>`).join("")}</div>
  <p>${badge(g.stage)}　${h(g.position.label)} · ${h(g.position.basis)}</p><small>${h(g.note)}</small>`;
}
function position(c){
 const s=c.screen,group=c.groups.find(g=>g.kind==="m"&&g.key===s.theme_key);
 const peer=group&&view.cards.find(other=>other!==c&&other.groups.some(g=>g.kind==="m"&&g.key===group.key));
 return `<section class="position"><h3>${h(s.theme)} · ${h(s.role)}</h3>
 <p>接力记录　${h(s.relay)}</p>
 <p>${group?h(group.position.basis)+" "+h(group.note):"缺少可核验的成分名单，归因关键词仅供查证。"}</p>
 ${s.theme_closed!=null?"<p>题材涨停 "+s.theme_closed+" 只 · 入选至少需要 3 只。</p>":""}
 ${s.window?"<p>"+h(s.window)+"</p>":""}
 ${peer?'<button type="button" data-stock="'+h(peer.code)+'">同题材对照 · '+h(peer.name)+' '+h(peer.streak)+' 板 ↗</button>':""}</section>`;
}
function choose(c){
 active=c;insights={dates:c.dates};
 const s=c.screen;
 $("facts").innerHTML=`<div class="between"><h2 class="stockName">${h(c.name)} <span class="code">${h(c.code)}</span></h2>
 <div class="price up">${formatYuan(c.price_fen)} <small>元</small></div></div>
 <div class="flow">${badge(c.streak?c.streak+" 板":"板数未知","rose")}${badge(s.selected?"规则候选 "+s.rank:"自主练习",s.selected?"":"dim")}
 <small>${h(c.industry||s.theme)} · ${s.acceleration==="未知"?"加速未核实":h(s.acceleration)}</small></div>
 ${position(c)}
 ${values([["首封",c.first_seal],["末封",c.last_seal],["开板次数",c.break_count],["成交额",amount(c.amount_yuan)],["封单金额",amount(c.seal_yuan)],["换手率",pct(c.turnover_pct)]])}
 <div class="block"><h3>涨停归因 <small>　${h(c.source||"来源待核实")}</small></h3><p>${h(c.reason||"暂无可核对的归因")}</p>
 <div class="trail">${trailHTML(c)}</div><small>触板轨迹　· 未入池　? 未知</small></div>
 <div class="block">${candles(c)}</div>
 ${c.groups.length?'<div class="block"><div class="between"><h3>题材涨停家数</h3><select id="theme" aria-label="对照题材"></select></div><div id="groupFacts"></div></div>':""}
 <details class="block" id="trace"><summary>${s.selected?"入选依据":"为何未入选"} · ${h(s.role)}${s.reasons.length?"　"+s.reasons.length+" 项限制":""}</summary>
 ${bullets(s.reasons)}${bullets(s.evidence)}
 ${!c.retry_of&&s.contrast?'<button data-stock="'+h(s.contrast)+'">查看同题材对照 · '+h(s.contrast)+'</button>':""}
 <small>仅在资格、限价、封板、题材和走势等条件可核实后入选，每题材至多 2 只，合计至多 5 只。</small></details>`;
 if(c.groups.length){
   c.groups.forEach((g,i)=>$("theme").append(new Option((g.kind==="m"?"成分":"归因")+" · "+g.name,i)));
   $("theme").onchange=()=>groupPanel(Number($("theme").value));groupPanel(0);
 }
 $("prompt").textContent=c.name+" · "+(c.next_date||"次交易日")+(c.streak?" 能从 "+c.streak+" 板晋级到 "+(c.streak+1)+" 板吗？":" 能否继续封板？板数缺失可能无法判定。");
 form.reset();
 const draft=drafts.get(c.fingerprint)?.fields;
 if(draft)for(const [key,value] of Object.entries(draft))form.elements.namedItem(key).value=value;
 setConditions();$("save").disabled=!c.next_date;
 $("saveHint").textContent=c.next_date?"保存后锁定原判断，重做另存。每股每天只统计第一次。":"交易日历不可用，暂不能锁定。";
}
function setConditions(){
 const skip=form.elements.call.value==="skip";
 $("conditions").hidden=skip;
 $("watch").required=$("invalidation").required=!skip;
 $("reasonLabel").textContent=skip?"放弃原因":"判断依据";
 $("save").textContent=active?.retry_of?"保存重做并对比首答":skip?"记录本次放弃":"保存并锁定判断";
}
function randomKey(){
 return Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,"0")).join("");
}
form.addEventListener("input",()=>{
 setConditions();
 drafts.set(active.fingerprint,{fields:Object.fromEntries(new FormData(form)),key:randomKey()});
});
form.addEventListener("submit",guard(async e=>{
 e.preventDefault();
 if($("save").disabled||!active)return;
 const c=active, fields=Object.fromEntries(new FormData(form));
 if(fields.call==="skip"){fields.watch="";fields.invalidation=""}
 const key=drafts.get(c.fingerprint)?.key||randomKey();
 drafts.set(c.fingerprint,{fields,key});
 $("save").disabled=true;
 try{
   const path=c.retry_of?"attempts/"+c.retry_of+"/retry":"attempts";
   const saved=await api(path,{...fields,run_id:c.run_id,code:c.code,fingerprint:c.fingerprint,request_id:key});
   drafts.delete(c.fingerprint);
   if(active===c){form.reset();setConditions()}
   if(c.retry_of){showComparison(saved);return}
   await openLog(saved.id);
   message("判断已保存。原始记录已锁定，揭晓后可添加复盘笔记。");
 }finally{$("save").disabled=!active?.next_date}
}));
function grade(a){
 if(a.call==="skip")return "skip";
 if(!a.outcome)return "pending";
 if(!canRetry(a))return "unknown";
 return (a.outcome.status==="promoted")===(a.call==="yes")?"correct":"wrong";
}
function gradeBadge(a){
 const g=grade(a);
 return badge(gradeName[g],g==="correct"?"":g==="wrong"?"rose":g==="pending"?"amber":"dim");
}
async function openLog(id){
 selectTab("log");
 const ticket=revision;
 $("records").innerHTML=empty("正在读取记录…");$("entry").replaceChildren();
 historyData=await api("attempts");
 if(ticket!==revision)return;
 $("logFilter").value="";
 await showRecords(id);
}
async function showRecords(id){
 const filter=$("logFilter").value;
 const rows=historyData.items.filter(a=>!filter||grade(a)===filter);
 const choice=rows.find(a=>a.id===id)||rows[0];
 $("records").innerHTML=`<h3>${rows.length} 条记录</h3><div id="recordList">${rows.map(a=>`<button class="row" data-record="${a.id}" aria-pressed="${choice===a}">
  <div class="between"><b>${h(a.name)} · ${choices[a.call]}</b>${gradeBadge(a)}</div>
  <small>${a.trade_date}　${modes[a.mode]}${a.previous_id?" · 重做":""}　#${a.id}</small></button>`).join("")||empty("暂无匹配记录")}</div>`;
 if(choice)await showEntry(choice.id);
 else $("entry").innerHTML=empty("在“写判断”中选择一只股票，保存第一条练习。");
}
function showResult(result){
 if(!result)return '<div class="result"><b>次日结果已隐藏</b><p>核对原判断后手动揭晓。次日 15:30 后仍需等待对应交易日的盘后归档。</p><button class="primary wide" id="reveal">揭晓次日结果</button></div>';
 return `<div class="result"><div class="between"><h2>${h(statusName[result.status])}</h2><small>次日档案 #${result.run_id}</small></div>
 <p>${h(result.reason)}</p>
 ${values([["开盘涨幅",pct(result.open_pct)],["最高涨幅",pct(result.high_pct)],["收盘涨幅",pct(result.close_pct)],["首封",result.first_seal],["开板次数",result.break_count],["全天同价",result.one_price==null?"—":result.one_price?"是":"否"]])}
 <p>成交机会未知 · ${h(sourceName(result.source)||"来源待核实")} · ${h(when(result.revealed_at))} 揭晓</p></div>`;
}
async function showEntry(id){
 const ticket=++revision;
 $("entry").innerHTML=empty("正在读取原始判断…");
 const a=await api("attempts/"+id);
 if(ticket!==revision)return;
 renderEntry(a);
}
function renderEntry(a){
 entry=a;
 const earlier=historyData.items.find(r=>r.id===a.id)?.previous_id;
 document.querySelectorAll("[data-record]").forEach(b=>b.setAttribute("aria-pressed",String(Number(b.dataset.record)===a.id)));
 const card=a.card;
 $("entry").innerHTML=`<div class="between"><h2 class="stockName">${h(a.name)} <span class="code">${h(a.code)}</span></h2>${gradeBadge(a)}</div>
 <p>${a.trade_date} → ${a.next_date}　${modes[a.mode]}　${h(when(a.created_at))} 已锁定</p>
 <dl>${[["原判断",choices[a.call]+" · "+a.role],["判断依据",a.reason],["观察条件",a.watch||"—"],["失效条件",a.invalidation||"—"]].map(([k,v])=>`<dt>${k}</dt><dd>${h(v)}</dd>`).join("")}</dl>
 <details><summary>当时的证据 · 版本 #${a.run_id} · ${h(a.theme)}</summary>
 <p>${h(card.reason||"缺少归因")} · ${h(a.streak??"未知")} 板 · 首封 ${h(card.first_seal)} · 开板 ${h(card.break_count)} 次</p>
 <p>规则 ${h(a.version)}　${a.selected?"规则入选":"自主练习"}　${h(a.system_role)}　加速 ${h(a.acceleration)}</p>
 ${bullets(card.screen.evidence)}${bullets(card.screen.reasons)}</details>
 <div class="block">${showResult(a.outcome)}</div>
 ${a.outcome||a.call==="skip"?`<form id="review">
 <label for="tag">复盘标签</label><select id="tag"><option value="">未标记</option>${["角色判错","题材分歧","催化误读","执行假设","数据缺失","主动放弃","符合预期","其他"].map(t=>`<option${a.tag===t?" selected":""}>${t}</option>`).join("")}</select>
 <label for="note">复盘笔记</label><textarea id="note" rows="3" maxlength="1000" placeholder="观察条件是否出现？哪条证据改变了你的判断？">${h(a.note)}</textarea>
 <button class="primary wide" type="submit">保存复盘笔记</button></form>`:""}
 <div class="between block"><small>${earlier?"重做记录 · 不重复计分":"重做将保留本次记录"}</small>
 <div class="flow">${earlier?`<button data-record="${earlier}">上次判断</button>`:retryLink(a)}<button id="redo">按当前资料练习</button></div></div>`;
}
async function saveEntry(path,data,notice){
 const id=entry.id,ticket=revision;
 const saved=await api("attempts/"+id+"/"+path,data);
 if(ticket!==revision)return;
 const summary=historyData.items.find(a=>a.id===id);
 if(summary)Object.assign(summary,{outcome:saved.outcome,tag:saved.tag});
 const button=document.querySelector('[data-record="'+id+'"] .badge');
 if(button)button.outerHTML=gradeBadge(saved);
 renderEntry(saved);message(notice);
}
function renderStats(){
 const summary=historyData.summary;
 const pool=historyData.items.filter(a=>!a.previous_id&&a.call!=="skip"&&canRetry(a));
 $("blindPick").hidden=!pool.length;
 if(pool.length)$("blindPick").href="?retry="+pool[Math.floor(Math.random()*pool.length)].id;
 $("numbers").innerHTML=Object.entries(summary.by_mode).map(([key,row])=>`<section class="panel">
 <div class="between"><h3>${modes[key]}</h3>${badge("首次判断 "+row.unique+" 条")}</div>
 <div><strong>${row.correct} / ${row.graded}</strong>　判断正确 / 可判定</div>
 ${values([["待揭晓",row.pending],["不可判定",row.unknown],["判断有误",row.wrong],["放弃",row.skip],["重做",row.repeats],["总记录",row.total]])}
 </section>`).join("");
 const key=$("group").value;
 const rows=Object.entries(summary.groups[key]).sort((a,b)=>b[1].unique-a[1].unique);
 $("table").innerHTML=rows.length?`<table><thead><tr>${["分组","首次","可判定","正确","有误","待揭晓","未知","放弃","重做"].map(t=>"<th>"+t+"</th>").join("")}</tr></thead><tbody>
 ${rows.map(([name,r])=>`<tr><td>${h(name)}${key==="streak"&&name!=="未知"?" 板":""}</td>${[r.unique,r.graded,r.correct,r.wrong,r.pending,r.unknown,r.skip,r.repeats].map(n=>"<td>"+n+"</td>").join("")}</tr>`).join("")}</tbody></table>`:
 empty("尚无统计样本。先保存一次判断，等次日归档后揭晓。");
}
{% include "board_watch.js" %}
{% include "board_mistakes.js" %}
document.addEventListener("click",guard(async e=>{
 const b=e.target.closest("button");if(!b||b.disabled)return;
 const d=b.dataset;
 if(d.tab==="live"||b.id==="watch-refresh"){await openWatch(b.id==="watch-refresh");return}
 if(d.attempt){await openLog(Number(d.attempt));return}
 if(d.tab==="write"){selectTab("write");if(!view)await init();return}
 if(d.tab==="log"||b.id==="refresh"){await openLog();return}
 if(d.tab==="mistakes"){await openMistakes();return}
 if(d.tab==="stats"){
   selectTab("stats");const ticket=revision;
   historyData=await api("attempts");if(ticket===revision)renderStats();return;
 }
 if(d.stock){
   const c=view.cards.find(x=>x.code===d.stock);
   if(!c)return;
   if(!b.closest("#list")){restriction="";$("search").value="";$("scope").value="all"}
   choose(c);listStocks();if(innerWidth<731)$("facts").scrollIntoView();return;
 }
 if(d.record){message();await showEntry(Number(d.record));if(innerWidth<731)$("entry").scrollIntoView();return}
 if(b.id==="reveal"){
   b.disabled=true;
   try{await saveEntry("reveal",{},"次日结果已锁定，原判断保持不变。")}
   catch(err){
     if(err.key==="awaiting_quote"&&b.isConnected&&!$("acceptUnknown")){
       b.insertAdjacentHTML("afterend",'<button id="acceptUnknown">放弃等待，锁定为不可判定</button>');
     }
     throw err;
   }finally{b.disabled=false}
 }
 if(b.id==="acceptUnknown")await saveEntry("reveal?accept_unknown=true",{},"已锁定结果。");
 if(b.id==="redo"){selectTab("write");await init(entry.run_id,entry.code);message("重做按当前资料生成新记录，不重复计分。")}
}));
$("log").addEventListener("submit",guard(async e=>{
 e.preventDefault();if(e.target.id!=="review")return;
 const b=e.target.querySelector("button");b.disabled=true;
 try{await saveEntry("review",{tag:$("tag").value,note:$("note").value},"复盘笔记已保存。")}finally{b.disabled=false}
}));
$("logFilter").onchange=guard(()=>showRecords());
$("group").onchange=renderStats;
$("day").onchange=guard(()=>openDay($("day").value));
$("search").oninput=listStocks;
$("scope").onchange=()=>{restriction="";listStocks()};
for(const event of ["pointerover","focusin","click"]){
 $("facts").addEventListener(event,e=>{
  if(e.target.dataset.bar!==undefined)$("bar-note").textContent=barText(active.bars[Number(e.target.dataset.bar)]);
 });
}
async function init(run,code){
 const ticket=revision;
 const {items}=await api("days");
 if(ticket!==revision)return;
 if(!items.length){$("intro").hidden=false;$("intro").textContent="还没有可用的盘后档案。完成首个交易日采集后即可开始。";return}
 $("day").replaceChildren();
 for(const i of items)$("day").append(new Option(i.trade_date+" · #"+i.run_id+(i.is_backfill?" 补采":i.quality==="complete"?"":" 部分"),i.run_id));
 const q=new URLSearchParams(location.search);
 const first=items.find(v=>v.run_id===Number(q.get("run_id")))||items[0];
 await openDay(run||first.run_id,code||q.get("code"));
}
const params=new URLSearchParams(location.search);
if(params.has("retry"))guard(()=>openRetry(params.get("retry")))();
else if(params.get("tab")==="mistakes")guard(openMistakes)();
else if(params.get("tab")==="watch")guard(()=>openWatch(false))();
else guard(init)();
