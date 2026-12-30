"use strict";

const $ = (id) => document.getElementById(id);
const state = { plan: null, id: null, filter: "", drag: null };

/* ---------------------------------------------------------------- мелочи */

const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 });
const fmt = (value) => number.format(Math.round(value));
const money = (value) => `${fmt(value)} ₽`;
const toDate = (iso) => new Date(`${iso}T00:00:00`);
const dayMonth = (iso) => toDate(iso).toLocaleDateString("ru-RU", { day: "numeric", month: "long" });
const shortDate = (iso) => toDate(iso).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
const daysWord = (n) => {
  const tens = n % 100, ones = n % 10;
  if (tens > 10 && tens < 20) return "дней";
  return ones === 1 ? "день" : ones > 1 && ones < 5 ? "дня" : "дней";
};
const daysBetween = (from, to) => Math.round((toDate(to) - toDate(from)) / 86400000);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === false || value == null) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.filter((c) => c != null));
  return node;
}

function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

function toast(message, isError = false) {
  const node = el("div", { class: `toast${isError ? " toast-error" : ""}` }, message);
  $("toasts").querySelectorAll(".toast:not(.toast-error)").forEach((old) => old.remove()); // новое сообщение сменяет старое
  $("toasts").append(node);
  setTimeout(() => node.remove(), isError ? 7000 : 3500);
}

async function api(method, path, body) {
  let response;
  try {
    response = await fetch(`/api${path}`, {
      method,
      headers: body && !(body instanceof File) ? { "Content-Type": "application/json" } : {},
      body: body instanceof File ? body : body && JSON.stringify(body),
    });
  } catch {
    throw new Error("Сервер не отвечает. Проверьте, запущен ли NextStock.");
  }
  if (response.status === 204) return null;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(data.detail || "Не получилось. Повторите ещё раз."), { report: data.report });
  return data;
}

/* ---------------------------------------------------------------- данные */

const current = () => state.plan.items.find((i) => i.id === state.id);
const finalOf = (item) => item.auto.map((value, w) => item.edits[w] ?? value);

async function load() {
  setPlan(await api("GET", "/plan"));
}

function setPlan(plan) {
  state.plan = plan;
  if (!current()) state.id = plan.items[0]?.id ?? null;
  $("as-of").textContent = `${plan.source === "demo" ? "Примерные данные" : `Источник: ${plan.source}, данные`} по ${dayMonth(plan.last_day)}`;
  $("as-of").title = `План с ${dayMonth(plan.today)}`;
  const names = [...new Set(plan.items.map((i) => i.category))].sort((a, b) => a.localeCompare(b, "ru"));
  const chosen = $("category").value;
  $("category").replaceChildren(el("option", { value: "" }, "Все категории"), ...names.map((n) => el("option", { value: n }, n)));
  $("category").value = names.includes(chosen) ? chosen : "";
  renderTiles();
  renderList();
  renderDetail();
}

// Ответ сервера содержит пересчитанный товар. Место в списке не меняем, чтобы строка не прыгала под рукой.
let queue = Promise.resolve();
function change(work, done) {
  queue = queue.then(async () => {
    try {
      const { item } = await work();
      const at = state.plan.items.findIndex((i) => i.id === item.id);
      state.plan.items[at] = item;
      if (done) toast(done);
    } catch (error) {
      toast(error.message, true);
    }
    renderTiles();
    renderList();
    renderDetail();
  });
  return queue;
}

function saveForecast(weeks) {
  const id = state.id;
  return change(() => api("PUT", `/products/${id}/forecast`, { weeks }));
}

/* ---------------------------------------------------------------- плитки и список */

const shortage = (i) => i.stock === 0 || i.lost_before > 0;
const FILTERS = {
  now: (i) => i.status === "now",
  soon: (i) => i.status === "soon",
  short: shortage,
  over: (i) => i.status === "over",
};

function renderTiles() {
  const items = state.plan.items;
  const pick = (key) => items.filter(FILTERS[key]);
  const sum = (list, get) => list.reduce((total, i) => total + get(i), 0);
  const tile = (key, tone, title, value, note, hint) =>
    el(
      "button",
      {
        type: "button", class: `tile ${tone}`, title: hint, "aria-pressed": String(state.filter === key),
        onclick: () => { state.filter = state.filter === key ? "" : key; renderTiles(); renderList(); },
      },
      el("span", {}, title), el("b", {}, String(value)), el("small", {}, note),
    );
  const now = pick("now"), soon = pick("soon"), short = pick("short"), over = pick("over");
  const q = state.plan.quality;
  const tiles = [
    tile("now", "t-now", "Заказать сейчас", now.length, money(sum(now, (i) => i.order.money)), "Запас станет меньше страхового раньше, чем придёт заказ"),
    tile("soon", "t-soon", "Заказать за две недели", soon.length, money(sum(soon, (i) => i.order.money)), "Срок заказа наступит в ближайшие 14 дней"),
    tile("short", "t-now", "Товара не хватит", short.length, `≈ ${money(sum(short, (i) => i.lost_money))} мимо`, "Закончится раньше, чем успеет приехать новый заказ"),
    tile("over", "t-over", "Лишний запас", over.length, `${money(sum(over, (i) => i.excess_money))} лежит`, `Хватит больше чем на ${state.plan.overstock_days} дней`),
  ];
  if (q) {
    tiles.push(
      el(
        "div",
        { class: "tile t-ok", title: `Прятали от программы последние недели, просили их угадать на ${q.weeks} недели вперёд и сравнивали с тем, что было. Восемь раз подряд.` },
        el("span", {}, "Ошибка прогноза на 4 недели"),
        el("b", {}, `${fmt(q.ours * 100)} %`), el("small", {}, `простое среднее: ${fmt(q.naive * 100)} %`),
      ),
    );
  }
  else {
    tiles.push(
      el("div", { class: "tile t-ok", title: "Чтобы проверить прогноз на прошлом, нужно больше года продаж" },
        el("span", {}, "Ошибка прогноза"), el("b", {}, "?"), el("small", {}, `истории ${state.plan.history_total} нед., нужно 57`)),
    );
  }
  $("tiles").replaceChildren(...tiles);
}

const toneOf = (i) => (i.status === "now" || i.stock === 0 ? "t-now" : `t-${i.status}`);

function rowTexts(i) {
  const left = i.stock === 0 ? "нет на складе" : `${fmt(i.stock)} шт.`;
  const until = i.out_on ? `до ${shortDate(i.out_on)}` : "надолго";
  if (i.status === "unknown") return { left, act: "нет данных", when: "" };
  if (i.order) {
    const when = i.order_in === 0 ? "сегодня" : `до ${shortDate(i.order.on)}`;
    return { left: `${left}, хватит ${until}`, act: `+${fmt(i.order.qty)}`, when };
  }
  return { left: `${left}, хватит ${until}`, act: i.status === "over" ? "много" : "не нужно", when: i.status === "over" ? `${i.cover_days}+ дн.` : "" };
}

function renderList() {
  const query = $("search").value.trim().toLowerCase();
  const category = $("category").value;
  const items = state.plan.items.filter(
    (i) =>
      (!state.filter || FILTERS[state.filter](i)) &&
      (!category || i.category === category) &&
      (!query || `${i.sku} ${i.name}`.toLowerCase().includes(query)),
  );
  const top = $("list").scrollTop;
  $("list").replaceChildren(
    ...items.map((i) => {
      const t = rowTexts(i);
      return el(
        "li", {},
        el(
          "button",
          { type: "button", class: `row ${toneOf(i)}`, "aria-current": String(i.id === state.id), onclick: () => select(i.id) },
          el("b", { title: i.name }, i.name), el("span", { class: "do" }, t.act),
          el("span", {}, `${i.sku} · ${t.left}`), el("span", { class: "when" }, t.when),
        ),
      );
    }),
  );
  $("list").scrollTop = top;
  $("empty").hidden = items.length > 0;
}

function select(id) {
  state.id = id;
  renderList();
  renderDetail();
  $("detail").scrollTop = 0;
}

/* ---------------------------------------------------------------- товар */

function adviceText(i) {
  if (i.status === "unknown") return "Продаж пока слишком мало, прогнозировать не из чего. Впишите свой прогноз по неделям в таблицу ниже, и программа посчитает заказ.";
  const lost = i.lost_before > 0 ? ` До прихода не хватит примерно ${fmt(i.lost_before)} шт.` : "";
  if (i.order) {
    const o = i.order;
    const start = i.order_in === 0 ? "Закажите сегодня" : `Закажите до ${dayMonth(o.on)}`;
    const round = o.qty > o.need && (i.pack > 1 || o.qty === i.moq) ? `, нужно ${fmt(o.need)}, округлено до партии` : "";
    return `${start}: ${fmt(o.qty)} шт. на ${money(o.money)}${round}. Придёт ${dayMonth(o.arrives_on)}.${lost}`;
  }
  if (i.status === "over") return `Заказывать не нужно. Лишних примерно ${fmt(i.excess)} шт. на ${money(i.excess_money)}: их хватит больше чем на ${state.plan.overstock_days} дней.`;
  if (lost) return `Товар закончится ${dayMonth(i.out_on)}, новый заказ не успеет.${lost} Заказывать сейчас невыгодно: сезон проходит, партия залежится.`;
  return "Заказывать пока не нужно: на ближайшие полгода хватает.";
}

function comingText(c) {
  if (c.arrived) return `${dayMonth(c.expected_on)}, войдёт в остаток со следующей загрузкой данных`;
  if (c.late) return `опаздывает, ждали ${dayMonth(c.expected_on)}, считаем, что придёт сегодня`;
  return `ждём ${dayMonth(c.expected_on)}`;
}

function renderDetail() {
  const i = current();
  $("detail").hidden = !i;
  if (!i || state.drag) return;
  $("d-name").textContent = i.name;
  $("d-meta").textContent = `${i.sku} · ${i.category} · ${i.supplier}, везёт ${i.lead_days} ${daysWord(i.lead_days)} · партия от ${fmt(i.moq)}, коробка ${fmt(i.pack)}`;
  const coming = i.coming.reduce((sum, c) => sum + c.qty, 0);
  const fact = (name, value, bad) => el("div", {}, el("dt", {}, name), el("dd", { class: bad ? "bad" : null }, value));
  $("d-facts").replaceChildren(
    fact("На складе", fmt(i.stock), i.stock === 0),
    fact("Едет", fmt(coming)),
    fact("Закончится", i.out_on ? dayMonth(i.out_on) : i.status === "unknown" ? "неизвестно" : "не скоро", i.out_on && daysBetween(state.plan.today, i.out_on) < i.lead_days),
    fact("Себестоимость / цена", `${fmt(i.cost)} / ${fmt(i.price)} ₽`),
  );
  $("d-advice").className = `advice ${toneOf(i)}`;
  $("d-advice-text").textContent = adviceText(i);
  if (i.drafted) $("d-advice-text").append(` В черновике уже ${fmt(i.drafted)} шт. `, el("a", { href: "#purchase" }, "Открыть закупку"));
  $("order-form").hidden = !i.order;
  $("btn-order").textContent = i.drafted ? "Изменить" : "В заказ";
  if (i.order) {
    $("order-qty").value = i.drafted || i.order.qty;
    $("order-qty").min = Math.ceil(i.moq / i.pack) * i.pack;
    $("order-qty").step = i.pack;
  }
  $("d-coming").replaceChildren(
    ...i.coming.map((c) =>
      el(
        "li", {},
        `${c.arrived ? "Приехало" : "Едет"} ${fmt(c.qty)} шт., `,
        el("span", { class: c.late ? "late" : null }, comingText(c)),
        c.order_id ? " " : null,
        c.order_id ? el("button", { type: "button", class: "link", onclick: () => openOrder(c.order_id) }, `заказ №${c.order_id}`) : null,
        c.late && c.purchase_id ? " " : null,
        c.late && c.purchase_id
          ? el("button", { type: "button", class: "link", title: "Партия приехала и уже есть в загруженном остатке", onclick: () => change(() => api("POST", `/purchases/${c.purchase_id}/received`), "Отмечено: приехало.") }, "уже в остатке")
          : null,
      ),
    ),
  );
  if (document.activeElement !== $("t-cover")) $("t-cover").value = i.cover_days_wanted;
  if (document.activeElement !== $("t-safety")) $("t-safety").value = i.safety_days;
  $("btn-auto").disabled = i.edits.every((e) => e === null);
  renderLegend();
  renderChart(i);
  renderWeeks(i);
}

/* ---------------------------------------------------------------- график */

function renderLegend() {
  const keys = [["k-fact", "продано"], ["k-hidden", "купили бы, но товара не было"], ["k-plan", "прогноз, тяните мышью"], ["k-hand", "ваша правка"], ["k-lost", "товара нет"]];
  $("legend").replaceChildren(...keys.map(([cls, text]) => el("li", {}, el("i", { class: cls }), text)));
}

function niceMax(value) {
  const power = 10 ** Math.floor(Math.log10(Math.max(value, 1)));
  return [1, 1.5, 2, 3, 4, 5, 6, 8, 10].map((k) => k * power).find((v) => v >= value);
}

function runs(values) {
  const found = [];
  values.forEach((v, k) => {
    if (v === null) return;
    if (!k || values[k - 1] === null) found.push([k, []]);
    found.at(-1)[1].push(v);
  });
  return found;
}

function renderChart(i) {
  const box = $("chart");
  const width = Math.max(box.clientWidth, 320);
  const past = state.plan.history_weeks.length, ahead = state.plan.weeks.length, n = past + ahead;
  const room = Math.min(Math.max(window.innerHeight - 690, 0), 260); // высокий экран: выше график
  const left = 44, right = 8, top = 8, demandH = 96 + Math.round(room * 0.6), gap = 32, stockH = 58 + Math.round(room * 0.35), bottom = 18;
  const step = (width - left - right) / n, bar = Math.max(step - 2, 2);
  const x = (w) => left + w * step + 1;
  const base = top + demandH, stockTop = base + gap, stockBase = stockTop + stockH;
  const height = stockBase + bottom;
  const plan = finalOf(i);
  const maxD = niceMax(Math.max(...i.history.sold, ...i.history.demand.map((d) => d ?? 0), ...plan, ...i.auto, 4) * 1.12);
  const maxS = niceMax(Math.max(...i.history.left, ...i.left, ...i.left_ordered, 4) * 1.05);
  const yD = (v) => base - (Math.min(v, maxD) / maxD) * demandH;
  const yS = (v) => stockBase - (Math.min(v, maxS) / maxS) * stockH;
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, height, role: "img", "aria-label": `Спрос и остаток по неделям: ${i.name}. Те же числа в таблице ниже.` });

  const axis = (max, y) => {
    for (const part of [0, 0.5, 1]) {
      root.append(svg("line", { class: part ? "grid-line" : "axis-line", x1: left, x2: width - right, y1: y(max * part), y2: y(max * part) }));
      const label = svg("text", { x: left - 6, y: y(max * part) + 4, "text-anchor": "end" });
      label.textContent = fmt(max * part);
      root.append(label);
    }
  };
  axis(maxD, yD);
  axis(maxS, yS);
  const title = svg("text", { class: "title", x: 0, y: stockTop - 9 });
  title.textContent = "Остаток на складе, штук на конец недели";
  root.append(title);

  const weeks = [...state.plan.history_weeks, ...state.plan.weeks];
  let lastMonth = -1, lastX = -99;
  weeks.forEach((iso, w) => {
    const month = toDate(iso).getMonth();
    if (month === lastMonth) return;
    lastMonth = month;
    if (x(w) - lastX < 34 || w > n - 2) return;
    lastX = x(w);
    const label = svg("text", { x: x(w), y: height - 5 });
    label.textContent = toDate(iso).toLocaleDateString("ru-RU", { month: "short" }).replace(".", "");
    root.append(label);
  });

  // прошлое
  i.history.sold.forEach((sold, w) => {
    const demand = i.history.demand[w];
    if (i.history.days_out[w] > 0) {
      root.append(svg("rect", { class: "lost", x: x(w), y: base + 2, width: bar, height: 4, opacity: 0.35 + (0.65 * i.history.days_out[w]) / 7 }));
      if (demand > sold + 0.5) root.append(svg("rect", { class: "hidden-demand", x: x(w) + 0.5, y: yD(demand), width: bar - 1, height: Math.max(yD(sold) - yD(demand), 1) }));
    }
    root.append(svg("rect", { class: "fact", x: x(w), y: yD(sold), width: bar, height: base - yD(sold), rx: 1.5 }));
  });

  // будущее
  const bars = plan.map((value, k) => {
    const w = past + k;
    if (i.lost[k] > 0.5) root.append(svg("rect", { class: "lost", x: x(w), y: base + 2, width: bar, height: 4, opacity: 0.35 + 0.65 * Math.min(i.lost[k] / Math.max(value, 1), 1) }));
    const node = svg("rect", { class: i.edits[k] === null ? "plan" : "hand", x: x(w), y: yD(value), width: bar, height: base - yD(value), rx: 1.5 });
    root.append(node);
    if (i.edits[k] !== null) root.append(svg("line", { class: "auto-mark", x1: x(w) - 1, x2: x(w) + bar + 1, y1: yD(i.auto[k]), y2: yD(i.auto[k]) }));
    return node;
  });

  // остаток
  const at = (w) => Math.max(x(w) + bar / 2, left);
  const line = (values, from) => values.map((v, k) => `${k ? "L" : "M"}${at(from + k).toFixed(1)} ${yS(v).toFixed(1)}`).join("");
  const now = i.stock;
  const leftBefore = past ? [...i.history.left.slice(0, -1), now] : [];
  // Остаток записан не за все недели: рисуем только известные куски, пропуск не соединяем.
  for (const [from, values] of runs([...leftBefore, ...i.left])) {
    root.append(svg("path", { class: "stock-area", d: `${line(values, from)}L${at(from + values.length - 1)} ${stockBase}L${at(from)} ${stockBase}Z` }));
  }
  for (const [from, values] of runs(leftBefore)) root.append(svg("path", { class: "stock-line", d: line(values, from) }));
  root.append(svg("path", { class: "stock-line future", d: line([now, ...i.left], past - 1) }));
  if (i.order) {
    root.append(svg("path", { class: "stock-line ordered", d: line([now, ...i.left_ordered], past - 1) }));
    const end = i.left_ordered.findIndex((v, k) => v > i.left[k] + 1);
    if (end >= 0) {
      const label = svg("text", { x: Math.min(at(past + end) + 4, width - 110), y: Math.max(yS(i.left_ordered[end]) - 5, stockTop + 9) });
      label.textContent = "если заказать";
      root.append(label);
    }
  }
  i.arrivals.forEach((qty, k) => {
    if (qty > 0) root.append(svg("path", { class: "arrival", d: `M${at(past + k) - 5} ${stockBase + 1}h10l-5 -8z` }));
  });
  root.append(svg("line", { class: "today", x1: left + past * step, x2: left + past * step, y1: top - 4, y2: stockBase }));

  // подсказка и перетаскивание
  const band = svg("rect", { class: "hover-band", y: top, width: step, height: stockBase - top });
  const value = svg("text", { class: "drag-value", "text-anchor": "middle" });
  const zone = svg("rect", { x: left + past * step, y: 0, width: ahead * step, height: base + 6, class: "drag-zone" });
  root.append(band, zone, value);
  const weekAt = (event) => {
    const box2 = root.getBoundingClientRect();
    return Math.floor(((event.clientX - box2.left) * (width / box2.width) - left) / step);
  };
  const valueAt = (event) => {
    const box2 = root.getBoundingClientRect();
    return Math.max(0, Math.round(((base - (event.clientY - box2.top) * (height / box2.height)) / demandH) * maxD));
  };
  root.addEventListener("pointermove", (event) => {
    if (state.drag) return;
    const w = weekAt(event);
    if (w < 0 || w >= n) return hideTip(band);
    band.setAttribute("x", left + w * step);
    band.classList.add("on");
    showTip(event, tipText(i, w, past));
  });
  root.addEventListener("pointerleave", () => state.drag || hideTip(band));
  zone.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    const k = weekAt(event) - past;
    if (k < 0 || k >= ahead) return;
    state.drag = { k, y: event.clientY, moved: false, qty: null };
    zone.setPointerCapture(event.pointerId);
  });
  zone.addEventListener("pointermove", (event) => {
    const drag = state.drag;
    if (!drag || (!drag.moved && Math.abs(event.clientY - drag.y) < 4)) return;
    drag.moved = true;
    drag.qty = Math.min(valueAt(event), Math.round(maxD));
    hideTip(band);
    bars[drag.k].setAttribute("class", "hand");
    bars[drag.k].setAttribute("y", yD(drag.qty));
    bars[drag.k].setAttribute("height", base - yD(drag.qty));
    value.setAttribute("x", at(past + drag.k));
    value.setAttribute("y", Math.max(yD(drag.qty) - 5, 12));
    value.textContent = fmt(drag.qty);
  });
  const finish = (save) => {
    const drag = state.drag;
    state.drag = null;
    if (!drag?.moved) return;
    if (save) saveForecast({ [state.plan.weeks[drag.k]]: drag.qty });
    else renderDetail();
  };
  zone.addEventListener("pointerup", () => finish(true));
  zone.addEventListener("pointercancel", () => finish(false));
  zone.addEventListener("dblclick", (event) => {
    const k = weekAt(event) - past;
    if (i.edits[k] != null) saveForecast({ [state.plan.weeks[k]]: null });
  });
  hideTip();
  box.replaceChildren(root);
}

function tipText(i, w, past) {
  const lines = [];
  if (w < past) {
    const h = i.history;
    lines.push(`Неделя с ${dayMonth(state.plan.history_weeks[w])}`, `Продано: ${fmt(h.sold[w])}`);
    if (h.days_out[w]) lines.push(`Без товара: ${h.days_out[w]} ${daysWord(h.days_out[w])}`);
    if (h.demand[w] === null) lines.push("Спрос неизвестен");
    else if (h.demand[w] > h.sold[w] + 0.5) lines.push(`Могли бы продать: ${fmt(h.demand[w])}`);
    lines.push(h.left[w] === null ? "Остаток не записан" : `Остаток: ${fmt(h.left[w])}`);
  } else {
    const k = w - past;
    lines.push(`Неделя с ${dayMonth(state.plan.weeks[k])}`, `Прогноз: ${fmt(i.edits[k] ?? i.auto[k])}`);
    if (i.edits[k] !== null) lines.push(`Расчёт был: ${fmt(i.auto[k])}`, "Двойной щелчок вернёт расчёт");
    if (i.arrivals[k]) lines.push(`Приход: +${fmt(i.arrivals[k])}`);
    lines.push(`Остаток: ${fmt(i.left[k])}`);
    if (i.lost[k] > 0.5) lines.push(`Не хватит: ${fmt(i.lost[k])}`);
  }
  return lines;
}

function showTip(event, lines) {
  const tip = $("tip");
  tip.replaceChildren(...lines.flatMap((line, k) => (k ? [document.createElement("br"), line] : [el("b", {}, line)])));
  tip.hidden = false;
  const flip = event.clientX > window.innerWidth - 250;
  tip.style.left = `${event.clientX + (flip ? -tip.offsetWidth - 14 : 14)}px`;
  tip.style.top = `${Math.min(event.clientY + 12, window.innerHeight - tip.offsetHeight - 8)}px`;
}

function hideTip(band) {
  $("tip").hidden = true;
  band?.classList.remove("on");
}

/* ---------------------------------------------------------------- таблица недель */

// Таблица строится один раз на товар, дальше меняются только числа: клетку, в которую пишут, трогать нельзя.
function renderWeeks(i) {
  const box = $("weeks");
  if (box.dataset.key !== `${i.id} ${state.plan.today}`) buildWeeks(box, i);
  const [forecast, arrivals, left, ordered] = box.querySelectorAll("tbody tr");
  finalOf(i).forEach((v, k) => {
    const input = forecast.cells[k + 1].firstChild;
    const edited = i.edits[k] !== null, shown = String(Math.round(v));
    const typing = input === document.activeElement && input.value !== input.dataset.shown && input.value !== shown;
    if (!typing) input.value = shown;
    input.dataset.shown = shown;
    input.className = edited ? "edited" : "";
    input.title = edited ? `Ваша правка, расчёт: ${fmt(i.auto[k])}. Пустая клетка вернёт расчёт` : "Расчёт. Впишите своё число";
    const set = (row, text, cls = "") => {
      row.cells[k + 1].textContent = text;
      row.cells[k + 1].className = cls;
    };
    set(arrivals, i.arrivals[k] ? `+${fmt(i.arrivals[k])}` : "", "plus");
    set(left, fmt(i.left[k]), i.lost[k] > 0.5 ? "none" : "");
    set(ordered, i.order ? fmt(i.left_ordered[k]) : "");
  });
}

function buildWeeks(box, i) {
  const weeks = state.plan.weeks;
  const row = (name, cells) => el("tr", {}, el("th", { scope: "row" }, name), ...cells);
  const blank = () => weeks.map(() => el("td"));
  box.replaceChildren(
    el(
      "table", {},
      el("thead", {}, row("Неделя с", weeks.map((iso) => el("th", { scope: "col" }, shortDate(iso))))),
      el(
        "tbody", {},
        row("Прогноз", weeks.map((iso, k) =>
          el("td", {}, el("input", {
            type: "number", min: 0, max: 1000000, step: 1, "data-week": k,
            "aria-label": `Прогноз, неделя с ${dayMonth(iso)}`, onchange: onWeekInput,
          })),
        )),
        row("Приход", blank()), row("Остаток", blank()), row("Если заказать", blank()),
      ),
    ),
  );
  box.dataset.key = `${i.id} ${state.plan.today}`;
  box.scrollLeft = 0;
}

function onWeekInput(event) {
  const input = event.target;
  const week = state.plan.weeks[Number(input.dataset.week)];
  if (input.value === "") {
    if (input.validity.badInput || !input.classList.contains("edited")) input.value = input.dataset.shown;
    else saveForecast({ [week]: null });
    return;
  }
  const qty = Math.round(Number(input.value));
  if (!(qty >= 0 && qty <= 1000000)) {
    toast("Прогноз: целое число от 0 до 1 000 000.", true);
    input.value = input.dataset.shown;
    return;
  }
  saveForecast({ [week]: qty });
}

/* ---------------------------------------------------------------- загрузка: Excel и CheckStock */

// from: откуда берём; example: придуманный журнал CheckStock; turn: номер проверки, ответы старых проверок не нужны
const upload = { from: "excel", file: null, example: false, turn: 0 };

function openImport(from) {
  Object.assign(upload, { from, file: null, example: false, turn: upload.turn + 1 });
  $("import-title").textContent = from === "excel" ? "Загрузить свои данные из Excel" : "Взять данные из CheckStock";
  document.querySelectorAll("[data-from]").forEach((node) => { node.hidden = node.dataset.from !== from; });
  $("file").value = "";
  $("drop-title").textContent = "Выберите файл или перетащите его сюда";
  $("opt-fbo").checked = true;
  $("opt-replace").checked = false;
  clearReport();
  $("import").showModal();
  if (from === "checkstock") check();
}

function clearReport(...nodes) {
  $("report").replaceChildren(...nodes);
  for (const id of ["btn-apply", "btn-example", "opt-fbo-row", "opt-replace-row"]) $(id).hidden = true;
}

const note = (tone, title, lines = []) =>
  el("div", { class: `note ${tone}` }, el("b", {}, title), lines.length ? el("ul", {}, ...lines.map((line) => el("li", {}, line))) : null);

function request(method, step) {
  const query = new URLSearchParams({ replace: $("opt-replace").checked });
  if (upload.from === "excel") {
    query.set("name", upload.file.name);
    return api("POST", `/import${step}?${query}`, upload.file);
  }
  query.set("fbo", $("opt-fbo").checked);
  query.set("example", upload.example);
  return api(method, `/checkstock?${query}`);
}

async function check() {
  const turn = ++upload.turn;
  $("btn-apply").disabled = true;
  if (!$("report").querySelector("table")) clearReport(el("p", { class: "muted note" }, upload.from === "excel" ? "Проверяю файл…" : "Читаю журнал…"));
  try {
    const report = await request("GET", "/check");
    if (turn === upload.turn) showReport(report);
  } catch (error) {
    if (turn === upload.turn) showFailure(error);
  }
  if (turn === upload.turn) $("btn-apply").disabled = false;
}

function showFailure(error) {
  clearReport(note("t-now", error.message));
  $("btn-example").hidden = upload.from !== "checkstock" || upload.example || !state.plan.invented;
}

function checkFile(file) {
  if (!file) return;
  upload.file = file;
  $("drop-title").textContent = file.name;
  clearReport();
  check();
}

function showReport(r) {
  const span = (s) => (s ? `с ${toDate(s.from).toLocaleDateString("ru-RU")} по ${toDate(s.to).toLocaleDateString("ru-RU")}` : "");
  const line = (name, value, more) => el("tr", {}, el("td", {}, name), el("td", {}, el("b", {}, value), ` ${more}`));
  const rows = [line("Товары", fmt(r.products), r.fresh || !r.products ? "" : `новых: ${fmt(r.new_products)}`)];
  if (r.outflow) {
    rows.push(
      line("Заказы FBS", `${fmt(r.outflow.fbs)} шт.`, r.outflow.fbs ? span(r.sales_span) : ""),
      line("Поставки FBO", `${fmt(r.outflow.fbo)} шт.`, ""),
      line("Остаток по дням", span(r.stock_span), ""),
    );
  } else {
    rows.push(
      line("Продажи, строк", fmt(r.sales), span(r.sales_span)),
      line("Остатки, строк", fmt(r.stock), span(r.stock_span)),
      line("Едет, партий", fmt(r.coming), ""),
    );
  }
  const parts = [el("table", { class: "report-table" }, ...rows)];
  if (upload.example) parts.unshift(note("t-ok", "Это придуманный журнал за два года, а не ваши данные"));
  if (r.error_count) {
    const more = r.error_count > r.errors.length ? [`…и ещё ${fmt(r.error_count - r.errors.length)}`] : [];
    const title = r.outflow ? "Загрузить нельзя" : `Ошибок: ${fmt(r.error_count)}. Исправьте в Excel, сохраните и выберите файл снова`;
    parts.push(note("t-now", title, [...r.errors, ...more]));
  }
  if (r.warnings.length) parts.push(note("t-soon", "Обратите внимание", r.warnings));
  if (r.ok) {
    if (r.invented) parts.push(note("t-ok", "Примерные данные будут заменены."));
    else if (r.fresh) parts.push(note("t-now", "Всё загруженное раньше, правки и заказы будут удалены."));
    else parts.push(note("t-ok", "Новые дни добавятся, совпавшие обновятся. Правки прогноза и заказы останутся."));
  }
  $("report").replaceChildren(...parts);
  $("btn-apply").hidden = !r.ok;
  $("opt-fbo-row").hidden = !r.outflow?.fbo;
  $("opt-replace-row").hidden = r.invented;
  const short = r.outflow && (!r.sales_span || daysBetween(r.sales_span.from, r.sales_span.to) < 27);
  $("btn-example").hidden = !short || upload.example || !r.invented;
}

// После загрузки список товаров другой. Говорим прямо, что изменилось и куда смотреть.
function showLoaded(plan) {
  const blank = plan.items.filter((i) => i.status === "unknown").length;
  const now = plan.items.filter((i) => i.status === "now").length;
  let next = "Срочного сейчас нет. Выберите товар слева, справа появится его прогноз.";
  if (blank === plan.items.length) next = "Продаж пока мало, поэтому прогноза нет. Выберите товар слева и впишите в таблицу внизу, сколько ждёте продаж в неделю.";
  else if (now) next = `Заказать сейчас: ${now}. Они первые в списке слева, а собрать заказ можно во вкладке «Закупка».`;
  $("hint-text").textContent = `Загружено из «${plan.source}». Теперь в программе товаров: ${plan.items.length}. ${next}`;
  $("hint").hidden = false;
}

$("hint-close").addEventListener("click", () => { $("hint").hidden = true; redrawChart(); });
$("btn-import").addEventListener("click", () => openImport("excel"));
$("btn-checkstock").addEventListener("click", () => openImport("checkstock"));
$("opt-fbo").addEventListener("change", check);
$("opt-replace").addEventListener("change", check);
$("btn-example").addEventListener("click", () => {
  upload.example = true;
  clearReport();
  check();
});
$("file").addEventListener("change", (event) => {
  checkFile(event.target.files[0]);
  event.target.value = ""; // чтобы исправленный файл с тем же именем можно было выбрать снова
});
for (const type of ["dragover", "dragleave", "drop"]) {
  $("import").addEventListener(type, (event) => {
    event.preventDefault();
    if (upload.from !== "excel") return;
    $("drop").classList.toggle("over", type === "dragover");
    if (type === "drop") checkFile(event.dataTransfer.files[0]);
  });
}
$("btn-apply").addEventListener("click", async (event) => {
  event.target.disabled = true;
  event.target.textContent = "Загружаю…";
  try {
    const plan = await request("POST", "");
    state.id = null;
    state.filter = "";
    $("search").value = "";
    $("import").close();
    setPlan(plan);
    location.hash = "#plan";
    showLoaded(plan);
    await loadPurchasing(true);
  } catch (error) {
    if (error.report) showReport(error.report);
    else showFailure(error);
  }
  event.target.disabled = false;
  event.target.textContent = "Загрузить";
});

/* ---------------------------------------------------------------- события */

$("search").addEventListener("input", renderList);
$("category").addEventListener("change", renderList);
document.querySelectorAll("[data-scale]").forEach((button) =>
  button.addEventListener("click", () => {
    const id = state.id;
    change(() => {
      const i = state.plan.items.find((item) => item.id === id);
      const weeks = Object.fromEntries(finalOf(i).map((v, k) => [state.plan.weeks[k], Math.round(v * Number(button.dataset.scale))]));
      return api("PUT", `/products/${id}/forecast`, { weeks });
    });
  }),
);
$("btn-auto").addEventListener("click", () => saveForecast(Object.fromEntries(state.plan.weeks.map((w) => [w, null]))));
$("terms").addEventListener("submit", (event) => event.preventDefault());
$("terms").addEventListener("change", (event) => {
  const name = event.target.id === "t-cover" ? "cover_days" : "safety_days";
  if (!event.target.checkValidity()) return event.target.reportValidity();
  const id = state.id, value = Number(event.target.value);
  change(() => api("PATCH", `/products/${id}/terms`, { [name]: value }));
});
$("order-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = state.id, qty = Number($("order-qty").value);
  $("btn-order").disabled = true;
  // Количество ставится, а не прибавляется: повторный щелчок или повтор после обрыва связи ничего не испортит.
  await act(() => api("POST", "/orders", { lines: { [id]: qty } }), "Добавлено в черновик. Отправить его можно во вкладке «Закупка».");
  $("btn-order").disabled = false;
});
$("btn-reset").addEventListener("click", async (event) => {
  const own = state.plan && !state.plan.invented ? "Ваши загруженные данные, правки и заказы будут удалены" : "Все правки и заказы пропадут";
  if (!window.confirm(`${own}, вернутся примерные данные. Продолжить?`)) return;
  event.target.disabled = true;
  try {
    setPlan(await api("POST", "/demo/reset"));
    $("hint").hidden = true;
    await loadPurchasing(true);
    toast("Примерные данные восстановлены.");
  } catch (error) {
    toast(error.message, true);
  }
  event.target.disabled = false;
});
$("btn-theme").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem("nextstock-theme", next);
  } catch {
    // хранилище недоступно: тема останется до закрытия страницы
  }
});
const redrawChart = () => state.plan && current() && !state.drag && !$("view-plan").hidden && renderChart(current());
document.addEventListener("click", (event) => {
  if (!$("data-menu").contains(event.target) || event.target.closest(".menu-list")) $("data-menu").open = false;
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") $("data-menu").open = false;
});
let resizeTimer;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(redrawChart, 120);
});
