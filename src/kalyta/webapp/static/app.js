// Kalyta Mini App. Plain JS, no third-party code: the page handles money, so
// it loads nothing but its own files (see the CSP in api.py). The few Telegram
// client calls it needs (ready, expand, back button, haptics, theme) are made
// directly through the documented event bridge.
'use strict';

// --- Telegram ---------------------------------------------------------------

const TG_WEB = 'https://web.telegram.org';
const launch = new URLSearchParams(location.hash.slice(1));
const initData = remember('kalyta.initData', launch.get('tgWebAppData'));
applyTheme(remember('kalyta.theme', launch.get('tgWebAppThemeParams')));

function remember(key, value) {
  try {
    if (value) sessionStorage.setItem(key, value);
    else value = sessionStorage.getItem(key);
  } catch (_) { /* storage may be unavailable */ }
  return value || '';
}

function tg(type, data) {
  try {
    if (window.TelegramWebviewProxy) {
      window.TelegramWebviewProxy.postEvent(type, data === undefined ? '' : JSON.stringify(data));
    } else if (window.external && 'notify' in window.external) {
      window.external.notify(JSON.stringify({ eventType: type, eventData: data }));
    } else if (window.parent !== window) {
      window.parent.postMessage(JSON.stringify({ eventType: type, eventData: data }), TG_WEB);
    }
  } catch (_) { /* outside Telegram */ }
}

function onTelegramEvent(type, data) {
  if (type === 'back_button_pressed') back();
  if (type === 'theme_changed' && data && data.theme_params) {
    applyTheme(remember('kalyta.theme', JSON.stringify(data.theme_params)));
  }
}

window.Telegram = window.Telegram || {};
window.Telegram.WebView = { receiveEvent: onTelegramEvent };
window.addEventListener('message', (event) => {
  if (event.origin !== TG_WEB) return;
  try {
    const message = JSON.parse(event.data);
    onTelegramEvent(message.eventType, message.eventData);
  } catch (_) { /* not ours */ }
});

function applyTheme(raw) {
  let theme;
  try { theme = JSON.parse(raw || '{}'); } catch (_) { return; }
  const root = document.documentElement;
  for (const [key, value] of Object.entries(theme)) {
    if (typeof value === 'string' && /^#[0-9a-f]{3,8}$/i.test(value)) {
      root.style.setProperty('--tg-' + key.replace(/_/g, '-'), value);
      root.classList.add('tg');
    }
  }
}

function haptic(kind) {
  tg('web_app_trigger_haptic_feedback', { type: 'notification', notification_type: kind });
}

// --- helpers ----------------------------------------------------------------

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'class') el.className = value;
    else if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? '' : value);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : String(kid));
  }
  return el;
}

const number = new Intl.NumberFormat('uk-UA', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

function money(kop, sign) {
  const text = number.format(Math.abs(kop) / 100) + '\u00a0₴';
  if (kop < 0) return '−' + text;
  return sign && kop > 0 ? '+' + text : text;
}

function when(seconds, withYear) {
  return new Date(seconds * 1000).toLocaleString('uk-UA', {
    timeZone: 'Europe/Kyiv',
    day: '2-digit',
    month: '2-digit',
    year: withYear ? '2-digit' : undefined,
    hour: withYear ? undefined : '2-digit',
    minute: withYear ? undefined : '2-digit',
  });
}

function thisMonth() {
  const parts = new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Kyiv', year: 'numeric', month: '2-digit' })
    .formatToParts(new Date());
  const get = (type) => parts.find((p) => p.type === type).value;
  return `${get('year')}-${get('month')}`;
}

function shiftMonth(month, by) {
  const [year, m] = month.split('-').map(Number);
  const index = year * 12 + (m - 1) + by;
  return `${Math.floor(index / 12)}-${String((index % 12) + 1).padStart(2, '0')}`;
}

let toastTimer = 0;
function toast(text) {
  const el = document.getElementById('toast');
  el.textContent = text;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 2500);
}

class ApiError extends Error {
  constructor(message, status, data) {
    super(message);
    this.status = status;
    this.data = data;
  }
}

async function api(path, body) {
  const headers = { Authorization: 'tma ' + initData };
  if (body) headers['Content-Type'] = 'application/json';
  const response = await fetch('/api/' + path, {
    method: body ? 'POST' : 'GET',
    headers,
    body: body ? JSON.stringify(body) : undefined,
    cache: 'no-store',
  });
  let data = {};
  try { data = await response.json(); } catch (_) { /* empty or not JSON */ }
  if (!response.ok) throw new ApiError(data.error || `Помилка ${response.status}`, response.status, data);
  return data;
}

// --- navigation -------------------------------------------------------------

const TABS = [
  { id: 'todo', icon: '📥', label: 'Розподіл' },
  { id: 'overview', icon: '💼', label: 'Огляд' },
  { id: 'txns', icon: '🧾', label: 'Операції' },
  { id: 'month', icon: '📊', label: 'Місяць' },
];

const state = {
  tab: 'todo',
  stack: [], // open screens on top of the tab: {kind: 'txn' | 'person', id}
  todo: null,
  search: { q: '', month: '', open: false, limit: 100 },
  month: thisMonth(),
  period: 'payment', // of the deduction screen
  scroll: 0, // of the tab, to return to after looking at an operation
};
let generation = 0;

function open(screen) {
  if (!state.stack.length) state.scroll = window.scrollY;
  state.stack.push(screen);
  show();
}

function back() {
  if (!state.stack.length) return;
  state.stack.pop();
  show(state.stack.length ? 0 : state.scroll);
}

function selectTab(id) {
  state.tab = id;
  state.stack = [];
  show();
}

function renderTabs() {
  const nav = document.getElementById('tabs');
  nav.replaceChildren(...TABS.map((tab) => h('button', {
    class: tab.id === state.tab ? 'active' : null,
    onclick: () => selectTab(tab.id),
  },
  h('span', { class: 'icon' }, tab.icon),
  tab.label,
  tab.id === 'todo' && state.todo ? h('span', { class: 'badge' }, state.todo) : null)));
}

async function show(scroll = 0) {
  const mine = ++generation;
  const top = state.stack[state.stack.length - 1];
  document.body.classList.toggle('sub', Boolean(top));
  tg('web_app_setup_back_button', { is_visible: Boolean(top) });
  renderTabs();
  const view = document.getElementById('view');
  view.replaceChildren(h('p', { class: 'muted center' }, 'Завантаження…'));
  let node;
  try {
    node = top ? await SCREENS[top.kind](top) : await TAB_VIEWS[state.tab]();
  } catch (error) {
    node = failure(error);
  }
  if (mine !== generation) return; // the owner moved on meanwhile
  view.replaceChildren(...(top ? [h('button', { class: 'back', onclick: back }, '‹ Назад'), node] : [node]));
  renderTabs();
  window.scrollTo(0, scroll);
}

function failure(error) {
  const message = error instanceof ApiError ? error.message : 'Немає зв\u2019язку з сервером';
  return h('div', { class: 'empty' }, h('p', null, message),
    h('button', { class: 'chip', onclick: () => show() }, 'Спробувати ще'));
}

// --- lists ------------------------------------------------------------------

function txnList(items) {
  return h('div', { class: 'list' }, items.map((t) => h('button', {
    class: 'row',
    onclick: () => open({ kind: 'txn', id: t.id }),
  },
  h('span', { class: 'dot' + (t.status === 'balanced' || t.status === 'cancelled' ? ' done' : '') }),
  h('span', { class: 'main' },
    h('div', { class: 'title' }, t.description),
    h('div', { class: 'sub' }, `${when(t.time)} · ${t.account}`, summary(t) ? ` · ${summary(t)}` : '')),
  h('span', { class: 'amount ' + (t.amount > 0 ? 'plus' : 'minus') },
    t.status === 'cancelled' ? h('s', null, money(t.amount, true)) : money(t.amount, true)))));
}

function byDay(items) {
  const days = [];
  for (const t of items) {
    const label = new Date(t.time * 1000).toLocaleDateString('uk-UA', {
      timeZone: 'Europe/Kyiv', weekday: 'short', day: 'numeric', month: 'long', year: 'numeric',
    });
    if (!days.length || days[days.length - 1].label !== label) days.push({ label, items: [] });
    days[days.length - 1].items.push(t);
  }
  return days.map((d) => [h('h2', null, d.label), txnList(d.items)]);
}

function monthName(value) {
  const [year, m] = value.split('-').map(Number);
  return new Date(Date.UTC(year, m - 1, 15)).toLocaleString('uk-UA', { month: 'long', timeZone: 'UTC' });
}

function summary(t) {
  if (t.status === 'cancelled') return 'скасовано банком';
  if (t.partner) {
    // the reason first ("До 10₴"): the line is cut at the end on a narrow screen
    const arrow = t.amount < 0 ? '→' : '←';
    return (t.partner_description ? `${t.partner_description} ` : '') + `${arrow} ${t.partner}`;
  }
  if (t.status === 'unbalanced') return 'сума змінилась';
  if (t.status !== 'balanced') {
    return [t.note && `📝 ${t.note}`, t.comment && `💬 ${t.comment}`].filter(Boolean).join(' · ');
  }
  return t.allocations
    .map((a) => (a.settlement ? '👤 ' : '') + a.label + (a.note ? ` (${a.note})` : '')).join(', ');
}

// --- tabs -------------------------------------------------------------------

const TAB_VIEWS = {
  async todo() {
    const data = await api('txns?view=todo');
    state.todo = data.total;
    const stale = data.stale
      ? h('div', { class: 'center' },
        h('p', { class: 'muted small' }, `Старіших за ${data.days} днів без розподілу: ${data.stale}. Про них не нагадую, розподіляти їх не обов\u2019язково.`),
        h('button', { class: 'chip', onclick: () => showOpen() }, 'Переглянути за місяцями'))
      : null;
    if (!data.items.length) {
      return h('div', { class: 'empty' }, h('div', { class: 'big' }, '✓'), h('p', null, 'Усе розподілено'), stale);
    }
    return h('div', null,
      h('h2', null, `Нерозподілених: ${data.total}`),
      txnList(data.items),
      data.total > data.items.length ? h('p', { class: 'muted small center' }, `Показано найстаріші ${data.items.length}`) : null,
      stale);
  },

  async overview() {
    const data = await api('overview');
    state.todo = data.todo;
    const funds = h('div', { class: 'list' }, data.funds.map((f) => h('div', { class: 'row' },
      h('span', { class: 'main' }, h('div', { class: 'title' }, (f.emergency ? '🛟 ' : '') + f.name)),
      h('span', { class: 'amount' }, money(f.balance)))));
    const parts = [];
    if (data.todo) {
      parts.push(h('button', { class: 'primary', onclick: () => selectTab('todo') }, `Чекають розподілу: ${data.todo}`));
    }
    parts.push(h('h2', null, 'Фонди'), funds);
    parts.push(h('h2', null, 'Розрахунки з людьми'));
    if (data.settlements.length) {
      parts.push(h('div', { class: 'list' }, data.settlements.map((s) => h('button', {
        class: 'row',
        onclick: () => open({ kind: 'person', id: s.person_id }),
      },
      h('span', { class: 'main' }, h('div', { class: 'title' }, '👤 ' + s.person),
        h('div', { class: 'sub' }, s.balance > 0 ? 'ви винні' : 'винні вам')),
      h('span', { class: 'amount ' + (s.balance < 0 ? 'plus' : '') }, money(Math.abs(s.balance)))))));
    } else {
      parts.push(h('div', { class: 'card muted' }, 'Ніхто нікому не винен ✓'));
    }
    const d = data.deduction;
    const due = !d ? 'Налаштувати' : d.due > 0 ? `До сплати ${money(d.due)}`
      : d.due < 0 ? `Наперед ${money(-d.due)}` : d.accrued ? 'Сплачено ✓' : '—';
    parts.push(h('h2', null, 'Відрахування з доходу'), h('div', { class: 'list' }, h('button', {
      class: 'row',
      onclick: () => open({ kind: 'deduction' }),
    },
    h('span', { class: 'main' },
      h('div', { class: 'title' }, d ? `${d.name}, ${d.percent}%` : 'Десятина чи благодійність'),
      h('div', { class: 'sub' }, !d ? 'вимкнене' : d.uncategorized ? `без категорії: ${d.uncategorized}` : 'за тиждень, після сплати…')),
    h('span', { class: 'amount' }, due))));
    return h('div', null, parts);
  },

  async txns() {
    const s = state.search;
    const params = new URLSearchParams({ limit: s.limit });
    if (s.q) params.set('q', s.q);
    if (s.month) params.set('month', s.month);
    if (s.open) params.set('open', '1');
    const data = await api('txns?' + params);
    const change = (part) => {
      state.search = { ...state.search, q: q.value.trim(), limit: 100, ...part };
      show();
    };
    const q = h('input', { type: 'search', placeholder: 'Пошук', value: s.q, enterkeyhint: 'search' });
    q.addEventListener('keydown', (e) => { if (e.key === 'Enter') { q.blur(); change({}); } });
    const years = [...new Set(data.months.map((m) => m.month.slice(0, 4)))];
    const month = h('select', { 'aria-label': 'Місяць', onchange: () => change({ month: month.value }) },
      h('option', { value: '' }, 'Усі місяці'),
      years.map((year) => h('optgroup', { label: year },
        data.months.filter((m) => m.month.startsWith(year)).map((m) => h('option', {
          value: m.month, selected: m.month === s.month,
        }, `${monthName(m.month)} ${year}` + (s.open ? ` (${m.open})` : ''))))));
    const filter = (label, value) => h('button', {
      class: 'chip' + (s.open === value ? ' on' : ''),
      'aria-pressed': String(s.open === value),
      onclick: () => change({ open: value }),
    }, label);
    return h('div', null,
      h('div', { class: 'toolbar' }, q, month),
      h('div', { class: 'chips' }, filter('Усі', false), filter('Нерозподілені', true)),
      data.items.length ? byDay(data.items) : h('p', { class: 'empty' }, 'Нічого не знайдено'),
      data.total > data.items.length ? h('button', {
        class: 'primary',
        onclick: () => { state.search.limit += 100; show(window.scrollY); },
      }, `Показати ще (${data.items.length} з ${data.total})`) : null);
  },

  async month() {
    const data = await api('month?month=' + state.month);
    const go = (by) => { state.month = shiftMonth(state.month, by); show(); };
    const section = (title, rows, kind) => {
      const total = rows.reduce((sum, r) => sum + r.total, 0);
      const top = rows.length ? rows[0].total : 1;
      return [
        h('h2', null, `${title}: ${money(total)}`),
        h('div', { class: 'card' }, rows.length ? rows.map((r) => {
          const fill = h('div', { class: 'fill' });
          fill.style.width = `${Math.max(2, Math.round((r.total / top) * 100))}%`;
          return h('div', { class: 'bar ' + kind },
            h('div', { class: 'label' }, h('span', null, r.name), h('span', null, money(r.total))),
            h('div', { class: 'track' }, fill));
        }) : h('span', { class: 'muted' }, '—')),
      ];
    };
    return h('div', null,
      h('div', { class: 'monthnav' },
        h('button', { onclick: () => go(-1), 'aria-label': 'Попередній місяць' }, '‹'),
        h('strong', null, data.title),
        h('button', { onclick: () => go(1), 'aria-label': 'Наступний місяць', disabled: state.month >= thisMonth() }, '›')),
      section('Витрати', data.expense, 'expense'),
      section('Доходи', data.income, 'income'),
      data.held ? h('p', { class: 'muted small' }, `Витрачено з чужих грошей і розрахунків: ${money(data.held)}`) : null);
  },
};

// --- screens ----------------------------------------------------------------

const SCREENS = {
  async txn(screen) {
    const data = await api('txns/' + screen.id);
    return txnScreen(data);
  },

  async person(screen) {
    const data = await api('people/' + screen.id);
    const s = data.settlement;
    const status = s.balance > 0 ? `Ви винні ${money(s.balance)}`
      : s.balance < 0 ? `Винні вам ${money(-s.balance)}` : 'Розрахувалися ✓';
    return h('div', null,
      h('div', { class: 'hero' }, h('div', { class: 'desc' }, '👤 ' + s.person), h('div', { class: 'amount' }, status)),
      h('h2', null, 'Історія'),
      data.events.length ? h('div', { class: 'list' }, data.events.map((e) => h('div', { class: 'row' },
        h('span', { class: 'main' },
          h('div', { class: 'title' }, e.what + (e.note ? ` (${e.note})` : '')),
          h('div', { class: 'sub' }, `${when(e.time, true)} · після: ${money(e.running, true)}`)),
        h('span', { class: 'amount' }, money(e.amount, true))))) : h('p', { class: 'muted' }, 'Ще нічого не було'),
      h('p', { class: 'muted small' }, '+ — ви тримаєте гроші людини (винні їй), − — вона винна вам'));
  },
};

function showOpen() {
  state.search = { q: '', month: '', open: true, limit: 100 };
  selectTab('txns');
}

const PERIODS = [['payment', 'Після сплати'], ['week', '7 днів'], ['month', 'Цей місяць'], ['all', 'Увесь час']];

SCREENS.deduction = async () => {
  const d = await api('deduction?period=' + state.period);
  if (!d.on) {
    return h('div', null,
      h('div', { class: 'hero' }, h('div', { class: 'desc' }, 'Відрахування з доходу')),
      h('p', { class: 'muted' }, 'Частка доходу на десятину, благодійність чи заощадження. Калита рахує, скільки набігло й скільки вже сплачено. Враховуються надходження в категоріях доходу (робота, донати, подаровані гроші), а не перекази від людей у борг.'),
      deductionForm({ name: 'Десятина', percent: '10', since: `${thisMonth()}-01` }));
  }
  const entry = (e, right) => h('button', { class: 'row', onclick: () => open({ kind: 'txn', id: e.txn_id }) },
    h('span', { class: 'main' },
      h('div', { class: 'title' }, e.description + (e.note ? ` (${e.note})` : '')),
      h('div', { class: 'sub' }, `${when(e.time, true)} · ${money(e.amount)}`)),
    right ? h('span', { class: 'amount' }, right) : null);
  const status = d.due > 0 ? `До сплати ${money(d.due)}`
    : d.due < 0 ? `Сплачено наперед ${money(-d.due)}` : d.accrued ? 'Сплачено повністю ✓' : 'Поки нічого сплачувати';
  return h('div', null,
    h('div', { class: 'hero' },
      h('div', { class: 'desc' }, `${d.name}, ${d.percent}%`),
      h('div', { class: 'amount' }, status),
      h('div', { class: 'muted small' }, `З ${when(d.started, true)}: нараховано ${money(d.accrued)}, сплачено ${money(d.paid)}`)),
    d.uncategorized.length ? [
      h('h2', null, 'Без категорії — ще не враховані'),
      h('div', { class: 'list' }, d.uncategorized.map((e) => entry(e))),
    ] : null,
    h('h2', null, 'Скільки набігло'),
    h('div', { class: 'chips' }, PERIODS.map(([id, label]) => h('button', {
      class: 'chip' + (id === state.period ? ' on' : ''),
      'aria-pressed': String(id === state.period),
      onclick: () => { state.period = id; show(window.scrollY); },
    }, label))),
    h('div', { class: 'card spaced' },
      h('strong', null, money(d.share)),
      h('div', { class: 'muted small' }, `з доходу ${money(d.income)} від ${when(d.since, true)}`)),
    d.incomes.length ? h('div', { class: 'list' }, d.incomes.map((e) => entry(e, money(e.share)))) : null,
    h('h2', null, 'Сплати'),
    d.payments.length ? h('div', { class: 'list' }, d.payments.map((e) => entry(e))) : null,
    h('p', { class: 'muted small' }, `Сплата — це витрата з категорією #${d.tag}.`),
    h('details', null, h('summary', null, 'Змінити відсоток чи дату початку'),
      deductionForm({ name: d.name, percent: d.percent, since: isoDay(d.started) })));
};

function isoDay(seconds) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Kyiv' }).format(new Date(seconds * 1000));
}

function deductionForm(values) {
  const error = h('div', { class: 'error', hidden: true });
  const name = h('input', { value: values.name, maxlength: 100 });
  const percent = h('input', { value: values.percent, inputmode: 'decimal' });
  const since = h('input', { type: 'date', value: values.since });
  const save = h('button', {
    class: 'primary',
    onclick: async () => {
      save.disabled = true;
      error.hidden = true;
      try {
        await api('deduction', { name: name.value, percent: percent.value, since: since.value });
        haptic('success');
        toast('✓ Збережено');
        show();
      } catch (e) {
        error.textContent = '⚠️ ' + e.message;
        error.hidden = false;
        save.disabled = false;
      }
    },
  }, 'Зберегти');
  return h('div', { class: 'card form' },
    h('label', null, 'Назва', name),
    h('label', null, 'Відсоток', percent),
    h('label', null, 'Рахувати доходи з', since),
    save, error);
}

function txnScreen(data) {
  const t = data.txn;
  const parts = [
    h('div', { class: 'hero' },
      h('div', { class: 'desc' }, t.description || t.counterparty || 'Без назви'),
      t.description && t.counterparty
        ? h('div', { class: 'muted small' }, `${t.amount > 0 ? 'Від' : 'Кому'}: ${t.counterparty}`)
        : null,
      h('div', { class: 'amount ' + (t.amount > 0 ? 'plus' : '') }, money(t.amount, true)),
      h('div', { class: 'muted small' }, `${when(t.time)} · ${t.account}`)),
  ];
  const notes = [];
  if (t.partner) {
    const why = t.partner_description ? ` — «${t.partner_description}»` : '';
    notes.push(h('div', null, `🏦 Переказ між своїми рахунками: ${t.partner}${why}`));
  }
  if (data.cause) {
    notes.push(h('div', { class: 'muted small' }, `Автоматично з платежу «${data.cause.description}» ${money(data.cause.amount)}`));
  }
  if (t.hold) notes.push(h('div', null, '⏳ Ще не проведено банком — сума може змінитися'));
  if (t.comment) notes.push(h('div', null, `💬 ${t.comment}`));
  if (t.status === 'cancelled') notes.push(h('div', { class: 'danger' }, '❌ Банк скасував цю операцію — вона не враховується'));
  if (t.status === 'unbalanced') {
    notes.push(h('div', { class: 'danger' }, `⚠️ Сума змінилась: розподілено ${money(Math.abs(t.allocated))} з ${money(Math.abs(t.amount))}. Розподіліть заново.`));
  }
  if (notes.length) parts.push(h('div', { class: 'card' }, notes));

  if (t.status === 'balanced') {
    parts.push(h('h2', null, 'Розподіл'), h('div', { class: 'list' }, t.allocations.map((a) => h('div', { class: 'row' },
      h('span', { class: 'main' },
        h('div', { class: 'title' }, (a.settlement ? '👤 ' : '') + a.label),
        h('div', { class: 'sub' }, [a.category, a.beneficiary, a.note].filter(Boolean).join(' · '))),
      h('span', { class: 'amount' }, money(Math.abs(a.amount)))))));
    for (const s of t.settlements) {
      const line = s.balance > 0 ? `ви винні ${money(s.balance)}` : s.balance < 0 ? `винні вам ${money(-s.balance)}` : 'розрахувалися ✓';
      parts.push(h('p', { class: 'small' }, `👤 ${s.person}: ${line}`));
    }
  }
  if (t.status !== 'cancelled') parts.push(allocationForm(data));
  if (data.top_ups.length) {
    parts.push(h('h2', null, 'На банки з цього платежу'), h('div', { class: 'list' }, data.top_ups.map((c) => h('button', {
      class: 'row',
      onclick: () => open({ kind: 'txn', id: c.id }),
    },
    h('span', { class: 'main' },
      h('div', { class: 'title' }, c.partner),
      h('div', { class: 'sub' }, c.partner_description)),
    h('span', { class: 'amount' }, money(c.amount))))));
  }
  return h('div', null, parts);
}

function allocationForm(data) {
  const t = data.txn;
  const balanced = t.status === 'balanced';
  const error = h('div', { class: 'error', hidden: true });
  const input = h('textarea', { rows: 2, placeholder: 'хто або фонд, сума, коментар' });
  const single = t.allocations.length === 1 ? t.allocations[0] : null;
  const note = h('input', {
    placeholder: 'Коментар (необов\u2019язково)', maxlength: 300, enterkeyhint: 'done',
    value: t.note || (single && single.note),
  });
  let chosen = null; // the category to send along with a fund
  const controls = [];

  async function submit(body) {
    for (const el of controls) el.disabled = true;
    error.hidden = true;
    try {
      await api(`txns/${t.id}/allocate`, body);
      haptic('success');
      await afterAllocation(t.id, balanced);
    } catch (e) {
      haptic('error');
      explain(e, body);
    } finally {
      for (const el of controls) el.disabled = false;
    }
  }

  function explain(e, body) {
    const unknown = e instanceof ApiError && e.data && e.data.unknown;
    const offers = [];
    if (unknown) {
      const options = unknown.kind === 'category'
        ? [['category', `➕ Нова категорія «${unknown.name}»`]]
        : [['fund', `➕ Новий фонд «${unknown.name}»`], ['person', `➕ Нова людина «${unknown.name}»`]];
      for (const [kind, label] of options) {
        offers.push(h('button', {
          class: 'chip',
          onclick: async () => {
            try {
              await api('names', { kind, name: unknown.name, txn_id: t.id });
            } catch (failed) {
              explain(failed, body);
              return;
            }
            submit(body);
          },
        }, label));
      }
    }
    error.replaceChildren(
      h('div', null, '⚠️ ' + e.message),
      unknown && unknown.kind !== 'category'
        ? h('div', { class: 'muted small' }, 'Фонд — гроші з певною метою. Людина — розрахунок «хто кому винен» із нею.')
        : null,
      offers.length ? h('div', { class: 'chips' }, offers) : null);
    error.hidden = false;
  }

  const funds = data.choices.map((c) => {
    const label = (c.person ? '👤 ' : '') + (c.emergency ? '🛟 ' : '') + c.name;
    const button = h('button', { class: 'chip' + (c.person ? ' person' : '') }, label);
    button.addEventListener('click', () => {
      if (c.emergency && !button.classList.contains('armed')) {
        button.classList.add('armed');
        button.textContent = `Точно з «${c.name}»?`;
        return;
      }
      submit({
        fund_id: c.fund_id,
        confirmed: c.emergency || undefined,
        note: balanced ? note.value.trim() || undefined : note.value.trim(),
        tag: chosen || undefined,
      });
    });
    controls.push(button);
    return button;
  });

  const current = balanced ? single && single.category : t.suggested_category;
  const tags = data.categories.map((c) => {
    const button = h('button', {
      class: 'chip tag' + (c.name === current ? ' on' : ''),
      onclick: () => {
        if (balanced) {
          submit({ tag: c.tag });
          return;
        }
        chosen = c.tag;
        for (const other of tags) other.classList.toggle('on', other === button);
      },
    }, c.name);
    controls.push(button);
    return button;
  });

  const send = h('button', {
    class: 'primary',
    onclick: () => {
      if (input.value.trim()) submit({ text: input.value, note: balanced ? undefined : note.value.trim() });
    },
  }, 'Розподілити');
  controls.push(send, input, note);

  const split = [
    input,
    h('p', { class: 'muted small' }, 'Борг чи гроші людини — її ім\u2019я. Частини — через «;» або з нового рядка. Частина без суми забирає решту, «я» — ваша. Категорія частини — #хештегом.'),
    send,
  ];
  if (balanced) {
    const save = h('button', { class: 'primary', onclick: () => submit({ note: note.value.trim() }) }, 'Зберегти коментар');
    controls.push(save);
    return h('div', null,
      single ? [h('h2', null, 'Коментар'), note, save] : null,
      error,
      h('h2', null, 'Категорія'), h('div', { class: 'chips' }, tags),
      h('details', null, h('summary', null, 'Розподілити інакше'),
        h('h2', null, 'Уся сума'), h('div', { class: 'chips' }, funds),
        h('h2', null, 'Або частинами'), split));
  }
  // The note alone, before deciding whose money it was: stay on this screen,
  // so that the chosen category and a half-written split are not lost.
  let saved = note.value.trim();
  const keep = h('button', { class: 'primary', disabled: true }, 'Зберегти коментар');
  const refresh = () => { keep.disabled = note.value.trim() === saved; };
  async function keepNote() {
    const value = note.value.trim();
    if (value === saved) return;
    keep.disabled = true;
    error.hidden = true;
    try {
      await api(`txns/${t.id}/allocate`, { note: value });
      saved = value;
      haptic('success');
      toast('✓ Коментар збережено');
    } catch (e) {
      haptic('error');
      explain(e, { note: value });
    }
    refresh();
  }
  keep.addEventListener('click', keepNote);
  note.addEventListener('input', refresh);
  note.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || e.isComposing) return;
    e.preventDefault();
    note.blur();
    keepNote();
  });
  return h('div', null,
    h('h2', null, 'Коментар'), note, keep,
    h('h2', null, 'Категорія'), h('div', { class: 'chips' }, tags),
    h('h2', null, 'Уся сума — чиї це гроші'), h('div', { class: 'chips' }, funds),
    error,
    h('details', null, h('summary', null, 'Розбити на частини'), split));
}

async function afterAllocation(txnId, wasBalanced) {
  if (wasBalanced || state.tab !== 'todo') {
    toast('✓ Збережено');
    show();
    return;
  }
  // Working through the queue: straight on to the next one.
  const next = await api('txns?view=todo');
  state.todo = next.total;
  const following = next.items.find((t) => t.id !== txnId);
  toast(following ? `✓ Розподілено. Ще ${next.total}` : '✓ Усе розподілено');
  state.stack = following ? [{ kind: 'txn', id: following.id }] : [];
  show();
}

// --- start ------------------------------------------------------------------

tg('web_app_ready');
tg('web_app_expand');
if (!initData) {
  document.getElementById('view').replaceChildren(
    h('div', { class: 'empty' }, h('p', null, 'Відкрийте Калиту з чату з ботом: кнопка меню або /app')));
} else {
  show();
}
