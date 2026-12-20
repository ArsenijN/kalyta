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
  search: { q: '', month: '' },
  month: thisMonth(),
};
let generation = 0;

function open(screen) {
  state.stack.push(screen);
  show();
}

function back() {
  if (!state.stack.length) return;
  state.stack.pop();
  show();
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

async function show() {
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
  window.scrollTo(0, 0);
}

function failure(error) {
  const message = error instanceof ApiError ? error.message : 'Немає зв\u2019язку з сервером';
  return h('div', { class: 'empty' }, h('p', null, message),
    h('button', { class: 'chip', onclick: show }, 'Спробувати ще'));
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

function summary(t) {
  if (t.status === 'cancelled') return 'скасовано банком';
  if (t.partner) {
    // the reason first ("До 10₴"): the line is cut at the end on a narrow screen
    const arrow = t.amount < 0 ? '→' : '←';
    return (t.partner_description ? `${t.partner_description} ` : '') + `${arrow} ${t.partner}`;
  }
  if (t.status === 'unbalanced') return 'сума змінилась';
  if (t.status !== 'balanced') return t.comment ? `💬 ${t.comment}` : '';
  return t.allocations.map((a) => (a.settlement ? '👤 ' : '') + a.label).join(', ');
}

// --- tabs -------------------------------------------------------------------

const TAB_VIEWS = {
  async todo() {
    const data = await api('txns?view=todo');
    state.todo = data.total;
    const stale = data.stale
      ? h('p', { class: 'muted small center' }, `Старіших за ${data.days} днів без розподілу: ${data.stale} — про них не нагадую. Знайти можна в «Операціях».`)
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
    if (d) {
      const due = d.due > 0 ? `До сплати: ${money(d.due)}`
        : d.due < 0 ? `Сплачено наперед: ${money(-d.due)}` : 'Сплачено повністю ✓';
      parts.push(h('h2', null, `${d.name} (${d.percent}%)`), h('div', { class: 'card' },
        h('div', null, h('strong', null, due)),
        h('div', { class: 'muted small' }, `Нараховано ${money(d.accrued)} · сплачено ${money(d.paid)}`),
        d.uncategorized ? h('div', { class: 'small danger note' }, `Надходжень без категорії: ${d.uncategorized} — вони не враховані`) : null));
    }
    return h('div', null, parts);
  },

  async txns() {
    const params = new URLSearchParams();
    if (state.search.q) params.set('q', state.search.q);
    if (state.search.month) params.set('month', state.search.month);
    const data = await api('txns?' + params);
    const q = h('input', { type: 'search', placeholder: 'Пошук: опис, коментар, примітка', value: state.search.q, enterkeyhint: 'search' });
    const month = h('select', { 'aria-label': 'Місяць' }, h('option', { value: '' }, 'Усі місяці'),
      Array.from({ length: 24 }, (_, i) => {
        const value = shiftMonth(thisMonth(), -i);
        const [year, m] = value.split('-').map(Number);
        const label = new Date(Date.UTC(year, m - 1, 15)).toLocaleString('uk-UA', { month: 'long', year: 'numeric', timeZone: 'UTC' });
        return h('option', { value, selected: value === state.search.month }, label);
      }));
    const apply = () => {
      state.search = { q: q.value.trim(), month: month.value };
      show();
    };
    q.addEventListener('keydown', (e) => { if (e.key === 'Enter') { q.blur(); apply(); } });
    month.addEventListener('change', apply);
    return h('div', null,
      h('div', { class: 'toolbar' }, q, month),
      data.items.length ? txnList(data.items) : h('p', { class: 'empty' }, 'Нічого не знайдено'),
      data.total > data.items.length ? h('p', { class: 'muted small center' }, `Показано ${data.items.length} з ${data.total}`) : null);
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

function txnScreen(data) {
  const t = data.txn;
  const parts = [
    h('div', { class: 'hero' },
      h('div', { class: 'amount ' + (t.amount > 0 ? 'plus' : '') }, money(t.amount, true)),
      h('div', { class: 'desc' }, t.description),
      h('div', { class: 'muted small' }, `${when(t.time)} · ${t.account}`)),
  ];
  const notes = [];
  if (t.partner) {
    const why = t.partner_description ? ` — «${t.partner_description}»` : '';
    notes.push(h('div', null, `🏦 Переказ між своїми рахунками: ${t.partner}${why}`));
  }
  if (t.hold) notes.push(h('div', null, '⏳ Ще не проведено банком — сума може змінитися'));
  if (t.comment) notes.push(h('div', null, `💬 ${t.comment}`));
  if (t.status === 'cancelled') notes.push(h('div', { class: 'danger' }, '❌ Банк скасував цю операцію — вона не враховується'));
  if (t.status === 'unbalanced') {
    notes.push(h('div', { class: 'danger' }, `⚠️ Сума змінилась: розподілено ${money(Math.abs(t.allocated))} з ${money(Math.abs(t.amount))}. Розподіліть заново.`));
  }
  if (t.suggested_category) notes.push(h('div', { class: 'muted' }, `🏷 ${t.suggested_category}`));
  if (t.hint) notes.push(h('div', { class: 'muted small' }, `💡 ${t.hint}`));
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
  return h('div', null, parts);
}

function allocationForm(data) {
  const t = data.txn;
  const balanced = t.status === 'balanced';
  const error = h('div', { class: 'error', hidden: true });
  const input = h('textarea', { rows: 2, placeholder: 'мама 120 хліб; я', enterkeyhint: 'done' });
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
      submit({ fund_id: c.fund_id, confirmed: c.emergency || undefined });
    });
    controls.push(button);
    return button;
  });

  const tags = data.categories.map((c) => {
    const button = h('button', {
      class: 'chip tag',
      onclick: () => {
        if (balanced) {
          submit({ text: '#' + c.tag });
        } else {
          input.value = `${input.value.trim()} #${c.tag}`.trim();
          input.focus();
        }
      },
    }, '#' + c.tag);
    controls.push(button);
    return button;
  });

  const send = h('button', {
    class: 'primary',
    onclick: () => {
      if (input.value.trim()) submit({ text: input.value });
    },
  }, 'Розподілити');
  controls.push(send, input);

  const body = [
    h('h2', null, 'Усю суму — одним дотиком'),
    h('div', { class: 'chips' }, funds),
    h('h2', null, 'Або текстом'),
    input,
    h('p', { class: 'muted small' }, 'Хто/фонд, сума, примітка, #категорія; частини — через «;» або з нового рядка. Частина без суми забирає решту. Приклад: «мама 120 хліб #продукти; я»'),
    send,
    error,
    h('h2', null, balanced ? 'Змінити категорію' : 'Категорії (додаються в текст)'),
    h('div', { class: 'chips' }, tags),
  ];
  if (!balanced) return h('div', null, body);
  return h('details', null, h('summary', null, 'Змінити розподіл чи категорію'), body);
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
