// Layout helpers for the popup quota meters, shared between extension.js, prefs.js, and tests.

export function isPercentageMetric(metric) {
    return Boolean(metric && metric.pct !== null && metric.pct !== undefined);
}

export function normalizeGaugePercentMode(mode) {
    return ['percent', 'number', 'hidden'].includes(mode) ? mode : 'percent';
}

// Absorbs float representation error (100 - 14.000000000000002 is
// 85.99999999999999, which the CLI prints as 86%) without moving any real
// value: 99.95, 99.97 and 99.99 are all far above it.
const PERCENT_EPSILON = 1e-9;

/**
 * The whole percentage a gauge shows: clamped to 0-100 and floored, so the
 * number never reads higher than the arc.  The arc, its text and the "full"
 * rule for reset display all use this one value; nothing else floors a
 * percentage.
 */
export function flooredPercent(pct) {
    return Math.floor(Math.max(0, Math.min(100, Number(pct) || 0)) + PERCENT_EPSILON);
}

/** True when the gauge for `pct` is full (a percentage metric at 100). */
export function isFullPercent(pct) {
    return pct !== null && pct !== undefined && flooredPercent(pct) >= 100;
}

export function circlePercentText(pct, mode = 'percent') {
    const normalized = normalizeGaugePercentMode(mode);
    if (normalized === 'hidden')
        return '';
    const value = String(flooredPercent(pct));
    return normalized === 'number' ? value : `${value}%`;
}

export function displayMetricValue(metric) {
    const value = metric?.value ?? '';
    if (!isPercentageMetric(metric))
        return String(value);
    const text = String(value).trim();
    if (!/^\d+(?:\.\d+)?%$/.test(text))
        return value;
    return circlePercentText(metric.pct, 'percent');
}

export function gaugeHoverText(metric, mode) {
    const pct = metric?.pct;
    if (mode !== 'hidden' || !Number.isFinite(pct))
        return '';
    // Most quota percentages come from 100 - used. Ignore subtraction noise
    // near a decimal, while preserving values between 0 and 100 at the ends.
    const rounded = Number(pct.toFixed(12));
    const percent = rounded !== 0 && rounded !== 100 && Math.abs(pct - rounded) <= 100 * Number.EPSILON
        ? rounded : pct;
    const usage = `${percent}% ${metric.is_remaining ? 'remaining' : 'used'}`;
    const amount = String(metric.value ?? '').trim();
    return amount && !/^-?\d+(?:\.\d+)?\s*%$/.test(amount) ? `${amount} (${usage})` : usage;
}

export function parseMetricOptions(options = []) {
    const grouped = new Map();
    for (const entry of options ?? []) {
        const text = String(entry);
        const separator = text.indexOf(':');
        if (separator <= 0 || separator === text.length - 1)
            continue;
        const key = text.slice(0, separator);
        const label = text.slice(separator + 1);
        if (isRetiredMetricLabel(key, label))
            continue;
        if (!grouped.has(key))
            grouped.set(key, []);
        const labels = grouped.get(key);
        if (!labels.includes(label))
            labels.push(label);
    }
    return grouped;
}

export function filterVisibleMetrics(statuses, hidden = []) {
    const hiddenSet = new Set(hidden ?? []);
    return (statuses ?? []).map(status => {
        const metrics = status.metrics ?? [];
        // Whether the backend supplied pool identities has to survive the
        // filtering: hiding every gauge of a split provider leaves an empty
        // metric list, and that is not a legacy payload without pools.
        const identified = status.has_pool_identities === true
            || metrics.some(metric => typeof metric?.pool === 'string' && metric.pool);
        return {
            ...status,
            metrics: metrics.filter(metric =>
                !isRetiredMetricLabel(status.key, metric.label) &&
                !hiddenSet.has(`${status.key}:${metric.label}`)),
            ...(identified ? {has_pool_identities: true} : {}),
        };
    });
}

export function normalizeProviderOrder(order, allKeys = []) {
    const seen = new Set();
    const result = [];
    for (const key of order ?? []) {
        if (typeof key === 'string' && key && !seen.has(key) && (!allKeys.length || allKeys.includes(key))) {
            seen.add(key);
            result.push(key);
        }
    }
    for (const key of allKeys) {
        if (!seen.has(key)) {
            seen.add(key);
            result.push(key);
        }
    }
    return result;
}

export function orderProviderStatuses(statuses, providerOrder = []) {
    const items = statuses ?? [];
    const order = (providerOrder ?? []).filter(Boolean);
    if (!items.length || !order.length)
        return [...items];

    const rank = new Map(order.map((key, index) => [key, index]));
    return items
        .map((status, index) => ({
            status,
            rank: rank.has(status.key) ? rank.get(status.key) : order.length,
            index,
        }))
        .sort((a, b) => (a.rank - b.rank) || (a.index - b.index))
        .map(entry => entry.status);
}

export const GAUGE_START_ANGLE = (5 * Math.PI) / 6; // lower-left gap edge
export const GAUGE_END_ANGLE = (13 * Math.PI) / 6; // lower-right gap edge

/**
 * Gauge arc with a fixed 120-degree bottom opening. The green remainder is
 * anchored at the lower-left edge and grows clockwise over the top; as the
 * percentage drops it shrinks from the right edge back toward the left.
 */
export function gaugeArcAngles(pct, strokeWidth = 3, radius = 15) {
    const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
    if (clamped <= 0)
        return null;
    if (clamped >= 99.95)
        return {full: true, startAngle: GAUGE_START_ANGLE, endAngle: GAUGE_END_ANGLE};

    const safeRadius = Math.max(1, radius);
    const arcSpan = GAUGE_END_ANGLE - GAUGE_START_ANGLE;
    const maxSweep = Math.max(0.2, arcSpan - (strokeWidth / safeRadius) - 0.18);
    const sweep = Math.max(0.08, (clamped / 100) * maxSweep);
    return {
        full: false,
        startAngle: GAUGE_START_ANGLE,
        endAngle: GAUGE_START_ANGLE + sweep,
    };
}

/**
 * Size of one popup ring as `_circleMeter` draws it.  Single source of truth
 * for the popup (extension.js) and the settings preview (gauge-preview.js).
 * `percentFontSize` <= 0 means "derive from the radius";
 * `percentOffsetPct` is the number's vertical offset in percent of the radius.
 */
export function popupGaugeShape(radius, percentFontSize = 0, percentOffsetPct = 0) {
    const r = Math.max(10, Math.min(32, Number(radius) || 16));
    const stroke = Math.max(2.2, Number((r * 0.19).toFixed(1)));
    const configured = Number(percentFontSize) || 0;
    const percentFont = configured > 0
        ? configured
        : Math.max(7, Number((r * 0.53).toFixed(1)));
    const offset = r * (Number(percentOffsetPct) || 0) / 100;
    const centerY = r + stroke / 2;
    const arcBottom = centerY + r * Math.sin(Math.PI / 6) + stroke / 2;
    const textBottom = centerY + offset + percentFont * 0.65;
    return {
        radius: r,
        stroke,
        percentFont,
        offset,
        centerY,
        arcBottom,
        textBottom,
        // Rows are always sized for a visible number.
        rowGaugeHeight: Math.ceil(Math.max(arcBottom, textBottom)),
    };
}

/**
 * Geometry of one popup ring container, as `_circleMeter` builds it and the
 * settings preview draws it.  The container is always as tall as a row's gauge
 * area (`rowGaugeHeight`), whether or not the number is visible (hidden mode,
 * failed fetch), so the label and reset rows sit at the same height in every
 * cell of a grid row.
 */
export function circleGaugeLayout(radius, percentFontSize = 0, percentOffsetPct = 0) {
    const shape = popupGaugeShape(radius, percentFontSize, percentOffsetPct);
    return {...shape, width: shape.radius * 2, height: shape.rowGaugeHeight};
}

/**
 * Height of one gauge cell (ring, label and, when some visible gauge shows a
 * reset countdown, the reset row), excluding the cell padding.  Shared by the
 * popup and the settings preview so both lay out identical rows.
 */
export function widgetCellHeight({
    radius,
    spacing = 0,
    percentFontSize = 0,
    percentOffsetPct = 0,
    labelFontSize = 11,
    resetFontSize = 10,
    hasReset = true,
} = {}) {
    const shape = popupGaugeShape(radius, percentFontSize, percentOffsetPct);
    const label = Number(labelFontSize) || 11;
    const reset = Number(resetFontSize) || 10;
    return Math.ceil(shape.rowGaugeHeight + Math.max(0, Number(spacing) || 0)
        + label * 1.3 + (hasReset ? reset * 1.3 + 2 : 0) + 4);
}

// Average glyph advance of the popup font in em.  Deliberately on the wide
// side: over-estimating a line only adds a few spare pixels, under-estimating
// would let wrapped text spill into the next grid row.
const TEXT_GLYPH_EM = 0.6;
const TEXT_LINE_HEIGHT = 1.3;

/**
 * Number of lines `text` occupies when word-wrapped (long words broken at any
 * character, as Pango's WORD_CHAR mode does) into `width` px at `fontSize` px.
 * An estimate that errs towards more lines; empty text takes none.
 */
export function wrappedLineCount(text, width, fontSize) {
    const words = String(text ?? '').split(/\s+/).filter(Boolean);
    if (!words.length)
        return 0;
    const em = Math.max(1, Number(fontSize) || 11) * TEXT_GLYPH_EM;
    const capacity = Math.max(1, Math.floor((Number(width) || 0) / em));
    let lines = 1;
    let used = 0;
    for (const word of words) {
        const length = Array.from(word).length;
        const needed = used ? used + 1 + length : length;
        if (needed <= capacity) {
            used = needed;
        } else if (length <= capacity) {
            lines += 1;
            used = length;
        } else {
            // A word wider than the cell starts on its own line and breaks.
            if (used)
                lines += 1;
            lines += Math.ceil(length / capacity) - 1;
            used = length % capacity || capacity;
        }
    }
    return lines;
}

/**
 * Height of a text-only gauge cell (a metric without a percentage, such as a
 * pay-as-you-go balance), excluding the cell padding.  The cell stacks the
 * label, the value and, when shown, the reset text, each wrapped into `width`
 * px instead of ellipsized.  The popup grid uses it to grow the row that holds
 * such a cell so wrapped text never overflows into the next row.
 */
export function textMetricCellHeight({
    label = '',
    value = '',
    resetText = '',
    width,
    spacing = 0,
    labelFontSize = 11,
    resetFontSize = 10,
} = {}) {
    const labelSize = Number(labelFontSize) || 11;
    const resetSize = Number(resetFontSize) || 10;
    const labelLines = Math.max(1, wrappedLineCount(label, width, labelSize));
    const valueLines = wrappedLineCount(value, width, labelSize);
    const resetLines = wrappedLineCount(resetText, width, resetSize);
    return Math.ceil((labelLines + valueLines) * labelSize * TEXT_LINE_HEIGHT
        + (resetLines ? resetLines * resetSize * TEXT_LINE_HEIGHT + 2 : 0)
        + Math.max(0, Number(spacing) || 0)
        + 4);
}

/**
 * Quota colour thresholds are "remaining %" upper bounds: a gauge at or below
 * `critical` is red, at or below `warning` amber, else green, so a valid pair
 * has critical < warning (schema ranges: warning 1-99, critical 0-98).  The
 * two keys are edited independently and can be hand-edited into an inverted or
 * equal pair, which would let red swallow every amber value; normalise so
 * critical is always strictly below warning.  An inverted pair is swapped, an
 * equal pair keeps warning and lowers critical by one.
 */
export function normalizeThresholds(warning, critical, defaults = {warning: 30, critical: 10}) {
    const read = (value, fallback, min, max) => {
        const number = Number(value);
        return Math.max(min, Math.min(max, Number.isFinite(number) ? Math.round(number) : fallback));
    };
    let amber = read(warning, defaults.warning, 1, 99);
    let red = read(critical, defaults.critical, 0, 98);
    if (red > amber)
        [amber, red] = [red, amber];
    else if (red === amber)
        red = amber - 1;
    return {warning: amber, critical: red};
}

/**
 * The pair of threshold values after the user edits one slider: the edited key
 * takes `value` (clamped to its schema range) and the other one is pushed just
 * far enough to keep critical < warning.  The other value starts from the
 * saved pair, so dragging back restores it.  Always returns both keys.
 */
export function constrainThresholdEdit(key, value, settings) {
    let {warning, critical} = normalizeThresholds(
        settings['warning-threshold'], settings['critical-threshold']);
    const edited = Number.isFinite(Number(value)) ? Math.round(Number(value)) : null;
    if (edited !== null && key === 'warning-threshold') {
        warning = Math.max(1, Math.min(99, edited));
        if (critical >= warning)
            critical = warning - 1;
    } else if (edited !== null && key === 'critical-threshold') {
        critical = Math.max(0, Math.min(98, edited));
        if (warning <= critical)
            warning = critical + 1;
    }
    return {'warning-threshold': warning, 'critical-threshold': critical};
}

/** 'critical' | 'warning' | 'ok' for a remaining percentage, tolerant of inverted thresholds. */
export function thresholdState(pct, warning, critical) {
    const limits = normalizeThresholds(warning, critical);
    if (pct <= limits.critical)
        return 'critical';
    if (pct <= limits.warning)
        return 'warning';
    return 'ok';
}

/**
 * Stable identity for one gauge. `provider:label` alone cannot tell Claude's
 * Team 5h from the Business 5h, so the card's workspace (or plan) is part of
 * the key. Consumers never parse it: they rebuild the key from live data.
 */
export function topbarMetricKey(status, label) {
    const scope = status?.workspace_id || status?.plan || '';
    const key = status?.key ?? '';
    return scope ? `${key}:${scope}:${label}` : `${key}:${label}`;
}

/** 'critical' | 'warning' | 'ok' for an already-normalized remaining percent. */
export function stateFromRemaining(remaining, thresholds = null) {
    if (remaining === null || remaining === undefined || remaining === '')
        return 'ok';
    const value = Number(remaining);
    if (!Number.isFinite(value))
        return 'ok';
    // normalizeThresholds keeps the rule identical to the CLI's
    // _normalize_threshold_pair (agent_quota.py): an inverted or equal pair,
    // from a hand-edited file or a strange payload, can never let red swallow
    // every amber value.
    const limits = normalizeThresholds(
        thresholds?.warning_threshold, thresholds?.critical_threshold);
    if (value <= limits.critical)
        return 'critical';
    if (value <= limits.warning)
        return 'warning';
    return 'ok';
}

function metricRemaining(metric) {
    // The backend reports `remaining` since it owns the polarity flip; derive
    // it for older payloads so the icon rule never lags the CLI.
    if (typeof metric.remaining === 'number' && Number.isFinite(metric.remaining))
        return metric.remaining;
    const pct = Number(metric.pct);
    if (!Number.isFinite(pct))
        return null;
    return metric.is_remaining === false ? 100 - pct : pct;
}

/** Gauges in scope for the icon: every visible one, or only the pinned subset.
 *
 * Muted and insufficient (zero-balance) gauges are excluded: like the tray
 * average before them, they render grey (no healthy percentage to show), so
 * counting them would both inflate `average` mode and report a spend-based
 * zero balance as comfortably full.
 */
export function topbarMetrics(statuses, pinned = [], thresholds = null) {
    const pins = new Set(pinned ?? []);
    const entries = [];
    for (const status of statuses ?? []) {
        for (const metric of status.metrics ?? []) {
            if (metric.muted || metric.insufficient
                || metric.pct === null || metric.pct === undefined)
                continue;
            const key = topbarMetricKey(status, metric.label);
            if (pins.size && !pins.has(key))
                continue;
            const remaining = metricRemaining(metric);
            entries.push({
                key,
                remaining,
                state: metric.state ?? stateFromRemaining(remaining, thresholds),
            });
        }
    }
    return entries;
}

/**
 * Colour state for the top bar icon: 'ok', 'warning', 'critical', or
 * 'neutral'.
 *
 * `worst` never looks healthier than the least healthy gauge in scope, so a
 * single nearly-spent window cannot hide behind a dozen full ones. `average`
 * keeps the older mean behaviour, now polarity-aware. `neutral` (and an empty
 * scope: nothing to average, or every pinned gauge missing from the payload)
 * returns 'neutral', which leaves the icon at the Shell's default symbolic
 * colour instead of the healthy green; the error badge still reports failed
 * providers.
 */
export function topbarIconState(statuses, {mode = 'worst', pinned = [], thresholds = null} = {}) {
    if (mode === 'neutral')
        return 'neutral';
    const metrics = topbarMetrics(statuses, pinned, thresholds);
    if (!metrics.length)
        return 'neutral';
    if (mode === 'average') {
        const values = metrics
            .map(metric => metric.remaining)
            .filter(value => typeof value === 'number' && Number.isFinite(value));
        if (!values.length)
            return 'neutral';
        const mean = values.reduce((sum, value) => sum + value, 0) / values.length;
        return stateFromRemaining(mean, thresholds);
    }
    if (metrics.some(metric => metric.state === 'critical'))
        return 'critical';
    if (metrics.some(metric => metric.state === 'warning'))
        return 'warning';
    return 'ok';
}

export function meterFillColor(state, isRemaining = true, muted = false, insufficient = false) {
    if (insufficient)
        return [0x8a / 255, 0x8a / 255, 0x8a / 255, 1.0];
    if (muted)
        return [0x6f / 255, 0x8f / 255, 0x78 / 255, 1.0];
    if (!isRemaining)
        return [0xff / 255, 0x7b / 255, 0x72 / 255, 1.0];
    if (state === 'critical')
        return [0xff / 255, 0x7b / 255, 0x72 / 255, 1.0];
    if (state === 'warning')
        return [0xf8 / 255, 0xe4 / 255, 0x5c / 255, 1.0];
    return [0x8f / 255, 0xf0 / 255, 0xa4 / 255, 1.0];
}

/**
 * Gauge labels double as persistent settings keys (`hidden-metrics`,
 * `metric-options`, popup-layout `order`).  Whenever a provider renames a
 * label, add the old spelling here so saved settings follow the rename
 * instead of silently resetting.
 *
 * LEGACY_LABEL_ALIASES: exact old label -> current label, per provider key.
 * LEGACY_LABEL_PATTERNS: for labels built from dynamic text such as a model
 * name. Each rule is [RegExp, replacement] applied with String.replace.
 * isRetiredMetricLabel identifies labels to remove from saved settings.
 */
export const LEGACY_LABEL_ALIASES = {
    gemini: {
        'Claude/GPT 5h': 'C/C 5h',
        'Claude/GPT 7d': 'C/C 7d',
    },
    go: {
        Weekly: '7d',
        Monthly: '30d',
    },
};

export const LEGACY_LABEL_PATTERNS = {
    // '7d Sonnet' -> 'Sonnet 7d'.  A trailing integer belongs to the model name
    // ('7d Sonnet 4' -> 'Sonnet 4 7d'); distinct models never collide, so no
    // dedup counter is recognised here.  A bare number after '7d' ('7d 2') is
    // the bare window's own dedup label, not a model name, and stays as is.
    claude: [[/^7d (?!\d+$)(.+)$/, '$1 7d']],
};

/** Whether a previously displayed label belongs to a retired Gemini quota. */
export function isRetiredMetricLabel(provider, label) {
    return provider === 'gemini' && typeof label === 'string' &&
        /(^|[^a-z0-9])argon($|[^a-z0-9])/i.test(label);
}

/** Current spelling of a (possibly legacy) gauge label for a provider. */
export function migrateMetricLabel(provider, label) {
    if (typeof label !== 'string')
        return label;
    const alias = LEGACY_LABEL_ALIASES[provider]?.[label];
    if (alias !== undefined)
        return alias;
    for (const [pattern, replacement] of LEGACY_LABEL_PATTERNS[provider] ?? []) {
        if (pattern.test(label))
            return label.replace(pattern, replacement);
    }
    return label;
}

/** Migrate `provider:label` entries (hidden-metrics / metric-options), de-duplicated. */
export function migrateMetricEntries(entries) {
    const result = [];
    const seen = new Set();
    for (const entry of entries ?? []) {
        const text = String(entry);
        const separator = text.indexOf(':');
        const provider = text.slice(0, separator);
        const label = text.slice(separator + 1);
        if (separator > 0 && isRetiredMetricLabel(provider, label))
            continue;
        const migrated = separator > 0 ? `${provider}:${migrateMetricLabel(provider, label)}` : text;
        if (!seen.has(migrated)) {
            seen.add(migrated);
            result.push(migrated);
        }
    }
    return result;
}

/**
 * Build an idempotent, re-entrancy-safe label migrator for a GSettings-like
 * object (`get_strv`/`set_strv`/`get_string`/`set_string`).  The returned
 * function updates renamed labels, removes retired labels, and returns how
 * many keys it wrote.  Writing a key emits `changed`, so a handler that
 * calls it from `changed::hidden-metrics` would otherwise re-enter itself:
 * calls made while a migration is running are ignored, and a second call on
 * up-to-date values writes nothing, so late echoes of our own write end there.
 */
export function createMetricLabelMigrator(settings, onError = () => {}) {
    let running = false;
    return function migrate(keys = ['hidden-metrics', 'metric-options', 'popup-layout']) {
        if (running)
            return 0;
        running = true;
        let written = 0;
        try {
            for (const key of keys) {
                if (key === 'popup-layout') {
                    const layout = settings.get_string(key);
                    const migratedLayout = migrateLayoutJson(layout);
                    if (migratedLayout !== layout) {
                        settings.set_string(key, migratedLayout);
                        written++;
                    }
                    continue;
                }
                const current = settings.get_strv(key);
                const migrated = migrateMetricEntries(current);
                if (migrated.length !== current.length || migrated.some((value, index) => value !== current[index])) {
                    settings.set_strv(key, migrated);
                    written++;
                }
            }
        } catch (error) {
            onError(error);
        } finally {
            running = false;
        }
        return written;
    };
}

/**
 * Migrate the per-provider `order` arrays inside a popup-layout JSON string.
 * Returns the input unchanged when nothing needs rewriting or it is invalid.
 */
export function migrateLayoutJson(raw) {
    if (!raw || typeof raw !== 'string')
        return raw;
    let parsed;
    try {
        parsed = JSON.parse(raw);
    } catch (_error) {
        return raw;
    }
    if (!parsed || !Array.isArray(parsed.providers))
        return raw;
    let changed = false;
    for (const entry of parsed.providers) {
        if (!entry || typeof entry.id !== 'string' || !Array.isArray(entry.order))
            continue;
        // A card id such as `go:Work` or `codex:<workspace>` keeps the
        // labels of its provider.
        const provider = entry.id.split(':', 1)[0];
        const order = [...new Set(entry.order
            .filter(label => !isRetiredMetricLabel(provider, label))
            .map(label => migrateMetricLabel(provider, label)))];
        if (order.length !== entry.order.length || order.some((label, index) => label !== entry.order[index])) {
            entry.order = order;
            changed = true;
        }
    }
    return changed ? JSON.stringify(parsed) : raw;
}

/**
 * Merge freshly reported gauge options into the remembered `metric-options`.
 * Providers in `statuses` that returned fresh metrics replace their entries;
 * providers that are present but failed (or reported nothing) keep what was
 * remembered.  Providers absent from `statuses` (for example one removed from
 * the Layout editor's enabled set) keep their remembered gauges so they are
 * still there when the card is dragged back; they are pruned only when
 * `knownKeys` is given and no longer lists them.  An empty status set leaves
 * the remembered list alone.
 */
export function mergeMetricOptions(current, statuses, knownKeys = null) {
    if (!(statuses ?? []).length)
        return [...(current ?? [])];
    const previous = parseMetricOptions(migrateMetricEntries(current));
    const fresh = new Map();
    const keys = [];
    for (const status of statuses) {
        if (!keys.includes(status.key))
            keys.push(status.key);
        if (status.state !== 'ok')
            continue;
        for (const metric of status.metrics ?? []) {
            if (!metric.label || isRetiredMetricLabel(status.key, metric.label))
                continue;
            if (!fresh.has(status.key))
                fresh.set(status.key, []);
            const labels = fresh.get(status.key);
            if (!labels.includes(metric.label))
                labels.push(metric.label);
        }
    }
    const result = [];
    for (const key of keys) {
        for (const label of fresh.get(key) ?? previous.get(key) ?? [])
            result.push(`${key}:${label}`);
    }
    const known = knownKeys ? new Set(knownKeys) : null;
    for (const [key, labels] of previous) {
        if (keys.includes(key) || (known && !known.has(key)))
            continue;
        for (const label of labels)
            result.push(`${key}:${label}`);
    }
    return result;
}

/**
 * Quota pool identities the backend reported, as the editor sees them.
 *
 * A pool card derives its metric list from the provider's remembered gauge
 * labels (see poolMetricLabels), so a separate `metric-options`-style key is
 * not needed here; the pool NAMES are, because `hidden-metrics` empty and
 * gauge data missing must not make a split provider lose its pools.
 */

/** The remembered `pool-options` as `{key, pool}` objects, in stored order.
 * Entries that are not JSON objects with non-empty key and pool strings are
 * skipped. */
export function parsePoolOptions(entries) {
    const result = [];
    for (const entry of entries ?? []) {
        let option = null;
        try {
            option = JSON.parse(entry);
        } catch (_error) {
            continue;
        }
        if (!option || typeof option !== 'object')
            continue;
        if (typeof option.key !== 'string' || !option.key
            || typeof option.pool !== 'string' || !option.pool)
            continue;
        // An account-scoped entry remembers that ONE account reports the pool;
        // a provider-wide entry (no `workspace`) applies to every account.  A
        // `suffix` is the layout suffix this pool resolved to last time; it
        // keeps the card id stable when another pool appears or disappears.
        const workspace = typeof option.workspace === 'string' ? option.workspace : '';
        const suffix = typeof option.suffix === 'string' ? option.suffix : '';
        result.push({
            key: option.key,
            pool: option.pool,
            ...(workspace ? {workspace} : {}),
            ...(suffix ? {suffix} : {}),
        });
    }
    return result;
}

/**
 * Merge freshly reported quota pools into the remembered `pool-options`
 * strv (the stored JSON-string shape, returned in the same shape).
 *
 * Every ok status of a provider contributes: a status WITHOUT a workspace id
 * reports provider-wide pools (plain entries), and a status with one reports
 * that account's pools (entries carrying `workspace`), so two accounts with
 * different pool lists keep both and expansion can keep each account's cards
 * to its own pools.  Accounts are emitted in sorted order, so a different
 * fetch order produces the same list.  A provider (or one account of it)
 * whose fetch failed or that is absent keeps what was remembered; an ok
 * status that reports no pools at all prunes that scope: the backend owns the
 * pool list, so an empty answer is a real answer.  An empty status set
 * leaves `previous` unchanged.
 */
export function mergePoolOptions(previous, statuses) {
    const list = statuses ?? [];
    if (!list.length)
        return [...(previous ?? [])];
    const previousOptions = parsePoolOptions(previous);
    const poolsOf = status => (status.metrics ?? [])
        .map(metric => (typeof metric?.pool === 'string' ? metric.pool : ''))
        .filter(Boolean);
    const workspaceOf = status => (status?.workspace_id === undefined
        || status?.workspace_id === null) ? '' : String(status.workspace_id);

    const keys = [];
    const byKey = new Map();
    for (const status of list) {
        const key = String(status?.key ?? '');
        if (!key)
            continue;
        let entry = byKey.get(key);
        if (!entry) {
            // plain: pools of the provider-wide ok statuses; plainAnswered:
            // whether such a status answered this cycle; accounts: workspace
            // to that account's fresh pools.
            entry = {ok: false, plain: [], plainAnswered: false, accounts: new Map()};
            byKey.set(key, entry);
            keys.push(key);
        }
        if (status.state !== 'ok')
            continue;
        entry.ok = true;
        const workspace = workspaceOf(status);
        if (!workspace) {
            entry.plainAnswered = true;
            for (const pool of poolsOf(status)) {
                if (!entry.plain.includes(pool))
                    entry.plain.push(pool);
            }
            continue;
        }
        if (!entry.accounts.has(workspace))
            entry.accounts.set(workspace, []);
        const accountPools = entry.accounts.get(workspace);
        for (const pool of poolsOf(status)) {
            if (!accountPools.includes(pool))
                accountPools.push(pool);
        }
    }

    // A pool keeps the suffix it resolved to before, so a colliding pool that
    // disappears does not rename the survivor (and steal its saved entry).
    const previousSuffix = new Map();
    for (const option of previousOptions) {
        if (option.suffix) {
            previousSuffix.set(
                `${option.key}\n${option.workspace ?? ''}\n${option.pool}`, option.suffix);
        }
    }
    const result = [];
    const seen = new Set();
    const push = (key, pool, workspace) => {
        const id = `${key}\n${workspace ?? ''}\n${pool}`;
        if (seen.has(id))
            return;
        seen.add(id);
        const suffix = previousSuffix.get(`${key}\n${workspace ?? ''}\n${pool}`) ?? '';
        result.push(JSON.stringify({
            key,
            pool,
            ...(workspace ? {workspace} : {}),
            ...(suffix ? {suffix} : {}),
        }));
    };
    const previousOf = key => previousOptions.filter(option => option.key === key);

    for (const key of keys) {
        const entry = byKey.get(key);
        const remembered = previousOf(key);
        if (!entry.ok) {
            // The whole provider failed: keep every remembered entry.
            for (const option of remembered)
                push(key, option.pool, option.workspace);
            continue;
        }
        if (entry.plainAnswered) {
            for (const pool of entry.plain)
                push(key, pool, '');
        }
        const accounts = [...entry.accounts.keys()].sort();
        for (const workspace of accounts) {
            for (const pool of entry.accounts.get(workspace))
                push(key, pool, workspace);
        }
        // An account that did not answer (failed) keeps its remembered pools.
        for (const option of remembered) {
            if (!option.workspace || entry.accounts.has(option.workspace))
                continue;
            push(key, option.pool, option.workspace);
        }
    }
    // Providers absent from this cycle keep their remembered entries.
    const present = new Set(keys);
    for (const option of previousOptions) {
        if (present.has(option.key))
            continue;
        push(option.key, option.pool, option.workspace);
    }
    return result;
}

/**
 * Gauge labels that belong to quota pool `pool`: the backend builds a metric
 * label as `<pool name> <window>` (providers/antigravity.py), so the pool
 * name is the label's leading token.  A label equal to the pool name (a pool
 * without a window) belongs to it too.
 *
 * When `pools` lists every remembered pool of the provider, a label belongs
 * to the LONGEST of them that prefixes it: `Premium Extended 5h` is a gauge
 * of pool `Premium Extended`, never of pool `Premium` (`Premium` is only a
 * prefix of the other pool's name).  The popup separates gauges by the
 * payload's `metric.pool`; this rule keeps the editor's label-derived cards
 * in step with it.
 */
export function poolMetricLabels(labels, pool, pools = null) {
    const name = String(pool ?? '');
    if (!name)
        return [];
    const others = (pools ?? [])
        .map(other => String(other ?? ''))
        .filter(other => other && other !== name);
    const owns = label => {
        const text = String(label);
        if (text !== name && !text.startsWith(`${name} `))
            return false;
        return !others.some(other => other.length > name.length
            && (text === other || text.startsWith(`${other} `)));
    };
    return (labels ?? []).filter(label =>
        (typeof label === 'string' || typeof label === 'number') && owns(label));
}

export const MAX_REMEMBERED_WORKSPACES = 50;

function workspaceEntryId(entry) {
    try {
        const id = JSON.parse(entry)?.id;
        return typeof id === 'string' && id ? id : null;
    } catch (_error) {
        return null;
    }
}

/**
 * The remembered `codex-workspace-options` as `{id, label}` objects, in stored
 * order (which is stable: new workspaces are appended).  Entries that are not
 * JSON objects with a non-empty string id are skipped.
 */
export function parseWorkspaceOptions(entries) {
    const result = [];
    for (const entry of entries ?? []) {
        const id = workspaceEntryId(entry);
        if (id === null)
            continue;
        let label = '';
        try {
            const parsed = JSON.parse(entry)?.label;
            label = typeof parsed === 'string' ? parsed : '';
        } catch (_error) {
            // workspaceEntryId already accepted it; keep the id with no label.
        }
        result.push({id, label});
    }
    return result;
}

/**
 * Merge workspaces seen this refresh (`fresh`: {id, label} objects) into the
 * remembered `codex-workspace-options` (`previous`: JSON strings of
 * {id, label}, the stored shape, returned in the same shape).  A fresh entry
 * replaces the remembered one with the same id in place (its label may
 * change); remembered workspaces missing from `fresh` are kept, because a
 * failed Codex status carries no workspace_id so absence is not evidence the
 * workspace is gone.  Existing order is stable, new workspaces are appended.
 * Past `limit` entries the oldest ones not seen this cycle are dropped first.
 * An empty `fresh` leaves `previous` unchanged.
 */
export function mergeWorkspaceOptions(previous, fresh, limit = MAX_REMEMBERED_WORKSPACES) {
    const current = [...(previous ?? [])];
    const incoming = new Map();
    for (const option of fresh ?? []) {
        if (option && typeof option.id === 'string' && option.id && !incoming.has(option.id)) {
            incoming.set(option.id, JSON.stringify({id: option.id, label: option.label || option.id}));
        }
    }
    if (!incoming.size)
        return current;
    const merged = [];
    const seen = new Set();
    for (const entry of current) {
        const id = workspaceEntryId(entry);
        if (id === null || seen.has(id))
            continue;
        seen.add(id);
        merged.push({id, entry: incoming.get(id) ?? entry});
    }
    for (const [id, entry] of incoming) {
        if (!seen.has(id))
            merged.push({id, entry});
    }
    let excess = merged.length - limit;
    for (let index = 0; excess > 0 && index < merged.length;) {
        if (incoming.has(merged[index].id)) {
            index++;
            continue;
        }
        merged.splice(index, 1);
        excess--;
    }
    if (excess > 0)
        merged.splice(0, excess);
    return merged.map(item => item.entry);
}
