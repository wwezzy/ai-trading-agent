"use strict";

(() => {
  const el = (id) => document.getElementById(id);
  const make = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const authPath = "/api/members/";
  const portfolioPath = "/api/member/portfolio";
  const channel = "BroadcastChannel" in window ? new BroadcastChannel("kontur-member-session") : null;
  const timeFormat = new Intl.DateTimeFormat("ru-RU", {dateStyle: "short", timeStyle: "short", timeZone: "UTC"});
  const decimal = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 12});
  const money = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2, minimumFractionDigits: 2});
  const percent = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
  const date = (ts) => typeof ts === "number" && ts > 0 ? timeFormat.format(ts * 1000) + " UTC" : "—";
  const fmt = (v) => v == null ? "—" : decimal.format(v);
  const amount = (v) => {
    if (v == null) return "—";
    const n = Math.abs(Number(v));
    if (n > 0 && n < 0.01) return fmt(v);
    return money.format(v);
  };
  const signed = (v, formatter) => v == null ? "—" : (Number(v) > 0 ? "+" : "") + formatter(v);
  const tone = (v) => Number(v) > 0 ? "positive" : Number(v) < 0 ? "negative" : "";
  function message(id, text = "", isError = false) {
    el(id).textContent = text;
    el(id).classList.toggle("error", isError);
  }
  let user = null, view = null, generation = 0, checkNumber = 0, loadNumber = 0;
  let accountBusy = false, authController = null, registering = false, editing = null, removing = null, revoking = null;
  let currentAuth = 0;

  class ApiError extends Error {
    constructor(status, code) {
      super(code);
      this.status = status;
      this.code = code;
    }
  }
  const descriptions = {
    ACCOUNT_CHANGED: "Активный кабинет изменился. Откройте позиции заново.",
    PASSKEY_LIMIT: "Достигнут предел числа ключей доступа.",
    ALIAS_TAKEN: "Это имя уже занято. Выберите другое.",
    INVALID_ALIAS: "Проверьте имя пользователя.",
    REAUTH_REQUIRED: "Подтвердите вход, чтобы изменить ключи.",
  };
  function errorText(error) {
    if (error.name === "NotAllowedError" || error.name === "AbortError")
      return "Подтверждение ключом доступа отменено или время ожидания истекло.";
    if (error.name === "InvalidStateError") return "Этот ключ уже сохранён. Выберите другой ключ доступа.";
    if (error.name === "NotSupportedError") return "Нужен браузер и устройство с поддержкой ключей доступа.";
    if (!(error instanceof ApiError)) return "Нет связи с кабинетом. Проверьте соединение и попробуйте ещё раз.";
    if (descriptions[error.code]) return descriptions[error.code];
    if (error.status === 429) return "Слишком много запросов. Повторите попытку позже.";
    if (error.status === 401) return "Сеанс завершён. Войдите с ключом доступа.";
    if (error.status === 503) return "Кабинет временно недоступен. Попробуйте ещё раз.";
    if (error.code && /[а-яё]/iu.test(error.code)) return error.code.slice(0,180);
    if (error.status === 409) return "Данные изменились. Обновите страницу и повторите действие.";
    if (error.status === 403) return "Сервер отказал в действии. Подтвердите вход и попробуйте снова.";
    return "Сервер не принял запрос. Проверьте данные и повторите действие.";
  }
  async function api(path, data, account) {
    const headers = {Accept: "application/json"};
    const opts = {method: data === undefined ? "GET" : "POST", headers, credentials: "same-origin", cache: "no-store", redirect: "error"};
    if (data !== undefined) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(data);
    }
    if (account) headers["X-Member-Account"] = account;
    const response = await fetch(path, opts);
    const json = await response.json().catch(() => ({}));
    if (!response.ok) throw new ApiError(response.status, typeof json.code === "string" ? json.code : typeof json.error === "string" ? json.error : "");
    return json;
  }
  function clearDialogs() {
    for (const id of ["editor","remover","key-remover","closer"]) if (el(id).open) el(id).close();
    el("position-form").reset();
    el("asset").readOnly = false;
    el("edit-title").textContent = "Добавить позицию";
    el("close-form").reset();
    el("close-label").textContent = "Введите имя пользователя";
    el("remove-note").textContent = "";
    for (const id of ["edit-message","remove-message","revoke-message","close-message"]) message(id);
    editing = removing = revoking = null;
  }
  function invalidate() {
    generation++; checkNumber++; loadNumber++; currentAuth++;
    authController?.abort();
    authController = null;
    accountBusy = false;
    user = null; view = null;
    clearDialogs();
    for (const id of ["positions","key-list","total","cost","pnl","performance","coverage","who","mark-time","key-count"])
      el(id).replaceChildren();
    el("content").hidden = el("member").hidden = el("logout").hidden = true;
    el("security").open = false;
    el("logout").disabled = false;
    for (const id of ["key-message","auth-message"]) message(id);
    el("alias").value = "";
    el("sign").disabled = false;
    el("gate-switch").disabled = false;
    el("add-key").disabled = el("reauth").disabled = false;
    el("reauth").hidden = true;
    resetMutationButtons();
  }
  function setMode(register) {
    registering = register;
    el("alias-field").hidden = !register;
    el("alias").required = register;
    el("alias").disabled = !register;
    el("gate-heading").textContent = register ? "Создать кабинет" : "Вход в кабинет";
    el("gate-text").textContent = register ? "Придумайте имя и сохраните ключ доступа на своём устройстве." :
      "Подтвердите вход ключом доступа на вашем устройстве.";
    el("sign").textContent = register ? "Создать ключ и кабинет" : "Войти с ключом доступа";
    el("gate-switch").textContent = register ? "У меня уже есть кабинет" : "Создать кабинет";
    message("auth-message");
  }
  function hasPasskey() {
    return window.isSecureContext && window.PublicKeyCredential && navigator.credentials?.get && navigator.credentials?.create;
  }
  function showGuest(text = "") {
    invalidate();
    el("guest").hidden = false;
    setMode(false);
    if (!hasPasskey()) {
      el("sign").disabled = el("gate-switch").disabled = true;
      message("auth-message","Для входа нужен браузер с поддержкой ключей доступа и защищённое соединение.",true);
    }
    message("status",text);
  }
  function renderUser(account) {
    user = account;
    el("guest").hidden = true;
    el("member").hidden = el("logout").hidden = false;
    el("who").textContent = "@" + account.alias;
    el("key-count").textContent = " · " + account.passkey_count;
    const list = el("key-list");
    list.replaceChildren();
    for (const key of account.passkeys || []) {
      const li = make("li");
      li.append(make("span",(key.current ? "Текущий ключ" : "Другой ключ") + " · " + date(key.created_at)));
      if (!key.current && account.passkey_count > 1) {
        const button = make("button","Отозвать");
        button.type = "button";
        button.addEventListener("click", () => {
          revoking = {id:key.id, account:user.user_id};
          message("revoke-message");
          el("key-remover").showModal();
          el("revoke-cancel").focus();
        });
        li.append(button);
      }
      list.append(li);
    }
  }
  async function syncSession() {
    const sequence = ++checkNumber;
    el("retry").hidden = true;
    try {
      const {user:account} = await api(authPath+"me");
      if (sequence !== checkNumber) return;
      if (!account) { showGuest(); return; }
      if (account.user_id !== user?.user_id) invalidate();
      renderUser(account);
      message("status");
      await loadPortfolio();
    } catch (error) {
      if (sequence !== checkNumber) return;
      invalidate();
      el("guest").hidden = true;
      el("retry").hidden = false;
      message("status",errorText(error),true);
    }
  }
  function decode(value) {
    const raw = atob(value.replace(/-/g,"+").replace(/_/g,"/"));
    return Uint8Array.from(raw, char => char.charCodeAt(0));
  }
  function encode(value) {
    const raw = Array.from(new Uint8Array(value), byte => String.fromCharCode(byte)).join("");
    return btoa(raw).replace(/\+/g,"-").replace(/\//g,"_").replace(/=+$/,"");
  }
  function publicOptions(options, creation) {
    const parse = creation ? PublicKeyCredential.parseCreationOptionsFromJSON : PublicKeyCredential.parseRequestOptionsFromJSON;
    if (parse) return parse.call(PublicKeyCredential,options);
    const out = {...options,challenge: decode(options.challenge)};
    if (creation) out.user = {...options.user,id:decode(options.user.id)};
    for (const field of ["allowCredentials","excludeCredentials"])
      if (options[field]) out[field] = options[field].map(item => ({...item,id:decode(item.id)}));
    return out;
  }
  function credentialJSON(c, creation) {
    if (typeof c.toJSON === "function") return c.toJSON();
    const response = {clientDataJSON:encode(c.response.clientDataJSON)};
    if (creation) {
      response.attestationObject = encode(c.response.attestationObject);
      if (c.response.getTransports) response.transports = c.response.getTransports();
    } else {
      response.authenticatorData = encode(c.response.authenticatorData);
      response.signature = encode(c.response.signature);
      response.userHandle = c.response.userHandle ? encode(c.response.userHandle) : null;
    }
    return {id:c.id,rawId:encode(c.rawId),type:c.type,response,clientExtensionResults:c.getClientExtensionResults()};
  }
  async function ceremony(flow) {
    if (accountBusy) return;
    accountBusy = true;
    const marker = ++currentAuth;
    const output = user ? "key-message" : "auth-message";
    const creation = flow !== "login";
    const controller = new AbortController();
    authController = controller;
    el("sign").disabled = el("gate-switch").disabled = el("add-key").disabled = el("reauth").disabled = true;
    message(output,"Ожидаем подтверждение на устройстве…");
    try {
      const body = flow === "register" ? {alias:el("alias").value.trim().toLowerCase()} : {};
      const account = flow === "add" ? user?.user_id : undefined;
      const {options} = await api(authPath+flow+"/begin",body,account);
      if (marker !== currentAuth) return;
      const args = {publicKey:publicOptions(options,creation),signal:controller.signal};
      const key = creation ? await navigator.credentials.create(args) : await navigator.credentials.get(args);
      if (!key || marker !== currentAuth) return;
      const result = await api(authPath+flow+"/finish",{credential:credentialJSON(key,creation)},account);
      if (marker !== currentAuth) return;
      const same = user && result.user.user_id === user.user_id;
      if (!same) invalidate();
      renderUser(result.user);
      message("status", "");
      message("key-message", flow === "add" ? "Запасной ключ добавлен." : "");
      el("reauth").hidden = true;
      channel?.postMessage("session-change");
      await loadPortfolio();
    } catch (error) {
      if (marker === currentAuth) {
        if (user && error.status === 409 && error.code === "ACCOUNT_CHANGED") { invalidate();syncSession(); }
        else if (user && error.status === 401) showGuest(errorText(error));
        else {
          message(output,errorText(error),true);
          if (user && error.status === 403) el("reauth").hidden = false;
        }
      }
    } finally {
      if (marker === currentAuth) {
        authController = null; accountBusy = false;
        el("sign").disabled = el("gate-switch").disabled = el("add-key").disabled = el("reauth").disabled = false;
      }
    }
  }
  function metric(id,value,signedValue=false) {
    const e = el(id);
    e.replaceChildren(document.createTextNode(signedValue ? signed(value,amount) : amount(value)));
    if (value != null) e.append(make("span"," USDT","unit"));
    e.classList.remove("positive","negative");
    if (signedValue && tone(value)) e.classList.add(tone(value));
  }
  function addPair(dl,label,text,color) {
    const cell = make("div");
    cell.append(make("dt",label),make("dd",text,color));
    dl.append(cell);
  }
  function renderView(data) {
    view = data;
    const t = data.totals;
    el("add").disabled = false;
    el("loading").hidden = true;
    el("content").hidden = false;
    metric("total",t.value_usdt);
    metric("cost",t.cost_usdt);
    metric("pnl",t.pnl_usdt,true);
    el("coverage").textContent = t.complete ? "По текущим ценам в USDT" :
      "Оценено позиций: " + t.priced_positions + " из " + t.total_positions + ". Известная часть: " + amount(t.priced_value_usdt) + " USDT.";
    el("performance").textContent = t.return_pct == null ? "Для расчёта доходности нужна полная оценка и положительная себестоимость." :
      signed(t.return_pct, v=>percent.format(v)) + "% от себестоимости";
    el("mark-time").textContent = "Расчёт на " + date(data.as_of);
    const target = el("positions");
    target.replaceChildren();
    el("empty").hidden = data.positions.length !== 0;
    for (const p of data.positions) {
      const row = make("article",undefined,"holding");
      row.setAttribute("aria-label","Позиция " + p.asset);
      const title = make("div",undefined,"holding-title");
      title.append(make("strong",p.asset),make("span",fmt(p.quantity) + " ед."));
      const dl = make("dl");
      addPair(dl,"Средняя цена",fmt(p.average_cost_usdt) + " USDT");
      const stale = p.quote_status === "stale", missing = p.quote_status !== "fresh" && !stale;
      addPair(dl,stale ? "Последняя цена" : "Рыночная цена",missing ? "Нет котировки" : fmt(p.price_usdt) + " USDT");
      if (stale) dl.lastChild.append(make("small","Устарела · " + date(p.quote_as_of)));
      addPair(dl,"Стоимость",p.value_usdt == null ? "—" : amount(p.value_usdt) + " USDT");
      addPair(dl,"Результат",p.pnl_usdt == null ? "—" : signed(p.pnl_usdt,amount) + " USDT",tone(p.pnl_usdt));
      addPair(dl,"Доля портфеля",p.weight_pct == null ? "—" : percent.format(p.weight_pct) + "%");
      const actions = make("div",undefined,"row-actions");
      for (const [label,handler] of [["Изменить",()=>openEditor(p)],["Убрать",()=>openRemove(p)]]) {
        const button = make("button",label);
        button.type = "button";
        button.setAttribute("aria-label",label + " " + p.asset);
        button.addEventListener("click",handler);
        actions.append(button);
      }
      row.append(title,dl,actions);
      target.append(row);
    }
  }
  async function loadPortfolio() {
    if (!user) return;
    const id = generation, seq = ++loadNumber;
    el("refresh").disabled = true;
    if (!view) {el("loading").hidden = false; el("add").disabled = true;}
    try {
      const data = await api(portfolioPath,undefined,user.user_id);
      if (seq !== loadNumber || id !== generation) return;
      renderView(data);
      message("status");
      el("retry").hidden = true;
    } catch (err) {
      if (id !== generation || seq !== loadNumber) return;
      if (err.status === 409) { invalidate();syncSession(); }
      else if (err.status === 401) showGuest(errorText(err));
      else {
        el("loading").hidden = true;
        message("status",errorText(err),true);
        el("retry").hidden = false;
      }
    } finally {
      if (id === generation && seq === loadNumber) el("refresh").disabled = false;
    }
  }
  function openEditor(p) {
    if (!view || !user) return;
    editing = {account:user.user_id,revision:view.revision,asset:p?.asset || null};
    el("position-form").reset();
    el("asset").value = p?.asset || "";
    el("asset").readOnly = Boolean(p);
    el("quantity").value = p?.quantity || "";
    el("average").value = p?.average_cost_usdt || "";
    el("edit-title").textContent = p ? "Изменить " + p.asset : "Добавить позицию";
    message("edit-message");
    el("editor").showModal();
    el(p ? "quantity" : "asset").focus();
  }
  function openRemove(p) {
    if (!view || !user) return;
    removing = {account:user.user_id,revision:view.revision,asset:p.asset};
    el("remove-note").textContent = p.asset + " и его количество будут удалены из учёта. Это действие не продаёт монеты.";
    message("remove-message");
    el("remover").showModal();
    el("remove-cancel").focus();
  }
  function resetMutationButtons() {
    for (const id of ["save","edit-cancel","remove-ok","remove-cancel","revoke","revoke-cancel","close-ok","close-cancel"]) el(id).disabled = false;
  }
  function normalizeNumber(id) {return el(id).value.trim().replace(",",".");}
  async function change(remove) {
    const state = remove ? removing : editing, out = remove ? "remove-message" : "edit-message";
    if (!state || state.account !== user?.user_id) return;
    const id = generation, submit = el(remove ? "remove-ok" : "save");
    if (submit.disabled) return;
    const asset = remove ? state.asset : el("asset").value.trim().toUpperCase();
    const payload = {asset,revision:state.revision};
    if (!remove) {
      const q=normalizeNumber("quantity"), avg=normalizeNumber("average");
      const valid=/^[0-9]{1,12}(?:\.[0-9]{1,12})?$/;
      if (!valid.test(q) || !valid.test(avg) || !/[1-9]/.test(q)) {
        message(out,"Введите положительное количество и неотрицательную цену. Допускается до 12 знаков после запятой.",true); return;
      }
      if (!state.asset && view.positions.some(p=>p.asset === asset)) {
        message(out,"Этот актив уже есть в портфеле. Используйте кнопку «Изменить» у позиции.",true); return;
      }
      payload.quantity=q; payload.average_cost_usdt=avg;
    }
    submit.disabled = el(remove ? "remove-cancel" : "edit-cancel").disabled = true;
    message(out,"Сохраняем…");
    try {
      ++loadNumber;
      const updated = await api(portfolioPath+(remove ? "/remove" : "/position"),payload,state.account);
      if (id !== generation) return;
      if (view && updated.revision < view.revision) await loadPortfolio();
      else {++loadNumber; renderView(updated);}
      el("refresh").disabled = false;
      clearDialogs();
      message("status",remove ? "Позиция удалена." : "Позиция сохранена.");
    } catch (err) {
      if (id !== generation) return;
      if (err.status === 401) {showGuest(errorText(err));return;}
      if (err.status === 409 && err.code === "ACCOUNT_CHANGED") {invalidate();syncSession();return;}
      if (err.status === 409) {
        const old = state.revision;
        await syncSession();
        if (id !== generation || !view) return;
        if (view.revision !== old) {
          const stillExists = view.positions.some(p=>p.asset===asset);
          if ((remove || state.asset) && !stillExists) {
            clearDialogs(); message("status","Эта позиция уже удалена."); return;
          }
          state.revision = view.revision;
          const position = view.positions.find(p=>p.asset===asset);
          const detail = position ? " Сейчас записано " + fmt(position.quantity) + " " + asset + " по " + fmt(position.average_cost_usdt) + " USDT." : "";
          message(out,"Портфель изменился в другой вкладке." + detail + " Проверьте ввод перед повторным сохранением.",true);
          return;
        }
      }
      message(out,errorText(err),true);
    } finally {if (id===generation) resetMutationButtons();}
  }
  async function revoke() {
    if (!revoking || revoking.account !== user?.user_id || el("revoke").disabled) return;
    const id = generation;
    el("revoke").disabled = el("revoke-cancel").disabled = true;
    try {
      const result = await api(authPath+"remove",{id:revoking.id},revoking.account);
      if (id!==generation) return;
      clearDialogs(); renderUser(result.user);
      channel?.postMessage("session-change");
      message("key-message","Ключ отозван.");
    } catch (err) {
      if (id!==generation) return;
      if (err.status===409 && err.code==="ACCOUNT_CHANGED") { invalidate();syncSession();return; }
      if (err.status===401) {showGuest(errorText(err));return;}
      if (err.status===403) {
        clearDialogs();el("reauth").hidden=false;message("key-message",errorText(err),true);
      } else message("revoke-message",errorText(err),true);
    } finally {if(id===generation)resetMutationButtons();}
  }
  el("gate-switch").addEventListener("click",()=>{setMode(!registering);el(registering?"alias":"sign").focus();});
  el("sign-form").addEventListener("submit",event=>{event.preventDefault();ceremony(registering?"register":"login");});
  el("add-key").addEventListener("click",()=>ceremony("add"));
  el("reauth").addEventListener("click",()=>ceremony("login"));
  el("retry").addEventListener("click",syncSession);
  el("refresh").addEventListener("click",loadPortfolio);
  el("add").addEventListener("click",()=>openEditor(null));
  el("position-form").addEventListener("submit",event=>{event.preventDefault();change(false);});
  el("edit-cancel").addEventListener("click",()=>el("editor").close());
  el("remove-cancel").addEventListener("click",()=>el("remover").close());
  el("remove-ok").addEventListener("click",()=>change(true));
  el("revoke").addEventListener("click",revoke);
  el("revoke-cancel").addEventListener("click",()=>el("key-remover").close());
  el("close-account").addEventListener("click",()=>{
    el("close-form").reset();
    el("close-label").textContent = "Для подтверждения введите " + user.alias;
    message("close-message");
    el("closer").showModal();
    el("close-cancel").focus();
  });
  el("close-cancel").addEventListener("click",()=>el("closer").close());
  el("close-form").addEventListener("submit",async e=>{
    e.preventDefault();
    if (!user || el("close-ok").disabled) return;
    if (el("close-alias").value !== user.alias) {message("close-message","Введите точное имя текущего кабинета.",true);return;}
    const id = generation;
    el("close-ok").disabled = el("close-cancel").disabled = true;
    try {
      await api(authPath+"close",{alias:user.alias},user.user_id);
      if(id!==generation)return;
      showGuest("Кабинет удалён.");channel?.postMessage("session-change");
    } catch(err) {
      if(id!==generation)return;
      if(err.status===401){showGuest(errorText(err));return;}
      if(err.status===409 && err.code==="ACCOUNT_CHANGED"){invalidate();syncSession();return;}
      if(err.status===403){clearDialogs();el("reauth").hidden=false;message("key-message",errorText(err),true);}
      else message("close-message",errorText(err),true);
    } finally {if(id===generation)resetMutationButtons();}
  });
  for (const [dialog,button] of [["editor","save"],["remover","remove-ok"],["key-remover","revoke"],["closer","close-ok"]])
    el(dialog).addEventListener("cancel",e=>{if(el(button).disabled)e.preventDefault();});
  el("logout").addEventListener("click",async()=>{
    el("logout").disabled=true;
    const id=generation;
    try {
      await api(authPath+"logout",{},user.user_id);
      if (id!==generation) return;
      showGuest("Вы вышли из кабинета.");channel?.postMessage("session-change");
    } catch(err) {
      if(id!==generation)return;
      if(err.status===409 && err.code==="ACCOUNT_CHANGED"){invalidate();syncSession();return;}
      if(err.status===401){showGuest();return;}
      el("logout").disabled=false;message("status",errorText(err),true);
    }
  });
  if(channel)channel.onmessage=()=>{
    invalidate();el("guest").hidden=true;message("status","Проверяем сеанс…");syncSession();
  };
  window.addEventListener("pagehide",()=>{invalidate();el("guest").hidden=true;});
  window.addEventListener("pageshow",e=>{if(e.persisted)syncSession();});
  document.addEventListener("visibilitychange",()=>{
    if (!document.hidden && user && !accountBusy && !el("revoke").disabled && !el("save").disabled && !el("remove-ok").disabled) syncSession();
  });
  syncSession();
})();
