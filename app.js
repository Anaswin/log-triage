/* logtriage dashboard - React 18 + htm, no build step.
 *
 * The whole UI is three ideas: a rate chart for the window you picked, the
 * templates ranked by volume, and the alerts the detector raised. Clicking a
 * template opens its raw examples, because a template you cannot inspect is a
 * template you cannot trust.
 */

const html = htm.bind(React.createElement);
const { useState, useEffect, useCallback, useMemo } = React;

async function api(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) {
    throw new Error(`${response.status} ${response.statusText}`);
  }
  return response.json();
}

const ERROR_LEVELS = ["ERROR", "FATAL", "CRITICAL"];

function timeAgo(isoString) {
  if (!isoString) return "-";
  const then = new Date(isoString).getTime();
  const seconds = Math.max(0, Math.round((Date.now() - then) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

function clock(isoString) {
  if (!isoString) return "";
  return new Date(isoString).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function LevelPill({ level }) {
  const tone = ERROR_LEVELS.includes(level) ? "bad" : level === "WARN" ? "warn" : "ok";
  return html`<span class=${`pill pill-${tone}`}>${level}</span>`;
}

function StatCard({ label, value, hint, tone }) {
  return html`
    <div class=${`stat ${tone ? "stat-" + tone : ""}`}>
      <div class="stat-label">${label}</div>
      <div class="stat-value">${value}</div>
      <div class="stat-hint">${hint}</div>
    </div>
  `;
}

function RateChart({ series, windowMinutes, detectionWindowSeconds }) {
  const width = 760;
  const height = 220;
  const pad = { top: 18, right: 14, bottom: 26, left: 42 };
  const innerWidth = width - pad.left - pad.right;
  const innerHeight = height - pad.top - pad.bottom;

  const max = Math.max(1, ...series.map((point) => point.errors));
  const x = (index) =>
    pad.left + (series.length <= 1 ? 0 : (index / (series.length - 1)) * innerWidth);
  const y = (value) => pad.top + innerHeight - (value / max) * innerHeight;

  const line = series
    .map((point, index) => `${index ? "L" : "M"}${x(index).toFixed(1)},${y(point.errors).toFixed(1)}`)
    .join(" ");
  const area = `${line} L${x(series.length - 1).toFixed(1)},${pad.top + innerHeight} L${x(0).toFixed(
    1
  )},${pad.top + innerHeight} Z`;

  const tickValues = [0, Math.round(max / 2), max];
  const labelEvery = Math.max(1, Math.floor(series.length / 6));
  const detectionWidth = Math.min(
    innerWidth,
    (detectionWindowSeconds / 60 / Math.max(1, windowMinutes)) * innerWidth
  );

  return html`
    <svg class="chart" viewBox=${`0 0 ${width} ${height}`} preserveAspectRatio="none" role="img"
      aria-label="Errors per minute over the selected window">
      <defs>
        <linearGradient id="errorFill" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#f85149" stop-opacity="0.45" />
          <stop offset="100%" stop-color="#f85149" stop-opacity="0.02" />
        </linearGradient>
      </defs>

      ${tickValues.map(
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
          ? html`<circle cx=${x(index)} cy=${y(point.errors)} r="2.2" class="dot">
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

function TemplateDrawer({ detail, onClose }) {
  if (!detail) return null;
  return html`
    <div class="drawer-backdrop" onClick=${onClose}>
      <aside class="drawer" onClick=${(event) => event.stopPropagation()}>
        <header>
          <div>
            <div class="drawer-title">Template</div>
            <code class="drawer-template">${detail.template}</code>
          </div>
          <button class="icon" onClick=${onClose} aria-label="Close">x</button>
        </header>
        <dl class="drawer-meta">
          <div><dt>Service</dt><dd>${detail.service}</dd></div>
          <div><dt>Level</dt><dd><${LevelPill} level=${detail.level} /></dd></div>
          <div><dt>Total events</dt><dd>${detail.count}</dd></div>
          <div><dt>First seen</dt><dd>${timeAgo(detail.first_seen)}</dd></div>
          <div><dt>Last seen</dt><dd>${timeAgo(detail.last_seen)}</dd></div>
        </dl>
        <div class="drawer-title">Latest raw lines</div>
        <pre class="raw">${detail.examples.map((example) => `${example.ts}  ${example.message}`).join("\n")}</pre>
      </aside>
    </div>
  `;
}

function AlertsPanel({ alerts }) {
  if (!alerts.length) {
    return html`<div class="empty">No alerts yet. Run detection, or inject a demo burst.</div>`;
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
              <strong>${alert.count}</strong> events vs baseline
              <strong>${alert.baseline_mean}</strong>
              <span class="muted">z=${alert.z_score}</span>
              <span class="muted">via ${alert.channel}</span>
            </div>
          </li>
        `
      )}
    </ul>
  `;
}

function App() {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [minutes, setMinutes] = useState(60);
  const [live, setLive] = useState(true);
  const [busy, setBusy] = useState("");
  const [toast, setToast] = useState(null);
  const [detail, setDetail] = useState(null);

  const load = useCallback(async () => {
    try {
      const next = await api(`/api/overview?minutes=${minutes}`);
      setData(next);
      setError(null);
    } catch (problem) {
      setError(`Cannot reach the API: ${problem.message}`);
    }
  }, [minutes]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    if (!live) return undefined;
    const timer = setInterval(load, 5000);
    return () => clearInterval(timer);
  }, [live, load]);

  useEffect(() => {
    if (!toast) return undefined;
    const timer = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(timer);
  }, [toast]);

  const runAction = async (kind) => {
    setBusy(kind);
    try {
      const result = await api(kind === "scan" ? "/api/scan" : "/api/demo/burst", { method: "POST" });
      await load();
      setToast(
        kind === "scan"
          ? `Detection run finished: ${result.raised} new alert(s)`
          : `Injected ${result.ingested.ingested} error lines: ${result.raised} alert(s)`
      );
    } catch (problem) {
      setError(problem.message);
    } finally {
      setBusy("");
    }
  };

  const openTemplate = async (hash) => {
    try {
      setDetail(await api(`/api/templates/${hash}`));
    } catch (problem) {
      setError(problem.message);
    }
  };

  // ?template=<hash> deep-links straight to a template, so an alert in Slack
  // can point at the exact cluster that caused it.
  useEffect(() => {
    const hash = new URLSearchParams(window.location.search).get("template");
    if (hash) openTemplate(hash);
  }, []);

  const series = data?.series || [];
  const totals = data?.totals || { events: 0, errors: 0, templates: 0, alerts: 0 };
  const errorRate = totals.events ? ((totals.errors / totals.events) * 100).toFixed(1) : "0.0";
  const peak = useMemo(() => Math.max(0, ...series.map((point) => point.errors)), [series]);

  return html`
    <div class="shell">
      <header class="topbar">
        <div class="brand">
          <span class="logo">lt</span>
          <div>
            <h1>logtriage</h1>
            <p>Error clustering and spike detection for application logs</p>
          </div>
        </div>
        <div class="controls">
          <div class="segmented">
            ${[15, 60, 180].map(
              (value) => html`
                <button
                  key=${value}
                  class=${minutes === value ? "seg active" : "seg"}
                  onClick=${() => setMinutes(value)}
                >${value}m</button>
              `
            )}
          </div>
          <button class="ghost" onClick=${() => setLive(!live)}>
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

      ${error ? html`<div class="banner">${error}</div>` : null}
      ${toast ? html`<div class="banner banner-ok">${toast}</div>` : null}

      <section class="stats">
        <${StatCard} label="Events" value=${totals.events.toLocaleString()} hint=${`last ${minutes} min`} />
        <${StatCard}
          label="Errors"
          value=${totals.errors.toLocaleString()}
          hint=${`${errorRate}% of traffic - peak ${peak}/min`}
          tone="bad"
        />
        <${StatCard} label="Templates" value=${totals.templates.toLocaleString()} hint="distinct message shapes" />
        <${StatCard} label="Alerts" value=${totals.alerts.toLocaleString()} hint="spikes and new shapes" tone="warn" />
      </section>

      <section class="grid">
        <div class="card chart-card">
          <div class="card-head">
            <h2>Errors per minute</h2>
            <span class="muted">
              <span class="legend"><i></i>detection window</span>
              baseline: ${data?.detection.baseline_windows || 0} windows of
              ${Math.round((data?.detection.window_seconds || 300) / 60)} min, z >=
              ${data?.detection.z_threshold || 3}
            </span>
          </div>
          ${series.length ? html`<${RateChart}
            series=${series}
            windowMinutes=${minutes}
            detectionWindowSeconds=${data.detection.window_seconds}
          />` : html`<div class="empty">Waiting for data...</div>`}
        </div>

        <div class="card alerts-card">
          <div class="card-head">
            <h2>Alerts</h2>
            <span class="muted">newest first</span>
          </div>
          <${AlertsPanel} alerts=${data?.alerts || []} />
        </div>

        <div class="card table-card">
          <div class="card-head">
            <h2>Top templates</h2>
            <span class="muted">click a row for raw lines</span>
          </div>
          <table>
            <thead>
              <tr>
                <th class="col-level">Level</th>
                <th>Template</th>
                <th class="col-service">Service</th>
                <th class="num col-window">In window</th>
                <th class="num col-total">Total</th>
                <th class="num col-seen">Last seen</th>
              </tr>
            </thead>
            <tbody>
              ${(data?.top_templates || []).map(
                (row) => html`
                  <tr key=${row.hash} onClick=${() => openTemplate(row.hash)} class="row">
                    <td><${LevelPill} level=${row.level} /></td>
                    <td class="mono template-cell">${row.template}</td>
                    <td class="muted">${row.service}</td>
                    <td class="num">${row.count}</td>
                    <td class="num muted">${row.count_total}</td>
                    <td class="num muted">${timeAgo(row.last_seen)}</td>
                  </tr>
                `
              )}
            </tbody>
          </table>
        </div>

        <div class="card note-card">
          <div class="card-head"><h2>How detection works</h2></div>
          <ol class="notes">
            <li>
              Every line is parsed, then normalised: ids, timestamps, paths and numbers are replaced, so
              the same error from two requests becomes one template.
            </li>
            <li>
              Templates are counted in
              ${Math.round((data?.detection.window_seconds || 300) / 60)} minute windows.
              The last window is compared with the
              ${data?.detection.baseline_windows || 12} before it, per template.
            </li>
            <li>
              z = (count - mean) / max(std, 1). An alert needs z >=
              ${data?.detection.z_threshold || 3} and at least
              ${data?.detection.min_count || 5} events, so a quiet template cannot alert on noise.
            </li>
            <li>
              A template with no history that shows up at all is flagged as new, because "never seen
              before" is the signal you want first in an incident.
            </li>
            <li>Alerts post to Slack when a webhook is set; otherwise they land in data/slack_outbox.jsonl.</li>
          </ol>
        </div>
      </section>

      <footer class="footer">
        <span>${data ? `updated ${timeAgo(data.generated_at)}` : "connecting..."}</span>
        <span class="muted">
          ${data ? `database ${data.detection.slack === "webhook" ? "with Slack webhook" : "with local alert outbox"}` : ""}
        </span>
      </footer>

      <${TemplateDrawer} detail=${detail} onClose=${() => setDetail(null)} />
    </div>
  `;
}

ReactDOM.createRoot(document.getElementById("root")).render(html`<${App} />`);
