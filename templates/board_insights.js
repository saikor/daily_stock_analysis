// Embedded in the report so historical pages work offline with no chart dependencies.
const insights=data.insights;
const byKey=new Map(insights.groups.map(g=>[g.key,g]));
const byCode=new Map(data.stocks.map(s=>[s.code,s]));
let focusKey=insights.groups[0]?.key||"";
const last=g=>g.counts.at(-1);
const compact=d=>d.slice(5).replace("-","/");
const hit=outcome=>outcome.endsWith("板");
const formatYuan=fen=>(fen/100).toFixed(2);

function drill(code){
 if(!byCode.has(code))return;
 active=code;
 pool="all";
 $("ladder").value=$("search").value="";
 if(!byKey.get($("theme").value)?.roles[code])$("theme").value="";
 draw();
 const row=document.querySelector('tr.chosen');
 if(row)row.scrollIntoView({block:"nearest"});
 $("info").scrollIntoView({block:"start"});
}
function changeFocus(key){
 if(!key)return;
 focusKey=key;
 $("theme").value=$("ladder").value=$("search").value="";
 pool="all";
 active=byKey.get(key).earliest[0]||"";
 draw();
}
$("lens").onchange=e=>changeFocus(e.target.value);
function drillButton(code,text){
 return byCode.has(code)?`<button class="drill" data-drill="${h(code)}">${h(text)} ↗</button>`:`<span class="drill">${h(text)}</span>`;
}
function drawRotation(){
 const g=byKey.get(focusKey);
 $("rotation").hidden=!g;
 if(!g)return;
 const kind=g.key[0];
 for(const button of document.querySelectorAll("[data-kind]")){
   button.disabled=!insights.groups.some(v=>v.key[0]===button.dataset.kind);
   button.setAttribute("aria-pressed",String(button.dataset.kind===kind));
 }
 const available=insights.groups.filter(a=>a.key[0]===kind);
 const lens=$("lens");
 if(lens.dataset.kind!==kind){
   lens.replaceChildren();
   for(const a of available)lens.append(new Option(a.name+" · "+(last(a)??"—")+" 只",a.key));
   lens.dataset.kind=kind;
 }
 lens.value=g.key;
 $("role-replay").hash=new URLSearchParams({theme:g.key}).toString();
 const notable=available.filter(a=>a.yesterday.length>=3&&last(a)!=null&&last(a)<a.yesterday.length);
 const picks=[...new Set([...available.slice(0,4),...notable,...available])].slice(0,8);
 $("quick").innerHTML=picks.map(a=>`<button data-focus="${h(a.key)}" aria-pressed="${a.key===g.key}">${h(a.name)}<strong>${h(last(a))}</strong></button>`).join("");
 const peak=Math.max(1,...g.counts);
 const chart=g.counts.map((n,i)=>`<div title="${h(insights.dates[i])} · ${n==null?"缺少可比记录":n+" 只"}">
  <b>${h(n)}</b><i style="height:${n==null?0:Math.max(1,n/peak*46)}px"></i><small>${compact(insights.dates[i])}</small></div>`).join("");
 const old=g.yesterday, previous=g.counts.at(-2);
 const high=old.filter(o=>o.streak>=2&&o.outcome==="未封");
 const failed=old.filter(o=>o.outcome==="未封").length;
 const kept=old.filter(o=>hit(o.outcome)).length;
 const trend=old.length?`${previous==null?"昨日已知封板":"昨封"} ${old.length} 只　今日续封 ${kept} · 未封 ${failed} · 未入池 ${old.filter(o=>o.outcome==="未入池").length}`+
 (old.some(o=>o.outcome==="未知")?" · 有缺口":""):(previous==null?"上个交易日缺少可比记录":"上个交易日无同组涨停");
 const yesterday=old.map(o=>drillButton(o.code,o.name+(o.streak?" "+o.streak+"板":"")+" → "+o.outcome)).join("");
 const front=g.earliest.map(c=>drillButton(c,byCode.get(c).name+" "+byCode.get(c).first_seal)).join("");
 const candidates=Object.entries(g.roles).filter(([c,r])=>r.label.includes("候选"));
 const exercise=candidates.length?candidates.map(([code,r])=>drillButton(code,r.label+" · "+byCode.get(code).name)).join(""):
  (high.length?"昨日高位未封，先对照 "+h(high[0].name)+" 的连板轨迹与今日首封股。":
  old.length&&kept&&failed?"同组有续封也有炸板，可比较它们的首封和开板次数。":
  last(g)>1&&g.firsts===last(g)?"今日全是首板，可记录明日哪些能晋级。":"");
 const count=last(g)==null?"涨停数待核":last(g)+" 只涨停";
 const canFilter=kind==="m"||reasonGroups.has(g.name);
 const filter=canFilter?`<button class="filter" data-choice="${h(g.key)}">${$("theme").value===g.key?"已筛选下表":"筛选下表 ↓"}</button>`:"";
 $("focus").innerHTML=`<div>
  <div class="line"><h3>${h(g.name)}　<span class="pill">${h(g.stage)}</span></h3>${filter}</div>
  <div class="trend">${chart}</div>
  <small>${kind==="r"?"同词归因":"当日成分"} · ${count}${g.firsts==null?"":" · 首板 "+g.firsts}${g.broken==null?"":" · 未封 "+g.broken}${insights.mixed_sources?" · 跨日股票池来源有变化":""}</small>
 </div><div class="prior">
  <b>${trend}</b>
  <div class="badge-row">${yesterday}</div>
  ${front?'<div class="badge-row"><b>今日最早首封</b>'+front+'</div>':""}
  ${exercise?'<p><b class="green">练习对照　</b>'+exercise+'</p>':""}
  <small>${h(g.note)}</small>
 </div>`;
}

{% include "board_charts.js" %}
for(const event of ["pointerover","focusin","click"]){
 $("info").addEventListener(event,e=>{
   if(e.target.dataset.bar===undefined)return;
   $("bar-note").textContent=barText(insights.stocks[active].bars[Number(e.target.dataset.bar)]);
 });
}

// Exercise selection uses only visible historical evidence. The same pair appears at most once.
function exercisesForDay(){
 const results=[],used=new Set();
 function add(group,a,b,title,question){
   if(!a||!b||a===b||!byCode.has(a)||!byCode.has(b))return;
   const pair=[a,b].sort().join();
   if(used.has(pair)||results.some(r=>r.title===title))return;
   used.add(pair);results.push({group,a,b,title,question});
 }
 for(const g of insights.groups){
   if(last(g)==null||g.counts.at(-2)==null&&g.key[0]==="r")continue;
   const old=g.yesterday;
   const high=old.find(o=>o.streak>=2&&o.outcome==="未封");
   if(high&&last(g)>=3&&g.firsts===last(g)){
     add(g,high.code,g.earliest[0],"高位断板与新首板","昨日连板股今天未封，同组却出现一批首板。对比首封顺序、开板次数与成交量，明天再观察首板能否延续。");
   }
   for(const winner of old.filter(o=>o.streak&&o.outcome===(o.streak+1)+"板")){
     const failed=old.find(o=>o.outcome==="未封"&&o.streak===winner.streak);
     if(failed)add(g,winner.code,failed.code,"同板接力分化","两只股票昨天都是 "+winner.streak+" 板。今天谁先封住？核对日内高低价，看封住的那只是否有足够信息判断能否成交。");
   }
   for(const [code,r] of Object.entries(g.roles)){
     if(r.label==="补涨候选")add(g,r.leader,code,"前排与补涨",r.basis+" 次日再检查前排能否延续、后封股是否掉队。");
   }
 }
 return results;
}
function exerciseCard(code){
 const s=byCode.get(code),series=insights.stocks[code],bars=series.bars;
 const now=bars.at(-1),prev=bars.at(-2);
 const comparable=prev&&prev.date===insights.dates.at(-2)&&prev.volume_shares&&now.volume_shares!=null&&prev.source===now.source;
 const volume=comparable?(now.volume_shares/prev.volume_shares).toFixed(2)+" 倍":"待核";
 const price=now?`日内低 / 高　${formatYuan(now.low_fen)} / ${formatYuan(now.high_fen)} 元${now.low_fen===now.high_fen?" · 全天同价":""}`:"日线待核";
 return `<article><div class="line">${drillButton(s.code,s.name+" "+code)}<strong class="${s.pool==="closed"?"red":"green"}">${h(series.trail.at(-1))}</strong></div>
 <div class="trail">${trailHTML(series)}</div>
 <p>首封 ${h(s.first_seal)}　开板 ${h(s.break_count)}　成交量较昨日 ${volume}</p><p>${price}</p></article>`;
}
function showExercise(index){
 const x=exercises[index];
 if(!x)return;
 $("questions").innerHTML=exercises.map((q,i)=>`<button data-exercise="${i}" aria-pressed="${i===index}">${h(q.group.name)} · ${h(q.title)}</button>`).join("");
 $("lesson").innerHTML=`<p>${h(x.question)}</p><div class="comparison">${exerciseCard(x.a)}${exerciseCard(x.b)}</div>
 <small>${x.group.key[0]==="r"?"按昨日归因选择对照，今日归因可能变化。":"按当日已采成分选择对照。"} · 未入池　? 未知　样本按收盘后结果选取，不能用于计算预测胜率。${insights.mixed_sources?"跨日股票池的来源有变化。":""}</small>`;
}
const exercises=exercisesForDay();
if(exercises.length){
 $("practice").hidden=false;
 $("practice").querySelector("summary").textContent="推荐复盘练习 · "+exercises.map(x=>x.group.name+"「"+x.title+"」").join("、");
 showExercise(0);
}
const covered=data.stocks.filter(s=>s.concepts.length).length;
const withBars=Object.values(insights.stocks).filter(s=>s.price_status==="ok").length;
const rolesTotal=new Set(insights.groups.flatMap(g=>Object.entries(g.roles).filter(([c,r])=>r.label.includes("候选")).map(([c])=>c))).size;
$("coverage").textContent="当前 "+data.stocks.length+" 只触板股中，"+withBars+" 只已核对日线，"+covered+" 只与采集成分有交集，满足龙头或补涨条件的共 "+rolesTotal+" 只。";

function stockInsights(s){
 const series=insights.stocks[s.code];
 const history=trailHTML(series);
 const related=insights.groups.filter(g=>g.roles[s.code]);
 const group=byKey.get(focusKey);
 const relevant=[...new Set([...(group?.roles[s.code]?[group]:[]),...related.filter(g=>g.key[0]==="m"),...related.filter(g=>last(g)>1)])];
 const roles=relevant.slice(0,3).map(g=>{
   const r=g.roles[s.code];
   const kind=g.key[0]==="r"?"归因":"成分";
   return `<p><button class="tag" data-focus="${h(g.key)}">${kind} · ${h(g.name)}</button><b>${h(r.label)}</b>　${h(r.basis)}</p>`;
 }).join("");
 const prior=series.trail.at(-2),latest=series.bars.at(-1);
 const warning=s.pool==="broken"&&series.trail.at(-1)!=="池价冲突"&&parseInt(prior,10)>=2?`<p><b class="green">高位断板</b>　昨日${h(prior)}，今日触板未封。可与同组其他股对照。</p>`:
   latest&&latest.high_fen===latest.low_fen?"<p><b class='green'>全天同价</b>　日线无法证明排队能成交，练习时单独标记。</p>":"";
 return `${roles||warning?'<div class="role">'+warning+roles+'</div>':""}
 <section><div class="line"><h3>触板轨迹</h3><small>· 未入池　? 未知</small></div><div class="trail">${history}</div></section>
 <section>${candles(series)}</section>`;
}
