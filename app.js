/* logtriage dashboard - React 18 + htm, no build step.
 *
 * Three ideas: the error rate for the window you picked, the templates ranked
 * by volume with filters on top, and the alerts the detector raised. Clicking a
 * template opens its raw lines, because a cluster you cannot inspect is a
 * cluster you cannot trust.
 */

const html = htm.bind(React.createElement);
const { useState, useEffect, useCallback, useMemo, useRef } = React;

const ERROR_LEVELS = ["ERROR", "FATAL", "CRITICAL"];
const LEVEL_FILTERS = [
  { id: "", label: "All levels" },
  { id: "error", label: "Errors" },
  { id: "warn", label: "Warnings" },
  { id: "info", label: "Info" },
];
const SORTS = [
  { id: "volume", label: "Most events" },
  { id: "recent", label: "Most recent" },
  { id: "name", label: "A to Z" },
];

/* ---------------------------------------------------------------- helpers */

async function api(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) {
    const detail = response.status === 404 ? "not found" : response.statusText || "request failed";
    throw new Error(`${response.status} ${detail}`);
  }
  return response.json();
}

function num(value) {
  return Number(value || 0).toLocaleString();
}

function timeAgo(isoString) {
  if (!isoString) return "never";
  const seconds = Math.max(0, Math.round((Date.now() - new Date(isoString).getTime()) / 1000));
  if (seconds < 5) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

function clock(isoString) {
  if (!isoString) return "";
  // 24 hour, so the axis labels and the raw-line stamps stay short and do not
  // depend on the browser's locale deciding to append AM/PM.
  return new Date(isoString).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}

function stamp(isoString) {
  if (!isoString) return "";
  const date = new Date(isoString);
  return `${date.toLocaleDateString([], { month: "short", day: "numeric" })} ${clock(isoString)}`;
}

function timeOnly(isoString) {
  if (!isoString) return "";
  return new Date(isoString).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function useMediaQuery(query) {
  const [matches, setMatches] = useState(() => (window.matchMedia ? window.matchMedia(query).matches : false));
  useEffect(() => {
    if (!window.matchMedia) return undefined;
    const list = window.matchMedia(query);
    const handler = (event) => setMatches(event.matches);
    if (list.addEventListener) list.addEventListener("change", handler);
    else list.addListener(handler);
    return () => {
      if (list.removeEventListener) list.removeEventListener("change", handler);
      else list.removeListener(handler);
    };
  }, [query]);
  return matches;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (error) {
    /* clipboard API needs a secure context; fall through to the old trick */
  }
  try {
    const holder = document.createElement("textarea");
    holder.value = text;
    holder.setAttribute("readonly", "");
    holder.style.position = "fixed";
    holder.style.top = "-1000px";
    holder.style.opacity = "0";
    document.body.appendChild(holder);
    holder.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(holder);
    return ok;
  } catch (error) {
    return false;
  }
}

/* ------------------------------------------------------------- primitives */

function LevelPill({ level }) {
  const tone = ERROR_LEVELS.includes(level) ? "bad" : level === "WARN" ? "warn" : level === "INFO" ? "ok" : "mute";
  return html`<span class=${`pill pill-${tone}`}>${level}</span>`;
}

function Skeleton({ width = "100%", height = "12px", radius = "6px" }) {
  return html`<span class="skeleton" style=${{ width, height, borderRadius: radius }} />`;
}

function EmptyState({ title, body, action }) {
  return html`
    <div class="empty">
      <div class="empty-title">${title}</div>
      ${body ? html`<p class="empty-body">${body}</p>` : null}
      ${action || null}
    </div>
  `;
}

function Stat({ label, value, hint, tone, loading }) {
  return html`
    <div class=${`stat ${tone ? "stat-" + tone : ""}`}>
      <div class="stat-label">${label}</div>
      ${loading
        ? html`<div class="stat-value"><${Skeleton} width="64px" height="26px" /></div>`
        : html`<div class="stat-value">${value}</div>`}
      <div class="stat-hint">${hint}</div>
    </div>
  `;
}

/* ------------------------------------------------------------------ chart */

function RateChart({ series, windowMinutes, detectionWindowSeconds, compact }) {
  // A narrow screen gets its own viewBox rather than a stretched one, so the
  // axis labels keep their proportions instead of being squashed.
  const width = compact ? 380 : 760;
  const height = compact ? 190 : 216;
  const pad = { top: 14, right: 10, bottom: 24, left: compact ? 30 : 40 };
  const innerWidth = width - pad.left - pad.right;
  const innerHeight = height - pad.top - pad.bottom;

  const max = Math.max(1, ...series.map((point) => point.errors));
  const x = (index) => pad.left + (series.length <= 1 ? 0 : (index / (series.length - 1)) * innerWidth);
  const y = (value) => pad.top + innerHeight - (value / max) * innerHeight;

  const line = series
    .map((point, index) => `${index ? "L" : "M"}${x(index).toFixed(1)},${y(point.errors).toFixed(1)}`)
    .join(" ");
  const area = `${line} L${x(series.length - 1).toFixed(1)},${pad.top + innerHeight} L${x(0).toFixed(
    1
  )},${pad.top + innerHeight} Z`;

  const ticks = [0, Math.round(max / 2), max];
  const labelEvery = Math.max(1, Math.floor(series.length / (compact ? 3 : 6)));
  const detectionWidth = Math.min(
    innerWidth,
    (detectionWindowSeconds / 60 / Math.max(1, windowMinutes)) * innerWidth
  );

  return html`
    <svg class="chart" viewBox=${`0 0 ${width} ${height}`} preserveAspectRatio="none" role="img"
      aria-label="Errors per minute over the selected window">
      <defs>
        <linearGradient id="errorFill" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#f85149" stop-opacity="0.42" />
          <stop offset="100%" stop-color="#f85149" stop-opacity="0.02" />
        </linearGradient>
      </defs>

      ${ticks.map(
        (value) => html`
          <line x1=${pad.left} x2=${width - pad.right} y1=${y(value)} y2=${y(value)} class="grid" />
          <text x=${pad.left - 8} y=${y(value) + 4} class="axis" text-anchor="end">${value}</text>
        `
      )}

      <rect
        class="detection-window"
        x=${width - pad.right - detectionWidth}
        y=${pad.top}
        width=${detectionWidth}
        height=${innerHeight}
      />

      <path d=${area} fill="url(#errorFill)" />
      <path d=${line} class="line" />

      ${series.map((point, index) =>
        point.errors > 0
          ? html`<circle cx=${x(index)} cy=${y(point.errors)} r="2.1" class="dot">
              <title>${clock(point.minute)} - ${point.errors} errors of ${point.total} events</title>
            </circle>`
          : null
      )}

      ${series.map((point, index) => {
        if (index % labelEvery !== 0) return null;
        const anchor = index === 0 ? "start" : index === series.length - 1 ? "end" : "middle";
        return html`<text x=${x(index)} y=${height - 8} class="axis" text-anchor=${anchor}>${clock(
          point.minute
        )}</text>`;
      })}
    </svg>
  `;
}

function Sparkline({ points }) {
  if (!points || !points.length) return null;
  const width = 240;
  const height = 34;
  const max = Math.max(1, ...points.map((point) => point.count));
  const barWidth = width / points.length;
  return html`
    <svg class="spark" viewBox=${`0 0 ${width} ${height}`} preserveAspectRatio="none" role="img"
      aria-label="Events per minute for this template over the last hour">
      ${points.map((point, index) => {
        const barHeight = point.count ? Math.max(2, (point.count / max) * (height - 4)) : 0;
        return html`<rect
          x=${(index * barWidth).toFixed(2)}
          y=${(height - barHeight).toFixed(2)}
          width=${Math.max(1, barWidth - 1).toFixed(2)}
          height=${barHeight.toFixed(2)}
          class=${point.count ? "spark-bar" : "spark-bar spark-empty"}
        ><title>${clock(point.minute)} - ${point.count} events</title></rect>`;
      })}
    </svg>
  `;
}

/* ----------------------------------------------------------------- alerts */

function AlertsPanel({ alerts }) {
  if (!alerts.length) {
    return html`<${EmptyState}
      title="No alerts yet"
      body="The scanner runs every 30 seconds. Use Run detection to check right now, or Inject demo burst to watch it catch a new error shape."
    />`;
  }
  return html`
    <ul class="alerts">
      ${alerts.map(
        (alert) => html`
          <li class=${`alert alert-${alert.kind}`}>
            <div class="alert-head">
              <span class=${`badge ${alert.kind === "spike" ? "badge-bad" : "badge-new"}`}>
                ${alert.kind === "spike" ? "SPIKE" : "NEW"}
              </span>
              <span class="alert-service">${alert.service}</span>
              <span class="alert-when">${timeAgo(alert.created_at)}</span>
            </div>
            <code class="alert-template">${alert.template}</code>
            <div class="alert-stats">
              <span><strong>${num(alert.count)}</strong> events</span>
              <span>baseline <strong>${alert.baseline_mean}</strong></span>
              <span>z=${alert.z_score}</span>
              <span class="muted">via ${alert.channel}</span>
            </div>
          </li>
        `
      )}
    </ul>
  `;
}

/* -------------------------------------------------------------- filter bar */

function FilterBar({ search, onSearch, service, onService, level, onLevel, sort, onSort, services, matching, total, onClear, searchRef }) {
  const active = Boolean(search || service || level);
  return html`
    <div class="filters">
      <div class="field field-search">
        <span class="field-icon" aria-hidden="true">/</span>
        <input
          ref=${searchRef}
          type="search"
          value=${search}
          placeholder="Search templates"
          aria-label="Search templates"
          onInput=${(event) => onSearch(event.target.value)}
        />
      </div>

      <label class="field">
        <span class="field-label">Service</span>
        <select value=${service} onChange=${(event) => onService(event.target.value)} aria-label="Filter by service">
          <option value="">All services</option>
          ${services.map(
            (item) => html`<option key=${item.service} value=${item.service}>
              ${item.service} (${num(item.events)})
            </option>`
          )}
        </select>
      </label>

      <label class="field">
        <span class="field-label">Level</span>
        <select value=${level} onChange=${(event) => onLevel(event.target.value)} aria-label="Filter by level">
          ${LEVEL_FILTERS.map((item) => html`<option key=${item.id || "all"} value=${item.id}>${item.label}</option>`)}
        </select>
      </label>

      <label class="field">
        <span class="field-label">Sort</span>
        <select value=${sort} onChange=${(event) => onSort(event.target.value)} aria-label="Sort templates">
          ${SORTS.map((item) => html`<option key=${item.id} value=${item.id}>${item.label}</option>`)}
        </select>
      </label>

      <div class="filter-meta">
        <span class="muted">${num(matching)} of ${num(total)}</span>
        ${active
          ? html`<button class="ghost small" onClick=${onClear}>Clear</button>`
          : null}
      </div>
    </div>
  `;
}

/* ----------------------------------------------------------- template list */

function TemplateList({ rows, onOpen, loading, filtersActive, onClear }) {
  if (loading && !rows.length) {
    return html`
      <div class="tpl-list" aria-busy="true">
        ${[0, 1, 2, 3, 4, 5].map(
          (index) => html`
            <div class="tpl-row tpl-skeleton" key=${index}>
              <${Skeleton} width="52px" height="16px" radius="999px" />
              <${Skeleton} width=${index % 2 ? "68%" : "84%"} height="12px" />
              <${Skeleton} width="80px" height="12px" />
              <${Skeleton} width="44px" height="12px" />
            </div>
          `
        )}
      </div>
    `;
  }

  if (!rows.length) {
    return filtersActive
      ? html`<${EmptyState}
          title="No templates match those filters"
          body="Try a shorter search, a different service, or all levels."
          action=${html`<button class="ghost" onClick=${onClear}>Clear filters</button>`}
        />`
      : html`<${EmptyState}
          title="No templates yet"
          body="Point WATCH_DIR at a folder of logs, POST lines to /api/ingest, or click Inject demo burst."
        />`;
  }

  return html`
    <div class="tpl-list" role="list">
      <div class="tpl-head" aria-hidden="true">
        <span>Level</span>
        <span>Template</span>
        <span>Service</span>
        <span class="num">Events</span>
        <span class="num">Last seen</span>
      </div>
      ${rows.map(
        (row) => html`
          <button class="tpl-row" key=${row.hash} role="listitem" onClick=${() => onOpen(row.hash)}
            title="Open the raw lines for this template">
            <span class="tpl-level"><${LevelPill} level=${row.level} /></span>
            <span class="tpl-template mono">${row.template}</span>
            <span class="tpl-service muted">${row.service}</span>
            <span class="tpl-count num">${num(row.count)}</span>
            <span class="tpl-seen num muted">${timeAgo(row.last_seen)}</span>
          </button>
        `
      )}
    </div>
  `;
}

/* ----------------------------------------------------------------- drawer */

function Drawer({ hash, onClose }) {
  const [detail, setDetail] = useState(null);
  const [error, setError] = useState(null);
  const [copied, setCopied] = useState("");

  useEffect(() => {
    let cancelled = false;
    setDetail(null);
    setError(null);
    api(`/api/templates/${hash}`)
      .then((next) => {
        if (!cancelled) setDetail(next);
      })
      .catch((problem) => {
        if (!cancelled) setError(problem.message);
      });
    return () => {
      cancelled = true;
    };
  }, [hash]);

  useEffect(() => {
    if (!copied) return undefined;
    const timer = setTimeout(() => setCopied(""), 2000);
    return () => clearTimeout(timer);
  }, [copied]);

  useEffect(() => {
    const onKey = (event) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const rawText = detail ? detail.examples.map((example) => `${example.ts}  ${example.message}`).join("\n") : "";

  const copy = async (what, text) => {
    const ok = await copyText(text);
    setCopied(ok ? what : "failed");
  };

  return html`
    <div class="drawer-backdrop" onClick=${onClose}>
      <aside class="drawer" role="dialog" aria-label="Template detail" onClick=${(event) => event.stopPropagation()}>
        <header class="drawer-head">
          <div class="drawer-heading">
            <span class="eyebrow">Template</span>
            ${detail
              ? html`<code class="drawer-template">${detail.template}</code>`
              : html`<${Skeleton} width="80%" height="16px" />`}
          </div>
          <button class="icon" onClick=${onClose} aria-label="Close template detail">Close</button>
        </header>

        ${error ? html`<div class="banner">Could not load this template: ${error}</div>` : null}

        ${detail
          ? html`
              <div class="drawer-meta">
                <div class="meta-chip"><span>Service</span><strong>${detail.service}</strong></div>
                <div class="meta-chip"><span>Level</span><${LevelPill} level=${detail.level} /></div>
                <div class="meta-chip"><span>Total events</span><strong>${num(detail.count)}</strong></div>
                <div class="meta-chip"><span>First seen</span><strong>${stamp(detail.first_seen)}</strong></div>
                <div class="meta-chip"><span>Last seen</span><strong>${timeAgo(detail.last_seen)}</strong></div>
              </div>

              <div class="drawer-section">
                <div class="drawer-section-head">
                  <span class="eyebrow">Last hour</span>
                  <span class="muted">events per minute</span>
                </div>
                <${Sparkline} points=${detail.series} />
              </div>

              <div class="drawer-section">
                <div class="drawer-section-head">
                  <span class="eyebrow">Raw lines</span>
                  <span class="drawer-actions">
                    <button class="ghost small" onClick=${() => copy("template", detail.template)}>
                      ${copied === "template" ? "Copied" : "Copy template"}
                    </button>
                    <button class="ghost small" onClick=${() => copy("raw", rawText)}>
                      ${copied === "raw" ? "Copied" : "Copy raw lines"}
                    </button>
                  </span>
                </div>
                <div class="raw" tabindex="0">
                  ${detail.examples.map(
                    (example, index) => html`
                      <div class="raw-line" key=${index}>
                        <span class="raw-num">${index + 1}</span>
                        <span class="raw-ts" title=${stamp(example.ts)}>${timeOnly(example.ts)}</span>
                        <span class="raw-msg">${example.message}</span>
                      </div>
                    `
                  )}
                </div>
                ${copied === "failed"
                  ? html`<p class="muted small">Your browser blocked the clipboard. Select the lines and copy them.</p>`
                  : null}
              </div>
            `
          : html`
              <div class="drawer-loading">
                <${Skeleton} width="100%" height="52px" />
                <${Skeleton} width="100%" height="34px" />
                <${Skeleton} width="100%" height="160px" />
              </div>
            `}
      </aside>
    </div>
  `;
}

/* -------------------------------------------------------------------- app */

function App() {
  const [overview, setOverview] = useState(null);
  const [templates, setTemplates] = useState({ templates: [], matching: 0, total: 0 });
  const [templatesLoading, setTemplatesLoading] = useState(true);
  const [error, setError] = useState(null);
  const [minutes, setMinutes] = useState(60);
  const [live, setLive] = useState(true);
  const [busy, setBusy] = useState("");
  const [toast, setToast] = useState(null);
  const [openHash, setOpenHash] = useState(null);

  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [service, setService] = useState("");
  const [level, setLevel] = useState("");
  const [sort, setSort] = useState("volume");

  const searchRef = useRef(null);
  const compact = useMediaQuery("(max-width: 720px)");

  useEffect(() => {
    const timer = setTimeout(() => setQuery(search.trim()), 250);
    return () => clearTimeout(timer);
  }, [search]);

  const loadOverview = useCallback(async () => {
    try {
      setOverview(await api(`/api/overview?minutes=${minutes}`));
      setError(null);
    } catch (problem) {
      setError(`Cannot reach the API: ${problem.message}`);
    }
  }, [minutes]);

  const loadTemplates = useCallback(async () => {
    const params = new URLSearchParams({ sort, limit: "200" });
    if (query) params.set("q", query);
    if (service) params.set("service", service);
    if (level) params.set("level", level);
    try {
      setTemplates(await api(`/api/templates?${params.toString()}`));
      setError(null);
    } catch (problem) {
      setError(`Cannot load templates: ${problem.message}`);
    } finally {
      setTemplatesLoading(false);
    }
  }, [query, service, level, sort]);

  useEffect(() => {
    loadOverview();
  }, [loadOverview]);

  useEffect(() => {
    setTemplatesLoading(true);
    loadTemplates();
  }, [loadTemplates]);

  useEffect(() => {
    if (!live) return undefined;
    const timer = setInterval(() => {
      loadOverview();
      loadTemplates();
    }, 5000);
    return () => clearInterval(timer);
  }, [live, loadOverview, loadTemplates]);

  useEffect(() => {
    if (!toast) return undefined;
    const timer = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(timer);
  }, [toast]);

  // "/" jumps to the search box, the way most tools of this shape behave.
  useEffect(() => {
    const onKey = (event) => {
      const typing = ["INPUT", "SELECT", "TEXTAREA"].includes(event.target.tagName);
      if (event.key === "/" && !typing) {
        event.preventDefault();
        if (searchRef.current) searchRef.current.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // ?template=<hash> deep-links to a cluster, so an alert can point at one.
  useEffect(() => {
    const hash = new URLSearchParams(window.location.search).get("template");
    if (hash) setOpenHash(hash);
  }, []);

  const runAction = async (kind) => {
    setBusy(kind);
    try {
      const result = await api(kind === "scan" ? "/api/scan" : "/api/demo/burst", { method: "POST" });
      await Promise.all([loadOverview(), loadTemplates()]);
      setToast(
        kind === "scan"
          ? `Detection run finished: ${result.raised} new alert(s)`
          : `Injected ${num(result.ingested.ingested)} error lines: ${result.raised} alert(s)`
      );
    } catch (problem) {
      setError(problem.message);
    } finally {
      setBusy("");
    }
  };

  const clearFilters = () => {
    setSearch("");
    setQuery("");
    setService("");
    setLevel("");
  };

  const series = overview?.series || [];
  const totals = overview?.totals || { events: 0, errors: 0, templates: 0, alerts: 0 };
  const services = overview?.services || [];
  const detection = overview?.detection || {};
  const loading = !overview;
  const errorShare = totals.events ? ((totals.errors / totals.events) * 100).toFixed(1) : "0.0";
  const peak = useMemo(() => Math.max(0, ...series.map((point) => point.errors)), [series]);
  const filtersActive = Boolean(query || service || level);
  const noData = !loading && totals.events === 0;

  return html`
    <div class="shell">
      <header class="topbar">
        <div class="brand">
          <span class="logo" aria-hidden="true">lt</span>
          <div class="brand-text">
            <h1>logtriage</h1>
            <p>Error clustering and spike detection for application logs</p>
          </div>
        </div>
        <div class="controls">
          <div class="segmented" role="group" aria-label="Time window">
            ${[15, 60, 180].map(
              (value) => html`
                <button
                  key=${value}
                  class=${minutes === value ? "seg active" : "seg"}
                  aria-pressed=${minutes === value}
                  onClick=${() => setMinutes(value)}
                >${value}m</button>
              `
            )}
          </div>
          <button class="ghost" onClick=${() => setLive(!live)} aria-pressed=${live}>
            ${live ? "Live" : "Paused"}
          </button>
          <button class="ghost" disabled=${busy === "scan"} onClick=${() => runAction("scan")}>
            ${busy === "scan" ? "Scanning..." : "Run detection"}
          </button>
          <button class="primary" disabled=${busy === "burst"} onClick=${() => runAction("burst")}>
            ${busy === "burst" ? "Injecting..." : "Inject demo burst"}
          </button>
        </div>
      </header>

      <div class="banner-slot" aria-live="polite">
        ${error ? html`<div class="banner">${error}</div>` : null}
        ${toast ? html`<div class="banner banner-ok">${toast}</div>` : null}
      </div>

      <section class="stats">
        <${Stat} label="Events" loading=${loading} value=${num(totals.events)} hint=${`last ${minutes} min`} />
        <${Stat}
          label="Errors"
          tone="bad"
          loading=${loading}
          value=${num(totals.errors)}
          hint=${`${errorShare}% of traffic - peak ${peak}/min`}
        />
        <${Stat} label="Templates" loading=${loading} value=${num(totals.templates)} hint="distinct message shapes" />
        <${Stat} label="Alerts" tone="warn" loading=${loading} value=${num(totals.alerts)} hint="spikes and new shapes" />
      </section>

      ${noData
        ? html`<section class="card empty-card">
            <${EmptyState}
              title="Nothing has been ingested yet"
              body="This dashboard reads whatever the tailer and the API have stored. Three ways to fill it: point WATCH_DIR at a folder of .log files and restart, POST lines to /api/ingest, or run the demo seed with python seed.py."
              action=${html`<button class="primary" onClick=${() => runAction("burst")}>Inject demo burst</button>`}
            />
          </section>`
        : html`
            <section class="grid">
              <div class="card chart-card">
                <div class="card-head">
                  <h2>Errors per minute</h2>
                  <span class="muted card-sub">
                    <span class="legend"><i></i>detection window</span>
                    baseline: ${detection.baseline_windows || 0} windows of
                    ${Math.round((detection.window_seconds || 300) / 60)} min, z >= ${detection.z_threshold || 3}
                  </span>
                </div>
                ${loading
                  ? html`<div class="chart-skeleton"><${Skeleton} width="100%" height="216px" radius="10px" /></div>`
                  : html`<${RateChart}
                      series=${series}
                      windowMinutes=${minutes}
                      detectionWindowSeconds=${detection.window_seconds || 300}
                      compact=${compact}
                    />`}
              </div>

              <div class="card alerts-card">
                <div class="card-head">
                  <h2>Alerts</h2>
                  <span class="muted">newest first</span>
                </div>
                ${loading ? html`<${Skeleton} width="100%" height="120px" radius="10px" />` : html`<${AlertsPanel} alerts=${overview.alerts || []} />`}
              </div>

              <div class="card table-card">
                <div class="card-head">
                  <h2>Templates</h2>
                  <span class="muted card-sub">click a row for its raw lines</span>
                </div>
                <${FilterBar}
                  search=${search}
                  onSearch=${setSearch}
                  service=${service}
                  onService=${setService}
                  level=${level}
                  onLevel=${setLevel}
                  sort=${sort}
                  onSort=${setSort}
                  services=${services}
                  matching=${templates.matching}
                  total=${templates.total}
                  onClear=${clearFilters}
                  searchRef=${searchRef}
                />
                <${TemplateList}
                  rows=${templates.templates}
                  loading=${templatesLoading}
                  filtersActive=${filtersActive}
                  onClear=${clearFilters}
                  onOpen=${setOpenHash}
                />
              </div>

              <div class="card note-card">
                <div class="card-head"><h2>How detection works</h2></div>
                <ol class="notes">
                  <li>
                    Every line is parsed, then normalised: ids, timestamps, paths and numbers are replaced, so
                    the same error from two requests becomes one template.
                  </li>
                  <li>
                    Templates are counted in ${Math.round((detection.window_seconds || 300) / 60)} minute windows.
                    The last window is compared with the ${detection.baseline_windows || 12} before it, per template.
                  </li>
                  <li>
                    z = (count - mean) / max(std, 1). An alert needs z >= ${detection.z_threshold || 3} and at
                    least ${detection.min_count || 5} events, so a quiet template cannot alert on noise.
                  </li>
                  <li>
                    A template with no history that shows up at all is flagged as new, because "never seen
                    before" is the signal you want first in an incident.
                  </li>
                  <li>Alerts post to Slack when a webhook is set; otherwise they land in data/slack_outbox.jsonl.</li>
                </ol>
              </div>
            </section>
          `}

      <footer class="footer">
        <span>${overview ? `updated ${timeAgo(overview.generated_at)}` : "connecting..."}</span>
        <span class="muted">${overview ? `${num(services.length)} services - ${detection.slack === "webhook" ? "Slack webhook" : "local alert outbox"}` : ""}</span>
      </footer>

      ${openHash ? html`<${Drawer} hash=${openHash} onClose=${() => setOpenHash(null)} />` : null}
    </div>
  `;
}

ReactDOM.createRoot(document.getElementById("root")).render(html`<${App} />`);
