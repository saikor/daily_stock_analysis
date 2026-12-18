let watchTimer;
const periods={morning:"上午交易",afternoon:"下午交易",auction:"集合竞价",closed:"非交易时段",lunch:"午间休市",holiday:"非交易日",unknown:"交易日历待确认"};
const states={at_limit:"采样在板",below_after_touch:"触及后低于涨停价",below:"尚未触及涨停价",unknown:"限价待核实"};

function watchCard(stock,index,fresh,groups){
 const q=stock.quote;
 const label=!stock.supported?"代码暂不支持":stock.missing?"本轮无有效报价":!q?"待采样":!fresh?"历史报价":states[stock.state];
 const history=Object.entries(stock.events).map(([key,time])=>h(time.slice(11,19))+" "+states[key]);
 return `<article class="panel">
  <div class="toolbar"><h3>${h(stock.name)} <small>${h(stock.code)}</small></h3>
  ${badge(label,!fresh?"dim":stock.state==="at_limit"?"rose":stock.state==="below"?"":"amber")}</div>
  ${q?`<div class="quote"><b>${formatYuan(q.price_fen)}</b> ${pct((q.price_fen/q.pre_close_fen-1)*100)}
    <small>最高 ${formatYuan(q.high_fen)} · 涨停 ${formatYuan(q.limit_up_fen)}</small></div>
    <small>${fresh?"":"仅供回看 · "}报价 ${h(q.quote_at.slice(11,19))} · 接收 ${h(q.sampled_at.slice(11,19))} · <span data-age="${index}"></span></small>`:""}
  <p>${groups.length?groups.map(g=>badge(g.name+" · 池内至少 2 只在板")).join(" "):"池内同题材在板数待确认"}</p>
  <div class="conditions"><small>${h(stock.trade_date)} · #${stock.run_id} · ${h(stock.theme)} · 原判${h(choices[stock.call])}</small>
  <p><b>观察</b>　${h(stock.watch)}</p><p><b>失效</b>　${h(stock.invalidation)}</p></div>
  ${history.length?`<div class="history"><small>首次采到 · ${history.join(" ／ ")}</small></div>`:""}
  <button data-attempt="${stock.id}">查看原判断</button></article>`;
}

async function openWatch(refresh){
 selectTab("live");
 const ticket=revision,button=$("watch-refresh"),list=$("watch-list");
 const start=Date.now(),tick=performance.now();
 button.disabled=true;
 $("watch-count").textContent=refresh?"正在检查行情…":"正在读取计划…";
 $("watch-phase").textContent=$("watch-note").textContent=list.textContent="";
 let data;
 try{data=await api("watch",refresh?{}:undefined)}
 catch(err){
   if(ticket!==revision)return;
   $("watch-count").textContent="读取失败，已暂停显示报价。";
   button.textContent="重试";button.disabled=false;throw err;
 }
 if(ticket!==revision)return;
 const {stocks,total,period}=data;
 let lastKey,elapsed=0;
 function render(){
   elapsed=Math.max(elapsed,Date.now()-start,performance.now()-tick);
   const seconds=elapsed/1000,active=data.remaining>seconds;
   const cooldown=Math.max(0,Math.ceil(data.cooldown-seconds));
   button.disabled=data.can_sample&&active&&cooldown>0;
   button.textContent=button.disabled?cooldown+" 秒后刷新":active&&data.can_sample?"刷新报价":"重新检查";
   const flags=stocks.map(s=>active&&s.fresh&&s.age+seconds<data.max_age);
   const groups=stocks.map((s,i)=>flags[i]?s.confirmed.filter(g=>g.seconds>seconds):[]);
   const key=JSON.stringify([active,flags,groups]);
   if(lastKey!==key){
     lastKey=key;
     $("watch-phase").textContent=data.day+" · "+(data.remaining&&!active?"时段已结束":periods[period]);
     $("watch-count").textContent=total?`跟踪 ${stocks.length} / ${total} 只 · 有效报价 ${flags.filter(Boolean).length} 只`:"今天没有到期的盘后计划";
     $("watch-note").textContent=!total?"历史回看和首次放弃的股票不会进入观察池。":!active?"暂停采样，现有报价仅供回看。":
       data.failed?"本轮报价不可用，旧值仅供回看。":stocks.some(s=>s.missing)?"部分报价缺失或延迟，请稍后刷新。":
       stocks.some((s,i)=>s.quote&&!flags[i])?"过期报价仅供回看。":"请手动刷新报价，并对照原计划核实条件。";
     list.innerHTML=total?stocks.map((s,i)=>watchCard(s,i,flags[i],groups[i])).join(""):
       '<div class="empty">在下一交易日开盘前保存一条盘后计划，届时可在这里跟踪。<br><button data-tab="write">写判断</button></div>';
   }
   list.querySelectorAll("[data-age]").forEach(el=>{
     const age=stocks[el.dataset.age].age+seconds;
     el.textContent=age<0?"时间异常":Math.floor(age)+" 秒前";
   });
 }
 render();
 if(stocks.length&&data.remaining)watchTimer=setInterval(render,1000);
}
