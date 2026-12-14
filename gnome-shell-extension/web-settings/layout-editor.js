import {
    MAX_CARD_TITLE_LENGTH,
    MAX_LAYOUT_COLUMNS,
    defaultLayout,
    insertGauge,
    layoutReadingOrder,
    moveGauge,
    normalizeLayoutColumns,
    packLayout,
    placeProvider,
    providerGridSpan,
    removeProvider,
    setProviderGaugeColumns,
    setProviderTitle,
} from '../layout-model.js';
import {normalizeProviderOrder} from '../meter-layout.js';
import {hiddenPoolsWith} from '../workspace-selection.js';
import {createEditHistory} from './edit-history.js';
import {gaugeColours, previewGrid, previewHeader, previewHeaderCompact, sampleGaugeContent, unavailableGauge} from './gauge-preview.js';
import {
    adaptSavedLayout,
    addProviderEntry,
    cardInfo,
    cardProviderId,
    cardSelectionSettings,
    enabledCardIds,
    fitLayoutToColumns,
    hiddenPools,
    hiddenPoolsClearedFor,
    layoutCards,
    legacyCardIds,
    mergeProviderPools,
    accountOptions,
    metricMap,
    poolCardAccountShown,
    planLayoutImport,
    poolCards,
    restorableHiddenPools,
    poolSplitProviders,
    providerPoolNames,
    providerTitle,
    saveChange,
    saveLayoutColumns,
    showPoolCards,
    showToast,
    splitProviderIntoPools,
    state,
    subscribe,
} from './store.js';
import {
    button,
    h,
    icon,
    panel,
    segmentedControl,
    statusPill,
    uiIcon,
} from './ui.js';

// Module level, so it survives re-renders; edit-history.js drops it as soon as
// the settings it covers change outside the editor, and a server reload
// (hydrate) starts it over.
const history = createEditHistory();
subscribe('reload', () => history.reset());
// A failed sequence can end at its original width, so comparing the final
// snapshot alone cannot identify all undone or rejected writes.
subscribe('rollback', ({key}) => {
    if (!key || key === 'layout-columns')
        history.reset();
});

function clamp(value, lower, upper) {
    return Math.max(lower, Math.min(upper, value));
}

/**
 * Width controls the editor offers for one grid card, shared by the desktop
 * resize handle and the narrow-screen row.  A placeholder card (no gauge
 * data yet) keeps a fixed span: its saved gauge columns describe gauges it
 * does not have, so a column badge would be wrong and a resize would
 * persist a stale `gaugeColumns`.  `maxWidth` never drops below one so a
 * header-only card reads "Maximum width is 1", never 0.
 */
export function cardWidthControls(gridProvider, columns) {
    const width = Math.max(1, Math.round(gridProvider.w));
    if (gridProvider.placeholder)
        return {placeholder: true, width, maxWidth: width, showResizeHandle: false};
    return {
        placeholder: false,
        width,
        maxWidth: Math.max(1, Math.min(normalizeLayoutColumns(columns), gridProvider.order.length)),
        showResizeHandle: gridProvider.order.length > 1 || gridProvider.gaugeColumns > 1,
    };
}

/**
 * The title a card preview shows: its saved custom label when it has one,
 * otherwise the label derived from the provider, workspace or account.
 */
export function cardDisplayTitle(gridProvider, card) {
    return gridProvider.title || card.title;
}

/** The label currently committed for one card, or '' when it has none. */
export function committedCardTitle(layout, providerId) {
    return layout?.providers?.find(provider => provider.id === providerId)?.title ?? '';
}

/**
 * The result of one label field edit: the normalised title, whether it differs
 * from the committed one, and the layout to save (null when nothing changed).
 * A cancelled edit (Escape returns to the committed title) therefore commits
 * nothing and adds no history entry.
 */
export function cardTitleEdit(layout, providerId, value) {
    const previous = committedCardTitle(layout, providerId);
    const next = setProviderTitle(layout, providerId, value);
    const title = committedCardTitle(next, providerId);
    return {title, changed: title !== previous, layout: title === previous ? null : next};
}

/**
 * The action a label field keydown should take.  Enter and Escape belong to an
 * active IME composition (they confirm or cancel it), so the editor must leave
 * them alone until composition ends.  keyCode 229 is the legacy IME signal for
 * browsers that do not set isComposing on the keydown.
 */
export function cardTitleKeyAction(event) {
    if (!event || event.isComposing || event.keyCode === 229)
        return null;
    if (event.key === 'Enter')
        return 'commit';
    if (event.key === 'Escape')
        return 'cancel';
    return null;
}

/**
 * `layout` with the labels currently typed in the editor applied.  Export reads
 * this, so a label typed but not yet blurred is still in the downloaded file;
 * an empty field removes the override, like the committed value would.
 */
export function withPendingCardTitles(layout, drafts = []) {
    return drafts.reduce((next, {id, title}) => setProviderTitle(next, id, title), layout);
}

/**
 * Begin a pointer interaction that will rebuild or replace the panel.  The
 * drag handlers preventDefault on pointerdown, which suppresses focus
 * transfer, so a focused label field would neither blur nor fire change;
 * without this flush the typed label is silently lost.
 */
export function beginDragWithPendingTitlesIn(document, flushCardTitles) {
    flushCardTitles();
    const focused = document.activeElement;
    if (focused?.classList?.contains('card-title-input'))
        focused.blur();
}

/** The JSON written by the Export button, including labels still being typed. */
export function layoutExportJson(layout, drafts = []) {
    return JSON.stringify(withPendingCardTitles(layout, drafts), null, 2);
}

function rowOffsets(rowHeights, gap) {
    const offsets = [];
    let cursor = 0;
    for (let index = 0; index < rowHeights.length; index++) {
        offsets[index] = cursor;
        cursor += rowHeights[index] + (index < rowHeights.length - 1 ? gap : 0);
    }
    return offsets;
}

function orderedHiddenMetrics(hidden, metricOptions) {
    const ordered = [];
    for (const [provider, labels] of Object.entries(metricOptions ?? {})) {
        for (const label of labels) {
            const entry = `${provider}:${label}`;
            if (hidden.has(entry))
                ordered.push(entry);
        }
    }
    for (const entry of hidden) {
        if (!ordered.includes(entry))
            ordered.push(entry);
    }
    return ordered;
}

/**
 * One key for each layout card, for the edit history.  The account id is
 * included because a rename can keep the card id (the title is sanitized)
 * and change the `hidden-accounts` entry of the account.
 */
export function layoutCardKeys() {
    return layoutCards().map(card => (card.workspaceId === undefined
        ? card.id : `${card.id}\n${card.workspaceId}`));
}

export function snapshot() {
    return structuredClone({
        layout: state.layout,
        // Whether a layout has been saved: '' means the popup auto-fits the
        // cards and only the `layout-columns` setting is persisted.
        popupLayout: state.settings['popup-layout'] ?? '',
        // Not restored; it only makes the history stale when the cards change.
        cards: layoutCardKeys(),
        settings: {
            'layout-columns': state.layout.columns,
            providers: [...(state.settings.providers ?? [])],
            'provider-order': [...(state.settings['provider-order'] ?? [])],
            'override-providers': Boolean(state.settings['override-providers']),
            'use-cli-config': state.settings['use-cli-config'] !== false,
            'hidden-metrics': [...(state.settings['hidden-metrics'] ?? [])],
            'codex-workspaces': [...(state.settings['codex-workspaces'] ?? [])],
            'hidden-accounts': [...(state.settings['hidden-accounts'] ?? [])],
            'hidden-pools': [...(state.settings['hidden-pools'] ?? [])],
        },
    });
}

/**
 * The settings and layout that restore one history snapshot.  A snapshot
 * taken while no layout was saved (`popupLayout` is '') is restored as the
 * width setting alone, so the cards auto-fit again instead of freezing a
 * saved layout at their old span.  A saved layout is written back in full.
 */
export function restoreSnapshotChanges(saved, metrics, currentPopupLayout = '') {
    if (saved.popupLayout === '') {
        // A width-only change (the +/- buttons) never saved a layout, so
        // restore the width alone and keep the auto-layout empty.  When a
        // layout was saved after this snapshot, popup-layout cannot be
        // cleared, so restore the auto-fitted positions as a saved layout.
        if (!currentPopupLayout) {
            return {
                settings: {...saved.settings, 'layout-columns': saved.layout.columns},
                layout: null,
            };
        }
    }
    return {
        settings: saved.settings,
        layout: fitLayoutToColumns(saved.layout, metrics, saved.layout.columns),
    };
}

// Snap the dragged left edge to the grid and widen the popup only when the
// card crosses its right edge.  `spanAt` is the card's grid width, or a
// function from a column count to that width, because a placeholder card
// grows from one column to two once the grid has room.  The drop column and
// the resulting width then use the span the card will actually take, so the
// preview and the saved position agree and the grid stays within 1–5 columns.
export function cardDropColumns(columns, startCol, spanAt, dx, pitch) {
    const spanFor = typeof spanAt === 'function' ? spanAt : () => spanAt;
    const span = spanFor(columns);
    const col = clamp(startCol + Math.round(dx / pitch), 0, MAX_LAYOUT_COLUMNS - span);
    let nextColumns = Math.max(columns, col + span);
    // A card that widens with the grid no longer fits where the pointer
    // landed: recompute with its expanded span and widen the grid to keep
    // that column.
    const expandedSpan = spanFor(nextColumns);
    const expandedCol = clamp(col, 0, MAX_LAYOUT_COLUMNS - expandedSpan);
    return {col: expandedCol, columns: Math.max(nextColumns, expandedCol + expandedSpan)};
}

function gridDropTarget(col, clientY, canvas, grid, options, spanW) {
    const rect = canvas.getBoundingClientRect();
    const scale = Number(canvas.dataset.scale) || 1;
    const localY = (clientY - rect.top) / scale;
    const pitch = options.cellWidth + options.gaugeSpacing;
    const offsets = rowOffsets(grid.rowHeights, options.gaugeSpacing);
    let row = 0;
    if (offsets.length) {
        for (let index = 0; index < offsets.length; index++) {
            if (localY >= offsets[index])
                row = index;
        }
        if (localY > grid.height)
            row = offsets.length;
    }
    const x = col * pitch;
    const y = row < offsets.length ? offsets[row] : grid.height + options.gaugeSpacing;
    const width = spanW * options.cellWidth + Math.max(0, spanW - 1) * options.gaugeSpacing;
    const height = options.headerHeight + options.cellHeight;
    return {col, row, x, y, width, height};
}

function isInsideRect(clientX, clientY, rect, margin = 0) {
    return clientX >= rect.left - margin
        && clientX <= rect.right + margin
        && clientY >= rect.top - margin
        && clientY <= rect.bottom + margin;
}

// On desktop the tray sits beside the grid. Reserve one scaled column
// for expansion from the start of the drag, before the first column snaps.
export function removalDropTarget(clientX, clientY, trayRect, workspaceRect, columns, scaledPitch) {
    const expansionPitch = columns < MAX_LAYOUT_COLUMNS ? scaledPitch : 0;
    if (trayRect.left >= workspaceRect.right && clientX >= workspaceRect.right
        && clientX <= workspaceRect.right + expansionPitch
        && clientY >= workspaceRect.top && clientY <= workspaceRect.bottom)
        return false;
    return isInsideRect(clientX, clientY, trayRect, 8)
        || !isInsideRect(clientX, clientY, workspaceRect, 36);
}

function makeGauge(provider, gauge, content, handlers) {
    const element = h('div', {
        class: 'layout-gauge',
        dataset: {provider: provider.id, label: gauge.label},
        tabIndex: 0,
        title: 'Drag to reorder, or drag to the tray below to hide',
    });
    element.style.left = `${gauge.x - provider.card.x}px`;
    element.style.top = `${gauge.y - provider.card.y}px`;
    element.style.width = `${gauge.width}px`;
    element.style.height = `${gauge.height}px`;

    const hideBtn = h('button', {
        class: 'gauge-hide-btn',
        type: 'button',
        title: `Hide ${gauge.label}`,
        onClick: event => {
            event.stopPropagation();
            handlers.hideGauge(provider.id, gauge.label);
        },
    }, uiIcon('close'));

    element.append(hideBtn, ...content);
    element.addEventListener('pointerdown', event => {
        if (event.button !== 0 || event.target.closest('button'))
            return;
        handlers.startGaugeDrag(event, element, provider, gauge);
    });
    return element;
}

// Compact headers keep the remove button outside the title row.
function providerHeader(provider, gridProvider, card, onRemove) {
    const header = h('div', {
        class: 'layout-header',
        title: 'Drag to move this card on the grid',
    });
    const compact = previewHeaderCompact(gridProvider);
    header.classList.toggle('preview-header-compact', compact);
    const {x, y, width, height} = previewHeader(gridProvider);
    header.style.left = `${x - gridProvider.card.x}px`;
    header.style.top = `${y - gridProvider.card.y}px`;
    header.style.width = `${width}px`;
    header.style.height = `${height}px`;
    header.append(icon(provider.providerId));
    const text = h('div', {class: 'layout-header-copy'});
    text.append(h('div', {class: 'layout-provider-title', text: provider.title, title: provider.title}));
    header.append(text);
    const remove = h('button', {
        class: 'card-remove-btn',
        type: 'button',
        title: `Remove ${provider.title} from popup`,
        onClick: event => {
            event.stopPropagation();
            onRemove(provider.id);
        },
    }, uiIcon('close'));
    card.append(header);
    if (gridProvider.placeholder || compact)
        card.append(remove);
    else
        header.append(remove);
}

/**
 * Own the listener bookkeeping for one pointer drag.  `onMove` receives the
 * pointermove events of the dragging pointer.  `onEnd(cancelled)` runs exactly
 * once: with `false` on pointerup, and with `true` when the gesture is
 * interrupted (pointercancel from a touch/pen interruption or OS gesture, or
 * the window losing focus), in which case the handler must undo the in-progress
 * change and not commit it.  Adds `is-dragging` to the body for the duration.
 * Returns a function that ends the drag as cancelled.
 */
function trackDrag(event, onMove, onEnd) {
    const pointerId = event.pointerId;
    const mine = candidate => pointerId === undefined || candidate.pointerId === pointerId;
    let active = true;
    const finish = cancelled => {
        if (!active)
            return;
        active = false;
        window.removeEventListener('pointermove', moveListener);
        window.removeEventListener('pointerup', upListener);
        window.removeEventListener('pointercancel', cancelListener);
        window.removeEventListener('blur', blurListener);
        document.body.classList.remove('is-dragging');
        onEnd(cancelled);
    };
    const moveListener = moveEvent => {
        if (mine(moveEvent))
            onMove(moveEvent);
    };
    const upListener = upEvent => {
        if (mine(upEvent))
            finish(false);
    };
    const cancelListener = cancelEvent => {
        if (mine(cancelEvent))
            finish(true);
    };
    const blurListener = () => finish(true);
    document.body.classList.add('is-dragging');
    window.addEventListener('pointermove', moveListener);
    window.addEventListener('pointerup', upListener);
    window.addEventListener('pointercancel', cancelListener);
    window.addEventListener('blur', blurListener);
    return () => finish(true);
}

let zoomMode = 'fit';
// renderLayout runs on every edit: the previous canvas observer is disconnected
// before a new one is made so they do not pile up on detached columns.
let canvasObserver = null;

export function renderLayout(container) {
    // Providers or workspaces changed elsewhere (e.g. the Providers page) since
    // the last edit: the history would revert them, so it is gone and Undo
    // renders disabled.
    history.dropIfStale(snapshot());
    const data = state.data;
    const settings = state.settings;
    const allIds = data.providers.map(provider => provider.id);
    const metrics = metricMap();
    const maxColumns = normalizeLayoutColumns(settings['layout-columns']);
    let layout = fitLayoutToColumns(state.layout, metrics, maxColumns);
    const info = id => cardInfo(id, data);

    const {grid, geometry: options, samples} = previewGrid(layout, metrics, settings);
    const colours = gaugeColours();

    const commit = (nextLayout, extraSettings = {}, {render = true} = {}) => {
        const before = snapshot();

        const nextSettings = {...state.settings, ...extraSettings};
        const updatedMetrics = metricMap({...state.data, settings: nextSettings});
        const packed = fitLayoutToColumns(nextLayout, updatedMetrics, nextLayout.columns);
        const reading = layoutReadingOrder(packed).map(cardProviderId);
        const order = normalizeProviderOrder(reading, allIds);
        const mergedSettings = {
            ...extraSettings,
            'provider-order': order,
        };
        if ('providers' in extraSettings || nextSettings['override-providers']) {
            const activeSet = new Set(packed.providers.map(provider => cardProviderId(provider.id)));
            mergedSettings['override-providers'] = true;
            mergedSettings.providers = order.filter(id => activeSet.has(id));
        }
        saveChange({settings: mergedSettings, layout: packed});
        // saveChange applies the layout synchronously, so later handlers in
        // this render (and a deferred title render) see the new state.
        layout = state.layout ?? packed;
        history.record(before, snapshot());
        if (render)
            renderLayout(container);
    };

    const restoreSnapshot = saved => {
        const restoredMetrics = metricMap({
            ...state.data,
            settings: {...state.settings, ...saved.settings},
        });
        saveChange(restoreSnapshotChanges(saved, restoredMetrics, state.settings['popup-layout'] ?? ''));
        history.settle(snapshot());
        renderLayout(container);
    };

    const stepHistory = direction => {
        const result = history[direction](snapshot());
        if (result.status === 'ok') {
            restoreSnapshot(result.snapshot);
        } else if (result.status === 'stale') {
            showToast('Settings changed elsewhere since your last edit; undo history was cleared.', true);
            renderLayout(container);
        }
    };
    const undo = () => stepHistory('undo');
    const redoAction = () => stepHistory('redo');

    const resetLayout = () => {
        const ids = enabledCardIds();
        // Reset restores the default arrangement, not the text the user wrote:
        // custom labels are carried over to the same card ids.
        const titles = new Map(layout.providers
            .filter(provider => provider.title)
            .map(provider => [provider.id, provider.title]));
        let next = defaultLayout(ids, metrics, {
            columns: maxColumns,
            gaugeColumns: maxColumns,
        });
        if (titles.size) {
            next = {
                ...next,
                providers: next.providers.map(provider => titles.has(provider.id)
                    ? {...provider, title: titles.get(provider.id)}
                    : provider),
            };
        }
        commit(next);
    };

    const setCardColumns = (providerId, columns) => {
        // A placeholder card has no gauges to span; its width is decided by
        // the placeholder until gauge data arrives.
        if (grid.providers.find(provider => provider.id === providerId)?.placeholder)
            return;
        const normalized = clamp(Number.isInteger(columns) ? columns : 1, 1, grid.columns);
        const next = setProviderGaugeColumns(layout, providerId, normalized, layout.columns);
        commit(next);
    };

    const removeCard = providerId => {
        const nextIds = layout.providers.map(item => item.id).filter(id => id !== providerId);
        const next = removeProvider(layout, providerId);
        const settings = cardSelectionSettings(nextIds);
        // Removing one pool card hides that pool (the provider stays split,
        // or turns off when its last card goes).  Without this the pool would
        // come back on the next render: enabledCardIds lists every visible
        // pool of an enabled split provider.
        const poolCard = poolCardOf(providerId);
        if (poolCard) {
            settings['hidden-pools'] = hiddenPoolsWith(
                poolCard.key, poolCard.pool, state.settings['hidden-pools'] ?? [], true,
                poolCard.workspaceId);
        }
        commit(next, settings);
    };

    // The pool a layout card id belongs to (`gemini:C_C`), or null.
    const poolCardOf = cardId => {
        const key = cardProviderId(cardId);
        const card = poolCards(key, data).find(item => item.id === cardId);
        return card ? {key, pool: card.pool, workspaceId: card.workspaceId ?? ''} : null;
    };

    // Show a hidden pool again: drop its hidden entry, and when the provider
    // is split put its card(s) back on the grid so it is visible at once.
    const showPool = (key, pool, workspace = '') => {
        const hidden = hiddenPoolsWith(
            key, pool, state.settings['hidden-pools'] ?? [], false, workspace);
        // Showing a pool restores its card even when the provider was turned
        // off by removing its last pool card.
        const {layout: next} = showPoolCards(layout, key, pool, data, workspace);
        commit(next, {
            ...cardSelectionSettings([...next.providers.map(provider => provider.id)]),
            'hidden-pools': hidden,
        });
    };

    const addCardAt = (providerId, col = null, row = null) => {
        const nextIds = [...layout.providers.map(item => item.id), providerId];
        // Seed from the entry saved while the provider was removed, so its
        // gauge order, gauge columns and (as a hint) position come back.
        const seeded = addProviderEntry(
            layout, providerId, state.settings['popup-layout'], metrics, allIds,
            legacyCardIds());
        const next = col !== null && row !== null
            ? placeProvider(seeded, providerId, col, row, metrics, {
                columns: layout.columns,
                gaugeColumns: layout.columns,
            })
            : packLayout(seeded, metrics, {columns: layout.columns});
        const settings = cardSelectionSettings(nextIds);
        // Re-adding the merged card of a provider whose pool cards were
        // hidden shows every pool again: the stale hidden entries would
        // otherwise filter its gauges out of the top-bar icon while the popup
        // displays them.  Adding one pool card keeps the other entries.
        if (!poolCardOf(providerId)) {
            settings['hidden-pools'] = hiddenPoolsClearedFor(
                cardProviderId(providerId), state.settings['hidden-pools'] ?? []);
        }
        commit(next, settings);
    };

    // Split one provider into per-pool cards, or merge its pool cards back
    // into the single card.  Both keep the provider enabled: the pool cards
    // and the merged card belong to the same provider.
    const keptCardIds = providerId => layout.providers
        .map(provider => provider.id)
        .filter(id => cardProviderId(id) !== providerId);
    const splitIntoPools = providerId => {
        const {layout: next, cardIds} = splitProviderIntoPools(layout, providerId, data);
        if (!cardIds.length)
            return;
        // Splitting shows every pool again: it clears the hidden entries of
        // the provider, so a pool hidden before the merge comes back too.
        commit(next, {
            ...cardSelectionSettings([...keptCardIds(providerId), ...cardIds]),
            'hidden-pools': hiddenPoolsClearedFor(
                providerId, state.settings['hidden-pools'] ?? []),
        });
    };
    const mergePools = providerId => {
        const {layout: next} = mergeProviderPools(layout, providerId, data);
        commit(next, {
            ...cardSelectionSettings([...keptCardIds(providerId), providerId]),
            'hidden-pools': hiddenPoolsClearedFor(
                providerId, state.settings['hidden-pools'] ?? []),
        });
    };

    // Hidden gauges are a per-provider setting (`codex:5h`), shared by every
    // card of the provider; `providerId` here is a card id.
    const hideGauge = (providerId, label) => {
        const current = new Set(state.settings['hidden-metrics'] ?? []);
        current.add(`${cardProviderId(providerId)}:${label}`);
        const nextHidden = orderedHiddenMetrics(current, state.data.metricOptions);
        commit(layout, {'hidden-metrics': nextHidden});
    };

    const showGaugeAt = (providerId, label, index = Number.POSITIVE_INFINITY) => {
        const current = new Set(state.settings['hidden-metrics'] ?? []);
        current.delete(`${cardProviderId(providerId)}:${label}`);
        const nextHidden = orderedHiddenMetrics(current, state.data.metricOptions);
        const next = insertGauge(layout, providerId, label, index);
        commit(next, {'hidden-metrics': nextHidden});
    };

    const showAllGauges = () => {
        if (!(state.settings['hidden-metrics'] ?? []).length)
            return;
        commit(layout, {'hidden-metrics': []});
    };

    // --- Canvas and interactive drag handlers ---

    const workspace = h('div', {class: 'layout-workspace'});
    const stage = h('div', {class: 'layout-stage'});
    const canvas = h('div', {class: 'layout-canvas'});
    const pitch = options.cellWidth + options.gaugeSpacing;
    canvas.style.width = `${Math.max(1, grid.width)}px`;
    canvas.style.height = `${Math.max(1, grid.height)}px`;
    canvas.style.setProperty('--cell-w', `${ pitch }px`);
    canvas.style.setProperty('--cell-h', `${ options.cellHeight + options.gaugeSpacing }px`);

    const dropPreview = h('div', {class: 'layout-drop-preview', hidden: true});
    canvas.append(dropPreview);

    const widthLabel = h('span', {class: 'popup-width-value', 'aria-live': 'polite'});
    const showWidth = columns => {
        widthLabel.textContent = `Popup: ${columns} column${columns === 1 ? '' : 's'}`;
    };
    showWidth(layout.columns);
    const resizePopup = columns => {
        if (columns === layout.columns)
            return;
        const before = snapshot();
        // The store reports save failures and rolls back the preview.
        saveLayoutColumns(columns).catch(() => {});
        history.record(before, snapshot());
        renderLayout(container);
    };
    const grip = h('div', {
        class: 'popup-width-grip', title: 'Drag to resize the popup',
    });
    grip.addEventListener('pointerdown', event => {
        if (event.button !== 0)
            return;
        event.preventDefault();
        beginDragWithPendingTitles();
        const scale = Number(canvas.dataset.scale) || 1;
        let columns = layout.columns;
        // Draw outside the scroll container so the preview stays visible.
        const rect = grip.getBoundingClientRect();
        const guide = grip.cloneNode(false);
        guide.classList.add('active');
        guide.style.top = `${rect.top}px`;
        guide.style.height = `${rect.height}px`;
        guide.style.left = `${rect.left}px`;
        document.body.append(guide);
        grip.hidden = true;
        trackDrag(event, move => {
            const delta = Math.round((move.clientX - event.clientX) / (pitch * scale));
            columns = clamp(layout.columns + delta, 1, MAX_LAYOUT_COLUMNS);
            const left = rect.left + (columns - layout.columns) * pitch * scale;
            const minLeft = Math.max(0, workspace.getBoundingClientRect().left);
            guide.style.left = `${clamp(left, minLeft, window.innerWidth - rect.width)}px`;
            showWidth(columns);
        }, cancelled => {
            guide.remove();
            grip.hidden = false;
            showWidth(layout.columns);
            if (!cancelled)
                resizePopup(columns);
        });
    });
    stage.append(canvas, grip);
    workspace.append(stage);

    const narrowScreen = window.matchMedia('(max-width: 820px)').matches;
    const tray = h('div', {class: 'layout-tray'});
    const removeBanner = h('div', {
        class: 'tray-drop-banner',
        text: 'Release here to remove from the popup',
    });

    const showDropPreview = target => {
        dropPreview.hidden = false;
        dropPreview.style.left = `${target.x}px`;
        dropPreview.style.top = `${target.y}px`;
        dropPreview.style.width = `${target.width}px`;
        dropPreview.style.height = `${target.height}px`;
    };
    const hideDropPreview = () => {
        dropPreview.hidden = true;
    };

    // 1. Dragging a card to move it on the grid or drop it into the tray to remove.
    const startCardDrag = (event, card, gridProvider) => {
        if (event.button !== 0 || event.target.closest('button, .layout-resize-handle, .layout-gauge'))
            return;
        event.preventDefault();
        beginDragWithPendingTitles();
        const scale = Number(canvas.dataset.scale) || 1;
        const startX = event.clientX;
        const startY = event.clientY;
        const spanAt = columns => providerGridSpan(
            gridProvider, metrics.get(gridProvider.id) ?? null, columns).w;
        let moved = false;
        let target = null;
        let overTray = false;

        const onMove = moveEvent => {
            const dx = (moveEvent.clientX - startX) / scale;
            const dy = (moveEvent.clientY - startY) / scale;
            if (Math.abs(dx) > 3 || Math.abs(dy) > 3)
                moved = true;
            if (!moved)
                return;
            card.style.transform = `translate(${dx}px, ${dy}px)`;
            card.classList.add('dragging');
            const trayRect = tray.getBoundingClientRect();
            const workspaceRect = workspace.getBoundingClientRect();
            const drop = cardDropColumns(layout.columns, gridProvider.col, spanAt, dx, pitch);
            overTray = removalDropTarget(moveEvent.clientX, moveEvent.clientY, trayRect, workspaceRect,
                layout.columns, pitch * scale);
            tray.classList.toggle('drop-remove', overTray);
            card.classList.toggle('will-remove', overTray);
            if (overTray) {
                showWidth(layout.columns);
                hideDropPreview();
                target = null;
            } else {
                target = {
                    ...gridDropTarget(drop.col, moveEvent.clientY, canvas, grid, options, spanAt(drop.columns)),
                    columns: drop.columns,
                };
                showWidth(target.columns);
                showDropPreview({...target, height: gridProvider.card.height});
            }
        };

        const onEnd = cancelled => {
            card.classList.remove('dragging', 'will-remove');
            card.style.transform = '';
            showWidth(layout.columns);
            tray.classList.remove('drop-remove');
            hideDropPreview();
            if (cancelled || !moved)
                return;
            if (overTray) {
                removeCard(gridProvider.id);
                return;
            }
            if (target) {
                const next = placeProvider({...layout, columns: target.columns},
                    gridProvider.id, target.col, target.row, metrics);
                commit(next);
            }
        };
        trackDrag(event, onMove, onEnd);
    };

    // 2. Dragging a card's right edge to change how many gauge columns it spans.
    const startCardResize = (event, card, gridProvider, badge) => {
        if (event.button !== 0 || gridProvider.placeholder)
            return;
        event.preventDefault();
        event.stopPropagation();
        beginDragWithPendingTitles();
        const scale = Number(canvas.dataset.scale) || 1;
        const cardRect = card.getBoundingClientRect();
        const maxCols = Math.max(1, Math.min(layout.columns, Math.max(1, gridProvider.order.length)));
        let targetCols = gridProvider.gaugeColumns;
        card.classList.add('resizing');

        const onMove = moveEvent => {
            const widthPx = (moveEvent.clientX - cardRect.left) / scale;
            targetCols = clamp(Math.round((widthPx + options.gaugeSpacing) / pitch), 1, maxCols);
            const previewWidth = targetCols * options.cellWidth
                + (targetCols - 1) * options.gaugeSpacing - options.cardGap;
            card.style.width = `${Math.max(48, previewWidth)}px`;
            badge.textContent = `${targetCols} col${targetCols === 1 ? '' : 's'}`;
        };

        const onEnd = cancelled => {
            card.classList.remove('resizing');
            // Re-rendering also drops the preview width and badge text.
            if (!cancelled && targetCols !== gridProvider.gaugeColumns)
                setCardColumns(gridProvider.id, targetCols);
            else
                renderLayout(container);
        };
        trackDrag(event, onMove, onEnd);
    };

    // 4. Dragging a gauge inside its card to reorder/reshape, or out to hide.
    const startGaugeDrag = (event, element, gridProvider, gauge) => {
        event.preventDefault();
        event.stopPropagation();
        beginDragWithPendingTitles();
        const scale = Number(canvas.dataset.scale) || 1;
        const rect = canvas.getBoundingClientRect();
        const cardElement = element.closest('.layout-card');
        const startX = event.clientX;
        const startY = event.clientY;
        const maxCols = Math.max(1, Math.min(layout.columns, gridProvider.order.length));
        let moved = false;
        let willHide = false;
        let reshapeCols = null;
        let targetIndex = -1;

        const siblings = [...cardElement.querySelectorAll('.layout-gauge')];

        const onMove = moveEvent => {
            const dx = (moveEvent.clientX - startX) / scale;
            const dy = (moveEvent.clientY - startY) / scale;
            if (Math.abs(dx) > 3 || Math.abs(dy) > 3)
                moved = true;
            if (!moved)
                return;
            element.style.transform = `translate(${dx}px, ${dy}px)`;
            element.classList.add('dragging');

            const cardRect = cardElement.getBoundingClientRect();
            const trayRect = tray.getBoundingClientRect();
            const overTray = isInsideRect(moveEvent.clientX, moveEvent.clientY, trayRect, 6);

            // Dragging just below a multi-column card wraps a column onto a new
            // row; dragging just to the right of a wrapped card widens it.
            reshapeCols = null;
            if (!overTray) {
                const nearX = moveEvent.clientX >= cardRect.left - 16
                    && moveEvent.clientX <= cardRect.right + 16;
                const nearY = moveEvent.clientY >= cardRect.top
                    && moveEvent.clientY <= cardRect.bottom + 16;
                if (nearX && moveEvent.clientY > cardRect.bottom - 4
                    && moveEvent.clientY <= cardRect.bottom + options.cellHeight * scale * 0.85
                    && gridProvider.gaugeColumns > 1) {
                    reshapeCols = gridProvider.gaugeColumns - 1;
                } else if (nearY && moveEvent.clientX > cardRect.right - 4
                    && moveEvent.clientX <= cardRect.right + pitch * scale * 0.85
                    && gridProvider.gaugeColumns < maxCols) {
                    reshapeCols = gridProvider.gaugeColumns + 1;
                }
            }

            willHide = overTray || (reshapeCols === null
                && !isInsideRect(moveEvent.clientX, moveEvent.clientY, cardRect, 28));
            element.classList.toggle('will-remove', willHide);
            tray.classList.toggle('drop-remove', willHide);
            cardElement.classList.toggle('drop-target', reshapeCols !== null);

            siblings.forEach(node => node.classList.remove('drop-target'));
            if (willHide) {
                targetIndex = -1;
                return;
            }
            const localX = (moveEvent.clientX - rect.left) / scale;
            const localY = (moveEvent.clientY - rect.top) / scale;
            let best = Number.POSITIVE_INFINITY;
            gridProvider.gauges.forEach((candidate, index) => {
                const cx = candidate.x + candidate.width / 2;
                const cy = candidate.y + candidate.height / 2;
                const distance = (localX - cx) ** 2 + (localY - cy) ** 2;
                if (distance < best) {
                    best = distance;
                    targetIndex = index;
                }
            });
            if (reshapeCols === null && siblings[targetIndex] && siblings[targetIndex] !== element)
                siblings[targetIndex].classList.add('drop-target');
        };

        const onEnd = cancelled => {
            element.classList.remove('dragging', 'will-remove');
            cardElement.classList.remove('drop-target');
            element.style.transform = '';
            tray.classList.remove('drop-remove');
            siblings.forEach(node => node.classList.remove('drop-target'));
            if (cancelled || !moved)
                return;
            if (willHide) {
                hideGauge(gridProvider.id, gauge.label);
                return;
            }
            const sourceIndex = (gridProvider.order ?? []).indexOf(gauge.label);
            let next = layout;
            if (reshapeCols !== null) {
                const endIndex = reshapeCols < gridProvider.gaugeColumns
                    ? gridProvider.order.length - 1
                    : targetIndex;
                if (sourceIndex >= 0 && endIndex >= 0 && sourceIndex !== endIndex)
                    next = moveGauge(next, gridProvider.id, sourceIndex, endIndex);
                next = setProviderGaugeColumns(next, gridProvider.id, reshapeCols, layout.columns);
                commit(next);
                return;
            }
            if (sourceIndex >= 0 && targetIndex >= 0 && sourceIndex !== targetIndex)
                commit(moveGauge(layout, gridProvider.id, sourceIndex, targetIndex));
        };
        trackDrag(event, onMove, onEnd);
    };

    // 5. Dragging an unplaced provider chip from the tray onto the grid.
    const startTrayProviderDrag = (event, chip, provider) => {
        if (event.button !== 0)
            return;
        event.preventDefault();
        beginDragWithPendingTitles();
        const startX = event.clientX;
        const startY = event.clientY;
        const span = providerGridSpan(
            {id: provider.id, gaugeColumns: layout.columns},
            metrics.get(provider.id) ?? null,
            layout.columns,
        );
        let moved = false;
        let ghost = null;
        let target = null;

        const onMove = moveEvent => {
            if (Math.hypot(moveEvent.clientX - startX, moveEvent.clientY - startY) > 5)
                moved = true;
            if (!moved)
                return;
            if (!ghost) {
                ghost = chip.cloneNode(true);
                ghost.classList.add('drag-ghost');
                document.body.append(ghost);
                chip.classList.add('dragging');
            }
            ghost.style.left = `${moveEvent.clientX + 10}px`;
            ghost.style.top = `${moveEvent.clientY + 10}px`;

            const wsRect = workspace.getBoundingClientRect();
            if (isInsideRect(moveEvent.clientX, moveEvent.clientY, wsRect, 12)) {
                const scale = Number(canvas.dataset.scale) || 1;
                const dx = (moveEvent.clientX - canvas.getBoundingClientRect().left) / scale;
                const col = clamp(Math.floor(dx / pitch), 0, layout.columns - span.w);
                target = gridDropTarget(col, moveEvent.clientY, canvas, grid, options, span.w);
                showDropPreview(target);
            } else {
                target = null;
                hideDropPreview();
            }
        };

        const onEnd = cancelled => {
            chip.classList.remove('dragging');
            ghost?.remove();
            hideDropPreview();
            if (cancelled)
                return;
            if (!moved) {
                addCardAt(provider.id);
                return;
            }
            if (target)
                addCardAt(provider.id, target.col, target.row);
        };
        trackDrag(event, onMove, onEnd);
    };

    // 6. Dragging a hidden gauge chip from the tray into its provider card.
    const startTrayGaugeDrag = (event, chip, providerId, label) => {
        if (event.button !== 0)
            return;
        event.preventDefault();
        beginDragWithPendingTitles();
        const startX = event.clientX;
        const startY = event.clientY;
        const cardElement = canvas.querySelector(`.layout-card[data-provider="${providerId}"]`);
        const gridProvider = grid.providers.find(item => item.id === providerId);
        let moved = false;
        let ghost = null;
        let targetIndex = null;

        const onMove = moveEvent => {
            if (Math.hypot(moveEvent.clientX - startX, moveEvent.clientY - startY) > 5)
                moved = true;
            if (!moved)
                return;
            if (!ghost) {
                ghost = chip.cloneNode(true);
                ghost.classList.add('drag-ghost');
                document.body.append(ghost);
                chip.classList.add('dragging');
            }
            ghost.style.left = `${moveEvent.clientX + 10}px`;
            ghost.style.top = `${moveEvent.clientY + 10}px`;

            if (!cardElement || !gridProvider)
                return;
            const cardRect = cardElement.getBoundingClientRect();
            const overCard = isInsideRect(moveEvent.clientX, moveEvent.clientY, cardRect, 20);
            cardElement.classList.toggle('drop-target', overCard);
            if (!overCard) {
                targetIndex = null;
                return;
            }
            const scale = Number(canvas.dataset.scale) || 1;
            const canvasRect = canvas.getBoundingClientRect();
            const localX = (moveEvent.clientX - canvasRect.left) / scale;
            const localY = (moveEvent.clientY - canvasRect.top) / scale;
            targetIndex = gridProvider.gauges.length;
            let best = Number.POSITIVE_INFINITY;
            gridProvider.gauges.forEach((candidate, index) => {
                const cx = candidate.x + candidate.width / 2;
                const cy = candidate.y + candidate.height / 2;
                const distance = (localX - cx) ** 2 + (localY - cy) ** 2;
                if (distance < best) {
                    best = distance;
                    targetIndex = index;
                }
            });
        };

        const onEnd = cancelled => {
            chip.classList.remove('dragging');
            cardElement?.classList.remove('drop-target');
            ghost?.remove();
            if (cancelled)
                return;
            if (!moved) {
                showGaugeAt(providerId, label);
                return;
            }
            if (targetIndex !== null)
                showGaugeAt(providerId, label, targetIndex);
        };
        trackDrag(event, onMove, onEnd);
    };

    // --- Populate cards on the canvas ---

    for (const gridProvider of grid.providers) {
        const infoCard = info(gridProvider.id);
        const provider = {...infoCard, title: cardDisplayTitle(gridProvider, infoCard)};
        const card = h('div', {
            class: 'layout-card',
            dataset: {provider: provider.id},
        });
        card.style.left = `${gridProvider.card.x}px`;
        card.style.top = `${gridProvider.card.y}px`;
        card.style.width = `${gridProvider.card.width}px`;
        card.style.height = `${gridProvider.card.height}px`;
        card.addEventListener('pointerdown', event => startCardDrag(event, card, gridProvider));
        canvas.append(card);

        providerHeader(provider, gridProvider, card, removeCard);
        if (gridProvider.placeholder)
            card.append(unavailableGauge(gridProvider.placeholder, options, settings, gridProvider.card));

        for (const gauge of gridProvider.gauges) {
            const metric = samples.get(gridProvider.id).get(gauge.label);
            const content = sampleGaugeContent(metric, options, settings, colours);
            card.append(makeGauge(gridProvider, gauge, content, {
                startGaugeDrag,
                hideGauge,
            }));
        }

        const controls = cardWidthControls(gridProvider, layout.columns);
        if (controls.showResizeHandle) {
            const badge = h('span', {
                class: 'resize-badge',
                text: `${controls.width} col${controls.width === 1 ? '' : 's'}`,
            });
            const handle = h('div', {
                class: 'layout-resize-handle',
                title: 'Drag left or right to change how many columns this card spans',
            }, h('span', {class: 'resize-grip'}), badge);
            handle.addEventListener('pointerdown', event =>
                startCardResize(event, card, gridProvider, badge));
            card.append(handle);
        }
    }

    if (!grid.providers.length) {
        canvas.append(h('div', {
            class: 'layout-empty',
            text: 'Drag a provider from below onto the grid, or click one to add it.',
        }));
    }

    // --- Populate the tray (off-canvas providers + hidden gauges) ---

    const activeIds = new Set(grid.providers.map(provider => provider.id));
    const availableProviders = layoutCards(data).filter(card => !activeIds.has(card.id));
    const hiddenSet = new Set(settings['hidden-metrics'] ?? []);
    const hiddenGaugeItems = [];
    // A hidden gauge is hidden for every card of its provider, so it gets one
    // chip, which restores it into the provider's first card.
    const hiddenSeen = new Set();
    for (const gridProvider of grid.providers) {
        const provider = info(gridProvider.id);
        if (hiddenSeen.has(provider.providerId))
            continue;
        hiddenSeen.add(provider.providerId);
        const labels = data.metricOptions[provider.providerId] ?? [];
        for (const label of labels) {
            if (hiddenSet.has(`${provider.providerId}:${label}`))
                hiddenGaugeItems.push({provider: {
                    ...provider,
                    title: data.providers.find(item => item.id === provider.providerId)?.title
                        ?? provider.providerId,
                }, label});
        }
    }

    const providerChips = availableProviders.map(provider => {
        const chip = h('button', {
            class: 'tray-chip provider-chip',
            type: 'button',
            title: `Drag ${provider.title} onto the grid, or click to add`,
        }, icon(provider.providerId), h('span', {text: provider.title}), uiIcon('plus', 'chip-plus'));
        chip.addEventListener('pointerdown', event => startTrayProviderDrag(event, chip, provider));
        return chip;
    });

    const poolCapable = data.providers.filter(provider =>
        providerPoolNames(provider.id, data).length);
    const splitNow = poolSplitProviders(data);
    const poolChips = poolCapable.map(provider => {
        const isSplit = splitNow.has(provider.id);
        const chip = h('button', {
            class: 'tray-chip provider-chip',
            type: 'button',
            title: isSplit
                ? `Merge the pool cards of ${providerTitle(provider.id)} back into one card`
                : `Show each quota pool of ${providerTitle(provider.id)} as its own card`,
        }, icon(provider.id),
            h('span', {text: isSplit
                ? `Merge ${providerTitle(provider.id)} pools`
                : `Split ${providerTitle(provider.id)} into pools`}),
            uiIcon(isSplit ? 'minus' : 'plus', 'chip-plus'));
        chip.addEventListener('click', () =>
            (isSplit ? mergePools : splitIntoPools)(provider.id));
        return chip;
    });
    // Pools the user removed from the grid (`hidden-pools`) come back through
    // one chip each; the other pool cards are untouched.
    // Restore chips follow the popup's account rules: an entry scoped to a
    // hidden account is not offered, because restoring it would delete the
    // hidden-pools entry while the card stays invisible (the account would
    // have to be re-shown first, on the Providers page).
    const hiddenPoolChips = restorableHiddenPools(data).map(({key, pool, workspace}) => {
        const account = workspace
            ? accountOptions(key, data).find(option => option.id === workspace)?.label ?? workspace
            : '';
        const label = account
            ? `${providerTitle(key)} \u00b7 ${account} \u00b7 ${pool}`
            : `${providerTitle(key)} \u00b7 ${pool}`;
        const chip = h('button', {
            class: 'tray-chip provider-chip',
            type: 'button',
            title: `Show the ${label} card again`,
        }, icon(key), h('span', {text: `Show ${label}`}), uiIcon('plus', 'chip-plus'));
        chip.addEventListener('click', () => showPool(key, pool, workspace ?? ''));
        return chip;
    });

    const gaugeChips = hiddenGaugeItems.map(({provider, label}) => {
        const chip = h('button', {
            class: 'tray-chip gauge-chip',
            type: 'button',
            title: `Drag onto ${provider.title} or click to show ${label} again`,
        }, icon(provider.providerId), h('span', {text: `${provider.title} · ${label}`}), uiIcon('plus', 'chip-plus'));
        chip.addEventListener('pointerdown', event => startTrayGaugeDrag(event, chip, provider.id, label));
        return chip;
    });

    // Unscaled card controls: the canvas is a faithful replica, so width and
    // removal live here where 40px targets are not shrunk by the transform.
    if (narrowScreen) {
        const cardRows = grid.providers.map(gridProvider => {
            const infoCard = info(gridProvider.id);
            const provider = {...infoCard, title: cardDisplayTitle(gridProvider, infoCard)};
            const controls = cardWidthControls(gridProvider, layout.columns);
            const fixedTitle = 'Width is fixed until gauge data is available';
            return h('div', {class: 'card-row', dataset: {provider: gridProvider.id}},
                icon(provider.providerId),
                h('span', {class: 'card-row-name', text: provider.title}),
                button('', {
                    className: 'button ghost icon-only', iconName: 'minus',
                    title: controls.placeholder ? fixedTitle
                        : controls.width <= 1 ? 'Already one column wide' : 'Narrower',
                    disabled: controls.placeholder || controls.width <= 1,
                    onClick: () => setCardColumns(gridProvider.id, controls.width - 1),
                }),
                h('span', {
                    class: 'card-row-width',
                    title: `Spans ${controls.width} column${controls.width === 1 ? '' : 's'}`,
                    text: `${controls.width}`,
                }),
                button('', {
                    className: 'button ghost icon-only', iconName: 'plus',
                    title: controls.placeholder ? fixedTitle
                        : controls.width >= controls.maxWidth ? `Maximum width is ${controls.maxWidth}` : 'Wider',
                    disabled: controls.placeholder || controls.width >= controls.maxWidth,
                    onClick: () => setCardColumns(gridProvider.id, controls.width + 1),
                }),
                button('', {className: 'button ghost icon-only card-row-remove', iconName: 'close', title: `Remove ${provider.title} from the popup`, onClick: () => removeCard(gridProvider.id)}));
        });
        tray.append(h('div', {class: 'tray-section'},
            h('div', {class: 'tray-head'},
                h('span', {class: 'tray-title', text: 'Cards on the grid'}),
                statusPill('Width in columns', 'muted')),
            h('div', {class: 'card-rows'}, cardRows)));
    }

    const setCardTitle = (providerId, value) => {
        const edit = cardTitleEdit(layout, providerId, value);
        if (edit.changed) {
            // Re-rendering here would remove the card controls during the
            // blur that an Export or Import click causes, so the click would
            // never arrive.  Update the previews this edit affects instead;
            // the next ordinary edit renders the whole panel.
            commit(edit.layout, {}, {render: false});
            refreshCardTitlePreviews();
        }
        return edit.title;
    };

    // A title typed but not yet committed (the Export button is clicked while
    // the field still has focus) still belongs in the exported file.
    const flushCardTitles = () => {
        for (const row of titleRows) {
            const input = row.querySelector('.card-title-input');
            if (input)
                input.value = setCardTitle(row.dataset.provider, input.value);
        }
    };

    // See beginDragWithPendingTitles above: the drag handlers swallow focus,
    // so every pointerdown that rebuilds the panel flushes labels first.
    const beginDragWithPendingTitles = () =>
        beginDragWithPendingTitlesIn(document, flushCardTitles);

    // Custom labels are edited here rather than on the scaled canvas: a text
    // field there would shrink with the preview and fight the drag handlers.
    const titleRows = grid.providers.map(gridProvider => {
        const infoCard = info(gridProvider.id);
        const derived = infoCard.title;
        const custom = gridProvider.title ?? '';
        const input = h('input', {
            class: 'card-title-input',
            type: 'text',
            value: custom,
            placeholder: derived,
            'aria-label': `Custom label for ${derived}`,
            title: `Leave empty to show ${derived}. Up to ${MAX_CARD_TITLE_LENGTH} characters.`,
        });
        input.addEventListener('change', () => {
            // Show the normalised text even when it differs only in spacing.
            input.value = setCardTitle(gridProvider.id, input.value);
        });
        input.addEventListener('keydown', event => {
            const action = cardTitleKeyAction(event);
            if (action === 'commit') {
                event.preventDefault();
                input.blur();
            } else if (action === 'cancel') {
                // The committed title may have changed since this field was
                // rendered (Enter commits without a re-render).
                input.value = committedCardTitle(layout, gridProvider.id);
                input.blur();
            }
        });
        return h('label', {class: 'card-title-row', dataset: {provider: gridProvider.id}},
            icon(infoCard.providerId),
            h('span', {class: 'card-title-derived', text: derived, title: derived}),
            input);
    });
    const customTitleCount = grid.providers.filter(provider => provider.title).length;
    const customTitlePill = statusPill(
        customTitleCount ? `${customTitleCount} custom` : 'Derived labels', 'muted');

    // A committed title changes only the header text and the controls that
    // report edit state, so a full re-render is unnecessary until the next
    // edit.
    function refreshCardTitlePreviews() {
        const titles = new Map(layout.providers.map(provider => [provider.id, provider.title]));
        for (const card of canvas.querySelectorAll('.layout-card')) {
            const node = card.querySelector('.layout-provider-title');
            if (!node || !card.dataset.provider)
                continue;
            const title = titles.get(card.dataset.provider) || info(card.dataset.provider).title;
            node.textContent = title;
            node.title = title;
        }
        for (const row of tray.querySelectorAll('.card-row')) {
            const node = row.querySelector('.card-row-name');
            if (!node || !row.dataset.provider)
                continue;
            node.textContent = titles.get(row.dataset.provider) || info(row.dataset.provider).title;
        }
        const count = layout.providers.filter(provider => provider.title).length;
        customTitlePill.textContent = count ? `${count} custom` : 'Derived labels';
        undoButton.disabled = !history.canUndo;
        redoButton.disabled = !history.canRedo;
    }

    tray.append(
        removeBanner,
        h('div', {class: 'tray-section'},
            h('div', {class: 'tray-head'},
                h('span', {class: 'tray-title', text: 'Card labels'}),
                customTitlePill),
            h('p', {class: 'tray-sub',
                text: titleRows.length
                    ? 'Leave a field empty to use the card\'s own label.'
                    : 'Add a card to the grid to give it a label.'}),
            titleRows.length
                ? h('div', {class: 'card-title-rows'}, titleRows)
                : null),
        h('div', {class: 'tray-section'},
            h('div', {class: 'tray-head'},
                h('span', {class: 'tray-title', text: 'Available providers'}),
                providerChips.length
                    ? statusPill(`${providerChips.length} off the grid`, 'muted')
                    : statusPill('All on the grid', 'muted')),
            h('p', {class: 'tray-sub',
                text: providerChips.length
                    ? 'Drag onto the grid, or click to add.'
                    : 'Every provider is on the grid.'}),
            providerChips.length
                ? h('div', {class: 'tray-chips'}, providerChips)
                : null),
        h('div', {class: 'tray-section'},
            h('div', {class: 'tray-head'},
                h('span', {class: 'tray-title', text: 'Quota pools'}),
                poolChips.length
                    ? statusPill(`${poolChips.length} provider${poolChips.length === 1 ? '' : 's'} with pools`, 'muted')
                    : statusPill('None detected', 'muted')),
            h('p', {class: 'tray-sub',
                text: poolChips.length
                    ? 'Split a provider so every quota pool renders as its own card; remove one card to hide that pool, or merge to go back to one card.'
                    : 'No provider has reported more than one quota pool yet.'}),
            poolChips.length ? h('div', {class: 'tray-chips'}, poolChips) : null,
            hiddenPoolChips.length
                ? h('div', {class: 'tray-head'},
                    h('span', {class: 'tray-title', text: 'Hidden pool cards'}),
                    statusPill(`${hiddenPoolChips.length} hidden`, 'muted'))
                : null,
            hiddenPoolChips.length
                ? h('div', {class: 'tray-chips'}, hiddenPoolChips)
                : null),
        h('div', {class: 'tray-section'},
            h('div', {class: 'tray-head'},
                h('span', {class: 'tray-title', text: 'Hidden gauges'}),
                gaugeChips.length
                    ? button('Show all', {
                        className: 'button ghost',
                        onClick: showAllGauges,
                    })
                    : statusPill('All shown', 'muted')),
            h('p', {class: 'tray-sub',
                text: gaugeChips.length
                    ? 'Drag back onto its card, or click to restore.'
                    : 'Drag a gauge here to hide it.'}),
            gaugeChips.length
                ? h('div', {class: 'tray-chips'}, gaugeChips)
                : null),
    );

    // --- Toolbar ---

    const undoButton = button('', {
        className: 'button ghost icon-only', iconName: 'undo', title: 'Undo',
        onClick: undo, disabled: !history.canUndo,
    });
    const redoButton = button('', {
        className: 'button ghost icon-only', iconName: 'redo', title: 'Redo',
        onClick: redoAction, disabled: !history.canRedo,
    });
    const toolbar = h('div', {class: 'layout-toolbar'},
        h('div', {class: 'toolbar-group'},
            button('', {className: 'button ghost icon-only', iconName: 'minus',
                title: 'Narrow popup by one column', disabled: layout.columns <= 1,
                onClick: () => resizePopup(layout.columns - 1)}),
            widthLabel,
            button('', {className: 'button ghost icon-only', iconName: 'plus',
                title: 'Widen popup by one column', disabled: layout.columns >= MAX_LAYOUT_COLUMNS,
                onClick: () => resizePopup(layout.columns + 1)})),
        h('div', {class: 'toolbar-group'},
            segmentedControl([
                {value: 'fit', label: 'Fit', title: 'Scale the popup to the available width'},
                {value: 'full', label: '1:1', title: 'Actual size — the canvas scrolls if it is wider than the panel'},
            ], zoomMode, value => {
                zoomMode = value;
                renderLayout(container);
            })),
        h('div', {class: 'spacer'}),
        h('div', {class: 'layout-actions'},
            h('div', {class: 'button-group'},
                undoButton,
                redoButton),
            h('div', {class: 'layout-secondary'},
                button('Reset', {className: 'button ghost danger-hover', iconName: 'reset', onClick: resetLayout, title: 'Pack all cards back into default rows'}),
                button('Export', {className: 'button ghost', iconName: 'download', onClick: exportLayout, title: 'Download layout as JSON'}),
                button('Import', {className: 'button ghost', iconName: 'upload', onClick: importLayout, title: 'Load layout from a JSON file'}))),
    );
    // Narrow screens fold the secondary actions into one menu so the canvas stays
    // within the first screen.
    if (window.matchMedia('(max-width: 820px)').matches) {
        const secondary = toolbar.querySelector('.layout-secondary');
        if (secondary) {
            const details = h('details', {class: 'layout-more'},
                h('summary', {class: 'button ghost', title: 'More layout actions'},
                    uiIcon('chevron'), h('span', {text: 'More'})),
                h('div', {class: 'layout-more-menu'}, [...secondary.children]));
            secondary.remove();
            toolbar.querySelector('.layout-actions').append(details);
        }
    }

    const legend = h('div', {class: 'layout-tips'},
        h('span', {}, uiIcon('move'), 'Drag cards to move or extend the grid'),
        h('span', {}, uiIcon('resize'), 'Drag the right edge of the grid or a card to resize it'),
        h('span', {}, uiIcon('close'), 'Hover a gauge and click × to hide it'));

    const canvasColumn = h('div', {class: 'layout-canvas-col'}, workspace);
    // Narrow screens get the instructions on demand so the canvas is reachable.
    const legendBlock = narrowScreen
        ? h('details', {class: 'layout-help'},
            h('summary', {}, h('span', {text: 'Editing help'}), uiIcon('chevron')),
            legend)
        : legend;

    const body = h('div', {class: 'layout-body'}, canvasColumn, tray);
    const panelElement = panel(null, null, toolbar, legendBlock, body);
    if (narrowScreen) {
        // Keep the canvas high: the help disclosure rides in the action row.
        const actions = toolbar.querySelector('.layout-actions');
        if (actions && legendBlock.tagName === 'DETAILS') {
            legendBlock.classList.add('layout-help--inline');
            actions.append(legendBlock);
        }
    }
    container.replaceChildren(panelElement);

    // Fit the preview once it is attached to the document, and again whenever
    // the column changes width (window resizes, sidebar collapse, zoom).
    const fitCanvas = () => {
        if (!canvas.isConnected)
            return;
        const narrow = canvasColumn.clientWidth < 520;
        const style = getComputedStyle(workspace);
        const availableWidth = workspace.clientWidth - parseFloat(style.paddingLeft)
            - parseFloat(style.paddingRight) - parseFloat(getComputedStyle(stage).marginRight);
        const minScale = narrow ? 0.7 : 0.85;
        const scale = zoomMode === 'full'
            ? 1
            : Math.min(1, Math.max(minScale, availableWidth / Math.max(1, grid.width)));
        canvas.dataset.scale = String(scale);
        // The popup replica is scaled as a whole; counter-scale its text so
        // the labels stay legible instead of shrinking with the geometry.
        // Wrapped text balances wrap to the fixed cell height instead, so
        // only single-line captions and reset countdowns are counter-scaled.
        const labelFloor = scale < 0.9 ? 1 / scale : 1;
        for (const caption of canvas.querySelectorAll(
            '.layout-gauge .preview-gauge-label:not(.preview-gauge-wrap),'
            + ' .layout-gauge .preview-gauge-reset')) {
            caption.style.fontSize = `${caption.dataset.fontSize * labelFloor}px`;
        }
        stage.style.width = `${Math.round(grid.width * scale)}px`;
        stage.style.height = `${Math.round(Math.max(140, grid.height) * scale)}px`;
        canvas.style.transform = `scale(${scale})`;
    };
    requestAnimationFrame(fitCanvas);
    canvasObserver?.disconnect();
    canvasObserver = null;
    if (typeof ResizeObserver !== 'undefined') {
        canvasObserver = new ResizeObserver(fitCanvas);
        canvasObserver.observe(canvasColumn);
    }

    function exportLayout() {
        // A label typed without leaving the field is still part of the layout
        // the user sees; commit it and apply any remaining draft before
        // writing the file.
        flushCardTitles();
        const drafts = titleRows.map(row => ({
            id: row.dataset.provider,
            title: row.querySelector('.card-title-input')?.value ?? '',
        }));
        const exported = state.layout ?? layout;
        const blob = new Blob([layoutExportJson(exported, drafts)], {type: 'application/json'});
        const url = URL.createObjectURL(blob);
        const anchor = h('a', {href: url, download: 'agent-quota-layout.json'});
        document.body.append(anchor);
        anchor.click();
        anchor.remove();
        // Firefox starts the download asynchronously; revoking at once can
        // leave an empty or cancelled file.
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    function importLayout() {
        // The same flush as export: a partial import merges with the labels
        // and gauge settings currently shown in the editor.
        flushCardTitles();
        const input = h('input', {type: 'file', accept: 'application/json,.json'});
        input.addEventListener('change', async () => {
            const file = input.files?.[0];
            if (!file)
                return;
            try {
                const text = await file.text();
                // Positions and gauge order only: the provider selection is
                // never part of an import (see planLayoutImport).
                const plan = planLayoutImport(text, {
                    enabledIds: enabledCardIds(),
                    cardIds: layoutCards(data).map(card => card.id),
                    knownProviderIds: allIds,
                    columns: maxColumns,
                    metrics,
                    legacyCardId: legacyCardIds(),
                    currentLayout: state.layout ?? layout,
                });
                if (plan.error) {
                    showToast(`Could not import layout: ${plan.error}`, true);
                    return;
                }
                commit(plan.layout);
                showToast(plan.repacked
                    ? `Layout imported; ${plan.repacked} card${plan.repacked === 1 ? '' : 's'} not in the file placed automatically.`
                    : 'Layout imported.');
            } catch (error) {
                showToast(`Could not import layout: ${error.message}`, true);
            }
        });
        input.click();
    }
}
