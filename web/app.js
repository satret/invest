/* Инвест-аналитика: фронтенд */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

// Цвет следует за бенчмарком, а не за порядком на экране.
const BENCH_STYLE = {
  IMOEX: { slot: 1 }, MCFTR: { slot: 2 }, MCFTRR: { slot: 3 }, RGBITR: { slot: 4 },
  RGBI: { slot: 4, dash: true }, SP500_RUB: { slot: 5, dash: true }, SP500TR_RUB: { slot: 5 },
  SP500_USD: { slot: 6 }, KEYRATE: { slot: 7 }, INFLATION: { slot: 8 },
};
const BENCH_ORDER = ["IMOEX", "MCFTR", "MCFTRR", "RGBI", "RGBITR", "SP500_USD", "SP500_RUB", "SP500TR_RUB", "KEYRATE", "INFLATION"];

const state = {
  data: null, tab: "overview", period: "all",
  benches: new Set(["IMOEX", "MCFTRR", "SP500TR_RUB", "INFLATION"]),
  simBench: "MCFTRR", showClosed: false, hideDead: false, hideSmall: false, smallPct: 1, annualize: false,
  sort: { key: "value", dir: -1 }, accounts: null, detail: null,
};
try {
  const saved = JSON.parse(localStorage.getItem("invest-ui") || "{}");
  if (saved.benches) state.benches = new Set(saved.benches);
  if (saved.period) state.period = saved.period;
  if (saved.simBench) state.simBench = saved.simBench;
  if (saved.accounts) state.accounts = saved.accounts;
  if (saved.tab) state.tab = saved.tab;
  if (saved.hideDead) state.hideDead = true;
  if (saved.hideSmall) state.hideSmall = true;
  if (saved.smallPct > 0) state.smallPct = saved.smallPct;
} catch (e) { /* без сохранённых настроек */ }
// Параметры в адресе важнее сохранённых: ?accounts=id1,id2&tab=compare&period=1y
{
  const u = new URLSearchParams(location.search);
  if (u.get("accounts")) state.accounts = u.get("accounts").split(",");
  if (u.get("tab")) state.tab = u.get("tab");
  if (u.get("period")) state.period = u.get("period");
  state.demo = u.get("demo") === "1";
}
function save() {
  if (state.demo) return;  // демо не перетирает настройки
  try {
    localStorage.setItem("invest-ui", JSON.stringify({
      benches: [...state.benches], period: state.period, simBench: state.simBench,
      accounts: state.accounts, tab: state.tab, hideDead: state.hideDead,
      hideSmall: state.hideSmall, smallPct: state.smallPct,
    }));
  } catch (e) { /* игнорируем */ }
}

const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const slot = (n) => css(`--s${n}`);
const benchColor = (c) => slot(BENCH_STYLE[c]?.slot || 1);

// ---------- форматирование ----------
const nf0 = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 });
const nf2 = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const rub = (x) => (x == null ? "—" : nf0.format(Math.round(x)) + " ₽");
const rubShort = (x) => {
  if (x == null) return "—";
  const a = Math.abs(x);
  if (a >= 1e6) return nf2.format(x / 1e6) + " млн ₽";
  if (a >= 1e3) return nf0.format(x / 1e3) + " тыс ₽";
  return nf0.format(x) + " ₽";
};
const num = (x, d = 2) => (x == null ? "—" : new Intl.NumberFormat("ru-RU", { maximumFractionDigits: d }).format(x));
const pct = (x, d = 1, sign = true) => {
  if (x == null || !isFinite(x)) return "—";
  const s = (x * 100).toFixed(d).replace(".", ",");
  return (sign && x > 0 ? "+" : "") + s + " %";
};
const cls = (x) => (x == null ? "" : x > 0 ? "pos" : x < 0 ? "neg" : "");
const signed = (x, f = rub) => (x == null ? "—" : (x > 0 ? "+" : "") + f(x));
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const ruDate = (d) => (d ? d.split("-").reverse().join(".") : "—");

// ---------- ECharts ----------
const charts = {};
function chart(id) {
  const el = document.getElementById(id);
  if (!charts[id]) charts[id] = echarts.init(el, null, { renderer: "svg" });
  return charts[id];
}
window.addEventListener("resize", () => Object.values(charts).forEach((c) => c.resize()));
function baseAxis() {
  return {
    axisLine: { lineStyle: { color: css("--axis") } },
    axisTick: { show: false },
    axisLabel: { color: css("--ink-2"), fontSize: 11 },
    splitLine: { lineStyle: { color: css("--grid") } },
  };
}
function baseOpts() {
  return {
    animation: false,
    textStyle: { fontFamily: "system-ui, -apple-system, Segoe UI, sans-serif", color: css("--ink") },
    grid: { left: 8, right: 16, top: 36, bottom: 8, containLabel: true },
    legend: { top: 0, left: 0, textStyle: { color: css("--ink-2"), fontSize: 12 }, icon: "roundRect", itemWidth: 14, itemHeight: 3 },
    tooltip: {
      trigger: "axis", backgroundColor: css("--surface"), borderColor: css("--border"),
      textStyle: { color: css("--ink"), fontSize: 12 }, confine: true,
      axisPointer: { type: "line", lineStyle: { color: css("--axis") } },
    },
  };
}

// ---------- загрузка ----------
async function load(force = false) {
  $("#loading").hidden = false;
  $("#error").hidden = true;
  $("#refreshBtn").disabled = true;
  $$("section[data-panel]").forEach((s) => (s.hidden = true));
  try {
    const qs = new URLSearchParams();
    if (state.demo) qs.set("demo", "true");
    else if (state.accounts && state.accounts.length) qs.set("accounts", state.accounts.join(","));
    if (force) qs.set("force", "true");
    const r = await fetch("/api/report?" + qs);
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || r.statusText);
    state.data = body;
    try { state.settings = await (await fetch("/api/settings")).json(); } catch (e) { state.settings = null; }
    $("#updated").textContent = (body.demo ? "демо-данные · " : "обновлено ") + body.generated;
    $("#loading").hidden = true;
    renderAll();
  } catch (e) {
    $("#loading").hidden = true;
    $("#error").hidden = false;
    $("#error").textContent = "Ошибка: " + e.message;
  } finally {
    $("#refreshBtn").disabled = false;
  }
}

// ---------- период ----------
function periodRow() {
  return state.data.periods.find((p) => p.key === state.period) || state.data.periods[0];
}
function periodIndex() {
  const p = periodRow();
  const i = state.data.series.days.indexOf(p.start);
  return i < 0 ? 0 : i;
}

function renderPeriodBar() {
  const bar = $("#periodBar");
  bar.innerHTML = state.data.period_defs
    .map((p) => `<button data-p="${p.key}" class="${p.key === state.period ? "active" : ""}">${p.label}</button>`)
    .join("");
  bar.hidden = !["overview", "compare"].includes(state.tab);
}

// ---------- аккаунты ----------
function renderAccounts() {
  const accs = state.data.accounts;
  const sel = accs.filter((a) => a.selected);
  $("#accBtn").textContent = "Счета: " + (sel.length === accs.length ? "все" : sel.length === 1 ? sel[0].name : sel.length + " из " + accs.length) + " ▾";
  $("#accMenu").innerHTML =
    `<div class="menu-head">Счета Т-Инвестиций</div>` +
    accs.map((a) => `<label><input type="checkbox" value="${a.id}" ${a.selected ? "checked" : ""}>
      <span>${esc(a.name)} <span class="muted">· ${esc(a.type)} · с ${ruDate(a.opened)}</span></span></label>`).join("") +
    (state.data.demo ? "" : `<div class="menu-note">Bybit и другие площадки — на вкладке <a id="accToCapital">«Капитал»</a></div>`) +
    `<div class="row-actions"><button class="btn" id="accAll">Все</button><button class="btn primary" id="accApply">Применить</button></div>`;
}

// ---------- ОБЗОР ----------
function renderOverview() {
  const d = state.data, s = d.summary;
  const income = s.dividends - s.div_tax + s.coupons;
  const cr = creditAdjustment();
  const kpis = [
    cr
      ? ["Собственный капитал", rub(s.value - cr.amount), `портфель ${rubShort(s.value)} − кредит ${rubShort(cr.amount)} · ${s.positions} позиций`]
      : ["Стоимость портфеля", rub(s.value), `${s.positions} позиций, из них акций — ${s.shares_positions} (${nf0.format(s.shares)} шт.)`],
    [cr ? "Вложено своих денег" : "Вложено (чистые пополнения)", rub(s.invested - (cr ? cr.amount : 0)),
      cr ? `чистые пополнения ${rubShort(s.invested)} − кредит ${rubShort(cr.amount)}`
         : `пополнено ${rubShort(s.deposits)}, выведено ${rubShort(s.withdrawals)}; учтены выводы бумаг и дивиденды на карту`],
    ["Прибыль за всё время", `<span class="${cls(s.profit)}">${signed(s.profit)}</span>`, `${pct(s.invested - (cr ? cr.amount : 0) > 0 ? s.profit / (s.invested - (cr ? cr.amount : 0)) : null)} к вложенному`],
    ["Доходность, % годовых (XIRR)", `<span class="${cls(s.xirr)}">${pct(s.xirr)}</span>`, `TWR за всё время ${pct(s.twr)} · с ${ruDate(s.first_day)}`],
    ["Дивиденды и купоны получено", rub(income), `дивиденды ${rubShort(s.dividends)} − налог ${rubShort(s.div_tax)}, купоны ${rubShort(s.coupons)}`],
    ["Ожидаемые дивиденды, 12 мес", rub(s.future_div_net), `после НДФЛ 13 % · до налога ${rubShort(s.future_div_gross)}`],
  ];
  $("#kpis").innerHTML = kpis.map(([l, v, sub]) => `<div class="kpi"><div class="label">${l}</div><div class="value">${v}</div><div class="sub">${sub}</div></div>`).join("");
  renderCredit();

  // выбор бенчмарка для симуляции
  $("#simBench").innerHTML = BENCH_ORDER.filter((c) => d.benchmarks[c] && c !== "SP500_USD")
    .map((c) => `<option value="${c}" ${c === state.simBench ? "selected" : ""}>${esc(d.benchmarks[c].name)}</option>`).join("");

  const i0 = periodIndex();
  const days = d.series.days.slice(i0);
  const value = d.series.value.slice(i0);
  const inv0 = d.series.invested[i0];
  // «вложено» в рамках периода: стартовая стоимость + потоки периода
  const invested = [];
  let acc = d.series.value[i0];
  for (let i = i0; i < d.series.days.length; i++) {
    if (i > i0) acc += d.series.flows[i];
    invested.push(acc);
  }
  const b = d.benchmarks[state.simBench]?.series || [];
  const sim = [];
  let units = 0;
  for (let i = i0; i < d.series.days.length; i++) {
    const px = b[i];
    if (!px) { sim.push(null); continue; }
    if (i === i0) units = d.series.value[i0] / px;
    else if (d.series.flows[i]) units += d.series.flows[i] / px;
    sim.push(units * px);
  }
  const ink = css("--ink"), sc = benchColor(state.simBench);
  const o = baseOpts();
  o.tooltip.valueFormatter = (v) => rub(v);
  o.xAxis = { type: "time", ...baseAxis(), splitLine: { show: false } };
  o.yAxis = { type: "value", ...baseAxis(), axisLabel: { ...baseAxis().axisLabel, formatter: (v) => rubShort(v) }, scale: false };
  o.series = [
    { name: "Стоимость портфеля", type: "line", showSymbol: false, data: days.map((x, i) => [x, value[i]]), lineStyle: { width: 2, color: ink }, itemStyle: { color: ink } },
    { name: state.period === "all" ? "Вложено" : "Вложено (стоимость на старт + пополнения)", type: "line", step: "end", showSymbol: false, data: days.map((x, i) => [x, invested[i]]), lineStyle: { width: 1.5, color: css("--muted-series") }, itemStyle: { color: css("--muted-series") } },
    { name: "Если бы в " + (d.benchmarks[state.simBench]?.name || ""), type: "line", showSymbol: false, data: days.map((x, i) => [x, sim[i]]), lineStyle: { width: 2, type: "dashed", color: sc }, itemStyle: { color: sc } },
  ];
  chart("valueChart").setOption(o, true);
  void inv0;

  // структура
  const alloc = Object.entries(s.allocation).sort((a, b) => b[1] - a[1]);
  const total = alloc.reduce((a, [, v]) => a + v, 0);
  const ao = baseOpts();
  ao.legend.show = false;
  ao.grid = { left: 8, right: 70, top: 8, bottom: 8, containLabel: true };
  ao.tooltip = { ...ao.tooltip, trigger: "item", formatter: (p) => `${esc(p.name)}: ${rub(p.value)} (${pct(p.value / total, 1, false)})` };
  ao.xAxis = { type: "value", show: false };
  ao.yAxis = { type: "category", inverse: true, data: alloc.map((a) => a[0]), ...baseAxis(), splitLine: { show: false }, axisLabel: { color: css("--ink"), fontSize: 12 } };
  ao.series = [{ type: "bar", data: alloc.map((a) => a[1]), barWidth: 14, itemStyle: { color: slot(1), borderRadius: [0, 4, 4, 0] },
    label: { show: true, position: "right", color: css("--ink-2"), fontSize: 11, formatter: (p) => pct(p.value / total, 0, false) } }];
  chart("allocChart").setOption(ao, true);

  const top = d.positions.filter((p) => p.open && p.value > 0).slice(0, 10);
  const to = baseOpts();
  to.legend.show = false;
  to.grid = { left: 8, right: 90, top: 8, bottom: 8, containLabel: true };
  to.tooltip = { ...to.tooltip, trigger: "item", formatter: (p) => `${esc(top[p.dataIndex].name)}<br>${rub(p.value)} · ${pct(top[p.dataIndex].weight, 1, false)}` };
  to.xAxis = { type: "value", show: false };
  to.yAxis = { type: "category", inverse: true, data: top.map((p) => p.ticker), ...baseAxis(), splitLine: { show: false }, axisLabel: { color: css("--ink"), fontSize: 12 } };
  to.series = [{ type: "bar", data: top.map((p) => p.value), barWidth: 12, itemStyle: { color: slot(1), borderRadius: [0, 4, 4, 0] },
    label: { show: true, position: "right", color: css("--ink-2"), fontSize: 11, formatter: (p) => rubShort(p.value) } }];
  chart("topChart").setOption(to, true);

  // сверка
  const notes = [];
  if (d.warnings.length) notes.push(...d.warnings.map(esc));
  if (d.reconciliation.length) {
    notes.push("Количество по операциям расходится с брокером (корпоративные действия, конвертации, заблокированные активы). В текущих цифрах используется количество брокера: " +
      d.reconciliation.map((r) => `${esc(r.ticker)} (брокер ${num(r.broker_qty)}, по операциям ${num(r.ops_qty)})`).join(", "));
  }
  $("#notesCard").hidden = !notes.length;
  $("#notes").innerHTML = `<ul class="notes">${notes.map((n) => `<li>${n}</li>`).join("")}</ul>`;
}

// ---------- КРЕДИТНЫЕ ДЕНЬГИ ----------
function creditAccountId() {
  const c = state.settings?.credit || {};
  if (c.account_id) return c.account_id;
  const nz = state.data.accounts.find((a) => (a.name || "").trim().toLowerCase() === "нз");
  return nz ? nz.id : "";
}
// Вычет кредита действует, если он включён и счёт с кредитом выбран в фильтре.
function creditAdjustment() {
  const c = state.settings?.credit;
  if (state.data.demo || !c || !c.enabled || !(c.amount > 0)) return null;
  const acc = state.data.accounts.find((a) => a.id === creditAccountId());
  if (!acc || !acc.selected) return null;
  return { amount: c.amount, account: acc };
}

function renderCredit() {
  const card = $("#creditCard");
  if (state.data.demo || !state.settings) { card.hidden = true; return; }
  card.hidden = false;
  const c = state.settings.credit;
  const accId = creditAccountId();
  $("#creditOn").checked = !!c.enabled;
  if (document.activeElement !== $("#creditAmount")) $("#creditAmount").value = c.amount || "";
  $("#creditAccount").innerHTML = state.data.accounts
    .map((a) => `<option value="${a.id}" ${a.id === accId ? "selected" : ""}>${esc(a.name)}</option>`).join("");
  const st = state.data.account_stats?.[accId];
  const acc = state.data.accounts.find((a) => a.id === accId);
  if (!st) {
    $("#creditStats").innerHTML = `<span class="muted">Счёт «${esc(acc?.name || "?")}» не выбран в фильтре счетов — вычет не применяется.</span>`;
    return;
  }
  const amount = c.amount || 0;
  const items = [
    ["Стоимость счёта", rub(st.value)],
    ["Пополнено (нетто)", rub(st.net_in)],
    ["Заработано на счёте", `<span class="${cls(st.profit)}">${signed(st.profit)}</span>${st.net_in > 0 ? ` <span class="muted">(${pct(st.profit / st.net_in)})</span>` : ""}`],
  ];
  if (amount) items.push(["Останется после погашения", `<span class="${cls(st.value - amount)}">${rub(st.value - amount)}</span>`]);
  $("#creditStats").innerHTML = items.map(([l, v]) => `<div><div class="muted">${l}</div><b>${v}</b></div>`).join("");
}

async function saveCredit(patch) {
  const credit = {
    enabled: $("#creditOn").checked,
    amount: parseFloat(String($("#creditAmount").value).replace(",", ".")) || 0,
    account_id: $("#creditAccount").value,
    ...patch,
  };
  const r = await fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ credit }) });
  const body = await r.json();
  if (!r.ok) { $("#creditSaved").textContent = body.detail || "Ошибка"; return; }
  state.settings = body;
  state.capital = null;  // кредит влияет на «Капитал»
  $("#creditSaved").textContent = "сохранено";
  setTimeout(() => ($("#creditSaved").textContent = ""), 1500);
  renderAll();
}

// ---------- СРАВНЕНИЕ ----------
function renderCompare() {
  const d = state.data;
  const avail = BENCH_ORDER.filter((c) => d.benchmarks[c]);
  $("#benchChips").innerHTML = avail.map((c) => {
    const st = BENCH_STYLE[c] || {};
    const sw = st.dash ? `background: repeating-linear-gradient(90deg, ${benchColor(c)} 0 4px, transparent 4px 7px)` : `background:${benchColor(c)}`;
    return `<button data-b="${c}" class="${state.benches.has(c) ? "on" : ""}"><span class="sw" style="${sw}"></span>${esc(d.benchmarks[c].name)}</button>`;
  }).join("");

  const i0 = periodIndex();
  const days = d.series.days.slice(i0);
  const t0 = d.series.twr[i0];
  const o = baseOpts();
  o.tooltip.valueFormatter = (v) => pct(v / 100);
  o.tooltip.order = "valueDesc";
  o.xAxis = { type: "time", ...baseAxis(), splitLine: { show: false } };
  o.yAxis = { type: "value", ...baseAxis(), axisLabel: { ...baseAxis().axisLabel, formatter: (v) => v + " %" } };
  const ink = css("--ink");
  o.series = [{
    name: "Мой портфель", type: "line", showSymbol: false, z: 10,
    data: days.map((x, i) => [x, +(100 * (d.series.twr[i0 + i] / t0 - 1)).toFixed(2)]),
    lineStyle: { width: 2.5, color: ink }, itemStyle: { color: ink },
    endLabel: { show: true, formatter: (p) => pct(p.value[1] / 100), color: ink, fontSize: 11 },
  }];
  for (const c of avail) {
    if (!state.benches.has(c)) continue;
    const ser = d.benchmarks[c].series;
    const b0 = ser[i0];
    if (!b0) continue;
    const col = benchColor(c);
    o.series.push({
      name: d.benchmarks[c].name, type: "line", showSymbol: false,
      data: days.map((x, i) => [x, ser[i0 + i] == null ? null : +(100 * (ser[i0 + i] / b0 - 1)).toFixed(2)]),
      lineStyle: { width: 1.75, color: col, type: BENCH_STYLE[c]?.dash ? "dashed" : "solid" }, itemStyle: { color: col },
    });
  }
  o.series.push({ type: "line", data: [], markLine: { silent: true, symbol: "none", data: [{ yAxis: 0 }], lineStyle: { color: css("--axis"), type: "solid", width: 1 }, label: { show: false } } });
  o.grid.right = 70;
  chart("compareChart").setOption(o, true);

  // таблица периодов
  const sel = avail.filter((c) => state.benches.has(c));
  const ann = state.annualize;
  const val = (r, a) => (ann && a != null ? a : r);
  let h = `<thead><tr><th>Период</th><th>Портфель (TWR)</th><th>XIRR, % год.</th><th>Прибыль</th>` +
    sel.map((c) => `<th>${esc(d.benchmarks[c].name)}</th>`).join("") + `</tr></thead><tbody>`;
  for (const p of d.periods) {
    const mine = val(p.twr, p.twr_ann);
    h += `<tr class="${p.key === state.period ? "cell-sel" : ""}"><td>${p.label} <span class="muted">с ${ruDate(p.start)}</span></td>
      <td class="${cls(mine)}"><b>${pct(mine)}</b></td><td class="${cls(p.xirr)}">${pct(p.xirr)}</td><td class="${cls(p.profit)}">${signed(p.profit, rubShort)}</td>`;
    for (const c of sel) {
      const b = p.bench[c];
      if (!b) { h += "<td>—</td>"; continue; }
      const bv = val(b.ret, b.ann);
      const good = mine != null && bv != null ? (mine >= bv ? "cell-good" : "cell-bad") : "";
      h += `<td class="${good}" title="Разница: ${pct(mine - bv)}">${pct(bv)}</td>`;
    }
    h += "</tr>";
  }
  $("#periodTable").innerHTML = h + "</tbody>";

  // симуляция
  const p = periodRow();
  let sh = `<thead><tr><th>Куда шли деньги (${p.label.toLowerCase()})</th><th>Стоимость сейчас</th><th>Разница с портфелем</th></tr></thead><tbody>
    <tr><td><b>Мой портфель</b></td><td><b>${rub(p.value_end)}</b></td><td></td></tr>`;
  const rows = avail.filter((c) => c !== "SP500_USD" && p.bench[c]).map((c) => [c, p.bench[c].sim_value]).sort((a, b) => b[1] - a[1]);
  for (const [c, v] of rows) {
    const diff = p.value_end - v;
    sh += `<tr><td>${esc(d.benchmarks[c].name)}</td><td>${rub(v)}</td><td class="${cls(diff)}">${signed(diff)}</td></tr>`;
  }
  $("#simTable").innerHTML = sh + `</tbody><tfoot><tr><td class="l" colspan="3"><span class="muted">Старт: ${rub(p.value_start)} на ${ruDate(p.start)}, чистые пополнения за период: ${rub(p.net_flows)}. Каждое пополнение «покупает» индекс по цене того дня.</span></td></tr></tfoot>`;

  // календарные годы
  const yearEnds = {};
  d.series.days.forEach((x, i) => (yearEnds[x.slice(0, 4)] = i));
  const years = Object.keys(yearEnds).sort();
  const yc = ["IMOEX", "MCFTRR", "RGBITR", "SP500TR_RUB", "KEYRATE", "INFLATION"].filter((c) => d.benchmarks[c]);
  let yh = `<thead><tr><th>Год</th><th>Портфель (TWR)</th>` + yc.map((c) => `<th>${esc(d.benchmarks[c].name)}</th>`).join("") + `</tr></thead><tbody>`;
  let prev = 0;
  for (const y of years) {
    const i1 = yearEnds[y];
    const r = d.series.twr[i1] / d.series.twr[prev] - 1;
    yh += `<tr><td>${y}${prev === 0 ? ` <span class="muted">с ${ruDate(d.series.days[0])}</span>` : ""}${i1 === d.series.days.length - 1 ? ' <span class="muted">по сегодня</span>' : ""}</td><td class="${cls(r)}"><b>${pct(r)}</b></td>`;
    for (const c of yc) {
      const s = d.benchmarks[c].series;
      const br = s[prev] && s[i1] ? s[i1] / s[prev] - 1 : null;
      const good = br == null ? "" : r >= br ? "cell-good" : "cell-bad";
      yh += `<td class="${good}">${pct(br)}</td>`;
    }
    yh += "</tr>";
    prev = i1;
  }
  $("#yearRetTable").innerHTML = yh + "</tbody>";
}

// ---------- ПОЗИЦИИ ----------
const POS_COLS = [
  ["ticker", "Бумага", (p) => `<div class="pos-name">${logoBadge(p)}<div><b>${esc(p.ticker)}</b>${p.blocked ? '<span class="tag">блок</span>' : ""}<br><span class="name" title="${esc(p.name)}">${esc(p.name)}</span></div></div>`, "l"],
  ["qty", "Кол-во", (p) => num(p.qty, 4)],
  ["avg_price", "Ср. цена покупки", (p) => (p.avg_price ? num(p.avg_price) + (p.currency !== "rub" ? " " + p.currency.toUpperCase() : "") : "—")],
  ["price", "Цена", (p) => (p.price ? num(p.price) + (p.currency !== "rub" ? " " + p.currency.toUpperCase() : "") : "—")],
  ["price_change", "Изм. цены", (p) => `<span class="${cls(p.price_change)}">${pct(p.price_change)}</span>`],
  ["value", "Стоимость", (p) => rub(p.value)],
  ["weight", "Доля", (p) => pct(p.weight, 1, false)],
  ["unrealized", "Бумажная приб.", (p) => `<span class="${cls(p.unrealized)}">${p.open ? signed(p.unrealized) : "—"}</span>`],
  ["realized", "Зафикс. приб.", (p) => `<span class="${cls(p.realized)}">${signed(p.realized)}</span>`],
  ["income", "Дивиденды + купоны", (p) => rub(p.dividends - p.div_tax + p.coupons)],
  ["total_pnl", "Прибыль за всё время", (p) => `<b class="${cls(p.total_pnl)}">${signed(p.total_pnl)}</b>`],
  ["ret", "Доходность", (p) => `<span class="${cls(p.ret)}" title="${p.ret_kind}">${pct(p.ret)}</span>${p.ret_kind === "XIRR" ? '<span class="tag">год.</span>' : ""}`],
  ["fwd_yield", "Див. дох. 12 мес", (p) => pct(p.fwd_yield, 1, false)],
  ["yield_on_cost", "На цену покупки", (p) => pct(p.yield_on_cost, 1, false)],
  ["dps_cagr", "Рост див. (CAGR)", (p) => (p.dps_cagr == null ? "—" : `<span class="${cls(p.dps_cagr)}">${pct(p.dps_cagr)}</span> <span class="muted">${p.dps_cagr_years} л.</span>`)],
  ["first", "Первая покупка", (p) => ruDate(p.first)],
];

// Значок бумаги: первая буква тикера на фирменном цвете компании (цвета — из ответа T-Invest API).
// Картинки-логотипы не используем: это чужие товарные знаки, а приложение планируется платным.
const hexColor = (c) => (/^#[0-9a-f]{3,8}$/i.test(c || "") ? c : null);
function logoBadge(p) {
  const bg = hexColor(p.logo_bg), fg = hexColor(p.logo_fg);
  const style = bg ? ` style="background:${bg};color:${fg || "#fff"}"` : "";
  return `<span class="logo"${style}>${esc((p.ticker || "?")[0])}</span>`;
}
// Заблокированные бумаги и бумаги без цены (например, делистинг) — их можно скрыть
const isDead = (p) => p.open && (p.blocked || !p.price);
// Мелкие позиции: доля в портфеле меньше порога (в процентах)
const isSmall = (p) => p.open && p.weight * 100 < state.smallPct;

function enrichPositions() {
  const today = state.data.series.days.at(-1);
  for (const p of state.data.positions) {
    p.income = p.dividends - p.div_tax + p.coupons;
    const heldDays = p.first ? (new Date(today) - new Date(p.first)) / 864e5 : 0;
    if (heldDays >= 365 && p.xirr != null) { p.ret = p.xirr; p.ret_kind = "XIRR"; }
    else { p.ret = p.bought ? p.total_pnl / p.bought : null; p.ret_kind = "Прибыль ÷ сумма покупок (держим меньше года)"; }
  }
}

function renderPositions() {
  const rows = state.data.positions.filter((p) => (state.showClosed || p.open) && !(state.hideDead && isDead(p)) && !(state.hideSmall && isSmall(p)));
  const { key, dir } = state.sort;
  rows.sort((a, b) => {
    const x = a[key], y = b[key];
    if (typeof x === "string" || typeof y === "string") return dir * String(x ?? "").localeCompare(String(y ?? ""));
    return dir * ((x ?? -Infinity) - (y ?? -Infinity));
  });
  let h = "<thead><tr>" + POS_COLS.map(([k, t, , c]) => `<th data-k="${k}" class="${c || ""} ${k === key ? "sorted" + (dir > 0 ? " asc" : "") : ""}">${t}</th>`).join("") + "</tr></thead><tbody>";
  for (const p of rows) {
    h += `<tr class="clickable ${p.open ? "" : "closed"}" data-uid="${esc(p.uid)}">` + POS_COLS.map(([, , f, c]) => `<td class="${c || ""}">${f(p)}</td>`).join("") + "</tr>";
  }
  const sum = (k) => rows.reduce((a, p) => a + (p[k] || 0), 0);
  h += `</tbody><tfoot><tr><td>Итого</td><td></td><td></td><td></td><td></td><td>${rub(sum("value"))}</td><td></td>
    <td class="${cls(sum("unrealized"))}">${signed(sum("unrealized"))}</td><td class="${cls(sum("realized"))}">${signed(sum("realized"))}</td>
    <td>${rub(sum("income"))}</td><td class="${cls(sum("total_pnl"))}">${signed(sum("total_pnl"))}</td><td colspan="5"></td></tr></tfoot>`;
  $("#posTable").innerHTML = h;
  if (state.detail) renderDetail(state.detail);
}

function renderDetail(uid) {
  const p = state.data.positions.find((x) => x.uid === uid);
  const box = $("#posDetail");
  if (!p) { box.hidden = true; return; }
  state.detail = uid;
  box.hidden = false;
  const mine = {};
  for (const e of state.data.dividend_events) if (e.ticker === p.ticker && (e.type === "dividend" || e.type === "coupon")) mine[e.date.slice(0, 4)] = (mine[e.date.slice(0, 4)] || 0) + e.amount;
  const hist = p.dps_history || {};
  const brief = p.dohod_brief ? Object.entries(p.dohod_brief).map(([k, v]) => `${esc(k)}: <b>${esc(v)}</b>`).join(" · ") : "";
  box.innerHTML = `<div class="card-head"><h2>${esc(p.ticker)} — ${esc(p.name)}</h2><button class="btn" id="closeDetail">Закрыть</button></div>
    <p class="hint">Куплено на ${rub(p.bought)}, продано на ${rub(p.sold)}, комиссии ${rub(p.fees)}, налог с дивидендов ${rub(p.div_tax)}.
    ${p.fwd_dps ? `Прогноз дивиденда на 12 мес: <b>${num(p.fwd_dps)} ₽</b> на акцию.` : ""} ${brief ? "dohod.ru — " + brief : ""}</p>
    <div class="grid2"><div><h2>Дивиденд на акцию по годам (dohod.ru)</h2><div class="chart short" id="dpsChart"></div></div>
    <div><h2>Мои выплаты по годам</h2><div class="chart short" id="myDivChart"></div></div></div>`;
  $("#closeDetail").onclick = () => { state.detail = null; box.hidden = true; };
  const years = [];
  for (let y = new Date().getFullYear() - 15; y <= new Date().getFullYear(); y++) if (Object.keys(hist).some((k) => +k <= y)) years.push(String(y));
  for (const y of years) hist[y] = hist[y] || 0;
  for (const [id, xs, ys, fmt, color] of [
    ["dpsChart", years, years.map((y) => hist[y]), (v) => num(v) + " ₽", slot(1)],
    ["myDivChart", Object.keys(mine).sort(), Object.keys(mine).sort().map((y) => mine[y]), rub, slot(3)],
  ]) {
    if (charts[id]) { charts[id].dispose(); delete charts[id]; }
    const o = baseOpts();
    o.legend.show = false;
    o.grid.top = 16;
    o.tooltip.valueFormatter = fmt;
    o.xAxis = { type: "category", data: xs, ...baseAxis(), splitLine: { show: false } };
    o.yAxis = { type: "value", ...baseAxis(), axisLabel: { ...baseAxis().axisLabel, formatter: (v) => nf0.format(v) } };
    o.series = [{ type: "bar", data: ys, barMaxWidth: 28, itemStyle: { color, borderRadius: [4, 4, 0, 0] } }];
    chart(id).setOption(o, true);
  }
  box.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

// ---------- ДИВИДЕНДЫ ----------
function renderDividends() {
  const d = state.data, ys = d.by_year;
  const net = ys.map((y) => y.dividends - y.div_tax);
  const s = d.summary;
  const last2 = ys.slice(-2);
  const fullYears = ys.filter((y) => y.year < String(new Date().getFullYear()));
  let growth = null;
  if (fullYears.length >= 2) {
    const a = fullYears.at(-2), b = fullYears.at(-1);
    const na = a.dividends - a.div_tax, nb = b.dividends - b.div_tax;
    growth = na ? nb / na - 1 : null;
  }
  void last2;
  $("#divKpis").innerHTML = [
    ["Дивиденды за всё время", rub(s.dividends - s.div_tax), `до налога ${rubShort(s.dividends)}, налог ${rubShort(s.div_tax)}`],
    ["Купоны за всё время", rub(s.coupons), ""],
    ["Дивиденды в этом году", rub(net.at(-1)), ys.length ? `${ys.at(-1).year} год, после налога` : ""],
    ["Рост дивидендного дохода", `<span class="${cls(growth)}">${pct(growth)}</span>`, fullYears.length >= 2 ? `${fullYears.at(-1).year} к ${fullYears.at(-2).year}` : ""],
    ["Ожидается за 12 мес", rub(s.future_div_net), `до налога ${rubShort(s.future_div_gross)}`],
  ].map(([l, v, sub]) => `<div class="kpi"><div class="label">${l}</div><div class="value">${v}</div><div class="sub">${sub}</div></div>`).join("");

  const o = baseOpts();
  o.tooltip.valueFormatter = rub;
  o.xAxis = { type: "category", data: ys.map((y) => y.year), ...baseAxis(), splitLine: { show: false } };
  o.yAxis = { type: "value", ...baseAxis(), axisLabel: { ...baseAxis().axisLabel, formatter: rubShort } };
  o.series = [
    { name: "Дивиденды после налога", type: "bar", stack: "a", data: net, itemStyle: { color: slot(1), borderColor: css("--surface"), borderWidth: 1 }, barMaxWidth: 40 },
    { name: "Купоны", type: "bar", stack: "a", data: ys.map((y) => y.coupons - y.coupon_tax), itemStyle: { color: slot(3), borderColor: css("--surface"), borderWidth: 1 } },
    { name: "Налог с дивидендов", type: "bar", stack: "a", data: ys.map((y) => y.div_tax), itemStyle: { color: css("--muted-series"), borderColor: css("--surface"), borderWidth: 1, borderRadius: [4, 4, 0, 0] } },
  ];
  chart("divChart").setOption(o, true);

  let h = `<thead><tr><th>Год</th><th>Дивиденды до налога</th><th>Налог</th><th>Дивиденды после налога</th><th>Рост к прошлому году</th><th>Купоны</th><th>Доходность на ср. стоимость</th></tr></thead><tbody>`;
  ys.forEach((y, i) => {
    const n = y.dividends - y.div_tax;
    const pn = i ? ys[i - 1].dividends - ys[i - 1].div_tax : null;
    const g = pn ? n / pn - 1 : null;
    const ve = y.value_end, vs = i ? ys[i - 1].value_end : null;
    const avgV = ve && vs ? (ve + vs) / 2 : ve;
    h += `<tr><td>${y.year}</td><td>${rub(y.dividends)}</td><td>${rub(y.div_tax)}</td><td><b>${rub(n)}</b></td><td class="${cls(g)}">${pct(g)}</td><td>${rub(y.coupons)}</td><td>${avgV ? pct((n + y.coupons) / avgV, 1, false) : "—"}</td></tr>`;
  });
  $("#divYearTable").innerHTML = h + "</tbody>";

  // прогноз
  const f = d.future_dividends.items;
  const months = {};
  for (const it of f) { const m = (it.record_date || "").slice(0, 7); months[m] = (months[m] || 0) + it.net; }
  const mk = Object.keys(months).sort();
  const fo = baseOpts();
  fo.legend.show = false;
  fo.grid.top = 16;
  fo.tooltip.valueFormatter = rub;
  fo.xAxis = { type: "category", data: mk.map((m) => m.split("-").reverse().join(".")), ...baseAxis(), splitLine: { show: false } };
  fo.yAxis = { type: "value", ...baseAxis(), axisLabel: { ...baseAxis().axisLabel, formatter: rubShort } };
  fo.series = [{ name: "После налога", type: "bar", data: mk.map((m) => months[m]), barMaxWidth: 32, itemStyle: { color: slot(1), borderRadius: [4, 4, 0, 0] } }];
  chart("futureChart").setOption(fo, true);
  let fh = `<thead><tr><th>Закрытие реестра</th><th class="l">Бумага</th><th>Дивиденд на акцию</th><th>Акций сейчас</th><th>До налога</th><th>После налога</th></tr></thead><tbody>`;
  for (const it of f) fh += `<tr><td>${ruDate(it.record_date)}</td><td class="l"><b>${esc(it.ticker)}</b> <span class="name">${esc(it.name)}</span></td><td>${num(it.dps)} ₽</td><td>${num(it.qty, 4)}</td><td>${rub(it.gross)}</td><td>${rub(it.net)}</td></tr>`;
  fh += `</tbody><tfoot><tr><td colspan="4">Итого</td><td>${rub(d.future_dividends.total_gross)}</td><td>${rub(d.future_dividends.total_net)}</td></tr></tfoot>`;
  $("#futureTable").innerHTML = f.length ? fh : "<tbody><tr><td>dohod.ru не дал прогнозов по вашим акциям</td></tr></tbody>";

  // по бумагам
  const t = d.div_by_ticker_year;
  const yrs = ys.map((y) => y.year);
  const tickers = Object.keys(t).sort((a, b) => Object.values(t[b]).reduce((x, y) => x + y, 0) - Object.values(t[a]).reduce((x, y) => x + y, 0));
  let th = `<thead><tr><th>Бумага</th>${yrs.map((y) => `<th>${y}</th>`).join("")}<th>Всего</th></tr></thead><tbody>`;
  for (const k of tickers) {
    const tot = Object.values(t[k]).reduce((x, y) => x + y, 0);
    th += `<tr><td><b>${esc(k)}</b></td>${yrs.map((y) => `<td>${t[k][y] ? rub(t[k][y]) : '<span class="muted">—</span>'}</td>`).join("")}<td><b>${rub(tot)}</b></td></tr>`;
  }
  $("#divTickerTable").innerHTML = th + `</tbody><tfoot><tr><td colspan="${yrs.length + 2}"><span class="muted">Суммы до налога, включая купоны облигаций.</span></td></tr></tfoot>`;
}

// ---------- ПОПОЛНЕНИЯ ----------
function renderFlows() {
  const ys = state.data.by_year;
  const o = baseOpts();
  o.tooltip.valueFormatter = rub;
  o.xAxis = { type: "category", data: ys.map((y) => y.year), ...baseAxis(), splitLine: { show: false } };
  o.yAxis = { type: "value", ...baseAxis(), axisLabel: { ...baseAxis().axisLabel, formatter: rubShort } };
  o.series = [
    { name: "Чистые пополнения (пополнения − выводы)", type: "bar", data: ys.map((y) => y.net_invested), barMaxWidth: 40,
      itemStyle: { color: slot(1), borderRadius: 4 } },
    { name: "Стоимость на конец года", type: "line", data: ys.map((y) => y.value_end), lineStyle: { width: 2, color: css("--ink") }, itemStyle: { color: css("--ink") }, symbolSize: 8 },
  ];
  chart("flowsChart").setOption(o, true);
  let cum = 0;
  let h = `<thead><tr><th>Год</th><th>Пополнения</th><th>Выводы</th><th>Чистые пополнения</th><th>Вложено нарастающим итогом</th><th>Стоимость на конец года</th><th>Комиссии</th></tr></thead><tbody>`;
  for (const y of ys) {
    cum += y.net_invested;
    h += `<tr><td>${y.year}</td><td>${rub(y.deposits)}</td><td>${rub(y.withdrawals)}</td><td class="${cls(y.net_invested)}"><b>${signed(y.net_invested)}</b></td><td>${rub(cum)}</td><td>${rub(y.value_end)}</td><td>${rub(y.fees)}</td></tr>`;
  }
  $("#flowsTable").innerHTML = h + "</tbody>";
}

// ---------- КАПИТАЛ ----------
// Цвет следует за источником, а не за его местом в списке.
const CAP_SLOT = { tinvest: 1, bybit: 2, manual: 3, bcs: 4, steam: 5 };
const CURRENCIES = ["RUB", "USD", "USDT", "EUR", "CNY"];

async function loadCapital(force = false) {
  $("#capLoading").hidden = false;
  try {
    const r = await fetch("/api/capital" + (force ? "?force=true" : ""));
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || r.statusText);
    state.capital = body;
    state.manualDraft = null;
  } catch (e) {
    state.capital = { error: e.message };
  } finally {
    $("#capLoading").hidden = true;
  }
  if (state.tab === "capital") renderCapital();
}

function renderCapital() {
  const c = state.capital;
  if (!c) { loadCapital(state.capitalForce); state.capitalForce = false; return; }
  if (c.error) { $("#capKpis").innerHTML = `<div class="error">Ошибка: ${esc(c.error)}</div>`; return; }
  const src = Object.fromEntries(c.sources.map((x) => [x.key, x]));
  const share = (v) => (c.total && v != null ? ` · ${pct(v / c.total, 0, false)} капитала` : "");
  const kpis = [
    ["Капитал всего", rub(c.total), "все площадки вместе, по текущим ценам"],
    ["Т-Инвестиции", rub(src.tinvest.rub), "все счета" + share(src.tinvest.rub)],
    ["БКС", src.bcs.rub == null ? "—" : rub(src.bcs.rub),
      src.bcs.configured ? (c.bcs?.accounts
        ? `${c.bcs.accounts} ${c.bcs.accounts === 1 ? "счёт" : c.bcs.accounts < 5 ? "счёта" : "счетов"} вместе` + (c.bcs.debt_rub ? `, с учётом долга ${rubShort(c.bcs.debt_rub)}` : "")
        : "последний снимок") + share(src.bcs.rub) : "не подключён — нужен токен API"],
    ["Bybit", src.bybit.rub == null ? "—" : rub(src.bybit.rub),
      src.bybit.configured ? (src.bybit.usd != null ? `$${nf0.format(src.bybit.usd)} по курсу ЦБ ${num(c.fx.USD)} ₽` : "последний снимок") + share(src.bybit.rub)
        + (c.bybit?.history ? ` · результат <span class="${cls(c.bybit.history.profit_rub)}">${signed(c.bybit.history.profit_rub, rubShort)}</span>` : "")
        : "не подключён — нужен ключ API"],
    ["Steam", src.steam.rub == null ? "—" : rub(src.steam.rub),
      c.steam?.rows.length ? `${c.steam.rows.reduce((a, r) => a + r.qty, 0)} предм. · продать сейчас ≈ ${rubShort(c.steam.net_rub)}` + share(src.steam.rub)
        : src.steam.configured ? "инвентарь пока не прочитан" : "не подключён — нужна ссылка на профиль"],
    ["Вручную", rub(src.manual.rub), `${c.manual.length} ${c.manual.length === 1 ? "позиция" : "позиций"}` + share(src.manual.rub)],
  ];
  if (c.credit) kpis.push(["Кредит", `<span class="neg">−${rub(c.credit)}</span>`, "деньги с кредиток, вычитаются (настройка на «Обзоре»)"]);
  kpis.push(["Собственный капитал", rub(c.own), c.credit ? "капитал минус кредит" : "кредит не вычитается — включите его на «Обзоре»", "own"]);
  $("#capKpis").innerHTML = kpis.map(([l, v, sub, k]) => `<div class="kpi ${k || ""}"><div class="label">${l}</div><div class="value">${v}</div><div class="sub">${sub}</div></div>`).join("");

  // график: источники стопкой, кредит — вниз от нуля, собственный капитал — линия
  const h = c.history;
  const o = baseOpts();
  o.tooltip.valueFormatter = (v) => (v == null ? "—" : rub(v));
  o.xAxis = { type: "category", data: h.days, ...baseAxis(), splitLine: { show: false }, axisLabel: { ...baseAxis().axisLabel, formatter: (d) => d.slice(0, 7) } };
  o.yAxis = { type: "value", ...baseAxis(), axisLabel: { ...baseAxis().axisLabel, formatter: rubShort } };
  // У источников со снимками история только начинается: пока точек мало, рисуем их точками,
  // иначе ряд из одной точки на графике не виден.
  const few = (data) => data.filter((x) => x != null).length <= 7;
  const dots = (data, color) => few(data)
    ? { symbol: "circle", symbolSize: 9, showSymbol: true, showAllSymbol: true, itemStyle: { color, borderColor: css("--surface"), borderWidth: 2 } }
    : { symbol: "none", itemStyle: { color } };
  const SRC = [["tinvest", "Т-Инвестиции"], ["bcs", "БКС"], ["bybit", "Bybit"], ["steam", "Steam"], ["manual", "Вручную"]];
  const area = (key, name, data) => ({
    name, type: "line", stack: "cap", data, connectNulls: false,
    lineStyle: { width: 0 }, areaStyle: { color: slot(CAP_SLOT[key]), opacity: 0.85 }, ...dots(data, slot(CAP_SLOT[key])),
  });
  // итог считается по видимым источникам: скрыли Т-Инвестиции в легенде — линия и масштаб пересчитаются
  const ownData = (sel) => h.days.map((d, i) => d < h.first_snapshot ? null :
    SRC.reduce((s, [k, n]) => s + (sel[n] === false ? 0 : h[k][i] || 0), 0) - (sel["Кредит"] === false ? 0 : h.credit[i] || 0));
  const own = ownData({});
  o.series = SRC.map(([k, n]) => area(k, n, h[k]));
  if (h.credit.some((x) => x)) {
    o.series.push({ name: "Кредит", type: "line", data: h.credit.map((x) => (x ? -x : null)),
      lineStyle: { width: 0 }, areaStyle: { color: css("--ink-2"), opacity: 0.35 }, ...dots(h.credit, css("--ink-2")) });
  }
  o.series.push({ name: "Собственный капитал", type: "line", data: own, symbolSize: 9,
    lineStyle: { width: 2, color: css("--ink") }, ...dots(own, css("--ink")) });
  o.grid.top = 60;  // легенда из 5–6 пунктов на узком экране переносится на вторую строку
  const cap = chart("capChart");
  cap.setOption(o, true);
  cap.off("legendselectchanged");
  cap.on("legendselectchanged", (e) => {
    // без Т-Инвестиций приближаем период, где есть снимки остальных площадок
    const from = e.selected["Т-Инвестиции"] === false ? Math.max(0, h.days.indexOf(h.first_snapshot) - 14) : 0;
    cap.setOption({ xAxis: { min: from }, series: [{ name: "Собственный капитал", data: ownData(e.selected) }] });
  });
  $("#capSince").textContent = ruDate(h.first_snapshot);

  // БКС
  if (!src.bcs.configured) {
    $("#bcsBox").innerHTML = `<p class="hint">БКС не подключён. В веб-версии <b>lk.bcs.ru</b>: Профиль → «Счета и тарифы» → брокерский счёт → «Токены API» →
      «Выпустить токен» → <b>«Только для чтения»</b>. Токен показывается один раз. Добавьте в <code>.env</code> строку <code>BCS_REFRESH_TOKEN=…</code>
      (для нескольких счетов — через запятую) и перезапустите приложение.</p>`;
  } else if (!c.bcs?.accounts) {
    $("#bcsBox").innerHTML = `<p class="hint">Не удалось получить портфель — подробности внизу страницы.</p>`;
  } else {
    const rows = c.bcs.rows;
    $("#bcsBox").innerHTML = rows.length ? `<div class="table-wrap"><table><thead><tr><th>Бумага</th><th>Тип</th><th>Количество</th><th>Цена</th><th>Стоимость</th><th>Вложено</th><th>Прибыль</th></tr></thead><tbody>` +
      rows.map((r) => `<tr><td><b>${esc(r.ticker || "")}</b> <span class="muted">${esc(r.name && r.name !== r.ticker ? r.name : "")}</span></td><td>${esc(r.type || "")}</td>
        <td>${num(r.qty, 4)}</td><td>${r.price == null ? "—" : num(r.price, 4) + " " + esc(r.currency || "")}</td><td>${rub(r.value_rub)}</td>
        <td>${r.cost_rub ? rub(r.cost_rub) : "—"}</td><td class="${cls(r.pnl_rub)}">${r.cost_rub ? signed(r.pnl_rub) : "—"}</td></tr>`).join("") +
      `</tbody></table></div><p class="hint">${c.bcs.accounts > 1 ? `${c.bcs.accounts} счетов сложены в один портфель. ` : ""}Стоимость и цена покупки — данные брокера.
      ${c.bcs.debt_rub ? "Отрицательный остаток рублей — это заём у брокера; он уменьшает итог." : ""}</p>` : `<p class="hint">Позиций нет.</p>`;
  }

  // Bybit
  if (!src.bybit.configured) {
    $("#bybitBox").innerHTML = `<p class="hint">Bybit не подключён. Создайте ключ: Профиль → API → «Создать новый ключ» → «Системный», права <b>только чтение</b>
      (кошелёк, Earn). Добавьте в <code>.env</code> строки <code>BYBIT_API_KEY=…</code> и <code>BYBIT_API_SECRET=…</code> и перезапустите приложение.</p>`;
  } else if (!c.bybit) {
    $("#bybitBox").innerHTML = `<p class="hint">Не удалось получить балансы — подробности ниже.</p>`;
  } else {
    const rows = c.bybit.rows;
    $("#bybitBox").innerHTML = rows.length ? `<div class="table-wrap"><table><thead><tr><th>Монета</th><th>Кошелёк</th><th>Количество</th><th>$</th><th>₽</th></tr></thead><tbody>` +
      rows.map((r) => `<tr><td><b>${esc(r.coin)}</b></td><td>${esc(r.wallet_name)}</td><td>${num(r.qty, 6)}</td><td>${nf2.format(r.usd)}</td><td>${rub(r.usd * c.fx.USD)}</td></tr>`).join("") +
      `</tbody></table></div><p class="hint">${c.bybit.dust?.count ? `Ещё ${c.bybit.dust.count} монет дешевле цента скрыто. ` : ""}Цены — спот Bybit к USDT, USDT считается за доллар по курсу ЦБ.</p>` : `<p class="hint">Балансов нет.</p>`;
  }

  renderBybitFlows(c);
  renderManual();
  renderMoneyMarket(c);
  renderSteam(c);
  const w = $("#capWarn");
  w.hidden = !c.warnings.length;
  w.innerHTML = c.warnings.map(esc).join("<br>");
}

const STEAM_GAMES = ["CS2", "Dota 2", "Rust", "TF2"];

function renderSteam(c) {
  const st = c.steam;
  const src = c.sources.find((x) => x.key === "steam");
  if (!st && !src.configured) {
    $("#steamBox").innerHTML = `<p class="hint">Steam не подключён. Добавьте в <code>.env</code> строку <code>STEAM_PROFILE=</code> со ссылкой на профиль
      и откройте инвентарь: Профиль → Настройки приватности → «Инвентарь: открытый».</p>`;
  } else if (st) {
    const M = st.markets;
    const stats = [
      ["По рынку", rub(st.total_rub), "медиана цен трёх площадок"],
      ["Если продать сейчас", rub(st.net_rub), "лучшая площадка минус комиссия"],
      ...st.games.filter((g) => g.items).map((g) => [g.game, rub(g.value), `${g.items} предм.` + (g.fetched ? ` · ${g.file ? "файл" : "инвентарь"} ${new Date(g.fetched * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })}` : " · только вручную")]),
    ];
    const cell = (r, k) => (r.prices[k] == null ? `<span class="muted">—</span>` : (r.net_market === k ? `<b>${rub(r.prices[k])}</b>` : rub(r.prices[k])));
    const flags = (r) => [
      r.lock ? `<span class="tag" title="Трейд-бан: продать можно после этой даты">🔒 до ${ruDate(r.lock)}</span>` : "",
      r.manual ? `<span class="tag">вручную${r.manual < r.qty ? ` +${r.manual}` : ""}</span>` : "",
      r.price == null ? `<span class="tag">нет цены</span>` : r.illiquid ? `<span class="tag" title="Лотов на площадках меньше, чем у вас предметов">мало лотов</span>` : "",
    ].join(" ");
    const rows = state.steamAll ? st.rows : st.rows.slice(0, 25);
    $("#steamBox").innerHTML =
      `<div class="credit-stats">${stats.map(([l, v, sub]) => `<div><div class="muted">${l}</div><b>${v}</b><div class="muted">${sub}</div></div>`).join("")}</div>` +
      (st.rows.length ? `<div class="table-wrap"><table><thead><tr><th>Предмет</th><th>Игра</th><th>Кол-во</th>` +
        Object.values(M).map((m) => `<th>${m.name}</th>`).join("") + `<th>Цена</th><th>Стоимость</th><th>Продать сейчас</th></tr></thead><tbody>` +
        rows.map((r) => `<tr><td class="left">${esc(r.name)} ${flags(r)}</td><td>${esc(r.game)}</td><td>${r.qty}</td>` +
          Object.keys(M).map((k) => `<td>${cell(r, k)}</td>`).join("") +
          `<td>${r.price == null ? "—" : rub(r.price)}</td><td>${rub(r.value)}</td><td>${r.net ? rub(r.net) : "—"}</td></tr>`).join("") +
        `</tbody></table></div>` + (st.rows.length > 25 ? `<button class="btn" id="steamAll">${state.steamAll ? "Свернуть" : `Показать все ${st.rows.length}`}</button>` : "")
        : `<p class="hint">Продаваемых предметов не найдено.</p>`) +
      `<p class="hint">Цена Steam завышена (комиссия ~15 %, деньги не выводятся), поэтому предмет оценивается по минимальной цене продажи на
      ${Object.values(M).map((m) => m.name).join(", ")}: «Цена» — медиана площадок. «Продать сейчас» — лучшая из них после комиссии продавца
      (${Object.values(M).map((m) => `${m.name} ${pct(m.fee, 0, false)}`).join(", ")}), жирным — какая. Учитываются только продаваемые предметы
      CS2, Dota 2, Rust и TF2. Инвентарь Steam перечитывается раз в 6 часов: Steam блокирует частые запросы.</p>`;
    $("#steamAll")?.addEventListener("click", () => { state.steamAll = !state.steamAll; renderSteam(state.capital); });
  } else {
    $("#steamBox").innerHTML = `<p class="hint">Инвентарь пока не прочитан — причина внизу страницы.</p>`;
  }
  renderSteamManual();
}

function renderSteamManual() {
  const items = state.steamDraft || (state.steamDraft = (state.settings?.steam_items || []).map((x) => ({ ...x })));
  $("#steamManualList").innerHTML = items.length ? items.map((it, i) =>
    `<div class="steam-item"><span>${esc(it.name)}</span><span class="muted">${esc(it.game)}</span><span>× ${it.qty}</span>
      <button class="btn" data-sdel="${i}" title="Удалить">×</button></div>`).join("") : "";
}

async function saveSteamItems() {
  const r = await fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ steam_items: state.steamDraft }) });
  const body = await r.json();
  if (!r.ok) { $("#steamSaved").textContent = body.detail || "Ошибка"; return; }
  state.settings = body;
  state.steamDraft = null;
  $("#steamSaved").textContent = "сохранено";
  setTimeout(() => ($("#steamSaved").textContent = ""), 1500);
  loadCapital();
}

let steamSearchTimer;
function steamSuggest() {
  clearTimeout(steamSearchTimer);
  const q = $("#steamName").value.trim();
  if (q.length < 3) return;
  steamSearchTimer = setTimeout(async () => {
    const r = await fetch(`/api/steam/search?game=${encodeURIComponent($("#steamGame").value)}&q=${encodeURIComponent(q)}`);
    if (!r.ok) return;
    $("#steamNames").innerHTML = (await r.json()).map((x) => `<option value="${esc(x.name)}">${rub(x.price)}</option>`).join("");
  }, 250);
}

function renderMoneyMarket(c) {
  const mm = c.money_market;
  $("#mmCard").hidden = !mm || !mm.rows.length;
  if (!mm || !mm.rows.length) return;
  const accs = mm.accounts.map((a) => a.account);
  if (!accs.includes(state.mmAccount)) state.mmAccount = "";
  $("#mmChips").innerHTML = [["", "Все счета"], ...accs.map((a) => [a, a])]
    .map(([k, label]) => `<button data-mm="${esc(k)}" class="${k === state.mmAccount ? "on" : ""}">${esc(label)}</button>`).join("");
  const rows = mm.rows.filter((r) => !state.mmAccount || r.account === state.mmAccount);
  const value = rows.reduce((s, r) => s + r.value, 0);
  const income = rows.reduce((s, r) => s + (r.income || 0), 0);
  const tax = Math.max(0, income) * mm.tax_rate;
  const stats = [
    ["В фондах сейчас", rub(value), `${rows.length} ${rows.length === 1 ? "позиция" : "позиции"}`],
    ["Доход за 12 месяцев", `<span class="pos">+${rub(income)}</span>`, value ? `≈ ${pct(income / value, 1, false)} годовых` : ""],
    ["В месяц", `+${rub(income / 12)}`, `в день ≈ ${rub(income / 365)}`],
    ["После НДФЛ 13 %", `+${rub(income - tax)}`, "налог — при продаже, если нет льгот"],
    ["Через год будет", rub(value + income), "если ставка не изменится"],
  ];
  $("#mmBox").innerHTML =
    `<div class="credit-stats">${stats.map(([l, v, sub]) => `<div><div class="muted">${l}</div><b>${v}</b><div class="muted">${sub}</div></div>`).join("")}</div>
    <div class="table-wrap"><table><thead><tr><th>Счёт</th><th>Фонд</th><th>Количество</th><th>Стоимость</th><th>Доходность</th><th>Доход за год</th><th>В месяц</th></tr></thead><tbody>` +
    rows.map((r) => `<tr><td>${esc(r.account)}</td><td><b>${esc(r.ticker)}</b> <span class="muted">${esc(r.name || "")}</span></td><td>${num(r.qty, 2)}</td>
      <td>${rub(r.value)}</td><td>${r.yield == null ? "—" : pct(r.yield, 1, false)}</td>
      <td class="pos">${r.income == null ? "—" : "+" + rub(r.income)}</td><td>${r.income == null ? "—" : "+" + rub(r.income / 12)}</td></tr>`).join("") +
    `</tbody></table></div>
    <p class="hint">Фонды денежного рынка растут почти ровно вслед за ставкой однодневных денег (RUSFAR ≈ ключевая ставка), поэтому прогноз —
    рост цены фонда за последние 30 дней, пересчитанный на год. Если ЦБ снизит ставку, доход будет меньше. Отрицательные остатки на счетах
    (долг брокеру) в прогноз не входят.</p>`;
}

const FUND_FIELDS = ["name", "ticker", "qty", "cost", "cash", "since"];

function renderManual() {
  const items = state.manualDraft || (state.manualDraft = state.capital.manual.map((m) =>
    m.kind === "fund" ? Object.fromEntries(["kind", ...FUND_FIELDS].map((k) => [k, m[k]]))
      : { kind: "amount", name: m.name, amount: m.amount, currency: m.currency }));
  const live = Object.fromEntries(state.capital.manual.map((m) => [m.name, m]));
  $("#manualBox").innerHTML = items.length ? items.map((it, i) => {
    if (it.kind !== "fund") return `<div class="manual-row" data-i="${i}">
      <input data-f="name" placeholder="Название, например Steam" value="${esc(it.name)}">
      <input data-f="amount" type="number" step="any" inputmode="decimal" placeholder="Сумма" value="${it.amount ?? ""}">
      <select data-f="currency">${CURRENCIES.map((cur) => `<option ${cur === it.currency ? "selected" : ""}>${cur}</option>`).join("")}</select>
      <button class="btn" data-del="${i}" title="Удалить">×</button></div>`;
    const m = live[it.name];
    const info = m && m.kind === "fund" && m.price != null
      ? `${esc(m.fund_name)} · цена ${num(m.price, 4)} ₽ · бумаги ${rub(m.market_value)} · прибыль <span class="${cls(m.profit)}">${signed(m.profit)}</span>`
        + (m.cost ? ` (${pct(m.profit / m.cost)})` : "") + ` · итого с деньгами <b>${rub(m.rub)}</b>`
      : "цена появится после сохранения";
    const f = (k, ph, type = "number", w = "") => `<label><span class="muted">${ph}</span><input data-f="${k}" ${type === "number" ? 'type="number" step="any" inputmode="decimal"' : `type="${type}"`} ${w} value="${esc(it[k] ?? "")}"></label>`;
    return `<div class="manual-fund" data-i="${i}">
      <div class="manual-fund-grid">${f("name", "Название", "text")}${f("ticker", "Тикер", "text")}${f("qty", "Количество")}${f("cost", "Вложено, ₽")}${f("cash", "Деньги на счёте, ₽")}${f("since", "Куплено", "date")}
      <button class="btn" data-del="${i}" title="Удалить">×</button></div>
      <div class="hint">${info}</div></div>`;
  }).join("") : `<p class="hint">Пока пусто.</p>`;
}

async function saveManual() {
  const manual = state.manualDraft.filter((it) => it.name.trim());
  const r = await fetch("/api/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ manual }) });
  const body = await r.json();
  if (!r.ok) { $("#manualSaved").textContent = body.detail || "Ошибка"; return; }
  state.settings = body;
  $("#manualSaved").textContent = "сохранено";
  setTimeout(() => ($("#manualSaved").textContent = ""), 1500);
  loadCapital();
}

const FLOW_KIND = { p2p_buy: "Покупка P2P", p2p_sell: "Продажа P2P", deposit: "Зачисление", withdraw: "Вывод" };

function renderBybitFlows(c) {
  const h = c.bybit?.history;
  $("#bybitFlowsCard").hidden = !h;
  if (!h) return;
  const usd = (x) => (x == null ? "—" : (x < 0 ? "−$" : "$") + nf0.format(Math.abs(x)));
  const stats = [
    ["Внесено", rub(h.rub_in), `${usd(h.usd_in)} · из них P2P за рубли ${rubShort(h.p2p_rub)}`],
    ["Выведено", rub(h.rub_out), usd(h.usd_out)],
    ["Чистые вложения", rub(h.rub_net), usd(h.usd_net)],
    ["Сейчас на Bybit", rub(h.value_rub), usd(c.bybit.total_usd)],
    ["Результат", `<span class="${cls(h.profit_rub)}">${signed(h.profit_rub)}</span>`,
      `<span class="${cls(h.profit_usd)}">${h.profit_usd > 0 ? "+" : ""}${usd(h.profit_usd)}</span>`],
  ];
  const rows = [...h.flows].reverse();
  $("#bybitFlows").innerHTML =
    `<div class="credit-stats">${stats.map(([l, v, sub]) => `<div><div class="muted">${l}</div><b>${v}</b><div class="muted">${sub}</div></div>`).join("")}</div>
    <p class="hint">Результат = сейчас на Bybit − (внесено − выведено). P2P — в рублях, которые вы заплатили; зачисления и выводы криптовалюты —
    по цене монеты в день операции и курсу ЦБ. В результат входит всё: торговля, Earn, рост монет и курса доллара. История — с ${ruDate(h.first)}.</p>`;

  // чистые вложения нарастающим итогом и стоимость по снимкам: разница между линиями — результат
  const cum = [];
  let acc = 0;
  for (const f of h.flows) {
    if (f.rub == null) continue;
    acc += f.rub;
    if (cum.length && cum[cum.length - 1][0] === f.date) cum[cum.length - 1][1] = acc;
    else cum.push([f.date, acc]);
  }
  cum.push([c.today, acc]);
  const snaps = c.history.days.map((d, i) => [d, c.history.bybit[i]]).filter(([d, v]) => v != null && d >= c.history.first_snapshot);
  const o = baseOpts();
  o.tooltip.valueFormatter = (v) => (v == null ? "—" : rub(v));
  o.xAxis = { type: "time", ...baseAxis(), splitLine: { show: false } };
  o.yAxis = { type: "value", ...baseAxis(), axisLabel: { ...baseAxis().axisLabel, formatter: rubShort } };
  o.series = [
    { name: "Чистые вложения", type: "line", step: "end", data: cum, symbol: "none", lineStyle: { width: 2, color: css("--ink-2") }, itemStyle: { color: css("--ink-2") } },
    { name: "Стоимость на Bybit", type: "line", data: snaps.length ? snaps : [[c.today, h.value_rub]], symbolSize: 9,
      lineStyle: { width: 2, color: slot(CAP_SLOT.bybit) }, itemStyle: { color: slot(CAP_SLOT.bybit), borderColor: css("--surface"), borderWidth: 2 },
      showSymbol: true, showAllSymbol: snaps.length <= 7 },
  ];
  chart("bybitChart").setOption(o, true);

  $("#bybitOps").innerHTML =
    `<p class="hint">Серая ступенька — сколько своих денег было на Bybit (внесено − выведено), цветная — стоимость по ежедневным снимкам.
    Ниже нуля ступенька уходит, когда выведено больше, чем внесено. Стоимость в прошлом Bybit не отдаёт, поэтому она копится с ${ruDate(c.history.first_snapshot)}.</p>
    <details><summary>Все операции (${rows.length})</summary><div class="table-wrap"><table>
      <thead><tr><th>Дата</th><th>Операция</th><th>Монета</th><th>Количество</th><th>$</th><th>₽</th><th>Подробности</th></tr></thead><tbody>` +
    rows.map((f) => `<tr><td>${ruDate(f.date)}</td><td>${FLOW_KIND[f.kind] || f.kind}</td><td><b>${esc(f.coin)}</b></td>
      <td class="${cls(f.qty)}">${num(f.qty, 6)}</td><td>${f.usd == null ? "—" : nf2.format(f.usd)}</td>
      <td class="${cls(f.rub)}">${f.rub == null ? "—" : signed(f.rub)}</td><td class="muted">${esc(f.note || "")}</td></tr>`).join("") +
    `</tbody></table></div></details>`;
}

// ---------- общий рендер ----------
function renderAll() {
  if (!state.data) return;
  if (!state.data.periods.find((p) => p.key === state.period)) state.period = "all";
  enrichPositions();
  renderAccounts();
  renderPeriodBar();
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === state.tab));
  $$("section[data-panel]").forEach((s) => (s.hidden = s.dataset.panel !== state.tab));
  $("#capitalTab").hidden = !!state.data.demo;
  if (state.tab === "capital" && state.data.demo) state.tab = "overview";
  const r = { overview: renderOverview, compare: renderCompare, positions: renderPositions, dividends: renderDividends, flows: renderFlows, capital: renderCapital }[state.tab];
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === state.tab));
  $$("section[data-panel]").forEach((s) => (s.hidden = s.dataset.panel !== state.tab));
  r();
  Object.values(charts).forEach((c) => c.resize());
  save();
}

// ---------- события ----------
$("#tabs").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-tab]");
  if (!b) return;
  state.tab = b.dataset.tab;
  renderAll();
});
$("#periodBar").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-p]");
  if (!b) return;
  state.period = b.dataset.p;
  renderAll();
});
$("#benchChips").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-b]");
  if (!b) return;
  const c = b.dataset.b;
  state.benches.has(c) ? state.benches.delete(c) : state.benches.add(c);
  renderAll();
});
$("#simBench").addEventListener("change", (e) => { state.simBench = e.target.value; renderAll(); });
$("#annualize").addEventListener("change", (e) => { state.annualize = e.target.checked; renderAll(); });
$("#showClosed").addEventListener("change", (e) => { state.showClosed = e.target.checked; renderAll(); });
$("#hideDead").checked = state.hideDead;
$("#hideDead").addEventListener("change", (e) => { state.hideDead = e.target.checked; save(); renderAll(); });
$("#hideSmall").checked = state.hideSmall;
$("#smallPct").value = String(state.smallPct).replace(".", ",");
$("#hideSmall").addEventListener("change", (e) => { state.hideSmall = e.target.checked; save(); renderAll(); });
$("#smallPct").addEventListener("change", (e) => {
  const v = parseFloat(String(e.target.value).replace(",", "."));
  if (v > 0 && v <= 100) state.smallPct = v;
  e.target.value = String(state.smallPct).replace(".", ",");
  save(); renderAll();
});
$("#posTable").addEventListener("click", (e) => {
  const th = e.target.closest("th[data-k]");
  if (th) {
    const k = th.dataset.k;
    state.sort = { key: k, dir: state.sort.key === k ? -state.sort.dir : (k === "ticker" ? 1 : -1) };
    renderPositions();
    return;
  }
  const tr = e.target.closest("tr[data-uid]");
  if (tr) renderDetail(tr.dataset.uid);
});
$("#refreshBtn").addEventListener("click", () => {
  state.capital = null;
  // «Капитал» берёт все счета: если в фильтре не все, их тоже надо перечитать
  state.capitalForce = !!state.data && state.data.accounts.some((a) => !a.selected);
  load(true);
});
$("#manualAdd").addEventListener("click", () => { state.manualDraft.push({ kind: "amount", name: "", amount: "", currency: "RUB" }); renderManual(); });
$("#manualAddFund").addEventListener("click", () => { state.manualDraft.push({ kind: "fund", name: "", ticker: "", qty: "", cost: "", cash: "", since: "" }); renderManual(); });
$("#manualSave").addEventListener("click", saveManual);
$("#steamGame").innerHTML = STEAM_GAMES.map((g) => `<option>${g}</option>`).join("");
$("#steamName").addEventListener("input", steamSuggest);
$("#steamAdd").addEventListener("click", () => {
  const name = $("#steamName").value.trim();
  if (!name) return;
  state.steamDraft.push({ name, game: $("#steamGame").value, qty: Math.max(1, parseInt($("#steamQty").value, 10) || 1) });
  $("#steamName").value = "";
  saveSteamItems();
});
$("#steamManualList").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-sdel]");
  if (!b) return;
  state.steamDraft.splice(+b.dataset.sdel, 1);
  saveSteamItems();
});
$("#mmChips").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-mm]");
  if (!b) return;
  state.mmAccount = b.dataset.mm;
  renderMoneyMarket(state.capital);
});
$("#manualBox").addEventListener("input", (e) => {
  const row = e.target.closest(".manual-row, .manual-fund");
  if (!row || !e.target.dataset.f) return;
  const it = state.manualDraft[+row.dataset.i];
  const numeric = ["amount", "qty", "cost", "cash"].includes(e.target.dataset.f);
  it[e.target.dataset.f] = numeric ? parseFloat(String(e.target.value).replace(",", ".")) || 0 : e.target.value;
});
$("#manualBox").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-del]");
  if (!b) return;
  state.manualDraft.splice(+b.dataset.del, 1);
  renderManual();
});
$("#creditOn").addEventListener("change", () => saveCredit());
$("#creditSave").addEventListener("click", () => saveCredit());
$("#creditAmount").addEventListener("keydown", (e) => { if (e.key === "Enter") saveCredit(); });
$("#accBtn").addEventListener("click", () => ($("#accMenu").hidden = !$("#accMenu").hidden));
$("#accMenu").addEventListener("click", (e) => {
  if (e.target.id === "accAll") $$("#accMenu input").forEach((i) => (i.checked = true));
  if (e.target.id === "accToCapital") { $("#accMenu").hidden = true; state.tab = "capital"; renderAll(); return; }
  if (e.target.id === "accApply") {
    const ids = $$("#accMenu input:checked").map((i) => i.value);
    state.accounts = ids.length === state.data.accounts.length ? null : ids;
    $("#accMenu").hidden = true;
    state.detail = null;
    save();
    load();
  }
});
document.addEventListener("click", (e) => {
  if (!e.target.closest(".acc-picker")) $("#accMenu").hidden = true;
});
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", renderAll);

load();
