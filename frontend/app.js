"use strict";
const $ = (id) => document.getElementById(id);
const publicPaper = Boolean(document.querySelector('meta[name="deployment-mode"][content="public-paper"]'));
const names = {overview:"Обзор портфеля", market:"Анализ рынка", risk:"Риск-центр", trades:"Исполнения", research:"Лаборатория", logs:"Журнал системы", real:"Биржевой счёт"};
if(publicPaper){
  delete names.real;
  delete names.logs;
  document.querySelectorAll(".local-only").forEach(element=>element.remove());
}
let page = "overview", selected = "BTCUSDT", snapshot = null, research = null, token = "", fetchId = 0;
let researchInterval = "1h";
let researchSymbol = "BTCUSDT", statement = null, realFeedback = "", importing = false, syncing = false, realLoading = false;
let publicFailed = false, viewScope = "";
const esc = (v) => String(v ?? "—").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const numeric = (v) => typeof v === "number" && Number.isFinite(v);
const num = (v, n=2) => numeric(v) ? v.toLocaleString("ru-RU",{minimumFractionDigits:n,maximumFractionDigits:n}) : "—";
const pct = (v) => numeric(v) ? num(100*v) + " %" : "—";
const time = (v) => numeric(v) ? new Date(v*1000).toISOString().slice(0,19).replace("T"," ") : "—";
const cash = (v) => {
  if(!numeric(v))return "—";
  const digits=v!==0&&Math.abs(v)<.01?Math.min(10,Math.ceil(-Math.log10(Math.abs(v)))+1):2;
  return num(v,digits)+" USDT";
};
const price = (v) => num(v, Math.abs(v)<.0001?10:Math.abs(v)<.01?7:Math.abs(v)<1?5:2);
const row = (name,v) => '<div class="row"><span>'+esc(name)+'</span><span>'+esc(v)+'</span></div>';
const msg = (s) => '<div class="empty">'+esc(s)+'</div>';
const panel = (title,body,extra="") => '<section class="panel"><div class="panel-head"><h2>'+esc(title)+'</h2>'+extra+'</div>'+body+'</section>';
const card = (name,v) => '<div class="metric"><div class="label">'+esc(name)+'</div><strong>'+esc(v)+'</strong></div>';
const table = (headers,rows,empty) => rows?.length ? '<div class="scroll"><table><thead><tr>'+headers.map(h=>'<th scope="col">'+esc(h)+'</th>').join("")+'</tr></thead><tbody>'+rows.map(r=>'<tr>'+r.map((v,i)=>'<td class="'+(i===r.length-1?"wrap":"")+'">'+esc(v)+'</td>').join("")+'</tr>').join("")+'</tbody></table></div>' : msg(empty);
const ctxMarket = () => snapshot.markets[selected] || {};
const actionText = (v) => ({BUY:"Покупка",SELL:"Продажа",NO_TRADE:"Пропуск",HOLD:"Удержание"})[v]||v;
const decisionStatus = (v) => ({OBSERVED:"Наблюдение",BLOCKED:"Заблокировано",REJECTED:"Отклонено",FILLED:"Исполнено",PARTIAL:"Исполнено частично"})[v]||v;
const reasonText = (v) => ({
  "independent research evidence insufficient":"На независимой выборке торговое преимущество не подтверждено.",
  "insufficient closed history":"Недостаточно закрытых свечей для прогноза.",
  "within holding horizon":"Горизонт удержания открытой позиции ещё не истёк.",
  "no research artifact":"Для этой пары пока нет исследовательского артефакта.",
  "forecast model expired or from future":"Время обучения модели несовместимо с текущим прогнозом.",
  "net profit probability at or below threshold":"Оценка шанса чистой прибыли не превышает порог входа.",
  "net profit probability above threshold":"Оценка шанса чистой прибыли превысила порог входа.",
  "estimated net gain does not exceed uncertainty":"Ожидаемая чистая доходность укладывается в погрешность оценки.",
  "positive net expectancy above uncertainty":"Ожидаемая чистая доходность превышает погрешность оценки.",
  "insufficient comparable completed setups":"Недостаточно завершённых похожих ситуаций для оценки доходности.",
  "INSUFFICIENT_NET_EDGE":"Ожидаемая чистая доходность не превышает погрешность оценки.",
  "INSUFFICIENT_NET_EDGE_AT_QUOTE":"По текущей котировке чистая доходность не превышает погрешность.",
  "PARTIAL_EXIT_WOULD_LEAVE_DUST":"Доступный объём оставил бы позицию ниже биржевого минимума. Выход ожидает новой котировки.",
  "next-open entry window passed":"Окно входа после открытия новой свечи завершилось.",
  "PROFIT_PROBABILITY_THRESHOLD":"Вероятность чистой прибыли не выше порога риска.",
  "INVALID_PROFIT_PROBABILITY":"Отсутствует допустимая оценка вероятности чистой прибыли.",
  "MINIMUM_ORDER":"Объём заявки меньше биржевого минимума.",
  "MAX_POSITIONS":"Достигнут лимит одновременно открытых позиций.",
  "KILL_SWITCH":"Оператор остановил торговлю для этого портфеля.",
  "LOSS_STREAK_COOLDOWN":"Действует пауза после серии убытков.",
  "HIGHER_RANKED_POSITION_OPENED":"Портфель открыл позицию по паре с более высокой оценкой.",
  "AWAITING_MARKET_RANKING":"Сканер сравнивает подходящие пары перед выбором позиции.",
  "HOLDING_HORIZON":"Достигнут плановый срок удержания позиции.",
  "entry, regime, distribution or net-edge requirement not met":"Данные рынка или чистое ожидание не прошли условия входа."
}[v] || v);
function tabSelector() {
  if(page==="research")return '<div class="seg">'+["BTCUSDT","ETHUSDT"].map(s=>'<button data-research-symbol="'+s+'" class="'+(s===researchSymbol?"active":"")+'">'+s.replace("USDT","/USDT")+'</button>').join("")+'</div>';
  const symbols=Object.keys(snapshot.markets);
  if(!symbols.length)return "";
  return '<label class="instrument">Пара <select id="market-symbol">'+symbols.map(key=>{
    const m=snapshot.markets[key];
    return '<option value="'+esc(key)+'"'+(key===selected?' selected':'')+'>'+esc(m.base&&m.quote_asset?m.base+"/"+m.quote_asset:key)+'</option>';
  }).join("")+'</select></label>';
}
function chartBox(id, data, empty) {
  if(!data||data.length<2)return '<div class="chartbox chart-empty">'+msg(empty)+'</div>';
  const first=data[0],last=data.at(-1);
  const description=id==="prices"
    ? "Часовые свечи "+selected+" в USDT. Первое закрытие "+price(first.close)+", последнее "+price(last.close)+"."
    : "Стоимость портфеля. Начало "+cash(first.equity)+", конец "+cash(last.equity)+".";
  return '<div class="chartbox"><canvas id="'+id+'" role="img" aria-label="'+esc(description)+'"></canvas></div>';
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
  const flat=hi===lo, flatValue=hi;
  const pad=flat ? Math.max(Number.EPSILON,Math.abs(hi)*.0001) : (hi-lo)*.08; lo-=pad;hi+=pad;
  const right=candles?83:70,left=4,top=9,bottom=21,plot=w-left-right,ht=h-top-bottom;
  const y=(v)=>top+(hi-v)/(hi-lo)*ht, x=(i)=>left+(candles?(i+.5)/data.length:i/(data.length-1))*plot;
  c.font="10px Consolas, monospace"; c.lineWidth=1;
  const ticks=flat?[flatValue]:Array.from({length:4},(_,i)=>lo+(hi-lo)*i/3);
  for(const val of ticks){const yp=y(val);c.strokeStyle="#253239";c.beginPath();c.moveTo(left,yp);c.lineTo(w-right+2,yp);c.stroke();c.fillStyle="#94a5ac";c.fillText(candles?price(val):num(val),w-right+7,yp+3);}
  if(candles){const cw=Math.max(1,plot/data.length*.65);data.forEach((d,i)=>{const col=d.close>=d.open?"#84e8c8":"#e89885";c.strokeStyle=col;c.fillStyle=col;c.beginPath();c.moveTo(x(i),y(d.low));c.lineTo(x(i),y(d.high));c.stroke();c.fillRect(x(i)-cw/2,Math.min(y(d.open),y(d.close)),cw,Math.max(1,Math.abs(y(d.close)-y(d.open))));});}
  else{c.beginPath();data.forEach((d,i)=>{if(i)c.lineTo(x(i),y(d.equity));else c.moveTo(x(i),y(d.equity));});c.strokeStyle="#84e8c8";c.lineWidth=2;c.stroke();}
  c.fillStyle="#94a5ac";const start=time(data[0].ts??data[0].timestamp),end=time(data.at(-1).ts??data.at(-1).timestamp);
  const sameMinute=start.slice(0,16)===end.slice(0,16);
  c.fillText(sameMinute?start.slice(11,19):start.slice(5,16),left,h-3);c.textAlign="right";c.fillText(sameMinute?end.slice(11,19):end.slice(5,16),w-right,h-3);
}
function marketPanel(){
  const m=ctxMarket(),bars=m.bars||[],s=m.signals?.[snapshot.account]||{};
  return panel("Рыночные свечи · 1ч · USDT",chartBox("prices",bars,"Ожидание закрытых свечей")+
    row("Лучший bid / ask",price(m.quote?.bid)+" / "+price(m.quote?.ask))+
    (m.bridge?row("Пересчёт в USDT",m.bridge):"")+
    row("Время котировки",time(m.quote?.ts))+row("Последнее решение",m.decisions?.[snapshot.account]?.action || s.action)+row("Основание",reasonText(m.decisions?.[snapshot.account]?.reason || s.reason || m.error || "Ожидание данных")),tabSelector());
}
function scannerPanel(full=false){
  const scan=snapshot.scanner||{};
  const stats='<div class="scanner-stats">'+[
    ["Пар на площадке",scan.listed],["Прошли фильтры",scan.eligible],
    ["Проверено за час",scan.checked_this_hour],["С оценкой",scan.estimated_this_hour],
    ["Доходность выше погрешности",scan.positive_edge]
  ].map(([label,n])=>'<div><b>'+esc(n??"—")+'</b><span>'+esc(label)+'</span></div>').join("")+'</div>';
  const ranking=(scan.ranking||[]).slice(0,full?20:3);
  const headers=full?["Пара","Чистая доходность EV","Погрешность","EV за вычетом погрешности","Шанс прибыли","Прибыльных / аналогов","Оценка UTC"]:["Пара","Чистая EV","EV за вычетом погрешности"];
  const records=ranking.map(item=>{
    const pair=item.base+"/"+item.quote_asset, expected=numeric(item.net_edge)?pct(item.expected_net_return):"—";
    return full?[pair,expected,numeric(item.net_edge)?pct(item.uncertainty):"—",pct(item.net_edge),pct(item.profit_probability),(item.wins??"—")+" / "+(item.sample_size??"—"),time(item.evaluated_at)]:[pair,expected,pct(item.net_edge)];
  });
  let details=table(headers,records,"Ожидание оценок текущего часа.");
  if(full){
    const reasons=Object.entries(scan.excluded||{}).sort((a,b)=>b[1]-a[1]);
    if(reasons.length)details+='<details><summary>Исключения первичного отбора</summary>'+reasons.map(([k,n])=>row(k,n)).join("")+'</details>';
    if((scan.currencies||[]).length)details+=row("Валюты котировки",scan.currencies.join(", "));
  }
  return panel("Сканер спотового рынка",stats+details+
    '<p class="hint">Покупка допустима, когда ожидаемая доходность после затрат превышает погрешность. Обновлено '+esc(time(scan.ts))+' UTC.</p>',
    full?"":'<a class="text-link" href="#market">Все оценки →</a>');
}
function venueLinks(){
  return panel("Binance Kazakhstan",
    '<div class="venues"><a href="https://www.binance.com/ru-KZ/fiat/deposit/KZT" target="_blank" rel="noopener noreferrer">Пополнить в тенге на Binance ↗</a>'+
    '<a href="https://www.binance.com/ru-KZ/blog/all/1954097415191889954" target="_blank" rel="noopener noreferrer">Как пополнить счёт ↗</a></div>'+
    '<p class="hint">Войдите в свой аккаунт Binance Kazakhstan, чтобы выбрать способ пополнения и получить реквизиты для своего счёта.</p>');
}
function readinessPanel(data){
  if(!data)return "";
  const gates=Array.isArray(data.gates)?data.gates:[];
  return panel("Готовность к реальному исполнению",
    row("Статус",data.status)+row("Полных последовательных дней PAPER",data.paper_days)+
    row("Независимых закрытых позиций",data.closed_positions)+
    table(["Проверка","Результат","Основание"],gates.map(g=>[g.label,g.passed?"Пройдена":"Требует подтверждения",g.detail]),"Ожидание результатов проверок."));
}
function exchangeBalance(connection){
  const balance=connection?.balance;
  let values=balance?
    row("Всего по кошелькам Binance",cash(balance.total_usdt))+
    row("Свободные USDT на споте",cash(balance.spot_free_usdt))+
    row("Заблокированные USDT на споте",cash(balance.spot_locked_usdt))+
    row("Снимок UTC",time(balance.asof)):
    msg("Остатки от Binance Kazakhstan пока не получены.");
  if(balance?.wallets?.length){
    values+='<details><summary>Распределение по кошелькам</summary>'+
      table(["Кошелёк","Оценка","Состояние"],balance.wallets.map(w=>[w.wallet,cash(w.balance_usdt),w.active?"Активен":"Неактивен"]),"")+'</details>';
  }
  if(balance?.wallet_detail)values+='<p class="hint">'+esc(balance.wallet_detail)+'</p>';
  const status=connection?.configured?"Ключ чтения задан":"Ключ чтения не настроен";
  return panel("Баланс по API · только чтение",row("Подключение",status)+values+
    '<div class="actions"><button id="real-sync"'+(syncing||!connection?.configured?' disabled':'')+'>'+(syncing?"Получаем баланс…":"Получить баланс Binance")+'</button></div>'+
    '<details><summary>Настройка ключа чтения</summary><p>В аккаунте с тегом Binance Kazakhstan создайте API-ключ только для чтения. Для разового обновления запустите <code>scripts/binance-readonly.ps1</code>. Для обновления из терминала задайте <code>REAL_BINANCE_KZ_UID</code>, <code>REAL_BINANCE_KZ_READ_KEY</code> и <code>REAL_BINANCE_KZ_READ_SECRET</code> в окружении процесса и перезапустите его.</p></details>');
}
function transactionPanel(history){
  const body=history?row("Период UTC",time(history.first_ts)+" — "+time(history.last_ts))+
    row("Операций в файле",history.rows)+row("Активы",(history.assets||[]).join(", "))+
    table(["UTC","Кошелёк","Операция","Актив","Изменение, ед."],(history.recent||[]).map(r=>[time(r.timestamp),r.account,r.operation,r.asset,r.change]),"Нет операций для отображения.")+
    '<p class="hint">Показаны последние 15 операций файла. Для расчёта PnL добавьте выписку с начальным и конечным капиталом и внешними переводами.</p>':
    msg("После импорта истории транзакций Binance здесь появятся операции и изменения по каждому активу.");
  return panel("История транзакций Binance",body);
}
function liveExecutionPanel(ledger){
  if(!ledger)return "";
  if(ledger.ledger_status==="UNREADABLE")return panel("Реальные исполнения терминала",msg("Реестр реальных исполнений недоступен."));
  const closed=ledger.closed_positions||[],pending=ledger.pending_orders||[],opened=ledger.open_positions||[];
  const orderPositions=new Map(opened.map(p=>[p.id,p.symbol]).concat(closed.map(p=>[p.position_id,p.symbol])));
  let body=row("Заявок в ожидании сверки",pending.length)+row("Открытых позиций",opened.length)+row("Закрытых позиций",closed.length);
  if(closed.length) {
    const verified=ledger.pnl_verified && closed.every(p=>p.net_pnl_usdt!=null && Number.isFinite(Number(p.net_pnl_usdt)));
    body+=row("Суммарный результат закрытых сделок",verified?cash(closed.reduce((total,p)=>total+Number(p.net_pnl_usdt),0)):"Ожидается оценка комиссий");
  }
  if(closed.length)body+=table(["Закрытие UTC","Пара","Чистый PnL, USDT"],closed.slice(-15).reverse().map(p=>[time(p.closed_at),p.symbol,p.net_pnl_usdt??"—"]),"");
  if(opened.length)body+=table(["Открытая пара","Количество","Состояние"],opened.map(p=>[p.symbol,p.qty,p.status]),"");
  body+=table(["Заявка UTC","Пара","Сторона","Исполнено, ед.","Состояние"],(ledger.recent_orders||[]).map(o=>[time(o.created_at),orderPositions.get(o.pos)||"—",o.side,o.filled_qty??"—",o.venue_status||o.state]),"Терминал ещё не зарегистрировал реальных заявок.");
  if(!ledger.pnl_verified)body+='<p class="hint">Оценка комиссий неполная. PnL соответствующих позиций ожидает сверки.</p>';
  return panel("Реальные исполнения терминала",body);
}
function realAccountPage(){
  if(!token)return panel("Доступ к данным счёта",'<p class="hint">'+esc(realFeedback||"Для просмотра остатков и импорта выписки введите локальный токен оператора.")+'</p>'+
    '<div class="actions"><button class="accent" id="auth">Ввести токен</button></div>')+venueLinks();
  if(!statement)return panel("Данные счёта",msg(realFeedback||(realLoading?"Запрашиваем сводку…":"Ожидание ответа терминала."))+
    '<div class="actions"><button id="real-reload">Обновить</button><button id="lock-account">Закрыть доступ</button></div>')+venueLinks();
  const d=statement, imported=d.status==="STATEMENT_IMPORTED";
  const cards='<div class="metrics">'+card("Капитал по выписке",cash(d.equity_usdt))+card("Пополнения",cash(d.deposits_usdt))+
    card("Выводы",cash(d.withdrawals_usdt))+card("PnL периода",cash(d.pnl_usdt))+'</div>';
  const details=imported?row("Площадка","Binance Kazakhstan")+row("Период UTC",time(d.period_start)+" — "+time(d.period_end))+
    row("Начальный капитал",cash(d.opening_equity_usdt))+row("Чистый внешний поток",cash(d.net_external_flow_usdt))+
    row("Денежные потоки",d.flows_complete?"Полнота подтверждена":"Полнота не подтверждена, PnL недоступен"):
    msg("Выписка пока не импортирована. Для оценки капитала и результата загрузите данные выбранного счёта.");
  return (realFeedback?'<p class="message" role="status">'+esc(realFeedback)+'</p>':"")+cards+
    '<div class="grid2">'+panel("Последняя выписка",details+'<div class="actions"><button class="accent" id="open-import">Импортировать CSV</button><button id="lock-account">Закрыть доступ</button></div>')+
    exchangeBalance(d.binance_readonly)+'</div>'+liveExecutionPanel(d.live_execution)+transactionPanel(d.transaction_history)+venueLinks()+readinessPanel(d.readiness||snapshot?.readiness);
}
function replaceView(html, scope){
  const view=$("view"), same=scope===viewScope;
  const expanded=same?new Set(Array.from(view.querySelectorAll("details[open] > summary"),s=>s.textContent)):new Set();
  const controls="button,select,a,summary,.scroll";
  const active=document.activeElement;
  const identity=el=>el.tagName+"|"+(el.id||el.getAttribute("href")||el.getAttribute("data-period")||el.getAttribute("data-research-symbol")||el.getAttribute("aria-label")||el.textContent);
  const focused=same&&view.contains(active)?identity(active):null;
  const offsets=same?Array.from(view.querySelectorAll(".scroll"),el=>el.scrollLeft):[];
  viewScope=scope;
  view.innerHTML=html;
  for(const summary of view.querySelectorAll("details > summary"))summary.parentElement.open=expanded.has(summary.textContent);
  view.querySelectorAll(".scroll").forEach((el,i)=>{
    el.scrollLeft=offsets[i]||0;
    el.setAttribute("role","region");
    el.setAttribute("aria-label",el.closest(".panel")?.querySelector("h2")?.textContent||"Таблица");
    if(el.scrollWidth>el.clientWidth)el.tabIndex=0;
  });
  if(focused)Array.from(view.querySelectorAll(controls)).find(el=>identity(el)===focused)?.focus({preventScroll:true});
}
function redrawCharts(){
  if(!snapshot||page==="real")return;
  chart($("prices"),ctxMarket().bars,true);
  chart($("equity"),snapshot.portfolio.equity_history);
}
function render(){
  const isReal=page==="real";
  const scope=page+"|"+(isReal?(token?"private":"locked"):$("account").value);
  $("title").textContent=names[page];
  $("mode").textContent=isReal?"СЧЁТ":page==="research"?"BACKTEST":"PAPER";
  $("context").textContent=isReal?"Binance Kazakhstan":page==="research"?"Исторические данные":"Виртуальная торговля";
  $("account").closest("label").hidden=isReal||page==="research";
  $("footer-mode").textContent=isReal?"Просмотр счёта":page==="research"?"Историческое исследование":"Виртуальное исполнение";
  if(isReal){
    $("status").textContent=statement?.status==="STATEMENT_IMPORTED"?"Выписка импортирована":"Только чтение";
    $("status").className="status";replaceView(realAccountPage(),scope);return;
  }
  if(!snapshot||snapshot.account!==$("account").value){
    $("status").className="status"+(publicFailed?" warn":"");
    $("status").textContent=publicFailed?"Нет соединения":"Подключение…";
    const body=publicFailed?'<button id="retry-public">Повторить запрос</button>':msg("Загружаем данные выбранного портфеля…");
    replaceView(panel($("account").selectedOptions[0].textContent,body),scope);return;
  }
  if(!(selected in snapshot.markets))selected=Object.keys(snapshot.markets)[0]||"BTCUSDT";
  const p=snapshot.portfolio,m=ctxMarket(),s=m.signals?.[snapshot.account]||{},q=s.forecast||{};
  const positions=p.positions||[],fills=p.trades||[],list=p.decisions||[];
  $("status").textContent=({ONLINE:"●  Котировки поступают",WAITING_FOR_DATA:"○  Ожидание данных",DEGRADED:"●  Данные устарели / сбой"})[snapshot.status]||snapshot.status;
  $("status").className="status "+(snapshot.status==="ONLINE"?"good":"warn");
  if(page==="research"){$("status").textContent="Историческая выборка";$("status").className="status";}
  if(publicFailed){$("status").textContent="Нет соединения";$("status").className="status warn";}
  const posTable=table(["Актив","Количество","Вход, USDT","Оценка PnL"],positions.map(x=>[x.symbol,num(x.qty,6),price(x.entry_price),cash(x.unrealized_pnl)]),"Открытых позиций нет.");
  let html="";
  if(page==="overview"){
    html='<section class="panel hero"><div><div class="label">Стоимость портфеля</div><div class="balance">'+esc(num(p.equity))+'<span class="unit">USDT</span></div><div class="hint">Свободно '+esc(cash(p.cash))+'</div></div>'+chartBox("equity",p.equity_history,"Для графика нужны две оценки портфеля")+'</section>'+
      '<div class="metrics">'+card("Результат",cash(p.total_pnl))+card("За день · UTC",cash(p.daily_pnl))+card("За неделю · UTC",cash(p.weekly_pnl))+card("Макс. просадка",pct(p.max_drawdown))+'</div>'+
      '<div class="grid2">'+panel("Открытые позиции",posTable)+panel("Последнее решение",list.length?
        row("Актив",list[0].symbol)+row("Действие",actionText(list[0].action))+row("Статус",decisionStatus(list[0].status))+row("Основание",reasonText(list[0].reason))+row("Время UTC",time(list[0].timestamp)):
        msg("Ожидание первого решения."),'<a class="text-link" href="#trades">История →</a>')+'</div>'+
      scannerPanel()+marketPanel()+panel("Результаты с запуска",row("Доходность",pct(p.total_pnl/p.initial_capital))+row("Доля прибыльных закрытий",pct(p.win_rate))+row("Profit factor",num(p.profit_factor))+row("Sharpe",num(p.sharpe_ratio)));
  }else if(page==="market"){
    html=scannerPanel(true)+marketPanel()+'<div class="grid2">'+panel("Прогноз",row("Ожидаемая чистая доходность, EV",numeric(s.net_edge)?pct(s.expected_net_return):"—")+
    row("Погрешность оценки",numeric(s.net_edge)?pct(s.uncertainty):"—")+row("EV за вычетом погрешности",pct(s.net_edge))+
    row("Шанс чистой прибыли",pct(s.profit_probability??q.profit_probability))+row("Средний прибыльный исход",pct(s.mean_win_return))+row("Средний убыточный исход",pct(s.mean_loss_return))+
    row("Прибыльных / исторических аналогов",(s.wins??"—")+" / "+(s.sample_size??"—"))+row("Режим рынка",s.regime)+row("Версия модели",s.model_version))+
    panel("Индикаторы",Object.entries(s.indicators||{}).filter(([,v])=>numeric(v)).map(([k,v])=>row(k,num(v,4))).join("")||msg("Ожидание расчёта признаков."))+'</div>';
  }else if(page==="risk"){
    const portfolioInfo=row("Выбранный портфель",$("account").selectedOptions[0].text)+
      (publicPaper?"":row("Допуск к реальному исполнению","См. раздел «Биржевой счёт»"))+
      row("Активные стратегии",snapshot.active_strategies.join(", ")||"Нет");
    const controls=publicPaper?"":'<div class="actions"><button class="danger" id="kill">'+(p.kill_switch?"Снять остановку":"Остановить торговлю")+'</button><button id="auth">Токен оператора</button></div>';
    html='<div class="metrics">'+card("Текущая просадка",pct(p.drawdown))+card("Экспозиция",pct(p.exposure))+card("Дневной лимит использован",pct(p.daily_risk_consumption))+card("Kill switch",p.kill_switch?"Включён":"Выключен")+'</div>'+
    panel(publicPaper?"Параметры портфеля":"Управление портфелем",portfolioInfo+controls)+
    panel("Решения риск-модуля",table(["Время UTC","Актив","Статус","Причина"],list.filter(x=>["REJECTED","BLOCKED"].includes(x.status)).map(x=>[time(x.timestamp),x.symbol,x.status,reasonText(x.reason)]),"Отклонённых заявок в последних решениях нет."));
  }else if(page==="trades"){
    html=panel("Виртуальные исполнения",table(["Время UTC","Актив","Сторона","Чистая EV входа","Погрешность","Шанс при входе","Количество","Цена, USDT","Комиссия","Проскальзывание","PnL","Основание"],fills.map(x=>[time(x.timestamp),x.symbol,x.action,pct(x.expected_net_return),pct(x.uncertainty),pct(x.profit_probability),num(x.qty,7),price(x.price),cash(x.fee),cash(x.slippage_cost),cash(x.realized_pnl),reasonText(x.reason)]),"Исполнений в этом портфеле пока нет."))+
    panel("Последние решения",table(["Время UTC","Актив","Действие","Чистая EV","Погрешность","Шанс прибыли","Статус","Причина"],list.map(x=>[time(x.timestamp),x.symbol,x.action,pct(x.expected_net_return),pct(x.uncertainty),pct(x.profit_probability),x.status,reasonText(x.reason)]),"Ожидание первого решения."));
  }else if(page==="research"){
    const a=research?.assets?.[researchSymbol];
    html=panel("Независимая выборка",a?row("Статус",a.status)+row("Кандидат",a.selected_strategy)+row("Свечей",a.candles)+row("Причины решения",(a.reasons||[]).join(" · "))+table(["Стратегия","Сделки","Чистая доходность","Просадка","Profit factor"],Object.entries({...a.final,...a.baselines}).map(([k,v])=>[k,v.trades,pct(v.net_return),pct(v.max_drawdown),num(v.profit_factor)]),"Нет завершённых прогонов."):msg("Сохранённое исследование для этого актива отсутствует."),tabSelector());
    const periods='<div class="seg">'+["15m","1h","4h"].map(t=>'<button data-period="'+t+'" class="'+(t===researchInterval?"active":"")+'">'+t+'</button>').join("")+'</div>';
    html=panel("Параметры эксперимента",row("Режим","BACKTEST")+row("Период финального теста UTC",time(a?.test_first)+" — "+time(a?.test_end))+row("Комиссия за сторону",pct(research?.config?.fee))+row("Издержки полного оборота",pct(research?.config?.round_trip_fraction)),periods)+html;
    if(a)html+=panel("Стресс-тест выбранной стратегии", table(["Сценарий","Сделки","Чистая доходность","Просадка"], Object.entries(a.stress||{}).map(([k,v])=>[k,v.trades,pct(v.net_return),pct(v.max_drawdown)]),"Нет измерений."))+
    panel("Калибровка прогноза",table(["Модель","Brier","Log loss","Ошибка калибровки"],Object.entries(a.quality||{}).filter(([,v])=>v&&typeof v==="object"&&!Array.isArray(v)).map(([k,v])=>[k,num(v.brier,4),num(v.log_loss,4),num(v.ece,4)]),"Нет измерений."))+
    panel("Проверка калибровки по группам",table(["Прогнозов","Средняя уверенность","Доля верных прогнозов"],(a.quality?.calibrated?.reliability||[]).map(b=>[b.n,pct(b.confidence),pct(b.accuracy)]),"Нет групп."))+
    panel("Walk-forward · выбранная стратегия",table(["Начало UTC","Окончание UTC","Сделки","PnL, USDT"],(a.walk_forward||[]).map(f=>[time(f.first),time(f.last),f.trades?.[a.selected_strategy],num(f.pnl?.[a.selected_strategy],4)]),"Нет окон."))+
    panel("Вклад признаков",table(["Признак","Изменение log loss при перестановке"],Object.entries(a.feature_permutation_log_loss||{}).sort((a,b)=>b[1]-a[1]).map(([k,v])=>[k,num(v,6)]),"Нет измерений."));
    if(research?.expectancy_trials?.length){
      html=panel("Рабочая стратегия · исторические сделки",table(
        ["Рынки","Дней","Старт, USDT","Закрытия","Итог, USDT","Чистый результат","Макс. просадка"],
        research.expectancy_trials.map(t=>[t.assets,t.days,num(t.capital,0),t.closed,num(t.ending,4),pct(t.net_return),pct(t.max_drawdown)]),
        "Нет завершённых прогонов.")+'<p class="hint">Часовые свечи, один общий портфель и моделируемые издержки.'+(publicPaper?"":" Данные о личном счёте находятся в разделе «Биржевой счёт».")+'</p>')+html;
    }
  }else{
    html=panel("Фоновые процессы",table(["Процесс","Последняя проверка UTC","Статус"],(snapshot.jobs||[]).map(x=>[x.name,time(x.ts),x.state]),"Ожидание первого цикла."))+
      panel("Наблюдения системы",table(["Время UTC","Актив","Событие","Подробности"],snapshot.events.map(e=>[time(e.ts),e.symbol,e.kind,e.detail]),"Событий пока нет."))+
      panel("События портфеля",table(["Время UTC","Тип","Подробности"],(p.events||[]).map(e=>[time(e.timestamp),e.kind,e.detail||e.reason]),"Событий портфеля пока нет."));
  }
  replaceView(html,scope);redrawCharts();
}
function note(v){$("notice").textContent=v;$("notice").className=v?"message warn":"";}
function access(){if(!publicPaper&&!$("access").open){$("token").value="";$("access").returnValue="";$("access").showModal();}}
const operatorHeaders = () => !publicPaper&&token?{Authorization:"Bearer "+token}:{};
async function readResponse(res){
  const data=await res.json();
  if(!res.ok)throw Error(String(data.error||"Терминал отклонил запрос."));
  return data;
}
async function realAction(path,payload){
  if(publicPaper)throw Error("Публичный терминал доступен только для просмотра.");
  const res=await fetch("/api/real-account/"+path,{method:"POST",headers:{"Content-Type":"application/json",...operatorHeaders()},body:JSON.stringify(payload)});
  if(res.status===401){
    token="";statement=null;realFeedback="Токен отклонён. Введите токен оператора.";
    if($("statement").open)$("statement").close();
    render();throw Error(realFeedback);
  }
  return readResponse(res);
}
async function refresh(){
  const id=++fetchId;
  const account=$("account").value;
  const opts={headers:operatorHeaders(),cache:"no-store",credentials:publicPaper?"omit":"same-origin"};
  if(!publicPaper&&page==="real"){
    if(!token){statement=null;render();return;}
    realLoading=true;
    try{
      const res=await fetch("/api/real-account",opts);
      if(id!==fetchId)return;
      if(res.status===401){
        token="";statement=null;realFeedback="Токен отклонён. Введите токен оператора.";return;
      }
      const data=await readResponse(res);
      if(id===fetchId)statement=data;
    }catch(error){
      if(id===fetchId)realFeedback="Не удалось обновить данные биржевого счёта. "+error.message;
    }finally{
      if(id===fetchId){realLoading=false;render();}
    }
    return;
  }
  try{
    const res=await fetch("/api/status/"+account,opts);
    if(id!==fetchId)return;
    if(!publicPaper&&res.status===401){note("Для доступа укажите токен оператора.");access();return;}
    if(!res.ok)throw Error();
    const data=await res.json();
    if(id!==fetchId)return;
    if(data.account!==account)throw Error();
    if(page==="research"){const r=await fetch("/api/research/"+researchInterval,opts);if(!r.ok)throw Error();const data=await r.json();if(id!==fetchId)return;research=data;}
    if(id!==fetchId)return;
    snapshot=data;publicFailed=false;note("");render();
  }catch{
    if(id===fetchId){
      publicFailed=true;
      note(snapshot?"Связь с терминалом прервана. Показаны последние полученные данные.":"Не удалось загрузить данные портфеля.");
      render();
    }
  }
}
function navigate(){
  const key=location.hash.slice(1),next=Object.hasOwn(names,key)?key:"overview";
  if(publicPaper&&key&&key!==next)history.replaceState(null,"","#overview");
  if(page==="real"&&page!==next){statement=null;realFeedback="";}
  page=next;note("");
  document.querySelectorAll("nav button").forEach(b=>{
    const current=b.dataset.page===page;
    b.classList.toggle("active",current);
    if(current)b.setAttribute("aria-current","page");
    else b.removeAttribute("aria-current");
  });
  render();refresh();
}
document.addEventListener("click",async e=>{
  const b=e.target.closest("button");if(!b)return;
  if(b.dataset.page){
    if(location.hash.slice(1)!==b.dataset.page)location.hash=b.dataset.page;
    else navigate();
  }
  if(b.dataset.researchSymbol){researchSymbol=b.dataset.researchSymbol;render();}
  if(b.dataset.period){researchInterval=b.dataset.period;research=null;render();refresh();}
  if(b.id==="skip-nav")$("title").focus();
  if(b.id==="retry-public")refresh();
  if(publicPaper)return;
  if(b.id==="auth")access();
  if(b.id==="lock-account"){
    fetchId++;token="";statement=null;realLoading=false;realFeedback="";
    render();$("auth")?.focus();
  }
  if(b.id==="real-reload"){realFeedback="";refresh();}
  if(b.id==="open-import"){$("statement-form").reset();$("import-feedback").textContent="";$("statement").showModal();}
  if(b.id==="cancel-import"&&!importing)$("statement").close();
  if(b.id==="real-sync"&&!syncing){
    syncing=true;realFeedback="";render();
    try{await realAction("sync",{venue:"binance_kz"});if(page==="real"){realFeedback="Баланс Binance Kazakhstan получен.";await refresh();}}
    catch(error){if(page==="real")realFeedback=error.message;}
    finally{syncing=false;render();}
  }
  if(b.id==="kill"){
    if(!token){access();return;}
    if(!snapshot||snapshot.account!==$("account").value){note("Обновите данные выбранного портфеля.");return;}
    const account=snapshot.account;
    const enabled=!snapshot.portfolio.kill_switch;
    if(!confirm((enabled?"Включить":"Снять")+" остановку для виртуального портфеля «"+$("account").selectedOptions[0].textContent+"»?"))return;
    try{const r=await fetch("/api/kill",{method:"POST",headers:{"Content-Type":"application/json",Authorization:"Bearer "+token},body:JSON.stringify({account,enabled})});if(r.status===401){note("Токен отклонён.");access();}else if(r.ok)await refresh();else note("Команда отклонена.");}catch{note("Не удалось передать команду.");}
  }
});
$("access")?.addEventListener("close",()=>{
  if($("access").returnValue==="save"){token=$("token").value.trim();statement=null;realFeedback="";refresh();}
  $("token").value="";
});
$("statement")?.addEventListener("cancel",event=>{if(importing)event.preventDefault();});
$("statement")?.addEventListener("close",()=>{$("statement-form").reset();});
$("statement-form")?.addEventListener("submit",async event=>{
  event.preventDefault();
  const file=$("statement-file").files[0], feedback=$("import-feedback");
  if(!file||importing)return;
  if(file.size>480*1024){feedback.textContent="Допустимый размер файла — до 480 КиБ.";return;}
  importing=true;$("submit-import").disabled=true;$("cancel-import").disabled=true;
  feedback.textContent="Проверяем выписку…";
  try{
    const payload={venue:"binance_kz",csv_text:new TextDecoder("utf-8",{fatal:true}).decode(await file.arrayBuffer()),flows_complete:$("flows-complete").checked};
    await realAction("import",payload);realFeedback="Файл принят.";$("statement").close();await refresh();
  }catch(error){feedback.textContent=error.message||"Не удалось импортировать файл.";}
  finally{importing=false;$("submit-import").disabled=false;$("cancel-import").disabled=false;}
});
document.addEventListener("change",event=>{if(event.target.id==="market-symbol"){selected=event.target.value;render();}});
$("account").addEventListener("change",()=>{snapshot=null;publicFailed=false;note("");render();refresh();});
window.addEventListener("resize",redrawCharts);
window.addEventListener("hashchange",navigate);
navigate();setInterval(()=>{if(!document.hidden&&!document.querySelector("dialog[open]")&&!importing&&!syncing&&(page!=="real"||token))refresh();},10000);
