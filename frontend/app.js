"use strict";
const $ = (id) => document.getElementById(id);
const names = {overview:"Обзор портфеля", market:"Анализ рынка", risk:"Риск-центр", trades:"Исполнения", research:"Лаборатория", logs:"Журнал системы"};
let page = "overview", selected = "BTCUSDT", snapshot = null, research = null, token = "", fetchId = 0;
let researchInterval = "1h";
const esc = (v) => String(v ?? "—").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const numeric = (v) => typeof v === "number" && Number.isFinite(v);
const num = (v, n=2) => numeric(v) ? v.toLocaleString("ru-RU",{minimumFractionDigits:n,maximumFractionDigits:n}) : "—";
const pct = (v) => numeric(v) ? num(100*v) + " %" : "—";
const time = (v) => numeric(v) ? new Date(v*1000).toISOString().slice(0,19).replace("T"," ") : "—";
const cash = (v) => numeric(v) ? num(v) + " USDT" : "—";
const row = (name,v) => '<div class="row"><span>'+esc(name)+'</span><span>'+esc(v)+'</span></div>';
const msg = (s) => '<div class="empty">'+esc(s)+'</div>';
const panel = (title,body,extra="") => '<section class="panel"><div class="panel-head"><h2>'+esc(title)+'</h2>'+extra+'</div>'+body+'</section>';
const card = (name,v) => '<div class="metric"><div class="label">'+esc(name)+'</div><strong>'+esc(v)+'</strong></div>';
const table = (headers,rows,empty) => rows?.length ? '<div class="scroll"><table><thead><tr>'+headers.map(h=>'<th scope="col">'+esc(h)+'</th>').join("")+'</tr></thead><tbody>'+rows.map(r=>'<tr>'+r.map((v,i)=>'<td class="'+(i===r.length-1?"wrap":"")+'">'+esc(v)+'</td>').join("")+'</tr>').join("")+'</tbody></table></div>' : msg(empty);
const ctxMarket = () => snapshot.markets[selected] || {};
const reasonText = (v) => ({
  "independent research evidence insufficient":"На независимой выборке торговое преимущество не подтверждено.",
  "insufficient closed history":"Недостаточно закрытых свечей для прогноза.",
  "within holding horizon":"Горизонт удержания открытой позиции ещё не истёк.",
  "no research artifact":"Для этой пары пока нет исследовательского артефакта.",
  "forecast model expired or from future":"Время обучения модели несовместимо с текущим прогнозом.",
  "entry, regime, distribution or net-edge requirement not met":"Данные рынка или чистое ожидание не прошли условия входа."
}[v] || v);
function tabSelector() {
  return '<div class="seg">'+["BTCUSDT","ETHUSDT"].map(s=>'<button data-symbol="'+s+'" class="'+(s===selected?"active":"")+'">'+s.replace("USDT","/USDT")+'</button>').join("")+'</div>';
}
function chartBox(id, data, empty) {
  return '<div class="chartbox"><canvas id="'+id+'" role="img" aria-label="'+esc(empty)+'"></canvas>'+(data?.length>1?"":msg(empty))+'</div>';
}
function chart(canvas, data, candles=false) {
  if (!canvas || !data || data.length<2) return;
  const rect=canvas.getBoundingClientRect(), w=rect.width,h=rect.height, dpr=window.devicePixelRatio||1;
  if (!w || !h) return;
  canvas.width=Math.round(w*dpr); canvas.height=Math.round(h*dpr);
  const c=canvas.getContext("2d"); c.scale(dpr,dpr);
  const vals=candles?data.flatMap(d=>[d.low,d.high]):data.map(d=>d.equity);
  if (!vals.every(numeric)) return;
  let lo=Math.min(...vals),hi=Math.max(...vals);
  const flat=hi===lo;
  const pad=flat ? Math.max(.03,Math.abs(hi)*.0001) : Math.max((hi-lo)*.08,.00001); lo-=pad;hi+=pad;
  const right=70,left=4,top=9,bottom=21,plot=w-left-right,ht=h-top-bottom;
  const y=(v)=>top+(hi-v)/(hi-lo)*ht, x=(i)=>left+(candles?(i+.5)/data.length:i/(data.length-1))*plot;
  c.font="10px Consolas, monospace"; c.lineWidth=1;
  for(let i=0;i<4;i++){const val=lo+(hi-lo)*i/3,yp=y(val);c.strokeStyle="#253239";c.beginPath();c.moveTo(left,yp);c.lineTo(w-right+2,yp);c.stroke();c.fillStyle="#94a5ac";c.fillText(num(val),w-right+7,yp+3);}
  if(candles){const cw=Math.max(1,plot/data.length*.65);data.forEach((d,i)=>{const col=d.close>=d.open?"#84e8c8":"#e89885";c.strokeStyle=col;c.fillStyle=col;c.beginPath();c.moveTo(x(i),y(d.low));c.lineTo(x(i),y(d.high));c.stroke();c.fillRect(x(i)-cw/2,Math.min(y(d.open),y(d.close)),cw,Math.max(1,Math.abs(y(d.close)-y(d.open))));});}
  else{c.beginPath();data.forEach((d,i)=>{if(i)c.lineTo(x(i),y(d.equity));else c.moveTo(x(i),y(d.equity));});c.strokeStyle="#84e8c8";c.lineWidth=2;c.stroke();}
  c.fillStyle="#94a5ac";const start=time(data[0].ts??data[0].timestamp),end=time(data.at(-1).ts??data.at(-1).timestamp);
  const sameMinute=start.slice(0,16)===end.slice(0,16);
  c.fillText(sameMinute?start.slice(11,19):start.slice(5,16),left,h-3);c.textAlign="right";c.fillText(sameMinute?end.slice(11,19):end.slice(5,16),w-right,h-3);
}
function marketPanel(){
  const m=ctxMarket(),bars=m.bars||[],s=m.signals?.[snapshot.account]||{};
  return panel("Рыночные свечи · 1ч",chartBox("prices",bars,"Ожидание закрытых свечей")+
    row("Лучший bid / ask",num(m.quote?.bid)+" / "+num(m.quote?.ask))+
    row("Время котировки",time(m.quote?.ts))+row("Последнее решение",m.decisions?.[snapshot.account]?.action || s.action)+row("Основание",reasonText(m.decisions?.[snapshot.account]?.reason || s.reason || m.error || "Ожидание данных")),tabSelector());
}
function render(){
  if(!snapshot)return;
  const p=snapshot.portfolio,m=ctxMarket(),s=m.signals?.[snapshot.account]||{},q=s.forecast||{};
  const positions=p.positions||[],fills=p.trades||[],list=p.decisions||[];
  $("title").textContent=names[page];
  $("status").textContent=({ONLINE:"●  Котировки поступают",WAITING_FOR_DATA:"○  Ожидание данных",DEGRADED:"●  Данные устарели / сбой"})[snapshot.status]||snapshot.status;
  $("status").className="status "+(snapshot.status==="ONLINE"?"good":"warn");
  const posTable=table(["Актив","Количество","Вход","Оценка PnL"],positions.map(x=>[x.symbol,num(x.qty,6),num(x.entry_price),cash(x.unrealized_pnl)]),"Открытых позиций нет.");
  let html="";
  if(page==="overview"){
    html='<section class="panel hero"><div><div class="label">Стоимость портфеля</div><div class="balance">'+esc(num(p.equity))+'<span class="unit">USDT</span></div><div class="hint">Свободно '+esc(cash(p.cash))+'</div></div>'+chartBox("equity",p.equity_history,"Для графика нужны две оценки портфеля")+'</section>'+
      '<div class="metrics">'+card("Результат",cash(p.total_pnl))+card("За день · UTC",cash(p.daily_pnl))+card("За неделю · UTC",cash(p.weekly_pnl))+card("Макс. просадка",pct(p.max_drawdown))+'</div>'+
      marketPanel()+'<div class="grid2">'+panel("Открытые позиции",posTable)+panel("Результаты с запуска",row("Доходность",pct(p.total_pnl/p.initial_capital))+row("Доля прибыльных закрытий",pct(p.win_rate))+row("Profit factor",num(p.profit_factor))+row("Sharpe",num(p.sharpe_ratio)))+'</div>';
  }else if(page==="market"){
    html=marketPanel()+'<div class="grid2">'+panel("Прогноз",row("Режим рынка",s.regime)+row("Статус проверки",s.evidence_status)+row("Ожидаемая чистая доходность",pct(s.expected_net_return))+row("Рост / нейтрально / падение",[pct(q.p_up??q.up),pct(q.p_flat??q.flat),pct(q.p_down??q.down)].join(" / "))+row("Версия модели",s.model_version))+
    panel("Индикаторы",Object.entries(s.indicators||{}).filter(([,v])=>numeric(v)).map(([k,v])=>row(k,num(v,4))).join("")||msg("Ожидание расчёта признаков."))+'</div>';
  }else if(page==="risk"){
    html='<div class="metrics">'+card("Текущая просадка",pct(p.drawdown))+card("Экспозиция",pct(p.exposure))+card("Дневной лимит использован",pct(p.daily_risk_consumption))+card("Kill switch",p.kill_switch?"Включён":"Выключен")+'</div>'+
    panel("Управление портфелем",row("Выбранный портфель",$("account").selectedOptions[0].text)+row("Допуск LIVE",snapshot.live_status)+row("Активные стратегии",snapshot.active_strategies.join(", ")||"Нет")+'<div class="actions"><button class="danger" id="kill">'+(p.kill_switch?"Снять остановку":"Остановить торговлю")+'</button><button id="auth">Токен оператора</button></div>')+
    panel("Решения риск-модуля",table(["Время UTC","Актив","Статус","Причина"],list.filter(x=>["REJECTED","BLOCKED"].includes(x.status)).map(x=>[time(x.timestamp),x.symbol,x.status,x.reason]),"Отклонённых заявок в последних решениях нет."));
  }else if(page==="trades"){
    html=panel("Виртуальные исполнения",table(["Время UTC","Актив","Сторона","Количество","Цена","Комиссия","Проскальзывание","PnL","Основание"],fills.map(x=>[time(x.timestamp),x.symbol,x.action,num(x.qty,7),num(x.price),cash(x.fee),cash(x.slippage_cost),cash(x.realized_pnl),x.reason]),"Исполнений в этом портфеле пока нет."))+
    panel("Последние решения",table(["Время UTC","Актив","Действие","Статус","Причина"],list.map(x=>[time(x.timestamp),x.symbol,x.action,x.status,x.reason]),"Ожидание первого решения."));
  }else if(page==="research"){
    const a=research?.assets?.[selected];
    html=panel("Независимая выборка",a?row("Статус",a.status)+row("Кандидат",a.selected_strategy)+row("Свечей",a.candles)+row("Причины решения",(a.reasons||[]).join(" · "))+table(["Стратегия","Сделки","Чистая доходность","Просадка","Profit factor"],Object.entries({...a.final,...a.baselines}).map(([k,v])=>[k,v.trades,pct(v.net_return),pct(v.max_drawdown),num(v.profit_factor)]),"Нет завершённых прогонов."):msg("Сохранённое исследование для этого актива отсутствует."),tabSelector());
    const periods='<div class="seg">'+["15m","1h","4h"].map(t=>'<button data-period="'+t+'" class="'+(t===researchInterval?"active":"")+'">'+t+'</button>').join("")+'</div>';
    html=panel("Параметры эксперимента",row("Режим","BACKTEST")+row("Период финального теста UTC",time(a?.test_first)+" — "+time(a?.test_end))+row("Комиссия за сторону",pct(research?.config?.fee))+row("Издержки полного оборота",pct(research?.config?.round_trip_fraction)),periods)+html;
    if(a)html+=panel("Стресс-тест выбранной стратегии", table(["Сценарий","Сделки","Чистая доходность","Просадка"], Object.entries(a.stress||{}).map(([k,v])=>[k,v.trades,pct(v.net_return),pct(v.max_drawdown)]),"Нет измерений."))+
    panel("Калибровка прогноза",table(["Модель","Brier","Log loss","Ошибка калибровки"],Object.entries(a.quality||{}).filter(([,v])=>v&&typeof v==="object"&&!Array.isArray(v)).map(([k,v])=>[k,num(v.brier,4),num(v.log_loss,4),num(v.ece,4)]),"Нет измерений."))+
    panel("Проверка калибровки по группам",table(["Прогнозов","Средняя уверенность","Доля верных прогнозов"],(a.quality?.calibrated?.reliability||[]).map(b=>[b.n,pct(b.confidence),pct(b.accuracy)]),"Нет групп."))+
    panel("Walk-forward · выбранная стратегия",table(["Начало UTC","Окончание UTC","Сделки","PnL, USDT"],(a.walk_forward||[]).map(f=>[time(f.first),time(f.last),f.trades?.[a.selected_strategy],num(f.pnl?.[a.selected_strategy],4)]),"Нет окон."))+
    panel("Вклад признаков",table(["Признак","Изменение log loss при перестановке"],Object.entries(a.feature_permutation_log_loss||{}).sort((a,b)=>b[1]-a[1]).map(([k,v])=>[k,num(v,6)]),"Нет измерений."));
  }else{
    html=panel("Фоновые процессы",table(["Процесс","Последняя проверка UTC","Статус"],(snapshot.jobs||[]).map(x=>[x.name,time(x.ts),x.state]),"Ожидание первого цикла."))+
      panel("Наблюдения системы",table(["Время UTC","Актив","Событие","Подробности"],snapshot.events.map(e=>[time(e.ts),e.symbol,e.kind,e.detail]),"Событий пока нет."))+
      panel("События портфеля",table(["Время UTC","Тип","Подробности"],(p.events||[]).map(e=>[time(e.timestamp),e.kind,e.detail||e.reason]),"Событий портфеля пока нет."));
  }
  $("view").innerHTML=html;
  chart($("prices"),m.bars,true);chart($("equity"),p.equity_history);
}
function note(v){$("notice").textContent=v;$("notice").className=v?"message warn":"";}
function access(){if(!$("access").open){$("token").value="";$("access").showModal();}}
async function refresh(){
  const id=++fetchId;
  try{
    const opts={headers:token?{Authorization:"Bearer "+token}:{}};
    const res=await fetch("/api/status/"+$("account").value,opts);
    if(id!==fetchId)return;
    if(res.status===401){note("Для доступа укажите токен оператора.");access();return;}
    if(!res.ok)throw Error();
    const data=await res.json();
    if(page==="research"){const r=await fetch("/api/research/"+researchInterval,opts);if(!r.ok)throw Error();research=await r.json();}
    if(id!==fetchId)return;
    snapshot=data;note("");render();
  }catch{if(id===fetchId){note("Связь с терминалом прервана. На экране последние полученные данные.");$("status").textContent="○  Нет соединения";}}
}
document.addEventListener("click",async e=>{
  const b=e.target.closest("button");if(!b)return;
  if(b.dataset.page){page=b.dataset.page;document.querySelectorAll("nav button").forEach(x=>x.classList.toggle("active",x===b));render();if(page==="research")refresh();}
  if(b.dataset.symbol){selected=b.dataset.symbol;render();}
  if(b.dataset.period){researchInterval=b.dataset.period;research=null;render();refresh();}
  if(b.id==="auth")access();
  if(b.id==="kill"){
    if(!token){access();return;}
    const enabled=!snapshot.portfolio.kill_switch;
    if(!confirm((enabled?"Включить":"Снять")+" остановку для выбранного виртуального портфеля?"))return;
    try{const r=await fetch("/api/kill",{method:"POST",headers:{"Content-Type":"application/json",Authorization:"Bearer "+token},body:JSON.stringify({account:$("account").value,enabled})});if(r.status===401){note("Токен отклонён.");access();}else if(r.ok)await refresh();else note("Команда отклонена.");}catch{note("Не удалось передать команду.");}
  }
});
$("access").addEventListener("close",()=>{if($("access").returnValue==="save"){token=$("token").value.trim();$("token").value="";refresh();}});
$("account").addEventListener("change",refresh);window.addEventListener("resize",render);
refresh();setInterval(()=>{if(!document.hidden&&!$("access").open)refresh();},10000);
