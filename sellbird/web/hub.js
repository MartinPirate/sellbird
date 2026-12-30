// ── Products hub: every product on one page ──
//
// Loaded only by the hub (sellbird/hub.py), after auth.js and before app.js.
// The page is the normal dashboard; this adds a project picker and an "All
// projects" overview, and sends the page's /api/ calls for the chosen project
// to /p/<slug>/api/..., which the hub forwards to that product's own
// dashboard. The hub token stays the only one this tab ever holds.

(function () {
  const PROJECT_KEY = 'sellbird-hub-project';
  const SLUG_RE = /^[a-z0-9][a-z0-9-]{0,39}$/;
  const ALL = 'all';
  const REFRESH_MS = 30000;

  function valid(slug) { return slug === ALL || SLUG_RE.test(slug || ''); }

  function chosenProject() {
    const fromUrl = new URLSearchParams(window.location.search).get('project');
    if (valid(fromUrl)) return fromUrl;
    try {
      const saved = localStorage.getItem(PROJECT_KEY);
      if (valid(saved)) return saved;
    } catch { /* private mode */ }
    return ALL;
  }

  // Remember the hub token in this browser, so a new tab or a bookmark opens
  // unlocked, like an app that runs all the time. A product dashboard keeps
  // its token per tab (auth.js); the hub only answers on this machine, and a
  // refused token is forgotten here as well as in the tab.
  const REMEMBER_KEY = 'sellbird-hub-token';
  try {
    const tabToken = authToken();
    if (tabToken) localStorage.setItem(REMEMBER_KEY, tabToken);
    else {
      const remembered = localStorage.getItem(REMEMBER_KEY);
      if (remembered) setAuthToken(remembered);
    }
  } catch { /* private mode: this tab only */ }
  const baseSet = setAuthToken;
  setAuthToken = function (token) {
    const ok = baseSet(token);
    if (ok) { try { localStorage.setItem(REMEMBER_KEY, token); } catch { /* private mode */ } }
    return ok;
  };
  const baseClear = clearAuthToken;
  clearAuthToken = function () {
    baseClear();
    try { localStorage.removeItem(REMEMBER_KEY); } catch { /* private mode */ }
  };

  const project = chosenProject();
  try { localStorage.setItem(PROJECT_KEY, project); } catch { /* private mode */ }

  // The page's API calls, sent to the chosen project. With none chosen there
  // is no product to ask, so app.js gets an empty answer without a request.
  const baseFetch = authFetch;
  authFetch = function (path, opts) {
    if (typeof path === 'string' && path.startsWith('/api/')) {
      if (project === ALL) {
        return Promise.resolve(new Response(JSON.stringify({error: 'pick_project'}),
          {status: 404, headers: {'Content-Type': 'application/json'}}));
      }
      return baseFetch('/p/' + project + path, opts);
    }
    return baseFetch(path, opts);
  };

  function switchTo(slug) {
    if (!valid(slug)) return;
    try { localStorage.setItem(PROJECT_KEY, slug); } catch { /* private mode */ }
    const hash = slug === ALL ? '' : (slug === project ? window.location.hash : '#today');
    window.location.assign('/?project=' + encodeURIComponent(slug) + hash);
  }

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (c) => (
      {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  }

  function num(value) {
    return value == null ? '–' : Number(value).toLocaleString();
  }

  const chevron = '<svg class="hub-chev" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>';

  // ── The picker, in the header ──

  function buildPicker(projects) {
    const row = document.querySelector('.brandrow');
    if (!row || document.getElementById('hub-picker')) return;
    const current = projects.find((p) => p.slug === project);
    const label = current ? current.name : 'All projects';
    const options = [{slug: ALL, name: 'All projects', running: null,
                      counts: {drafts: projects.reduce((n, p) => n + (p.counts.drafts || 0), 0)}}]
      .concat(projects);
    const wrap = document.createElement('div');
    wrap.className = 'hub-picker';
    wrap.id = 'hub-picker';
    wrap.innerHTML =
      '<button type="button" class="hub-picker-btn" aria-haspopup="listbox" aria-expanded="false" ' +
      'aria-label="Project: ' + esc(label) + '. Change project">' +
      '<span class="hub-picker-kicker">Project</span><span class="hub-picker-name">' + esc(label) +
      '</span>' + chevron + '</button>' +
      '<ul class="hub-menu" role="listbox" aria-label="Projects" hidden>' +
      options.map((p) => {
        const dot = p.running == null ? '' :
          '<span class="status-dot ' + (p.running ? 'running' : '') + '" aria-hidden="true"></span>';
        const drafts = p.counts && p.counts.drafts ?
          '<span class="hub-count" title="Drafts waiting">' + num(p.counts.drafts) + '</span>' : '';
        return '<li role="option" tabindex="-1" data-slug="' + esc(p.slug) + '" aria-selected="' +
          (p.slug === project) + '">' + dot + '<span class="hub-opt-name">' + esc(p.name) +
          '</span>' + drafts + '</li>';
      }).join('') + '</ul>';
    const brand = row.querySelector('.brandbtn');
    brand.insertAdjacentElement('afterend', wrap);

    const btn = wrap.querySelector('.hub-picker-btn');
    const menu = wrap.querySelector('.hub-menu');
    const items = () => Array.from(menu.querySelectorAll('[role="option"]'));
    function open() {
      menu.hidden = false;
      btn.setAttribute('aria-expanded', 'true');
      (menu.querySelector('[aria-selected="true"]') || items()[0]).focus();
    }
    function close(focusBtn) {
      menu.hidden = true;
      btn.setAttribute('aria-expanded', 'false');
      if (focusBtn) btn.focus();
    }
    btn.addEventListener('click', () => (menu.hidden ? open() : close(false)));
    btn.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); }
    });
    menu.addEventListener('click', (e) => {
      const li = e.target.closest('[role="option"]');
      if (li) switchTo(li.dataset.slug);
    });
    menu.addEventListener('keydown', (e) => {
      const list = items();
      const at = list.indexOf(document.activeElement);
      if (e.key === 'ArrowDown') { e.preventDefault(); list[Math.min(at + 1, list.length - 1)].focus(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); list[Math.max(at - 1, 0)].focus(); }
      else if (e.key === 'Home') { e.preventDefault(); list[0].focus(); }
      else if (e.key === 'End') { e.preventDefault(); list[list.length - 1].focus(); }
      else if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); if (at >= 0) switchTo(list[at].dataset.slug); }
      else if (e.key === 'Escape' || e.key === 'Tab') close(e.key === 'Escape');
    });
    document.addEventListener('click', (e) => { if (!wrap.contains(e.target)) close(false); });
  }

  // ── All projects ──

  function overviewHtml(projects) {
    const total = (key) => projects.reduce((n, p) => n + (p.counts[key] || 0), 0);
    const stat = (label, value, hot) =>
      '<div class="stat' + (hot ? ' hub-hot' : '') + '"><span>' + esc(label) + '</span>' +
      '<div class="stat-main"><b class="v' + (value ? '' : ' zero') + '">' + num(value) + '</b></div></div>';
    const card = (p) => {
      const c = p.counts;
      const status = !p.reachable
        ? '<span class="badge t-bad" title="Its dashboard isn\'t answering">Offline</span>'
        : p.running
          ? '<span class="badge t-good" title="Its heartbeat is finding, writing and sending">Running</span>'
          : '<span class="badge t-idle" title="Its heartbeat is stopped">Stopped</span>';
      const figure = (label, value, hot) =>
        '<div class="hub-fig' + (hot && value ? ' hot' : '') + '"><b>' + num(value) + '</b><span>' +
        esc(label) + '</span></div>';
      const primary = c.drafts ? 'btn-primary' : 'btn-secondary';
      return '<article class="hub-card" data-slug="' + esc(p.slug) + '">' +
        '<header><div><h2>' + esc(p.name) + '</h2>' +
        (p.website ? '<p class="hub-site">' + esc(p.website.replace(/^https?:\/\//, '').replace(/\/$/, '')) + '</p>' : '') +
        '</div>' + status + '</header>' +
        '<div class="hub-figs">' + figure('Drafts waiting', c.drafts, true) + figure('Prospects', c.prospects) +
        figure('Companies', c.companies) + figure('Sent', c.sent) + '</div>' +
        '<footer><span class="hub-delivery">' + esc(p.delivery) + '</span>' +
        '<button type="button" class="btn btn-sm ' + primary + '" data-open="' + esc(p.slug) + '">Open ' +
        esc(p.name) + '</button></footer></article>';
    };
    return '<div class="section-head"><div><h1 tabindex="-1">All projects</h1>' +
      '<p>Every product Sellbird works on. Open one to review its drafts, people and settings.</p></div></div>' +
      '<div class="stats">' + stat('Drafts waiting', total('drafts'), total('drafts') > 0) +
      stat('Approved to send', total('approved')) + stat('Sent', total('sent')) +
      stat('Prospects', total('prospects')) + stat('Companies', total('companies')) + '</div>' +
      '<div class="hub-grid">' + projects.map(card).join('') + '</div>';
  }

  function renderOverview(projects) {
    const inner = document.getElementById('inner');
    if (!inner) return;
    let el = document.getElementById('hub-overview');
    if (!el) {
      el = document.createElement('div');
      el.id = 'hub-overview';
      el.addEventListener('click', (e) => {
        const b = e.target.closest('[data-open]');
        if (b) switchTo(b.dataset.open);
      });
      inner.prepend(el);
    }
    el.innerHTML = overviewHtml(projects);
    document.title = 'All projects · Sellbird';
  }

  function renderEngineBanner(current) {
    const inner = document.getElementById('inner');
    const old = document.getElementById('hub-banner');
    if (old) old.remove();
    if (!inner || !current || current.reachable) return;
    const el = document.createElement('div');
    el.id = 'hub-banner';
    el.className = 'hub-banner';
    el.setAttribute('role', 'status');
    el.innerHTML = '<b>' + esc(current.name) + ' isn\'t answering.</b> Start it in a terminal: ' +
      '<code>sellbird products start ' + esc(current.slug) + '</code>';
    inner.prepend(el);
  }

  async function loadProjects() {
    let r;
    try { r = await baseFetch('/hub/api/projects'); } catch { return null; }
    if (typeof lockIfRefused === 'function' && await lockIfRefused(r)) return null;
    if (!r.ok) return null;
    const data = await r.json().catch(() => null);
    return data && Array.isArray(data.projects) ? data.projects : null;
  }

  async function refresh() {
    const projects = await loadProjects();
    if (!projects) return;
    if (project !== ALL && !projects.some((p) => p.slug === project)) { switchTo(ALL); return; }
    buildPicker(projects);
    if (project === ALL) renderOverview(projects);
    else renderEngineBanner(projects.find((p) => p.slug === project));
  }

  function start() {
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = '/static/hub.css';
    document.head.appendChild(link);
    document.body.classList.add(project === ALL ? 'hub-all' : 'hub-one');
    // The lock screen: how to unlock the hub, not a single product's dashboard.
    const howto = document.getElementById('lock-howto');
    if (howto) {
      howto.innerHTML = 'This browser unlocks once. In the Sellbird folder, run ' +
        '<code>sellbird products hub --url</code> and open the link it prints, or paste the ' +
        'token from <code>products/hub-token</code>:';
    }
    refresh();
    setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
