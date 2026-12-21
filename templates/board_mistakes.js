{% raw %}
// The private index contains first decisions only. Never load it in the retry document.
const biasName={missed:"漏判晋级",overestimated:"误判晋级"};
const canRetry=a=>["promoted","broken","not_closed"].includes(a.outcome?.status);
const retryLink=a=>canRetry(a)?'<a class="button primary" href="?retry='+a.id+'">隐藏答案重做</a>':"";
let firstCalls=[],category="",selectedFirst=null;

function filterOptions(id,label,values){
 const input=$(id);
 input.replaceChildren(new Option(label,""));
 for(const value of new Set(values))input.add(new Option(value,value));
}
async function openMistakes(){
 selectTab("mistakes");
 const ticket=revision;
 $("mistakeTools").hidden=true;
 $("mistakeList").innerHTML=empty("正在读取首答…");
 $("mistakeDetail").replaceChildren();
 const {items}=await api("mistakes");
 if(ticket!==revision)return;
 firstCalls=items;
 filterOptions("roleFilter","全部角色",items.map(a=>a.role));
 filterOptions("tagFilter","全部标签",items.map(a=>a.tag||"未标记"));
 $("mistakeTools").hidden=false;
 selectedFirst=null;
 await resetMistakes();
}
function resetMistakes(){
 for(const el of $("mistakeFilters").querySelectorAll("select,input"))el.value="";
 category=firstCalls.some(a=>a.grade==="wrong")?"wrong":"";
 return filterMistakes();
}
async function filterMistakes(){
 const query=$("logicQuery").value.trim().toLowerCase(),invalid=$("invalidQuery").value.trim().toLowerCase();
 const matches=firstCalls.filter(a=>
   (!$("practiceMode").value||a.mode===$("practiceMode").value)&&
   (!$("roleFilter").value||a.role===$("roleFilter").value)&&
   (!$("tagFilter").value||(a.tag||"未标记")===$("tagFilter").value)&&
   (!$("biasFilter").value||a.bias===$("biasFilter").value)&&
   (!query||[a.name,a.code,a.theme,a.reason].join(" ").toLowerCase().includes(query))&&
   (!invalid||a.invalidation.toLowerCase().includes(invalid)));
 $("grades").innerHTML=["","wrong","correct","skip","pending","unknown"].map(g=>
   '<button data-grade="'+g+'" aria-pressed="'+(category===g)+'">'+(gradeName[g]||"全部首答")+
   ' <b>'+matches.filter(a=>!g||a.grade===g).length+'</b></button>').join("");
 const counts=new Map();
 for(const a of matches.filter(a=>a.grade==="wrong")){
   const tag=a.tag||"未标记";
   counts.set(tag,(counts.get(tag)||0)+1);
 }
 const rows=matches.filter(a=>!category||a.grade===category);
 const summary=[...counts].sort((a,b)=>b[1]-a[1]).map(([tag,n])=>tag+" "+n).join(" · ");
 $("mistakeSummary").textContent="当前显示 "+rows.length+" 条"+(summary?"　｜　筛选范围内的错题标签　"+summary:"");
 $("mistakeList").innerHTML=rows.map(a=>'<button class="row" data-first="'+a.id+'">'+
   '<span class="between"><b>'+h(a.name)+' <small>'+h(a.code)+'</small></b>'+
   badge(biasName[a.bias]||gradeName[a.grade],a.bias?"rose":a.grade==="correct"?"":"dim")+'</span>'+
   '<small class="line">'+h(a.trade_date)+" · "+h(a.theme)+" · "+h(a.role)+'</small>'+
   '<small>'+h(a.tag||"未标记")+" · 重做 "+a.repeats+" 次</small></button>").join("")||
   empty(firstCalls.length?"没有符合条件的首答，可重置筛选。":"还没有首答，请先在“写判断”保存练习。");
 if(!rows.length){
   revision++;selectedFirst=null;
   $("mistakeDetail").innerHTML=empty("选择一条首答查看当时的判断。");
   return;
 }
 const chosen=rows.find(a=>a.id===selectedFirst)||rows[0];
 if(chosen.id!==selectedFirst)await showFirst(chosen.id);
 else markFirst();
}
function markFirst(){
 for(const b of $("mistakeList").children)b.setAttribute("aria-pressed",String(Number(b.dataset.first)===selectedFirst));
}
function decisionPanel(a,title){
 const o=a.outcome,c=a.card;
 const fields=[["判断依据",a.reason],["观察条件",a.watch],["失效条件",a.invalidation],["复盘标签",a.tag],["笔记",a.note]];
 return '<article class="decisionCard"><div class="between"><h3>'+h(title)+'</h3>'+gradeBadge(a)+'</div>'+
   '<h2>'+h(a.name)+' <small>'+h(a.code)+'</small></h2>'+
   '<small>'+h(a.trade_date)+" · "+modes[a.mode]+" · 档案 #"+a.run_id+'</small>'+
   '<p>'+h(a.theme)+' · '+h(a.streak??"未知")+' 板 · 首封 '+h(c.first_seal)+' · 开板 '+h(c.break_count)+' 次</p>'+
   '<div class="verdict"><b>'+choices[a.call]+' · '+h(a.role)+'</b><p>次日　'+
   (o?h(statusName[o.status])+' · 收盘涨幅 '+pct(o.close_pct)+' · #'+o.run_id:"待揭晓")+'</p>'+
   (o?'<small>'+h(o.reason)+'</small>':"")+'</div>'+
   '<dl>'+fields.filter(([,v])=>v).map(([k,v])=>'<dt>'+k+'</dt><dd>'+h(v)+'</dd>').join("")+'</dl></article>';
}
async function showFirst(id){
 const ticket=++revision;
 selectedFirst=id;markFirst();
 const target=$("mistakeDetail");
 target.innerHTML=empty("正在读取判断…");
 const a=await api("attempts/"+id);
 if(ticket!==revision)return;
 const opposite={wrong:"correct",correct:"wrong"}[grade(a)];
 const peers=firstCalls.filter(b=>b.grade===opposite);
 const rank=b=>2*Number(b.theme===a.theme)+Number(b.streak===a.streak);
 peers.sort((x,y)=>rank(y)-rank(x));
 target.innerHTML='<div class="between"><h2>首答 #'+a.id+'</h2><div class="flow">'+
   '<button data-attempt="'+a.id+'">'+(a.outcome?"查看记录与笔记":"去记录揭晓")+'</button>'+retryLink(a)+'</div></div>'+
   (!canRetry(a)?'<p>仅在首答揭晓且结果明确后可按原资料重做。</p>':"")+
   (peers.length?'<label class="compareLabel">从全部首答选取对照，优先同题材、同板数<select id="peer" aria-label="选择对照首答"></select></label>':
   opposite?'<p>暂无'+gradeName[opposite]+'的首答可对照。</p>':"")+
   '<div class="decisionPair">'+decisionPanel(a,"我的首答")+'<div id="peerCase" hidden></div></div>';
 if(!peers.length)return;
 const picker=$("peer");
 picker.add(new Option("不对照",""));
 for(const b of peers)picker.add(new Option(gradeName[b.grade]+" · "+b.name+" "+b.trade_date+" · "+b.theme+" · "+(b.streak??"未知")+" 板",b.id));
 picker.onchange=guard(async()=>{
   const token=++revision,other=$("peerCase");
   other.hidden=!picker.value;
   if(!picker.value)return;
   other.innerHTML=empty("正在读取对照…");
   const peer=await api("attempts/"+picker.value);
   if(token===revision)other.innerHTML=decisionPanel(peer,"对照首答 #"+peer.id);
 });
}
$("grades").onclick=guard(async e=>{
 const button=e.target.closest("[data-grade]");
 if(!button)return;
 category=button.dataset.grade;
 if(category!=="wrong")$("biasFilter").value="";
 await filterMistakes();
});
$("mistakeFilters").oninput=guard(async e=>{
 if(e.target.id==="biasFilter"&&e.target.value)category="wrong";
 await filterMistakes();
});
$("resetMistakes").onclick=guard(resetMistakes);
$("mistakeList").onclick=guard(async e=>{
 const button=e.target.closest("[data-first]");
 if(!button)return;
 await showFirst(Number(button.dataset.first));
 if(innerWidth<731&&tab==="mistakes")$("mistakeDetail").scrollIntoView();
});

async function openRetry(id){
 document.body.classList.add("retrying");
 document.querySelector("nav").hidden=true;
 $("back").href="?tab=mistakes";
 $("back").textContent="返回错题回看";
 $("write").querySelector(".toolbar").hidden=true;
 if(!/^[1-9]\d*$/.test(id))throw Error("首答编号无效。");
 const card=await api("attempts/"+id+"/retry");
 view={cards:[card]};
 $("work").hidden=false;
 $("intro").hidden=false;
 $("intro").textContent="按首答资料重做　"+card.trade_date+" · 档案 #"+card.run_id+"　提交后对照首答与已锁定的次日结果。";
 choose(card);
 $("saveHint").textContent="另存为历史回看，不改变首答统计。";
}
function showComparison({first,retry}){
 active=null;
 $("write").hidden=true;
 $("retryComparison").hidden=false;
 $("retryComparison").innerHTML='<div class="toolbar"><h2>首答与重做对照</h2>'+
   badge("已另存为重做 #"+retry.id+" · 首答统计不变")+'</div>'+
   '<div class="panel"><p>两次判断均使用首答档案 #'+first.run_id+' 和已锁定的次日结果 #'+first.outcome.run_id+'。</p>'+
   '<div class="decisionPair">'+decisionPanel(first,"首答 #"+first.id)+decisionPanel(retry,"本次重做 #"+retry.id)+'</div></div>';
 window.scrollTo(0,0);
}
{% endraw %}
