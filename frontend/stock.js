/**
 * stock.js — per-stock detail page.
 * Hits /companies/<ticker>/live for fresh Yahoo Finance data and
 * /companies/<ticker>/news for headlines.
 */
const API_BASE = (typeof window !== 'undefined' && window.NEXUS_API)
  || 'http://localhost:5001/nexus/api';

const params = new URLSearchParams(window.location.search);
const ticker = (params.get('ticker') || '').toUpperCase();

function fmtMoney(n) {
  if (n == null) return '—';
  if (n >= 1e12) return `$${(n / 1e12).toFixed(2)}T`;
  if (n >= 1e9)  return `$${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6)  return `$${(n / 1e6).toFixed(1)}M`;
  return `$${Number(n).toFixed(0)}`;
}

function fmtNum(n, d = 2) {
  if (n == null) return '—';
  return Number(n).toFixed(d);
}

function fmtDate(t) {
  if (!t) return '';
  const d = typeof t === 'number' ? new Date(t * 1000) : new Date(t);
  if (isNaN(d.getTime())) return '';
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

async function init() {
  if (window.nexusAuthReady) await window.nexusAuthReady;

  if (!ticker) {
    document.getElementById('stock-title').textContent = 'No ticker specified';
    return;
  }

  document.getElementById('stock-title').textContent = ticker;

  // News and the chart don't wait for the price, and the price doesn't wait for them.
  loadSummary();
  renderChart(ticker);

  const getJSON = path => fetch(`${API_BASE}/companies/${encodeURIComponent(ticker)}${path}`)
    .then(r => r.ok ? r.json() : Promise.reject(r.status));
  const live = getJSON('/live').then(data => ({ data }), error => ({ error }));

  // Last night's data is quick to get. Show it until the live data comes in.
  const saved = await getJSON('').catch(() => null);
  if (saved) renderStock(fromSaved(saved), saved);

  const { data, error } = await live;
  if (data) {
    renderStock(data, saved);
  } else if (saved) {
    document.getElementById('stock-meta-change').textContent = 'last saved price';
  } else {
    document.getElementById('stock-description').textContent = error === 404
      ? `We couldn't find ${ticker}.`
      : "We couldn't load this company. Please try again in a minute.";
  }
}

// The saved company, with the field names of the live data.
function fromSaved(c) {
  return {
    ticker: c.ticker, companyName: c.name, description: c.description, sector: c.sector,
    website: c.website, price: c.price, currency: c.currency, marketCap: c.market_cap,
    trailingPE: c.pe_ratio, trailingEPS: c.eps, fullTimeEmployees: c.employees,
  };
}

async function loadNews() {
  const res = await fetch(`${API_BASE}/companies/${encodeURIComponent(ticker)}/news`).catch(() => null);
  stockNewsItems = res && res.ok ? await res.json() : [];
  renderNews(stockNewsItems);
}

function loadSummary() {
  if (!window.renderAISummary || !ticker) return;
  window.renderAISummary({
    kind: 'company',
    key: ticker,
    onData(data) {
      if (!data) {
        if (!stockNewsItems.length) loadNews();   // the summary failed
        return;
      }
      // The summary's `sources` IS the news list: its [N] links are 1-based
      // positions in it. So [N] always lands on the right card.
      stockNewsItems = data.sources || [];
      const cited = new Set();
      for (const b of (data.bullets || [])) {
        for (const i of (b.source_indices || [])) cited.add(i - 1);
      }
      renderNews(stockNewsItems, cited);
    },
  });
}

function splitTitleIntoTwoLines(name) {
  // Mockup pattern: last word in italic + slate. Skip if it looks weird
  // (single word, or last "word" is just a stock-class suffix like "(A)").
  if (!name) return name;
  const trimmed = name.replace(/\s+(Inc\.?|Corp\.?|Corporation|Ltd\.?|Limited|Holdings|Co\.?|Company|PLC|S\.A\.|N\.V\.)$/i, '');
  const idx = trimmed.lastIndexOf(' ');
  if (idx <= 0 || idx > trimmed.length - 2) return escapeHtml(name);
  const top = trimmed.slice(0, idx);
  const bot = trimmed.slice(idx + 1);
  // If the suffix we trimmed is non-empty, append it back to the italic line
  const suffix = name.slice(trimmed.length);
  return `${escapeHtml(top)}<span class="hero-title-italic">${escapeHtml(bot + suffix)}</span>`;
}

function renderStock(d, dbData) {
  document.title = `Nexus — ${d.ticker} ${d.companyName || ''}`;

  // Title — company name with last word italicized
  const titleEl = document.getElementById('stock-title');
  titleEl.innerHTML = splitTitleIntoTwoLines(d.companyName || d.ticker);

  // Eyebrow — ticker + sector or just ticker
  const eyebrowEl = document.getElementById('stock-eyebrow');
  eyebrowEl.textContent = d.sector ? `${d.ticker} · ${d.sector}` : d.ticker;

  // Description — cap at 3 sentences to avoid walls of text
  const descEl = document.getElementById('stock-description');
  if (d.description) {
    const sentences = d.description.match(/[^.!?]*[.!?]+/g) || [];
    descEl.textContent = sentences.length > 3
      ? sentences.slice(0, 3).join('').trim()
      : d.description;
  } else {
    descEl.textContent = '';
  }

  // Hero actions: website + track link
  const websiteEl = document.getElementById('stock-website');
  if (d.website) {
    websiteEl.href = d.website;
    websiteEl.style.display = 'inline-flex';
  } else {
    websiteEl.style.display = 'none';
  }

  const trackChipEl = document.getElementById('stock-track-link');
  const trackNameEl = document.getElementById('stock-track-name');
  if (dbData && dbData.investment_track) {
    const tr = dbData.investment_track;
    trackChipEl.href = `track.html?slug=${tr.slug}`;
    trackNameEl.textContent = tr.name;
    trackChipEl.style.display = 'inline-flex';
    if (tr.color) {
      document.documentElement.style.setProperty('--track-accent', tr.color);
    }
  } else {
    trackChipEl.style.display = 'none';
  }

  // Hero meta strip
  const priceEl = document.getElementById('stock-meta-price');
  const changeEl = document.getElementById('stock-meta-change');
  const mcapEl = document.getElementById('stock-meta-mcap');
  const peEl = document.getElementById('stock-meta-pe');

  priceEl.textContent = fmtPrice(d.price, d.currency);

  if (d.changePercent != null) {
    const pct = d.changePercent * 100;
    changeEl.textContent = `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`;
    changeEl.className = 'hero-meta-change ' + (pct >= 0 ? 'change-pos' : 'change-neg');
  } else {
    changeEl.textContent = '';
  }

  mcapEl.textContent = d.marketCap != null ? fmtMoney(d.marketCap) : '—';
  peEl.textContent = d.trailingPE != null ? fmtNum(d.trailingPE, 1) : '—';

  // Key stats grid — 52w range cell first (spans 2 cols, replaces the
  // standalone High/Low cells), then the rest in the usual order.
  const stats = [
    ['Open',           fmtPrice(d.open, d.currency)],
    ['Previous close', fmtPrice(d.previousClose, d.currency)],
    ['Day high',       fmtPrice(d.dayHigh, d.currency)],
    ['Day low',        fmtPrice(d.dayLow, d.currency)],
    ['Volume',         d.volume != null ? d.volume.toLocaleString() : '—'],
    ['Avg volume',     d.avgVolume != null ? d.avgVolume.toLocaleString() : '—'],
    ['EPS (TTM)',      fmtNum(d.trailingEPS)],
    ['Forward P/E',    fmtNum(d.forwardPE, 1)],
    ['Dividend yield', d.dividendYield != null ? `${(d.dividendYield * 100).toFixed(2)}%` : '—'],
    ['Beta',           fmtNum(d.beta)],
    ['Employees',      d.fullTimeEmployees != null ? d.fullTimeEmployees.toLocaleString() : '—'],
  ].filter(([, v]) => v !== '—');

  const rangeCellHtml = build52wStatCell(
    d.fiftyTwoWeekLow, d.fiftyTwoWeekHigh, d.price,
    d.changePercent, d.currency
  );

  document.getElementById('stats-grid').innerHTML = rangeCellHtml + stats.map(([k, v]) => `
    <div class="stat-cell">
      <div class="stat-label">${escapeHtml(k)}</div>
      <div class="stat-val">${escapeHtml(v)}</div>
    </div>
  `).join('');
}

function build52wStatCell(low, high, price, changePct, currency) {
  if (low == null || high == null || price == null) return '';
  const span = high - low;
  if (!(span > 0)) return '';
  const pct = Math.max(0, Math.min(1, (price - low) / span)) * 100;
  const positive = changePct == null || changePct >= 0;
  const cls = positive ? 'range-pos' : 'range-neg';
  const fromLow = ((price - low) / low) * 100;
  const toHigh  = ((high - price) / price) * 100;
  return `
    <div class="stat-cell stat-52w">
      <div class="stat-label">52 Week Range</div>
      <div class="range-bar-wide ${cls}">
        <span class="range-end range-end-low">${fmtPrice(low, currency)}</span>
        <div class="range-track-wide">
          <div class="range-marker" style="left:${pct.toFixed(1)}%"></div>
        </div>
        <span class="range-end range-end-high">${fmtPrice(high, currency)}</span>
      </div>
      <div class="stat-sub">${fromLow.toFixed(1)}% from low · ${toHigh.toFixed(1)}% to high</div>
    </div>
  `;
}

let stockNewsItems = [];

function renderNews(items, citedSet) {
  const wrap = document.getElementById('news-list');
  const sub = document.getElementById('news-count-sub');

  if (!items || items.length === 0) {
    wrap.innerHTML = '<div class="news-empty">No news returned for this ticker.</div>';
    if (sub) sub.textContent = '';
    return;
  }

  if (sub) sub.textContent = `${items.length} article${items.length !== 1 ? 's' : ''}`;

  // id="news-card-<i>" uses the original array index so summary.js citation
  // clicks always resolve to the correct card regardless of any future reorder.
  wrap.innerHTML = items.map((n, i) => {
    const isCited = citedSet ? citedSet.has(i) : false;
    const t = n.ticker ? escapeHtml(n.ticker) : '';
    const source = n.publisher ? escapeHtml(n.publisher) : '';
    const date = fmtDate(n.published);
    const link = n.link ? escapeHtml(n.link) : '#';
    const title = escapeHtml(n.title || '');
    const summary = n.summary ? escapeHtml(n.summary) : '';
    const image = n.image ? escapeHtml(n.image) : '';
    // Card numbering matches summary citations [N]
    const number = i + 1;

    return `
      <a class="news-item${isCited ? ' cited' : ''}" id="news-card-${i}" href="${link}" target="_blank" rel="noopener">
        ${image ? `<div class="news-thumb"><img src="${image}" alt="" loading="lazy" onerror="this.parentElement.style.display='none'"/></div>` : ''}
        <div class="news-item-body">
          <div class="news-item-meta">
            <span class="news-num">${number}</span>
            ${t ? `<span class="news-ticker-pill">${t}</span>` : ''}
            ${source ? `<span class="news-source">${source}</span>` : ''}
            ${date ? `<span class="news-dot">·</span><span class="news-date">${date}</span>` : ''}
            ${isCited ? `
              <span class="cited-badge">
                <svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2l2.4 7.4H22l-6.2 4.5 2.4 7.4L12 17l-6.2 4.3 2.4-7.4L2 9.4h7.6z"/></svg>
                Cited
              </span>
            ` : ''}
          </div>
          <div class="news-title">${title}</div>
          ${summary ? `<div class="news-summary">${summary}</div>` : ''}
        </div>
        <span class="news-external-icon" aria-hidden="true">↗</span>
      </a>
    `;
  }).join('');
}

function buildChartScript(ticker) {
  const isLight = document.documentElement.getAttribute('data-theme') === 'light';
  const script = document.createElement('script');
  script.type = 'text/javascript';
  script.src = 'https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js';
  script.async = true;
  script.innerHTML = JSON.stringify({
    allow_symbol_change: false,
    calendar: false,
    details: false,
    hide_side_toolbar: true,
    hide_top_toolbar: false,
    hide_legend: false,
    hide_volume: false,
    hotlist: false,
    interval: 'D',
    locale: 'en',
    save_image: true,
    style: '1',
    symbol: ticker,
    theme: isLight ? 'light' : 'dark',
    timezone: 'Etc/UTC',
    backgroundColor: isLight ? '#ffffff' : '#030712',
    gridColor: isLight ? 'rgba(46, 46, 46, 0.06)' : 'rgba(255, 255, 255, 0.04)',
    autosize: true,
  });
  return script;
}

function renderChart(ticker) {
  const container = document.querySelector('.tradingview-widget-container');
  container.appendChild(buildChartScript(ticker));

  // Re-render when theme toggles (TradingView doesn't support live theme updates)
  const observer = new MutationObserver(() => {
    container.innerHTML = '<div class="tradingview-widget-container__widget" style="height:100%;width:100%"></div>';
    container.appendChild(buildChartScript(ticker));
  });
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
}

init();
