'use strict';

// ---------------------------------------------------------------------------
// Configuration
// ---------------------------------------------------------------------------

const PREFS_KEY = 'jetson-monitor:prefs';
const DEFAULT_RANGE_MINUTES = 60;
const DEFAULT_INTERVAL_SEC = 5;
// Data is "stale" when the server snapshot hasn't changed for this many collection intervals.
const STALE_AFTER_INTERVALS = 3;
// A break wider than this many buckets is drawn as a gap rather than a connecting line.
const GAP_AFTER_BUCKETS = 3;

// Categorical slots (dark mode), validated for CVD separation. Color follows the
// entity: CPU is always slot 1 and GPU slot 2 wherever they appear.
const SERIES_COLORS = ['#338ced', '#e76624', '#00a888'];
const INK = {
    secondary: '#9c9c9c',
    grid: '#303030',
    axis: '#474747',
};

const num = v => (typeof v === 'number' && Number.isFinite(v) ? v : null);
const gpuOf = d => (d.gpu_metrics && !d.gpu_metrics.error ? d.gpu_metrics : {});
const mwToW = v => (v === null ? null : v / 1000);

// Every time series: how to read it from a live /metrics payload and a /history row.
const SERIES = {
    cpu:      { live: d => num(d.cpu_percent),                        hist: r => num(r.cpu_percent),     fmt: fmtPct,  pct: true },
    gpu:      { live: d => num(gpuOf(d).gpu_utilization),             hist: r => num(r.gpu_utilization), fmt: fmtPct,  pct: true },
    mem:      { live: d => num(d.memory_percent),                     hist: r => num(r.memory_percent),  fmt: fmtPct,  pct: true },
    swap:     { live: d => num(d.memory_pressure?.swap?.percent),     hist: r => num(r.swap_percent),    fmt: fmtPct,  pct: true },
    pressure: { live: d => num(d.memory_pressure?.memory_pressure),   hist: r => num(r.memory_pressure), fmt: fmtScore, pct: true },
    disk:     { live: d => num(d.disk_percent),                       hist: r => num(r.disk_percent),    fmt: fmtPct,  pct: true },
    cpuTemp:  { live: d => num(gpuOf(d).cpu_temperature),             hist: r => num(r.cpu_temperature), fmt: fmtTemp },
    gpuTemp:  { live: d => num(gpuOf(d).gpu_temperature),             hist: r => num(r.gpu_temperature), fmt: fmtTemp },
    power:    { live: d => mwToW(num(gpuOf(d).total_power)),          hist: r => mwToW(num(r.total_power)), fmt: fmtWatts },
    gpuPower: { live: d => mwToW(num(gpuOf(d).gpu_power)),            hist: r => mwToW(num(r.gpu_power)),   fmt: fmtWatts },
    netSent:  { live: d => num(d.network?.sent_speed),                hist: r => num(r.sent_speed),      fmt: fmtRate },
    netRecv:  { live: d => num(d.network?.recv_speed),                hist: r => num(r.recv_speed),      fmt: fmtRate },
};

// [warning, critical] thresholds. Values at or above a threshold take that level.
const THRESHOLDS = {
    cpu: [75, 90],
    gpu: [75, 90],
    mem: [80, 90],
    swap: [50, 80],
    pressure: [30, 70],
    disk: [80, 90],
    cpuTemp: [70, 85],
    gpuTemp: [70, 85],
};

const LEVEL_LABELS = {
    good: '✓ Normal',
    warning: '▲ Elevated',
    critical: '⚠ High',
};

const ALERT_NAMES = {
    cpu: 'CPU usage',
    gpu: 'GPU usage',
    mem: 'Memory usage',
    swap: 'Swap usage',
    pressure: 'Memory pressure',
    disk: 'Disk usage',
    cpuTemp: 'CPU temperature',
    gpuTemp: 'GPU temperature',
};

const CHARTS = {
    utilChart:  { series: [['cpu', 'CPU'], ['gpu', 'GPU']], yMax: 100, tick: v => `${v}%` },
    tempChart:  { series: [['cpuTemp', 'CPU'], ['gpuTemp', 'GPU']], tick: v => `${v}°C` },
    memChart:   { series: [['mem', 'Memory %'], ['swap', 'Swap %'], ['pressure', 'Pressure (score)']], yMax: 100, tick: v => `${v}` },
    powerChart: { series: [['power', 'Total'], ['gpuPower', 'GPU']], yMin: 0, tick: v => `${v} W` },
    netChart:   { series: [['netSent', 'Upload'], ['netRecv', 'Download']], yMin: 0, tick: v => fmtRate(v) },
};

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------

const state = {
    intervalSec: DEFAULT_INTERVAL_SEC,
    rangeMinutes: DEFAULT_RANGE_MINUTES,
    bucketSec: DEFAULT_INTERVAL_SEC,
    isJetson: null,
    pollTimer: null,
    historyRequest: 0,
    lastSampleTs: null,     // server timestamp string of the newest sample seen
    lastNewSampleAt: null,  // browser time (ms) when that sample first arrived
    lastFetchOk: null,
    latest: null,           // newest /metrics payload
    charts: {},
    prefs: loadPrefs(),
};

// One array of {x, y} per series. Every array is appended in lockstep so indices
// line up across series (the chart tooltip relies on this).
const store = Object.fromEntries(Object.keys(SERIES).map(k => [k, []]));

// ---------------------------------------------------------------------------
// Formatting
// ---------------------------------------------------------------------------

function fmtPct(v) { return `${v.toFixed(1)}%`; }
function fmtScore(v) { return v.toFixed(1); }
function fmtTemp(v) { return `${v.toFixed(1)}°C`; }
function fmtWatts(v) { return `${v < 10 ? v.toFixed(2) : v.toFixed(1)} W`; }

function fmtRate(bytesPerSec) {
    const v = Math.abs(bytesPerSec);
    if (v >= 1024 * 1024) return `${(bytesPerSec / 1024 / 1024).toFixed(1)} MB/s`;
    if (v >= 1024) return `${(bytesPerSec / 1024).toFixed(1)} KB/s`;
    return `${Math.round(bytesPerSec)} B/s`;
}

function fmtMB(mb) {
    return mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.round(mb)} MB`;
}

function fmtAgo(ms) {
    const s = Math.max(0, Math.round(ms / 1000));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

// Server sends "Xh Ym Zs"; show days once it gets long.
function fmtUptime(text) {
    const m = /^(\d+)h (\d+)m (\d+)s$/.exec(text || '');
    if (!m) return text || null;
    const hours = Number(m[1]);
    if (hours < 24) return `${hours}h ${m[2]}m`;
    return `${Math.floor(hours / 24)}d ${hours % 24}h ${m[2]}m`;
}

// Server timestamps are "YYYY-MM-DD HH:MM:SS" in the server's local time. Every
// point (live and historical) uses them, so the axis stays consistent even when
// the browser is in another timezone.
function parseTs(ts) {
    return new Date(ts.replace(' ', 'T')).getTime();
}

function fmtTick(ms) {
    const d = new Date(ms);
    const hm = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    if (state.rangeMinutes >= 1440) {
        return `${d.toLocaleDateString([], { weekday: 'short' })} ${hm}`;
    }
    return hm;
}

function levelFor(key, value) {
    const t = THRESHOLDS[key];
    if (!t || value === null) return null;
    if (value >= t[1]) return 'critical';
    if (value >= t[0]) return 'warning';
    return 'good';
}

// ---------------------------------------------------------------------------
// Preferences (localStorage)
// ---------------------------------------------------------------------------

function loadPrefs() {
    try {
        const p = JSON.parse(localStorage.getItem(PREFS_KEY) || '{}');
        return { range: p.range, hidden: p.hidden || {} };
    } catch {
        return { range: undefined, hidden: {} };
    }
}

function savePrefs() {
    const hidden = {};
    for (const [id, chart] of Object.entries(state.charts)) {
        hidden[id] = chart.data.datasets
            .filter((_, i) => !chart.isDatasetVisible(i))
            .map(ds => ds.seriesKey);
    }
    state.prefs = { range: state.rangeMinutes, hidden };
    try {
        localStorage.setItem(PREFS_KEY, JSON.stringify(state.prefs));
    } catch {
        // Private mode or storage full: preferences just won't persist.
    }
}

// ---------------------------------------------------------------------------
// Charts
// ---------------------------------------------------------------------------

function initCharts() {
    const legendClick = Chart.defaults.plugins.legend.onClick;

    for (const [id, cfg] of Object.entries(CHARTS)) {
        const hidden = new Set(state.prefs.hidden[id] || []);
        const datasets = cfg.series.map(([key, label], i) => ({
            label,
            seriesKey: key,
            data: store[key],
            borderColor: SERIES_COLORS[i],
            backgroundColor: SERIES_COLORS[i],
            borderWidth: 2,
            pointRadius: 0,
            pointHoverRadius: 4,
            tension: 0.2,
            spanGaps: false,
            hidden: hidden.has(key),
        }));

        state.charts[id] = new Chart(document.getElementById(id), {
            type: 'line',
            data: { datasets },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                parsing: false,
                normalized: true,
                interaction: { mode: 'index', intersect: false },
                scales: {
                    x: {
                        type: 'linear',
                        grid: { color: INK.grid },
                        border: { color: INK.axis },
                        ticks: {
                            color: INK.secondary,
                            maxRotation: 0,
                            autoSkip: true,
                            includeBounds: false,
                            callback: v => fmtTick(v),
                        },
                    },
                    y: {
                        min: cfg.yMin ?? (cfg.yMax ? 0 : undefined),
                        max: cfg.yMax,
                        grid: { color: INK.grid },
                        border: { color: INK.axis },
                        ticks: { color: INK.secondary, callback: cfg.tick, maxTicksLimit: 6 },
                    },
                },
                plugins: {
                    legend: {
                        labels: { color: INK.secondary, boxWidth: 12, boxHeight: 2, padding: 12 },
                        onClick(e, item, legend) {
                            legendClick.call(this, e, item, legend);
                            savePrefs();
                        },
                    },
                    tooltip: {
                        callbacks: {
                            title: items => items.length
                                ? new Date(items[0].parsed.x).toLocaleString()
                                : '',
                            label: ctx => {
                                const v = ctx.parsed.y;
                                const fmt = SERIES[ctx.dataset.seriesKey].fmt;
                                return `${ctx.dataset.label}: ${v === null ? '—' : fmt(v)}`;
                            },
                        },
                    },
                },
            },
        });
    }
}

function niceStepMs(rangeMs) {
    const minute = 60 * 1000;
    const steps = [1, 2, 5, 10, 15, 30, 60, 120, 180, 360, 720, 1440].map(m => m * minute);
    const target = rangeMs / 6;
    return steps.find(s => s >= target) || steps[steps.length - 1];
}

function refreshCharts() {
    const rangeMs = state.rangeMinutes * 60 * 1000;
    const end = state.lastSampleTs ? parseTs(state.lastSampleTs) : Date.now();
    const start = end - rangeMs;
    const step = niceStepMs(rangeMs);
    for (const chart of Object.values(state.charts)) {
        chart.options.scales.x.min = start;
        chart.options.scales.x.max = end;
        chart.options.scales.x.ticks.stepSize = step;
        // Start ticks on a round multiple of the step (whole local hours/minutes) instead of the window edge.
        chart.options.scales.x.afterBuildTicks = axis => {
            const offset = new Date(start).getTimezoneOffset() * 60 * 1000;
            const first = Math.ceil((start - offset) / step) * step + offset;
            const ticks = [];
            for (let t = first; t <= end; t += step) ticks.push({ value: t });
            axis.ticks = ticks;
        };
        chart.update('none');
    }
}

// ---------------------------------------------------------------------------
// Series store
// ---------------------------------------------------------------------------

function clearStore() {
    for (const arr of Object.values(store)) arr.length = 0;
}

function lastX() {
    const arr = store.cpu;
    return arr.length ? arr[arr.length - 1].x : null;
}

// Push one sample to every series, inserting a null break first if there was an outage.
function pushSample(x, valueFor) {
    const prev = lastX();
    const gapMs = Math.max(state.bucketSec, state.intervalSec) * GAP_AFTER_BUCKETS * 1000;
    if (prev !== null && x - prev > gapMs) {
        for (const arr of Object.values(store)) arr.push({ x: prev + 1, y: null });
    }
    for (const [key, arr] of Object.entries(store)) {
        arr.push({ x, y: valueFor(key) });
    }
}

function trimStore(endMs) {
    const cutoff = endMs - state.rangeMinutes * 60 * 1000;
    for (const arr of Object.values(store)) {
        let n = 0;
        while (n < arr.length && arr[n].x < cutoff) n++;
        if (n) arr.splice(0, n);
    }
}

// ---------------------------------------------------------------------------
// Rendering
// ---------------------------------------------------------------------------

function card(key) {
    return document.querySelector(`.metric-card[data-metric="${key}"]`);
}

function setCard(key, { value, level = null, chip = null, subtitle }) {
    const el = card(key);
    if (!el) return;
    const valueEl = el.querySelector('.metric-value');
    const statusEl = el.querySelector('.metric-status');
    const subEl = el.querySelector('.metric-subtitle');

    const missing = value === null || value === undefined;
    valueEl.textContent = missing ? '—' : value;
    valueEl.classList.toggle('unavailable', missing);

    el.classList.remove('level-warning', 'level-serious', 'level-critical');
    if (level && level !== 'good') el.classList.add(`level-${level}`);

    if (statusEl) {
        statusEl.className = 'metric-status';
        const text = chip ?? (level ? LEVEL_LABELS[level] : '');
        statusEl.textContent = missing && !chip ? '' : text;
        if (statusEl.textContent && level) statusEl.classList.add(`level-${level}`);
    }
    if (subEl && subtitle !== undefined) subEl.textContent = subtitle ?? '';
}

function renderSeriesCard(key, d, subtitle) {
    const v = SERIES[key].live(d);
    setCard(key, {
        value: v === null ? null : SERIES[key].fmt(v),
        level: levelFor(key, v),
        subtitle: v === null && subtitle === undefined ? 'Unavailable' : subtitle,
    });
}

function renderCards(d) {
    const gpu = d.gpu_metrics || {};
    const mp = d.memory_pressure || {};

    renderSeriesCard('cpu', d);
    renderSeriesCard('gpu', d, gpu.error ? gpu.error : '');
    renderSeriesCard('cpuTemp', d);
    renderSeriesCard('gpuTemp', d);

    const memInfo = mp.memory;
    renderSeriesCard('mem', d, memInfo && memInfo.total
        ? `${fmtMB(memInfo.available)} free of ${fmtMB(memInfo.total)}` : '');
    const swapInfo = mp.swap;
    renderSeriesCard('swap', d, swapInfo && swapInfo.total
        ? `${fmtMB(swapInfo.used)} of ${fmtMB(swapInfo.total)}` : 'No swap configured');
    renderSeriesCard('pressure', d, 'Score, 0–100');
    renderSeriesCard('disk', d);

    renderSeriesCard('power', d);
    renderSeriesCard('gpuPower', d);
    renderSeriesCard('netSent', d, d.network ? `Total sent: ${d.network.bytes_sent_human}` : '');
    renderSeriesCard('netRecv', d, d.network ? `Total received: ${d.network.bytes_recv_human}` : '');

    setCard('uptime', { value: fmtUptime(d.uptime) });

    const thermal = d.thermal_status || {};
    const throttled = thermal.status === 'Throttled';
    const details = [];
    if (thermal.cpu_throttled) details.push('CPU throttled');
    if (thermal.gpu_throttled) details.push('GPU throttled');
    const thermalText = {
        Normal: '✓ Normal',
        Throttled: '⚠ Throttled',
        Unknown: '? Unknown',
    }[thermal.status] || (thermal.status ? `? ${thermal.status}` : null);
    setCard('thermal', {
        value: thermalText,
        level: throttled ? 'critical' : null,
        chip: '',  // the value already carries the icon + word
        subtitle: details.length ? details.join(', ') : (thermal.status === 'Normal' ? 'No throttling' : 'Throttle state not reported'),
    });

    renderRails(gpu.power_rails);
    renderCores(d.cpu_cores);
}

function renderRails(rails) {
    const cardEl = document.getElementById('railsCard');
    const entries = rails ? Object.entries(rails) : [];
    cardEl.hidden = entries.length === 0;
    if (!entries.length) return;
    const dl = document.getElementById('rails');
    dl.replaceChildren(...entries.flatMap(([name, mw]) => {
        const dt = document.createElement('dt');
        dt.textContent = name;
        const dd = document.createElement('dd');
        dd.textContent = fmtWatts(mw / 1000);
        return [dt, dd];
    }));
}

function renderCores(cores) {
    const cardEl = document.getElementById('coresCard');
    const list = Array.isArray(cores) ? cores : [];
    cardEl.hidden = list.length === 0;
    if (!list.length) return;

    const container = document.getElementById('cores');
    if (container.children.length !== list.length) {
        container.replaceChildren(...list.map((_, i) => {
            const el = document.createElement('div');
            el.className = 'core';
            el.innerHTML = '<div class="core-bar"><div class="core-fill"></div></div>'
                + '<span class="core-pct"></span><span class="core-name"></span>';
            el.querySelector('.core-name').textContent = `CPU${i}`;
            return el;
        }));
    }
    list.forEach((core, i) => {
        const el = container.children[i];
        const online = core.online !== false && num(core.usage) !== null;
        el.classList.toggle('offline', !online);
        el.querySelector('.core-fill').style.height = online ? `${Math.min(100, core.usage)}%` : '0%';
        el.querySelector('.core-pct').textContent = online ? `${Math.round(core.usage)}%` : 'off';
        const freq = num(core.frequency);
        el.title = online
            ? `CPU${i}: ${core.usage.toFixed(1)}%${freq ? ` @ ${Math.round(freq)} MHz` : ''}`
            : `CPU${i}: offline`;
    });
}

function renderSparklines() {
    const SVG_NS = 'http://www.w3.org/2000/svg';
    for (const svg of document.querySelectorAll('.metric-card .sparkline')) {
        const key = svg.closest('.metric-card').dataset.metric;
        const pts = store[key] || [];
        const valid = pts.filter(p => p.y !== null);
        if (valid.length < 2) {
            svg.replaceChildren();
            continue;
        }
        const x0 = pts[0].x;
        const x1 = pts[pts.length - 1].x;
        let lo = 0;
        let hi = 100;
        if (!SERIES[key].pct) {
            lo = Math.min(...valid.map(p => p.y));
            hi = Math.max(...valid.map(p => p.y));
            if (hi - lo < 1e-6) { lo -= 1; hi += 1; }
        }
        const W = 100;
        const H = 30;
        svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
        svg.setAttribute('preserveAspectRatio', 'none');

        // Break the line wherever a null gap marker sits.
        const segments = [[]];
        for (const p of pts) {
            if (p.y === null) {
                if (segments[segments.length - 1].length) segments.push([]);
                continue;
            }
            const x = x1 === x0 ? W : ((p.x - x0) / (x1 - x0)) * W;
            const y = H - ((Math.min(hi, Math.max(lo, p.y)) - lo) / (hi - lo)) * H;
            segments[segments.length - 1].push(`${x.toFixed(2)},${y.toFixed(2)}`);
        }
        svg.replaceChildren(...segments.filter(s => s.length > 1).map(s => {
            const line = document.createElementNS(SVG_NS, 'polyline');
            line.setAttribute('points', s.join(' '));
            return line;
        }));
    }
}

function renderAlerts(d) {
    const problems = [];
    for (const key of Object.keys(THRESHOLDS)) {
        const v = SERIES[key].live(d);
        if (levelFor(key, v) === 'critical') {
            problems.push(`${ALERT_NAMES[key]} ${SERIES[key].fmt(v)}`);
        }
    }
    const thermal = d.thermal_status || {};
    if (thermal.cpu_throttled) problems.push('CPU thermally throttled');
    if (thermal.gpu_throttled) problems.push('GPU thermally throttled');

    const banner = document.getElementById('alertBanner');
    if (problems.length) {
        banner.replaceChildren();
        const strong = document.createElement('strong');
        strong.textContent = '⚠ Attention:';
        banner.append(strong, problems.join(' · '));
        banner.hidden = false;
        document.title = `⚠ (${problems.length}) Jetson Monitor`;
    } else {
        banner.hidden = true;
        document.title = 'Jetson Monitor';
    }
}

function applyJetsonVisibility(isJetson) {
    if (isJetson === null || isJetson === undefined || isJetson === state.isJetson) return;
    state.isJetson = isJetson;
    for (const el of document.querySelectorAll('[data-jetson-only]')) {
        el.hidden = !isJetson;
    }
}

function renderSamplingNote() {
    const note = document.getElementById('samplingNote');
    const resolution = state.bucketSec > state.intervalSec
        ? `chart averaged per ${fmtAgo(state.bucketSec * 1000)}`
        : 'full resolution';
    note.textContent = `Sampled every ${state.intervalSec}s · ${resolution}`;
}

function renderConnection() {
    const el = document.getElementById('connStatus');
    const text = document.getElementById('connText');
    const now = Date.now();
    let cls;
    let label;
    if (state.lastFetchOk === null) {
        cls = 'conn-connecting';
        label = 'Connecting…';
    } else if (!state.lastFetchOk) {
        cls = 'conn-offline';
        label = state.lastNewSampleAt
            ? `Offline · last data ${fmtAgo(now - state.lastNewSampleAt)} ago`
            : 'Offline · server unreachable';
    } else if (state.lastNewSampleAt && now - state.lastNewSampleAt > state.intervalSec * STALE_AFTER_INTERVALS * 1000) {
        cls = 'conn-stale';
        label = `Stale · no new data for ${fmtAgo(now - state.lastNewSampleAt)}`;
    } else {
        cls = 'conn-live';
        label = state.lastNewSampleAt ? `Live · updated ${fmtAgo(now - state.lastNewSampleAt)} ago` : 'Live';
    }
    el.className = `conn-status ${cls}`;
    text.textContent = label;
}

// ---------------------------------------------------------------------------
// Data loading
// ---------------------------------------------------------------------------

async function fetchJson(url) {
    const response = await fetch(url, { cache: 'no-store' });
    if (!response.ok) throw new Error(`${url} HTTP ${response.status}`);
    return response.json();
}

async function loadInfo() {
    try {
        const info = await fetchJson('/info');
        state.intervalSec = num(info.collection_interval_sec) || DEFAULT_INTERVAL_SEC;
        applyJetsonVisibility(info.is_jetson);

        const parts = [info.model, info.hostname];
        if (info.jetpack) parts.push(`JetPack ${info.jetpack}${info.l4t ? ` (L4T ${info.l4t})` : ''}`);
        else if (info.l4t) parts.push(`L4T ${info.l4t}`);
        if (info.power_mode) parts.push(`Power mode: ${info.power_mode}`);
        document.getElementById('deviceInfo').textContent = parts.filter(Boolean).join(' · ');
    } catch (error) {
        console.error('Error fetching device info:', error);
        document.getElementById('deviceInfo').textContent = 'Device info unavailable';
    }
}

async function loadHistory(minutes) {
    state.rangeMinutes = minutes;
    for (const btn of document.querySelectorAll('.range-btn')) {
        btn.setAttribute('aria-pressed', String(Number(btn.dataset.minutes) === minutes));
    }
    savePrefs();

    // Ignore responses from earlier clicks that arrive after a newer request.
    const requestId = ++state.historyRequest;
    try {
        const payload = await fetchJson(`/history?minutes=${minutes}`);
        if (requestId !== state.historyRequest) return;

        state.bucketSec = num(payload.bucket_seconds) || state.intervalSec;
        clearStore();
        for (const row of payload.points || []) {
            pushSample(parseTs(row.timestamp), key => SERIES[key].hist(row));
        }
        // Make sure the newest live sample isn't lost if history lags behind it.
        if (state.latest) appendLive(state.latest, { force: true });
        if (!state.lastSampleTs && payload.points?.length) {
            state.lastSampleTs = payload.points[payload.points.length - 1].timestamp;
        }
    } catch (error) {
        console.error('Error fetching history:', error);
    }
    renderSamplingNote();
    refreshCharts();
    renderSparklines();
}

function appendLive(d, { force = false } = {}) {
    if (!d.timestamp) return;
    const x = parseTs(d.timestamp);
    const prev = lastX();
    if (prev !== null && x <= prev) return;
    // For downsampled ranges keep roughly one point per bucket so the live tail
    // has the same resolution as the history before it.
    if (!force && prev !== null && x - prev < state.bucketSec * 1000 * 0.9) return;
    pushSample(x, key => SERIES[key].live(d));
    trimStore(x);
}

async function poll() {
    clearTimeout(state.pollTimer);
    try {
        const d = await fetchJson('/metrics');
        state.lastFetchOk = true;
        state.latest = d;
        if (d.timestamp !== state.lastSampleTs) {
            state.lastSampleTs = d.timestamp;
            state.lastNewSampleAt = Date.now();
            appendLive(d);
            refreshCharts();
            renderSparklines();
        }
        applyJetsonVisibility(d.platform?.is_jetson);
        renderCards(d);
        renderAlerts(d);
        document.getElementById('timestamp').textContent = `Last sample: ${d.timestamp} (server time)`;
    } catch (error) {
        state.lastFetchOk = false;
        console.error('Error fetching metrics:', error);
    }
    renderConnection();
    // Two polls can overlap (e.g. a visibility change mid-fetch); clearing here keeps one timer chain.
    clearTimeout(state.pollTimer);
    if (!document.hidden) {
        state.pollTimer = setTimeout(poll, state.intervalSec * 1000);
    }
}

// Stop polling while the tab is hidden; catch up as soon as it is visible again.
function onVisibilityChange() {
    if (document.hidden) {
        clearTimeout(state.pollTimer);
        state.pollTimer = null;
    } else {
        loadHistory(state.rangeMinutes).then(poll);
    }
}

// ---------------------------------------------------------------------------
// Startup
// ---------------------------------------------------------------------------

async function init() {
    for (const btn of document.querySelectorAll('.range-btn')) {
        btn.addEventListener('click', () => loadHistory(Number(btn.dataset.minutes)));
    }
    const validRanges = [...document.querySelectorAll('.range-btn')].map(b => Number(b.dataset.minutes));
    const range = validRanges.includes(state.prefs.range) ? state.prefs.range : DEFAULT_RANGE_MINUTES;

    initCharts();
    await loadInfo();
    await loadHistory(range);
    await poll();

    setInterval(renderConnection, 1000);
    document.addEventListener('visibilitychange', onVisibilityChange);
}

document.addEventListener('DOMContentLoaded', init);
