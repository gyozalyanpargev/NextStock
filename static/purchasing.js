"use strict";
// Вкладка «Закупка». Общие функции (el, api, fmt, state…) живут в app.js, он загружается первым.

const buy = {
  data: null,
  own: new Map(), // что человек поменял сам: id товара -> { on, qty }
  side: "orders",
  open: null, // номер раскрытого заказа
  receiving: null, // приёмка: { id, on, lines: Map, rest, rest_on }
};

const plusDays = (iso, days) => {
  const date = toDate(iso);
  date.setDate(date.getDate() + days);
  return [date.getFullYear(), String(date.getMonth() + 1).padStart(2, "0"), String(date.getDate()).padStart(2, "0")].join("-");
};

/* ---------------------------------------------------------------- данные */

function budgetValue() {
  const text = $("p-budget").value.replace(/[\s₽]/g, "").replace(",", ".");
  if (!text) return null;
  const value = Number(text);
  return value >= 0 && value <= 1e12 ? value : NaN;
}

let turn = 0;
async function loadPurchasing(fresh = false) {
  const mine = ++turn;
  const budget = budgetValue();
  $("p-budget").classList.toggle("bad", Number.isNaN(budget));
  if (Number.isNaN(budget)) return;
  const query = new URLSearchParams({ ahead: $("p-ahead").checked });
  if (budget !== null) query.set("budget", budget);
  const data = await api("GET", `/purchasing?${query}`);
  if (mine !== turn) return; // пока ждали, бюджет поменяли ещё раз
  buy.data = data;
  if (fresh) Object.assign(buy, { own: new Map(), open: null, receiving: null });
  renderPurchasing();
}

// Любое действие меняет и план, и закупку: после него обновляем оба экрана.
function act(work, done) {
  queue = queue.then(async () => {
    let result = null;
    try {
      result = await work();
      if (done) toast(done);
    } catch (error) {
      toast(error.message, true);
    }
    try {
      await load();
      await loadPurchasing();
    } catch (error) {
      toast(error.message, true);
    }
    return result;
  });
  return queue;
}

function renderPurchasing() {
  const { orders } = buy.data;
  const active = orders.filter((o) => o.status === "draft" || (o.status === "sent" && o.late_days)).length;
  $("tab-count").hidden = !active;
  $("tab-count").textContent = active;
  $("tab-count").title = "Черновики и опоздавшие заказы";
  renderGoods();
  renderSide();
}

/* ---------------------------------------------------------------- что заказать */

const chosen = (g) => ({ on: g.picked, qty: g.qty, ...buy.own.get(g.id) });
const override = (g, patch) => buy.own.set(g.id, { ...buy.own.get(g.id), ...patch });

function renderGoods() {
  const goods = buy.data.goods;
  const groups = Map.groupBy ? Map.groupBy(goods, (g) => g.supplier_id) : groupBySupplier(goods);
  const rows = [];
  for (const list of groups.values()) {
    const all = el("input", { type: "checkbox", "aria-label": `Выбрать всё у поставщика ${list[0].supplier}`, onchange: (event) => {
      list.forEach((g) => override(g, { on: event.target.checked }));
      renderGoods();
    } });
    const marked = list.filter((g) => chosen(g).on).length;
    all.checked = marked === list.length;
    all.indeterminate = marked > 0 && marked < list.length;
    rows.push(el("tr", { class: "group" }, el("td", {}, all), el("th", { colspan: 5, scope: "rowgroup" }, `${list[0].supplier} `, el("span", {}, `везёт ${list[0].lead_days} ${daysWord(list[0].lead_days)}`))));
    list.forEach((g) => rows.push(goodRow(g)));
  }
  $("p-goods").replaceChildren(
    goods.length
      ? el("table", { class: "goods" },
          el("thead", {}, el("tr", {}, ...["", "Товар", "Без заказа потеряем", "Штук", "Цена", "Сумма"].map((t) => el("th", { scope: "col", title: t.startsWith("Без") ? "Прибыль за месяц после срока поставки, если эту партию не заказать" : null }, t)))),
          el("tbody", {}, ...rows))
      : el("p", { class: "empty" }, emptyText()),
  );
  renderTotal();
}

function groupBySupplier(goods) {
  const groups = new Map();
  goods.forEach((g) => groups.set(g.supplier_id, [...(groups.get(g.supplier_id) ?? []), g]));
  return groups;
}

function emptyText() {
  if (buy.data.orders.some((o) => o.status === "draft")) return "Всё нужное уже в черновиках справа. Проверьте их и отправьте поставщикам.";
  return $("p-ahead").checked ? "На ближайшие две недели заказывать ничего не нужно." : "Срочного нет. Поставьте галочку «и на две недели вперёд», чтобы заказать заранее.";
}

function goodRow(g) {
  const now = chosen(g);
  const min = Math.ceil(g.moq / g.pack) * g.pack;
  const sum = el("td", {}, money(now.qty * g.cost));
  const row = el("tr", { class: now.on ? null : "off" });
  row.append(
    el("td", {}, el("input", { type: "checkbox", checked: now.on, "aria-label": `Заказать: ${g.name}`, onchange: (event) => {
      override(g, { on: event.target.checked });
      renderGoods();
    } })),
    el("td", { class: "name" }, el("button", { type: "button", class: "link plain", title: "Открыть прогноз товара", onclick: () => openProduct(g.id) }, g.name),
      el("span", {}, `${g.sku} · ${g.status === "now" ? "заказать сегодня" : `до ${shortDate(g.on)}`}`)),
    el("td", {}, g.risk ? (g.risk_profit ? `${money(g.risk_profit)}` : `${fmt(g.risk)} шт.`) : el("span", { class: "muted", title: "Месяц после срока поставки проживём и без этой партии" }, "потерь нет")),
    el("td", {}, el("input", {
      type: "number", min, step: g.pack, value: now.qty, title: `Партия от ${fmt(g.moq)}, коробка ${fmt(g.pack)}`, "aria-label": `Сколько заказать: ${g.name}`,
      oninput: (event) => {
        if (!event.target.checkValidity() || !event.target.value) return;
        override(g, { qty: Number(event.target.value) });
        sum.textContent = money(Number(event.target.value) * g.cost);
        renderTotal();
      },
      onchange: (event) => {
        if (event.target.value && event.target.checkValidity()) return;
        toast(`Поставщик продаёт от ${fmt(g.moq)} шт., коробками по ${fmt(g.pack)}.`, true);
        event.target.value = chosen(g).qty;
      },
    })),
    el("td", {}, money(g.cost)),
    sum,
  );
  return row;
}

function renderTotal() {
  const goods = buy.data.goods.filter((g) => chosen(g).on);
  const total = goods.reduce((sum, g) => sum + chosen(g).qty * g.cost, 0);
  const suppliers = new Set(goods.map((g) => g.supplier_id)).size;
  const budget = budgetValue();
  const parts = [`Товаров: ${goods.length}, поставщиков: ${suppliers}. `, el("b", {}, money(total))];
  if (budget !== null && !Number.isNaN(budget)) {
    const rest = budget - buy.data.spent - total;
    if (buy.data.spent) parts.push(" ", el("span", { class: "muted" }, `уже в заказах ${money(buy.data.spent)},`));
    parts.push(" ", el("span", { class: rest < 0 ? "late" : "muted" }, rest < 0 ? `больше бюджета на ${money(-rest)}` : `останется ${money(rest)}`));
  }
  const skipped = buy.data.goods.filter((g) => !chosen(g).on).reduce((sum, g) => sum + g.risk_profit, 0);
  if (skipped > 0) parts.push(" ", el("span", { class: "muted", title: "Прибыль за месяц после срока поставки" }, `без остального потеряем ${money(skipped)}`));
  $("p-total").replaceChildren(...parts);
  $("p-make").disabled = !goods.length;
}

async function makeOrders() {
  const goods = buy.data.goods.filter((g) => chosen(g).on);
  $("p-make").disabled = true;
  const result = await act(
    () => api("POST", "/orders", { lines: Object.fromEntries(goods.map((g) => [g.id, chosen(g).qty])) }),
  );
  if (result) {
    goods.forEach((g) => buy.own.delete(g.id));
    buy.side = "orders";
    buy.open = result.orders[0];
    toast(`Черновиков: ${result.orders.length}. Скачайте файл и отправьте поставщику.`);
    renderPurchasing();
  }
}

function openProduct(id) {
  state.filter = "";
  $("search").value = "";
  $("category").value = "";
  location.hash = "#plan";
  renderTiles();
  select(id);
  $("list").querySelector('[aria-current="true"]')?.scrollIntoView({ block: "center" });
}

/* ---------------------------------------------------------------- заказы */

function openOrder(id) {
  buy.side = "orders";
  buy.open = id;
  buy.receiving = null;
  location.hash = "#purchase";
  if (buy.data) renderSide();
}

const STATUS = { draft: ["s-draft", "черновик"], sent: ["s-sent", "едет"], received: ["s-done", "приехал"] };

function renderSide() {
  $("p-tab-orders").setAttribute("aria-pressed", String(buy.side === "orders"));
  $("p-tab-suppliers").setAttribute("aria-pressed", String(buy.side === "suppliers"));
  if (buy.side === "suppliers") return renderSuppliers();
  const orders = buy.data.orders;
  $("p-side").replaceChildren(
    ...(orders.length ? orders.map(orderCard) : [el("p", { class: "empty" }, "Заказов пока нет. Отметьте товары слева и нажмите «Собрать заказы».")]),
  );
}

function orderCard(o) {
  const open = buy.open === o.id;
  const late = o.status === "sent" && o.late_days > 0;
  const [cls, word] = late ? ["s-late", `опаздывает ${o.late_days} ${daysWord(o.late_days)}`] : STATUS[o.status];
  const when = { draft: "ещё не отправлен", sent: `ждём ${dayMonth(o.expected_on ?? buy.data.today)}`, received: `принят ${dayMonth(o.received_on ?? buy.data.today)}` }[o.status];
  return el(
    "article", { class: "order" },
    el("button", { type: "button", class: "order-head", "aria-expanded": String(open), onclick: () => { buy.open = open ? null : o.id; buy.receiving = null; renderSide(); } },
      el("b", {}, `№${o.id} · ${o.supplier}`), el("span", { class: `status ${cls}` }, word),
      el("span", { class: "muted" }, `${o.parent_id ? `довоз по №${o.parent_id}, ` : ""}${when}`), el("span", { class: "sum" }, money(o.money))),
    open ? orderBody(o) : null,
  );
}

function orderBody(o) {
  const receiving = buy.receiving?.id === o.id ? buy.receiving : null;
  const qtyCell = (line) => {
    if (o.status === "draft") {
      return el("input", {
        type: "number", min: Math.ceil(line.moq / line.pack) * line.pack, step: line.pack, value: line.qty, "aria-label": `Количество: ${line.name}`,
        onchange: (event) => {
          if (!event.target.value || !event.target.checkValidity()) {
            toast(`Поставщик продаёт от ${fmt(line.moq)} шт., коробками по ${fmt(line.pack)}.`, true);
            event.target.value = line.qty;
            return;
          }
          act(() => api("PUT", `/orders/${o.id}/lines/${line.product_id}`, { qty: Number(event.target.value) }));
        },
      });
    }
    return fmt(line.qty);
  };
  const lastCell = (line) => {
    if (o.status === "draft") {
      return el("button", { type: "button", class: "link", title: "Убрать из заказа", "aria-label": `Убрать: ${line.name}`, onclick: () => act(() => api("PUT", `/orders/${o.id}/lines/${line.product_id}`, { qty: 0 })) }, "✕");
    }
    if (receiving) {
      return el("input", {
        type: "number", min: 0, max: 1000000, step: 1, value: receiving.lines.get(line.product_id), "aria-label": `Приехало: ${line.name}`,
        oninput: (event) => {
          receiving.lines.set(line.product_id, event.target.value === "" ? NaN : Number(event.target.value));
          $("rest-box").hidden = !isShort(o, receiving);
        },
      });
    }
    if (o.status === "received") return el("span", { class: line.received_qty < line.qty ? "late" : null }, fmt(line.received_qty));
    return "";
  };
  const last = { draft: "", sent: receiving ? "Приехало" : "", received: "Приехало" }[o.status];
  return el(
    "div", { class: "order-body" },
    el("table", { class: "lines" },
      el("thead", {}, el("tr", {}, ...["Товар", "Штук", "Сумма", last].map((t) => el("th", { scope: "col" }, t)))),
      el("tbody", {}, ...o.lines.map((line) =>
        el("tr", {}, el("td", { class: "name" }, line.name, el("span", {}, line.sku)), el("td", {}, qtyCell(line)), el("td", {}, money(line.qty * line.cost)), el("td", {}, lastCell(line)))))),
    receiving ? receiveForm(o, receiving) : orderActions(o),
  );
}

function orderActions(o) {
  const file = el("a", { class: "btn", href: `/api/orders/${o.id}/file`, download: true }, "Скачать Excel");
  const button = (text, primary, onclick) => el("button", { type: "button", class: `btn${primary ? " btn-primary" : ""}`, onclick }, text);
  if (o.status === "draft") {
    return el("div", { class: "actions" }, file,
      button("Отправил", true, () => act(() => api("POST", `/orders/${o.id}/send`, {}), `Заказ №${o.id} в пути. План пересчитан.`)),
      button("Удалить", false, () => window.confirm(`Удалить черновик №${o.id}?`) && act(() => api("DELETE", `/orders/${o.id}`), "Черновик удалён.")));
  }
  if (o.status === "sent") {
    const date = el("input", { type: "date", value: o.expected_on, min: o.sent_on, max: plusDays(o.sent_on, 365), onchange: (event) => {
      if (!event.target.value || !event.target.checkValidity()) return renderSide();
      act(() => api("PATCH", `/orders/${o.id}`, { expected_on: event.target.value }), "Дата прихода изменена.");
    } });
    return el("div", { class: "actions" },
      el("label", {}, `Отправлен ${dayMonth(o.sent_on)}, ждём `, date), file,
      button("Приехало", true, () => { startReceiving(o); renderSide(); }),
      o.parent_id ? null : button("Вернуть в черновик", false, () => act(() => api("POST", `/orders/${o.id}/draft`), "Заказ снова черновик.")));
  }
  const took = daysBetween(o.sent_on, o.received_on);
  return el("div", { class: "actions" },
    el("p", {}, `Отправлен ${dayMonth(o.sent_on)}, ехал ${took} ${daysWord(took)}${o.late_days ? `, опоздал на ${o.late_days}` : ", вовремя"}.`), file,
    button("Отменить приёмку", false, () => act(() => api("DELETE", `/orders/${o.id}/receive`), "Приёмка отменена, заказ снова едет.")));
}

function startReceiving(o) {
  // На примерных данных время стоит, поэтому предлагаем обещанный день, а не сегодняшний.
  const on = state.plan.invented ? o.expected_on : buy.data.today;
  buy.receiving = { id: o.id, on, lines: new Map(o.lines.map((line) => [line.product_id, line.qty])), rest: true, rest_on: plusDays(on, 14) };
}

const isShort = (o, r) => o.lines.some((line) => r.lines.get(line.product_id) < line.qty);

function receiveForm(o, r) {
  const radio = (value, ...label) => el("label", {}, el("input", { type: "radio", name: "rest", checked: r.rest === value, onchange: () => { r.rest = value; } }), ...label);
  return el(
    "form", { class: "receive", onsubmit: (event) => { event.preventDefault(); finishReceiving(o, r); } },
    el("label", {}, "Приехало ", el("input", { type: "date", required: true, value: r.on, min: o.sent_on, max: state.plan.invented ? plusDays(o.sent_on, 365) : buy.data.today, oninput: (event) => { r.on = event.target.value; } })),
    el("div", { id: "rest-box", hidden: !isShort(o, r) },
      el("p", {}, "Приехало не всё. Остальное:"),
      radio(true, " довезут ", el("input", { type: "date", value: r.rest_on, "aria-label": "Когда довезут", oninput: (event) => { r.rest_on = event.target.value; } })),
      radio(false, " больше не ждём")),
    el("div", { class: "actions" }, el("button", { class: "btn btn-primary" }, "Принять"),
      el("button", { type: "button", class: "btn", onclick: () => { buy.receiving = null; renderSide(); } }, "Отмена")),
  );
}

async function finishReceiving(o, r) {
  const lines = Object.fromEntries(r.lines);
  if (Object.values(lines).some((qty) => !Number.isInteger(qty) || qty < 0)) return toast("Впишите, сколько приехало каждого товара. Если ничего, поставьте 0.", true);
  const short = isShort(o, r);
  if (short && r.rest && !r.rest_on) return toast("Укажите, когда довезут остальное.", true);
  const body = { received_on: r.on, lines, rest_on: short && r.rest ? r.rest_on : null };
  const done = await act(() => api("POST", `/orders/${o.id}/receive`, body).then(() => true), `Заказ №${o.id} принят.`);
  if (done) {
    buy.receiving = null;
    renderSide();
  }
}

/* ---------------------------------------------------------------- поставщики */

function renderSuppliers() {
  const rows = buy.data.suppliers.map((s) => {
    const change = (days) => act(() => api("PATCH", `/suppliers/${s.id}`, { lead_days: days }), `${s.name}: считаем по ${days} ${daysWord(days)}.`);
    const slower = s.advice && s.advice > s.lead_days;
    return el(
      "tr", {},
      el("td", { class: "name" }, s.name, el("span", {}, s.deliveries ? `поставок ${s.deliveries}, опозданий ${s.late}` : "поставок ещё не было")),
      el("td", {}, el("input", { type: "number", min: 1, max: 180, value: s.lead_days, "aria-label": `Срок поставки: ${s.name}`, onchange: (event) => {
        if (event.target.value && event.target.checkValidity()) return change(Number(event.target.value));
        toast("Срок поставки: от 1 до 180 дней.", true);
        event.target.value = s.lead_days;
      } })),
      el("td", {}, s.average === null ? "" : s.average.toLocaleString("ru-RU")),
      el("td", {}, slower ? el("button", { type: "button", class: "btn btn-small", title: "Четыре поставки из пяти укладываются в этот срок", onclick: () => change(s.advice) }, `Считать ${s.advice}`) : s.advice ? "верно" : ""),
    );
  });
  $("p-side").replaceChildren(
    el("table", { class: "lines" },
      el("thead", {}, el("tr", {}, ...["Поставщик", "Считаем, дней", "На деле", "Совет"].map((t) => el("th", { scope: "col" }, t)))),
      el("tbody", {}, ...rows)),
    el("p", { class: "muted note-plain" }, "«На деле» это средний срок от отправки до приёмки. Чем чаще отмечаете приёмку, тем точнее совет."),
  );
}

/* ---------------------------------------------------------------- события и запуск */

function showView() {
  const purchase = location.hash === "#purchase";
  $("view-plan").hidden = purchase;
  $("view-purchase").hidden = !purchase;
  $("tab-plan").setAttribute("aria-current", purchase ? "false" : "page");
  $("tab-purchase").setAttribute("aria-current", purchase ? "page" : "false");
  hideTip();
  if (!purchase) redrawChart(); // пока вкладка скрыта, ширина графика неизвестна
}

const report = (error) => toast(error.message, true);
let budgetTimer;
$("p-budget").addEventListener("input", () => {
  clearTimeout(budgetTimer);
  budgetTimer = setTimeout(() => {
    buy.own.forEach((own) => delete own.on); // новый бюджет: программа отмечает заново, количества остаются
    loadPurchasing().catch(report);
  }, 250);
});
$("p-ahead").addEventListener("change", () => loadPurchasing().catch(report));
$("p-make").addEventListener("click", makeOrders);
$("p-tab-orders").addEventListener("click", () => { buy.side = "orders"; renderSide(); });
$("p-tab-suppliers").addEventListener("click", () => { buy.side = "suppliers"; renderSide(); });
window.addEventListener("hashchange", showView);

showView();
load().then(() => loadPurchasing()).catch(report);
