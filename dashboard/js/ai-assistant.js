/** ИИ-помощник на всех страницах. Подключается из auth-nav.js.
 *  Модель сама ничего не меняет: сервер присылает описание кнопки (actions), а выполняет
 *  её этот код после нажатия пользователя — обычным API с его правами. */
(function () {
  'use strict';
  if (window.__aiAssistant) return;
  window.__aiAssistant = true;

  const STORE = 'ai-chat', GOTO = 'ai-goto';
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const ICONS = {
    spark: '<path d="M12 3l1.9 5.1a2 2 0 0 0 1.2 1.2L20 11l-4.9 1.8a2 2 0 0 0-1.2 1.2L12 19l-1.9-5a2 2 0 0 0-1.2-1.2L4 11l4.9-1.7a2 2 0 0 0 1.2-1.2z"/>',
    x: '<path d="M18 6 6 18M6 6l12 12"/>', down: '<path d="m6 9 6 6 6-6"/>', up: '<path d="M12 19V5M5 12l7-7 7 7"/>',
    reset: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>',
    shield: '<path d="M20 13c0 5-3.5 7.5-8 9-4.5-1.5-8-4-8-9V6l8-3 8 3z"/><path d="m9 12 2 2 4-4"/>',
    alert: '<circle cx="12" cy="12" r="10"/><path d="M12 8v4M12 16h.01"/>',
    open: '<path d="M7 17 17 7M8 7h9v9"/>', file: '<path d="M12 3v12M7 10l5 5 5-5M5 21h14"/>', check: '<path d="m5 12 5 5L20 7"/>',
  };
  const icon = (n, cls) => `<svg${cls ? ` class="${cls}"` : ''} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[n]}</svg>`;
  const session = {
    get(k) { try { return JSON.parse(sessionStorage.getItem(k)); } catch (_) { return null; } },
    set(k, v) { try { if (v == null) sessionStorage.removeItem(k); else sessionStorage.setItem(k, JSON.stringify(v)); } catch (_) { /* нет хранилища */ } },
  };

  // ── Переход на страницу с готовым поиском ─────────────────
  const SEARCH = {
    '/dashboard/incassation-plan.html': '#q', '/dashboard/equipment-replacement.html': '#q', '/dashboard/map.html': '#left-search-input',
    '/dashboard/cashiers.html': '#search-input', '/dashboard/bxm-analytics.html': '#search-input',
    '/dashboard/analytics.html': { status: '#atm-search', forecast: '#fc-search', income: '#inc-search', encash: '#en-search', abc: '#abc-search' },
  };
  function applyGoto() {
    const go = session.get(GOTO);
    session.set(GOTO, null);
    if (!go || go.path !== location.pathname || !go.search) return;
    let sel = SEARCH[go.path];
    if (sel && typeof sel === 'object') sel = sel[go.tab || 'status'];
    const input = sel && document.querySelector(sel);
    if (!input) return;
    input.value = go.search;
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }

  const PROMPTS = {
    '/dashboard/map.html': ['Какие банкоматы сейчас пустые?', 'Где больше всего проблем по областям?'],
    '/dashboard/analytics.html': ['Что сегодня требует внимания?', 'Какие банкоматы опустеют за 24 часа?', 'Где лежат лишние деньги?'],
    '/dashboard/incassation-plan.html': ['Какие инкассации самые срочные и почему?', 'Какие рейсы сегодня и сколько денег везти?', 'Подготовь маршрутные листы'],
    '/dashboard/savings.html': ['Сколько экономит система и за счёт чего?', 'Где экономия больше всего?'],
    '/dashboard/atm-card.html': ['Что с этим банкоматом?', 'Когда он опустеет и сколько загрузить?'],
    '/dashboard/cashiers.html': ['Какие БХМ перегружены?', 'Где не хватает кассиров?'],
    '/dashboard/bxm-analytics.html': ['Сравни БХМ по нагрузке', 'Где операций на кассира больше всего?'],
    default: ['Что сегодня требует внимания?', 'Какие банкоматы опустеют за 24 часа?', 'Сколько дохода за месяц по областям?'],
  };

  // ── Markdown (сначала экранирование, ссылок и картинок нет) ──
  const inline = (s) => esc(s).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/&lt;br\s*\/?&gt;/g, '<br>');
  function markdown(src) {
    const lines = String(src).replace(/\r/g, '').split('\n'), out = [];
    const cells = (l) => l.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
    const UL = /^\s*[-•*]\s+/, OL = /^\s*\d+[.)]\s+/;
    for (let i = 0; i < lines.length;) {
      const l = lines[i];
      if (!l.trim() || /^\s*(-{3,}|\*{3,})\s*$/.test(l)) { i++; continue; }
      if (l.includes('|') && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1] || '')) {
        const head = cells(l), rows = [];
        for (i += 2; i < lines.length && lines[i].includes('|'); i++) rows.push(cells(lines[i]));
        out.push(`<div class="ai-tbl"><table><thead><tr>${head.map((c) => `<th>${inline(c)}</th>`).join('')}</tr></thead><tbody>${
          rows.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`);
        continue;
      }
      if (/^#{1,6}\s/.test(l)) { out.push(`<h4>${inline(l.replace(/^#+\s*/, ''))}</h4>`); i++; continue; }
      const mark = UL.test(l) ? UL : OL.test(l) ? OL : null;
      if (mark) {
        const items = [];
        for (; i < lines.length && mark.test(lines[i]); i++) items.push(`<li>${inline(lines[i].replace(mark, ''))}</li>`);
        out.push(mark === UL ? `<ul>${items.join('')}</ul>` : `<ol>${items.join('')}</ol>`);
        continue;
      }
      const text = [];
      for (; i < lines.length && lines[i].trim() && !UL.test(lines[i]) && !OL.test(lines[i]) && !/^#{1,6}\s/.test(lines[i])
        && !(lines[i].includes('|') && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1] || '')); i++) text.push(inline(lines[i]));
      out.push(`<p>${text.join('<br>')}</p>`);
    }
    return out.join('');
  }

  function start(info) {
    const css = document.createElement('link');
    css.rel = 'stylesheet';
    css.href = '/dashboard/css/ai-assistant.css';
    document.head.appendChild(css);

    const root = document.createElement('div');
    root.className = 'ai-root';
    root.style.display = 'none';
    css.onload = css.onerror = () => { root.style.display = ''; };
    root.innerHTML = `
      <button class="ai-fab" type="button" aria-label="ИИ-помощник" aria-expanded="false" aria-controls="ai-panel">
        <span class="ai-ico ai-ico-open">${icon('spark')}</span><span class="ai-ico ai-ico-close">${icon('x')}</span>
      </button>
      <div class="ai-fab-tip">Спросить ИИ</div>
      <section class="ai-panel" id="ai-panel" role="dialog" aria-label="ИИ-помощник">
        <div class="ai-head">
          <div class="ai-avatar">${icon('spark')}</div>
          <div><div class="ai-title">ИИ-помощник</div><div class="ai-sub">${esc(info.model)} · данные всего сайта</div></div>
          <div class="ai-sp"></div>
          <button class="ai-icon-btn" type="button" data-act="reset" title="Новый диалог" aria-label="Новый диалог">${icon('reset')}</button>
          <button class="ai-icon-btn" type="button" data-act="close" title="Закрыть (Esc)" aria-label="Закрыть">${icon('down')}</button>
        </div>
        <details class="ai-privacy">
          <summary>${icon('shield')} Что уходит в ИИ ${icon('down', 'ai-chev')}</summary>
          <ul>
            <li>Уходят вопрос и нужные для ответа цифры: остатки, прогнозы, инкассации, филиалы.</li>
            <li>Не уходят ФИО, логины, телефоны, номера карт и пароли: вместо имени — псевдоним, имя подставляет наш сервер.</li>
            <li>ИИ видит только разделы, которые открыты вам. Вопросы пишутся в журнал.</li>
            <li>У администратора ИИ может читать базу запросами. Менять данные он не может; пароли, счета и ФИО для него закрыты.</li>
            <li>Запросы идут внешнему провайдеру, который заявляет, что не хранит данные и не обучается на них.</li>
          </ul>
        </details>
        <div class="ai-feed" aria-live="polite"></div>
        <div class="ai-chips"></div>
        <div class="ai-input">
          <div class="ai-box">
            <textarea rows="1" maxlength="4000" placeholder="Спросите о банкоматах, инкассации, кассе…" aria-label="Вопрос"></textarea>
            <button class="ai-send" type="button" aria-label="Отправить" disabled>${icon('up')}</button>
          </div>
          <div class="ai-hint"><span>ИИ может ошибаться — важные цифры сверяйте на странице</span></div>
        </div>
      </section>`;
    document.body.appendChild(root);

    const $ = (s) => root.querySelector(s);
    const fab = $('.ai-fab'), feed = $('.ai-feed'), chips = $('.ai-chips'), ta = $('textarea'), send = $('.ai-send');
    const saved = session.get(STORE);
    // {role, content, text}: content — с псевдонимами (уходит в ИИ), text — что видит пользователь
    let history = saved && saved.user === info.user && Array.isArray(saved.history) ? saved.history : [];
    let busy = false, generation = 0;
    const save = () => session.set(STORE, { user: info.user, history: history.slice(-30), open: root.classList.contains('open') });
    const scroll = () => { feed.scrollTop = feed.scrollHeight; };

    function add(html, cls) {
      const el = document.createElement('div');
      el.className = cls;
      el.innerHTML = html;
      feed.appendChild(el);
      scroll();
      return el;
    }

    function showChips() {
      const list = history.length ? [] : PROMPTS[location.pathname] || PROMPTS.default;
      chips.innerHTML = list.map((q) => `<button class="ai-chip" type="button">${esc(q)}</button>`).join('');
      chips.querySelectorAll('.ai-chip').forEach((b) => { b.onclick = () => ask(b.textContent); });
    }

    function error(msg, retry) {
      const el = add(`${icon('alert')}<div>${esc(msg)}${retry ? '<br><button type="button">Повторить</button>' : ''}</div>`, 'ai-err');
      if (retry) el.querySelector('button').onclick = () => { el.remove(); retry(); };
    }

    // ── Действия ────────────────────────────────────────────
    const fail = async (r) => { const d = await r.json().catch(() => ({})); throw new Error(typeof d.detail === 'string' ? d.detail : `Ошибка ${r.status}`); };
    async function post(url, body) {
      const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
      return r.ok ? r : fail(r);
    }
    async function download(resp) {
      const name = (/filename="([^"]+)"/.exec(resp.headers.get('Content-Disposition') || '') || [])[1] || 'export.xlsx';
      const a = document.createElement('a');
      a.href = URL.createObjectURL(await resp.blob());
      a.download = name;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    }
    const run = {
      open(a) {
        if (a.search) session.set(GOTO, { path: a.path, tab: a.tab, search: a.search });
        save();
        const url = a.path + (a.tid ? '?tid=' + encodeURIComponent(a.tid) : '') + (a.tab && a.tab !== 'status' ? '#' + a.tab : '');
        const same = a.path === location.pathname && !a.tid;
        location.href = url;
        if (same) location.reload();
      },
      async export(a) { await download(await post('/api/ai/export', { query: a.query })); return 'Файл скачан'; },
      async route(a) {
        const r = await fetch('/api/incassation/route-plan/export.xlsx' + (a.keys.length ? '?keys=' + encodeURIComponent(a.keys.join(',')) : ''));
        await download(r.ok ? r : await fail(r));
        return 'Файл скачан';
      },
      async plan_status(a) {
        let done = 0;
        try {
          for (const id of a.ids) { await post(`/api/incassation/queue/${encodeURIComponent(id)}/status`, { status: a.status }); done++; }
        } catch (e) { throw new Error(`${e.message} (выполнено ${done} из ${a.ids.length})`); }
        return `Готово: ${done}`;
      },
      async plan_refresh() { await post('/api/incassation/queue/refresh'); return 'План пересчитан'; },
    };

    function showActions(actions) {
      if (!actions || !actions.length) return;
      const box = add('', 'ai-acts');
      actions.forEach((a) => {
        if (!run[a.type]) return;
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'ai-act';
        b.innerHTML = `${icon(a.type === 'open' ? 'open' : a.confirm ? 'check' : 'file')}<span>${esc(a.label)}</span>`;
        box.appendChild(b);
        const go = async () => {
          b.disabled = true;
          b.lastElementChild.textContent = a.type === 'open' ? a.label : 'Выполняю…';
          try {
            const msg = await run[a.type](a);
            b.lastElementChild.textContent = msg ? `${a.label} — ${msg.toLowerCase()}` : a.label;
            if (!a.confirm) b.disabled = false;
          } catch (e) {
            b.lastElementChild.textContent = a.label;
            b.disabled = false;
            error(e.message);
          }
        };
        b.onclick = () => {
          if (!a.confirm) { go(); return; }
          b.disabled = true;
          const c = document.createElement('div');
          c.className = 'ai-confirm';
          c.innerHTML = `<b>${esc(a.label)}?</b><ul>${(a.details || []).map((d) => `<li>${esc(d)}</li>`).join('')}</ul>
            <div class="ai-row"><button type="button" class="ai-act primary">Подтвердить</button><button type="button" class="ai-act">Отмена</button></div>`;
          b.after(c);
          const [yes, no] = c.querySelectorAll('button');
          yes.onclick = () => { c.remove(); go(); };
          no.onclick = () => { c.remove(); b.disabled = false; };
          scroll();
        };
      });
      scroll();
    }

    // ── Диалог ──────────────────────────────────────────────
    function pageInfo() {
      const q = new URLSearchParams(location.search);
      const tab = document.querySelector('.section-tab.active');
      return { path: location.pathname, tab: tab ? tab.dataset.tab : null, tid: q.get('tid'), atm_id: q.get('id') };
    }

    async function chat(onStep) {
      const r = await fetch('/api/ai/chat', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ messages: history.slice(-16).map(({ role, content }) => ({ role, content })), page: pageInfo() }),
      });
      if (!r.ok) await fail(r);
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = '', answer = null;
      for (;;) {
        const { value, done } = await reader.read();
        buf += dec.decode(value || new Uint8Array(), { stream: !done });
        const parts = buf.split('\n');
        buf = parts.pop();
        for (const line of parts) {
          if (!line.trim()) continue;
          const e = JSON.parse(line);
          if (e.type === 'step') onStep(e.label);
          else if (e.type === 'error') throw new Error(e.message);
          else if (e.type === 'answer') answer = e;
        }
        if (done) break;
      }
      if (!answer) throw new Error('Связь прервалась. Попробуйте ещё раз.');
      return answer;
    }

    async function ask(text) {
      text = (text || '').trim();
      if (!text || busy) return;
      const mine = generation;
      ta.value = '';
      grow();
      busy = true;
      send.disabled = true;
      const bubble = add(esc(text), 'ai-msg me');
      history.push({ role: 'user', content: text, text });
      showChips();
      const work = add('<div class="ai-typing"><i></i><i></i><i></i></div><span>Думаю…</span>', 'ai-work');
      try {
        const d = await chat((label) => { work.lastElementChild.textContent = `${label}…`; });
        if (mine !== generation) return;
        work.remove();
        if (d.sent) bubble.insertAdjacentHTML('afterend', `<details class="ai-sent"><summary>что ушло в ИИ</summary><div>${esc(d.sent)}</div></details>`);
        add(markdown(d.text), 'ai-msg bot');
        showActions(d.actions);
        history.push({ role: 'assistant', content: d.raw, text: d.text });
      } catch (e) {
        if (mine !== generation) return;
        work.remove();
        history.pop();
        error(e.message || 'ИИ сейчас недоступен', () => { bubble.remove(); ask(text); });
      } finally {
        if (mine === generation) {
          busy = false;
          send.disabled = !ta.value.trim();
          save();
        }
      }
    }

    function reset() {
      generation++;
      busy = false;
      history = [];
      feed.innerHTML = '';
      greet();
      save();
    }
    function greet() {
      add('<p>Здравствуйте! Спросите о банкоматах, инкассации, экономии, кассе или кассирах. Могу посчитать, сравнить, собрать Excel и открыть нужную страницу.</p>', 'ai-msg bot');
      showChips();
    }
    function open(v) {
      root.classList.toggle('open', v);
      fab.setAttribute('aria-expanded', String(v));
      if (v) {
        root.classList.add('seen');
        try { localStorage.setItem('ai-seen', '1'); } catch (_) { /* нет хранилища */ }
        scroll();
        setTimeout(() => ta.focus(), 250);
      }
      save();
    }
    function grow() { ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 120) + 'px'; }

    fab.onclick = () => open(!root.classList.contains('open'));
    $('[data-act="close"]').onclick = () => open(false);
    $('[data-act="reset"]').onclick = reset;
    ta.addEventListener('input', () => { grow(); send.disabled = busy || !ta.value.trim(); });
    ta.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); ask(ta.value); }
    });
    send.onclick = () => ask(ta.value);
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && root.classList.contains('open')) open(false); });
    try { if (localStorage.getItem('ai-seen')) root.classList.add('seen'); } catch (_) { /* нет хранилища */ }

    if (history.length) history.forEach((m) => add(m.role === 'user' ? esc(m.text) : markdown(m.text), `ai-msg ${m.role === 'user' ? 'me' : 'bot'}`));
    else greet();
    if (saved && saved.user === info.user && saved.open) open(true);
  }

  async function init() {
    applyGoto();
    try {
      const r = await fetch('/api/ai/status');
      const info = r.ok ? await r.json() : null;
      if (info && info.enabled) start(info);
    } catch (_) { /* сервер недоступен — помощника просто нет */ }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
