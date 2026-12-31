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
  if (type === 'qr_text_received' && scanned && data && data.data) scanned(data.data);
  if (type === 'scan_qr_popup_closed') scanned = null;
  if (type === 'theme_changed' && data && data.theme_params) {
    applyTheme(remember('kalyta.theme', JSON.stringify(data.theme_params)));
  }
}

window.Telegram = window.Telegram || {};
window.Telegram.WebView = { receiveEvent: onTelegramEvent };
// The names the native clients really call: iOS uses the second one.
window.TelegramGameProxy_receiveEvent = onTelegramEvent;
window.TelegramGameProxy = { receiveEvent: onTelegramEvent };
window.addEventListener('message', (event) => {
  if (event.origin !== TG_WEB) return;
  try {
    const message = JSON.parse(event.data);
    onTelegramEvent(message.eventType, message.eventData);
  } catch (_) { /* not ours */ }
});

let scanned = null; // what to do with the next QR code the client reads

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

// A collapsible that stays as the owner left it when the screen is drawn again;
// "store" is where that is remembered.
function fold(store, key, label, openByDefault, ...kids) {
  const opened = store[key] === undefined ? openByDefault : store[key];
  const details = h('details', { open: opened },
    h('summary', { onclick: () => { store[key] = !details.open; } }, label), kids);
  return details;
}

const number = new Intl.NumberFormat('uk-UA', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

function money(kop, sign) {
  const text = number.format(Math.abs(kop) / 100) + '\u00a0₴';
  if (kop < 0) return '−' + text;
  return sign && kop > 0 ? '+' + text : text;
}

// The day alone, or the moment: with the year too, unless it is this very month.
function when(seconds, dayOnly) {
  const at = new Date(seconds * 1000);
  const long = monthOf(at) === thisMonth() ? undefined : 'numeric';
  return at.toLocaleString('uk-UA', {
    timeZone: 'Europe/Kyiv',
    day: '2-digit',
    month: '2-digit',
    year: dayOnly ? '2-digit' : long,
    hour: dayOnly ? undefined : '2-digit',
    minute: dayOnly ? undefined : '2-digit',
  });
}

function thisMonth() {
  return monthOf(new Date());
}

function monthOf(date) {
  const parts = new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Kyiv', year: 'numeric', month: '2-digit' })
    .formatToParts(date);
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
  const file = body instanceof Blob;
  if (body) headers['Content-Type'] = file ? body.type : 'application/json';
  const response = await fetch('/api/' + path, {
    method: body ? 'POST' : 'GET',
    headers,
    body: file ? body : body ? JSON.stringify(body) : undefined,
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
  period: 'current', // of the deduction screen
  folds: {}, // collapsibles of the deduction screen
  scroll: 0, // of the tab, to return to after looking at an operation
};
let generation = 0;
let shown = null; // the screen or tab on display
let depth = 0; // of the stack then: tells going in from coming back

function open(screen) {
  (state.stack[state.stack.length - 1] || state).scroll = window.scrollY;
  state.stack.push(screen);
  show();
}

function back() {
  if (!state.stack.length) return;
  state.stack.pop();
  show((state.stack[state.stack.length - 1] || state).scroll);
}

// Telegram turns the web view's own back gesture off, so a swipe from the left
// edge is recognised here. Listeners are passive: scrolling is never held up.
const EDGE = 30;
const SWIPE = 70;
let swipe = null;
document.addEventListener('touchstart', (e) => {
  const touch = e.touches[0];
  swipe = e.touches.length === 1 && state.stack.length && touch.clientX <= EDGE
    ? { x: touch.clientX, y: touch.clientY } : null;
}, { passive: true });
document.addEventListener('touchmove', (e) => {
  if (!swipe) return;
  const dx = e.touches[0].clientX - swipe.x;
  const dy = Math.abs(e.touches[0].clientY - swipe.y);
  if (e.touches.length > 1 || (dy > 20 && dy > dx)) swipe = null; // zooming or scrolling
}, { passive: true });
document.addEventListener('touchcancel', () => { swipe = null; }, { passive: true });
document.addEventListener('touchend', (e) => {
  if (!swipe) return;
  const touch = e.changedTouches[0];
  const dx = touch.clientX - swipe.x;
  const dy = Math.abs(touch.clientY - swipe.y);
  swipe = null;
  if (dx < SWIPE || dx < 2 * dy) return;
  if (document.activeElement) document.activeElement.blur(); // keeps a typed comment
  back();
}, { passive: true });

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
  const title = h('span', { class: 'title' });
  const bar = top
    ? [h('header', { class: 'navbar' }, h('button', { class: 'back', onclick: back }, '‹ Назад'), title)]
    : [];
  // The old content stays until the new one is here, so nothing blinks; it does
  // not take taps meanwhile. Only a slow move to another screen says so.
  const key = top || state.tab;
  view.classList.add('busy');
  const slow = key === shown ? 0 : setTimeout(() => {
    if (mine === generation) view.replaceChildren(...bar, h('p', { class: 'muted center' }, 'Завантаження…'));
  }, 300);
  let node;
  try {
    node = top ? await SCREENS[top.kind](top) : await TAB_VIEWS[state.tab]();
  } catch (error) {
    node = failure(error);
  }
  clearTimeout(slow);
  if (mine !== generation) return; // the owner moved on meanwhile
  view.classList.remove('busy');
  if (key !== shown) node.classList.add(state.stack.length > depth ? 'enter' : state.stack.length < depth ? 'return' : 'appear');
  shown = key;
  depth = state.stack.length;
  view.replaceChildren(...bar, node);
  renderTabs();
  window.scrollTo(0, scroll);
  const focus = top && top.scroll === undefined && node.querySelector('.focus');
  if (focus) focus.scrollIntoView({ block: 'center' });
  if (top) titleOnScroll(node, title);
}

// As in iOS: the bar takes over the screen's heading once that is scrolled away.
let headings = null;
function titleOnScroll(node, title) {
  if (headings) headings.disconnect();
  const heading = node.querySelector('.hero .desc');
  if (!heading) return;
  title.textContent = heading.textContent;
  headings = new IntersectionObserver(([entry]) => {
    title.classList.toggle('shown', !entry.isIntersecting);
  }, { rootMargin: '-44px 0px 0px 0px' });
  headings.observe(heading);
}

function failure(error) {
  const message = error instanceof ApiError ? error.message : 'Немає зв\u2019язку з сервером';
  return h('div', { class: 'empty' }, h('p', null, message),
    h('button', { class: 'chip', onclick: () => show() }, 'Спробувати ще'));
}

// --- lists ------------------------------------------------------------------

function txnList(items, focus) {
  return h('div', { class: 'list' }, items.map((t) => h('button', {
    class: 'row' + (t.id === focus ? ' picked focus' : ''),
    onclick: () => open({ kind: 'txn', id: t.id }),
  },
  h('span', { class: 'dot' + (t.status === 'balanced' || t.status === 'cancelled' ? ' done' : '') }),
  h('span', { class: 'main' },
    h('div', { class: 'title' }, t.description),
    h('div', { class: 'sub' }, `${when(t.time)} · ${t.account}`, summary(t) ? ` · ${summary(t)}` : '')),
  h('span', { class: 'amount ' + (t.amount > 0 ? 'plus' : 'minus') },
    t.status === 'cancelled' ? h('s', null, money(t.amount, true)) : money(t.amount, true), marks(t)))));
}

// At a glance: split into parts, has a comment. The line below the title says
// it too, but is cut on a narrow screen.
function marks(t) {
  const parts = t.allocations.length;
  const noted = t.note || t.allocations.some((a) => a.note);
  if (parts < 2 && !noted && !t.bought.length) return null;
  return h('div', { class: 'marks' },
    parts > 1 ? h('span', { title: `Частин: ${parts}`, 'aria-label': `Частин: ${parts}` }, `✂️ ${parts}`) : null,
    noted ? h('span', { title: 'Є коментар', 'aria-label': 'Є коментар' }, '📝') : null,
    t.bought.length ? h('span', { title: 'Є чек', 'aria-label': 'Є чек' }, '🧾') : null);
}

function byDay(items, list = txnList) {
  const days = [];
  for (const t of items) {
    const label = new Date(t.time * 1000).toLocaleDateString('uk-UA', {
      timeZone: 'Europe/Kyiv', weekday: 'short', day: 'numeric', month: 'long', year: 'numeric',
    });
    if (!days.length || days[days.length - 1].label !== label) days.push({ label, items: [] });
    days[days.length - 1].items.push(t);
  }
  return days.map((d) => [h('h2', null, d.label), list(d.items)]);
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
    return [t.note && `📝 ${t.note}`, t.comment && `💬 ${t.comment}`, bought(t)].filter(Boolean).join(' · ');
  }
  return [t.allocations
    .map((a) => (a.settlement ? '👤 ' : '') + a.label + (a.note ? ` (${a.note})` : '')).join(', '), bought(t)]
    .filter(Boolean).join(' · ');
}

function bought(t) {
  return t.bought.length ? `🧾 ${t.bought.join(', ')}` : '';
}

// --- tabs -------------------------------------------------------------------

const TAB_VIEWS = {
  async todo() {
    const data = await api('txns?view=todo');
    state.todo = data.total;
    const stale = data.stale || data.hidden !== null
      ? h('div', { class: 'center' }, data.stale ? [
        h('p', { class: 'muted small' }, `Старіших за ${data.days} днів без розподілу: ${data.stale}. Про них не нагадую, розподіляти їх не обов\u2019язково.`),
        h('button', { class: 'chip', onclick: () => showOpen() }, 'Переглянути за місяцями')] : null,
        hideStale(data))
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
    const funds = h('div', { class: 'list' }, data.funds.map((f) => h('button', {
      class: 'row',
      onclick: () => open({ kind: 'fund', id: f.id }),
    },
      h('span', { class: 'main' }, h('div', { class: 'title' }, (f.emergency ? '🛟 ' : '') + f.name)),
      h('span', { class: 'amount' }, money(f.balance)))));
    const parts = [askForm((q) => open({ kind: 'ask', q })), data.asked ? h('div', { class: 'chips card-gap' },
      h('button', { class: 'chip tag', onclick: () => open({ kind: 'ask' }) }, '💬 До розмови ›')) : null];
    if (data.todo) {
      parts.push(h('button', { class: 'primary', onclick: () => selectTab('todo') }, `Чекають розподілу: ${data.todo}`));
    }
    parts.push(h('h2', null, 'Фонди'), funds);
    const cash = h('button', { class: 'row', onclick: () => open({ kind: 'wallet' }) },
      h('span', { class: 'main' }, h('div', { class: 'title' }, '💵 Гаманець'),
        h('div', { class: 'sub' }, data.cash === null ? 'вести облік готівки' : 'має бути готівкою, входить в «Особисті»')),
      data.cash === null ? null : h('span', { class: 'amount' }, money(data.cash)));
    if (data.cash !== null) parts.push(h('h2', null, 'Готівка'), h('div', { class: 'list' }, cash));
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
    parts.push(h('h2', null, 'Дані'), h('div', { class: 'list' },
      data.cash === null ? cash : null,
      h('button', { class: 'row', onclick: () => open({ kind: 'categories' }) },
        h('span', { class: 'main' }, h('div', { class: 'title' }, 'Категорії'),
          h('div', { class: 'sub' }, 'перейменувати, об\u2019єднати, видалити'))),
      h('button', { class: 'row', onclick: () => open({ kind: 'receipts' }) },
        h('span', { class: 'main' }, h('div', { class: 'title' }, '🧾 Чеки'),
          h('div', { class: 'sub' }, 'додати, знайти, файли чеків'))),
      importRow(data.import)),
    h('h2', null, 'Калита'), h('div', { class: 'list' }, h('button', { class: 'row', onclick: () => open({ kind: 'changes' }) },
      h('span', { class: 'main' }, h('div', { class: 'title' }, 'Що нового'),
        h('div', { class: 'sub' }, `версія ${data.version}`)))));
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
          return h('button', {
            class: 'bar ' + kind,
            onclick: () => open({ kind: 'category', month: state.month, of: kind, id: r.id }),
          },
            h('div', { class: 'label' }, h('span', null, r.name), h('span', null, `${money(r.total)} ›`)),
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
    return txnScreen(data, screen);
  },

  async person(screen) {
    const data = await api('people/' + screen.id);
    const s = data.settlement;
    const status = s.balance > 0 ? `Ви винні ${money(s.balance)}`
      : s.balance < 0 ? `Винні вам ${money(-s.balance)}` : 'Розрахувалися ✓';
    return h('div', null,
      h('div', { class: 'hero' }, h('div', { class: 'desc' }, '👤 ' + s.person), h('div', { class: 'amount' }, status)),
      h('h2', null, 'Історія'),
      data.events.length ? h('div', { class: 'list' }, data.events.map((e) => h(e.txn_id ? 'button' : 'div', {
        class: 'row', onclick: e.txn_id ? () => open({ kind: 'txn', id: e.txn_id }) : null,
      },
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

// The list of operations opened at one of them; "back" returns to that operation.
SCREENS.statement = async (screen) => {
  const newer = screen.newer || 20;
  const older = screen.older || 20;
  const s = await api(`txns/${screen.id}/around?newer=${newer}&older=${older}`);
  const more = async (part) => {
    // What is on screen stays put, also when rows are added above it.
    const page = document.documentElement;
    const below = page.scrollHeight - window.scrollY;
    screen.scroll = window.scrollY;
    Object.assign(screen, part);
    await show(window.scrollY);
    if (part.newer) window.scrollTo(0, page.scrollHeight - below);
  };
  return h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, 'Виписка')),
    s.newer ? h('button', { class: 'primary', onclick: () => more({ newer: newer + 50 }) }, `Новіші (${s.newer})`) : null,
    byDay(s.items, (items) => txnList(items, s.focus)),
    s.older ? h('button', { class: 'primary', onclick: () => more({ older: older + 50 }) }, `Старіші (${s.older})`) : null);
};

SCREENS.category = async (screen) => {
  const params = new URLSearchParams({ month: screen.month, kind: screen.of });
  if (screen.id) params.set('id', screen.id);
  const c = await api('month/category?' + params);
  return h('div', null,
    h('div', { class: 'hero' },
      h('div', { class: 'desc' }, c.name),
      h('div', { class: 'amount' }, money(c.total)),
      h('div', { class: 'muted small' }, c.month)),
    h('p', { class: 'muted small center' }, 'Відкрийте операцію, щоб змінити її категорію.'),
    c.entries.length ? byDay(c.entries, (items) => h('div', { class: 'list' }, items.map((e) => h('button', {
      class: 'row',
      onclick: () => open({ kind: 'txn', id: e.txn_id, part: e.part }),
    },
    h('span', { class: 'main' }, h('div', { class: 'title' }, e.description || 'Без назви'),
      e.note ? h('div', { class: 'sub' }, e.note) : null),
    h('span', { class: 'amount' }, money(Math.abs(e.amount))))))) : h('p', { class: 'empty' }, 'Тут уже нічого немає'));
};

SCREENS.fund = async (screen) => {
  const limit = screen.limit || 100;
  const f = await api(`funds/${screen.id}?limit=${limit}`);
  const row = (e) => {
    const sub = [
      e.undecided ? 'не розподілено' : e.category,
      e.note,
      e.top_ups ? `ще на банки ${money(-e.top_ups)}` : null,
    ].filter(Boolean).join(' · ');
    return h(e.txn_id ? 'button' : 'div', {
      class: 'row', onclick: e.txn_id ? () => open({ kind: 'txn', id: e.txn_id }) : null,
    },
    h('span', { class: 'main' }, h('div', { class: 'title' }, e.what || 'Без назви'), sub ? h('div', { class: 'sub' }, sub) : null),
    h('span', { class: 'amount ' + (e.amount > 0 ? 'plus' : '') }, money(e.amount, true)));
  };
  return h('div', null,
    h('div', { class: 'hero' },
      h('div', { class: 'desc' }, (f.emergency ? '🛟 ' : '') + f.name),
      h('div', { class: 'amount' }, money(f.balance)),
      h('div', { class: 'muted small' }, `Цього місяця: надійшло ${money(f.month.in)}, пішло ${money(-f.month.out)}`)),
    f.events.length ? byDay(f.events, (items) => h('div', { class: 'list' }, items.map(row)))
      : h('p', { class: 'empty' }, 'Ще нічого не було'),
    f.total > f.events.length ? h('button', {
      class: 'primary',
      onclick: () => { screen.limit = limit + 100; show(window.scrollY); },
    }, `Показати ще (${f.events.length} з ${f.total})`)
      : f.opening ? h('p', { class: 'muted small' }, `До першої операції на рахунках фонду було ${money(f.opening)}`) : null);
};

// --- categories ---------------------------------------------------------------

SCREENS.categories = async () => {
  const { items } = await api('categories');
  const list = (income) => h('div', { class: 'list' }, items.filter((c) => c.income === income).map((c) => h('button', {
    class: 'row', onclick: () => open({ kind: 'category_edit', id: c.id }),
  }, h('span', { class: 'main' }, h('div', { class: 'title' }, c.name)),
  h('span', { class: 'amount muted' }, c.used || '—'))));
  return h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, 'Категорії')),
    h('h2', null, 'Витрати'), list(false), h('h2', null, 'Доходи'), list(true),
    h('p', { class: 'muted small' }, 'Праворуч — скільки записів під категорією. Нова з\u2019являється, коли пишете невідомий #хештег у розподілі.'));
};

SCREENS.category_edit = async (screen) => {
  const { items } = await api('categories');
  const c = items.find((item) => item.id === screen.id);
  if (!c) return h('p', { class: 'empty' }, 'Такої категорії вже немає');
  const change = (body, done) => async () => {
    await api(`categories/${c.id}`, body());
    haptic('success');
    toast(done);
    back();
  };
  const name = h('input', { value: c.name, maxlength: 100, 'aria-label': 'Назва' });
  const rename = asksTwice('Перейменувати', () => `Точно «${name.value.trim()}»?`,
    change(() => ({ name: name.value }), '✓ Перейменовано'));
  name.addEventListener('input', rename.calm);
  const into = h('select', { 'aria-label': 'Об\u2019єднати з' }, items.filter((o) => o.income === c.income && o.id !== c.id)
    .map((o) => h('option', { value: o.id }, o.name)));
  const merge = asksTwice('Об\u2019єднати', () => `Перенести все до «${into.selectedOptions[0].textContent}»?`,
    change(() => ({ merge: Number(into.value) }), '✓ Об\u2019єднано'));
  into.addEventListener('change', merge.calm);
  return h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, c.name),
      h('div', { class: 'muted small' }, `${c.income ? 'Дохід' : 'Витрата'} · записів: ${c.used}`)),
    h('h2', null, 'Назва'), h('div', { class: 'card form' }, name, rename),
    c.deduction ? h('p', { class: 'muted small' }, 'За цією категорією рахуються сплати відрахування, тому її можна лише перейменувати.') : [
      into.options.length ? [h('h2', null, 'Об\u2019єднати з іншою'), h('div', { class: 'card form' }, into, merge,
        h('p', { class: 'muted small' }, 'Усі записи перейдуть до вибраної категорії, а ця зникне. Повернути розділення не вийде.'))] : null,
      h('h2', null, 'Видалити'), h('div', { class: 'card form' },
        asksTwice('Видалити категорію', () => (c.used ? `Записів без категорії стане: ${c.used}. Видалити?` : 'Точно видалити?'),
          change(() => ({ delete: true }), '✓ Видалено')))]);
};

// --- cash ---------------------------------------------------------------------

function cashForm(label, fields, action) {
  const error = h('div', { class: 'error', hidden: true });
  const send = h('button', {
    class: 'primary',
    onclick: async () => {
      send.disabled = true;
      error.hidden = true;
      try {
        await action();
      } catch (e) {
        haptic('error');
        error.textContent = '⚠️ ' + e.message;
        error.hidden = false;
      }
      send.disabled = false;
    },
  }, label);
  return h('div', { class: 'card form' }, fields, send, error);
}

const amountInput = () => h('input', { inputmode: 'decimal', placeholder: '0,00', maxlength: 15 });

SCREENS.wallet = async (screen) => {
  const limit = screen.limit || 100;
  const w = await api('wallet?limit=' + limit);
  // A new entry waits for its fund and category right away.
  const write = async (body, same) => {
    const { txn } = await api('wallet', body);
    haptic('success');
    if (txn) open({ kind: 'txn', id: txn });
    else {
      toast(same);
      show();
    }
  };
  if (!w.on) {
    const amount = amountInput();
    return h('div', null,
      h('div', { class: 'hero' }, h('div', { class: 'desc' }, '💵 Гаманець')),
      h('p', { class: 'muted' }, 'Облік готівки поруч із карткою. Зняли гроші в банкоматі — вони переходять у гаманець, а не у витрати. Готівкові покупки й надходження записуєте самі та розподіляєте, як звичайні платежі.'),
      cashForm('Почати', h('label', null, 'Скільки готівки зараз', amount),
        () => write({ open: amount.value }, '✓ Гаманець відкрито')),
      h('p', { class: 'muted small' }, 'Рахуйте лише свої гроші: сума додасться до фонду «Особисті». Дохід чи десятину вона не змінить.'));
  }
  let way = 'spent';
  const amount = amountInput();
  const what = h('input', { maxlength: 100, placeholder: 'кава, ринок, від кого…' });
  const day = h('input', { type: 'date', value: isoDay(Date.now() / 1000), min: isoDay(w.since), max: isoDay(Date.now() / 1000) });
  const ways = [['spent', 'Витратили'], ['received', 'Отримали']].map(([id, label]) => h('button', {
    class: 'chip' + (id === way ? ' on' : ''),
    'aria-pressed': String(id === way),
    onclick: (e) => {
      way = id;
      for (const b of ways) {
        b.classList.toggle('on', b === e.currentTarget);
        b.setAttribute('aria-pressed', String(b === e.currentTarget));
      }
    },
  }, label));
  const real = amountInput();
  return h('div', null,
    h('div', { class: 'hero' },
      h('div', { class: 'desc' }, '💵 Гаманець'),
      h('div', { class: 'amount' }, money(w.balance)),
      h('div', { class: 'muted small' }, `Стільки має бути готівкою. Облік з ${when(w.since, true)}.`)),
    w.balance < 0 ? h('p', { class: 'small danger' }, 'Менше нуля: якесь надходження не записано. Звірте готівку нижче.') : null,
    h('h2', null, 'Новий запис'),
    cashForm('Записати', [
      h('div', { class: 'chips card-gap' }, ways),
      h('label', null, 'Сума', amount), h('label', null, 'На що чи від кого', what), h('label', null, 'Коли', day),
    ], () => write({ [way]: amount.value, what: what.value, date: day.value })),
    fold(state.folds, 'count', 'Звірити: скільки є насправді', false,
      cashForm('Звірити', h('label', null, 'Перерахували готівку', real),
        () => write({ count: real.value }, '✓ Усе збігається')),
      h('p', { class: 'muted small' }, 'Якщо сума інша, різниця стане записом «Звірка готівки», і ви скажете, що це було.')),
    h('h2', null, 'Записи'),
    w.items.length ? byDay(w.items) : h('p', { class: 'muted' }, 'Ще нічого немає. Зняття з картки позначають у самому платежі: «Це зняття готівки».'),
    w.total > w.items.length ? h('button', {
      class: 'primary',
      onclick: () => { screen.limit = limit + 100; show(window.scrollY); },
    }, `Показати ще (${w.items.length} з ${w.total})`) : null,
    w.total ? null : h('div', { class: 'card form' }, asksTwice('Вимкнути гаманець', () => 'Точно вимкнути?', async () => {
      await api('wallet', { close: true });
      toast('✓ Гаманець вимкнено');
      back();
    })));
};

// In an operation: it is a withdrawal or a deposit, it is not after all, or drop an entry.
function cashActions(data) {
  const t = data.txn;
  const { role, sure } = data.cash;
  if (!role) return null;
  const send = (on, done) => async () => {
    const { txn } = await api(`txns/${t.id}/cash`, { on });
    haptic('success');
    toast(done);
    if (txn === t.id) show();
    else back(); // what was on screen is gone
  };
  if (role === 'can_link') {
    const label = t.amount < 0 ? '💵 Це зняття готівки' : '💵 Це готівка з гаманця';
    const question = () => (t.amount < 0 ? 'Точно перенести в гаманець?' : 'Точно взяти з гаманця?');
    const button = asksTwice(label, question, send(true, '✓ Гаманець оновлено'));
    if (!sure) button.className = 'chip';
    return h('div', { class: 'card-gap' }, button);
  }
  const undo = role === 'entry'
    ? asksTwice('Видалити запис', () => 'Точно видалити?', send(false, '✓ Запис видалено'))
    : asksTwice('Це не готівка: скасувати переказ', () => 'Точно скасувати?', send(false, '✓ Скасовано, розподіліть платіж'));
  undo.className = 'chip';
  return h('div', { class: 'card-gap' }, undo);
}

// --- questions ----------------------------------------------------------------

const EXAMPLES = ['Скільки я витратив цього місяця?', 'Найбільші покупки минулого місяця', 'Хто мені винен?', 'На що пішли гроші минулого тижня?'];

function askForm(send, placeholder = 'Спитай Калиту…') {
  const q = h('input', {
    type: 'search', placeholder, 'aria-label': 'Спитай Калиту', maxlength: 300, enterkeyhint: 'send',
  });
  return h('form', { class: 'ask', onsubmit: (e) => {
    e.preventDefault();
    const text = q.value.trim();
    if (!text) return;
    q.value = '';
    q.blur();
    send(text);
  } }, q, h('button', { class: 'primary', 'aria-label': 'Спитати' }, '➤'));
}

function answerBubble(turn) {
  if (turn.error) return h('div', { class: 'bubble danger' }, '⚠️ ' + turn.error);
  const a = turn.answer;
  if (!a) {
    return h('div', { class: 'bubble thinking', role: 'status', 'aria-label': 'Калита думає' },
      h('span', { class: 'dots' }, h('i'), h('i'), h('i')),
      turn.slow ? h('div', { class: 'muted small' }, 'Питаю модель на вашому комп\u2019ютері. Можна вийти: відповідь чекатиме тут.') : null);
  }
  return h('div', { class: 'bubble' },
    h('div', { class: 'said' }, a.title),
    a.amount === null ? null : h('div', { class: 'total' }, money(a.amount)),
    a.period ? h('div', { class: 'muted small' }, a.period) : null,
    a.lines.length ? h('div', { class: 'lines' }, a.lines.map((l) => h(l.txn_id ? 'button' : 'div', {
      class: 'row', onclick: l.txn_id ? () => open({ kind: 'txn', id: l.txn_id }) : null,
    },
    h('span', { class: 'main' }, h('div', { class: 'title wrap' }, l.label), l.sub ? h('div', { class: 'sub' }, l.sub) : null),
    h('span', { class: 'amount' }, money(l.amount))))) : null,
    a.notes.map((note) => h('p', { class: 'muted small' }, note)));
}

// The conversation is kept by the server: it goes on answering when the app is closed.
SCREENS.ask = async (screen) => {
  const { chat } = await api('ask');
  const log = h('div', { class: 'chat' });
  const tools = h('div', { class: 'chips' });
  const root = h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, 'Спитай Калиту')), log, tools,
    h('div', { class: 'askbar' }, askForm((text) => send(text), 'Запитання…')));
  const waiting = (t) => !t.answer && !t.error;
  let polling = false;

  function draw() {
    log.replaceChildren(...chat.map((t) => h('div', { class: 'turn' },
      h('div', { class: 'bubble mine' }, t.question), answerBubble(t))));
    if (!chat.length) log.append(h('p', { class: 'muted center' }, 'Питайте про витрати, доходи, баланси й борги. Наприклад:'));
    tools.replaceChildren(...(chat.length
      ? [h('button', { class: 'chip tag', onclick: clear }, 'Почати спочатку')]
      : EXAMPLES.map((text) => h('button', { class: 'chip tag', onclick: () => send(text) }, text))));
  }
  const toLatest = () => { if (log.lastElementChild) log.lastElementChild.scrollIntoView({ block: 'start' }); };

  async function clear() {
    try {
      await api('ask', { clear: true });
      chat.length = 0;
      draw();
    } catch (e) { toast('⚠️ ' + e.message); }
  }
  async function send(text) {
    const turn = { question: text, answer: null, error: null };
    chat.push(turn);
    draw();
    toLatest();
    try {
      Object.assign(turn, await api('ask', { question: text }));
    } catch (e) {
      turn.error = e instanceof ApiError ? e.message : 'Немає зв\u2019язку з сервером';
    }
    turn.slow = waiting(turn);
    if (!root.isConnected) return;
    draw();
    toLatest();
    poll();
  }
  async function poll() {
    if (polling) return;
    polling = true;
    while (root.isConnected && chat.some((t) => t.id && waiting(t))) {
      await new Promise((resolve) => { setTimeout(resolve, 1500); });
      if (!root.isConnected) break;
      try {
        const now = new Map((await api('ask')).chat.map((t) => [t.id, t]));
        const ready = chat.filter((t) => t.id && waiting(t) && !(now.has(t.id) && waiting(now.get(t.id))));
        for (const t of ready) Object.assign(t, now.get(t.id) || { error: 'Відповідь загубилася: сервер перезапускався.' });
        if (ready.length) draw();
        if (ready.includes(chat[chat.length - 1])) toLatest();
      } catch (_) { /* offline for a moment */ }
    }
    polling = false;
  }

  for (const t of chat) t.slow = waiting(t);
  draw();
  const first = screen.scroll === undefined;
  const asked = screen.q;
  screen.q = null; // coming back from an operation must not ask again
  setTimeout(() => { // once the screen is on display
    if (asked) send(asked);
    else {
      if (first) toLatest();
      poll();
    }
  }, 0);
  return root;
};

// --- receipts -----------------------------------------------------------------

const PHOTO_SIDE = 2600;
const PHOTO_BYTES = 900 * 1024; // a proxy in front of the server often takes 1 MB at most

// Smaller and grey: enough to read, quick to send from a phone.
async function shrink(file) {
  if (file.type === 'application/pdf' || /\.pdf$/i.test(file.name)) {
    if (file.size > PHOTO_BYTES) throw new Error('Завеликий PDF: надішліть його боту');
    return file;
  }
  const url = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error('Фото не відкривається'));
    reader.readAsDataURL(file);
  });
  const image = new Image();
  image.src = url;
  try { await image.decode(); } catch (_) {
    // A format this phone does not know, but the server may: QOI, HEIC, AVIF.
    if (!/\.(qoi|heic|heif|avif)$/i.test(file.name)) throw new Error('Фото не відкривається');
    if (file.size > PHOTO_BYTES) throw new Error('Завеликий файл: надішліть його боту');
    return file;
  }
  let side = Math.min(PHOTO_SIDE, Math.max(image.naturalWidth, image.naturalHeight));
  for (;;) {
    const scale = side / Math.max(image.naturalWidth, image.naturalHeight);
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(image.naturalWidth * scale);
    canvas.height = Math.round(image.naturalHeight * scale);
    const context = canvas.getContext('2d');
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    for (const quality of [0.85, 0.7, 0.55]) {
      const blob = await new Promise((resolve) => { canvas.toBlob(resolve, 'image/jpeg', quality); });
      if (!blob) throw new Error('Фото не відкривається');
      if (blob.size <= PHOTO_BYTES) return blob;
    }
    side = Math.round(side * 0.8);
  }
}

// The heading of a payment or a receipt, with a button to call it otherwise.
// "original" is the name before that: null when it was not changed, '' when unknown.
function renamable({ name, original, path, icon = '', fallback }) {
  const box = h('div', { class: 'renamable' });
  const heading = h('span', { class: 'desc' }); // always the same one: titleOnScroll watches it
  const draw = () => {
    heading.textContent = icon + (name || fallback);
    box.replaceChildren(
      h('div', { class: 'title' }, heading,
        h('button', { class: 'rename', 'aria-label': 'Змінити назву', onclick: edit }, '✏️')),
      original ? h('div', { class: 'muted small' }, `Початкова назва: ${original}`) : '');
    const bar = document.querySelector('.navbar .title');
    if (bar && box.isConnected) bar.textContent = heading.textContent;
  };
  function edit() {
    const input = h('input', { value: name || '', maxlength: 100, enterkeyhint: 'done', 'aria-label': 'Нова назва' });
    const send = async (value) => {
      for (const b of box.querySelectorAll('button')) b.disabled = true;
      try {
        ({ name, original } = await api(path, { name: value }));
        haptic('success');
        toast('✓ Назву змінено');
        draw();
      } catch (e) {
        haptic('error');
        toast('⚠️ ' + e.message);
        for (const b of box.querySelectorAll('button')) b.disabled = false;
      }
    };
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') send(input.value); });
    box.replaceChildren(input, h('div', { class: 'chips' },
      h('button', { class: 'chip on', onclick: () => send(input.value) }, 'Зберегти назву'),
      original === null ? '' : h('button', { class: 'chip', onclick: () => send('') }, original ? `Повернути «${original}»` : 'Повернути як було'),
      h('button', { class: 'chip', onclick: draw }, 'Скасувати')));
    input.focus();
  }
  draw();
  return box;
}

// Since when a photo is being chosen or sent; the page is not drawn anew meanwhile.
let picking = 0;

// Buttons to photograph a receipt (or choose a photo or a PDF) and to scan its QR code.
// "query" says what it belongs to: a payment, a receipt already here, or nothing yet.
function receiptButtons(query, { txn, receipt: of, scan = true, label = '📷 Фото чи PDF', reopen = false, scanLabel = '🔳 QR-код', onlyScan = false } = {}) {
  const input = h('input', { type: 'file', accept: 'image/*,application/pdf,.qoi', hidden: true });
  const photo = h('button', { class: 'chip', onclick: () => { picking = Date.now(); input.click(); } }, label);
  input.addEventListener('cancel', () => { picking = 0; });
  const show_ = (id, scanned_) => {
    const top = state.stack[state.stack.length - 1];
    if (reopen) show();
    else if (scanned_ && top && top.kind === 'receipt') { // the next one in place of the last
      state.stack[state.stack.length - 1] = { kind: 'receipt', id, scanned: true };
      show();
    } else open({ kind: 'receipt', id, scanned: scanned_ });
  };
  input.addEventListener('change', async () => {
    const file = input.files[0];
    picking = 0;
    if (!file) return;
    picking = Date.now();
    photo.disabled = true;
    photo.textContent = 'Надсилаю…';
    try {
      const { receipt } = await api('receipts/photo' + query, await shrink(file));
      picking = 0;
      show_(receipt);
    } catch (e) {
      haptic('error');
      toast('⚠️ ' + (e instanceof TypeError ? 'Немає зв\u2019язку з сервером' : e.message));
    }
    picking = 0;
    input.value = '';
    photo.disabled = false;
    photo.textContent = label;
  });
  const code = scan ? h('button', {
    class: 'chip',
    onclick: () => {
      scanned = async (text) => {
        scanned = null;
        tg('web_app_close_scan_qr_popup');
        try {
          const { receipt, known, status } = await api('receipts/qr', { text, txn, receipt: of });
          haptic('success');
          if (!of && !txn) {
            toast(!known ? '➕ Новий чек, його ще не було'
              : status === 'saved' ? '✓ Цей чек уже є, у платежі' : '✓ Цей чек уже є, ще не збережений');
          }
          show_(receipt, !of && !txn);
        } catch (e) {
          haptic('error');
          toast('⚠️ ' + e.message);
        }
      };
      tg('web_app_open_scan_qr_popup', { text: 'QR-код унизу фіскального чека' });
    },
  }, scanLabel) : null;
  return h('div', { class: 'chips card-gap' }, input, onlyScan ? null : photo, code);
}

const RECEIPT_STATUS = { queued: 'читається…', read: 'чекає перевірки', failed: 'не прочитався' };

// In a payment: what was bought, or the way to add it.
const FILE_KINDS = { jpg: '📷 Фото', png: '📷 Знімок', webp: '📷 Фото', heic: '📷 Фото', avif: '📷 Скан', qoi: '📷 Знімок', pdf: '📄 PDF', xml: '📄 XML', p7s: '🔏 XML з підписом' };
const exactFile = (f) => f.kind === 'xml' || f.kind === 'p7s';
const fileKind = (f) => FILE_KINDS[f.kind] || '📄 Файл';

function fileSize(bytes) {
  const mb = bytes / 1024 / 1024;
  if (mb >= 1000) return `${(mb / 1024).toFixed(1).replace('.', ',')} ГБ`;
  return mb >= 1 ? `${mb.toFixed(1).replace('.', ',')} МБ` : `${Math.max(1, Math.round(bytes / 1024))} КБ`;
}

// The files a receipt was read from, each opening on a screen of its own.
function fileChips(r) {
  return r.files.length ? h('div', { class: 'chips card-gap' }, r.files.map((f) => h('button', {
    class: 'chip', onclick: () => open({ kind: 'file', id: f.id, receipt: r.id }),
  }, `${fileKind(f)} · ${fileSize(f.size)} ›`))) : null;
}

function receiptCard(data) {
  const r = data.receipt;
  const of = data.txn.id;
  const items = r && r.status === 'saved' ? h('div', { class: 'list' }, r.items.map((i) => h('div', { class: 'row' },
    h('span', { class: 'main' }, h('div', { class: 'title wrap' }, i.name), i.quantity ? h('div', { class: 'sub' }, i.quantity) : null),
    h('span', { class: 'amount' }, money(i.amount))))) : null;
  return h('div', null, h('h2', null, 'Чек'), items,
    r ? h('button', { class: 'chip card-gap', onclick: () => open({ kind: 'receipt', id: r.id }) },
      items ? 'Змінити чек ›' : `Чек ${RECEIPT_STATUS[r.status]} ›`) : receiptButtons(`?txn=${of}`, { txn: of }),
    r ? fileChips(r) : null);
}

SCREENS.receipts = async () => {
  const data = await api('receipts');
  const { items, files } = data;
  const root = h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, '🧾 Чеки')),
    h('p', { class: 'muted' }, 'Калита прочитає покупки з фото чи PDF і знайде платіж за сумою та часом. QR-код дає точну суму й час, але без покупок.'),
    receiptButtons(''),
    h('p', { class: 'muted small' }, 'Щоб прочиталося краще: розправте чек, візьміть його цілим у кадр, без тіні. На скані може бути кілька чеків: вони з’являться тут окремо. '
      + (files.keep ? 'Фото читає ваш сервер і зберігає в себе.' : 'Фото читає ваш сервер і одразу видаляє.')),
    items.length ? [h('h2', null, 'Незавершені'), h('div', { class: 'list' }, items.map((r) => h('button', {
      class: 'row', onclick: () => open({ kind: 'receipt', id: r.id }),
    },
    h('span', { class: 'main' }, h('div', { class: 'title' }, r.shop || 'Чек'),
      h('div', { class: 'sub' }, [r.printed_at && when(r.printed_at), RECEIPT_STATUS[r.status]].filter(Boolean).join(' · '))),
    r.total === null ? null : h('span', { class: 'amount' }, money(r.total)))))] : null,
    data.saved ? [h('h2', null, 'Збережені'), h('div', { class: 'list' }, h('button', {
      class: 'row', onclick: () => open({ kind: 'archive' }),
    }, h('span', { class: 'main' }, h('div', { class: 'title' }, 'Усі чеки'), h('div', { class: 'sub' }, 'пошук за магазином і товаром')),
    h('span', { class: 'amount' }, `${data.saved} ›`)))] : null,
    receiptFiles(files));
  follow(root, 'receipts', data, () => { show(window.scrollY); return true; }, 5000);
  return root;
};

// Whether the files stay on the server, and whether they leave the chat then.
function receiptFiles(files) {
  const toggle = (key, title, sub, disabled) => {
    const box = h('input', { type: 'checkbox', checked: files[key], disabled });
    box.addEventListener('change', async () => {
      box.disabled = true;
      try {
        await api('receipts/files', { [key]: box.checked });
        haptic('success');
        show(window.scrollY);
      } catch (e) {
        haptic('error');
        toast('⚠️ ' + e.message);
        box.checked = files[key];
        box.disabled = false;
      }
    });
    return h('label', { class: 'row' + (disabled ? ' off' : '') },
      h('span', { class: 'main' }, h('div', { class: 'title wrap' }, title), h('div', { class: 'sub wrap' }, sub)), box);
  };
  return [h('h2', null, 'Файли чеків'), h('div', { class: 'list' },
    toggle('keep', 'Зберігати файли чеків', files.count ? `на сервері: ${files.count}, ${fileSize(files.size)}` : 'фото, PDF і XML лишатимуться на вашому сервері'),
    toggle('tidy', 'Видаляти з чату надіслані чеки', 'ваше повідомлення зникне, коли чек прочитано, а файл збережено', !files.keep),
    files.trash ? h('button', { class: 'row', onclick: () => open({ kind: 'trash' }) },
      h('span', { class: 'main' }, h('div', { class: 'title' }, '🗑 Кошик')), h('span', { class: 'amount' }, `${files.trash} ›`)) : null)];
}

SCREENS.archive = async (screen) => {
  const s = screen.search || (screen.search = { q: '', month: '', limit: 100 });
  const params = new URLSearchParams({ limit: s.limit });
  if (s.q) params.set('q', s.q);
  if (s.month) params.set('month', s.month);
  const data = await api('receipts/all?' + params);
  const change = () => { screen.search = { q: q.value.trim(), month: month.value, limit: 100 }; show(); };
  const q = h('input', { type: 'search', placeholder: 'Магазин чи товар', value: s.q, enterkeyhint: 'search' });
  q.addEventListener('keydown', (e) => { if (e.key === 'Enter') { q.blur(); change(); } });
  const month = h('select', { 'aria-label': 'Місяць', onchange: change },
    h('option', { value: '' }, 'Усі місяці'),
    data.months.map((m) => h('option', { value: m, selected: m === s.month }, `${monthName(m)} ${m.slice(0, 4)}`)));
  return h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, '🧾 Усі чеки')),
    h('div', { class: 'toolbar' }, q, month),
    data.items.length ? h('div', { class: 'list' }, data.items.map((r) => h('button', {
      class: 'row', onclick: () => open({ kind: 'receipt', id: r.id }),
    },
    h('span', { class: 'main' }, h('div', { class: 'title' }, r.shop),
      h('div', { class: 'sub' }, `${when(r.time)} · позицій: ${r.bought}`)),
    h('span', null, h('div', { class: 'amount' }, money(r.total)),
      r.files ? h('div', { class: 'marks' }, h('span', { title: 'Є файл', 'aria-label': 'Є файл' }, '📎')) : null)))) : h('p', { class: 'empty' }, 'Нічого не знайдено'),
    data.total > data.items.length ? h('button', {
      class: 'primary', onclick: () => { s.limit += 100; show(window.scrollY); },
    }, `Показати ще (${data.items.length} з ${data.total})`) : null);
};

SCREENS.trash = async () => {
  const data = await api('receipts/trash');
  const empty = asksTwice('Очистити кошик', () => 'Видалити все назавжди?', async () => {
    await api('receipts/trash', { empty: true });
    toast('✓ Кошик порожній');
    back();
  });
  empty.className = 'chip card-gap';
  return h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, '🗑 Кошик')),
    data.items.length ? [
      h('p', { class: 'muted small' }, `Файли видалених чеків. Кожен зникне назавжди через ${data.days} днів після видалення.`),
      h('div', { class: 'list' }, data.items.map((f) => h('button', {
        class: 'row', onclick: () => open({ kind: 'file', id: f.id }),
      },
      h('span', { class: 'main' }, h('div', { class: 'title' }, f.name || 'Чек'),
        h('div', { class: 'sub' }, `${fileKind(f)} · ${f.whole ? 'чек видалено' : 'лише файл'} · до ${when(f.until, true)}`)),
      f.total === null ? null : h('span', { class: 'amount' }, money(f.total))))),
      empty] : h('p', { class: 'empty' }, 'Тут порожньо'));
};

SCREENS.file = async (screen) => {
  const f = await api('files/' + screen.id);
  const act = (what) => async () => {
    const answer = await api('files/' + f.id, { do: what, receipt: screen.receipt });
    haptic('success');
    return answer;
  };
  const once = (label, action) => {
    const button = h('button', { class: 'chip', onclick: async () => {
      button.disabled = true;
      try { await action(); } catch (e) { haptic('error'); toast('⚠️ ' + e.message); }
      button.disabled = false;
    } }, label);
    return button;
  };
  const twice = (label, question, what, done) => {
    const button = asksTwice(label, () => question, async () => { await act(what)(); toast(done); back(); });
    button.className = 'chip';
    return button;
  };
  const picture = h('div', { class: 'picture' }, h('p', { class: 'muted center' }, exactFile(f) ? 'XML не показати як зображення: у ньому лише дані чека.' : 'Завантажую…'));
  if (!exactFile(f)) showPicture(picture, f.id);
  return h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, f.name), h('div', { class: 'muted small' }, `${fileKind(f)} · ${fileSize(f.size)}`)),
    f.receipts.length > 1 ? h('p', { class: 'muted small center' }, `На ньому кілька чеків: ${f.receipts.length}`) : null,
    h('div', { class: 'chips card-gap' },
      f.deleted ? once('↩️ Відновити', async () => {
        const { receipt } = await act('restore')();
        toast('✓ Відновлено');
        state.stack.pop();
        open({ kind: 'receipt', id: receipt });
      }) : null,
      once('✈️ Надіслати в чат', async () => { await act('send')(); toast('✓ Надіслано в чат із ботом'); }),
      !f.deleted && !exactFile(f) && screen.receipt ? twice('🔄 Перечитати', 'Замінити позиції прочитаним?', 'read', 'Читаю чек…') : null,
      f.deleted ? twice('Видалити назавжди', 'Точно назавжди?', 'purge', '✓ Файл видалено')
        : twice('🗑 Видалити файл', 'У кошик? Чек залишиться', 'delete', '✓ Файл у кошику')),
    picture);
};

// The page may not load a picture by its address: the server wants the launch data first.
async function showPicture(box, id) {
  try {
    const response = await fetch(`/api/files/${id}/picture`, { headers: { Authorization: 'tma ' + initData }, cache: 'no-store' });
    if (!response.ok) throw new ApiError((await response.json()).error, response.status);
    const url = URL.createObjectURL(await response.blob());
    const image = h('img', { alt: 'Чек', src: url, onclick: () => box.classList.toggle('large') });
    image.addEventListener('load', () => URL.revokeObjectURL(url));
    image.addEventListener('error', () => { box.replaceChildren(h('p', { class: 'muted center' }, 'Не вдалося показати')); });
    box.replaceChildren(image);
  } catch (e) {
    box.replaceChildren(h('p', { class: 'muted center' }, e instanceof ApiError ? e.message : 'Немає зв\u2019язку з сервером'));
  }
}

// Asks for the same data from time to time while the page is open and calls "changed"
// when it is not what is shown: something was read, or a file was sent to the bot.
function follow(root, path, data, changed, every = 3000) {
  let shown = JSON.stringify(data);
  const ask = async () => {
    if (!root.isConnected) return;
    if (!document.hidden && Date.now() - picking > 5 * 60000) {
      try {
        const now = await api(path);
        if (!root.isConnected) return;
        if (picking) { setTimeout(ask, every); return; }
        if (JSON.stringify(now) !== shown) {
          shown = JSON.stringify(now);
          if (changed(now)) return;
        }
      } catch (e) {
        if (e instanceof ApiError && e.status === 404 && root.isConnected) { changed(null); return; }
        /* else offline for a moment */
      }
    }
    setTimeout(ask, every);
  };
  setTimeout(ask, every);
}

// Of the same sum, about the same time: the owner knows whether it is the same paper.
function similarCard(r, similar) {
  if (!similar.length) return null;
  const other = similar[0];
  const answer = (same) => async (event) => {
    for (const b of event.currentTarget.parentNode.children) b.disabled = true;
    try {
      const { receipt } = await api(`receipts/${r.id}/same`, { with: other.id, same });
      haptic('success');
      toast(same ? '✓ Тепер це один чек' : '✓ Це різні чеки');
      state.stack[state.stack.length - 1].id = receipt;
    } catch (e) {
      haptic('error');
      toast('⚠️ ' + e.message);
    }
    show();
  };
  return h('div', { class: 'card card-gap similar' },
    h('div', null, '❓ Схоже на інший чек. Це той самий?'),
    h('div', { class: 'muted small' },
      [other.shop || 'Чек', money(other.total), other.printed_at ? when(other.printed_at) : 'час не прочитався',
        other.status === 'saved' ? 'уже в платежі' : 'не збережений'].join(' · ')),
    other.bought.length ? h('div', { class: 'muted small' }, other.bought.slice(0, 4).join(', ')) : null,
    h('div', { class: 'chips' },
      h('button', { class: 'chip', onclick: answer(true) }, 'Так, об\u2019єднати'),
      h('button', { class: 'chip', onclick: answer(false) }, 'Ні, це різні')));
}

SCREENS.receipt = async (screen) => {
  const data = await api('receipts/' + screen.id);
  const r = data.receipt;
  if (r.id !== screen.id) { // it turned out to be of one that was here
    screen.id = r.id;
    toast('Цей чек уже був: відкрито його');
  }
  const hero = h('div', { class: 'hero' },
    renamable({
      name: r.shop, icon: '🧾 ', fallback: 'Чек', path: `receipts/${r.id}/name`,
      original: r.txn_id && data.payments.length ? data.payments[0].original : r.title && '',
    }),
    r.total === null ? null : h('div', { class: 'amount' }, money(r.total)),
    r.printed_at ? h('div', { class: 'muted small' }, when(r.printed_at)) : null);
  const drop = asksTwice(r.status === 'saved' ? 'Прибрати чек із платежу' : 'Видалити чек', () => 'Точно видалити?', async () => {
    await api('receipts/' + r.id, { delete: true });
    toast(r.files.length ? '✓ Чек видалено, файл у кошику' : '✓ Чек видалено');
    back();
  });
  drop.className = 'chip';
  if (r.status === 'queued') {
    const root = h('div', null, hero, h('p', { class: 'center' }, '⏳ Читаю чек…'),
      h('p', { class: 'muted small center' }, 'Може тривати хвилину-дві. Чекати не обов\u2019язково: він буде в «Огляд» → «Чеки».'), drop);
    follow(root, 'receipts/' + r.id, data, () => { show(); return true; }, 2000);
    return root;
  }
  const form = receiptForm(data);
  const news = h('div', { class: 'news' });
  const next = screen.scanned ? receiptButtons('', { onlyScan: true, scanLabel: '🔳 Сканувати ще один' }) : null;
  const root = h('div', null, hero, next, news, similarCard(r, data.similar), fileChips(r), form, h('div', { class: 'card-gap' }, drop));
  follow(root, 'receipts/' + r.id, data, (now) => {
    const typing = root.contains(document.activeElement) && document.activeElement.tagName === 'INPUT';
    if (!form.touched() && !typing) {
      const gist = (one) => JSON.stringify([one.status, one.total, one.items, one.files, one.error]);
      if (now && gist(now.receipt) !== gist(r)) toast('🔄 Чек оновився');
      show(window.scrollY);
      return true;
    }
    // What is being typed is not to be lost.
    news.replaceChildren(h('button', { class: 'chip', onclick: () => show() },
      now ? '🔄 Чек оновився. Показати нове замість вписаного' : '🗑 Чек видалено'));
    return false;
  });
  return root;
};

const plain = (kop) => (kop < 0 ? '-' : '') + `${Math.floor(Math.abs(kop) / 100)},${String(Math.abs(kop) % 100).padStart(2, '0')}`;

function kopiyky(text) {
  const match = /^([-−]?)(\d{1,9})(?:[.,](\d{1,2}))?$/.exec(text.replace(/\s/g, ''));
  return match ? (match[1] ? -1 : 1) * (Number(match[2]) * 100 + Number((match[3] || '').padEnd(2, '0'))) : null;
}

function receiptForm(data) {
  const r = data.receipt;
  const rows = h('div', { class: 'card form' });
  const sum = h('p', { class: 'small' });
  const error = h('div', { class: 'error', hidden: true });
  let paid = r.txn_id || (data.payments.length === 1 ? data.payments[0].id : null);
  let cash = false;

  const listed = () => [...rows.children].map((row) => row.item());
  const lacking = () => (r.total === null ? 0 : r.total - listed().reduce((all, i) => all + (kopiyky(i.amount) || 0), 0));
  function refresh() {
    const missing = lacking();
    const all = listed().reduce((total, i) => total + (kopiyky(i.amount) || 0), 0);
    sum.className = 'small' + (missing ? ' danger' : '');
    sum.textContent = r.total === null ? `Разом: ${money(all)}`
      : !missing ? `Разом: ${money(all)} ✓`
        : `Разом: ${money(all)} із ${money(r.total)}: ${missing > 0 ? 'бракує' : 'зайві'} ${money(Math.abs(missing))}`;
    save.calm();
    save.disabled = !rows.children.length || !(paid || cash);
  }
  function add(item, focus) {
    const name = h('input', { value: item.name, maxlength: 100, placeholder: 'Що купили', 'aria-label': 'Назва' });
    const amount = h('input', {
      class: 'price', value: item.amount === null ? '' : plain(item.amount),
      inputmode: item.discount || item.amount < 0 ? 'text' : 'decimal', // the number pad of iOS has no minus
      maxlength: 12, placeholder: '0,00', 'aria-label': 'Ціна',
    });
    let quantity = item.quantity || '';
    let typed = null; // reads the fields while the quantity is being changed
    const under = h('div', { class: 'under' });
    const shown = () => under.replaceChildren(
      h('button', { class: 'qty', onclick: edit, 'aria-label': quantity ? `Змінити кількість: ${quantity}` : 'Вказати кількість' },
        quantity ? `${quantity} ✏️` : '＋ кількість чи вага'),
      h('button', { class: 'move', 'aria-label': 'Вище', onclick: () => move(-1) }, '↑'),
      h('button', { class: 'move', 'aria-label': 'Нижче', onclick: () => move(1) }, '↓'));
    function edit() {
      const [count, each] = [quantity.split(' × ')[0], quantity.split(' × ')[1] || ''].map((value, i) => h('input', {
        value: value.replace('.', ','), inputmode: 'decimal', maxlength: 12,
        placeholder: i ? 'ціна за одну' : 'скільки', 'aria-label': i ? 'Ціна за одиницю' : 'Кількість чи вага',
      }));
      const before = quantity;
      const [count0, each0] = [count.value, each.value];
      typed = () => {
        const [a, b] = [count.value.trim(), each.value.trim()];
        if (a === count0 && b === each0) return before;
        if (!a && b) return null; // a price of how many?
        return a && b ? `${a} × ${b}` : a;
      };
      under.replaceChildren(count, h('span', { class: 'muted' }, '×'), each, h('button', {
        class: 'move', 'aria-label': 'Готово', onclick: () => {
          const now = typed();
          if (now === null) { count.focus(); return; }
          quantity = now;
          typed = null;
          shown();
        },
      }, '✓'));
      count.focus();
    }
    function move(by) {
      const other = by < 0 ? row.previousElementSibling : row.nextElementSibling;
      if (!other) return;
      if (by < 0) other.before(row);
      else other.after(row);
    }
    const row = h('div', { class: 'item' }, name, amount, h('button', {
      class: 'remove', 'aria-label': 'Прибрати', onclick: () => { row.remove(); refresh(); },
    }, '✕'), under);
    shown();
    // A discount counts as one even if typed without the minus.
    const minus = () => (item.discount && !/^\s*[-−]/.test(amount.value) ? '-' : '');
    row.item = () => ({ name: name.value.trim(), amount: minus() + amount.value.trim(), quantity: typed ? typed() : quantity });
    amount.addEventListener('input', refresh);
    rows.append(row);
    if (focus) (item.discount ? amount : name).focus();
  }

  async function send(anyway) {
    error.hidden = true;
    const wrong = listed().find((i) => !i.name || kopiyky(i.amount) === null);
    if (wrong) throw new Error(wrong.name ? `Яка ціна: «${wrong.name}»?` : 'Кожній позиції потрібна назва');
    const vague = listed().find((i) => i.quantity === null);
    if (vague) throw new Error(`Скільки: «${vague.name}»?`);
    const { txn } = await api('receipts/' + r.id, { items: listed(), txn: cash ? null : paid, anyway, version: r.version });
    haptic('success');
    toast('✓ Чек збережено');
    // Back to the payment it was opened from, or on to the one it was found for.
    const under = state.stack[state.stack.length - 2];
    state.stack.pop();
    if (under && under.kind === 'txn' && under.id === txn) show(under.scroll);
    else open({ kind: 'txn', id: txn });
  }
  const save = h('button', { class: 'primary' }, 'Зберегти');
  save.calm = () => { save.classList.remove('armed'); save.textContent = 'Зберегти'; };
  save.addEventListener('click', async () => {
    const missing = lacking();
    if (missing && !save.classList.contains('armed')) {
      save.classList.add('armed');
      save.textContent = 'Не сходиться. Зберегти так?';
      return;
    }
    save.disabled = true;
    try {
      await send(Boolean(missing) || undefined);
    } catch (e) {
      haptic('error');
      error.textContent = '⚠️ ' + e.message;
      error.hidden = false;
      save.calm();
      save.disabled = false;
    }
  });

  const choices = [];
  const choose = (button, id) => {
    paid = id;
    cash = id === null;
    for (const b of choices) {
      b.classList.toggle('picked', b === button);
      b.setAttribute('aria-pressed', String(b === button));
    }
    refresh();
  };
  const choice = (id, title, sub) => {
    const button = h('button', {
      class: 'row' + (id !== null && id === paid ? ' picked' : ''),
      'aria-pressed': String(id !== null && id === paid),
      onclick: () => choose(button, id),
    }, h('span', { class: 'main' }, h('div', { class: 'title' }, title), h('div', { class: 'sub' }, sub)));
    choices.push(button);
    return button;
  };
  const where = r.txn_id ? null : [
    h('h2', null, data.payments.length > 1 ? 'Який це платіж' : 'Платіж'),
    data.payments.length || data.cash ? h('div', { class: 'list' },
      data.payments.map((t) => choice(t.id, t.description, `${when(t.time)} · ${t.account}`)),
      data.cash ? choice(null, '💵 Платили готівкою', 'записати покупку в гаманець') : null) : null,
    data.payments.length ? null : h('p', { class: 'muted small' }, r.total === null
      ? 'Сума не прочиталася, тому платіж не знайти. Відкрийте його в «Операціях» і додайте чек там.'
      : `Платежу на ${money(r.total)} біля цього часу немає. Якщо він є, відкрийте його в «Операціях» і додайте чек там.`)];

  for (const item of r.items) add(item);
  if (r.items.some((i) => !i.name)) {
    error.textContent = '⚠️ Позиція без назви: можливо, це зайва ціна, прибрати її?';
    error.hidden = false;
  }
  if (!r.items.length) add({ name: '', amount: r.total });
  const site = r.qr ? h('button', {
    class: 'chip', onclick: () => tg('web_app_open_link', { url: r.qr }),
  }, 'Чек на сайті ДПС ›') : null;
  const guesses = r.qr || r.source === 'xml' ? [] : r.links;
  // Everything adds up and is named: there is nothing the file would tell.
  const vague = r.source !== 'xml' && (r.total === null || !r.items.length
    || r.items.some((i) => !i.name) || r.items.reduce((all, i) => all + i.amount, 0) !== r.total);
  const form = h('div', null,
    r.error ? h('div', { class: 'card danger' }, '⚠️ ' + r.error) : null,
    where,
    h('h2', null, 'Покупки'), rows, sum,
    h('div', { class: 'chips' },
      h('button', { class: 'chip', onclick: () => { add({ name: '', amount: null }, true); refresh(); } }, '➕ Позиція'),
      h('button', { class: 'chip', onclick: () => { add({ name: 'Знижка', amount: null, discount: true }, true); refresh(); } }, '➖ Знижка'), site),
    guesses.length ? h('div', null, h('p', { class: 'muted small' }, guesses.length > 1
      ? 'QR-код не прочитався, а схожі літери в номері легко сплутати. Котресь із цих посилань має відкрити чек:'
      : 'QR-код не прочитався. Посилання складено з надрукованого на чеку:'),
    h('div', { class: 'chips' }, guesses.map((url) => h('button', {
      class: 'chip mono', onclick: () => tg('web_app_open_link', { url }),
    }, `№ ${new URL(url).searchParams.get('id')} ›`)))) : null,
    vague && (site || guesses.length) ? h('p', { class: 'muted small' }, 'Не все прочиталося точно. Унизу сторінки ДПС є кнопка «XML»: надішліть цей файл боту, і назви та ціни стануть правильними.') : null,
    save, error,
    receiptButtons(`?receipt=${r.id}`, { receipt: r.id, scan: !r.qr && r.source !== 'xml' && r.status !== 'saved', label: r.items.length ? '📷 Інше фото чи PDF' : '📷 Додати фото чи PDF', reopen: true }));
  refresh();
  const untouched = JSON.stringify(listed());
  const payment = paid;
  form.touched = () => cash || paid !== payment || JSON.stringify(listed()) !== untouched;
  return form;
}

// --- versions ------------------------------------------------------------------

SCREENS.changes = async () => {
  const data = await api('changes');
  return h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, 'Що нового'),
      h('div', { class: 'muted small' }, `У вас версія ${data.version}`)),
    data.releases.map((r) => {
      const [year, month, day] = (r.date || '').split('-');
      return [h('h2', null, r.version ? `${r.version} · ${day}.${month}.${year}` : 'Ще не випущено'),
        h('div', { class: 'card changes' }, r.sections.map((s) => [
          s.title ? h('h3', null, s.title) : null,
          h('ul', null, s.items.map((item) => h('li', null, item)))]))];
    }));
};

// --- importing old history ---------------------------------------------------

// The way to the import on the overview; follows the import while it runs.
function importRow(state) {
  const title = h('div', { class: 'title' });
  const sub = h('div', { class: 'sub' });
  const row = h('button', { class: 'row', onclick: () => open({ kind: 'import' }) },
    h('span', { class: 'main' }, title, sub));
  const update = (now) => {
    const running = now && now.running;
    title.textContent = running ? `⏳ Імпорт триває: ${now.percent}%` : 'Імпортувати старіші платежі';
    sub.textContent = running ? `лишилось щонайменше ${duration(now.requests_left)}`
      : now && now.error ? `⚠️ минулий не завершено: ${now.error}` : 'історія рахунків із monobank';
    if (running) setTimeout(poll, 15000);
  };
  async function poll() {
    if (!row.isConnected) return;
    try {
      update((await api('overview')).import);
    } catch (_) {
      setTimeout(poll, 30000);
    }
  }
  update(state);
  return row;
}

const TASK_STATUS = { queued: '⏳', done: '✓', failed: '⚠️', stopped: '⏹' };

SCREENS.import = async () => {
  const body = h('div');
  const root = h('div', null,
    h('div', { class: 'hero' }, h('div', { class: 'desc' }, 'Імпорт старіших платежів')), body);
  const update = (data) => {
    body.replaceChildren(importProgress(data, update), data.running ? '' : importForm(data, update));
    if (data.running) setTimeout(poll, 5000);
  };
  async function poll() {
    if (!root.isConnected) return;
    try {
      update(await api('import'));
    } catch (_) {
      setTimeout(poll, 15000); // offline for a moment; the import goes on without us
    }
  }
  update(await api('import'));
  return root;
};

function importProgress(data, update) {
  if (!data.tasks.length) {
    return h('p', { class: 'muted' }, 'Калита завантажить старіші операції з monobank. Сповіщень про них не буде, у «Розподіл» давні не потраплять, баланси не зміняться. Розподіляти їх можна вибірково: «Операції» → «Нерозподілені».');
  }
  const found = data.tasks.reduce((sum, t) => sum + t.operations, 0);
  const stopped = data.tasks.some((t) => t.status === 'stopped');
  const stop = h('button', {
    class: 'primary',
    onclick: async () => {
      stop.disabled = true;
      try { update(await api('import', { stop: true })); } catch (e) { toast('⚠️ ' + e.message); stop.disabled = false; }
    },
  }, 'Зупинити');
  return h('div', null,
    h('h2', null, data.running ? 'Триває' : stopped ? 'Зупинено' : 'Останній імпорт'),
    data.running ? h('p', { class: 'small' }, `Лишилось щонайменше ${duration(data.requests_left)}. Застосунок можна закрити: коли все буде готово, бот напише.`) : null,
    h('div', { class: 'list' }, data.tasks.map((t) => {
      const share = t.status === 'done' ? 100 : Math.round(((t.started_from - t.done_to) / (t.started_from - t.since)) * 100);
      return h('div', { class: 'row' },
        h('span', { class: 'main' },
          h('div', { class: 'title' }, `${TASK_STATUS[t.status]} ${t.account}`),
          h('div', { class: 'sub' }, t.error || `є з ${when(t.done_to, true)} · нових: ${t.operations}`)),
        h('span', { class: 'amount muted' }, `${share}%`));
    })),
    h('p', { class: 'muted small' }, `Нових операцій: ${found}.`),
    data.running ? stop : null);
}

function duration(minutes) {
  return minutes < 60 ? `${minutes} хв` : `${Math.floor(minutes / 60)} год ${minutes % 60} хв`;
}

function importForm(data, update) {
  if (!data.available) return h('p', { class: 'muted' }, 'Імпорт недоступний: на сервері не задано MONO_TOKEN.');
  const error = h('div', { class: 'error', hidden: true });
  const since = h('input', { type: 'date', value: `${thisMonth().slice(0, 4)}-01-01`, min: '2017-01-01', max: isoDay(Date.now() / 1000) });
  const boxes = data.accounts.map((a) => ({ a, box: h('input', { type: 'checkbox', checked: true }) }));
  const estimate = h('p', { class: 'muted small' });
  const start = h('button', { class: 'primary' }, 'Імпортувати');
  const chosen = () => boxes.filter((b) => b.box.checked).map((b) => b.a);
  function refresh() {
    const from = Date.parse(since.value) / 1000;
    const now = Date.now() / 1000;
    const minutes = Number.isNaN(from) ? 0 : chosen()
      .reduce((sum, a) => sum + Math.max(0, Math.ceil(((a.known_from || now) - from) / data.window)), 0);
    estimate.textContent = minutes
      ? `Приблизно ${duration(minutes)}: monobank дозволяє один запит на хвилину, запит — це місяць одного рахунку.`
      : 'За цей час уже все завантажено.';
    start.disabled = !minutes;
  }
  since.addEventListener('input', refresh);
  for (const b of boxes) b.box.addEventListener('change', refresh);
  start.addEventListener('click', async () => {
    start.disabled = true;
    error.hidden = true;
    try {
      update(await api('import', { since: since.value, accounts: chosen().map((a) => a.id) }));
      haptic('success');
    } catch (e) {
      error.textContent = '⚠️ ' + e.message;
      error.hidden = false;
      start.disabled = false;
    }
  });
  refresh();
  return h('div', null,
    h('h2', null, 'Завантажити з'),
    h('div', { class: 'card form' }, since),
    h('h2', null, 'Рахунки'),
    h('div', { class: 'list' }, boxes.map(({ a, box }) => h('label', { class: 'row' }, box,
      h('span', { class: 'main' }, h('div', { class: 'title' }, a.name),
        h('div', { class: 'sub' }, a.known_from ? `є з ${when(a.known_from, true)} · операцій: ${a.operations}` : 'ще нічого не завантажено'))))),
    h('p', { class: 'muted small' }, 'Картки й банки краще разом: тоді перекази між ними розпізнаються самі.'),
    estimate, start, error);
}

const EVERY = [['day', 'Щодня'], ['week', 'Щотижня'], ['month', 'Щомісяця'], ['quarter', 'Щокварталу'], ['year', 'Щороку'], ['payment', 'Без графіка: від сплати до сплати']];

const SKIPPED = {
  early: () => 'до початку відліку',
  undecided: () => 'ще не розподілено',
  held: () => 'гроші іншої людини',
  'no category': () => 'без категорії',
  category: (e) => `категорія «${e.category}» не враховується`,
};

SCREENS.deduction = async () => {
  const d = await api('deduction?period=' + state.period);
  if (d.on) state.period = d.period;
  if (!d.on) {
    return h('div', null,
      h('div', { class: 'hero' }, h('div', { class: 'desc' }, 'Відрахування з доходу')),
      h('p', { class: 'muted' }, 'Частка доходу на десятину, благодійність чи заощадження. Калита рахує, скільки набігло й скільки вже сплачено. Враховуються надходження в категоріях доходу (робота, донати, подаровані гроші), а не перекази від людей у борг.'),
      deductionForm({ name: 'Десятина', percent: '10', every: 'month', since: `${thisMonth()}-01` }));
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
      h('div', { class: 'muted small' }, `З ${when(d.started, true)}: нараховано ${money(d.accrued)}, сплачено ${money(d.paid)}`
        + (d.forgiven ? `, переплату ${money(d.forgiven)} скинуто` : ''))),
    d.early.count ? h('p', { class: 'muted small center' },
      `Відлік почався ${when(d.started, true)}. Раніші доходи не враховано: ${d.early.count} на ${money(d.early.income)}. Дату початку можна змінити внизу.`) : null,
    overpayment(d),
    d.uncategorized.length ? [
      h('h2', null, 'Без категорії — ще не враховані'),
      h('div', { class: 'list' }, d.uncategorized.map((e) => entry(e))),
    ] : null,
    h('h2', null, 'Скільки набігло'),
    h('div', { class: 'chips' }, [
      ['current', d.labels.current], ['previous', d.labels.previous], ['payment', 'Після сплати'], ['all', 'Увесь час'],
    ].filter(([id, label]) => label && !(id === 'payment' && d.every === 'payment')).map(([id, label]) => h('button', {
      class: 'chip' + (id === state.period ? ' on' : ''),
      'aria-pressed': String(id === state.period),
      onclick: () => { state.period = id; show(window.scrollY); },
    }, label))),
    h('div', { class: 'card spaced' },
      h('strong', null, money(d.share)),
      h('div', { class: 'muted small' }, `з доходу ${money(d.income)}, `
        + (d.until ? `${when(d.since, true)} – ${when(Math.max(d.since, d.until - 1), true)}` : `від ${when(d.since, true)}`))),
    d.incomes.length ? h('div', { class: 'list' }, d.incomes.map((e) => entry(e, money(e.share)))) : null,
    d.until && d.until <= d.started
      ? h('p', { class: 'small' }, `Цей період раніший за початок відліку (${when(d.started, true)}). Дату можна змінити внизу.`)
      : !d.incomes.length ? h('p', { class: 'muted small' }, 'Врахованих доходів за цей час немає.') : null,
    d.skipped.length ? fold(state.folds, 'skipped', `Надходження, що не враховані: ${d.skipped.length}`, !d.incomes.length,
      h('div', { class: 'list' }, d.skipped.map((e) => h('button', {
        class: 'row', onclick: () => open({ kind: 'txn', id: e.txn_id }),
      },
      h('span', { class: 'main' }, h('div', { class: 'title' }, e.description),
        h('div', { class: 'sub' }, `${when(e.time, true)} · ${SKIPPED[e.reason](e)}`)),
      h('span', { class: 'amount' }, money(e.amount)))))) : null,
    deductionSources(d.sources),
    h('h2', null, 'Сплати'),
    d.payments.length ? h('div', { class: 'list' }, d.payments.map((e) => entry(e))) : null,
    h('p', { class: 'muted small' }, `Сплата — це витрата з категорією #${d.tag}.`),
    fold({}, 'settings', 'Змінити відсоток, період чи дату початку', false,
      deductionForm({ name: d.name, percent: d.percent, every: d.every, since: isoDay(d.started) })));
};

// A button that asks once more before it acts.
function asksTwice(label, question, action) {
  const button = h('button', { class: 'primary' }, label);
  button.calm = () => { button.classList.remove('armed'); button.textContent = label; };
  button.addEventListener('click', async () => {
    if (!button.classList.contains('armed')) {
      button.classList.add('armed');
      button.textContent = question();
      return;
    }
    button.disabled = true;
    try {
      await action();
    } catch (e) {
      haptic('error');
      toast('⚠️ ' + e.message);
      button.calm();
      button.disabled = false;
    }
  });
  return button;
}

// Not mentioning old undecided operations up to a day, moving it, and taking it back.
function hideStale(data) {
  const send = (date, done) => async () => {
    await api('stale', { date: date() });
    haptic('success');
    toast(done);
    show(window.scrollY);
  };
  const today = isoDay(Date.now() / 1000);
  const day = h('input', { type: 'date', value: data.hidden === null ? today : isoDay(data.hidden), max: today });
  const hide = asksTwice(data.hidden === null ? 'Приховати' : 'Змінити дату',
    () => `Точно приховати до ${day.value.split('-').reverse().join('.')}?`,
    send(() => day.value, '✓ Старі приховано'));
  day.addEventListener('input', hide.calm);
  return fold(state.folds, 'stale', data.hidden === null ? 'Приховати старі' : `Старі до ${when(data.hidden, true)} приховано`, false,
    h('div', { class: 'card form' },
      h('p', { class: 'muted small' }, `Застосунок і бот не згадуватимуть нерозподілені до цього дня включно. Баланси не зміняться, а знайти їх можна в «Операції» → «Нерозподілені». Платежі за останні ${data.days} днів чекатимуть розподілу як і раніше.`),
      h('label', null, 'До дня', day), hide,
      data.hidden === null ? null : asksTwice('Показувати знову', () => 'Точно показувати старі знову?',
        send(() => null, '✓ Старі знову видно'))));
}

// Forgetting an overpayment, moving the day of that, and taking it back.
function overpayment(d) {
  const more = d.overpaid > d.forgiven;
  if (!more && d.reset === null) return null;
  const send = (date, done) => async () => {
    await api('deduction/reset', { date: date() });
    haptic('success');
    toast(done);
    show();
  };
  const day = h('input', { type: 'date', value: isoDay(d.reset === null ? Date.now() / 1000 : d.reset), max: isoDay(Date.now() / 1000) });
  const reset = asksTwice(d.reset === null ? 'Скинути переплату' : 'Змінити дату скидання',
    () => `Точно скинути станом на ${day.value.split('-').reverse().join('.')}?`,
    send(() => day.value, '✓ Переплату скинуто'));
  day.addEventListener('input', reset.calm);
  const label = d.reset === null ? `Переплата ${money(d.overpaid)}: скинути?`
    : `Переплату скинуто станом на ${when(d.reset, true)}`;
  return fold(state.folds, 'overpaid', label, false, h('div', { class: 'card form' },
    more ? h('p', { class: 'small' }, `Після останньої сплати вийшло на ${money(d.overpaid - d.forgiven)} більше, ніж нараховано. Ця сума зменшує «До сплати».`) : null,
    h('p', { class: 'muted small' }, 'Скидання забуває переплату станом на останню сплату до вибраного дня включно. Доходи після тієї сплати рахуються повністю. Платежі не змінюються.'),
    h('label', null, 'Станом на', day), reset,
    d.reset === null ? null : asksTwice('Скасувати скидання', () => 'Точно повернути переплату?',
      send(() => null, '✓ Скидання скасовано'))));
}

function deductionSources(sources) {
  const box = (c) => {
    const input = h('input', { type: 'checkbox', checked: c.counted });
    input.addEventListener('change', async () => {
      input.disabled = true;
      try {
        await api('deduction/source', { id: c.id, counted: input.checked });
        haptic('success');
        show(window.scrollY);
      } catch (e) {
        input.checked = c.counted;
        input.disabled = false;
        toast('⚠️ ' + e.message);
      }
    });
    return h('label', { class: 'row' }, input, h('span', { class: 'main' }, h('div', { class: 'title' }, c.name)));
  };
  return fold(state.folds, 'sources', 'Які доходи враховуються', false,
    h('div', { class: 'list' }, sources.map(box)),
    h('p', { class: 'muted small' }, 'Діє й на вже розподілені надходження. «Обмін готівки» вмикайте, якщо кладете на картку зароблену чи подаровану готівку, а не ту, що зняли з картки раніше.'));
}

function isoDay(seconds) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Europe/Kyiv' }).format(new Date(seconds * 1000));
}

function deductionForm(values) {
  const error = h('div', { class: 'error', hidden: true });
  const name = h('input', { value: values.name, maxlength: 100 });
  const percent = h('input', { value: values.percent, inputmode: 'decimal' });
  const every = h('select', null, EVERY.map(([id, label]) => h('option', { value: id, selected: id === values.every }, label)));
  const since = h('input', { type: 'date', value: values.since });
  const save = h('button', {
    class: 'primary',
    onclick: async () => {
      save.disabled = true;
      error.hidden = true;
      try {
        await api('deduction', { name: name.value, percent: percent.value, every: every.value, since: since.value });
        state.period = 'current';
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
    h('label', null, 'Як часто сплачуєте', every),
    h('label', null, 'Рахувати доходи з', since),
    save, error);
}

function txnScreen(data, screen) {
  const t = data.txn;
  // The part whose category and comment are being changed.
  const part = t.status !== 'balanced' ? null : t.allocations.find((a) => a.id === screen.part)
    || t.allocations.find((a) => !a.category) || t.allocations[0];
  const split = t.allocations.length > 1;
  const partLine = h('div', { class: 'sub' }, part ? describePart(part) : null);
  const noteSaved = (value) => { if (part) partLine.textContent = describePart({ ...part, note: value }); };
  const under = state.stack[state.stack.length - 2];
  const fromStatement = under && under.kind === 'statement';
  const parts = [
    h('div', { class: 'hero' },
      renamable({
        name: t.description, original: t.original, fallback: t.counterparty || 'Без назви', path: `txns/${t.id}/name`,
      }),
      t.description && t.counterparty
        ? h('div', { class: 'muted small' }, `${t.amount > 0 ? 'Від' : 'Кому'}: ${t.counterparty}`)
        : null,
      h('div', { class: 'amount ' + (t.amount > 0 ? 'plus' : '') }, money(t.amount, true)),
      h('div', { class: 'muted small' }, `${when(t.time)} · ${t.account}`),
      t.balance === null || t.status === 'cancelled' ? null
        : h('div', { class: 'muted small' }, `Залишок після: ${money(t.balance)}`),
      fromStatement ? null : h('button', {
        class: 'chip tag', onclick: () => open({ kind: 'statement', id: t.id }),
      }, 'Перейти до виписки ›')),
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
    parts.push(h('h2', null, 'Розподіл'), h('div', { class: 'list' }, t.allocations.map((a) => h(split ? 'button' : 'div', {
      class: 'row' + (split && a === part ? ' picked' : ''),
      'aria-pressed': split ? String(a === part) : null,
      onclick: split ? () => { screen.part = a.id; show(window.scrollY); } : null,
    },
      h('span', { class: 'main' },
        h('div', { class: 'title' }, (a.settlement ? '👤 ' : '') + a.label),
        a === part ? partLine : h('div', { class: 'sub' }, describePart(a))),
      h('span', { class: 'amount' }, money(Math.abs(a.amount)))))));
    if (split) parts.push(h('p', { class: 'muted small' }, 'Торкніться частини, щоб змінити її коментар чи категорію.'));
    for (const s of t.settlements) {
      const line = s.balance > 0 ? `ви винні ${money(s.balance)}` : s.balance < 0 ? `винні вам ${money(-s.balance)}` : 'розрахувалися ✓';
      parts.push(h('p', { class: 'small' }, `👤 ${s.person}: ${line}`));
    }
  }
  const cash = cashActions(data);
  const cashFirst = data.cash.role === 'can_link' && data.cash.sure;
  if (cashFirst) parts.push(cash);
  if (t.status !== 'cancelled') parts.push(allocationForm(data, part, screen, noteSaved));
  if (t.status !== 'cancelled' && t.amount < 0 && !t.partner) parts.push(receiptCard(data));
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
  if (!cashFirst) parts.push(cash);
  return h('div', null, parts);
}

function describePart(a) {
  return [a.category, a.beneficiary, a.note].filter(Boolean).join(' · ');
}

function allocationForm(data, part, screen, noteSaved) {
  const folds = screen.folds || (screen.folds = {});
  const t = data.txn;
  const balanced = t.status === 'balanced';
  const error = h('div', { class: 'error', hidden: true });
  // The current split, to be corrected rather than typed again.
  const input = h('textarea', { rows: Math.max(2, t.allocations.length + 1), placeholder: 'хто або фонд, сума, коментар' });
  input.value = data.text;
  const single = part || (t.allocations.length === 1 ? t.allocations[0] : null);
  const partId = part && t.allocations.length > 1 ? part.id : undefined;
  const of = partId ? `: ${part.note || part.label}, ${money(Math.abs(part.amount))}` : '';
  const note = h('input', {
    placeholder: 'Коментар (необов\u2019язково)', maxlength: 300, enterkeyhint: 'done',
    value: t.note || (single && single.note),
  });
  let chosen = null; // the category to send along with a fund
  const controls = [];
  let saving = Promise.resolve();

  async function submit(body) {
    for (const el of controls) el.disabled = true;
    error.hidden = true;
    try {
      await saving; // a comment just typed goes first
      await api(`txns/${t.id}/allocate`, body);
      haptic('success');
      if (!(balanced && body.tag)) screen.folds = {}; // decided: back to the short view
      await afterAllocation(t.id, balanced, balanced && body.tag ? window.scrollY : 0);
    } catch (e) {
      haptic('error');
      explain(e, body);
    } finally {
      for (const el of controls) el.disabled = false;
    }
  }

  function explain(e, body) {
    const unknown = e instanceof ApiError && e.data && e.data.unknown;
    const missing = e instanceof ApiError && e.data && e.data.missing;
    const offers = [];
    if (missing) {
      for (const c of missing.choices) {
        offers.push(h('button', {
          class: 'chip',
          onclick: () => {
            input.value = `${input.value.trimEnd()}\n${c.text}`;
            submit({ ...body, text: input.value });
          },
        }, c.label));
      }
    }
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
    // h() skips the missing ones; replaceChildren would print "null"
    error.replaceChildren(h('div', null,
      h('div', null, '⚠️ ' + e.message),
      unknown && unknown.kind !== 'category'
        ? h('div', { class: 'muted small' }, 'Фонд — гроші з певною метою. Людина — розрахунок «хто кому винен» із нею.')
        : null,
      missing ? h('div', null, `Куди записати решту ${money(missing.amount)}? Або допишіть її новим рядком.`) : null,
      offers.length ? h('div', { class: 'chips' }, offers) : null));
    error.hidden = false;
    error.scrollIntoView({ block: 'nearest' });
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
          submit({ tag: c.tag, part: partId });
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
      if (!input.value.trim()) return;
      send.after(error); // next to what was pressed
      submit({ text: input.value, note: balanced ? undefined : note.value.trim() });
    },
  }, 'Розподілити');
  controls.push(send, input, note);

  const proposal = data.proposal ? h('button', {
    class: 'primary',
    onclick: () => submit({ proposal: true }),
  }, `💬 ${data.proposal}`) : null;
  if (proposal) controls.push(proposal);

  const split = [
    input,
    h('p', { class: 'muted small' }, 'Кожна частина — з нового рядка: хто або фонд, сума, коментар. Борг чи гроші людини — її ім\u2019я. Замість суми можна відсоток: 50%. Частина без суми забирає решту, «я» — ваша. Категорія частини — #хештегом.'),
    send,
  ];
  // The comment is saved alone and without leaving or redrawing the screen, so
  // that the chosen category and a half-written split are not lost.
  let saved = note.value.trim();
  const keep = h('button', { class: 'primary', disabled: true }, 'Зберегти коментар');
  const refresh = () => { keep.disabled = note.value.trim() === saved; };
  async function keepNote() {
    const value = note.value.trim();
    if (value === saved) return;
    const before = saved;
    saved = value; // the tap that took the focus away may ask for the same
    refresh();
    try {
      const result = await api(`txns/${t.id}/allocate`, { note: value, part: partId });
      if (input.value === data.text) input.value = result.text;
      data.text = result.text;
      noteSaved(value);
      toast('✓ Коментар збережено');
    } catch (e) {
      saved = before;
      haptic('error');
      explain(e, { note: value });
    }
    refresh();
  }
  const save = () => { saving = saving.then(keepNote); };
  keep.addEventListener('click', save);
  note.addEventListener('input', refresh);
  note.addEventListener('change', save); // leaving the field
  // The keyboard's own "done" key submits a form. The button stays outside:
  // a disabled one would block that.
  const field = h('form', {
    onsubmit: (e) => {
      e.preventDefault();
      note.blur();
      save();
    },
  }, note);

  // The local model's opinion; the owner applies it or not.
  const opinion = h('div', { class: 'card', hidden: true });
  const showOpinion = (s) => {
    const category = data.categories.find((c) => c.name === s.category);
    opinion.replaceChildren(h('div', null,
      h('p', null, !s.fund && !category ? '🤖 Не знаю, що запропонувати.'
        : `🤖 ${[s.fund ? `«${s.fund}»` : 'фонд — не знаю', category ? `#${category.tag}` : 'категорія — не знаю'].join(' · ')}`),
      s.fund_id ? h('button', {
        class: 'primary',
        onclick: () => submit({ fund_id: s.fund_id, tag: category ? category.tag : chosen || undefined, note: note.value.trim() }),
      }, 'Так і записати') : null));
    opinion.hidden = false;
  };
  if (data.suggestion && !balanced) showOpinion(data.suggestion); // thought of in the background
  const sent = data.errand ? h('div', { class: 'card' },
    h('p', null, `👤 ${data.errand.person}: ${money(data.errand.amount, true)} ${when(data.errand.time)}. Це покупка з тих грошей?`),
    h('button', {
      class: 'primary',
      onclick: () => submit({ fund_id: data.errand.fund_id, tag: chosen || undefined, note: note.value.trim() }),
    }, `Так, за гроші: ${data.errand.person}`)) : null;
  const ask = data.assistant && !balanced && !data.suggestion ? h('button', {
    class: 'chip',
    onclick: async () => {
      ask.disabled = true;
      ask.textContent = '🤖 Думає…';
      try {
        showOpinion(await api(`txns/${t.id}/suggest`, {}));
      } catch (e) {
        toast('⚠️ ' + e.message);
      }
      ask.disabled = false;
      ask.textContent = '🤖 Підказати';
    },
  }, '🤖 Підказати') : null;

  if (balanced) {
    return h('div', null,
      h('h2', null, 'Коментар' + of), field, keep,
      error,
      h('h2', null, 'Категорія' + of), h('div', { class: 'chips' }, tags),
      fold(folds, 'split', 'Розподілити інакше', false,
        proposal ? [h('h2', null, 'Як у коментарі до платежу'), proposal] : null,
        h('h2', null, 'Уся сума'), h('div', { class: 'chips' }, funds),
        h('h2', null, 'Або частинами'), split));
  }
  return h('div', null,
    proposal ? [h('h2', null, 'Як у коментарі до платежу'), proposal] : null,
    h('h2', null, 'Коментар'), field, keep,
    sent, ask ? h('div', { class: 'chips card-gap' }, ask) : null, opinion,
    h('h2', null, 'Категорія'), h('div', { class: 'chips' }, tags),
    h('h2', null, 'Уся сума — чиї це гроші'), h('div', { class: 'chips' }, funds),
    error,
    fold(folds, 'split', 'Розбити на частини', false, split));
}

async function afterAllocation(txnId, wasBalanced, scroll) {
  if (wasBalanced || state.tab !== 'todo') {
    toast('✓ Збережено');
    show(scroll);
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
  // The bot's button about a receipt opens right on it.
  const receipt = Number(new URLSearchParams(location.search).get('receipt'));
  if (receipt) state.stack = [{ kind: 'receipt', id: receipt }];
  show();
}
