import {
    cardInfo,
    cardProviderId,
    clearPreview,
    fitLayoutToColumns,
    hasPreview,
    metricMap,
    previewedSettings,
    previewSetting,
    providerTitle,
    saveChange,
    saveLayoutColumns,
    saveSetting,
    state,
} from './store.js';
import {constrainThresholdEdit, gaugeHoverText, isFullPercent, normalizeThresholds} from '../meter-layout.js';
import {layoutGrid, MAX_LAYOUT_COLUMNS, normalizeLayoutColumns} from '../layout-model.js';
import {providerHeaderLabels, providerTitleOverflows} from '../provider-header.js';
import {drawPopupGauge, gaugeColours, popupGeometry} from './gauge-preview.js';
import {
    h,
    icon,
    panel,
    rangeControl,
    row,
    segmentedControl,
    switchControl,
    uiIcon,
} from './ui.js';

// The page re-renders on every setting change, so the open/closed state of the
// live preview lives outside the render function. null = follow the breakpoint.
let previewCollapsed = null;
let activePreview = null;

// Illustrative values only: the preview lays out the *saved* popup layout with
// the popup's exact geometry (see `popupGeometry`) and scales it to fit, so
// spacing, wrapping and card order behave like the real popup.  It never shows
// real usage.
const SAMPLE_PLANS = {
    claude: 'Team', codex: 'Business', go: 'Go', zai: 'Pro', gemini: 'Pro', copilot: 'Pro',
};
const SAMPLE_PERCENTS = [24, 8.4, 100, 64, 91, 45];
const DEFAULT_LABELS = {
    claude: ['5h', '7d', 'Fable 7d'],
    codex: ['5h', '7d'],
};

// Same zero-padded shape the backend produces (`_pad_reset`).
function sampleReset(label) {
    if (/\d+h$/i.test(label))
        return '02h30m';
    if (/\b30d$/i.test(label))
        return '15d';
    if (/\d+d$/i.test(label))
        return '04d21h';
    return '06d08h';
}

// The saved layout, with every provider's gauge list resolved the way the
// popup does (saved order minus hidden gauges).  Returns the layout and the
// metric map that `layoutGrid` needs.
function previewModel(settings) {
    const hidden = new Set(settings['hidden-metrics'] ?? []);
    const known = metricMap();
    // The popup width is the saved (or, while its slider is dragged, the
    // previewed) maximum, not what the cards need.
    const columns = normalizeLayoutColumns(settings['layout-columns']);
    const base = state.layout?.providers?.length
        ? state.layout
        : {
            columns,
            providers: Object.keys(DEFAULT_LABELS).map(id => ({id, order: [], gaugeColumns: 3})),
        };
    const metrics = new Map();
    const providers = base.providers.map(entry => {
        // A Codex workspace card (`codex:<id>`) shows the provider's gauges.
        const providerId = cardProviderId(entry.id);
        let labels = entry.order?.length ? entry.order : (known.get(entry.id) ?? []);
        if (!labels.length && !known.has(entry.id))
            labels = DEFAULT_LABELS[providerId] ?? ['5h', '7d'];
        labels = labels.filter(label => !hidden.has(`${providerId}:${label}`));
        metrics.set(entry.id, labels);
        return {...entry, order: labels};
    });
    return {layout: fitLayoutToColumns({...base, providers}, metrics, columns), metrics};
}

function liveSampleCard() {
    const stack = h('div', {class: 'appearance-sample-stack', id: 'appearance-preview-body'});
    const footer = h('div', {class: 'sample-footer'});

    const cap = h('button', {
        class: 'preview-cap',
        type: 'button',
        'aria-expanded': 'true',
        'aria-controls': 'appearance-preview-body',
    },
        h('span', {class: 'preview-title', text: 'Preview'}),
        h('span', {class: 'preview-provider', text: '· Sample data'}),
        h('span', {class: 'preview-hint'}),
        uiIcon('chevron', 'preview-chevron'));
    const tooltip = h('div', {class: 'sample-gauge-tooltip', role: 'tooltip', hidden: true});
    const preview = h('div', {class: 'appearance-preview'}, cap, stack, footer, tooltip);
    const hint = cap.querySelector('.preview-hint');
    let hoveredGauge = null;
    let focusedGauge = null;

    function updateTooltip() {
        const keyboardGauge = focusedGauge?.canvas.matches(':focus-visible') ? focusedGauge : null;
        const gauge = hoveredGauge ?? keyboardGauge;
        tooltip.hidden = true;
        if (!gauge)
            return;

        const ring = gauge.canvas.getBoundingClientRect();
        const panel = preview.getBoundingClientRect();
        const topEdge = panel.top + preview.clientTop;
        const bottomEdge = topEdge + preview.clientHeight;
        const stackTop = stack.getBoundingClientRect().top + stack.clientTop;
        if (ring.bottom <= Math.max(topEdge, stackTop)
            || ring.top >= Math.min(bottomEdge, stackTop + stack.clientHeight))
            return;

        tooltip.textContent = gauge.text;
        tooltip.hidden = false;
        const left = ring.left - panel.left - preview.clientLeft + (ring.width - tooltip.offsetWidth) / 2;
        const above = ring.top - topEdge - tooltip.offsetHeight - 6;
        const top = above >= 4 ? above : ring.bottom - topEdge + 6;
        const rightLimit = preview.clientWidth - tooltip.offsetWidth - 4;
        const bottomLimit = preview.clientHeight - tooltip.offsetHeight - 4;
        tooltip.style.left = `${Math.max(4, Math.min(left, rightLimit))}px`;
        tooltip.style.top = `${preview.scrollTop + Math.max(4, Math.min(top, bottomLimit))}px`;
    }

    const clearHover = () => {
        hoveredGauge = null;
        updateTooltip();
    };
    stack.addEventListener('scroll', clearHover);
    preview.addEventListener('scroll', clearHover);
    preview.addEventListener('keydown', event => {
        if (event.key === 'Escape' && !tooltip.hidden) {
            hoveredGauge = null;
            focusedGauge = null;
            updateTooltip();
        }
    });

    const applyCollapsed = collapsed => {
        preview.classList.toggle('collapsed', collapsed);
        cap.setAttribute('aria-expanded', String(!collapsed));
        if (hint)
            hint.textContent = collapsed ? 'Show all' : 'Show less';
    };

    // Default follows the viewport, but an explicit choice wins from then on.
    const startsCollapsed = previewCollapsed
        ?? window.matchMedia('(max-width: 1100px)').matches;
    applyCollapsed(startsCollapsed);

    const togglePreview = () => {
        previewCollapsed = !preview.classList.contains('collapsed');
        applyCollapsed(previewCollapsed);
        redraw();
    };
    cap.addEventListener('click', togglePreview);
    // While collapsed the whole bar is the target, not just the caption row.
    preview.addEventListener('click', event => {
        if (event.target.closest('.preview-cap'))
            return;
        if (preview.classList.contains('collapsed'))
            togglePreview();
    });

    // The replica is built at 1:1 popup pixels and scaled to the panel width.
    let viewport = null;
    let inner = null;
    let window_ = {x: 0, y: 0, width: 1, height: 1};
    let availableWidth = 0;
    const applyScale = width => {
        availableWidth = width;
        const scale = width ? Math.min(1, width / window_.width) : 1;
        viewport.style.width = `${Math.floor(window_.width * scale)}px`;
        viewport.style.height = `${Math.ceil(window_.height * scale)}px`;
        inner.style.transform = `scale(${scale}) translate(${-window_.x}px, ${-window_.y}px)`;
        updateTooltip();
    };
    const scaleObserver = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(() => {
        const width = stack.clientWidth;
        // Scaling changes the preview height. Only respond to width changes.
        if (viewport && width !== availableWidth)
            applyScale(width);
    });
    const updateStuck = () => {
        const top = preview.getBoundingClientRect().top;
        preview.classList.toggle('is-stuck', window.scrollY > 0 && top <= 9);
    };
    let redrawFrame = null;
    const cancelRedraw = () => {
        if (redrawFrame !== null) {
            window.cancelAnimationFrame(redrawFrame);
            redrawFrame = null;
        }
    };
    const queueRedraw = () => {
        if (redrawFrame === null) {
            redrawFrame = window.requestAnimationFrame(() => {
                redrawFrame = null;
                redraw();
            });
        }
    };

    function redraw() {
        cancelRedraw();
        hoveredGauge = null;
        focusedGauge = null;
        updateTooltip();
        const collapsed = preview.classList.contains('collapsed');
        // Saved settings plus any slider value still being dragged.
        const settings = previewedSettings();
        const geo = popupGeometry(settings);
        const headerOptions = {
            showCardTitle: settings['show-card-title'] ?? true,
            showOrgName: Boolean(settings['show-org-name']),
            showUserInfo: Boolean(settings['show-user-info']),
        };
        const showResetFull = Boolean(settings['show-reset-when-full-global']);
        const colours = gaugeColours();
        const {layout, metrics} = previewModel(settings);
        const grid = layoutGrid(layout, metrics, {
            cellWidth: geo.cellWidth,
            columnGap: geo.gaugeSpacing,
            rowGap: geo.gaugeSpacing,
            headerHeight: geo.headerHeight,
            cellHeight: geo.cellHeight,
            padding: geo.padding,
            cardGap: geo.cardGap,
        });

        inner = h('div', {class: 'popup-replica-grid'});
        inner.style.width = `${grid.width}px`;
        inner.style.height = `${grid.height}px`;

        const narrowHeaders = [];
        let index = 0;
        for (const provider of grid.providers) {
            const card = h('div', {class: 'popup-replica-card'});
            card.style.cssText = `left:${provider.card.x}px;top:${provider.card.y}px;`
                + `width:${provider.card.width}px;height:${provider.card.height}px;`;
            inner.append(card);

            const providerId = cardProviderId(provider.id);
            let plan = SAMPLE_PLANS[providerId] ?? cardInfo(provider.id).title;
            if (providerId === 'claude' || providerId === 'codex')
                plan = `${plan} (Acme)`;
            const {title, user} = providerHeaderLabels(
                {key: providerId, plan, user: 'you@example.com'}, headerOptions);
            const singleColumnTitle = provider.w === 1 && Boolean(title);
            const planLabel = title ? h('span', {class: 'sample-plan', text: title}) : null;
            const userLabel = user ? h('span', {class: 'sample-user', text: user}) : null;
            const header = h('div', {
                class: singleColumnTitle ? 'sample-header single-column' : 'sample-header',
            }, icon(providerId, providerTitle(providerId)), planLabel, singleColumnTitle ? null : userLabel);
            const {x, y, width, height} = provider.header;
            header.style.cssText = `left:${x}px;top:${y}px;height:${height}px;`;
            header.style.width = singleColumnTitle ? 'max-content' : `${width}px`;
            inner.append(header);
            if (singleColumnTitle)
                narrowHeaders.push({provider, header, planLabel, userLabel});

            provider.gauges.forEach((gauge, gaugeIndex) => {
                const pct = SAMPLE_PERCENTS[(index * 2 + gaugeIndex) % SAMPLE_PERCENTS.length];
                const canvas = h('canvas');
                drawPopupGauge(canvas, geo, settings, pct, colours);
                const hoverText = gaugeHoverText({pct, is_remaining: true}, settings['gauge-percent']);
                if (hoverText && (!collapsed || index === 0)) {
                    const target = {canvas, text: hoverText};
                    canvas.tabIndex = 0;
                    canvas.setAttribute('role', 'img');
                    canvas.setAttribute('aria-label', `${providerTitle(providerId)}, ${gauge.label}, ${hoverText}`);
                    canvas.addEventListener('pointerenter', event => {
                        if (event.pointerType === 'touch')
                            return;
                        hoveredGauge = target;
                        updateTooltip();
                    });
                    canvas.addEventListener('pointerleave', () => {
                        if (hoveredGauge === target)
                            clearHover();
                    });
                    canvas.addEventListener('focus', () => {
                        focusedGauge = target;
                        updateTooltip();
                    });
                    canvas.addEventListener('blur', () => {
                        if (focusedGauge === target) {
                            focusedGauge = null;
                            updateTooltip();
                        }
                    });
                }
                const resetText = isFullPercent(pct) && !showResetFull ? '' : sampleReset(gauge.label);
                const cell = h('div', {class: 'sample-gauge'},
                    canvas,
                    h('div', {
                        class: 'sample-gauge-label',
                        style: `font-size:${geo.labelFont}px;margin-top:${geo.metricSpacing}px;`,
                        text: gauge.label,
                    }),
                    resetText
                        ? h('div', {
                            class: 'sample-gauge-reset',
                            style: `font-size:${geo.resetFont}px;`,
                            text: resetText,
                        })
                        : null);
                cell.style.cssText += `left:${gauge.x}px;top:${gauge.y}px;`
                    + `width:${gauge.width}px;height:${gauge.height}px;`;
                inner.append(cell);
            });
            index++;
        }

        // Collapsed = the first card only, at the same scale and spacing.
        const first = grid.providers[0];
        window_ = collapsed && first
            ? {x: first.card.x, y: first.card.y, width: first.card.width, height: first.card.height}
            : {x: 0, y: 0, width: Math.max(1, grid.width), height: Math.max(1, grid.height)};
        viewport = h('div', {class: 'popup-replica'}, inner);
        stack.replaceChildren(viewport);
        // Measure the icon and title in the rendered font before constraining
        // the header or applying the preview scale.
        const previewWidth = stack.clientWidth;
        const naturalWidths = narrowHeaders.map(({header}) => header.getBoundingClientRect().width);
        narrowHeaders.forEach(({provider, header, planLabel, userLabel}, index) => {
            const width = provider.header.width;
            header.style.width = `${width}px`;
            if (providerTitleOverflows(provider.w, naturalWidths[index], width))
                planLabel.remove();
            else if (userLabel)
                header.append(userLabel);
        });
        applyScale(previewWidth);

        if (settings['show-settings-action'])
            footer.replaceChildren(uiIcon('settings'), h('span', {text: 'Settings'}));
        else
            footer.replaceChildren();
        footer.hidden = !settings['show-settings-action'];
    }

    return {
        element: preview,
        redraw,
        queueRedraw,
        mount() {
            scaleObserver?.observe(stack);
            window.addEventListener('scroll', updateStuck, {passive: true});
            redraw();
            updateStuck();
        },
        dispose() {
            cancelRedraw();
            scaleObserver?.disconnect();
            window.removeEventListener('scroll', updateStuck);
            hoveredGauge = null;
            focusedGauge = null;
            updateTooltip();
        },
    };
}

// Range controls of the page being shown, by settings key, so a slider that
// pushes another one (the colour thresholds) can move it too.
const rangeControls = new Map();
// Move a range control (slider and number field) without firing its events.
function setRangeUi(control, value) {
    const input = control?.querySelector('input[type="range"]');
    if (!input)
        return;
    input.value = String(value);
    const output = control.querySelector('input.range-value');
    if (output)
        output.value = input.value;
    const min = Number(input.min);
    const max = Number(input.max);
    input.style.setProperty('--fill', `${(Number(input.value) - min) / Math.max(1, max - min) * 100}%`);
}

// `constrain(key, value)` maps one slider edit to every setting it affects
// ({key: value, ...}); sliders that push a sibling use it.  While dragging
// only the store's preview overlay changes (never state.settings), and it is
// dropped again if the drag ends without a `change` event.
function sliderRow(title, description, key, {min, max, step = 1, unit = 'px', disabled = false, className = '', redraw, previewMode = '', focusPreview, blurPreview, value = state.settings[key], constrain = null, save = saveSetting}) {
    const touched = new Set();
    const edits = next => constrain ? constrain(key, next) : {[key]: next};
    const control = rangeControl(value, {
        min,
        max,
        step,
        unit,
        disabled,
        onInput: next => {
            for (const [editKey, editValue] of Object.entries(edits(next))) {
                touched.add(editKey);
                previewSetting(editKey, editValue);
                if (editKey !== key)
                    setRangeUi(rangeControls.get(editKey), editValue);
            }
            redraw?.();
        },
        onChange: next => {
            // saveSetting/saveChange own the optimistic update and the rollback;
            // onInput above only drives the live preview while dragging.
            const changed = {};
            for (const [editKey, editValue] of Object.entries(edits(next))) {
                touched.delete(editKey);
                if (editKey === key || JSON.stringify(state.settings[editKey]) !== JSON.stringify(editValue))
                    changed[editKey] = editValue;
                else
                    clearPreview(editKey);
            }
            // An edit that pushes a sibling (the thresholds) changes several
            // keys: one atomic /api/settings/batch request, so a failure or a
            // concurrent refresh never sees one threshold without the other.
            const keys = Object.keys(changed);
            const saving = keys.length > 1
                ? [saveChange({settings: changed})]
                : keys.map(editKey => save(editKey, changed[editKey]));
            redraw?.();
            for (const promise of saving)
                promise.catch(() => {});
        },
    });
    rangeControls.set(key, control);
    // A drag that ends without `change` (pointercancel, focus lost mid-drag)
    // must not leave its value in the preview or on the sliders.
    const abandon = () => {
        let dropped = false;
        for (const editKey of touched) {
            if (!hasPreview(editKey))
                continue;
            clearPreview(editKey);
            setRangeUi(rangeControls.get(editKey), state.settings[editKey]);
            dropped = true;
        }
        touched.clear();
        if (dropped)
            redraw?.();
    };
    control.addEventListener('pointercancel', abandon);
    control.addEventListener('focusout', event => {
        if (!control.contains(event.relatedTarget))
            abandon();
    });
    if (previewMode) {
        control.addEventListener('focusin', () => focusPreview?.(previewMode));
        control.addEventListener('focusout', () => blurPreview?.(previewMode));
    }
    const element = row(title, description, control);
    element.classList.add('row-range');
    if (className)
        element.classList.add(className);
    if (disabled)
        element.classList.add('is-disabled');
    return element;
}

function rerender() {
    const container = document.getElementById('content');
    if (container)
        renderAppearance(container);
}

/**
 * The top bar icon's colour source and scope. The mode follows the same
 * severity rules as the gauges; the gauge picker pins the scope to specific
 * windows (`topbar-metrics`, provider:workspace:label keys the extension
 * publishes with friendly labels in `topbarMetricOptions`).
 */
function topbarPanel(rerenderView) {
    const settings = state.settings;
    const options = state.data?.topbarMetricOptions ?? [];
    const pinned = new Set(settings['topbar-metrics'] ?? []);
    const mode = row('Icon colour',
        'Worst never looks healthier than the least healthy gauge. Average follows the selected gauges, or the popup when none are selected.',
        segmentedControl([
            {value: 'worst', label: 'Worst gauge', title: 'Follow the least healthy gauge in scope'},
            {value: 'average', label: 'Average', title: 'Follow the average remaining percent of the selected gauges'},
            {value: 'neutral', label: 'No colour', title: 'Keep the icon uncoloured; the error badge still reports failures'},
        ], settings['topbar-icon-mode'] ?? 'worst', value => {
            saveSetting('topbar-icon-mode', value).catch(() => {});
        }));

    if (!options.length) {
        return panel('Top bar icon',
            'Colour of the icon in the top panel. The popup gauges are unchanged.',
            mode,
            row('Top bar gauges',
                'Open the Agent Quota popup once so the detected gauges can be listed here.',
                h('span', {class: 'pill muted', text: 'Not detected'})));
    }

    // The "Following popup" pill / "Follow popup" button mirrors the current
    // pin set. Clearing must also uncheck the gauge chips (and drop a pin
    // whose provider is unavailable, whose chip only exists because it was
    // pinned), so a full re-render is the one step that cannot desync.
    const scopeControl = h('div', {class: 'scope-control'});
    const renderScopeControl = () => {
        const pinnedNow = new Set(state.settings['topbar-metrics'] ?? []);
        scopeControl.replaceChildren(
            pinnedNow.size
                ? h('button', {
                    class: 'button ghost',
                    type: 'button',
                    text: 'Follow popup',
                    onClick: () => {
                        saveSetting('topbar-metrics', []).catch(() => {});
                        // Unchecks every chip and drops unavailable-only
                        // pins in one step; state.settings is already the
                        // optimistic value.
                        rerenderView();
                    },
                })
                : h('span', {class: 'pill muted', text: 'Following popup'}));
    };
    renderScopeControl();

    const toggles = options.map(option => {
        const input = h('input', {type: 'checkbox', checked: pinned.has(option.key)});
        input.addEventListener('change', async () => {
            const current = new Set(state.settings['topbar-metrics'] ?? []);
            input.checked ? current.add(option.key) : current.delete(option.key);
            const next = options.filter(item => current.has(item.key)).map(item => item.key);
            // Keep pins whose provider is missing from the current payload: the
            // provider may only be failing or temporarily disabled, not gone.
            for (const key of current) {
                if (!options.some(item => item.key === key))
                    next.push(key);
            }
            try {
                await saveSetting('topbar-metrics', next);
                renderScopeControl();
            } catch (_error) {
                rerenderView();
            }
        });
        return h('label', {class: 'gauge-toggle'}, input, h('span', {text: option.label}));
    });

    return panel('Top bar icon',
        'Colour of the icon in the top panel. The popup gauges are unchanged.',
        mode,
        row('Top bar gauges',
            'Select the gauges the icon should follow. Select none to follow the gauges visible in the popup.',
            scopeControl),
        h('div', {class: 'gauge-toggle-list'}, toggles));
}

export function disposeAppearance() {
    if (!activePreview)
        return;
    activePreview.dispose();
    activePreview = null;
    // A drag ends when its controls are removed.
    clearPreview();
    rangeControls.clear();
}

export function renderAppearance(container) {
    disposeAppearance();
    const settings = state.settings;
    const sample = liveSampleCard();
    activePreview = sample;
    const redraw = sample.queueRedraw;
    const numbersHidden = settings['gauge-percent'] === 'hidden';

    const thresholds = normalizeThresholds(
        settings['warning-threshold'], settings['critical-threshold']);
    const constrainThreshold = (key, next) => constrainThresholdEdit(key, next, state.settings);
    const colors = panel(
        'Quota colours',
        'Gauges start green and change colour as remaining quota drops. The thresholds live in the '
        + '[display] table of config.toml, which the agent-quota CLI reads too, so the terminal '
        + 'tables, the gauges, and the top-bar icon always agree.',
        // Red must stay below amber, or red would hide every amber value:
        // moving one slider pushes the other.  Shown values are normalised so
        // a hand-edited inverted pair does not mislead.
        sliderRow('Amber threshold', 'Quota at or below this percentage turns amber (always above red).',
            'warning-threshold', {
                min: 1, max: 99, unit: '%', className: 'row-warn', redraw,
                value: thresholds.warning, constrain: constrainThreshold,
            }),
        sliderRow('Red threshold', 'Quota at or below this percentage turns red (always below amber).',
            'critical-threshold', {
                min: 0, max: 98, unit: '%', className: 'row-crit', redraw,
                value: thresholds.critical, constrain: constrainThreshold,
            }),
    );

    const focusPreview = mode => {
        sample.element.classList.toggle(`preview-${mode}`, true);
    };
    const blurPreview = mode => {
        sample.element.classList.remove(`preview-${mode}`);
    };

    const percentControl = segmentedControl([
        {value: 'percent', label: 'Percent', title: 'Show “99%” inside each ring'},
        {value: 'number', label: 'Value', title: 'Show “99” inside each ring'},
        {value: 'hidden', label: 'None', title: 'Show usage on hover or focus'},
    ], settings['gauge-percent'], value => {
        saveSetting('gauge-percent', value).catch(() => {});
        renderAppearance(container);
        container.querySelector('[data-setting="gauge-percent"] [aria-checked="true"]')?.focus({preventScroll: true});
    });
    percentControl.setAttribute('data-setting', 'gauge-percent');

    const gauge = panel(
        'Gauge & text size',
        'Adjust the size of the rings and the text inside and below them.',
        row('Number inside rings',
            'What to show in the middle of each ring.',
            percentControl),
        numbersHidden
            ? h('div', {class: 'row-note'},
                uiIcon('hidden'),
                h('span', {text: 'Hover over a ring or focus it with Tab to see its usage.'}))
            : null,
        sliderRow('Ring size',
            'Radius of each circular gauge.',
            'circle-radius', {min: 10, max: 32, redraw}),
        numbersHidden
            ? null
            : [
                sliderRow('Number vertical position',
                    'Moves the number up or down inside the ring.',
                    'gauge-percent-offset', {min: -50, max: 100, unit: '%', redraw}),
                sliderRow('Number size',
                    'Font size of the number inside the ring. Auto scales with the ring.',
                    'gauge-percent-font-size', {min: 0, max: 32, redraw}),
            ],
        sliderRow('Window label size',
            'Font size of labels like 5h or 7d below each gauge.',
            'gauge-label-font-size', {
                min: 6, max: 24, redraw,
                previewMode: 'labels', focusPreview, blurPreview,
            }),
        sliderRow('Reset countdown size',
            'Font size of the time until reset below each label.',
            'gauge-reset-font-size', {
                min: 6, max: 24, redraw,
                previewMode: 'labels', focusPreview, blurPreview,
            }),
    );

    const spacing = panel(
        'Card spacing',
        'Breathing room around cards and between gauges in the popup.',
        sliderRow('Space between gauges',
            'Gap between neighbouring gauges on the grid.',
            'layout-gauge-spacing', {min: 0, max: 32, redraw}),
        sliderRow('Space between cards',
            'Gap separating one provider card from the next.',
            'layout-gap', {min: 0, max: 32, redraw}),
        sliderRow('Padding inside cards',
            'Inner margin around each card.',
            'layout-padding', {min: 0, max: 24, redraw}),
    );

    const width = panel(
        'Popup width',
        'The popup is never wider than this many gauge columns.',
        // Saved through saveLayoutColumns, which repacks a saved layout for
        // the new width in the same write (cards wider than it are clamped).
        sliderRow('Maximum columns',
            'Widest the popup may get, in gauge columns. Cards wider than this are '
            + 'clamped and re-packed to fit.',
            'layout-columns', {
                min: 1, max: MAX_LAYOUT_COLUMNS, unit: 'cols', redraw,
                value: normalizeLayoutColumns(settings['layout-columns']),
                save: (_key, next) => saveLayoutColumns(next),
            }),
    );

    const showCardTitle = settings['show-card-title'] ?? true;
    const titleDependent = {disabled: !showCardTitle};
    const userSwitch = switchControl(settings['show-user-info'], value => {
        const saving = saveSetting('show-user-info', value);
        sample.redraw();
        saving.catch(() => {});
    }, '', titleDependent);
    const orgSwitch = switchControl(settings['show-org-name'], value => {
        const saving = saveSetting('show-org-name', value);
        sample.redraw();
        saving.catch(() => {});
    }, '', titleDependent);
    const popup = panel(
        'Popup details',
        'Extra labels and menu items shown in the popup.',
        row('Show card titles',
            'Display the plan and enabled account details next to each provider icon.',
            switchControl(showCardTitle, value => {
                const saving = saveSetting('show-card-title', value);
                userSwitch.querySelector('input').disabled = !value;
                orgSwitch.querySelector('input').disabled = !value;
                sample.redraw();
                saving.catch(() => {});
            })),
        row('Show user information',
            'Display the signed-in account or email on each provider card.', userSwitch),
        row('Show organization name',
            'Include the Claude or Codex workspace name on Team and Business plans.', orgSwitch),
        row('Show reset time at 100%',
            'Keep the reset countdown visible even when a quota window is completely full.',
            switchControl(Boolean(settings['show-reset-when-full-global']), value => {
                const saving = saveSetting('show-reset-when-full-global', value);
                sample.redraw();
                saving.catch(() => {});
            })),
        row('Show Settings button in popup',
            'Put a shortcut to this page at the bottom of the top-bar menu.',
            switchControl(settings['show-settings-action'], value => {
                const saving = saveSetting('show-settings-action', value);
                sample.redraw();
                saving.catch(() => {});
            })),
    );

    container.replaceChildren(
        h('div', {class: 'appearance-grid'},
            h('div', {class: 'appearance-controls'}, colors, topbarPanel(rerender), gauge, width, spacing, popup),
            sample.element),
    );
    sample.mount();
}
