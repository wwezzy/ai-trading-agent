// Each visitor advances through the published fills in this tab.
(() => {
  const positions = JSON.parse(document.getElementById("paper-episodes").textContent);
  const selector = document.getElementById("episode");
  const next = document.getElementById("replay-next");
  const reset = document.getElementById("replay-reset");
  const status = document.getElementById("replay-status");
  const list = document.getElementById("replay-fills");
  const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 12 });
  const signed = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 12, signDisplay: "exceptZero" });
  const date = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "UTC", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  let completed = 0;

  for (const [index, position] of positions.entries()) {
    const symbol = position.symbol.replace(/USDT$/, "/USDT");
    selector.add(new Option(symbol + " · " + date.format(new Date(position.entry_utc)) + " UTC", index));
  }

  function render() {
    const position = positions[selector.selectedIndex];
    const fills = position.fills;
    list.replaceChildren();
    for (const fill of fills.slice(0, completed)) {
      const line = document.createElement("li");
      const action = fill.action === "BUY" ? "Покупка" : "Продажа";
      line.textContent = date.format(new Date(fill.utc)) + " UTC · " + action + " " +
        number.format(fill.qty) + " " + position.symbol.slice(0, -4) + " по " + number.format(fill.price) +
        " USDT · объём " + number.format(fill.notional) + " USDT · комиссия " + number.format(fill.fee) + " USDT";
      list.append(line);
    }
    reset.disabled = completed === 0;
    next.disabled = completed === fills.length;
    if (next.disabled) {
      next.textContent = "Позиция закрыта";
      status.textContent = "Чистый результат после комиссий: " + signed.format(position.pnl_usdt) + " USDT.";
    } else {
      next.textContent = completed === 0 ? "Выполнить бумажную покупку" :
        completed < fills.length - 1 ? "Продать первую часть" : "Завершить продажу";
      status.textContent = "Выполнено " + completed + " из " + fills.length + " шагов.";
    }
  }

  function restart() {
    completed = 0;
    render();
  }

  selector.addEventListener("change", restart);
  reset.addEventListener("click", restart);
  next.addEventListener("click", () => {
    completed += 1;
    render();
  });
  render();
  document.getElementById("trainer").hidden = false;
  document.getElementById("try-replay").hidden = false;
})();
