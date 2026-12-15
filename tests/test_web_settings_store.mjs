import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

// store.js reads window/document at call time and api.js reads the token at
// import time, so stub the browser globals before importing it.
globalThis.window = {
    location: {search: '?token=t'},
    setTimeout: () => 0,
    clearTimeout: () => {},
};
globalThis.document = {getElementById: () => null};

const store = await import('../gnome-shell-extension/web-settings/store.js');
const layoutModel = await import('../gnome-shell-extension/layout-model.js');
const {parseLayout, parseLayoutAtColumns} = layoutModel;
const {state, hydrate, saveSetting, saveChange, subscribe, enabledProviderIds} = store;
const {toggleWorkspace} = store;
const {previewSetting, previewedSettings, clearPreview, hasPreview} = store;
// The editor module runs its module-level bookkeeping on import and only
// touches the DOM inside its render functions, so its pure helpers load here.
const {createEditHistory} = await import('../gnome-shell-extension/web-settings/edit-history.js');
const {snapshot, cardWidthControls, cardDisplayTitle, cardTitleEdit, cardTitleKeyAction, beginDragWithPendingTitlesIn, committedCardTitle, layoutExportJson, layoutCardKeys, cardDropColumns, restoreSnapshotChanges, removalDropTarget} = await import('../gnome-shell-extension/web-settings/layout-editor.js');

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// sampleGaugeContent and drawPopupGauge build real nodes with ui.js's h(), so
// give them a minimal document: a canvas stub that records nothing and a div
// stub that collects the properties the previews set.
function stubDocument(t) {
    const previous = globalThis.document;
    const context = {
        setTransform() {}, clearRect() {}, beginPath() {}, arc() {}, stroke() {}, fillText() {},
    };
    globalThis.document = {
        createElement: tagName => {
            const element = {
                tagName, style: {}, dataset: {}, textContent: '', title: '', className: '',
                setAttribute() {}, getContext: () => context,
            };
            element.classList = {contains: name => element.className.split(/\s+/).includes(name)};
            return element;
        },
    };
    t.after(() => { globalThis.document = previous; });
}

// A scripted settings server: records the order requests start and finish,
// how many ran at once, and can delay or reject chosen requests.
function installServer({
    delay = () => 0, fail = () => false, serverState = null, stateDelay = 0, stateFail = () => false,
} = {}) {
    const log = {started: [], finished: [], maxActive: 0, active: 0, stateReads: 0};
    globalThis.fetch = async (path, {method = 'GET', body = null} = {}) => {
        const payload = body ? JSON.parse(body) : null;
        if (path === '/api/state') {
            log.stateReads += 1;
            // The server answers with the state as of the request.
            const snapshot = structuredClone(serverState);
            await new Promise(resolve => setTimeout(resolve, stateDelay));
            if (stateFail(log.stateReads))
                return {ok: false, status: 500, json: async () => ({error: 'down'})};
            return {ok: true, json: async () => snapshot};
        }
        const entry = {path, payload};
        log.started.push(entry);
        log.active += 1;
        log.maxActive = Math.max(log.maxActive, log.active);
        await new Promise(resolve => setTimeout(resolve, delay(entry)));
        log.active -= 1;
        log.finished.push(entry);
        const failure = fail(entry);
        if (failure && typeof failure === 'object')
            return {ok: false, status: failure.status, json: async () => failure.body};
        if (failure)
            return {ok: false, status: 400, json: async () => ({error: 'rejected'})};
        return {ok: true, json: async () => ({key: payload?.key, value: payload?.value, ok: true})};
    };
    return log;
}

function baseData(extra = {}) {
    return {
        providers: [{id: 'claude'}, {id: 'codex'}, {id: 'zai'}],
        secrets: {},
        cliEnabled: null,
        settings: {
            providers: ['claude', 'codex'],
            'override-providers': true,
            'use-cli-config': false,
            'provider-order': ['claude', 'codex', 'zai'],
            'layout-columns': 3,
            'popup-layout': '',
            'hidden-metrics': [],
            'metric-options': [],
            'circle-radius': 20,
            'show-user-info': true,
            ...extra,
        },
    };
}

test('the layout ignores removed providers in old selections, cards, and hidden metrics', () => {
    hydrate(baseData({
        providers: ['claude', 'removed-provider'],
        'provider-order': ['removed-provider', 'claude'],
        'popup-layout': JSON.stringify({
            columns: 3,
            providers: [
                {id: 'removed-provider', order: ['Balance']},
                {id: 'claude', order: ['7d', '5h']},
            ],
        }),
        'metric-options': ['claude:5h', 'claude:7d', 'removed-provider:Balance'],
        'hidden-metrics': ['removed-provider:Balance', 'claude:7d'],
    }));
    assert.deepEqual(enabledProviderIds(), ['claude']);
    assert.deepEqual(state.layout.providers.map(card => [card.id, card.order]), [['claude', ['5h']]]);
});

// Only the DOM operations used by the Appearance view.
class AppearanceElement extends EventTarget {
    static naturalHeaderWidth = 0;
    checked = false;
    disabled = false;
    hidden = false;
    focusVisible = false;
    offsetWidth = 90;
    offsetHeight = 24;
    clientWidth = 300;
    clientHeight = 250;
    clientTop = 0;
    clientLeft = 0;
    scrollTop = 0;
    children = [];
    drawnText = [];
    attributes = new Map();
    dataset = {};
    removed = false;
    classes = new Set();
    style = {cssText: '', setProperty() {}};
    classList = {
        contains: name => this.classes.has(name),
        add: name => this.classes.add(name),
        toggle: (name, force) => force ? this.classes.add(name) : this.classes.delete(name),
    };

    constructor(tag) {
        super();
        this.tag = tag;
    }

    set className(value) { this.classes = new Set(value.split(' ')); }
    setAttribute(name, value) { this.attributes.set(name, value); }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    getBoundingClientRect() {
        return {
            top: 100, bottom: 350, left: 25,
            width: this.classes.has('sample-header') ? AppearanceElement.naturalHeaderWidth : 300,
        };
    }
    remove() { this.removed = true; }
    getContext() {
        return {
            setTransform() {}, clearRect() {}, beginPath() {}, arc() {}, stroke() {},
            fillText: text => this.drawnText.push(text),
        };
    }

    matches(selector) {
        if (selector === ':focus-visible')
            return this.focusVisible;
        return selector.split(', ').some(part => part.startsWith('.')
            ? this.classes.has(part.slice(1)) : this.tag === part);
    }

    querySelectorAll(selector) {
        return this.children.flatMap(child => child.removed ? [] : [
            ...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector),
        ]);
    }

    querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}

function installAppearanceDom(t) {
    const original = {window, document, Node: globalThis.Node};
    t.after(() => Object.assign(globalThis, original));
    globalThis.Node = AppearanceElement;
    globalThis.window = {
        ...window,
        matchMedia: () => ({matches: false}),
        addEventListener() {},
        removeEventListener() {},
    };
    globalThis.document = {
        ...document,
        createElement: tag => new AppearanceElement(tag),
        createTextNode: text => Object.assign(new AppearanceElement('#text'), {textContent: text}),
    };
    return new AppearanceElement('main');
}

test('Appearance renders and saves icon-only headers and restores dependent choices', async t => {
    const {renderAppearance} = await import('../gnome-shell-extension/web-settings/appearance.js');
    const content = installAppearanceDom(t);
    const log = installServer();
    hydrate(workspaceData({'show-org-name': false}));
    renderAppearance(content);

    const switchFor = name => content.querySelectorAll('.row')
        .find(row => row.querySelector('.row-title').textContent === name).querySelector('input');
    const title = switchFor('Show card titles');
    const org = switchFor('Show organization name');
    const user = switchFor('Show user information');
    const plans = () => content.querySelectorAll('.sample-plan').map(node => node.textContent);
    const toggleTitle = checked => {
        const finished = new Promise(resolve => {
            const unsubscribe = subscribe('save-status', detail => {
                if (detail.saving)
                    return;
                unsubscribe();
                resolve(detail.saved);
            });
        });
        title.checked = checked;
        title.dispatchEvent(new Event('change'));
        return finished;
    };

    assert.equal(title.checked, true, 'older settings snapshots show titles by default');
    assert.equal(title.attributes.get('role'), 'switch');
    const titleLabel = content.querySelectorAll('.row-title')
        .find(label => label.textContent === 'Show card titles');
    assert.equal(title.attributes.get('aria-labelledby'), titleLabel.attributes.get('id'));
    assert.deepEqual(plans(), ['Team', 'Business', 'Business']);
    assert.equal(content.querySelectorAll('.sample-user').length, 3);
    const hiding = toggleTitle(false);
    assert.equal(org.disabled, true);
    assert.equal(user.disabled, true);
    const headers = content.querySelectorAll('.sample-header');
    assert.equal(headers.length, 3);
    for (const header of headers)
        assert.deepEqual(header.children.map(child => child.tag), ['img']);
    assert.deepEqual(headers.map(header => header.children[0].attributes.get('alt')),
        ['Claude', 'Codex', 'Codex']);
    assert.deepEqual(state.layout.providers.map(card => card.id), ['claude', CODEX_ID_A, CODEX_ID_B]);
    assert.equal(await hiding, true);
    assert.equal(await toggleTitle(true), true);
    assert.equal(org.disabled, false);
    assert.equal(org.checked, false);
    assert.equal(user.disabled, false);
    assert.equal(user.checked, true);
    assert.deepEqual(plans(), ['Team', 'Business', 'Business']);
    assert.equal(content.querySelectorAll('.sample-user').length, 3);
    assert.deepEqual(log.finished, [false, true].map(value => ({
        path: '/api/settings', payload: {key: 'show-card-title', value},
    })));
});

test('Appearance measures a one-column header against the popup width', async t => {
    const {renderAppearance} = await import('../gnome-shell-extension/web-settings/appearance.js');
    const {previewGrid} = await import('../gnome-shell-extension/web-settings/gauge-preview.js');
    const original = {window, document, Node: globalThis.Node};
    t.after(() => {
        Object.assign(globalThis, original);
        AppearanceElement.naturalHeaderWidth = 0;
    });
    globalThis.Node = AppearanceElement;
    globalThis.window = {...window, matchMedia: () => ({matches: false}), addEventListener() {}, removeEventListener() {}};
    globalThis.document = {
        ...document,
        createElement: tag => new AppearanceElement(tag),
        createTextNode: text => Object.assign(new AppearanceElement('#text'), {textContent: text}),
    };
    const data = baseData({
        providers: ['claude'],
        'provider-order': ['claude'],
        'popup-layout': JSON.stringify({columns: 3, providers: [{id: 'claude', gaugeColumns: 1, order: ['5h']}]}),
        'metric-options': ['claude:5h'],
    });
    data.providers = [{id: 'claude'}];
    hydrate(data);
    const {grid} = previewGrid(state.layout, store.metricMap(), state.settings);
    const width = grid.providers.find(card => card.id === 'claude').header.width;

    const render = naturalWidth => {
        AppearanceElement.naturalHeaderWidth = naturalWidth;
        const content = new AppearanceElement('main');
        renderAppearance(content);
        return content;
    };

    let content = render(width - 1);
    let header = content.querySelector('.sample-header');
    assert.equal(header.style.width, `${width}px`);
    assert.ok(content.querySelector('.sample-plan'), 'a fitting title stays');
    assert.equal(content.querySelector('.sample-user'), undefined, 'one-column cards have no account label');

    content = render(width + 1);
    header = content.querySelector('.sample-header');
    assert.equal(header.style.width, `${width}px`);
    assert.equal(content.querySelector('.sample-plan'), undefined, 'an overflowing title is removed');
});

test('providers with no remembered metrics get a preview placeholder without persisting a gauge', async () => {
    const log = installServer();
    const data = baseData({
        providers: ['copilot', 'codex', 'zai', 'claude'],
        'metric-options': ['claude:5h'],
        'hidden-metrics': ['claude:5h'],
    });
    data.providers.push({id: 'copilot'});
    data.workspaces = [{id: 'team'}];
    hydrate(data);
    const grid = layoutModel.layoutGrid(state.layout, store.metricMap());
    const cards = new Map(grid.providers.map(card => [card.id, card]));
    for (const id of ['copilot', 'codex:team', 'zai']) {
        assert.ok(cards.get(id).placeholder, id);
        assert.deepEqual(cards.get(id).order, []);
    }
    assert.equal(cards.get('claude').placeholder, null);
    assert.equal(cards.get('claude').h, 1);

    await saveChange({layout: state.layout});
    const {payload} = log.finished.find(entry => entry.path === '/api/layout');
    assert.ok(payload.layout.providers.every(card => card.order.length === 0));
    // The placeholder never narrows a card: the saved gauge columns stay at
    // their default width until real gauges arrive.
    assert.ok(payload.layout.providers.find(card => card.id === 'copilot').gaugeColumns > 1);
    assert.deepEqual(state.settings['hidden-metrics'], ['claude:5h']);

    hydrate({...state.data, settings: {...state.settings, 'metric-options': ['copilot:Premium requests', 'codex:5h']}});
    const updated = layoutModel.layoutGrid(state.layout, store.metricMap());
    assert.deepEqual(updated.providers.find(card => card.id === 'copilot').order, ['Premium requests']);
    assert.deepEqual(updated.providers.find(card => card.id === 'codex:team').order, ['5h']);
    assert.equal(updated.providers.find(card => card.id === 'copilot').placeholder, null);
});

test('placeholder cards offer no width controls and keep their gauge columns', () => {
    const placeholder = {
        id: 'copilot', w: 2, h: 2, gaugeColumns: 3, order: [],
        placeholder: {x: 0, y: 0, width: 100, height: 60},
    };
    const controls = cardWidthControls(placeholder, 4);
    assert.equal(controls.placeholder, true);
    assert.equal(controls.showResizeHandle, false);
    assert.equal(controls.width, 2);
    // The fixed span is both the current and the widest value: neither the
    // narrow-screen buttons nor the desktop handle can change it, and the
    // saved gauge columns are never offered as a resize target.
    assert.equal(controls.maxWidth, controls.width);
    assert.notEqual(controls.maxWidth, placeholder.gaugeColumns);
});

test('real cards keep their resize range and the maximum never reads zero', () => {
    const twoGauges = cardWidthControls({id: 'claude', w: 2, gaugeColumns: 2, order: ['5h', '7d']}, 4);
    assert.equal(twoGauges.placeholder, false);
    assert.equal(twoGauges.showResizeHandle, true);
    assert.equal(twoGauges.width, 2);
    assert.equal(twoGauges.maxWidth, 2);
    // A card whose gauges are all hidden stays header-only, clamped to one.
    const headerOnly = cardWidthControls({id: 'claude', w: 1, gaugeColumns: 1, order: []}, 3);
    assert.equal(headerOnly.showResizeHandle, false);
    assert.equal(headerOnly.width, 1);
    assert.equal(headerOnly.maxWidth, 1);
});

test('saved metric order still seeds a provider with no remembered metrics', () => {
    const data = baseData({
        'popup-layout': JSON.stringify({providers: [{id: 'codex', gaugeColumns: 2, order: ['7d', '5h']}]}),
    });
    hydrate(data);
    const [codex] = state.layout.providers;
    assert.equal(codex.id, 'codex');
    assert.deepEqual(codex.order, ['7d', '5h']);
    assert.equal(codex.gaugeColumns, 2);
});

test('Appearance keeps hidden rings blank and displays usage on pointer hover', async t => {
    const {renderAppearance} = await import('../gnome-shell-extension/web-settings/appearance.js');
    const content = installAppearanceDom(t);
    hydrate(workspaceData({'gauge-percent': 'hidden'}));
    renderAppearance(content);

    const [first, second] = content.querySelectorAll('canvas');
    second.getBoundingClientRect = () => ({top: 160, bottom: 190, left: 75, width: 32});
    const tooltip = content.querySelector('.sample-gauge-tooltip');
    assert.deepEqual([first.drawnText, second.drawnText], [[], []]);
    assert.equal(tooltip.hidden, true);
    second.dispatchEvent(Object.assign(new Event('pointerenter'), {pointerType: 'touch'}));
    assert.equal(tooltip.hidden, true);
    second.dispatchEvent(new Event('pointerenter'));
    assert.equal(tooltip.hidden, false);
    assert.equal(tooltip.textContent, '8.4% remaining');
    assert.equal(tooltip.style.left, '21px');
    assert.equal(tooltip.style.top, '30px');
    first.dispatchEvent(new Event('pointerenter'));
    second.dispatchEvent(new Event('pointerleave'));
    assert.equal(tooltip.textContent, '24% remaining');
    assert.equal(tooltip.hidden, false);
    first.dispatchEvent(new Event('pointerleave'));
    assert.equal(tooltip.hidden, true);

    first.dispatchEvent(new Event('pointerenter'));
    assert.equal(tooltip.textContent, '24% remaining');
    content.querySelector('.appearance-sample-stack').dispatchEvent(new Event('scroll'));
    assert.equal(tooltip.hidden, true);

    first.dispatchEvent(new Event('pointerenter'));
    content.querySelector('.preview-cap').dispatchEvent(new Event('click'));
    assert.equal(tooltip.hidden, true);
    assert.notEqual(content.querySelector('canvas'), first);
    const focusable = content.querySelectorAll('canvas').filter(ring => ring.tabIndex === 0);
    assert.equal(focusable.length, 2, 'only the first card is reachable when collapsed');
    content.querySelector('.preview-cap').dispatchEvent(new Event('click'));
});

test('Appearance shows the focused ring usage and dismisses it with Escape or blur', async t => {
    const {renderAppearance} = await import('../gnome-shell-extension/web-settings/appearance.js');
    const content = installAppearanceDom(t);
    hydrate(workspaceData({'gauge-percent': 'hidden'}));
    renderAppearance(content);
    const preview = content.querySelector('.appearance-preview');
    const [first, second] = preview.querySelectorAll('canvas');
    const tooltip = preview.querySelector('.sample-gauge-tooltip');
    first.getBoundingClientRect = () => ({top: 103, bottom: 132, left: 25, width: 32});
    second.getBoundingClientRect = () => ({top: 180, bottom: 209, left: 293, width: 32});
    assert.equal(first.tabIndex, 0);
    assert.equal(first.attributes.get('aria-label'), 'Claude, 5h, 24% remaining');

    first.dispatchEvent(new Event('focus'));
    assert.equal(tooltip.hidden, true, 'pointer focus does not keep usage visible');
    first.focusVisible = true;
    first.dispatchEvent(new Event('focus'));
    assert.equal(tooltip.hidden, false);
    assert.equal(tooltip.textContent, '24% remaining');
    assert.equal(tooltip.style.left, '4px');
    assert.equal(tooltip.style.top, '38px', 'tooltip falls below a ring at the top edge');
    second.dispatchEvent(new Event('pointerenter'));
    assert.equal(tooltip.textContent, '8.4% remaining');
    assert.equal(tooltip.style.left, '206px');
    second.dispatchEvent(new Event('pointerleave'));
    assert.equal(tooltip.textContent, '24% remaining');

    const escape = Object.assign(new Event('keydown'), {key: 'Escape'});
    let stopped = false;
    escape.stopPropagation = () => { stopped = true; };
    preview.dispatchEvent(escape);
    assert.equal(tooltip.hidden, true);
    assert.equal(stopped, true, 'Escape is consumed by the preview');
    first.dispatchEvent(new Event('blur'));
    second.focusVisible = true;
    second.dispatchEvent(new Event('focus'));
    assert.equal(tooltip.hidden, false);
    second.dispatchEvent(new Event('blur'));
    assert.equal(tooltip.hidden, true);
});

test('Appearance draws visible gauge numbers without a hover duplicate', async t => {
    const {renderAppearance} = await import('../gnome-shell-extension/web-settings/appearance.js');
    const content = installAppearanceDom(t);
    for (const [mode, expected] of [['percent', '8%'], ['number', '8']]) {
        hydrate(workspaceData({'gauge-percent': mode}));
        renderAppearance(content);
        const [, ring] = content.querySelectorAll('canvas');
        assert.deepEqual(ring.drawnText, [expected]);
        assert.notEqual(ring.tabIndex, 0);
        ring.dispatchEvent(new Event('focus'));
        ring.dispatchEvent(new Event('pointerenter'));
        assert.equal(content.querySelector('.sample-gauge-tooltip').hidden, true);
    }
});

test('saveSetting rolls back to the confirmed value even after the control pre-mutated', async () => {
    installServer({fail: () => true});
    hydrate(baseData());
    let rollbacks = 0;
    const off = subscribe('rollback', () => { rollbacks += 1; });
    // A slider writes state during drag, then calls saveSetting on release.
    state.settings['circle-radius'] = 30;
    await assert.rejects(saveSetting('circle-radius', 30), /rejected/);
    assert.equal(state.settings['circle-radius'], 20);
    assert.equal(rollbacks, 1);
    off();
});

test('a failed save does not undo a newer edit of the same key', async () => {
    const log = installServer({
        delay: entry => entry.payload.value === 25 ? 20 : 0,
        fail: entry => entry.payload.value === 25,
    });
    hydrate(baseData());
    const first = saveSetting('circle-radius', 25).catch(() => 'failed');
    const second = saveSetting('circle-radius', 28);
    assert.equal(await first, 'failed');
    assert.equal(await second, 28);
    assert.equal(state.settings['circle-radius'], 28);
    assert.equal(log.maxActive, 1);
});

test('saves run one at a time in call order', async () => {
    const log = installServer({delay: entry => entry.payload.key === 'a' ? 30 : 0});
    hydrate(baseData());
    const jobs = [
        saveSetting('a', 1),
        saveChange({settings: {b: 2}}),
        saveSetting('c', 3),
    ];
    await Promise.all(jobs);
    assert.equal(log.maxActive, 1);
    assert.deepEqual(log.finished.map(entry => entry.payload.key), ['a', 'b', 'c']);
});

test('saveChange reloads server state only after the queue drains', async () => {
    const serverState = baseData({'show-user-info': true});
    const log = installServer({
        fail: entry => entry.payload.key === 'bad',
        serverState,
    });
    hydrate(baseData());
    const failing = saveChange({settings: {bad: 1}});
    const later = saveSetting('show-user-info', false);
    assert.equal(await failing, false);
    // The later edit is still in flight, so no reload may have started yet.
    assert.equal(log.stateReads, 0);
    await later;
    await new Promise(resolve => setTimeout(resolve, 10));
    assert.equal(log.stateReads, 1);
    assert.equal(state.settings['show-user-info'], true);
    assert.equal(state.settings.bad, undefined);
});

test('a reload that finishes after a newer edit is discarded', async () => {
    const serverState = baseData();
    const log = installServer({
        fail: entry => entry.payload.key === 'bad',
        serverState,
        stateDelay: 20,
    });
    hydrate(baseData());
    await saveChange({settings: {bad: 1}});
    // The reload is now in flight; a new optimistic edit must survive it.
    const edit = saveSetting('circle-radius', 31);
    await edit;
    await sleep(10);
    assert.ok(log.stateReads >= 1);
    // The in-flight (pre-edit) answer was dropped, not applied.
    assert.equal(state.settings['circle-radius'], 31);
    serverState.settings['circle-radius'] = 31;
    await sleep(80);
    assert.equal(state.settings['circle-radius'], 31);
});

test('a custom card label is saved, previewed, and restored to the derived label when cleared', async () => {
    const saved = JSON.stringify({
        version: 1,
        columns: 3,
        providers: [{id: 'claude', gaugeColumns: 2, order: ['5h', '7d'], title: 'My Claude'}],
    });
    const log = installServer();
    hydrate(baseData({'popup-layout': saved}));
    const claudeCard = () => layoutModel.layoutGrid(state.layout, store.metricMap())
        .providers.find(card => card.id === 'claude');
    assert.equal(claudeCard().title, 'My Claude');
    assert.equal(cardDisplayTitle(claudeCard(), store.cardInfo('claude')), 'My Claude');

    // A layout save carries the label, and a reload keeps it.
    await saveChange({layout: state.layout});
    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload.layout;
    assert.equal(sent.providers.find(card => card.id === 'claude').title, 'My Claude');
    hydrate({...state.data, settings: {...state.settings, 'popup-layout': JSON.stringify(sent)}});
    assert.equal(claudeCard().title, 'My Claude');

    // Clearing it removes the field, so the card shows the derived title again.
    await saveChange({layout: layoutModel.setProviderTitle(state.layout, 'claude', '')});
    const cleared = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload.layout;
    assert.ok(!('title' in cleared.providers.find(card => card.id === 'claude')));
    assert.equal(claudeCard().title, undefined);
    assert.equal(cardDisplayTitle(claudeCard(), store.cardInfo('claude')), 'claude');
});

test('persisted layout keeps entries of disabled providers', async () => {
    const saved = JSON.stringify({
        version: 1,
        columns: 3,
        providers: [
            {id: 'claude', gaugeColumns: 2, order: ['7d', '5h'], col: 0, row: 0, title: 'Claude work'},
            {id: 'codex', gaugeColumns: 1, order: ['5h'], col: 1, row: 0},
        ],
    });
    const log = installServer();
    hydrate(baseData({'popup-layout': saved}));

    // Toggle Claude off, then edit the layout on the Layout page.
    await saveChange({settings: {providers: ['codex']}});
    assert.deepEqual(state.layout.providers.map(p => p.id), ['codex']);
    await saveChange({settings: {}, layout: state.layout});

    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1);
    const claude = sent.payload.layout.providers.find(p => p.id === 'claude');
    assert.ok(claude, 'disabled provider is still persisted');
    assert.equal(claude.gaugeColumns, 2);
    assert.equal(claude.title, 'Claude work');
    assert.deepEqual(claude.order, ['7d', '5h']);
    assert.equal(state.settings['popup-layout'], JSON.stringify(sent.payload.layout));

    // Re-enabling restores the arrangement instead of the default.
    const view = parseLayout(state.settings['popup-layout'], ['claude', 'codex'], new Map(), {});
    assert.equal(view.providers.find(p => p.id === 'claude').gaugeColumns, 2);
    assert.equal(view.providers.find(p => p.id === 'claude').title, 'Claude work');
    assert.deepEqual(view.providers.find(p => p.id === 'claude').order, ['7d', '5h']);
});

test('mergeDisabledProviders drops unknown providers and bad data', () => {
    const view = {version: 1, columns: 3, providers: [{id: 'codex', gaugeColumns: 3, order: []}]};
    const raw = JSON.stringify({providers: [
        {id: 'ghost', gaugeColumns: 2, order: []},
        {id: 'claude', gaugeColumns: 99, order: ['5h', 7], col: -1, row: 2},
        {id: 'codex', gaugeColumns: 1, order: []},
    ]});
    const merged = store.mergeDisabledProviders(view, raw, ['claude', 'codex']);
    assert.deepEqual(merged.providers.map(p => p.id), ['codex', 'claude']);
    const claude = merged.providers[1];
    assert.deepEqual(claude.order, ['5h']);
    assert.equal(claude.col, undefined);
    assert.equal(claude.row, 2);
    assert.ok(claude.gaugeColumns >= 1 && claude.gaugeColumns <= 5);
    assert.equal(store.mergeDisabledProviders(view, 'not json', ['codex']), view);
});

test('mergeDisabledProviders keeps per-workspace card entries and drops bad ones', () => {
    const view = {version: 1, columns: 3, providers: [{id: 'codex', gaugeColumns: 3, order: []}]};
    const raw = JSON.stringify({providers: [
        {id: 'codex', gaugeColumns: 1, order: []},
        {id: 'codex:ws-1', gaugeColumns: 2, order: ['5h', 7], col: 1, row: 3},
        {id: 'codex:#2', gaugeColumns: 99, order: []},
        {id: 'codex:ws-1', gaugeColumns: 4, order: []},
        {id: 'ghost:ws-1', gaugeColumns: 1, order: []},
        {id: 'codex:', gaugeColumns: 1, order: []},
        {id: 'codex:has space', gaugeColumns: 1, order: []},
        {id: `codex:${'x'.repeat(65)}`, gaugeColumns: 1, order: []},
    ]});
    const merged = store.mergeDisabledProviders(view, raw, ['codex']);
    assert.deepEqual(merged.providers.map(p => p.id), ['codex', 'codex:ws-1', 'codex:#2']);
    const ws = merged.providers[1];
    assert.equal(ws.gaugeColumns, 2);
    assert.deepEqual(ws.order, ['5h']);
    assert.equal(ws.col, 1);
    assert.equal(ws.row, 3);
    assert.ok(merged.providers[2].gaugeColumns <= 5);
});

test('saving the layout preserves per-workspace card entries', async () => {
    const saved = JSON.stringify({
        version: 1, columns: 3,
        providers: [
            {id: 'codex', gaugeColumns: 1, order: ['5h'], col: 0, row: 0},
            {id: 'codex:ws-1', gaugeColumns: 2, order: ['7d', '5h'], col: 2, row: 1},
        ],
    });
    const log = installServer();
    hydrate(baseData({'popup-layout': saved}));
    await saveChange({settings: {}, layout: state.layout});

    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1);
    const extra = sent.payload.layout.providers.find(p => p.id === 'codex:ws-1');
    assert.ok(extra, 'workspace card entry is still persisted');
    assert.equal(extra.gaugeColumns, 2);
    assert.deepEqual(extra.order, ['7d', '5h']);
    assert.equal(extra.col, 2);
    assert.equal(extra.row, 1);
    assert.equal(state.settings['popup-layout'], JSON.stringify(sent.payload.layout));
});

const SAVED_CLAUDE = {
    version: 1, columns: 3,
    providers: [
        {id: 'codex', gaugeColumns: 1, order: ['5h'], col: 0, row: 0},
        {id: 'claude', gaugeColumns: 2, order: ['7d', '5h', 'gone'], col: 1, row: 0},
    ],
};

test('addProviderEntry seeds a re-added provider from its saved entry', () => {
    const {packLayout} = layoutModel;
    const raw = JSON.stringify(SAVED_CLAUDE);
    const view = {version: 1, columns: 3, providers: [{id: 'codex', gaugeColumns: 1, order: ['5h']}]};
    const metrics = new Map([['claude', ['5h', '7d', 'opus']]]);
    const seeded = store.addProviderEntry(view, 'claude', raw, metrics, ['claude', 'codex']);
    assert.deepEqual(view.providers.map(p => p.id), ['codex'], 'input is not mutated');
    const claude = seeded.providers.at(-1);
    assert.equal(claude.gaugeColumns, 2);
    // Saved order wins, vanished label dropped, new label appended.
    assert.deepEqual(claude.order, ['7d', '5h', 'opus']);
    assert.equal(claude.col, 1);
    assert.equal(claude.row, 0);
    const packed = packLayout(seeded, metrics, {columns: 3});
    const placed = packed.providers.find(p => p.id === 'claude');
    assert.deepEqual([placed.col, placed.row, placed.gaugeColumns], [1, 0, 2]);
});

test('a re-added card keeps its saved custom label', () => {
    const raw = JSON.stringify({version: 1, columns: 3, providers: [
        {id: 'claude', gaugeColumns: 1, order: ['5h'], title: 'Work'},
    ]});
    const view = {version: 1, columns: 3, providers: []};
    const seeded = store.addProviderEntry(view, 'claude', raw, new Map(), ['claude']);
    assert.equal(seeded.providers[0].title, 'Work');
});

test('addProviderEntry keeps the saved order when no metrics are known', () => {
    const raw = JSON.stringify(SAVED_CLAUDE);
    const view = {version: 1, columns: 3, providers: []};
    for (const metrics of [new Map(), new Map([['claude', []]])]) {
        const claude = store.addProviderEntry(view, 'claude', raw, metrics, ['claude'])
            .providers[0];
        assert.deepEqual(claude.order, ['7d', '5h', 'gone']);
    }
});

test('addProviderEntry treats a saved position only as a hint', () => {
    const {packLayout} = layoutModel;
    const metrics = new Map([['claude', ['5h', '7d']], ['codex', ['5h']]]);
    const raw = JSON.stringify(SAVED_CLAUDE);
    // The saved spot (col 1, row 0, two wide) is taken by another card.
    const taken = {version: 1, columns: 3, providers: [
        {id: 'codex', gaugeColumns: 1, order: ['5h'], col: 1, row: 0},
    ]};
    const seeded = store.addProviderEntry(taken, 'claude', raw, metrics, ['claude', 'codex']);
    const packed = packLayout(seeded, metrics, {columns: 3});
    const codex = packed.providers.find(p => p.id === 'codex');
    const claude = packed.providers.find(p => p.id === 'claude');
    assert.deepEqual([codex.col, codex.row], [1, 0]);
    assert.notDeepEqual([claude.col, claude.row], [1, 0]);
    assert.equal(claude.gaugeColumns, 2);
    assert.deepEqual(claude.order, ['7d', '5h']);

    // A spot that no longer fits in the grid is dropped.
    const wide = JSON.stringify({providers: [
        {id: 'claude', gaugeColumns: 2, order: ['5h', '7d'], col: 2, row: 1},
    ]});
    const narrow = {version: 1, columns: 3, providers: []};
    const fit = store.addProviderEntry(narrow, 'claude', wide, metrics, ['claude']).providers[0];
    assert.equal(fit.col, undefined);
    assert.equal(fit.row, undefined);
    const outOfRange = JSON.stringify({providers: [
        {id: 'claude', gaugeColumns: 1, order: ['5h'], col: 9, row: 500},
    ]});
    const clipped = store.addProviderEntry(narrow, 'claude', outOfRange, metrics, ['claude']).providers[0];
    assert.equal(clipped.col, undefined);
    assert.equal(clipped.row, undefined);
});

test('addProviderEntry falls back to defaults without a usable saved entry', () => {
    const view = {version: 1, columns: 2, providers: []};
    const metrics = new Map([['claude', ['5h', '7d']]]);
    const expected = {id: 'claude', gaugeColumns: 2, order: ['5h', '7d']};
    for (const raw of ['', 'not json', JSON.stringify({providers: [{id: 'codex'}]})])
        assert.deepEqual(store.addProviderEntry(view, 'claude', raw, metrics, ['claude']).providers, [expected]);
    // A saved entry for an unknown id is not trusted.
    const ghost = JSON.stringify({providers: [{id: 'claude', gaugeColumns: 1, order: []}]});
    assert.deepEqual(store.addProviderEntry(view, 'claude', ghost, metrics, ['codex']).providers, [expected]);
    // Already present: returned as is.
    const present = {...view, providers: [expected]};
    assert.equal(store.addProviderEntry(present, 'claude', ghost, metrics, ['claude']), present);
});

test('removing then re-adding a provider restores its saved card without duplicates', async () => {
    const {packLayout, removeProvider} = layoutModel;
    const log = installServer();
    hydrate(baseData({
        'popup-layout': JSON.stringify(SAVED_CLAUDE),
        'metric-options': ['claude:5h', 'claude:7d', 'codex:5h'],
    }));
    const metrics = store.metricMap();
    const known = ['claude', 'codex', 'zai'];

    // Remove the Claude card.
    await saveChange({
        settings: store.providerSelectionSettings(['codex']),
        layout: removeProvider(state.layout, 'claude'),
    });
    const afterRemove = JSON.parse(state.settings['popup-layout']);
    assert.deepEqual(afterRemove.providers.map(p => p.id), ['codex', 'claude']);

    // Drag it back from the tray, at the saved spot and via click.
    for (const place of [null, [2, 3]]) {
        const seeded = store.addProviderEntry(
            state.layout, 'claude', state.settings['popup-layout'], metrics, known);
        const next = place
            ? layoutModel.placeProvider(seeded, 'claude', place[0], place[1], metrics, {columns: 3})
            : packLayout(seeded, metrics, {columns: state.layout.columns});
        await saveChange({settings: store.providerSelectionSettings(['codex', 'claude']), layout: next});
        const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload.layout;
        const claudeEntries = sent.providers.filter(p => p.id === 'claude');
        assert.equal(claudeEntries.length, 1, 'no duplicate entry');
        assert.equal(claudeEntries[0].gaugeColumns, 2);
        assert.deepEqual(claudeEntries[0].order, ['7d', '5h']);
        if (!place)
            assert.deepEqual([claudeEntries[0].col, claudeEntries[0].row], [1, 0]);
        // Remove again so the second round starts from a kept entry.
        await saveChange({
            settings: store.providerSelectionSettings(['codex']),
            layout: removeProvider(state.layout, 'claude'),
        });
    }
});

test('a failed layout save rolls back unsaved values immediately', async () => {
    installServer({
        fail: entry => entry.path === '/api/layout',
        serverState: baseData(),
        stateDelay: 30,
    });
    hydrate(baseData());
    const before = {
        layout: state.settings['popup-layout'],
        columns: state.settings['layout-columns'],
        order: state.settings['provider-order'],
    };
    const next = {...state.layout, columns: 2};
    assert.equal(await saveChange({
        settings: {'provider-order': ['zai', 'codex', 'claude']},
        layout: next,
    }), false);
    // The server re-read is still in flight: the rollback alone fixed the page.
    assert.equal(state.settings['popup-layout'], before.layout);
    assert.equal(state.settings['layout-columns'], before.columns);
    assert.deepEqual(state.settings['provider-order'], before.order);
    await sleep(60);
});

test('rapid workspace toggles build on each other instead of the render-time selection', async () => {
    const log = installServer({delay: entry => entry.payload.value.includes('B') ? 20 : 0});
    const workspaces = ['A', 'B', 'C'].map(id => ({id, label: id}));
    hydrate({...baseData({'codex-workspaces': []}), workspaces});
    // Two toggles before the first request finishes; the second must not
    // re-enable what the first switched off.
    const first = toggleWorkspace('B', false);
    const second = toggleWorkspace('C', false);
    assert.deepEqual(state.settings['codex-workspaces'], ['A']);
    await Promise.all([first, second]);
    assert.deepEqual(log.finished.map(entry => entry.payload.value), [['A', 'C'], ['A']]);
    assert.deepEqual(state.settings['codex-workspaces'], ['A']);
    // Turning the last visible workspace off is refused and saves nothing.
    assert.equal(toggleWorkspace('A', false), null);
    assert.equal(log.started.length, 2);
    // Turning everything back on collapses to "all" (empty selection).
    await Promise.all([toggleWorkspace('B', true), toggleWorkspace('C', true)]);
    assert.deepEqual(state.settings['codex-workspaces'], []);
});

test('hidden metrics and workspaces roll back with a failed layout save', async () => {
    const log = installServer({
        fail: entry => entry.path === '/api/layout',
        serverState: baseData(),
        stateDelay: 30,
    });
    hydrate(baseData({'codex-workspaces': ['ws-a']}));
    assert.equal(await saveChange({
        settings: {'hidden-metrics': ['claude:5h'], 'codex-workspaces': ['ws-b']},
        layout: {...state.layout, columns: 2},
    }), false);
    assert.deepEqual(log.finished.map(entry => entry.path), ['/api/layout']);
    assert.deepEqual(log.finished[0].payload.settings['hidden-metrics'], ['claude:5h']);
    assert.deepEqual(log.finished[0].payload.settings['codex-workspaces'], ['ws-b']);
    assert.deepEqual(state.settings['hidden-metrics'], []);
    assert.deepEqual(state.settings['codex-workspaces'], ['ws-a']);
    await sleep(60);
});

test('several keys without a layout are one atomic /api/settings/batch request', async () => {
    const log = installServer();
    hydrate(baseData());
    assert.equal(await saveChange({
        settings: {'hidden-metrics': ['claude:5h'], 'codex-workspaces': ['ws-a']},
    }), true);
    assert.deepEqual(log.finished.map(entry => entry.path), ['/api/settings/batch']);
    assert.deepEqual(log.finished[0].payload, {
        settings: {'hidden-metrics': ['claude:5h'], 'codex-workspaces': ['ws-a']},
    });
    assert.deepEqual(state.settings['hidden-metrics'], ['claude:5h']);
});

test('switching the provider source sends override-providers and providers together', async () => {
    const log = installServer();
    hydrate(baseData({'override-providers': false, providers: []}));
    assert.equal(await saveChange({
        settings: store.providerSelectionSettings(['codex', 'claude']),
    }), true);
    assert.deepEqual(log.started.map(entry => entry.path), ['/api/settings/batch']);
    assert.deepEqual(log.started[0].payload.settings, {
        'override-providers': true, providers: ['codex', 'claude'],
    });
});

test('one changed key still uses /api/settings, unchanged keys are not sent', async () => {
    const log = installServer();
    hydrate(baseData({'override-providers': true, providers: ['claude']}));
    assert.equal(await saveChange({
        settings: store.providerSelectionSettings(['claude', 'codex']),
    }), true);
    assert.deepEqual(log.finished.map(entry => entry.path), ['/api/settings']);
    assert.equal(log.finished[0].payload.key, 'providers');
});

test('a failed batch rolls back every key and keeps none committed', async () => {
    const log = installServer({
        fail: entry => entry.path === '/api/settings/batch',
        serverState: baseData({'override-providers': false, providers: ['claude']}),
    });
    hydrate(baseData({'override-providers': false, providers: ['claude']}));
    const events = [];
    const off = subscribe('rollback', () => events.push('rollback'));
    try {
        assert.equal(await saveChange({
            settings: store.providerSelectionSettings(['codex']),
        }), false);
    } finally {
        off();
    }
    // One request: a second key was never sent after the first was applied.
    assert.deepEqual(log.started.map(entry => entry.path), ['/api/settings/batch']);
    assert.equal(state.settings['override-providers'], false);
    assert.deepEqual(state.settings.providers, ['claude']);
    assert.deepEqual(events, ['rollback']);
    await sleep(20);
});

test('a batch answered config_not_persisted keeps every key', async () => {
    installServer({fail: entry => (entry.path === '/api/settings/batch' ? NOT_PERSISTED : false)});
    hydrate(baseData({'override-providers': false, providers: []}));
    assert.equal(await saveChange({
        settings: store.providerSelectionSettings(['codex']),
    }), true);
    assert.equal(state.settings['override-providers'], true);
    assert.deepEqual(state.settings.providers, ['codex']);
    assert.equal(state.configError, NOT_PERSISTED.body.configError);
});

test('a discarded reload is retried once the queue is idle again', async () => {
    const serverState = baseData({'show-user-info': false});
    const log = installServer({
        fail: entry => entry.path === '/api/layout',
        serverState,
        stateDelay: 20,
    });
    hydrate(baseData());
    assert.equal(await saveChange({settings: {}, layout: state.layout}), false);
    // The reload is in flight; the user edits again and that edit succeeds
    // before the (now stale) re-read returns, so the re-read is discarded.
    await saveSetting('circle-radius', 31);
    serverState.settings['circle-radius'] = 31;
    await sleep(120);
    assert.equal(log.stateReads, 2, 'discarded re-read is retried');
    assert.equal(state.settings['show-user-info'], false, 'server state was hydrated');
    assert.equal(state.settings['circle-radius'], 31);
});

test('a reload that cannot reach the server is retried after the next write', async () => {
    const log = installServer({
        fail: entry => entry.path === '/api/layout',
        serverState: baseData({'show-user-info': false}),
        stateFail: reads => reads === 1,
    });
    hydrate(baseData());
    assert.equal(await saveChange({settings: {}, layout: state.layout}), false);
    await sleep(20);
    assert.equal(log.stateReads, 1);
    assert.equal(state.settings['show-user-info'], true);
    await saveSetting('circle-radius', 22);
    await sleep(20);
    assert.equal(log.stateReads, 2);
    assert.equal(state.settings['show-user-info'], false);
});

test('a layout change is one /api/layout request carrying every supported setting', async () => {
    const log = installServer();
    hydrate(baseData({'override-providers': false}));
    const next = {...state.layout, columns: 2};
    const ok = await saveChange({
        settings: {
            'provider-order': ['zai', 'claude', 'codex'],
            'layout-columns': 2,
            'override-providers': true,
            providers: ['zai', 'claude'],
            'hidden-metrics': ['claude:5h'],
        },
        layout: next,
    });
    assert.equal(ok, true);
    const layoutCalls = log.finished.filter(entry => entry.path === '/api/layout');
    assert.equal(layoutCalls.length, 1);
    assert.deepEqual(layoutCalls[0].payload.settings, {
        'provider-order': ['zai', 'claude', 'codex'],
        'override-providers': true,
        providers: ['zai', 'claude'],
        'hidden-metrics': ['claude:5h'],
        'layout-columns': state.layout.columns,
    });
    // Every setting travels in the one atomic request; nothing is posted separately.
    assert.deepEqual(log.finished.map(entry => entry.path), ['/api/layout']);
    assert.equal(state.settings['layout-columns'], state.layout.columns);
});

test('enabledProviderIds falls back to every provider when config.toml has none usable', () => {
    const follow = {'override-providers': false, 'use-cli-config': true};
    const all = ['claude', 'codex', 'zai'];
    for (const cliEnabled of [[], ['ghost'], null]) {
        const data = baseData(follow);
        data.cliEnabled = cliEnabled;
        assert.deepEqual(enabledProviderIds(data), all, JSON.stringify(cliEnabled));
    }
    const partial = baseData(follow);
    partial.cliEnabled = ['zai', 'ghost'];
    assert.deepEqual(enabledProviderIds(partial), ['zai']);
    // With an override the user's own (possibly empty) selection stands.
    const manual = baseData({providers: []});
    manual.cliEnabled = [];
    assert.deepEqual(enabledProviderIds(manual), []);
});

test('a preview never touches state.settings and an abandoned one leaves no trace', async () => {
    const log = installServer();
    hydrate(baseData());
    previewSetting('circle-radius', 31);
    assert.equal(state.settings['circle-radius'], 20);
    assert.equal(previewedSettings()['circle-radius'], 31);
    assert.equal(previewedSettings()['show-user-info'], true);
    // Pointercancel / re-render: the preview is dropped, nothing was saved.
    clearPreview('circle-radius');
    assert.equal(hasPreview('circle-radius'), false);
    assert.equal(previewedSettings(), state.settings);
    assert.equal(state.settings['circle-radius'], 20);
    assert.equal(log.started.length, 0);
    // Saving the original value afterwards is a plain save: the server value
    // is what rollback restores, not the abandoned drag.
    await saveSetting('circle-radius', 22);
    assert.equal(state.settings['circle-radius'], 22);
});

test('an abandoned preview does not change the next changed comparison', async () => {
    installServer();
    hydrate(baseData());
    previewSetting('circle-radius', 31);
    clearPreview('circle-radius');
    // saveChange only sends keys that differ from state.settings; with the
    // preview kept out of it, writing the unchanged value is a no-op ...
    const log = installServer();
    assert.equal(await saveChange({settings: {'circle-radius': 20}}), true);
    assert.equal(log.started.length, 0);
    // ... and the abandoned value (31) is a real change that is sent.
    assert.equal(await saveChange({settings: {'circle-radius': 31}}), true);
    assert.deepEqual(log.started.map(entry => entry.payload.value), [31]);
});

test('saving, hydrating or a failed save clears the preview of that key', async () => {
    installServer();
    hydrate(baseData());
    previewSetting('circle-radius', 31);
    previewSetting('show-user-info', false);
    await saveSetting('circle-radius', 31);
    assert.equal(hasPreview('circle-radius'), false);
    assert.equal(hasPreview('show-user-info'), true);
    hydrate(baseData());
    assert.equal(hasPreview('show-user-info'), false);

    installServer({fail: () => true});
    previewSetting('circle-radius', 28);
    await assert.rejects(saveSetting('circle-radius', 28), /rejected/);
    assert.equal(hasPreview('circle-radius'), false);
    assert.equal(state.settings['circle-radius'], 20);
    assert.equal(previewedSettings()['circle-radius'], 20);

    installServer();
    hydrate(baseData());
    previewSetting('layout-gap', 9);
    await saveChange({settings: {'layout-gap': 9}});
    assert.equal(hasPreview('layout-gap'), false);
});

const NOT_PERSISTED = {
    status: 500,
    body: {
        error: 'saved in dconf, but /c/config.toml could not be updated: read-only',
        code: 'config_not_persisted',
        persisted: false,
        configError: '/c/config.toml could not be updated: read-only',
    },
};

test('hydrate exposes the server configError and clears it when null', () => {
    hydrate({...baseData(), configError: '/c/config.toml could not be parsed: bad'});
    assert.equal(state.configError, '/c/config.toml could not be parsed: bad');
    hydrate({...baseData(), configError: null});
    assert.equal(state.configError, null);
    hydrate(baseData());
    assert.equal(state.configError, null);
});

test('a 500 that marks persistence failure keeps the saved value and surfaces the error', async () => {
    installServer({fail: () => NOT_PERSISTED});
    hydrate(baseData());
    const events = [];
    const offs = ['rollback', 'save-error', 'config-error'].map(type =>
        subscribe(type, detail => events.push([type, detail])));
    const toasts = [];
    const element = {classList: {toggle() {}, add() {}, remove() {}}, set textContent(v) { toasts.push(v); }};
    globalThis.document = {getElementById: id => (id === 'toast' ? element : null)};
    try {
        const value = await saveSetting('circle-radius', 30);
        assert.equal(value, 30);
        assert.equal(state.settings['circle-radius'], 30);
        assert.equal(state.configError, NOT_PERSISTED.body.configError);
        assert.deepEqual(events, [['config-error', {message: NOT_PERSISTED.body.configError}]]);
        assert.deepEqual(toasts, [NOT_PERSISTED.body.error]);
        // The next failure-free save leaves the confirmed value alone.
        installServer();
        await saveSetting('circle-radius', 31);
        assert.equal(state.settings['circle-radius'], 31);
    } finally {
        globalThis.document = {getElementById: () => null};
        offs.forEach(off => off());
    }
});

test('a plain 500 without the persistence marker still rolls back', async () => {
    installServer({fail: () => ({status: 500, body: {error: 'settings request failed'}})});
    hydrate(baseData());
    await assert.rejects(saveSetting('circle-radius', 30), /settings request failed/);
    assert.equal(state.settings['circle-radius'], 20);
    assert.equal(state.configError, null);
});

test('saveChange keeps unmirrored writes, still sends the layout and reports the error', async () => {
    const log = installServer({fail: entry => (entry.path === '/api/settings' ? NOT_PERSISTED : false)});
    hydrate(baseData());
    const events = [];
    const offs = ['rollback', 'config-error'].map(type => subscribe(type, () => events.push(type)));
    try {
        const layout = parseLayout('', ['claude', 'codex'], new Map(), {columns: 2, gaugeColumns: 2});
        const ok = await saveChange({settings: {'circle-radius': 33}, layout});
        assert.equal(ok, true);
        assert.deepEqual(log.started.map(entry => entry.path), ['/api/settings', '/api/layout']);
        assert.equal(state.settings['circle-radius'], 33);
        assert.equal(state.settings['layout-columns'], 2);
        assert.equal(state.configError, NOT_PERSISTED.body.configError);
        assert.deepEqual(events, ['config-error']);
    } finally {
        offs.forEach(off => off());
    }
});

test('a layout request answered config_not_persisted is not rolled back', async () => {
    installServer({fail: entry => (entry.path === '/api/layout' ? NOT_PERSISTED : false)});
    hydrate(baseData());
    const layout = parseLayout('', ['claude', 'codex'], new Map(), {columns: 2, gaugeColumns: 2});
    assert.equal(await saveChange({layout}), true);
    assert.equal(state.settings['layout-columns'], 2);
    assert.equal(state.configError, NOT_PERSISTED.body.configError);
});

test('a later state load clears the configError', async () => {
    installServer({serverState: {...baseData(), configError: null}});
    hydrate({...baseData(), configError: 'broken'});
    await store.loadState();
    assert.equal(state.configError, null);
});

// --- Popup width is the user's maximum (layout-columns) ---

const savedAt = columns => JSON.stringify({
    version: 1, columns,
    providers: [
        {id: 'claude', gaugeColumns: 2, order: ['5h', '7d'], col: 0, row: 0},
        {id: 'codex', gaugeColumns: 1, order: ['5h', '7d'], col: 2, row: 0},
    ],
});
const WIDTH_METRICS = ['claude:5h', 'claude:7d', 'codex:5h', 'codex:7d'];

test('the view always has the layout-columns width, whatever the saved layout says', () => {
    // Saved at 2 columns, maximum raised to 4.
    hydrate(baseData({'popup-layout': savedAt(2), 'layout-columns': 4, 'metric-options': WIDTH_METRICS}));
    assert.equal(state.layout.columns, 4);
    // The cards need no more than 3 columns here either; the maximum is what counts.
    hydrate(baseData({'popup-layout': savedAt(3), 'layout-columns': 3, 'metric-options': WIDTH_METRICS}));
    assert.equal(state.layout.columns, 3);
    assert.deepEqual(state.layout.providers.map(p => [p.id, p.col, p.row]),
        [['claude', 0, 0], ['codex', 2, 0]]);
});

test('lowering the maximum clamps wide cards and re-packs cards that no longer fit', () => {
    hydrate(baseData({'popup-layout': savedAt(5), 'layout-columns': 1, 'metric-options': WIDTH_METRICS}));
    assert.equal(state.layout.columns, 1);
    for (const card of state.layout.providers) {
        assert.equal(card.w, 1);
        assert.equal(card.gaugeColumns, 1);
        assert.equal(card.col, 0);
    }
    assert.notEqual(state.layout.providers[0].row, state.layout.providers[1].row);

    const metrics = store.metricMap();
    const fitted = store.fitLayoutToColumns(
        JSON.parse(savedAt(5)), metrics, 2);
    assert.equal(fitted.columns, 2);
    // Claude still fits where it was; Codex (col 2) is re-packed below it.
    const claude = fitted.providers.find(p => p.id === 'claude');
    const codex = fitted.providers.find(p => p.id === 'codex');
    assert.deepEqual([claude.col, claude.row, claude.w], [0, 0, 2]);
    assert.deepEqual([codex.col, codex.row], [0, 2]);
});

test('committing a layout never shrinks the width to fit the right-most card', async () => {
    const log = installServer();
    hydrate(baseData({'popup-layout': savedAt(3), 'metric-options': WIDTH_METRICS}));
    const next = store.fitLayoutToColumns(state.layout, store.metricMap(), state.settings['layout-columns']);
    await saveChange({settings: {'provider-order': ['claude', 'codex', 'zai']}, layout: next});
    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload;
    assert.equal(sent.layout.columns, 3);
    assert.equal(sent.settings['layout-columns'], 3);
    assert.equal(state.layout.columns, 3);
});

test('card drops extend the popup only when the card crosses its right edge', async () => {
    const log = installServer();
    hydrate(baseData({'popup-layout': savedAt(3), 'metric-options': WIDTH_METRICS}));
    assert.deepEqual(cardDropColumns(3, 1, 2, 0, 80), {col: 1, columns: 3});
    assert.deepEqual(cardDropColumns(3, 1, 2, -240, 80), {col: 0, columns: 3});
    assert.deepEqual(cardDropColumns(3, 1, 2, 500, 80), {col: 3, columns: 5});
    const {col, columns} = cardDropColumns(3, 0, 2, 158, 80);
    const layout = layoutModel.placeProvider({...state.layout, columns}, 'claude', col, 0, store.metricMap());
    await saveChange({layout});
    const sent = log.finished.find(entry => entry.path === '/api/layout').payload;
    assert.equal(sent.settings['layout-columns'], 4);
    assert.equal(sent.layout.providers.find(card => card.id === 'claude').col, 2);
});

test('undoing a width change keeps an empty popup-layout auto-fitting instead of freezing it', async () => {
    const log = installServer();
    hydrate(baseData({'metric-options': ['claude:a', 'claude:b', 'claude:c', 'claude:d']}));
    const metrics = store.metricMap();
    assert.equal(state.settings['popup-layout'], '');
    assert.equal(state.layout.columns, 3);
    assert.equal(state.layout.providers.find(p => p.id === 'claude').w, 3);

    const before = snapshot();

    // Widening to four columns auto-fits the four gauges without saving a layout.
    await store.saveLayoutColumns(4);
    assert.equal(state.settings['popup-layout'], '');
    assert.equal(state.layout.columns, 4);
    assert.equal(state.layout.providers.find(p => p.id === 'claude').w, 4);

    // Undo: the snapshot restores the width alone, keeping the auto-layout empty.
    const plan = restoreSnapshotChanges(before, metrics, state.settings['popup-layout']);
    assert.equal(plan.layout, null);
    assert.equal(plan.settings['layout-columns'], 3);
    await saveChange(plan);
    assert.equal(state.settings['popup-layout'], '');
    assert.equal(state.layout.columns, 3);
    assert.equal(state.layout.providers.find(p => p.id === 'claude').w, 3);

    // Widening again re-fits to four columns instead of staying frozen at three.
    await store.saveLayoutColumns(4);
    assert.equal(state.settings['popup-layout'], '');
    assert.equal(state.layout.columns, 4);
    assert.equal(state.layout.providers.find(p => p.id === 'claude').w, 4);
});

test('restoreSnapshotChanges writes a saved layout back in full', () => {
    hydrate(baseData({'popup-layout': savedAt(3), 'metric-options': WIDTH_METRICS}));
    const metrics = store.metricMap();
    const saved = snapshot();
    const plan = restoreSnapshotChanges(saved, metrics, state.settings['popup-layout']);
    assert.notEqual(plan.layout, null);
    assert.equal(plan.layout.columns, 3);
    assert.deepEqual(plan.settings, saved.settings);
});

test('restoring an empty snapshot after a layout was saved falls back to a full layout', () => {
    hydrate(baseData({'metric-options': ['claude:a', 'claude:b', 'claude:c', 'claude:d']}));
    const metrics = store.metricMap();
    const empty = snapshot();
    const plan = restoreSnapshotChanges(empty, metrics, '{"version":1,"columns":3,"providers":[]}');
    assert.notEqual(plan.layout, null, 'cannot clear popup-layout, so a full layout is restored');
    assert.equal(plan.layout.columns, 3);
});

test('a placeholder card dragged right keeps the column its widened span needs', () => {
    const spanAt = columns => layoutModel.providerGridSpan(
        {id: 'copilot', gaugeColumns: 1, order: []},
        layoutModel.PREVIEW_METRICS_UNAVAILABLE,
        columns).w;
    assert.equal(spanAt(1), 1);
    assert.equal(spanAt(2), 2);
    // No move: still one column at the left edge.
    assert.deepEqual(cardDropColumns(1, 0, spanAt, 0, 80), {col: 0, columns: 1});
    // One column right: the placeholder widens to two columns, so the grid
    // grows to three so the card can sit at column 1.
    const {col, columns} = cardDropColumns(1, 0, spanAt, 80, 80);
    assert.deepEqual({col, columns}, {col: 1, columns: 3});
    // Far right clamps to five columns.
    assert.deepEqual(cardDropColumns(1, 0, spanAt, 500, 80), {col: 3, columns: 5});
    // Dropping at that column lands the card at col 1 with span 2, not col 0.
    const metrics = new Map([['copilot', layoutModel.PREVIEW_METRICS_UNAVAILABLE]]);
    const dropped = layoutModel.placeProvider(
        {version: 1, columns, providers: [{id: 'copilot', gaugeColumns: 1, order: []}]},
        'copilot', col, 0, metrics);
    const card = dropped.providers.find(p => p.id === 'copilot');
    assert.deepEqual([card.col, card.w], [1, 2]);
    // A real one-gauge card keeps its fixed span and behaves as before.
    assert.deepEqual(cardDropColumns(1, 0, 1, 80, 80), {col: 1, columns: 2});
});

test('desktop expansion reserves one scaled column before the removal zone', () => {
    const workspace = {left: 0, right: 800, top: 0, bottom: 600};
    const tray = {left: 816, right: 1100, top: 0, bottom: 600};
    // Start near the right edge. Crossing the tray margin before the card
    // snaps must not briefly switch the drop action to removal.
    for (let x = 785; x <= 881; x++) {
        const drop = cardDropColumns(3, 2, 1, x - 785, 80);
        assert.equal(drop.columns, x < 825 ? 3 : 4);
        assert.equal(removalDropTarget(x, 300, tray, workspace, 3, 80), x > 880, `x=${x}`);
    }
    // A scaled 80px column at 75% leaves room to drag through the gap.
    assert.equal(removalDropTarget(844, 300, tray, workspace, 3, 60), false);
    assert.equal(removalDropTarget(860, 300, tray, workspace, 3, 60), false);
    assert.equal(removalDropTarget(861, 300, tray, workspace, 3, 60), true);
    // When the grid cannot expand, keep the normal tray margin.
    assert.equal(removalDropTarget(807, 300, tray, workspace, 5, 60), false);
    assert.equal(removalDropTarget(808, 300, tray, workspace, 5, 60), true);
    assert.equal(removalDropTarget(816, 300, tray, workspace, 5, 60), true);
});

test('a card dragged just past a full-width canvas extends instead of removing', () => {
    // The canvas fills the workspace: both right edges line up at x=800.
    const workspaceRect = {left: 0, right: 800, top: 0, bottom: 600};
    const trayRect = {left: 0, right: 800, top: 650, bottom: 750};
    assert.equal(removalDropTarget(400, 300, trayRect, workspaceRect, 3, 80), false, 'inside the canvas');
    assert.equal(removalDropTarget(830, 300, trayRect, workspaceRect, 3, 80), false, 'just past the right edge still extends');
    assert.equal(removalDropTarget(841, 300, trayRect, workspaceRect, 3, 80), true, 'past the 36px margin removes');
    assert.equal(removalDropTarget(400, 700, trayRect, workspaceRect, 3, 80), true, 'over the tray removes');
    assert.equal(removalDropTarget(400, 642, trayRect, workspaceRect, 3, 80), true, 'inside the tray margin removes');
});

test('saveLayoutColumns writes the repacked layout and the setting in one request', async () => {
    const log = installServer();
    hydrate(baseData({'popup-layout': savedAt(3), 'metric-options': WIDTH_METRICS}));
    await store.saveLayoutColumns(2);
    const layoutCalls = log.finished.filter(entry => entry.path === '/api/layout');
    assert.equal(layoutCalls.length, 1);
    assert.equal(log.finished.filter(entry => entry.path === '/api/settings').length, 0);
    const {layout, settings} = layoutCalls[0].payload;
    assert.equal(settings['layout-columns'], 2);
    assert.equal(layout.columns, 2);
    const codex = layout.providers.find(p => p.id === 'codex');
    assert.deepEqual([codex.col, codex.row], [0, 2]);
    assert.equal(state.settings['layout-columns'], 2);
    assert.equal(state.layout.columns, 2);

    // Raising it again widens the popup but leaves the repacked cards alone.
    await store.saveLayoutColumns(5);
    assert.equal(state.layout.columns, 5);
    assert.equal(JSON.parse(state.settings['popup-layout']).columns, 5);
});

test('saveLayoutColumns without a saved layout only writes the setting', async () => {
    const log = installServer();
    hydrate(baseData());
    await store.saveLayoutColumns(4);
    assert.deepEqual(log.finished.map(entry => entry.path), ['/api/settings']);
    assert.equal(state.layout.columns, 4);
    assert.equal(state.settings['layout-columns'], 4);
});

test('failed width saves invalidate undo even when the state reload fails', async () => {
    let finishReload;
    const reloading = new Promise(resolve => { finishReload = resolve; });
    const log = installServer({fail: () => true, stateFail: () => {
        finishReload();
        return true;
    }});
    hydrate(baseData());
    const history = createEditHistory();
    const before = snapshot();
    const saving = store.saveLayoutColumns(4);
    history.record(before, snapshot());
    assert.ok(history.canUndo);
    await assert.rejects(saving, /rejected/);
    assert.equal(log.finished[0].path, '/api/settings');
    assert.equal(state.layout.columns, 3);
    assert.equal(state.settings['popup-layout'], '');
    assert.ok(history.dropIfStale(snapshot()));
    assert.equal(history.canUndo, false);
    await reloading;
    assert.equal(log.stateReads, 1);
});

test('a failed saveLayoutColumns rolls the width and the layout back', async () => {
    installServer({fail: () => true});
    hydrate(baseData({'popup-layout': savedAt(3), 'metric-options': WIDTH_METRICS}));
    const before = state.settings['popup-layout'];
    await store.saveLayoutColumns(1);
    assert.equal(state.settings['layout-columns'], 3);
    assert.equal(state.settings['popup-layout'], before);
    assert.equal(state.layout.columns, 3);
});

// --- Codex cards are keyed by workspace ---

const {codexLayoutId} = layoutModel;
const WORKSPACES = [
    {id: 'ws-a', label: 'Business · a@example.com'},
    {id: 'ws b', label: 'Plus · b@example.com'},
];
const CODEX_ID_A = codexLayoutId('ws-a');
const CODEX_ID_B = codexLayoutId('ws b');

function workspaceData(extra = {}, workspaces = WORKSPACES) {
    const data = baseData({
        'metric-options': ['claude:5h', 'claude:7d', 'codex:5h', 'codex:7d'],
        ...extra,
    });
    data.providers = [
        {id: 'claude', title: 'Claude'}, {id: 'codex', title: 'Codex'}, {id: 'zai', title: 'Z.ai'},
    ];
    data.workspaces = workspaces;
    return data;
}

test('the view has one codex card per selected workspace, keyed by codexLayoutId', () => {
    assert.equal(CODEX_ID_B, 'codex:ws_b');
    hydrate(workspaceData());
    assert.deepEqual(store.enabledCardIds(), ['claude', CODEX_ID_A, CODEX_ID_B]);
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', CODEX_ID_A, CODEX_ID_B]);
    // Each workspace card carries the provider's gauges.
    assert.deepEqual(state.layout.providers[1].order, ['5h', '7d']);
    assert.deepEqual(state.layout.providers[2].order, ['5h', '7d']);
    assert.equal(store.cardInfo(CODEX_ID_A).title, 'Business · a@example.com');
    assert.equal(store.cardInfo(CODEX_ID_A).providerId, 'codex');
    // An explicit selection narrows it; an empty one means all.
    hydrate(workspaceData({'codex-workspaces': ['ws b']}));
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', CODEX_ID_B]);
    // A selection that matches nothing remembered still shows every workspace.
    hydrate(workspaceData({'codex-workspaces': ['gone']}));
    assert.deepEqual(store.enabledCardIds(), ['claude', CODEX_ID_A, CODEX_ID_B]);
});

test('without known workspaces codex stays the single bare card', () => {
    hydrate(workspaceData({}, []));
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', 'codex']);
    assert.deepEqual(store.layoutCards().map(card => card.id), ['claude', 'codex', 'zai']);
    assert.equal(store.cardInfo('codex').title, 'Codex');
});

test('the tray lists every workspace that is not on the grid', () => {
    hydrate(workspaceData({'codex-workspaces': ['ws-a']}));
    const active = new Set(state.layout.providers.map(p => p.id));
    assert.deepEqual(
        store.layoutCards().filter(card => !active.has(card.id)).map(card => card.id),
        [CODEX_ID_B, 'zai']);
});

test('a legacy bare codex entry seeds the first workspace card and is never saved twice', async () => {
    const saved = JSON.stringify({
        version: 1, columns: 3,
        providers: [
            {id: 'claude', gaugeColumns: 2, order: ['5h', '7d'], col: 0, row: 0},
            {id: 'codex', gaugeColumns: 1, order: ['7d', '5h'], col: 2, row: 0},
        ],
    });
    const log = installServer();
    hydrate(workspaceData({'popup-layout': saved}));
    const first = state.layout.providers.find(p => p.id === CODEX_ID_A);
    const second = state.layout.providers.find(p => p.id === CODEX_ID_B);
    assert.deepEqual(first.order, ['7d', '5h']);
    assert.equal(first.gaugeColumns, 1);
    assert.equal(first.col, 2);
    assert.deepEqual(second.order, ['5h', '7d']);
    assert.ok(!state.layout.providers.some(p => p.id === 'codex'));

    await saveChange({settings: {}, layout: state.layout});
    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload.layout;
    const ids = sent.providers.map(p => p.id);
    assert.deepEqual(ids.slice().sort(), ['claude', CODEX_ID_A, CODEX_ID_B].sort());
    assert.ok(!ids.includes('codex'), 'the bare entry is not persisted next to the workspace cards');
    assert.deepEqual(sent.providers.find(p => p.id === CODEX_ID_A).order, ['7d', '5h']);

    // A workspace that already has its own entry keeps it; the bare one is ignored.
    hydrate(workspaceData({'popup-layout': JSON.stringify({
        version: 1, columns: 3,
        providers: [
            {id: 'codex', gaugeColumns: 1, order: ['7d'], col: 0, row: 0},
            {id: CODEX_ID_A, gaugeColumns: 2, order: ['5h', '7d'], col: 1, row: 0},
        ],
    })}));
    assert.deepEqual(state.layout.providers.find(p => p.id === CODEX_ID_A).order, ['5h', '7d']);
    assert.ok(!state.layout.providers.some(p => p.id === 'codex'));
});

const BARE_SAVED = JSON.stringify({
    version: 1, columns: 3,
    providers: [
        {id: 'claude', gaugeColumns: 2, order: ['5h', '7d'], col: 0, row: 0},
        {id: 'codex', gaugeColumns: 1, order: ['7d', '5h'], col: 2, row: 0},
    ],
});

function lastSentLayout(log) {
    return log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload.layout;
}

test('the first remembered workspace owns the bare codex entry even when only another is selected', async () => {
    assert.equal(store.legacyCodexCardId(), CODEX_ID_A);
    const log = installServer();
    hydrate(workspaceData({'popup-layout': BARE_SAVED, 'codex-workspaces': ['ws b']}));
    assert.equal(store.legacyCodexCardId(), CODEX_ID_A);
    assert.deepEqual(store.enabledCardIds(), ['claude', CODEX_ID_B]);
    // B is not the first remembered workspace: default placement, default order.
    const b = state.layout.providers.find(p => p.id === CODEX_ID_B);
    assert.deepEqual(b.order, ['5h', '7d']);
    assert.notEqual(b.gaugeColumns, 1);
    assert.ok(!state.layout.providers.some(p => p.id === 'codex' || p.id === CODEX_ID_A));

    // A is not in the view, so the bare entry is persisted untouched, not under B.
    await saveChange({settings: {}, layout: state.layout});
    const sent = lastSentLayout(log);
    const ids = sent.providers.map(p => p.id);
    assert.deepEqual(ids.slice().sort(), ['claude', 'codex', CODEX_ID_B].sort());
    const bare = sent.providers.find(p => p.id === 'codex');
    assert.deepEqual(bare.order, ['7d', '5h']);
    assert.equal(bare.gaugeColumns, 1);
    assert.equal(bare.col, 2);
    assert.deepEqual(sent.providers.find(p => p.id === CODEX_ID_B).order, ['5h', '7d']);
});

test('selecting the first remembered workspace later hands it the preserved bare entry once', async () => {
    const log = installServer();
    hydrate(workspaceData({'popup-layout': BARE_SAVED, 'codex-workspaces': ['ws b']}));
    await saveChange({settings: {}, layout: state.layout});

    // Select every workspace again: A takes the bare entry, B keeps its own.
    await saveChange({settings: {'codex-workspaces': []}, layout: null});
    const a = state.layout.providers.find(p => p.id === CODEX_ID_A);
    assert.deepEqual(a.order, ['7d', '5h']);
    assert.equal(a.gaugeColumns, 1);
    assert.equal(a.col, 2);
    assert.deepEqual(state.layout.providers.find(p => p.id === CODEX_ID_B).order, ['5h', '7d']);

    await saveChange({settings: {}, layout: state.layout});
    const ids = lastSentLayout(log).providers.map(p => p.id);
    assert.deepEqual(ids.slice().sort(), ['claude', CODEX_ID_A, CODEX_ID_B].sort());
    assert.ok(!ids.includes('codex'), 'the bare entry is persisted under one id only');
});

test('addProviderEntry seeds only the first remembered workspace from the bare entry', () => {
    hydrate(workspaceData({'popup-layout': BARE_SAVED, 'codex-workspaces': ['ws b']}));
    const known = ['claude', 'codex', 'zai'];
    const add = id => store.addProviderEntry(
        state.layout, id, BARE_SAVED, store.metricMap(), known, store.legacyCodexCardId())
        .providers.find(p => p.id === id);
    const a = add(CODEX_ID_A);
    assert.deepEqual(a.order, ['7d', '5h']);
    assert.equal(a.gaugeColumns, 1);
    assert.equal(a.id, CODEX_ID_A);
    const other = store.addProviderEntry(
        state.layout, 'codex:other', BARE_SAVED, store.metricMap(), known, store.legacyCodexCardId())
        .providers.find(p => p.id === 'codex:other');
    assert.equal(other.gaugeColumns, 3);
    assert.ok(!('col' in other));
});

test('a migrated layout (entry already codex:A, bare gone) is left alone whatever is selected', async () => {
    const migrated = JSON.stringify({
        version: 1, columns: 3,
        providers: [
            {id: 'claude', gaugeColumns: 2, order: ['5h', '7d'], col: 0, row: 0},
            {id: CODEX_ID_A, gaugeColumns: 1, order: ['7d', '5h'], col: 2, row: 0},
        ],
    });
    const log = installServer();
    hydrate(workspaceData({'popup-layout': migrated, 'codex-workspaces': ['ws b']}));
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', CODEX_ID_B]);
    assert.deepEqual(state.layout.providers.find(p => p.id === CODEX_ID_B).order, ['5h', '7d']);
    await saveChange({settings: {}, layout: state.layout});
    const sent = lastSentLayout(log);
    assert.deepEqual(sent.providers.map(p => p.id).sort(), ['claude', CODEX_ID_A, CODEX_ID_B].sort());
    const a = sent.providers.find(p => p.id === CODEX_ID_A);
    assert.deepEqual(a.order, ['7d', '5h']);
    assert.equal(a.col, 2);

    hydrate(workspaceData({'popup-layout': migrated}));
    assert.deepEqual(state.layout.providers.find(p => p.id === CODEX_ID_A).order, ['7d', '5h']);
    assert.ok(!state.layout.providers.some(p => p.id === 'codex'));
});

test('the bare entry follows the remembered order, not the selection order', () => {
    const reversed = [WORKSPACES[1], WORKSPACES[0]];
    hydrate(workspaceData({'popup-layout': BARE_SAVED}, reversed));
    assert.equal(store.legacyCodexCardId(), CODEX_ID_B);
    assert.deepEqual(state.layout.providers.find(p => p.id === CODEX_ID_B).order, ['7d', '5h']);
    assert.deepEqual(state.layout.providers.find(p => p.id === CODEX_ID_A).order, ['5h', '7d']);
    hydrate(workspaceData({}, []));
    assert.equal(store.legacyCodexCardId(), null);
});

test('the bare codex entry survives while no workspace card is shown', async () => {
    const saved = JSON.stringify({
        version: 1, columns: 3,
        providers: [{id: 'codex', gaugeColumns: 1, order: ['5h'], col: 0, row: 0}],
    });
    const log = installServer();
    hydrate(workspaceData({'popup-layout': saved, providers: ['claude'], 'provider-order': ['claude', 'codex', 'zai']}));
    await saveChange({settings: {}, layout: state.layout});
    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload.layout;
    assert.ok(sent.providers.some(p => p.id === 'codex'));
});

test('a workspace that is not selected keeps its saved entry like a disabled provider', async () => {
    const saved = JSON.stringify({
        version: 1, columns: 3,
        providers: [
            {id: CODEX_ID_A, gaugeColumns: 2, order: ['5h', '7d'], col: 0, row: 0},
            {id: CODEX_ID_B, gaugeColumns: 1, order: ['7d', '5h'], col: 1, row: 2},
        ],
    });
    const log = installServer();
    hydrate(workspaceData({'popup-layout': saved, 'codex-workspaces': ['ws-a']}));
    assert.deepEqual(state.layout.providers.map(p => p.id).filter(id => id.startsWith('codex')), [CODEX_ID_A]);
    await saveChange({settings: {}, layout: state.layout});
    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload.layout;
    const kept = sent.providers.find(p => p.id === CODEX_ID_B);
    assert.ok(kept);
    assert.deepEqual(kept.order, ['7d', '5h']);
    assert.deepEqual([kept.col, kept.row], [1, 2]);
});

test('removing and re-adding workspace cards goes through codex-workspaces', async () => {
    const log = installServer();
    hydrate(workspaceData({
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: 'claude', gaugeColumns: 2, order: ['5h', '7d'], col: 0, row: 0},
                {id: CODEX_ID_A, gaugeColumns: 2, order: ['5h', '7d'], col: 0, row: 1},
                {id: CODEX_ID_B, gaugeColumns: 1, order: ['7d', '5h'], col: 2, row: 0},
            ],
        }),
    }));
    const known = ['claude', 'codex', 'zai'];
    const remove = async id => {
        const nextIds = state.layout.providers.map(p => p.id).filter(item => item !== id);
        await saveChange({
            settings: store.cardSelectionSettings(nextIds),
            layout: layoutModel.removeProvider(state.layout, id),
        });
    };

    // Dropping one workspace selects the others, like the Providers page toggle.
    await remove(CODEX_ID_B);
    assert.deepEqual(state.settings['codex-workspaces'], ['ws-a']);
    assert.ok(state.settings.providers.includes('codex'));
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', CODEX_ID_A]);
    // With a layout, the selection rides in the single /api/layout write.
    assert.ok(!log.finished.some(entry => entry.path === '/api/settings'));
    assert.deepEqual(log.finished.at(-1).payload.settings['codex-workspaces'], ['ws-a']);

    // Re-adding it restores its saved arrangement and selects everything again.
    const addBack = async id => {
        const nextIds = [...state.layout.providers.map(p => p.id), id];
        const seeded = store.addProviderEntry(
            state.layout, id, state.settings['popup-layout'], store.metricMap(), known);
        await saveChange({
            settings: store.cardSelectionSettings(nextIds),
            layout: layoutModel.packLayout(seeded, store.metricMap(), {columns: state.layout.columns}),
        });
    };
    await addBack(CODEX_ID_B);
    assert.deepEqual(state.settings['codex-workspaces'], []);
    const b = state.layout.providers.find(p => p.id === CODEX_ID_B);
    assert.deepEqual(b.order, ['7d', '5h']);
    assert.equal(b.gaugeColumns, 1);
    const persisted = JSON.parse(state.settings['popup-layout']);
    assert.equal(persisted.providers.filter(p => p.id === CODEX_ID_B).length, 1);

    // Removing every workspace card turns Codex off and leaves the selection alone.
    await remove(CODEX_ID_A);
    await remove(CODEX_ID_B);
    assert.ok(!state.settings.providers.includes('codex'));
    assert.deepEqual(state.settings['codex-workspaces'], ['ws b']);
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude']);

    // Adding one workspace card back to a disabled Codex selects just that workspace.
    await addBack(CODEX_ID_A);
    assert.deepEqual(state.settings['codex-workspaces'], ['ws-a']);
    assert.ok(state.settings.providers.includes('codex'));
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', CODEX_ID_A]);
});

test('workspace cards keep the provider order and every saved id persistable', () => {
    hydrate(workspaceData({'provider-order': ['codex', 'claude', 'zai']}));
    assert.deepEqual(store.enabledCardIds(), [CODEX_ID_A, CODEX_ID_B, 'claude']);
    const view = {version: 1, columns: 3, providers: []};
    const raw = JSON.stringify({providers: [
        {id: CODEX_ID_A, gaugeColumns: 1, order: []},
        {id: codexLayoutId('x'.repeat(100)), gaugeColumns: 1, order: []},
        {id: codexLayoutId(''), gaugeColumns: 1, order: []},
    ]});
    const merged = store.mergeDisabledProviders(view, raw, ['claude', 'codex']);
    assert.equal(merged.providers.length, 3);
});

test('a disabled provider keeps a saved row up to MAX_LAYOUT_ROW', async () => {
    const saved = JSON.stringify({
        version: 1, columns: 1,
        providers: [{id: 'codex:ws-9', gaugeColumns: 1, order: ['5h'], col: 0, row: layoutModel.MAX_LAYOUT_ROW}],
    });
    const log = installServer();
    hydrate(baseData({'popup-layout': saved}));
    await saveChange({settings: {}, layout: state.layout});

    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1);
    const entry = sent.payload.layout.providers.find(p => p.id === 'codex:ws-9');
    assert.equal(entry?.row, layoutModel.MAX_LAYOUT_ROW);
});

test('a failed save of a key that was never saved removes it instead of storing undefined', async () => {
    installServer({fail: () => true});
    hydrate(baseData());
    assert.ok(!('brand-new-key' in state.settings));
    await assert.rejects(saveSetting('brand-new-key', 7), /rejected/);
    assert.ok(!('brand-new-key' in state.settings));
    assert.equal(state.settings['brand-new-key'], undefined);
});

test('the popup and the settings page apply layout-columns to a saved layout identically', () => {
    const ids = ['a', 'b', 'c'];
    const available = new Map(ids.map(id => [id, ['x']]));
    const raw = JSON.stringify({columns: 3, providers: [
        {id: 'a', gaugeColumns: 1, order: ['x'], col: 0, row: 0},
        {id: 'b', gaugeColumns: 1, order: ['x'], col: 2, row: 0},
    ]});
    for (const columns of [1, 2, 3, 4, 5]) {
        const options = {columns, gaugeColumns: columns};
        const adapted = store.adaptSavedLayout(raw, {cardIds: ids, columns, metrics: available});
        const page = parseLayout(adapted, ids, available, options);
        assert.equal(page.columns, columns);
        assert.deepEqual(parseLayoutAtColumns(raw, ids, available, options), page, `columns ${columns}`);
    }
});

test('a saved or imported layout ignores retired Gemini gauges before the first fetch', () => {
    const ids = ['gemini', 'claude'];
    const raw = JSON.stringify({columns: 3, providers: [
        {id: 'gemini', gaugeColumns: 2, order: ['Argon 7d', 'Gemini 7d'], col: 0, row: 0},
        {id: 'claude', order: ['Argon 7d'], col: 1, row: 0},
    ]});
    const metrics = new Map();
    const options = {enabledIds: ids, cardIds: ids, knownProviderIds: ids, columns: 3, metrics};
    const saved = JSON.parse(store.adaptSavedLayout(raw, options));
    const imported = store.planLayoutImport(raw, options);

    for (const layout of [saved, imported.layout]) {
        assert.deepEqual(layout.providers.map(({id, order}) => [id, order]), [
            ['gemini', ['Gemini 7d']], ['claude', ['Argon 7d']],
        ]);
    }
});

// ---- save indicator ----

test('saveStatusView: a successful save shows Saving then Saved', () => {
    const {saveStatusView} = store;
    assert.equal(saveStatusView({saving: true, count: 1}).kind, 'saving');
    assert.equal(saveStatusView({saving: true, count: 1}).text, 'Saving…');
    assert.deepEqual(saveStatusView({saving: false, count: 0, saved: true}), {kind: 'saved', text: 'Saved'});
});

test('saveStatusView: a failed save clears Saving instead of leaving it', () => {
    const {saveStatusView} = store;
    assert.deepEqual(saveStatusView({saving: false, count: 0}), {kind: 'idle', text: ''});
});

test('saveStatusView: overlapping saves stay Saving until the last one ends', () => {
    const {saveStatusView} = store;
    const kinds = [
        {saving: true, count: 1},
        {saving: true, count: 2},
        {saving: true, count: 1},
        {saving: false, count: 0, saved: true},
    ].map(detail => saveStatusView(detail).kind);
    assert.deepEqual(kinds, ['saving', 'saving', 'saving', 'saved']);
});

test('the emitted save-status events drive the indicator through ok, failed and overlapping saves', async () => {
    installServer({delay: entry => (entry.payload.key === 'slow' ? 30 : 0), fail: entry => entry.payload.key === 'bad'});
    hydrate(baseData());
    const views = [];
    const off = subscribe('save-status', detail => views.push(store.saveStatusView(detail).kind));
    try {
        await saveSetting('circle-radius', 21);
        assert.deepEqual(views, ['saving', 'saved']);
        views.length = 0;
        await saveSetting('bad', 1).catch(() => {});
        assert.deepEqual(views, ['saving', 'idle']);
        views.length = 0;
        // The first save finishes while the second is still in flight: the
        // indicator must keep saying Saving, never Saved.
        await Promise.all([saveSetting('slow', 1), saveSetting('circle-radius', 22)]);
        assert.equal(views.at(-1), 'saved');
        assert.deepEqual(views.slice(0, -1).filter(kind => kind !== 'saving'), []);
    } finally {
        off();
    }
    await sleep(20);
});

// ---- loadState vs queued writes ----

test('loadState waits for a queued slow write and keeps the new value', async () => {
    const serverState = baseData({'circle-radius': 20});
    const log = installServer({delay: () => 40, serverState});
    // The scripted server does not apply writes itself; make it do so when
    // a request finishes, like the real one.
    const inner = globalThis.fetch;
    globalThis.fetch = async (path, init) => {
        const response = await inner(path, init);
        if (path === '/api/settings' && response.ok) {
            const {key, value} = JSON.parse(init.body);
            serverState.settings[key] = value;
        }
        return response;
    };
    hydrate(baseData({'circle-radius': 20}));
    const saving = saveSetting('circle-radius', 33);
    saving.catch(() => {});
    await store.loadState();
    assert.equal(log.finished.length, 1, 'the write finished before the state was read');
    assert.equal(state.settings['circle-radius'], 33);
    await saving;
});

test('loadState fetches again when a write started during the fetch', async () => {
    const serverState = baseData({'circle-radius': 20});
    const log = installServer({serverState, stateDelay: 30});
    const inner = globalThis.fetch;
    globalThis.fetch = async (path, init) => {
        const response = await inner(path, init);
        if (path === '/api/settings' && response.ok) {
            const {key, value} = JSON.parse(init.body);
            serverState.settings[key] = value;
        }
        return response;
    };
    hydrate(baseData({'circle-radius': 20}));
    const loading = store.loadState();
    await sleep(5);
    // The snapshot being fetched was taken before this write.
    const saving = saveSetting('circle-radius', 44);
    await Promise.all([loading, saving]);
    assert.equal(log.stateReads, 2);
    assert.equal(state.settings['circle-radius'], 44);
});

// ---- pruning of saved workspace entries and the server's entry cap

const savedEntries = ids => JSON.stringify({
    version: 1, columns: 3,
    providers: ids.map(id => ({id, gaugeColumns: 2, order: ['5h']})),
});

test('mergeDisabledProviders prunes codex:<id> entries of workspaces no longer remembered', () => {
    const view = {version: 1, columns: 3, providers: [{id: 'claude', gaugeColumns: 3, order: []}]};
    const raw = savedEntries(['codex:old-1', 'codex:ws-a', 'codex:old-2', 'zai', 'codex']);
    const merged = store.mergeDisabledProviders(
        view, raw, ['claude', 'codex', 'zai'], null, ['ws-a']);
    // Remembered workspace, disabled provider and the bare legacy entry stay.
    assert.deepEqual(merged.providers.map(p => p.id), ['claude', 'codex:ws-a', 'zai', 'codex']);
    // Without a remembered list nothing is pruned (it may be unreadable).
    for (const none of [null, []]) {
        const kept = store.mergeDisabledProviders(
            view, raw, ['claude', 'codex', 'zai'], null, none);
        assert.equal(kept.providers.length, 6);
    }
});

test('a remembered workspace that is not shown or is failing keeps its saved slot', async () => {
    const saved = savedEntries([CODEX_ID_A, CODEX_ID_B, 'codex:stale']);
    const log = installServer();
    // Only workspace A is selected (so B has no card in the view).
    hydrate(workspaceData({'popup-layout': saved, 'codex-workspaces': ['ws-a']}));
    await saveChange({settings: {}, layout: state.layout});
    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1);
    const ids = sent.payload.layout.providers.map(p => p.id);
    assert.ok(ids.includes(CODEX_ID_A));
    assert.ok(ids.includes(CODEX_ID_B), 'remembered but unselected workspace keeps its slot');
    assert.ok(!ids.includes('codex:stale'), 'a workspace nobody remembers is pruned');
    assert.equal(state.settings['popup-layout'], JSON.stringify(sent.payload.layout));
});

test('saved entries never exceed the server cap; unwanted ones go first', () => {
    assert.equal(store.MAX_SAVED_LAYOUT_ENTRIES, 100);
    const view = {version: 1, columns: 3, providers: [{id: 'claude', gaugeColumns: 3, order: []}]};
    // No remembered list, so nothing is pruned by age: 150 unknown workspaces
    // plus the disabled zai entry saved last.
    const ids = [...Array.from({length: 150}, (_, i) => `codex:w${i}`), 'zai'];
    const merged = store.mergeDisabledProviders(
        view, savedEntries(ids), ['claude', 'codex', 'zai']);
    assert.equal(merged.providers.length, 100);
    assert.ok(merged.providers.some(p => p.id === 'zai'), 'a known provider is kept');
    assert.ok(merged.providers.some(p => p.id === 'codex:w0'), 'earliest saved slots survive');
    assert.ok(!merged.providers.some(p => p.id === 'codex:w149'));
    // Even with every workspace remembered the total stays within the cap.
    const remembered = Array.from({length: 120}, (_, i) => `r${i}`);
    const capped = store.mergeDisabledProviders(
        view, savedEntries(remembered.map(id => codexLayoutId(id))), ['claude', 'codex'],
        null, remembered);
    assert.equal(capped.providers.length, 100);
    assert.equal(capped.providers[1].id, codexLayoutId('r0'));
});

test('a rotating workspace list cannot grow popup-layout past the cap', async () => {
    const log = installServer();
    hydrate(workspaceData({'popup-layout': savedEntries(
        Array.from({length: 99}, (_, i) => `codex:gone${i}`))}));
    await saveChange({settings: {}, layout: state.layout});
    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1);
    assert.ok(sent.payload.layout.providers.length <= 100);
    assert.ok(sent.payload.layout.providers.every(p => !p.id.startsWith('codex:gone')));
});

test('a threshold edit that moves its sibling is one /api/settings/batch request', async () => {
    const {constrainThresholdEdit} = await import('../gnome-shell-extension/meter-layout.js');
    const log = installServer();
    hydrate(baseData({'warning-threshold': 40, 'critical-threshold': 20}));
    const edits = constrainThresholdEdit('warning-threshold', 10, state.settings);
    assert.deepEqual(edits, {'warning-threshold': 10, 'critical-threshold': 9});
    assert.equal(await saveChange({settings: edits}), true);
    assert.deepEqual(log.finished.map(entry => entry.path), ['/api/settings/batch']);
    assert.deepEqual(log.finished[0].payload.settings, edits);
});

test('beginDragWithPendingTitlesIn flushes and blurs the focused label field', () => {
    // startCardDrag and its siblings preventDefault on pointerdown, which
    // suppresses focus transfer; the flush must run before the interaction
    // rebuilds the panel, or the typed label is silently lost.
    const beginDragWithPendingTitles = flush =>
        beginDragWithPendingTitlesIn(document, flush);
    let blurCount = 0;
    let flushed = null;
    const focused = {
        classList: {contains: name => name === 'card-title-input'},
        blur: () => blurCount += 1,
    };
    document.activeElement = focused;
    const flushCardTitles = () => { flushed = 'flushed'; };
    beginDragWithPendingTitles(flushCardTitles);
    assert.equal(flushed, 'flushed');
    assert.equal(blurCount, 1);
    // A focused element outside the label fields is left alone.
    document.activeElement = {classList: {contains: () => false}, blur: () => blurCount += 10};
    beginDragWithPendingTitles(flushCardTitles);
    assert.equal(blurCount, 1);
    document.activeElement = undefined;
});

test('every drag start flushes pending labels and the label field keeps full width', () => {
    const editorSource = readFileSync(
        new URL('../gnome-shell-extension/web-settings/layout-editor.js', import.meta.url), 'utf8');
    const cssSource = readFileSync(
        new URL('../gnome-shell-extension/web-settings/settings.css', import.meta.url), 'utf8');
    // All six pointerdown handlers that rebuild or replace the panel flush the
    // label fields first: preventingDefault on pointerdown suppresses focus
    // transfer, so the field would neither blur nor fire change on its own.
    const handlers = ['grip', 'startCardDrag', 'startCardResize', 'startGaugeDrag',
        'startTrayProviderDrag', 'startTrayGaugeDrag'];
    for (const handler of handlers) {
        const start = editorSource.indexOf(`const ${handler} = `) >= 0
            ? editorSource.indexOf(`const ${handler} = `)
            : editorSource.indexOf(`${handler}.addEventListener('pointerdown'`);
        assert.ok(start >= 0, handler);
        const body = editorSource.slice(start, start + 900);
        assert.match(body, /beginDragWithPendingTitles\(\)/, handler);
    }
    // input[type="text"] caps width at 320px with a higher-specificity
    // selector; the label field must out-specify it to fill the tray column.
    assert.match(cssSource, /\.card-title-row input\.card-title-input \{[^}]*width: 100%/);
});

test('export applies a label that is still being typed', () => {
    const layout = {
        version: 1, columns: 3,
        providers: [{id: 'claude', gaugeColumns: 1, order: ['5h']}],
    };
    const exported = layoutExportJson(layout, [
        {id: 'claude', title: 'Typed before blur'},
        {id: 'codex', title: 'not in this layout'},
    ]);
    assert.equal(JSON.parse(exported).providers.find(provider => provider.id === 'claude').title,
        'Typed before blur');
    assert.ok(!('title' in layout.providers[0]), 'the editor layout is not mutated');
    // An emptied field exports the derived label, exactly like a commit.
    const cleared = JSON.parse(layoutExportJson(layout, [{id: 'claude', title: '   '}]));
    assert.ok(!('title' in cleared.providers[0]));
});

test('Escape restores the latest committed label and cancels without a save', () => {
    const base = {
        version: 1, columns: 3,
        providers: [{id: 'claude', gaugeColumns: 1, order: ['5h']}],
    };
    // Work was committed without a re-render, so the field still holds the
    // value it captured when it was rendered (which was empty).
    const saved = layoutModel.setProviderTitle(base, 'claude', 'Work');
    assert.equal(committedCardTitle(saved, 'claude'), 'Work');

    const cancel = cardTitleEdit(saved, 'claude', committedCardTitle(saved, 'claude'));
    assert.equal(cancel.title, 'Work');
    assert.equal(cancel.changed, false);
    assert.equal(cancel.layout, null, 'a cancelled edit commits nothing');

    const edit = cardTitleEdit(saved, 'claude', 'Unfinished');
    assert.equal(edit.changed, true);
    assert.equal(committedCardTitle(edit.layout, 'claude'), 'Unfinished');
});

test('IME composition keys commit nothing, and the completed text blur writes once', () => {
    // An IME uses Enter and Escape to confirm or cancel its own composition;
    // the field must not react to them, whatever key they carry.
    assert.equal(cardTitleKeyAction({key: 'Enter', isComposing: true}), null);
    assert.equal(cardTitleKeyAction({key: 'Escape', isComposing: true, keyCode: 0}), null);
    assert.equal(cardTitleKeyAction({key: 'Enter', isComposing: false, keyCode: 229}), null);
    assert.equal(cardTitleKeyAction({key: 'Enter', isComposing: false}), 'commit');
    assert.equal(cardTitleKeyAction({key: 'Escape', isComposing: false}), 'cancel');
    assert.equal(cardTitleKeyAction({key: 'a', isComposing: false}), null);

    // Reproduction of the reported sequence: 你 is saved, the user composes
    // 'ni', presses Enter (ignored) and Escape (ignored), then completes the
    // composition.  The ordinary blur then sees the text is unchanged from the
    // saved label and writes nothing.
    const base = {
        version: 1, columns: 3,
        providers: [{id: 'claude', gaugeColumns: 1, order: ['5h']}],
    };
    const saved = layoutModel.setProviderTitle(base, 'claude', '\u4f60');
    const blur = cardTitleEdit(saved, 'claude', '\u4f60');
    assert.equal(blur.changed, false);
    assert.equal(blur.layout, null, 'a completed composition equal to the saved label saves nothing');

    // A completed composition that does change the text commits once on blur.
    const changed = cardTitleEdit(saved, 'claude', '\u4f60\u4f60');
    assert.equal(changed.changed, true);
    assert.equal(committedCardTitle(changed.layout, 'claude'), '\u4f60\u4f60');
});

test('planLayoutImport applies positions only and never selects providers', () => {
    const metrics = new Map();
    const base = {
        enabledIds: ['claude', 'codex', 'copilot'],
        cardIds: ['claude', 'codex', 'copilot', 'zai'],
        knownProviderIds: ['claude', 'codex', 'copilot', 'zai'],
        columns: 3,
        metrics,
    };
    // A partial layout (exported before copilot was added): copilot stays and is packed.
    const file = JSON.stringify({version: 1, columns: 3, providers: [
        {id: 'codex', col: 0, row: 0, order: []},
        {id: 'claude', col: 1, row: 0, order: []},
    ]});
    const plan = store.planLayoutImport(file, base);
    assert.equal(plan.error, undefined);
    assert.deepEqual(plan.layout.providers.map(p => p.id).sort(), ['claude', 'codex', 'copilot']);
    assert.equal(plan.repacked, 1);
    const at = id => plan.layout.providers.find(p => p.id === id);
    assert.deepEqual([at('codex').col, at('codex').row], [0, 0]);
    assert.deepEqual([at('claude').col, at('claude').row], [1, 0]);
    assert.ok(Number.isInteger(at('copilot').col) && Number.isInteger(at('copilot').row));
    // It is a layout only: no selection settings come out of the plan.
    assert.deepEqual(Object.keys(plan).sort(), ['layout', 'repacked']);
    // A card in the file that is not enabled (zai) is ignored, not enabled.
    const withDisabled = store.planLayoutImport(JSON.stringify({providers: [
        {id: 'zai', col: 0, row: 0}, {id: 'claude', col: 2, row: 0},
    ]}), base);
    assert.ok(!withDisabled.layout.providers.some(p => p.id === 'zai'));
});

test('a partial import keeps current labels and gauge state for cards it omits', () => {
    const metrics = new Map([['claude', ['5h', '7d']], ['codex', ['5h', '7d']]]);
    const currentLayout = {version: 1, columns: 3, providers: [
        {id: 'claude', gaugeColumns: 1, order: ['7d'], col: 2, row: 3, title: 'Claude work'},
        {id: 'codex', gaugeColumns: 2, order: ['5h', '7d'], title: 'Codex work'},
    ]};
    const options = {
        enabledIds: ['claude', 'codex'], cardIds: ['claude', 'codex'],
        knownProviderIds: ['claude', 'codex'], columns: 3, metrics, currentLayout,
    };
    const file = JSON.stringify({version: 1, columns: 3, providers: [
        {id: 'codex', col: 0, row: 0, gaugeColumns: 2, order: ['7d', '5h']},
    ]});
    const plan = store.planLayoutImport(file, options);
    const at = id => plan.layout.providers.find(provider => provider.id === id);
    // Claude is not in the file at all: its label, width and order survive.
    assert.equal(at('claude').title, 'Claude work');
    assert.equal(at('claude').gaugeColumns, 1);
    assert.deepEqual(at('claude').order, ['7d', '5h']);
    // Codex is in the file without a title: the file order wins, the label stays.
    assert.equal(at('codex').title, 'Codex work');
    assert.deepEqual(at('codex').order, ['7d', '5h']);
    // An unlisted card drops its parse-time coordinates (parseLayout already
    // packed it once at its default shape), so the packer places it by the
    // restored shape instead of pinning it to a stale cell.
    assert.deepEqual([at('claude').col, at('claude').row], [2, 0]);
    // A title that the file does carry wins over the current one.
    const titled = store.planLayoutImport(JSON.stringify({providers: [
        {id: 'codex', col: 0, row: 0, gaugeColumns: 2, order: ['5h', '7d'], title: 'Imported'},
    ]}), options);
    assert.equal(titled.layout.providers.find(provider => provider.id === 'codex').title, 'Imported');
    // An explicit empty title is a request to clear the override, while an
    // omitted title keeps it.  Whitespace behaves like empty.
    for (const title of ['', '   ']) {
        const cleared = store.planLayoutImport(JSON.stringify({providers: [
            {id: 'codex', col: 0, row: 0, gaugeColumns: 2, order: ['5h', '7d'], title},
        ]}), options);
        const codex = cleared.layout.providers.find(provider => provider.id === 'codex');
        assert.ok(!('title' in codex), `explicit ${JSON.stringify(title)} clears the label`);
    }
});

test('planLayoutImport rejects files that are not layouts, without a layout', () => {
    const options = {
        enabledIds: ['claude'], cardIds: ['claude'], knownProviderIds: ['claude', 'codex'],
        columns: 3,
    };
    const bad = [
        'not json', '[]', '[{"id":"claude"}]', 'null', '42', '{}',
        '{"providers":"claude"}', '{"providers":[]}', '{"providers":[null,7,{"id":3}]}',
        '{"providers":[{"id":"mystery"}]}',
        '{"providers":[{"id":"codex"}]}', // known, but not shown in the popup
    ];
    for (const text of bad) {
        const plan = store.planLayoutImport(text, options);
        assert.equal(typeof plan.error, 'string', text);
        assert.equal(plan.layout, undefined, text);
    }
    // A per-workspace card id of a known provider is accepted.
    const ok = store.planLayoutImport('{"providers":[{"id":"codex:w1","col":0,"row":0}]}', {
        ...options, enabledIds: ['codex:w1'], cardIds: ['codex:w1'],
    });
    assert.equal(ok.error, undefined);
});

test('remembered balance gauges keep their captions and render text without a reset', async t => {
    const {previewGrid, sampleGaugeContent} = await import('../gnome-shell-extension/web-settings/gauge-preview.js');
    const {textMetricCellHeight} = await import('../gnome-shell-extension/meter-layout.js');
    const labels = {deepseek: 'USD', openrouter: 'Credits', moonshot: 'CNY', zen: 'Balance'};
    const data = baseData({
        providers: [...Object.keys(labels), 'claude', 'codex', 'zai'],
        'metric-options': [...Object.entries(labels).map(([id, label]) => `${id}:${label}`),
            'claude:5h', 'claude:7d', 'codex:5h'],
        'hidden-metrics': ['codex:5h'],
        'show-reset-when-full-global': true,
    });
    data.providers.push(...Object.keys(labels).map(id => ({id})));
    hydrate(data);
    stubDocument(t);
    const {grid, geometry, samples} = previewGrid(state.layout, store.metricMap(), state.settings);
    const cards = new Map(grid.providers.map(card => [card.id, card]));
    for (const [id, label] of Object.entries(labels)) {
        const card = cards.get(id);
        assert.equal(card.w, 1, id);
        assert.equal(card.placeholder, null, id);
        assert.deepEqual(card.gauges.map(gauge => gauge.label), [label], id);
        const metric = samples.get(id).get(label);
        assert.equal(metric.pct, null, id);
        assert.equal(metric.resetText, '', id);
        const content = sampleGaugeContent(metric, geometry, state.settings);
        assert.deepEqual(content.map(node => node.tagName), ['div', 'div'], id);
        assert.deepEqual(content.slice(0, 2).map(node => node.textContent), [label, metric.value], id);
        // Wrapped balance text keeps its size: fitCanvas never counter-scales
        // it, so it wraps inside the fixed cell height instead of overflowing.
        const [caption, balance] = content;
        assert.ok(caption.classList.contains('preview-gauge-wrap'), id);
        assert.equal(balance.dataset.fontSize, undefined, id);
        const [gauge] = card.gauges;
        assert.ok(gauge.height >= textMetricCellHeight({...metric, width: gauge.width}), id);
    }
    assert.equal(samples.get('claude').get('5h').resetText, '02h30m');
    assert.equal(samples.get('claude').get('7d').resetText, '04d21h');
    assert.ok(cards.get('zai').placeholder);
    assert.deepEqual(cards.get('zai').gauges, []);
    assert.equal(cards.get('codex').placeholder, null);
    assert.deepEqual(cards.get('codex').gauges, []);
});

test('sample gauges expose their font sizes for canvas counter-scaling', async t => {
    const {previewGrid, sampleGaugeContent} = await import('../gnome-shell-extension/web-settings/gauge-preview.js');
    stubDocument(t);
    const metrics = new Map([['claude', ['5h']], ['zen', ['Balance']]]);
    const layout = {columns: 2, providers: [{id: 'claude'}, {id: 'zen'}]};
    const {geometry, samples} = previewGrid(layout, metrics, {});
    const [ring, caption, reset] = sampleGaugeContent(samples.get('claude').get('5h'), geometry, {});
    assert.equal(ring.tagName, 'canvas');
    assert.ok(!caption.classList.contains('preview-gauge-wrap'));
    assert.equal(caption.dataset.fontSize, String(geometry.labelFont));
    assert.equal(reset.dataset.fontSize, String(geometry.resetFont));
    // A wrapped balance value carries no font size: fitCanvas never
    // counter-scales it, so it wraps inside the fixed cell height.
    const [balanceCaption, balance] = sampleGaugeContent(samples.get('zen').get('Balance'), geometry, {});
    assert.equal(balanceCaption.dataset.fontSize, String(geometry.labelFont));
    assert.equal(balance.dataset.fontSize, undefined);
    assert.ok(balanceCaption.classList.contains('preview-gauge-wrap'));
});

test('one-column headers turn compact only when the title names the provider', async () => {
    const {previewHeaderCompact} = await import('../gnome-shell-extension/web-settings/gauge-preview.js');
    const plans = {copilot: 'Pro'};
    // A fabricated plan needs its icon, so a healthy subscription card stays full.
    assert.equal(previewHeaderCompact({id: 'copilot', w: 1}, plans), false);
    assert.equal(previewHeaderCompact({id: 'copilot:team', w: 1}, plans), false);
    assert.equal(previewHeaderCompact({id: 'copilot', w: 2}, plans), false);
    // A balance provider's and a placeholder's title name the provider.
    assert.equal(previewHeaderCompact({id: 'zen', w: 1}, plans), true);
    assert.equal(previewHeaderCompact({id: 'zen', w: 2}, plans), false);
    assert.equal(previewHeaderCompact({id: 'copilot', w: 1, placeholder: {x: 0}}, plans), true);
    // The Layout editor fabricates no plans, so every narrow title compacts.
    assert.equal(previewHeaderCompact({id: 'copilot', w: 1}), true);
    assert.equal(previewHeaderCompact({id: 'copilot', w: 2}), false);
});

test('preview resets recognise known window labels across providers', async () => {
    const {previewGrid} = await import('../gnome-shell-extension/web-settings/gauge-preview.js');
    const windows = {
        claude: {'5h': '02h30m', '7d': '04d21h', 'Fable 7d': '04d21h', 'Fable 7d 2': '04d21h'},
        'codex:workspace': {'Daily': '12h00m', 'Daily 2': '12h00m', '1h': '30m', '30m': '15m', '15s': '0′07″'},
        gemini: {'Gemini 5h': '02h30m', 'C/C 7d': '04d21h', 'Gemini Daily': '12h00m'},
        go: {'Monthly': '15d', 'Weekly': '04d21h', '30d': '15d'},
        zai: {'5h': '02h30m', 'MCP': '15d', 'MCP 2': '15d', 'Tokens': ''},
        copilot: {'Premium': '15d', 'Premium requests': '15d'},
        other: {'Balance': '', 'Spent': '', 'Extra': '', 'Plan': '', 'Credit': '', 'Credits': ''},
    };
    for (const [id, captions] of Object.entries(windows)) {
        const layout = {columns: 3, providers: [{id}]};
        const metrics = new Map([[id, Object.keys(captions)]]);
        const {samples} = previewGrid(layout, metrics, {'show-reset-when-full-global': true});
        for (const [label, reset] of Object.entries(captions)) {
            const metric = samples.get(id).get(label);
            assert.equal(metric.resetText, reset || (metric.pct === 100 ? '-' : ''), `${id}:${label}`);
        }
    }
});

test('preview resets follow the popup global full-gauge preference', async () => {
    const {previewGrid, popupGeometry} = await import('../gnome-shell-extension/web-settings/gauge-preview.js');
    const metrics = new Map([
        ['quota', ['Monthly', 'Extra', '30d', '7d 2']],
        ['balance', ['Balance', 'Spent', 'Plan', 'Credits']],
        ['copilot', ['Premium']],
    ]);
    const layout = {columns: 4, providers: [...metrics.keys()].map(id => ({id}))};
    const resets = (samples, id) => [...samples.get(id).values()].map(metric => metric.resetText);
    const {samples} = previewGrid(layout, metrics, {});
    assert.deepEqual(resets(samples, 'quota'), ['15d', '', '', '04d21h']);
    assert.deepEqual(resets(samples, 'balance'), ['', '', '', '']);
    assert.deepEqual(resets(samples, 'copilot'), ['15d']);
    const legacy = previewGrid(layout, metrics, {'show-reset-when-full-quota': true}).samples;
    assert.deepEqual(resets(legacy, 'quota'), resets(samples, 'quota'));
    const full = previewGrid(layout, metrics, {'show-reset-when-full-global': true}).samples;
    assert.deepEqual(resets(full, 'quota'), ['15d', '', '15d', '04d21h']);
    assert.deepEqual(resets(full, 'balance'), ['-', '', '', '']);
    const balanceOnly = {columns: 1, providers: [{id: 'balance'}]};
    assert.equal(previewGrid(balanceOnly, metrics, {}).geometry.cellHeight,
        popupGeometry({}, false).cellHeight);
});

test('drawPopupGauge takes colours once from the caller instead of resolving per ring', async () => {
    const {drawPopupGauge, gaugeColours} = await import(
        '../gnome-shell-extension/web-settings/gauge-preview.js');
    const strokes = [];
    const labels = [];
    const context = {
        setTransform() {}, clearRect() {}, beginPath() {}, arc() {}, stroke() {},
        fillText(text) { labels.push(text); },
        set strokeStyle(value) { strokes.push(value); },
    };
    const canvas = () => ({style: {}, getContext: () => context});
    const geometry = {
        ringWidth: 40, ringHeight: 40, stroke: 4, centerY: 20, percentFont: 10, offset: 0,
    };
    const settings = {'warning-threshold': 50, 'critical-threshold': 20};
    const colours = {ok: 'OK', warning: 'WARN', critical: 'CRIT', track: 'TRACK', text: 'TEXT'};
    drawPopupGauge(canvas(), geometry, settings, 90, colours);
    assert.deepEqual(strokes, ['TRACK', 'OK']);
    // The default keeps the previous behaviour (resolved from the page).
    strokes.length = 0;
    drawPopupGauge(canvas(), geometry, settings, 90);
    assert.deepEqual(strokes, [gaugeColours().track, gaugeColours().ok]);
    strokes.length = 0;
    labels.length = 0;
    drawPopupGauge(canvas(), geometry, settings, null, colours);
    assert.deepEqual(strokes, ['TRACK']);
    assert.deepEqual(labels, []);
});

// --- OpenCode Go account cards (issue #41) ---

function goData(extra = {}, accounts = [
    {index: 1, title: 'Work', workspaceId: 'Work'},
    {index: 2, title: 'Home lab', workspaceId: 'Home lab'},
]) {
    const data = baseData({
        providers: ['claude', 'go'],
        'provider-order': ['claude', 'go', 'zai'],
        'metric-options': ['claude:5h', 'go:5h', 'go:7d', 'go:30d'],
        'hidden-accounts': [],
        ...extra,
    });
    data.providers = [{id: 'claude', title: 'Claude'}, {id: 'go', title: 'OpenCode Go'}, {id: 'zai', title: 'Z.ai'}];
    data.goAccounts = accounts;
    return data;
}
const GO_WORK = 'go:Work';
const GO_HOME = 'go:Home_lab';

test('undo and redo of a wider Go card layout preserve the hidden account', async () => {
    installServer();
    hydrate(goData({'hidden-accounts': ['go:Home lab']}));
    const history = createEditHistory();
    const before = snapshot();
    const metrics = store.metricMap();
    const card = state.layout.providers.find(item => item.id === GO_WORK);
    const {col, columns} = cardDropColumns(3, card.col, card.w, 80, 80);
    await saveChange({layout: layoutModel.placeProvider({...state.layout, columns}, GO_WORK, col, 0, metrics)});
    history.record(before, snapshot());
    for (const [action, width] of [['undo', 3], ['redo', 4]]) {
        const step = history[action](snapshot());
        assert.equal(step.status, 'ok');
        await saveChange(restoreSnapshotChanges(step.snapshot, metrics, state.settings['popup-layout']));
        history.settle(snapshot());
        assert.equal(state.layout.columns, width);
        assert.deepEqual(state.settings['hidden-accounts'], ['go:Home lab']);
        assert.deepEqual(snapshot().cards, before.cards);
        assert.ok(!state.layout.providers.some(item => item.id === GO_HOME));
        assert.equal(state.layout.providers.find(item => item.id === GO_WORK).col, width - 3);
    }
});

test('layoutCards has one go card with no saved account (auth.json key)', () => {
    hydrate(goData({}, []));
    assert.deepEqual(store.layoutCards().map(card => card.id), ['claude', 'go', 'zai']);
    assert.deepEqual(store.enabledCardIds(), ['claude', 'go']);
    assert.equal(store.cardInfo('go').title, 'OpenCode Go');
});

test('layoutCards has one go:<title> card for one saved account', () => {
    hydrate(goData({}, [{index: 1, title: 'Work', workspaceId: 'Work'}]));
    assert.deepEqual(store.layoutCards().map(card => card.id), ['claude', GO_WORK, 'zai']);
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', GO_WORK]);
    assert.equal(store.cardInfo(GO_WORK).title, 'OpenCode Go · Work');
});

test('layoutCards has one card per saved account, with the ids the popup uses', () => {
    hydrate(goData());
    const cards = store.layoutCards().filter(card => card.providerId === 'go');
    assert.deepEqual(cards.map(card => card.id), [GO_WORK, GO_HOME]);
    assert.deepEqual(cards.map(card => card.title), ['OpenCode Go · Work', 'OpenCode Go · Home lab']);
    // The popup gives the statuses ids with assignLayoutIds.
    assert.deepEqual(
        layoutModel.assignLayoutIds([
            {key: 'claude'}, {key: 'go', workspace_id: 'Work'}, {key: 'go', workspace_id: 'Home lab'},
        ]),
        ['claude', GO_WORK, GO_HOME]);
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', GO_WORK, GO_HOME]);
    // Every account card uses the provider's gauges.
    assert.deepEqual(store.metricMap().get(GO_HOME), ['5h', '7d', '30d']);
    assert.deepEqual(state.layout.providers[2].order, ['5h', '7d', '30d']);
});

test('titles that sanitise to the same suffix get the popup collision ids', () => {
    hydrate(goData({}, [
        {index: 1, title: 'a_b', workspaceId: 'a_b'},
        {index: 2, title: 'a b', workspaceId: 'a b'},
    ]));
    const ids = store.layoutCards().filter(card => card.providerId === 'go').map(card => card.id);
    assert.deepEqual(ids, layoutModel.assignLayoutIds([
        {key: 'go', workspace_id: 'a_b'}, {key: 'go', workspace_id: 'a b'},
    ]));
    assert.equal(new Set(ids).size, 2);
});

test('hidden-accounts hides one account card; hiding every account shows all', () => {
    hydrate(goData({'hidden-accounts': ['go:Home lab']}));
    assert.deepEqual(store.enabledCardIds(), ['claude', GO_WORK]);
    hydrate(goData({'hidden-accounts': ['go:Work', 'go:Home lab']}));
    assert.deepEqual(store.enabledCardIds(), ['claude', GO_WORK, GO_HOME]);
    // The tray lists the hidden card.
    hydrate(goData({'hidden-accounts': ['go:Home lab']}));
    const active = new Set(state.layout.providers.map(p => p.id));
    assert.deepEqual(
        store.layoutCards().filter(card => !active.has(card.id)).map(card => card.id),
        [GO_HOME, 'zai']);
});

test('removing and re-adding one go card writes hidden-accounts and keeps its arrangement', async () => {
    const log = installServer();
    hydrate(goData({
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: 'claude', gaugeColumns: 1, order: ['5h'], col: 0, row: 0},
                {id: GO_WORK, gaugeColumns: 3, order: ['5h', '7d', '30d'], col: 0, row: 1},
                {id: GO_HOME, gaugeColumns: 1, order: ['30d', '7d', '5h'], col: 1, row: 0},
            ],
        }),
    }));
    // A change to one card is saved for that card only.
    const home = state.layout.providers.find(p => p.id === GO_HOME);
    const work = state.layout.providers.find(p => p.id === GO_WORK);
    assert.deepEqual(home.order, ['30d', '7d', '5h']);
    assert.deepEqual(work.order, ['5h', '7d', '30d']);

    const nextIds = state.layout.providers.map(p => p.id).filter(id => id !== GO_HOME);
    await saveChange({
        settings: store.cardSelectionSettings(nextIds),
        layout: layoutModel.removeProvider(state.layout, GO_HOME),
    });
    assert.deepEqual(state.settings['hidden-accounts'], ['go:Home lab']);
    assert.ok(state.settings.providers.includes('go'));
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', GO_WORK]);
    assert.deepEqual(log.finished.at(-1).payload.settings['hidden-accounts'], ['go:Home lab']);
    // The hidden card keeps its saved entry.
    const persisted = JSON.parse(state.settings['popup-layout']);
    assert.deepEqual(persisted.providers.find(p => p.id === GO_HOME).order, ['30d', '7d', '5h']);

    const addIds = [...state.layout.providers.map(p => p.id), GO_HOME];
    const seeded = store.addProviderEntry(
        state.layout, GO_HOME, state.settings['popup-layout'], store.metricMap(),
        ['claude', 'go', 'zai'], store.legacyCardIds());
    await saveChange({
        settings: store.cardSelectionSettings(addIds),
        layout: layoutModel.packLayout(seeded, store.metricMap(), {columns: state.layout.columns}),
    });
    assert.deepEqual(state.settings['hidden-accounts'], []);
    assert.deepEqual(state.layout.providers.find(p => p.id === GO_HOME).order, ['30d', '7d', '5h']);
});

test('removing the last shown go card turns go off and leaves hidden-accounts as it was', () => {
    hydrate(goData({'hidden-accounts': ['go:Home lab']}));
    const settings = store.cardSelectionSettings(['claude']);
    assert.deepEqual(settings.providers, ['claude']);
    assert.ok(!('hidden-accounts' in settings));
});

test('a legacy bare go entry seeds the first account card and is saved once', async () => {
    const log = installServer();
    hydrate(goData({
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: 'claude', gaugeColumns: 1, order: ['5h'], col: 0, row: 0},
                {id: 'go', gaugeColumns: 2, order: ['30d', '5h', '7d'], col: 1, row: 0},
            ],
        }),
    }));
    assert.deepEqual(store.legacyCardIds().go, GO_WORK);
    const work = state.layout.providers.find(p => p.id === GO_WORK);
    assert.deepEqual(work.order, ['30d', '5h', '7d']);
    assert.equal(work.gaugeColumns, 2);
    assert.equal(work.col, 1);
    assert.ok(!state.layout.providers.some(p => p.id === 'go'));
    await saveChange({settings: {}, layout: state.layout});
    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload.layout;
    assert.deepEqual(sent.providers.map(p => p.id).sort(), ['claude', GO_HOME, GO_WORK].sort());
});

test('the bare go entry stays while the first account card is hidden', async () => {
    installServer();
    const raw = JSON.stringify({
        version: 1, columns: 3,
        providers: [{id: 'go', gaugeColumns: 2, order: ['30d'], col: 1, row: 0}],
    });
    hydrate(goData({'popup-layout': raw, 'hidden-accounts': ['go:Work']}));
    assert.deepEqual(state.layout.providers.map(p => p.id), ['claude', GO_HOME]);
    await saveChange({settings: {}, layout: state.layout});
    const ids = JSON.parse(state.settings['popup-layout']).providers.map(p => p.id);
    assert.ok(ids.includes('go'));
});

test('saved entries of removed go accounts are pruned, known ones are kept', () => {
    const view = {columns: 3, providers: [{id: 'claude', gaugeColumns: 1, order: [], col: 0, row: 0}]};
    const raw = JSON.stringify({
        columns: 3,
        providers: [
            {id: GO_WORK, gaugeColumns: 1, order: []},
            {id: 'go:Gone', gaugeColumns: 1, order: []},
            {id: 'codex:ws-a', gaugeColumns: 1, order: []},
        ],
    });
    const merged = store.mergeDisabledProviders(
        view, raw, ['claude', 'codex', 'go'], {codex: null, go: GO_WORK},
        {codex: [], go: ['Work', 'Home lab']});
    assert.deepEqual(merged.providers.map(p => p.id), ['claude', GO_WORK, 'codex:ws-a']);
});

test('toggleAccount saves hidden-accounts and refuses to hide the last account', async () => {
    installServer();
    hydrate(goData());
    await store.toggleAccount('go', 'Home lab', false);
    assert.deepEqual(state.settings['hidden-accounts'], ['go:Home lab']);
    assert.equal(store.toggleAccount('go', 'Work', false), null);
    await store.toggleAccount('go', 'Home lab', true);
    assert.deepEqual(state.settings['hidden-accounts'], []);
});

test('colliding Chinese titles: page, popup and migration agree on every card id', () => {
    const accounts = [
        {index: 1, title: '公司', workspaceId: '公司'},
        {index: 2, title: '個人', workspaceId: '個人'},
    ];
    const statuses = [{key: 'claude'}, {key: 'go', workspace_id: '公司'}, {key: 'go', workspace_id: '個人'}];
    const map = layoutModel.accountLayoutIdMap(statuses, ['go']);
    // '個人' hidden: the popup filters it out before it assigns ids.
    hydrate(goData({'hidden-accounts': ['go:個人']}, accounts));
    const shown = [statuses[0], statuses[1]];
    const popupIds = layoutModel.withAccountLayoutIds(shown, layoutModel.assignLayoutIds(shown), map);
    assert.deepEqual(store.enabledCardIds(), popupIds);
    // The bare entry goes to the first account on both sides.
    const migrated = layoutModel.migrateBareAccountEntry({providers: [{id: 'go'}]}, 'go', ['公司', '個人']);
    assert.equal(store.legacyCardIds().go, migrated.providers[0].id);
});

test('a change to one go card is saved for that card only', async () => {
    const log = installServer();
    hydrate(goData({
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: GO_WORK, gaugeColumns: 3, order: ['5h', '7d', '30d'], col: 0, row: 0},
                {id: GO_HOME, gaugeColumns: 1, order: ['30d', '7d', '5h'], col: 0, row: 1},
                {id: 'claude', gaugeColumns: 1, order: ['5h'], col: 1, row: 1},
            ],
        }),
    }));
    const before = structuredClone(state.layout.providers.find(p => p.id === GO_HOME));
    let next = layoutModel.setProviderGaugeColumns(state.layout, GO_WORK, 1);
    next = layoutModel.moveGauge(next, GO_WORK, 0, 2);
    await saveChange({settings: {}, layout: next});
    const sent = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload.layout;
    const work = sent.providers.find(p => p.id === GO_WORK);
    const home = sent.providers.find(p => p.id === GO_HOME);
    assert.equal(work.gaugeColumns, 1);
    assert.deepEqual(work.order, ['7d', '30d', '5h']);
    assert.equal(home.gaugeColumns, before.gaugeColumns);
    assert.deepEqual(home.order, before.order);
    // The popup parses the saved layout with the ids it gives the statuses.
    const popupIds = layoutModel.assignLayoutIds([
        {key: 'go', workspace_id: 'Work'}, {key: 'go', workspace_id: 'Home lab'}, {key: 'claude'},
    ]);
    const popup = parseLayoutAtColumns(state.settings['popup-layout'], popupIds, store.metricMap(), 3);
    assert.deepEqual(popup.providers.find(p => p.id === GO_WORK).order, ['7d', '30d', '5h']);
    assert.deepEqual(popup.providers.find(p => p.id === GO_HOME).order, ['30d', '7d', '5h']);
});

test('saved go:<suffix> entries are pruned once no account is saved, but not while the file is unreadable', () => {
    const view = {columns: 3, providers: [{id: 'claude', gaugeColumns: 1, order: [], col: 0, row: 0}]};
    const raw = JSON.stringify({columns: 3, providers: [{id: GO_WORK, gaugeColumns: 1, order: []}]});
    const known = ['claude', 'codex', 'go'];
    hydrate(goData({}, []));
    assert.deepEqual(store.cardWorkspaceIds().go, []);
    assert.deepEqual(
        store.mergeDisabledProviders(view, raw, known, store.legacyCardIds(), store.cardWorkspaceIds())
            .providers.map(p => p.id),
        ['claude']);
    const unreadable = goData({}, []);
    unreadable.goAccountsError = 'go.conf could not be read';
    hydrate(unreadable);
    assert.equal(store.cardWorkspaceIds().go, null);
    assert.deepEqual(
        store.mergeDisabledProviders(view, raw, known, store.legacyCardIds(), store.cardWorkspaceIds())
            .providers.map(p => p.id),
        ['claude', GO_WORK]);
});

test('saveGoAccounts forgets the hidden entries of accounts that are gone', async () => {
    const writes = [];
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = body ? JSON.parse(body) : null;
        if (path === '/api/go-accounts') {
            return {ok: true, json: async () => ({accounts: [
                {index: 1, title: 'Home lab', workspaceId: 'Home lab'},
            ]})};
        }
        writes.push({path, payload});
        return {ok: true, json: async () => ({key: payload?.key, value: payload?.value, ok: true})};
    };
    hydrate(goData({'hidden-accounts': ['go:Home lab', 'zen:x']}));
    await store.saveGoAccounts([{index: 2, title: 'Home lab'}], []);
    await sleep(0);
    assert.deepEqual(state.settings['hidden-accounts'], ['zen:x']);
    assert.deepEqual(store.layoutCards().filter(card => card.providerId === 'go').map(card => card.id),
        [GO_HOME]);
    assert.ok(writes.some(entry => entry.payload?.key === 'hidden-accounts'));
});

function fakeGoAccountsSave(accounts) {
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = body ? JSON.parse(body) : null;
        if (path === '/api/go-accounts')
            return {ok: true, json: async () => ({accounts})};
        return {ok: true, json: async () => ({key: payload?.key, value: payload?.value, ok: true})};
    };
}

test('saveGoAccounts does not let a stale entry hide the only account after an add', async () => {
    // go.conf lost Work outside this page; the entry for Home stayed in dconf.
    fakeGoAccountsSave([
        {index: 1, title: 'Home', workspaceId: 'Home'},
        {index: 2, title: 'New', workspaceId: 'New'},
    ]);
    hydrate(goData({'hidden-accounts': ['go:Home', 'zen:x']},
        [{index: 1, title: 'Home', workspaceId: 'Home'}]));
    await store.saveGoAccounts([{index: 1, title: 'Home'}, {title: 'New', key: 'k'}], []);
    await sleep(0);
    assert.deepEqual(state.settings['hidden-accounts'], ['zen:x']);
    assert.deepEqual(store.enabledCardIds(), ['claude', 'go:Home', 'go:New']);
});

test('saveGoAccounts does not let entries that hide every account hide them after an add', async () => {
    fakeGoAccountsSave([
        {index: 1, title: 'Home', workspaceId: 'Home'},
        {index: 2, title: 'Lab', workspaceId: 'Lab'},
        {index: 3, title: 'New', workspaceId: 'New'},
    ]);
    hydrate(goData({'hidden-accounts': ['go:Home', 'go:Lab']}, [
        {index: 1, title: 'Home', workspaceId: 'Home'},
        {index: 2, title: 'Lab', workspaceId: 'Lab'},
    ]));
    await store.saveGoAccounts([{index: 1, title: 'Home'}, {index: 2, title: 'Lab'}, {title: 'New', key: 'k'}], []);
    await sleep(0);
    assert.deepEqual(state.settings['hidden-accounts'], []);
    assert.deepEqual(store.enabledCardIds(), ['claude', 'go:Home', 'go:Lab', 'go:New']);
});

test('saveGoAccounts keeps the entries when go.conf was unreadable before the save', async () => {
    fakeGoAccountsSave([
        {index: 1, title: 'Home', workspaceId: 'Home'},
        {index: 2, title: 'Lab', workspaceId: 'Lab'},
    ]);
    const data = goData({'hidden-accounts': ['go:Lab']}, []);
    data.goAccountsError = 'unreadable';
    hydrate(data);
    await store.saveGoAccounts([{index: 1, title: 'Home'}, {index: 2, title: 'Lab'}], null);
    await sleep(0);
    assert.deepEqual(state.settings['hidden-accounts'], ['go:Lab']);
});

// A server model for write-ordering tests: GET /api/state answers with the
// state as of the moment the read starts, and each successful write updates
// that state, so a read is stale exactly when it started before the write.
function installMirroredServer({
    serverState, delay = () => 0, fail = () => false, stateDelay = 0,
} = {}) {
    const log = {stateReads: 0, maxActive: 0, active: 0, started: [], finished: []};
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = body ? JSON.parse(body) : null;
        if (path === '/api/state') {
            log.stateReads += 1;
            const snapshot = structuredClone(serverState);
            await new Promise(resolve => setTimeout(resolve, stateDelay));
            return {ok: true, json: async () => snapshot};
        }
        const entry = {path, payload};
        log.started.push(entry);
        log.active += 1;
        log.maxActive = Math.max(log.maxActive, log.active);
        await new Promise(resolve => setTimeout(resolve, delay(path, payload)));
        log.active -= 1;
        log.finished.push(entry);
        if (fail(path, payload))
            return {ok: false, status: 400, json: async () => ({error: 'rejected'})};
        if (path === '/api/settings') {
            serverState.settings[payload.key] = payload.value;
            return {ok: true, json: async () => ({key: payload.key, value: payload.value})};
        }
        if (path === '/api/settings/batch') {
            Object.assign(serverState.settings, payload.settings);
            return {ok: true, json: async () => ({settings: payload.settings})};
        }
        if (path === '/api/secret') {
            serverState.secrets[payload.provider] = Boolean(payload.value.trim());
            return {ok: true, json: async () => ({configured: serverState.secrets[payload.provider]})};
        }
        if (path === '/api/gemini-accounts') {
            serverState.geminiAccounts = payload.accounts.map((entry, i) => ({
                index: i + 1, title: entry.title,
                workspaceId: serverState.geminiAccounts.find(a => a.index === entry.index)?.workspaceId ?? 'fp-new',
            }));
            return {ok: true, json: async () => ({accounts: structuredClone(serverState.geminiAccounts)})};
        }
        if (path === '/api/gemini-labels') {
            serverState.geminiLabels = payload.labels;
            return {ok: true, json: async () => ({labels: payload.labels})};
        }
        if (path === '/api/go-accounts') {
            const accounts = mirroredAccounts(serverState.goAccounts ?? [], payload.accounts ?? []);
            serverState.goAccounts = accounts;
            return {ok: true, json: async () => ({accounts: structuredClone(accounts)})};
        }
        return {ok: true, json: async () => ({ok: true})};
    };
    return log;
}

// The account list after a replace-all write: a kept entry keeps its title
// unless the write renamed it, and a new entry uses the title it carried.
function mirroredAccounts(current, entries) {
    return entries.map((entry, position) => {
        const kept = current.find(account => account.index === entry.index);
        const title = entry.title || kept?.title || entry.key?.slice(0, 8) || `Account ${position + 1}`;
        return {index: position + 1, title, workspaceId: title};
    });
}

function geminiData(settings = {}) {
    const data = baseData({providers: ['gemini'], 'provider-order': ['gemini'], ...settings});
    data.providers = [{id: 'gemini', title: 'Gemini'}];
    data.geminiAccounts = [
        {index: 1, title: 'Work', workspaceId: 'fp-work'},
        {index: 2, title: 'Home', workspaceId: 'fp-home'},
    ];
    return data;
}

test('Gemini account and agy label writes serialize and invalidate an older state read', async () => {
    const data = geminiData();
    hydrate(data);
    const log = installMirroredServer({serverState: structuredClone(data), stateDelay: 30, delay: () => 5});
    const expected = structuredClone(data.geminiAccounts);
    const accounts = [{index: 1, title: 'Office'}, {key: 'test-token', title: 'Personal'}];
    const labels = {plan: 'Pro', user: 'Me'};
    const reading = store.loadState();
    await Promise.all([reading, store.saveGeminiAccounts(accounts, expected), store.saveGeminiLabels(labels)]);
    assert.equal(log.maxActive, 1);
    assert.equal(log.stateReads, 2);
    assert.deepEqual(log.started[0], {path: '/api/gemini-accounts', payload: {accounts, expected}});
    assert.deepEqual(state.data.geminiLabels, labels);
    assert.deepEqual(store.enabledCardIds(), ['gemini:fp-work', 'gemini:fp-new']);
    assert.equal(state.data.geminiAccounts[0].title, 'Office');
    assert.ok(!JSON.stringify(state.data).includes('test-token'));
});

test('Gemini removal prunes only the removed account and its hidden pools and layout', async () => {
    const pools = ['fp-work', 'fp-home'].map(workspace => JSON.stringify({key: 'gemini', pool: 'Pro', workspace}));
    const other = JSON.stringify({key: 'go', pool: 'Lab'});
    const data = geminiData({
        'pool-options': pools, 'hidden-pools': [...pools, other],
        'hidden-accounts': ['gemini:fp-home', 'go:x'],
        'popup-layout': JSON.stringify({columns: 3, providers: [{id: 'gemini:fp-home'}, {id: 'gemini:fp-work'}]}),
    });
    hydrate(data);
    const log = installMirroredServer({serverState: structuredClone(data)});
    assert.deepEqual(store.poolCards('gemini').map(card => card.workspaceId), ['fp-work', 'fp-home']);
    await store.saveGeminiAccounts([{index: 1, title: 'Office'}], data.geminiAccounts);
    await saveChange({layout: state.layout});
    assert.deepEqual(state.settings['hidden-accounts'], ['go:x']);
    assert.deepEqual(state.settings['hidden-pools'], [pools[0], other]);
    assert.deepEqual(log.finished.at(-1).payload.layout.providers.map(card => card.id), ['gemini:fp-work']);
    assert.deepEqual(store.hiddenPools().map(entry => entry.workspace), ['fp-work']);
});

test('a stale Gemini write keeps the rendered accounts and layout', async () => {
    const data = geminiData();
    hydrate(data);
    installServer({fail: () => ({status: 409, body: {error: 'stale'}})});
    await assert.rejects(store.saveGeminiAccounts([], data.geminiAccounts), /stale/);
    assert.deepEqual(store.enabledCardIds(), ['gemini:fp-work', 'gemini:fp-home']);
});

function goAccountsNamed(titles) {
    return titles.map((title, position) => ({index: position + 1, title, workspaceId: title}));
}

const workspaceIds = () => (state.data.goAccounts ?? []).map(account => account.workspaceId);

// Issue #49 scenario A: the Show toggle's settings write fails and arms a
// reload while the account save is still in flight.  The server reads go.conf
// before that save lands, so the reload carries the old list.
test('an account save behind a failing settings write is not overwritten by its reload', async () => {
    const accounts = goAccountsNamed(['A', 'B', 'C']);
    const log = installMirroredServer({
        serverState: goData({'hidden-accounts': ['go:B']}, structuredClone(accounts)),
        delay: path => (path === '/api/go-accounts' ? 40 : 20),
        fail: path => path === '/api/settings',
        stateDelay: 40,
    });
    hydrate(goData({'hidden-accounts': ['go:B']}, accounts));
    const showing = store.toggleAccount('go', 'B', true).catch(() => {});
    // Remove C while the Show write is still in flight.
    const removing = store.saveGoAccounts(
        [{index: 1, title: 'A'}, {index: 2, title: 'B'}],
        accounts.map(account => ({index: account.index, title: account.title})),
    ).catch(() => {});
    await Promise.all([showing, removing]);
    await sleep(120);
    assert.deepEqual(workspaceIds(), ['A', 'B'], 'the saved list was not overwritten');
    assert.equal(log.maxActive, 1, 'account and settings writes are serialized');
});

// A state read that already started cannot be applied after the save it
// predates; it is dropped and retried once the queue is idle.
test('a state read in flight when an account save starts is discarded, then retried', async () => {
    const accounts = goAccountsNamed(['A', 'B', 'C']);
    const log = installMirroredServer({
        serverState: goData({}, structuredClone(accounts)),
        delay: path => (path === '/api/go-accounts' ? 5 : 0),
        fail: (path, payload) => path === '/api/settings' && payload.key === 'bad',
        stateDelay: 80,
    });
    hydrate(goData({}, accounts));
    await saveChange({settings: {bad: 1}});
    assert.equal(log.stateReads, 1, 'the failed write started a re-read');
    const saving = store.saveGoAccounts(
        [{index: 1, title: 'A'}, {index: 2, title: 'B'}],
        accounts.map(account => ({index: account.index, title: account.title})),
    );
    assert.deepEqual((await saving).map(account => account.workspaceId), ['A', 'B']);
    await sleep(200);
    assert.ok(log.stateReads >= 2, 'the stale re-read was retried');
    assert.deepEqual(workspaceIds(), ['A', 'B']);
});

// saveSecret has the same shape: a stale re-read used to restore the old
// "not configured" answer after the secret had been saved.
test('a state read in flight when a secret save starts is discarded, then retried', async () => {
    const accounts = goAccountsNamed(['A']);
    const log = installMirroredServer({
        serverState: goData({}, structuredClone(accounts)),
        fail: (path, payload) => path === '/api/settings' && payload.key === 'bad',
        stateDelay: 80,
    });
    hydrate(goData({}, accounts));
    await saveChange({settings: {bad: 1}});
    assert.equal(log.stateReads, 1);
    assert.equal(await store.saveSecret('claude', 'token', 'new-token'), true);
    await sleep(200);
    assert.ok(log.stateReads >= 2, 'the stale re-read was retried');
    assert.equal(state.data.secrets.claude, true);
});

test('layoutCardKeys changes when a rename keeps the go card id', () => {
    hydrate(goData());
    const before = layoutCardKeys();
    hydrate(goData({}, [
        {index: 1, title: 'Work', workspaceId: 'Work'},
        {index: 2, title: 'Home_lab', workspaceId: 'Home_lab'},
    ]));
    assert.deepEqual(store.layoutCards().map(card => card.id), ['claude', GO_WORK, GO_HOME, 'zai']);
    assert.notDeepEqual(layoutCardKeys(), before);
});

test('renaming a go account keeps its card layout and hidden state', async () => {
    const work = '6ab9f1eb8f7d';
    const home = '015f7e6bc5ae';
    fakeGoAccountsSave([
        {index: 1, title: 'Office', workspaceId: work},
        {index: 2, title: 'Home lab', workspaceId: home},
    ]);
    hydrate(goData({
        'hidden-accounts': [`go:${home}`],
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: `go:${work}`, gaugeColumns: 2, order: ['7d', '5h'], col: 1, row: 2},
                {id: `go:${home}`, gaugeColumns: 1, order: ['30d'], col: 0, row: 0},
            ],
        }),
    }, [
        {index: 1, title: 'Work', workspaceId: work},
        {index: 2, title: 'Home lab', workspaceId: home},
    ]));
    await store.saveGoAccounts([
        {index: 1, title: 'Office'},
        {index: 2, title: 'Home lab'},
    ], null);
    await sleep(0);
    const card = state.layout.providers.find(provider => provider.id === `go:${work}`);
    assert.equal(card.gaugeColumns, 2);
    assert.equal(card.col, 1);
    assert.equal(card.row, 2);
    assert.deepEqual(card.order.slice(0, 2), ['7d', '5h']);
    assert.equal(store.cardInfo(`go:${work}`).title, 'OpenCode Go · Office');
    assert.deepEqual(state.settings['hidden-accounts'], [`go:${home}`]);
    assert.deepEqual(store.enabledCardIds(), ['claude', `go:${work}`]);
});

test('loadState migrates title-based go layout and hidden entries once', async () => {
    const work = '6ab9f1eb8f7d';
    const home = '015f7e6bc5ae';
    const accounts = [
        {index: 1, title: 'Work', workspaceId: work},
        {index: 2, title: 'Home lab', workspaceId: home},
    ];
    const serverState = goData({
        'hidden-accounts': ['go:Home lab', 'zen:x'],
        'topbar-metrics': [`go:Work:5h`, `go:Home lab:7d`, `go:Old:5h`, 'zen:x', 'go:30d'],
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: 'go:Work', gaugeColumns: 2, order: ['7d', '5h'], col: 1, row: 2},
                {id: 'go:Home_lab', gaugeColumns: 1, order: ['30d'], col: 0, row: 0},
            ],
        }),
    }, accounts);
    // The plain settings endpoint owns no popup-layout write: the layout goes
    // through POST /api/layout, exactly as the real server requires.
    const log = installServer({
        serverState,
        fail: entry => entry.path === '/api/settings' && entry.payload?.key === 'popup-layout',
    });
    await store.loadState();
    const persisted = JSON.parse(state.settings['popup-layout']);
    assert.deepEqual(persisted.providers, [
        {id: `go:${work}`, gaugeColumns: 2, order: ['7d', '5h'], col: 1, row: 2},
        {id: `go:${home}`, gaugeColumns: 1, order: ['30d'], col: 0, row: 0},
    ]);
    assert.deepEqual(state.settings['hidden-accounts'], [`go:${home}`, 'zen:x']);
    assert.deepEqual(state.settings['topbar-metrics'], [
        `go:${work}:5h`, `go:${home}:7d`, 'zen:x', 'go:30d',
    ]);
    const layoutWrite = log.finished.find(entry => entry.path === '/api/layout');
    assert.ok(layoutWrite, 'the migrated layout goes through the layout endpoint');
    assert.deepEqual(layoutWrite.payload.layout, {
        version: 1, columns: 3,
        providers: [
            {id: `go:${work}`, gaugeColumns: 2, order: ['7d', '5h'], col: 1, row: 2},
            {id: `go:${home}`, gaugeColumns: 1, order: ['30d'], col: 0, row: 0},
        ],
    });
    assert.deepEqual(layoutWrite.payload.settings, {'hidden-accounts': [`go:${home}`, 'zen:x']});
    assert.deepEqual(
        log.finished.filter(entry => entry.path === '/api/settings')
            .map(entry => entry.payload.key),
        ['topbar-metrics']);
    // The ids are fingerprints now, so a second load writes nothing.
    const migratedState = structuredClone(serverState);
    migratedState.settings = structuredClone(state.settings);
    const again = installServer({serverState: migratedState});
    await store.loadState();
    assert.equal(again.finished.length, 0);
});

test('loadState keeps layout and pins when both migration writes only miss config.toml', async () => {
    const work = '6ab9f1eb8f7d';
    const home = '015f7e6bc5ae';
    const serverState = goData({
        'hidden-accounts': ['go:Home lab'],
        'topbar-metrics': ['go:Work:5h', 'go:Home lab:7d'],
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: 'go:Work', gaugeColumns: 2, order: ['7d', '5h'], col: 1, row: 2},
                {id: 'go:Home_lab', gaugeColumns: 1, order: ['30d'], col: 0, row: 0},
            ],
        }),
    }, [
        {index: 1, title: 'Work', workspaceId: work},
        {index: 2, title: 'Home lab', workspaceId: home},
    ]);
    const mirrorError = {
        status: 500,
        body: {
            error: 'saved in dconf, but config.toml could not be updated',
            code: 'config_not_persisted',
            persisted: false,
            configError: 'config.toml could not be updated',
        },
    };
    const log = installServer({
        serverState,
        fail: entry => entry.path === '/api/layout'
            || (entry.path === '/api/settings' && entry.payload?.key === 'topbar-metrics')
            ? mirrorError : false,
    });
    const configWarnings = [];
    const errors = [];
    const rollbacks = [];
    const offWarning = store.subscribe('config-error', detail => configWarnings.push(detail.message));
    const offError = store.subscribe('save-error', detail => errors.push(detail.error));
    const offRollback = store.subscribe('rollback', detail => rollbacks.push(detail));
    await store.loadState();
    offWarning();
    offError();
    offRollback();

    assert.deepEqual(
        JSON.parse(state.settings['popup-layout']).providers.map(provider => provider.id),
        [`go:${work}`, `go:${home}`]);
    assert.deepEqual(state.settings['hidden-accounts'], [`go:${home}`]);
    assert.deepEqual(state.settings['topbar-metrics'], [`go:${work}:5h`, `go:${home}:7d`]);
    assert.equal(state.configError, mirrorError.body.configError);
    assert.equal(configWarnings.length, 1, 'report the mirror warning after both applied writes');
    assert.deepEqual(errors, [], 'a config mirror error is not an unapplied write');
    assert.deepEqual(rollbacks, [], 'keep both settings writes that dconf applied');
    assert.deepEqual(
        log.finished.map(entry => entry.path), ['/api/layout', '/api/settings']);
});

test('a failed migration rolls back once after state.layout is rebuilt', async () => {
    const work = '6ab9f1eb8f7d';
    const home = '015f7e6bc5ae';
    const legacyIds = ['go:Work', 'go:Home_lab'];
    const serverState = goData({
        'hidden-accounts': ['go:Home lab'],
        'topbar-metrics': ['go:Work:5h', 'go:Home lab:7d'],
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: 'go:Work', gaugeColumns: 2, order: ['7d', '5h'], col: 1, row: 2},
                {id: 'go:Home_lab', gaugeColumns: 1, order: ['30d'], col: 0, row: 0},
            ],
        }),
    }, [
        {index: 1, title: 'Work', workspaceId: work},
        {index: 2, title: 'Home lab', workspaceId: home},
    ]);
    const log = installServer({serverState, fail: () => true});
    const events = [];
    const goProviders = () => JSON.parse(state.settings['popup-layout'])
        .providers.filter(provider => provider.id.startsWith('go:'))
        .map(provider => provider.id);
    const offRollback = store.subscribe('rollback', () => events.push(['rollback', {
        layout: state.layout ? state.layout.providers.map(provider => provider.id) : null,
        providers: goProviders(),
    }]));
    const offError = store.subscribe('save-error', detail => events.push(['save-error', detail.error.message]));
    await store.loadState();
    offRollback();
    offError();

    assert.deepEqual(events.filter(([type]) => type === 'rollback').length, 1,
        'emit rollback once no matter how many writes failed');
    const rollbackEvent = events.find(([type]) => type === 'rollback');
    assert.deepEqual(rollbackEvent[1].providers, legacyIds,
        'settings are rolled back before the render event fires');
    assert.ok(rollbackEvent[1].layout.includes('claude')
        && rollbackEvent[1].layout.some(id => id.startsWith('go:')),
        'state.layout is rebuilt from the rolled-back settings');
    assert.equal(events.filter(([type]) => type === 'save-error').length, 2);
});

test('a migration write records its own sent value as committed', async () => {
    const work = '6ab9f1eb8f7d';
    const home = '015f7e6bc5ae';
    const serverState = goData({
        'topbar-metrics': ['go:Work:5h'],
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [{id: 'go:Work', gaugeColumns: 2, order: ['7d', '5h'], col: 1, row: 2}],
        }),
    }, [
        {index: 1, title: 'Work', workspaceId: work},
        {index: 2, title: 'Home lab', workspaceId: home},
    ]);
    // A newer optimistic edit of the same key lands while the migration's
    // layout write is still in flight. markApplied must record the value this
    // request sent, so a later failure of the newer edit rolls back to the
    // confirmed migration value instead of the unconfirmed optimistic edit.
    let failPins = false;
    let failStateReads = 0;
    globalThis.fetch = async (path, {method = 'GET', body = null} = {}) => {
        if (path === '/api/state') {
            failStateReads += 1;
            // Keep the re-read from overwriting state after the failed edit,
            // so the value the rollback restored stays observable.
            if (failStateReads > 1)
                return {ok: false, status: 500, json: async () => ({error: 'down'})};
            return {ok: true, json: async () => structuredClone(serverState)};
        }
        // Hold the layout write open while the optimistic edit lands.
        await sleep(path === '/api/layout' ? 30 : 0);
        if (failPins && path === '/api/settings')
            return {ok: false, status: 400, json: async () => ({error: 'rejected'})};
        const payload = body ? JSON.parse(body) : null;
        return {ok: true, json: async () => ({ok: true, key: payload?.key, value: payload?.value ?? null})};
    };
    const loading = store.loadState();
    await sleep(10);
    state.settings['topbar-metrics'] = ['zen:x'];
    await loading;
    assert.deepEqual(state.settings['topbar-metrics'], ['zen:x'],
        'the optimistic edit stays in state.settings');
    failPins = true;
    await store.saveSetting('topbar-metrics', ['zen:x']).catch(() => {});
    await sleep(50);
    assert.deepEqual(state.settings['topbar-metrics'], [`go:${work}:5h`],
        'the failed edit rolls back to the value the migration confirmed');
});

test('loadState preserves an ambiguous fingerprint-shaped title in a mixed account list', async () => {
    const work = '6ab9f1eb8f7d';
    const fingerprintTitle = 'deadbeefcafe';
    const fingerprintAccount = '015f7e6bc5ae';
    const serverState = goData({
        'hidden-accounts': ['go:Work', `go:${fingerprintTitle}`],
        'topbar-metrics': [`go:Work:5h`, `go:${fingerprintTitle}:7d`],
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: 'go:Work', gaugeColumns: 2, order: ['7d', '5h'], col: 1, row: 2},
                {id: `go:${fingerprintTitle}`, gaugeColumns: 1, order: ['30d'], col: 0, row: 0},
            ],
        }),
    }, [
        {index: 1, title: 'Work', workspaceId: work},
        {index: 2, title: fingerprintTitle, workspaceId: fingerprintAccount},
    ]);
    const log = installServer({serverState});
    await store.loadState();
    assert.deepEqual(
        JSON.parse(state.settings['popup-layout']).providers.map(provider => provider.id),
        [`go:${work}`, `go:${fingerprintTitle}`]);
    assert.deepEqual(state.settings['hidden-accounts'], [`go:${work}`, `go:${fingerprintTitle}`]);
    assert.deepEqual(state.settings['topbar-metrics'], [`go:${work}:5h`, `go:${fingerprintTitle}:7d`]);
    const layoutWrite = log.finished.find(entry => entry.path === '/api/layout');
    assert.deepEqual(layoutWrite.payload.layout.providers.map(provider => provider.id),
        [`go:${work}`, `go:${fingerprintTitle}`]);
    assert.deepEqual(layoutWrite.payload.settings['hidden-accounts'],
        [`go:${work}`, `go:${fingerprintTitle}`]);
    const pinWrite = log.finished.find(entry => entry.path === '/api/settings');
    assert.deepEqual(pinWrite.payload.value, [`go:${work}:5h`, `go:${fingerprintTitle}:7d`]);

    const secondState = structuredClone(serverState);
    secondState.settings = structuredClone(state.settings);
    const secondLoad = installServer({serverState: secondState});
    await store.loadState();
    assert.equal(secondLoad.finished.length, 0, 'second load must issue no migration writes');
});

test('a later layout edit keeps ambiguous account entries and prunes removed entries', async () => {
    const work = '6ab9f1eb8f7d';
    const ambiguous = 'deadbeefcafe';
    const accounts = [
        {index: 1, title: 'Work', workspaceId: work},
        {index: 2, title: ambiguous, workspaceId: '015f7e6bc5ae'},
    ];
    const serverState = goData({
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [
                {id: 'go:Work', gaugeColumns: 2, order: ['7d', '5h'], col: 1, row: 2},
                {id: `go:${ambiguous}`, gaugeColumns: 1, order: ['30d'], col: 0, row: 0},
                {id: 'go:Removed', gaugeColumns: 1, order: ['5h'], col: 2, row: 1},
            ],
        }),
    }, accounts);
    const log = installServer({serverState});
    await store.loadState();
    assert.deepEqual(
        JSON.parse(state.settings['popup-layout']).providers.map(provider => provider.id),
        [`go:${work}`, `go:${ambiguous}`, 'go:Removed']);

    await store.saveLayoutColumns(2);
    const layoutWrite = log.finished.filter(entry => entry.path === '/api/layout').at(-1);
    const ids = layoutWrite.payload.layout.providers.map(provider => provider.id);
    assert.ok(ids.includes(`go:${ambiguous}`), 'preserve the ambiguous legacy layout entry');
    assert.ok(ids.includes(`go:${work}`), 'keep the current fingerprint card');
    assert.ok(!ids.includes('go:Removed'), 'prune a removed non-ambiguous account');
    assert.deepEqual(
        JSON.parse(state.settings['popup-layout']).providers.map(provider => provider.id), ids);
});

test('loadState prunes stale hidden entries with only an ambiguous account', async () => {
    const title = 'deadbeefcafe';
    const account = {index: 1, title, workspaceId: '015f7e6bc5ae'};
    const serverState = goData({
        'hidden-accounts': [`go:${title}`, 'go:Removed'],
        'topbar-metrics': [`go:${title}:7d`, 'go:Removed:5h'],
        'popup-layout': JSON.stringify({
            version: 1, columns: 3,
            providers: [{id: `go:${title}`, gaugeColumns: 1, order: ['30d'], col: 0, row: 0}],
        }),
    }, [account]);
    const log = installServer({serverState});
    await store.loadState();
    assert.deepEqual(state.settings['hidden-accounts'], [`go:${title}`]);
    assert.deepEqual(state.settings['topbar-metrics'], [`go:${title}:7d`]);
    assert.deepEqual(
        JSON.parse(state.settings['popup-layout']).providers.map(provider => provider.id),
        [`go:${title}`]);
    assert.deepEqual(log.finished.map(entry => entry.payload.key), ['hidden-accounts', 'topbar-metrics']);

    const secondState = structuredClone(serverState);
    secondState.settings = structuredClone(state.settings);
    const secondLoad = installServer({serverState: secondState});
    await store.loadState();
    assert.equal(secondLoad.finished.length, 0, 'second load must issue no migration writes');
});

test('loadState migrates duplicate-title and sanitizer-collision ids end to end', async () => {
    // The plain settings endpoint rejects popup-layout, as the real one does.
    const fail = entry => entry.path === '/api/settings' && entry.payload?.key === 'popup-layout';
    const cases = [
        {
            accounts: [
                {title: 'Work', workspaceId: 'aaaaaa111111'},
                {title: 'Work', workspaceId: 'bbbbbb222222'},
            ],
            saved: ['go:Work', 'go:Work#bbbbbb'],
            expected: ['go:aaaaaa111111', 'go:bbbbbb222222'],
        },
        {
            accounts: [
                {title: 'a_b', workspaceId: '111111111111'},
                {title: 'a b', workspaceId: '222222222222'},
            ],
            // 'a b' sorts before 'a_b', so it owned the plain suffix before.
            saved: ['go:a_b#2', 'go:a_b'],
            expected: ['go:111111111111', 'go:222222222222'],
        },
    ];
    for (const [index, item] of cases.entries()) {
        const serverState = goData({
            'popup-layout': JSON.stringify({version: 1, columns: 3, providers: item.saved.map((id, position) => ({
                id, gaugeColumns: 1, order: ['5h'], col: position, row: 0,
            }))}),
        }, item.accounts);
        const log = installServer({serverState, fail});
        await store.loadState();
        assert.deepEqual(
            JSON.parse(state.settings['popup-layout']).providers.map(provider => provider.id),
            item.expected, `case ${index}`);
        const layoutWrite = log.finished.find(entry => entry.path === '/api/layout');
        assert.ok(layoutWrite, `case ${index}: the migrated layout is persisted`);
        assert.deepEqual(
            layoutWrite.payload.layout.providers.map(provider => provider.id),
            item.expected, `case ${index}`);
    }
});

// ===== Saved Codex accounts (issue #54) =====

const CODEX_FP1 = 'a1b2c3d4e5f6';
const CODEX_FP2 = 'b2c3d4e5f6a1';
const CODEX_WORK = `codex:${CODEX_FP1}`;
const CODEX_HOME = `codex:${CODEX_FP2}`;

function codexData(extra = {}, accounts = [
    {index: 1, title: 'Work', workspaceId: CODEX_FP1},
    {index: 2, title: 'Home', workspaceId: CODEX_FP2},
], providers = ['claude', 'codex']) {
    const data = baseData({
        providers,
        'provider-order': ['claude', 'codex', 'zai'],
        'metric-options': ['claude:5h', 'codex:5h', 'codex:7d'],
        'hidden-accounts': [],
        ...extra,
    });
    data.providers = [
        {id: 'claude', title: 'Claude'},
        {id: 'codex', title: 'Codex'},
        {id: 'zai', title: 'Z.ai'},
    ];
    data.codexAccounts = accounts;
    return data;
}

test('saved Codex accounts give one card per account with stable fingerprint ids', () => {
    hydrate(codexData());
    assert.deepEqual(store.accountOptions('codex'),
        [{id: CODEX_FP1, label: 'Work'}, {id: CODEX_FP2, label: 'Home'}]);
    const cards = store.accountCards('codex');
    assert.deepEqual(cards.map(card => card.id), [CODEX_WORK, CODEX_HOME]);
    assert.deepEqual(store.layoutCards().filter(card => card.providerId === 'codex')
        .map(card => card.id), [CODEX_WORK, CODEX_HOME]);
    // Saved accounts replace the remembered workspace cards of the browser sign-in.
    assert.ok(!store.layoutCards().some(card => card.id.startsWith('codex:ws-')));
});

test('a Codex account rename keeps its layout card id', () => {
    hydrate(codexData());
    const before = store.accountCards('codex').map(card => card.id);
    hydrate(codexData({}, [
        {index: 1, title: 'Office', workspaceId: CODEX_FP1},
        {index: 2, title: 'Home', workspaceId: CODEX_FP2},
    ]));
    assert.deepEqual(store.accountCards('codex').map(card => card.id), before);
});

test('without saved accounts Codex falls back to the workspace cards', () => {
    const data = codexData({'codex-workspaces': []}, [], ['claude', 'codex']);
    data.workspaces = [{id: 'ws-a', label: 'Business · me@example.com'}];
    hydrate(data);
    assert.deepEqual(store.accountOptions('codex'), []);
    assert.deepEqual(store.layoutCards().filter(card => card.providerId === 'codex')
        .map(card => card.id), ['codex:ws-a']);
    assert.deepEqual(store.enabledCardIds(), ['claude', 'codex:ws-a']);
});

test('an unreadable codex.conf prunes nothing and keeps the workspace cards', () => {
    const data = codexData({}, []);
    data.workspaces = [{id: 'ws-a', label: 'Business'}];
    data.codexAccountsError = 'codex.conf could not be read';
    hydrate(data);
    assert.equal(store.cardWorkspaceIds().codex, null);
    const view = {columns: 3, providers: [{id: 'claude', gaugeColumns: 1, order: []}]};
    const raw = JSON.stringify({columns: 3, providers: [
        {id: CODEX_WORK, gaugeColumns: 1, order: []},
        {id: 'codex:ws-a', gaugeColumns: 1, order: []},
    ]});
    assert.deepEqual(
        store.mergeDisabledProviders(view, raw, ['claude', 'codex'],
            store.legacyCardIds(), store.cardWorkspaceIds()).providers.map(p => p.id),
        ['claude', CODEX_WORK, 'codex:ws-a']);
});

test('gone codex accounts are pruned, known ones kept', () => {
    const view = {columns: 3, providers: [{id: 'claude', gaugeColumns: 1, order: []}]};
    const raw = JSON.stringify({columns: 3, providers: [
        {id: CODEX_WORK, gaugeColumns: 1, order: []},
        {id: 'codex:gone', gaugeColumns: 1, order: []},
    ]});
    hydrate(codexData());
    assert.deepEqual(store.cardWorkspaceIds().codex, [CODEX_FP1, CODEX_FP2]);
    assert.deepEqual(
        store.mergeDisabledProviders(view, raw, ['claude', 'codex'],
            store.legacyCardIds(), store.cardWorkspaceIds()).providers.map(p => p.id),
        ['claude', CODEX_WORK]);
});

test('toggleAccount hides and shows Codex account cards through hidden-accounts', async () => {
    installServer();
    hydrate(codexData());
    await store.toggleAccount('codex', CODEX_FP2, false);
    assert.deepEqual(state.settings['hidden-accounts'], [`codex:${CODEX_FP2}`]);
    assert.deepEqual(
        store.shownAccountCards('codex').map(card => card.id), [CODEX_WORK]);
    assert.equal(store.toggleAccount('codex', CODEX_FP1, false), null);
    await store.toggleAccount('codex', CODEX_FP2, true);
    assert.deepEqual(state.settings['hidden-accounts'], []);
});

test('saved Codex accounts are the cards the popup enables', () => {
    hydrate(codexData({'hidden-accounts': [`codex:${CODEX_FP2}`]}));
    assert.deepEqual(store.enabledCardIds(), ['claude', CODEX_WORK]);
});

test('saveCodexAccounts updates the list and prunes hidden entries of gone accounts', async () => {
    const writes = [];
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = body ? JSON.parse(body) : null;
        if (path === '/api/codex-accounts') {
            return {ok: true, json: async () => ({accounts: [
                {index: 1, title: 'Work', workspaceId: CODEX_FP1},
            ]})};
        }
        writes.push({path, payload});
        return {ok: true, json: async () => ({key: payload?.key, value: payload?.value, ok: true})};
    };
    hydrate(codexData({'hidden-accounts': [`codex:${CODEX_FP2}`, 'go:x']}));
    await store.saveCodexAccounts([{index: 1, title: 'Work'}], []);
    await sleep(0);
    assert.deepEqual(state.settings['hidden-accounts'], ['go:x']);
    assert.deepEqual(state.data.codexAccounts, [
        {index: 1, title: 'Work', workspaceId: CODEX_FP1},
    ]);
    assert.deepEqual(
        store.layoutCards().filter(card => card.providerId === 'codex').map(card => card.id),
        [CODEX_WORK]);
});

test('cardSelectionSettings moves Codex card drops into hidden-accounts', () => {
    hydrate(codexData());
    const settings = store.cardSelectionSettings(['claude', CODEX_WORK]);
    assert.deepEqual(settings['hidden-accounts'], [`codex:${CODEX_FP2}`]);
});

test('a Codex account rename keeps the exact nonempty layout card id', () => {
    hydrate(codexData());
    const before = store.accountCards('codex').map(card => card.id);
    assert.deepEqual(before, [CODEX_WORK, CODEX_HOME]);
    hydrate(codexData({}, [
        {index: 1, title: 'Office', workspaceId: CODEX_FP1},
        {index: 2, title: 'Home', workspaceId: CODEX_FP2},
    ]));
    const after = store.accountCards('codex').map(card => card.id);
    assert.deepEqual(after, [CODEX_WORK, CODEX_HOME]);
    assert.deepEqual(after, before);
});

test('workspace layouts survive a browser -> saved accounts -> browser round-trip', () => {
    const view = {columns: 3, providers: []};
    const raw = JSON.stringify({columns: 3, providers: [
        {id: 'codex:ws-a', gaugeColumns: 2, order: ['5h', '7d'], title: 'Browser office'},
    ]});
    const known = ['claude', 'codex'];
    // Browser mode: the remembered workspace card is active and saved.
    const browserData = codexData({'codex-workspaces': []}, [], known);
    browserData.workspaces = [{id: 'ws-a', label: 'Business'}];
    let merged = store.mergeDisabledProviders(
        view, raw, known, store.legacyCardIds(browserData), store.cardWorkspaceIds(browserData));
    assert.deepEqual(merged.providers.map(provider => provider.id), ['codex:ws-a']);

    // Account mode renders the account cards, but a save keeps the remembered
    // workspace entry: cardWorkspaceIds is the union of both modes.
    const accountData = codexData({}, undefined, known);
    accountData.workspaces = [{id: 'ws-a', label: 'Business'}];
    assert.deepEqual(
        store.layoutCards(accountData).filter(card => card.providerId === 'codex')
            .map(card => card.id),
        [CODEX_WORK, CODEX_HOME]);
    merged = store.mergeDisabledProviders(
        view, JSON.stringify(merged), known,
        store.legacyCardIds(accountData), store.cardWorkspaceIds(accountData));
    const kept = merged.providers.find(provider => provider.id === 'codex:ws-a');
    assert.ok(kept, 'the account-mode save pruned the browser workspace layout');
    assert.equal(kept.title, 'Browser office');
    assert.deepEqual(kept.order, ['5h', '7d']);

    // Removing the accounts brings the workspace selection back, layout intact.
    merged = store.mergeDisabledProviders(
        view, JSON.stringify(merged), known,
        store.legacyCardIds(browserData), store.cardWorkspaceIds(browserData));
    assert.deepEqual(merged.providers.map(provider => provider.id), ['codex:ws-a']);
});
