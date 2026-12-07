// Gauge drawing shared by the Layout canvas and the Appearance preview.  The
// geometry mirrors the popup in extension.js so the preview is to scale.
import {
    circlePercentText,
    gaugeArcAngles,
    GAUGE_END_ANGLE,
    flooredPercent,
    GAUGE_START_ANGLE,
    circleGaugeLayout,
    isPercentageMetric,
    textMetricCellHeight,
    thresholdState,
    widgetCellHeight,
} from '../meter-layout.js';
import {layoutGrid, providerGridSpan} from '../layout-model.js';
import {resetTextGlobal, shouldShowResetGlobal} from '../reset-display.js';
import {h} from './ui.js';

// Same colours as stylesheet.css (.agent-quota-meter-fill.ok/warning/critical),
// but read from the CSS tokens so a preview ring and the slider that configures
// it always share one colour.
const FALLBACK_COLOURS = {
    ok: '#8ff0a4',
    warning: '#f8e45c',
    critical: '#ff7b72',
    track: 'rgba(255, 255, 255, 0.16)',
    text: 'rgba(255, 255, 255, 0.92)',
};

function cssVar(name, fallback) {
    if (typeof window === 'undefined' || !document.documentElement)
        return fallback;
    const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
}

export function gaugeColours() {
    return {
        ok: cssVar('--canvas-accent', FALLBACK_COLOURS.ok),
        warning: cssVar('--warn-accent', FALLBACK_COLOURS.warning),
        critical: cssVar('--crit-accent', FALLBACK_COLOURS.critical),
        track: FALLBACK_COLOURS.track,
        text: FALLBACK_COLOURS.text,
    };
}

export const GAUGE_COLOURS = FALLBACK_COLOURS;

export function gaugeTone(percent, settings) {
    // thresholdState tolerates an inverted or equal pair, like the popup does.
    return thresholdState(percent, settings['warning-threshold'], settings['critical-threshold']);
}

// Remembered metrics contain labels only. These adapters always emit text
// values, including DeepSeek and Moonshot labels that are currency codes.
const TEXT_SAMPLES = new Map([
    ['deepseek', '12.50 total (2.50 granted, 10.00 topped up)'],
    ['moonshot', '12.50 available (10.00 cash, 2.50 voucher)'],
    ['openrouter', '$12.50'],
    ['zen', '$12.50'],
]);

function sampleReset(provider, label) {
    // A deduplicated window may end in a counter after the duration or name.
    const window = label.trim().toLowerCase().replace(/ \d+$/, '');
    if (/\b(?:30d|monthly)$/.test(window)
        || (provider === 'copilot' && /^premium(?: requests)?$/.test(window))
        || (provider === 'zai' && window === 'mcp'))
        return '15d';
    if (/\bweekly$/.test(window))
        return '04d21h';
    if (/\bdaily$/.test(window))
        return '12h00m';

    const duration = /\b([1-9]\d*)([dhms])$/.exec(window);
    if (!duration)
        return '—';
    const [, amount, unit] = duration;
    const count = Number(amount);
    const pad = number => String(number).padStart(2, '0');
    switch (unit) {
    case 'd':
        if (count >= 5)
            return '04d21h';
        return count === 1 ? '12h00m' : `${pad(Math.floor(count / 2))}d`;
    case 'h':
        return count >= 3 ? '02h30m' : count === 2 ? '01h00m' : '30m';
    case 'm':
        return count > 1 ? `${pad(Math.min(15, Math.floor(count / 2)))}m` : '0′30″';
    default: // Seconds use the backend's sub-minute format.
        return `0′${pad(Math.min(30, Math.max(1, Math.floor(count / 2))))}″`;
    }
}

const SAMPLE_PERCENTS = [24, 8.4, 100, 64, 91, 45];

export function previewGrid(layout, metrics, settings) {
    const prefs = {has: key => key in settings, getBoolean: key => Boolean(settings[key])};
    const samples = new Map();
    let hasReset = false;
    layout.providers.forEach((entry, providerIndex) => {
        const {id} = entry;
        const {order} = providerGridSpan(entry, metrics.get(id), layout.columns);
        const provider = id.split(':', 1)[0];
        const value = TEXT_SAMPLES.get(provider);
        const gauges = new Map();
        order.forEach((label, gaugeIndex) => {
            const pct = SAMPLE_PERCENTS[(providerIndex * 2 + gaugeIndex) % SAMPLE_PERCENTS.length];
            const metric = {
                label,
                value,
                pct: value === undefined ? pct : null,
                reset: value === undefined ? sampleReset(provider, label) : '—',
            };
            const resetText = shouldShowResetGlobal(prefs, metric) ? resetTextGlobal(prefs, metric) : '';
            hasReset ||= Boolean(resetText);
            gauges.set(label, {...metric, resetText});
        });
        samples.set(id, gauges);
    });
    const geometry = popupGeometry(settings, hasReset);
    const {cellWidth, padding, gaugeSpacing, metricSpacing, labelFont, resetFont, cardGap} = geometry;
    const grid = layoutGrid(layout, metrics, {
        cellWidth,
        columnGap: gaugeSpacing,
        rowGap: gaugeSpacing,
        headerHeight: geometry.headerHeight,
        cellHeight: geometry.cellHeight,
        padding,
        cardGap,
        cellHeightFor: (id, label) => {
            const metric = samples.get(id)?.get(label);
            if (!metric || isPercentageMetric(metric))
                return 0;
            return textMetricCellHeight({
                ...metric,
                width: cellWidth - 2 * padding,
                spacing: metricSpacing,
                labelFontSize: labelFont,
                resetFontSize: resetFont,
            });
        },
    });
    return {grid, geometry, samples};
}

export function previewHeader({header, card, w}) {
    if (w !== 1)
        return header;
    const inset = Math.min(header.x - card.x, 3);
    return {...header, x: card.x + inset, width: card.width - 2 * inset};
}

/**
 * A one-column card turns its header compact only when the title alone names
 * the provider: a placeholder or a balance provider's own title.  A fabricated
 * plan label (Pro, Team, Business) identifies nothing without its icon, so a
 * subscription sample keeps the full header.  `samplePlans` holds the plan
 * labels the caller fabricates; the Layout editor fabricates none.
 */
export function previewHeaderCompact(provider, samplePlans = {}) {
    if (provider.w !== 1)
        return false;
    return Boolean(provider.placeholder) || !(provider.id.split(':', 1)[0] in samplePlans);
}

export function sampleGaugeContent(metric, geometry, settings, colours) {
    const {label, value, pct, resetText} = metric;
    const {labelFont, resetFont, metricSpacing} = geometry;
    const ring = isPercentageMetric(metric) ? h('canvas') : null;
    if (ring)
        drawPopupGauge(ring, geometry, settings, pct, colours);
    const caption = h('div', {
        class: ring ? 'preview-gauge-label' : 'preview-gauge-label preview-gauge-wrap',
        style: `font-size:${labelFont}px;margin-top:${ring ? metricSpacing : 0}px;`,
        dataset: {fontSize: String(labelFont)},
        text: label,
        title: label,
    });
    const balance = ring ? null : h('div', {
        class: 'preview-gauge-value preview-gauge-wrap',
        style: `font-size:${labelFont}px;margin-top:${metricSpacing}px;`,
        text: value,
    });
    const reset = resetText ? h('div', {
        class: 'preview-gauge-reset',
        style: `font-size:${resetFont}px;`,
        dataset: {fontSize: String(resetFont)},
        text: resetText,
    }) : null;
    return [ring, caption, balance, reset].filter(Boolean);
}

export function unavailableGauge(placeholder, geometry, settings, origin = {x: 0, y: 0}) {
    const canvas = h('canvas', {'aria-hidden': 'true'});
    drawPopupGauge(canvas, geometry, settings, null);
    return h('div', {
        class: 'preview-gauge-unavailable',
        style: `left:${placeholder.x - origin.x}px;top:${placeholder.y - origin.y}px;`
            + `width:${placeholder.width}px;height:${placeholder.height}px;`
            + `font-size:${geometry.labelFont}px;gap:${geometry.metricSpacing}px;`,
    }, canvas, h('span', {text: 'No gauge data'}));
}

/**
 * Exact popup geometry, mirroring extension.js (`_circleMeter`,
 * `_widgetCellHeight` and the widget grid in `_renderWidgetPopup`).  The preview
 * lays out the saved popup layout with these numbers at 1:1 and then scales the
 * whole thing, so spacing behaves like the real popup.
 */
export function popupGeometry(settings, hasReset = true) {
    const radius = Math.max(10, Math.min(32, Number(settings['circle-radius']) || 16));
    const padding = Math.max(0, Number(settings['layout-padding']) || 0);
    const gaugeSpacing = Math.max(0, Number(settings['layout-gauge-spacing']) || 0);
    const metricSpacing = Math.max(0, Number(settings['circle-metric-spacing']) || 0);
    const labelFont = Number(settings['gauge-label-font-size']) || 11;
    const resetFont = Number(settings['gauge-reset-font-size']) || 10;
    const shape = circleGaugeLayout(
        radius,
        settings['gauge-percent-font-size'],
        settings['gauge-percent-offset'],
    );
    const {stroke, percentFont, offset, centerY} = shape;
    // The ring always reserves the number's height, like the popup's.
    const ringHeight = shape.height;
    return {
        radius,
        padding,
        gaugeSpacing,
        metricSpacing,
        labelFont,
        resetFont,
        percentFont,
        offset,
        stroke,
        centerY,
        ringWidth: radius * 2,
        ringHeight,
        cardGap: Math.max(0, Number(settings['layout-gap']) || 0),
        cellWidth: Math.max(56, Math.ceil(2 * radius + 24)) + 2 * padding,
        headerHeight: 24 + 2 * padding,
        cellHeight: widgetCellHeight({
            radius,
            spacing: metricSpacing,
            percentFontSize: settings['gauge-percent-font-size'],
            percentOffsetPct: settings['gauge-percent-offset'],
            labelFontSize: labelFont,
            resetFontSize: resetFont,
            hasReset,
        }) + 2 * padding,
    };
}

/**
 * Draw one popup ring exactly as `_circleMeter` does (cropped container).
 * `colours` is a gaugeColours() result: a caller drawing many rings resolves
 * it once per redraw instead of once per ring (each resolve reads the
 * computed style three times).
 */
export function drawPopupGauge(canvas, geometry, settings, percent, colours = gaugeColours()) {
    const {ringWidth: width, ringHeight: height, stroke, centerY, percentFont, offset} = geometry;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
    const context = canvas.getContext('2d');
    context.setTransform(dpr, 0, 0, dpr, 0, 0);
    context.clearRect(0, 0, width, height);
    const cx = width / 2;
    const radius = Math.max(1, (width - stroke) / 2 - 0.5);
    context.lineWidth = stroke;
    context.lineCap = 'butt';
    context.strokeStyle = colours.track;
    context.beginPath();
    context.arc(cx, centerY, radius, GAUGE_START_ANGLE, GAUGE_END_ANGLE);
    context.stroke();
    if (percent === null)
        return;
    const shown = flooredPercent(percent);
    const arc = gaugeArcAngles(shown, stroke, radius);
    if (arc) {
        // Colour follows the raw value (like the popup), the arc the floored one.
        context.strokeStyle = colours[gaugeTone(Math.max(0, Math.min(100, percent)), settings)];
        context.beginPath();
        context.arc(cx, centerY, radius, arc.startAngle, arc.endAngle);
        context.stroke();
    }
    const text = circlePercentText(percent, settings['gauge-percent']);
    if (text) {
        context.fillStyle = colours.text;
        context.font = `700 ${percentFont}px Cantarell, system-ui, sans-serif`;
        context.textAlign = 'center';
        context.textBaseline = 'middle';
        context.fillText(text, cx, centerY + offset);
    }
}
