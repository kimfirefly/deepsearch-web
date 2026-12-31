/* DeepSearch 网页版 · 前端逻辑（无依赖） */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const qEl = $('q');
  const formEl = $('searchForm');
  const goEl = $('go');
  const resultsEl = $('results');
  const metaEl = $('meta');
  const emptyEl = $('empty');
  const errorEl = $('error');

  const STORE_KEY = 'deepsearch.billing.v1';
  let billing = loadBilling();     // { req, spend }

  let state = {
    afterDays: 0,
    lang: '',
    sort: 'score',
    count: 20,
    needContent: false,
    lastQuery: ''
  };

  // ---------------- 计费小账本（只在本机 localStorage，不上传） ----------------
  function loadBilling() {
    try {
      const raw = localStorage.getItem(STORE_KEY);
      if (raw) {
        const o = JSON.parse(raw);
        if (typeof o.req === 'number' && typeof o.spend === 'number') return o;
      }
    } catch (_) { /* ignore */ }
    return { req: 0, spend: 0 };
  }
  function saveBilling() {
    try { localStorage.setItem(STORE_KEY, JSON.stringify(billing)); } catch (_) {}
    $('billing').textContent =
      `本次会话：${billing.req} 次请求 · 估算 ￥${billing.spend.toFixed(3)}`;
  }
  function charge(price) {
    billing.req += 1;
    billing.spend += Number(price) || 0.005;
    saveBilling();
  }

  // ---------------- 小工具 ----------------
  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  function ymd(daysAgo) {
    const d = new Date(Date.now() - daysAgo * 86400000);
    return d.toISOString().slice(0, 10);
  }

  function fmtDate(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d)) return '';
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  }

  function hostOf(url) {
    try { return new URL(url).host; } catch (_) { return ''; }
  }
  function pathOf(url) {
    try {
      const u = new URL(url);
      const p = decodeURIComponent(u.pathname + u.search).replace(/\/$/, '');
      const parts = p.split('/').filter(Boolean).slice(0, 3);
      return parts.length ? ' › ' + parts.join(' › ') : '';
    } catch (_) { return ''; }
  }

  function showError(msg) {
    errorEl.textContent = msg;
    errorEl.hidden = false;
  }
  function clearError() {
    errorEl.hidden = true;
    errorEl.textContent = '';
  }

  // ---------------- 组装带过滤语法的 query ----------------
  function buildQuery() {
    let q = qEl.value.trim();
    if (!q) return '';
    const bits = [];
    if (state.afterDays > 0) bits.push(`after:${ymd(state.afterDays)}`);
    if (state.lang) bits.push(`lang:${state.lang}`);
    if (bits.length && !/(^|\s)(after|before|lang):/.test(q)) q = `${q} ${bits.join(' ')}`;
    return q.slice(0, 128);
  }

  // ---------------- 搜索 ----------------
  async function doSearch() {
    clearError();
    const payloadQuery = buildQuery();
    if (!payloadQuery) { qEl.focus(); return; }

    state.lastQuery = payloadQuery;
    emptyEl.hidden = true;
    metaEl.hidden = true;
    resultsEl.innerHTML = '<div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div>';
    goEl.disabled = true;
    const t0 = performance.now();

    try {
      const resp = await fetch('/api/search', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query: payloadQuery, count: state.count, need_content: state.needContent })
      });
      const j = await resp.json();

      if (!j.ok) {
        resultsEl.innerHTML = '';
        emptyEl.hidden = false;
        showError(`搜索失败（HTTP ${j.status || resp.status}）：${j.error || '未知错误'}`);
        return;
      }

      const results = (j.data && j.data.results) || [];
      const wall = Math.round(performance.now() - t0);
      renderMeta(results.length, j.cached, j.latencyMs != null ? j.latencyMs : wall);
      renderResults(results);

      if (j.billable) charge(j.pricePerRequest);
      else saveBilling();
    } catch (e) {
      resultsEl.innerHTML = '';
      emptyEl.hidden = false;
      showError('连不上本地服务：' + e.message + '\n（server.py 还在跑吗？）');
    } finally {
      goEl.disabled = false;
    }
  }

  function renderMeta(n, cached, latencyMs) {
    metaEl.hidden = false;
    $('metaCount').textContent = `共 ${n} 条结果`;
    const tag = $('metaCache');
    tag.textContent = cached ? '缓存命中' : '实时请求';
    tag.className = 'tag ' + (cached ? 'cache' : 'live');
    $('metaLatency').textContent = (latencyMs / 1000).toFixed(2) + 's';
  }

  function sortResults(list) {
    const arr = list.slice();
    if (state.sort === 'date') {
      arr.sort((a, b) => (Date.parse(b.date || 0) || 0) - (Date.parse(a.date || 0) || 0));
    } else {
      arr.sort((a, b) => (b.rerank_score || 0) - (a.rerank_score || 0));
    }
    return arr;
  }

  function renderResults(list) {
    if (!list.length) {
      resultsEl.innerHTML = '';
      emptyEl.hidden = false;
      emptyEl.innerHTML = '<p class="empty-title">没有匹配结果</p>' +
        '<p class="empty-sub">换个说法，或去掉 <code>site:</code> / <code>after:</code> 之类限定（空结果不计费）</p>';
      return;
    }

    resultsEl.innerHTML = sortResults(list).map((r, i) => {
      const score = typeof r.rerank_score === 'number' ? r.rerank_score : 0;
      const auth = typeof r.authority === 'number' ? r.authority : -1;
      const badges = [];
      if (score >= 1.5) badges.push('<span class="badge hi">高相关</span>');
      if (auth >= 3) badges.push('<span class="badge auth">权威</span>');
      if (auth === -1) badges.push('<span class="badge unknown">权威未知</span>');
      badges.push(`<span class="score muted">相关 ${score.toFixed(1)}</span>`);
      if (auth >= 0) badges.push(`<span class="score muted">权威 ${auth}</span>`);

      const icon = r.site_icon
        ? `<img class="favicon" src="${esc(r.site_icon)}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">`
        : '<span class="favicon"></span>';
      const text = r.snippet || r.summary || '';
      const date = fmtDate(r.date);

      return `
        <article class="card" data-i="${i}">
          <div class="card-head">
            ${icon}
            <span class="site">${esc(r.site_name || hostOf(r.url))}</span>
            <span class="crumb">${esc(hostOf(r.url) + pathOf(r.url))}</span>
          </div>
          <a class="card-title" href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">${esc(r.title || '(无标题)')}</a>
          <div class="card-text" title="点击展开长摘要">${esc(text)}</div>
          <div class="card-foot">
            ${date ? `<span>${date}</span>` : ''}
            ${badges.join('')}
            <button class="btn-mini" data-fetch="${i}">抓正文</button>
          </div>
        </article>`;
    }).join('');

    const sorted = sortResults(list);
    resultsEl.querySelectorAll('.card').forEach((card) => {
      const i = Number(card.dataset.i);
      const r = sorted[i];
      card.querySelector('.card-text').addEventListener('click', () => card.classList.toggle('expanded'));
      card.querySelector('[data-fetch]').addEventListener('click', (ev) => openContent(r, ev.currentTarget));
    });
  }

  // ---------------- 正文 ----------------
  async function openContent(r, btn) {
    const title = r.title || '正文';
    if (r.content && r.content.length > 40) {
      return showModal(title, r.url, r.content);
    }
    btn.disabled = true;
    btn.textContent = '抓取中…';
    try {
      const resp = await fetch('/api/fetch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: r.url })
      });
      const j = await resp.json();
      if (!j.ok) {
        showModal(title, r.url, `抓取失败（HTTP ${j.status || resp.status}）：${j.error || '未知错误'}`);
      } else {
        if (j.billable) charge(j.pricePerRequest); else saveBilling();
        r.content = (j.data && j.data.content) || '';
        showModal(j.data && j.data.title ? j.data.title : title, r.url, r.content || '(无正文)');
      }
    } catch (e) {
      showModal(title, r.url, '抓取失败：' + e.message);
    } finally {
      btn.disabled = false;
      btn.textContent = '抓正文';
    }
  }

  function showModal(title, url, body) {
    $('modalTitle').textContent = title;
    $('modalMeta').textContent = url || '';
    $('modalBody').textContent = body || '';
    $('modal').hidden = false;
  }
  function closeModal() { $('modal').hidden = true; }

  // ---------------- 事件绑定 ----------------
  formEl.addEventListener('submit', (e) => { e.preventDefault(); doSearch(); });

  $('timeChips').addEventListener('click', (e) => {
    const b = e.target.closest('.chip');
    if (!b) return;
    $('timeChips').querySelectorAll('.chip').forEach((c) => c.classList.remove('active'));
    b.classList.add('active');
    state.afterDays = Number(b.dataset.after || 0);
    if (state.lastQuery) doSearch();
  });

  $('lang').addEventListener('change', (e) => { state.lang = e.target.value; if (state.lastQuery) doSearch(); });
  $('sort').addEventListener('change', (e) => {
    state.sort = e.target.value;
    // 只重排已有结果，不花钱
    if (resultsEl.querySelector('.card')) {
      const cards = Array.from(resultsEl.querySelectorAll('.card'));
      const sorted = cards.slice().sort((a, b) => {
        const ga = Number(a.querySelector('.score')?.textContent.replace(/[^\d.]/g, '') || 0);
        const gb = Number(b.querySelector('.score')?.textContent.replace(/[^\d.]/g, '') || 0);
        return state.sort === 'score' ? gb - ga : 0;
      });
      if (state.sort === 'score') sorted.forEach((c) => resultsEl.appendChild(c));
      else if (state.lastQuery) doSearch();
    }
  });
  $('count').addEventListener('change', (e) => { state.count = Number(e.target.value); if (state.lastQuery) doSearch(); });
  $('needContent').addEventListener('change', (e) => { state.needContent = e.target.checked; if (state.lastQuery) doSearch(); });

  $('modalClose').addEventListener('click', closeModal);
  $('modal').addEventListener('click', (e) => { if (e.target.id === 'modal') closeModal(); });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeModal();
    if (e.key === '/' && document.activeElement !== qEl) { e.preventDefault(); qEl.focus(); }
  });

  // ---------------- 启动 ----------------
  saveBilling();
  fetch('/api/health').then((r) => r.json()).then((h) => {
    if (!h.hasKey) {
      showError('本地服务没拿到 API Key（keySource=' + (h.keySource || 'none') +
        '）。设置 DEEPSEEK_API_KEY 后重启 server.py。');
    }
  }).catch(() => {});

  const hashQ = decodeURIComponent(location.hash.replace(/^#q=/, ''));
  if (hashQ) { qEl.value = hashQ; doSearch(); }
})();
