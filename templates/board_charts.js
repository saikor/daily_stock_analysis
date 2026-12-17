function barText(b){
 const volume=b.volume_shares==null?"—":(b.volume_shares/10000).toFixed(2)+" 万股";
 return `${b.date}　开 ${formatYuan(b.open_fen)}　高 ${formatYuan(b.high_fen)}　低 ${formatYuan(b.low_fen)}　收 ${formatYuan(b.close_fen)}　量 ${volume} · ${sourceName(b.source)}`;
}
function candles(stock){
 const bars=stock.bars;
 if(!bars.length)return "<p>"+(stock.price_status==="mismatch"?"日线收盘价与本版不一致，暂停展示。":"暂缺可核验日线。")+"</p>";
 const top=Math.max(...bars.map(b=>b.high_fen)), bottom=Math.min(...bars.map(b=>b.low_fen));
 const volume=Math.max(1,...bars.map(b=>b.volume_shares||0));
 const step=344/Math.max(5,bars.length), width=Math.min(11,step*.62);
 const y=v=>10+91*(top-v)/Math.max(1,top-bottom);
 const body=bars.map((b,i)=>{
  const x=345-step*(bars.length-i-.5), color=b.close_fen>b.open_fen?"#ca5047":b.close_fen<b.open_fen?"#008573":"#748596";
  const start=Math.min(y(b.open_fen),y(b.close_fen)), size=Math.max(1.6,Math.abs(y(b.close_fen)-y(b.open_fen)));
  const height=32*(b.volume_shares||0)/volume;
  return `<g fill="${color}">
   <path d="M${x} ${y(b.high_fen)} V${y(b.low_fen)}" stroke="${color}"/>
   <rect x="${x-width/2}" y="${start}" width="${width}" height="${size}"/>
   <rect x="${x-width/2}" y="${145-height}" width="${width}" height="${height}" opacity=".73"/>
   <rect x="${x-step/2}" y="0" width="${step}" height="146" tabindex="0" data-bar="${i}" aria-label="${h(barText(b))}"/>
  </g>`;
 }).join("");
 const latest=bars.at(-1);
 const ratio=bars.length>1&&bars.at(-2).volume_shares&&latest.volume_shares!=null?
    " · 量为上根的 "+(latest.volume_shares/bars.at(-2).volume_shares).toFixed(2)+" 倍":"";
 return `<div class="line"><h3>日 K 与成交量</h3><small>未复权 · ${bars.length} 根${ratio}</small></div>
  <svg class="price-chart" viewBox="0 0 400 168" role="group" aria-label="日线图，用方向指针或键盘焦点查看价格">
  <path d="M0 10H345M0 56H345M0 102H345M0 145H345" stroke="#e1eaee" stroke-dasharray="4 3"/>
  <g font-size="11.5" fill="#587281"><text x="398" text-anchor="end" y="14">${formatYuan(top)}</text>
  <text x="398" text-anchor="end" y="103">${formatYuan(bottom)}</text><text x="0" y="163">${bars.length>1?compact(bars[0].date):""}</text>
  <text x="345" text-anchor="end" y="163">${compact(latest.date)}</text></g>${body}</svg>
  <div id="bar-note">${h(barText(latest))}</div>
  <small>仅绘制已采交易日${latest.observed_at?" · 末根采集于 "+h(when(latest.observed_at)):""}</small>`;
}
function trailHTML(series){
 return series.trail.map((v,i)=>`<span class="${hit(v)?"hit":v==="未封"?"fail":""}" title="${insights.dates[i]} · ${h(v)}"><small>${compact(insights.dates[i])}</small>${v==="未入池"?"·":v==="未知"?"?":h(v)}</span>`).join("");
}
