const $=id=>document.getElementById(id);
const frames=JSON.parse($("frames").textContent);
const outcomes=$("answer")?JSON.parse($("answer").textContent):null;
const end=frames.at(-1), names=new Map(), topics=new Map();
const h=v=>String(v??"—").replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;");
const money=n=>n==null?"—":n>=1e8?(n/1e8).toFixed(2)+" 亿":(n/1e4).toFixed(0)+" 万";
const time=t=>t?t.slice(5,19).replace("T"," "):"未知";
const params=new URLSearchParams(location.hash.slice(1));
const resultNames={promoted:"晋级",broken:"炸板未封",not_closed:"未封 · 池外",unknown:"待核实"};
const getRole=(f,code)=>f.groups?.[key]?.roles[code];
const codesFor=g=>Object.keys(g?.roles||{});
for(const frame of frames){
 if(!frame.id)continue;
 $("anchor").add(new Option("截至 "+frame.day.slice(5)+" · #"+frame.id,frame.id));
 for(const [code,stock] of Object.entries(frame.stocks))names.set(code,stock.name);
 for(const [k,g] of Object.entries(frame.groups)){
  if(codesFor(g).length)topics.set(k,g.name);
 }
}
$("anchor").value=end.id;
$("anchor").onchange=()=>{
 const id=$("anchor").value;
 const prior=frames.find(f=>String(f.id)===id);
 const keep=codesFor(prior?.groups?.[key]).length?"#"+new URLSearchParams({theme:key}):"";
 location.href=(offline?id+".html":"?run_id="+id)+keep;
};
const keys=Array.from(topics.keys()).sort((a,b)=>{
 const score=k=>codesFor(end.groups[k]).length;
 return score(b)-score(a)||a.localeCompare(b,"zh-CN");
});
let key=topics.has(params.get("theme"))?params.get("theme"):keys.find(k=>k[0]==="m"&&codesFor(end.groups[k]).length)||keys[0];
let selected=params.get("code"), index=frames.length-1;
const allCodes=()=>Array.from(new Set(frames.flatMap(f=>codesFor(f.groups?.[key]))));
function sortRow(code){
 const stock=end.stocks[code];
 if(!getRole(end,code))return 100;
 return stock.pool==="broken"?90:-(stock.streak||0);
}
function choose(topic, reset=true){
 key=topic;
 if(reset){selected=null;$("find").value="";index=frames.length-1}
 for(const button of document.querySelectorAll("[data-kind]")){
  const kind=button.dataset.kind;
  button.disabled=!keys.some(k=>k[0]===kind);
  button.setAttribute("aria-pressed",String(kind===key?.[0]));
  button.onclick=()=>choose(keys.find(k=>k[0]===kind));
 }
 const select=$("topic");
 select.replaceChildren();
 for(const k of keys.filter(k=>k[0]===key?.[0])){
  select.add(new Option(topics.get(k)+" · "+(end.groups[k]?.count??"—")+" 只涨停",k));
 }
 select.disabled=!key;
 if(key)select.value=key;
 render();
 const scroller=document.querySelector(".scroll");
 scroller.scrollLeft=scroller.scrollWidth;
}
function header(f){
 const g=f.groups?.[key];
 const count=!f.id?"缺档":g?.count!=null?g.count+" 只涨停":g?"数量待核":"缺题材";
 return '<th scope="col" class="'+(f===end?"today":"")+'">'+h(f.day.slice(5))+
   '<small>'+(f.id?"#"+f.id:"—")+'</small><em>'+h(count)+'</em></th>';
}
function cell(code,f,i){
 const group=f.groups?.[key], role=getRole(f,code), stock=f.stocks?.[code];
 if(!f.id)return "<td>缺档</td>";
 if(!group)return "<td>缺题材</td>";
 if(!role){
  const label=stock?"未匹配":f.pools_complete?"未入池":"池待核";
  return "<td>"+label+"</td>";
 }
 if(role.label==="池价冲突")return button(code,i,"unknown","待核实","池价冲突");
 const style=stock.pool==="broken"?"failed":role.label.includes("龙头")?"front":role.label==="补涨候选"?"follow":"sealed";
 const seal=stock.pool==="broken"?"未封":stock.streak?stock.streak+" 板":"封板";
 return button(code,i,style,seal,stock.pool==="broken"?"盘中触板":role.label);
}
function button(code,i,style,title,label){
 return '<td><button type="button" class="'+style+'" data-code="'+h(code)+'" data-index="'+i+
  '" aria-pressed="'+(code===selected&&index===i)+'"><b>'+h(title)+'</b><span>'+h(label)+'</span></button></td>';
}
function resultCell(code){
 const r=outcomes[code];
 if(!getRole(end,code)||!r)return "<td>不适用</td>";
 const style=r.status==="promoted"?"front":r.status==="unknown"?"unknown":"failed";
 return button(code,frames.length,style,resultNames[r.status],r.streak?r.streak+" 板":r.close_pct==null?"查看依据":r.close_pct.toFixed(2)+"%");
}
function details(){
 const target=$("detail");
 if(!selected){target.innerHTML="<h3>当日依据</h3><p>暂无可查看的记录。</p>";return}
 const f=frames[Math.min(index,frames.length-1)];
 const s=f.stocks[selected], g=f.groups[key], r=getRole(f,selected);
 const fields=[["首封",s.first_seal],["末封",s.last_seal],["开板",s.break_count==null?null:s.break_count+" 次"],
  ["成交额",money(s.amount_yuan)],["换手率",s.turnover_pct==null?null:Number(s.turnover_pct).toFixed(2)+"%"],["封单",money(s.seal_yuan)]];
 const evidence=s.evidence.map(item=>'<article><b>'+h(item.kind==="attribution"?"供应商归因":"公告")+'</b> · '+h(item.source)+
  '<p>'+h(item.title||item.summary)+'</p>'+(item.title&&item.summary&&item.summary!==item.title?'<p>'+h(item.summary)+'</p>':"")+
  '<small>首次发现 '+h(time(item.first_seen_at))+(item.published_at?" · 披露 "+h(time(item.published_at)):"")+'</small></article>').join("");
 const result=f===end&&outcomes?.[selected];
 target.innerHTML='<small>'+h(f.day)+' · #'+f.id+' · '+h(f.observed.slice(11,19))+(f.quality==="partial"?" · 部分缺失":"")+'</small>'+
  '<h2>'+h(s.name)+' <small>'+h(selected)+'</small></h2>'+
  '<div class="role"><b>'+h(g.name)+' · '+h(r.label)+'</b><p>'+h(r.basis)+'</p>'+
  (r.leader?'<p>对照前排　'+h(f.stocks[r.leader]?.name||r.leader)+'</p>':"")+'</div>'+
  (result?'<section class="outcome"><b>次日 · '+h(resultNames[result.status])+'</b><p>'+h(result.reason)+'</p>'+
   (result.close_pct!=null?'<p>开盘 '+h(result.open_pct)+'%　收盘 '+h(result.close_pct)+'%</p>':"")+
   (result.one_price?'<p>全天仅一个成交价，无法据此确认可买入。</p>':"")+'</section>':"")+
  '<div class="facts">'+fields.map(([k,v])=>'<div><small>'+k+'</small><b>'+h(v)+'</b></div>').join("")+'</div>'+
  '<section><h3>当日题材依据</h3><p>'+h(g.note)+'</p>'+
  (s.price_status==="ok"?"":'<p>当时收盘行情缺失或冲突，不能核验涨幅档位。</p>')+'</section>'+
  '<section><h3>归因与消息</h3>'+(evidence||'<p>本版未采到相关证据。</p>')+'</section>';
}
function compareRelay(active){
 const closed=active.filter(c=>end.stocks[c].pool==="closed"&&getRole(end,c).label!=="池价冲突").sort((a,b)=>sortRow(a)-sortRow(b));
 const front=closed.filter(c=>["梯队前排","龙头候选","并列龙头候选"].includes(getRole(end,c).label));
 const firsts=closed.filter(c=>end.stocks[c].streak===1);
 const followers=firsts.filter(c=>getRole(end,c).label==="补涨候选");
 const describe=code=>{
  const s=end.stocks[code], r=outcomes?.[code];
  const suffix=r?" → "+(r.status==="promoted"?r.streak+" 板":r.status==="not_closed"?"未续板":resultNames[r.status]):"";
  return s.name+" "+(s.streak?s.streak+" 板":"封板")+suffix;
 };
 const lines=[];
 for(const [label,list] of [["当日前排",front],["补涨候选",followers]]){
  if(list.length)lines.push(label+"　"+list.slice(0,3).map(describe).join("、")+(list.length>3?" 等 "+list.length+" 只":""));
 }
 if(outcomes&&firsts.length){
  const n=status=>firsts.filter(c=>outcomes[c]?.status===status).length;
  lines.push("首板接力　"+firsts.length+" 只中 "+n("promoted")+" 只晋级，"+(n("broken")+n("not_closed"))+" 只未续板，"+n("unknown")+" 只待核实。");
 }else if(!outcomes&&firsts.length&&front.length){
  lines.push("同组有 "+firsts.length+" 只首板。观察首封顺序和开板次数，谁能走出二板？");
 }else if(!lines.length&&closed.length){
  lines.push(end.groups[key].note||"当日角色证据不足。");
 }
 $("relay").hidden=!lines.length||!active.length;
 $("relay").querySelector("p").textContent=lines.join("\n");
}
function render(){
 const codes=allCodes().sort((a,b)=>sortRow(a)-sortRow(b)||
   (end.stocks[a]?.first_seal||"99").localeCompare(end.stocks[b]?.first_seal||"99")||a.localeCompare(b));
 const query=$("find").value.trim().toLowerCase();
 const matches=codes.filter(c=>(names.get(c)+c).toLowerCase().includes(query));
 if(!matches.includes(selected))selected=matches[0];
 if(selected&&!getRole(frames[Math.min(index,frames.length-1)],selected)){
  index=frames.findLastIndex(f=>getRole(f,selected));
 }
 const active=codesFor(end.groups[key]);
 compareRelay(active);
 $("heading").textContent=topics.get(key)||"暂无可比题材";
 $("subtitle").textContent=key?"截止日匹配 "+active.length+" 只 · 窗口内共 "+codes.length+" 只触板股":"当时没有可用的成员或归因记录。";
 $("axis").innerHTML='<tr><th scope="col">股票<small>日期 / 版本</small></th>'+frames.map(header).join("")+
  (outcomes?'<th scope="col">次日结果<small>收盘核验</small></th>':"")+'</tr>';
 $("grid").innerHTML=matches.map(c=>'<tr class="'+(c===selected?"selected":"")+'"><th scope="row">'+h(names.get(c))+'<small>'+h(c)+'</small></th>'+
  frames.map((f,i)=>cell(c,f,i)).join("")+(outcomes?resultCell(c):"")+'</tr>').join("");
 $("empty").hidden=matches.length>0;
 $("empty").textContent=codes.length?"没有匹配的股票，请清除搜索。":"本窗口没有可核验的触板记录。";
 if(outcomes){
  const results=active.map(c=>outcomes[c]).filter(Boolean);
  const count=k=>results.filter(r=>r.status===k).length;
  $("tally").textContent="本组 "+results.length+" 只 · 晋级 "+count("promoted")+" · 炸板 "+count("broken")+
   " · 池外未封 "+count("not_closed")+" · 待核实 "+count("unknown");
 }
 $("toggle").hash=new URLSearchParams({theme:key||"",code:selected||""}).toString();
 details();
}
$("grid").onclick=event=>{
 const b=event.target.closest("button[data-code]");
 if(!b)return;
 selected=b.dataset.code;
 index=Number(b.dataset.index);
 for(const row of $("grid").rows)row.classList.toggle("selected",row===b.closest("tr"));
 for(const el of $("grid").querySelectorAll("button"))el.setAttribute("aria-pressed",String(el===b));
 $("toggle").hash=new URLSearchParams({theme:key,code:selected}).toString();
 details();
 if(matchMedia("(max-width:1020px)").matches)$("detail").scrollIntoView({block:"nearest"});
};
$("topic").onchange=e=>choose(e.target.value);
$("find").oninput=render;
choose(key,false);
