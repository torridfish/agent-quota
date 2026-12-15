// Regressions for the GNOME extension helpers introduced after the PR #4
// review: credential-file parsing must match the Python loaders (F7), reset
// display must tolerate providers missing from the schema (F1), and the
// provider lists in extension.js/prefs.js must stay consistent with the
// schema (F1).

import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

function loadModule(name) {
    const source = readFileSync(
        new URL(`../gnome-shell-extension/${name}`, import.meta.url),
        'utf8',
    );
    return import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
}

// reset-display.js imports meter-layout.js, so load it from disk (a data: URL cannot resolve relative imports).
const {resetText, resetTextGlobal, shouldShowReset, shouldShowResetGlobal} =
    await import('../gnome-shell-extension/reset-display.js');
const {providerFailureMessage, providerHeaderLabels, providerPlan, providerTitleOverflows, providerUser} =
    await loadModule('provider-header.js');
const {
    circlePercentText,
    displayMetricValue,
    gaugeArcAngles,
    gaugeHoverText,
    GAUGE_END_ANGLE,
    GAUGE_START_ANGLE,
    constrainThresholdEdit,
    createMetricLabelMigrator,
    filterVisibleMetrics,
    flooredPercent,
    isFullPercent,
    isPercentageMetric,
    mergeMetricOptions,
    mergeWorkspaceOptions,
    MAX_REMEMBERED_WORKSPACES,
    meterFillColor,
    migrateMetricLabel,
    normalizeProviderOrder,
    normalizeThresholds,
    orderProviderStatuses,
    parseMetricOptions,
    parseWorkspaceOptions,
    textMetricCellHeight,
    thresholdState,
    widgetCellHeight,
    wrappedLineCount,
} = await loadModule('meter-layout.js');
const {gaugeTone} = await import('../gnome-shell-extension/web-settings/gauge-preview.js');

// --- F1: reset display tolerates providers missing from the schema ---

function prefsFor(knownKeys, values = {}) {
    return {
        has: key => knownKeys.includes(key),
        getBoolean: key => values[key] ?? false,
    };
}

test('schema-unknown provider renders text metrics without touching gsettings', () => {
    const prefs = prefsFor(['show-reset-when-full-claude']);
    const moonshotMetric = {label: 'Balance', value: '$4.20', pct: null, reset: '—'};
    assert.equal(shouldShowReset(prefs, moonshotMetric, 'moonshot'), false);
    assert.equal(resetText(prefs, moonshotMetric, 'moonshot'), '—');
});

test('schema-unknown provider with a full percentage falls back to no reset', () => {
    const prefs = prefsFor([], {'show-reset-when-full-moonshot': true});
    const metric = {label: 'Credits', value: '100%', pct: 100, reset: '—'};
    // The key exists in neither the schema (has() is false) nor gsettings.
    assert.equal(shouldShowReset(prefs, metric, 'moonshot'), false);
    assert.equal(resetText(prefs, metric, 'moonshot'), '—');
});

test('known provider honours the show-reset-when-full preference', () => {
    const key = 'show-reset-when-full-claude';
    const full = {label: '7d', value: '100%', pct: 100, reset: '—'};
    assert.equal(shouldShowReset(prefsFor([key], {[key]: true}), full, 'claude'), true);
    assert.equal(resetText(prefsFor([key], {[key]: true}), full, 'claude'), 'No reset scheduled');
    assert.equal(shouldShowReset(prefsFor([key], {[key]: false}), full, 'claude'), false);
    assert.equal(resetText(prefsFor([key], {[key]: false}), full, 'claude'), '—');
});

test('metrics with a scheduled reset always show it', () => {
    const prefs = prefsFor([]);
    const metric = {label: '5h', value: '20%', pct: 20, reset: 'in 3h'};
    assert.equal(shouldShowReset(prefs, metric, 'codex'), true);
    assert.equal(resetText(prefs, metric, 'codex'), 'in 3h');
});

// --- popup header user-information switch ---

const accountStatus = {
    key: 'claude',
    name: 'Claude',
    plan: 'Max 5x',
    user: 'person@example.com',
    source: 'browser cookies',
};

test('provider plan replaces the provider name and can hide org names', () => {
    assert.equal(providerPlan(accountStatus), 'Max 5x');
    assert.equal(
        providerPlan({key: 'claude', name: 'Claude', plan: 'Team (Elsa Lab)'}),
        'Team (Elsa Lab)',
    );
    assert.equal(
        providerPlan({key: 'claude', plan: 'Team (Elsa Lab)'}, false),
        'Team',
    );
    assert.equal(
        providerPlan({key: 'codex', plan: 'Business (Studio)'}, false),
        'Business',
    );
    // A saved Claude account title is the user's own text and is never
    // rewritten, even when it ends in parentheses: two accounts titled
    // "Work (EU)" and "Work (US)" must stay distinguishable.
    assert.equal(
        providerPlan({key: 'claude', plan: 'Work (EU)', workspace_id: 'fp-eu'}, false),
        'Work (EU)',
    );
    assert.equal(
        providerPlan({key: 'claude', plan: 'Work (US)', workspace_id: 'fp-us'}, false),
        'Work (US)',
    );
    // The single browser account has no workspace id and keeps the old rule.
    assert.equal(providerPlan({key: 'claude', plan: 'Team (Elsa Lab)'}, false), 'Team');
    // A Codex workspace card still strips the workspace name.
    assert.equal(
        providerPlan({key: 'codex', plan: 'Business (Studio)', workspace_id: 'ws-1'}, false),
        'Business',
    );
    // A saved Codex account title is user text: hiding organization names
    // must not strip a parenthesized part of it.
    assert.equal(
        providerPlan({key: 'codex', account: true, plan: 'Work (EU)'}, false),
        'Work (EU)',
    );
    assert.equal(
        providerPlan({key: 'codex', account: true, plan: 'Business (Studio)'}, true),
        'Business (Studio)',
    );
    // Only Claude and Codex strip workspace suffixes.
    assert.equal(providerPlan({key: 'go', plan: 'Team (Studio)'}, false), 'Team (Studio)');
    assert.equal(providerPlan({key: 'gemini', plan: '', name: 'Gemini'}), 'Gemini');
    assert.equal(providerPlan({plan: null, name: null}), '');
});

test('provider user is shown only when user information is enabled', () => {
    assert.equal(providerUser(accountStatus, true), 'person@example.com');
    assert.equal(providerUser(accountStatus), 'person@example.com');
    assert.equal(providerUser(accountStatus, false), '');
    assert.equal(providerUser({}, true), '');
    assert.equal(providerUser({plan: 'Pro', user: null, source: 'account'}, true), '');
});

test('header rendering never mutates the provider payload', () => {
    const status = {
        key: 'codex',
        name: 'Codex',
        plan: 'Plus',
        user: 'a@b.c',
        source: 'browser cookies',
        metrics: [{label: '7d', value: '80%'}],
    };
    const snapshot = JSON.stringify(status);
    providerPlan(status, true);
    providerPlan(status, false);
    providerUser(status, true);
    providerUser(status, false);
    assert.equal(JSON.stringify(status), snapshot);
});

// --- F1: provider lists stay consistent with the schema ---

const extensionDir = new URL('../gnome-shell-extension/', import.meta.url);
const extensionSource = readFileSync(new URL('extension.js', extensionDir), 'utf8');
const layoutModelSource = readFileSync(
    new URL('layout-model.js', extensionDir), 'utf8');
const prefsSource = readFileSync(new URL('prefs.js', extensionDir), 'utf8');
const webDir = new URL('web-settings/', extensionDir);
const appearanceSource = readFileSync(new URL('appearance.js', webDir), 'utf8');
const settingsSource = readFileSync(new URL('settings.js', webDir), 'utf8');
const webSources = ['gauge-preview.js', 'layout-editor.js', 'providers.js', 'store.js', 'ui.js']
    .map(name => readFileSync(new URL(name, webDir), 'utf8'));
const webSource = [appearanceSource, ...webSources].join('\n');
const providersConfig = JSON.parse(readFileSync(new URL('providers.json', webDir), 'utf8'));
const schema = readFileSync(
    new URL('schemas/org.gnome.shell.extensions.agent-quota.gschema.xml', extensionDir),
    'utf8',
);

function listLiteral(source, name) {
    const match = source.match(String.raw`const ${name} = (?:new Set\()?\[([^\]]*)\]`);
    assert.ok(match, `${name} not found`);
    return match[1].split(',').map(item => item.trim().replaceAll("'", ''));
}

function providerIds(source) {
    const match = source.match(/const PROVIDERS = \[([\s\S]*?)\];/);
    assert.ok(match, 'PROVIDERS not found');
    return [...match[1].matchAll(/id: '([^']+)'/g)].map(match => match[1]);
}

const providerKeys = listLiteral(extensionSource, 'PROVIDER_KEYS');
const prefsIds = providersConfig.providers.map(provider => provider.id);
const defaultProviders = schema.match(/<key name="providers"[\s\S]*?<default>([^<]*)<\/default>/)[1];

test('every extension provider has a reset schema key and default entry', () => {
    assert.ok(providerKeys.includes('moonshot'));
    for (const key of providerKeys) {
        assert.ok(
            schema.includes(`name="show-reset-when-full-${key}"`),
            `schema lacks show-reset-when-full-${key}`,
        );
        assert.ok(defaultProviders.includes(`'${key}'`), `providers default lacks ${key}`);
    }
});

test('preferences cover every extension provider', () => {
    for (const key of providerKeys)
        assert.ok(prefsIds.includes(key), `prefs PROVIDERS lacks ${key}`);
});

test('cookie-browser keys only exist for providers that honour --browser', () => {
    const browserKeys = listLiteral(extensionSource, 'BROWSER_PROVIDER_KEYS');
    assert.ok(!browserKeys.includes('go'), 'Go no longer uses cookie auth');
    for (const key of browserKeys)
        assert.ok(schema.includes(`name="browser-${key}"`), `schema lacks browser-${key}`);
    assert.ok(!schema.includes('name="browser-go"'));
    assert.ok(!schema.includes('name="compact-go-user"'));
});

// --- show-user-info: default-on schema key, preferences switch, and wiring ---

test('show-user-info schema key defaults to true', () => {
    const match = schema.match(/<key name="show-user-info" type="b">([\s\S]*?)<\/key>/);
    assert.ok(match, 'schema lacks show-user-info');
    assert.match(match[1], /<default>true<\/default>/);
    assert.match(match[1], /<summary>[^<]+<\/summary>/);
});

test('web settings expose Show user information under Appearance → Popup', () => {
    assert.match(webSource, /'show-user-info'/);
    assert.match(webSource, /Show user information/);
});

test('providerFailureMessage is independent of the user label', () => {
    const failed = {key: 'codex', state: 'auth_err', error: 'token expired', user: 'me@example.com'};
    // The user label being shown or hidden never changes the failure text.
    assert.equal(providerUser(failed, true), 'me@example.com');
    assert.equal(providerFailureMessage(failed), 'token expired');
    assert.equal(providerUser(failed, false), '');
    assert.equal(providerFailureMessage(failed), 'token expired');
    assert.equal(providerFailureMessage({...failed, state: 'ok'}), '');
    assert.equal(providerFailureMessage({...failed, error: ''}), '');
    assert.equal(providerFailureMessage(null), '');
});

test('show-card-title schema key is boolean and defaults to true', () => {
    const key = schema.match(/<key name="show-card-title" type="b">([\s\S]*?)<\/key>/);
    assert.ok(key, 'schema lacks show-card-title');
    assert.match(key[1], /<default>true<\/default>/);
});

test('header labels follow title visibility and retain individual preferences', () => {
    const status = {key: 'codex', plan: 'Business (Acme)', user: 'me@example.com'};
    assert.deepEqual(providerHeaderLabels(status), {title: 'Business (Acme)', user: 'me@example.com'});
    assert.deepEqual(providerHeaderLabels(status, {showCardTitle: false}), {title: '', user: ''});
    assert.deepEqual(providerHeaderLabels(status, {showOrgName: false}), {title: 'Business', user: 'me@example.com'});
    assert.deepEqual(providerHeaderLabels(status, {showUserInfo: false}), {title: 'Business (Acme)', user: ''});
    assert.deepEqual(providerHeaderLabels({key: 'go', name: 'OpenCode Go'}), {title: 'OpenCode Go', user: ''});
});

test('a one-column header hides a title only when the measured width exceeds the space', () => {
    const headerWidth = 52;
    assert.equal(providerTitleOverflows(1, 96, headerWidth), true);
    assert.equal(providerTitleOverflows(1, 37, headerWidth), false);
    assert.equal(providerTitleOverflows(1, headerWidth, headerWidth), false);
    assert.equal(providerTitleOverflows(1, headerWidth + 0.25, headerWidth), true);
});

test('the overflow rule keeps the title for any wider card', () => {
    assert.equal(providerTitleOverflows(2, 160, 112), false);
    assert.equal(providerTitleOverflows(3, 240, 168), false);
});

test('icon-only failed headers still offer the failure reason on hover', () => {
    const status = {key: 'copilot', name: 'GitHub Copilot', state: 'auth_err', error: 'token expired'};
    assert.deepEqual(providerHeaderLabels(status, {showCardTitle: false}), {title: '', user: ''});
    assert.equal(providerHeaderLabels(status).title, 'GitHub Copilot');
    assert.equal(providerTitleOverflows(1, 110, 52), true);
    assert.equal(providerFailureMessage(status), 'token expired');
    assert.match(extensionSource, /this\._trackTooltip\(titleRow, failure, true\)/);
});

test('floating tooltips wrap long text instead of ellipsizing it', () => {
    assert.match(extensionSource,
        /label\.clutter_text\.ellipsize = Pango\.EllipsizeMode\.NONE;\s*\n\s*global\.stage\.add_child\(label\)/);
    assert.match(extensionSource, /Math\.max\(1, right - minX\)/);
});

test('the popup applies the overflow rule to titled one-column headers', () => {
    assert.match(extensionSource, /providerHeaderLabels\(status, \{\.\.\.options, customTitle: provider\.title\}\)/);
    assert.match(extensionSource, /_addProviderHeader\(container, provider, status, options\)/);
    assert.match(extensionSource, /provider\.w === 1 && Boolean\(title\)/);
    assert.match(extensionSource, /hideTitle = providerTitleOverflows\(provider\.w, naturalWidth, width\)/);
    assert.match(extensionSource, /providerLabel\.destroy\(\);\s*titleRow\.remove_style_class_name\('agent-quota-header-with-label'\)/);
    assert.match(extensionSource, /if \(user && !hideTitle && provider\.w !== 1\)/);
    assert.ok(!/sourceLabel\.destroy\(\)/.test(extensionSource), 'one-column headers keep no user label to destroy');
    assert.match(extensionSource, /accessible_name: accessibleName/);
});

test('Appearance measures titled one-column headers before applying the preview scale', () => {
    assert.match(appearanceSource, /provider\.w === 1 && Boolean\(title\)/);
    assert.match(appearanceSource, /stack\.replaceChildren\(viewport\);[\s\S]*?header\.getBoundingClientRect\(\)\.width[\s\S]*?applyScale\(previewWidth\);/);
    assert.match(appearanceSource, /if \(providerTitleOverflows\(provider\.w, naturalWidths\[index\], width\)\)\s*planLabel\.remove\(\);/);
    assert.ok(!/else if \(userLabel\)/.test(appearanceSource), 'the user label is not appended on one-column cards');
    assert.match(appearanceSource, /const \{x, y, width, height\} = compact \? previewHeader\(provider\) : provider\.header;/);
    assert.match(appearanceSource, /icon\(providerId, providerTitle\(providerId\)\)/);
});

test('leaving Appearance disposes the live preview and its pending redraw', () => {
    assert.match(settingsSource, /if \(activeTab !== 'appearance'\)\s*disposeAppearance\(\);/);
    assert.match(settingsSource, /function renderError\(error\) \{\s*disposeAppearance\(\);/);
    assert.match(appearanceSource, /function renderAppearance\(container\) \{\s*disposeAppearance\(\);/);
    assert.match(appearanceSource, /dispose\(\) \{\s*cancelRedraw\(\);\s*scaleObserver\?\.disconnect\(\);\s*window\.removeEventListener\('scroll', updateStuck\);/);
});

test('extension rerenders from cached data when header settings change', () => {
    // The generic `changed` fallback rerenders from the cached payload.
    assert.match(extensionSource, /this\._settings\.connect\('changed', [^\n]*\n[\s\S]*?this\._renderCurrent\(\);\n        \}\);/);
    assert.match(extensionSource, /_renderCurrent\(\) \{\n        if \(this\._lastPayload\)\n            this\._renderPayload\(this\._lastPayload\);/);
    for (const key of ['show-card-title', 'show-user-info', 'show-org-name']) {
        assert.ok(extensionSource.includes(`get_boolean('${key}')`));
        assert.ok(!extensionSource.includes(`key === '${key}'`));
    }
});

// --- circular gauge helpers, schema, and preferences ---

test('isPercentageMetric distinguishes numeric percentages from text-only balances', () => {
    assert.equal(isPercentageMetric({label: '5h', value: '0%', pct: 0}), true);
    assert.equal(isPercentageMetric({label: '7d', value: '100%', pct: 100}), true);
    assert.equal(isPercentageMetric({label: 'Balance', value: '$4.20', pct: null}), false);
    assert.equal(isPercentageMetric({label: 'Balance', value: '$4.20'}), false);
    assert.equal(isPercentageMetric(null), false);
});

test('parseMetricOptions groups detected bars by provider', () => {
    const grouped = parseMetricOptions([
        'claude:5h',
        'claude:7d',
        'codex:5h',
        'claude:5h',
        'bad-entry',
        'empty:',
    ]);
    assert.deepEqual([...grouped.keys()], ['claude', 'codex']);
    assert.deepEqual(grouped.get('claude'), ['5h', '7d']);
    assert.deepEqual(grouped.get('codex'), ['5h']);
});

test('filterVisibleMetrics hides provider:label entries only', () => {
    const statuses = [
        {key: 'claude', metrics: [{label: '5h'}, {label: '7d'}]},
        {key: 'codex', metrics: [{label: '5h'}]},
    ];
    const visible = filterVisibleMetrics(statuses, ['claude:7d', 'codex:missing']);
    assert.deepEqual(visible[0].metrics.map(metric => metric.label), ['5h']);
    assert.deepEqual(visible[1].metrics.map(metric => metric.label), ['5h']);
    // The original payload is not mutated.
    assert.deepEqual(statuses[0].metrics.map(metric => metric.label), ['5h', '7d']);
});

test('normalizeProviderOrder and orderProviderStatuses sort providers while preserving multi-workspace order', () => {
    assert.deepEqual(
        normalizeProviderOrder(['gemini', 'claude'], ['claude', 'codex', 'gemini', 'go']),
        ['gemini', 'claude', 'codex', 'go'],
    );
    const statuses = [
        {key: 'claude', workspace_id: ''},
        {key: 'codex', workspace_id: 'ws-1'},
        {key: 'codex', workspace_id: 'ws-2'},
        {key: 'gemini', workspace_id: ''},
    ];
    assert.deepEqual(
        orderProviderStatuses(statuses, ['gemini', 'codex', 'claude']).map(s => `${s.key}:${s.workspace_id}`),
        ['gemini:', 'codex:ws-1', 'codex:ws-2', 'claude:'],
    );
    assert.deepEqual(
        orderProviderStatuses(statuses, []).map(s => `${s.key}:${s.workspace_id}`),
        ['claude:', 'codex:ws-1', 'codex:ws-2', 'gemini:'],
    );
});

test('meterFillColor returns palette RGBA tuples for ok, warning, critical, and muted states', () => {
    assert.equal(meterFillColor('ok', true, false).length, 4);
    assert.notDeepEqual(meterFillColor('ok', true, false), meterFillColor('warning', true, false));
    assert.notDeepEqual(meterFillColor('warning', true, false), meterFillColor('critical', true, false));
    assert.deepEqual(meterFillColor('ok', false, false), meterFillColor('critical', true, false));
    assert.notDeepEqual(meterFillColor('ok', true, true), meterFillColor('ok', true, false));
});

test('meterFillColor returns neutral gray for an insufficient balance', () => {
    assert.deepEqual(
        meterFillColor('ok', true, false, true),
        [0x8a / 255, 0x8a / 255, 0x8a / 255, 1.0],
    );
    assert.notDeepEqual(
        meterFillColor('ok', true, true, true),
        meterFillColor('ok', true, true, false),
    );
});

test('circlePercentText floors percentages and honours display modes', () => {
    assert.equal(circlePercentText(100), '100%');
    assert.equal(circlePercentText(89.4), '89%');
    assert.equal(circlePercentText(27.68), '27%');
    assert.equal(circlePercentText(-5), '0%');
    assert.equal(circlePercentText(120), '100%');
    assert.equal(circlePercentText(99.6, 'number'), '99');
    assert.equal(circlePercentText(99.6, 'hidden'), '');
    assert.equal(circlePercentText(99.6, 'bogus'), '99%');
});

test('displayMetricValue floors percentage values but keeps amounts', () => {
    assert.equal(displayMetricValue({label: '5h', value: '99.7%', pct: 99.7}), '99%');
    assert.equal(displayMetricValue({label: '7d', value: '100%', pct: 100}), '100%');
    assert.equal(displayMetricValue({label: 'Credits', value: '1.87 / 10', pct: 19}), '1.87 / 10');
    assert.equal(displayMetricValue({label: 'Credits', value: '0 credits', pct: null}), '0 credits');
});

test('gaugeHoverText reveals precise percentages only in hidden mode', () => {
    const quota = {pct: 99.75, value: '100%', is_remaining: true};
    assert.equal(gaugeHoverText(quota, 'hidden'), '99.75% remaining');
    for (const mode of ['percent', 'number', undefined, 'unknown'])
        assert.equal(gaugeHoverText(quota, mode), '');
    assert.equal(gaugeHoverText({pct: 100 - 99.9, is_remaining: true}, 'hidden'), '0.1% remaining');
    assert.equal(gaugeHoverText({pct: 0, is_remaining: true}, 'hidden'), '0% remaining');
    assert.equal(gaugeHoverText({pct: 100, is_remaining: true}, 'hidden'), '100% remaining');
    assert.equal(gaugeHoverText({pct: 0.00000000001, is_remaining: true}, 'hidden'), '1e-11% remaining');
    assert.equal(gaugeHoverText({pct: 99.99999999999999, is_remaining: true}, 'hidden'),
        '99.99999999999999% remaining');
});

test('gaugeHoverText preserves spend, quota, and credit amounts', () => {
    assert.equal(gaugeHoverText({pct: 61.7, value: '$12.34 / $20', is_remaining: false}, 'hidden'),
        '$12.34 / $20 (61.7% used)');
    assert.equal(gaugeHoverText({pct: 104.5, value: '105%'}, 'hidden'), '104.5% used');
    assert.equal(gaugeHoverText({pct: 42, value: '126 / 300', is_remaining: true}, 'hidden'),
        '126 / 300 (42% remaining)');
    const credit = {pct: 18.7, value: '1.87 / 10', is_remaining: true, is_credit: true};
    assert.equal(gaugeHoverText(credit, 'hidden'), '1.87 / 10 (18.7% remaining)');
    assert.equal(gaugeHoverText({...credit, pct: 0, value: '0 / 10', insufficient: true}, 'hidden'),
        '0 / 10 (0% remaining)');
});

test('gaugeHoverText skips text-only balances and unavailable gauge data', () => {
    const balance = {label: 'Balance', pct: null, value: '$4.20'};
    assert.equal(displayMetricValue(balance), '$4.20');
    const placeholder = {label: '7d', pct: null, value: '', is_remaining: true};
    const unlimited = {label: 'Credits', pct: null, value: 'Unlimited', is_credit: true};
    for (const metric of [balance, placeholder, unlimited, {value: ''}, null, {pct: NaN}, {pct: Infinity}])
        assert.equal(gaugeHoverText(metric, 'hidden'), '');
});

test('gaugeArcAngles keeps the bottom opening fixed and shrinks the remainder', () => {
    assert.equal(gaugeArcAngles(0), null);
    assert.deepEqual(gaugeArcAngles(100), {
        full: true,
        startAngle: GAUGE_START_ANGLE,
        endAngle: GAUGE_END_ANGLE,
    });

    const arc90 = gaugeArcAngles(90);
    const arc50 = gaugeArcAngles(50);
    const arc28 = gaugeArcAngles(28);
    assert.equal(arc90.full, false);
    assert.equal(arc90.startAngle, GAUGE_START_ANGLE);
    assert.equal(arc50.startAngle, GAUGE_START_ANGLE);
    assert.equal(arc28.startAngle, GAUGE_START_ANGLE);
    // As remaining quota drops, the arc shrinks from the right edge back
    // toward the fixed lower-left end of the opening.
    assert.ok(arc90.endAngle > arc50.endAngle);
    assert.ok(arc50.endAngle > arc28.endAngle);
    assert.ok(arc28.startAngle < arc28.endAngle);
    assert.ok(arc90.endAngle - arc90.startAngle < GAUGE_END_ANGLE - GAUGE_START_ANGLE);
});

test('live gauge schema keys remain and the removed bar/classic keys are gone', () => {
    for (const key of ['circle-radius', 'circle-metric-spacing', 'provider-order', 'gauge-percent',
        'gauge-percent-offset', 'gauge-percent-font-size', 'gauge-label-font-size',
        'gauge-reset-font-size', 'show-org-name', 'metric-options', 'hidden-metrics'])
        assert.ok(schema.includes(`name="${key}"`), `schema lacks ${key}`);
    // No UI and no reader after the classic column fallback was removed.
    for (const key of ['meter-style', 'provider-columns', 'provider-layout', 'provider-column-breaks',
        'provider-column-spacing', 'circle-columns', 'popup-width', 'provider-padding', 'header-spacing',
        'metric-spacing', 'circle-provider-padding', 'circle-header-spacing', 'circle-text-position']) {
        assert.ok(!schema.includes(`name="${key}"`), `schema still has ${key}`);
        assert.ok(!extensionSource.includes(`'${key}'`), `extension.js still reads ${key}`);
    }
    assert.ok(!extensionSource.includes('_buildProviderBox'));
    assert.ok(!extensionSource.includes('chunkProviderColumns'));
    assert.ok(!extensionSource.includes('_renderMetrics'));
    assert.match(extensionSource, /get_int\('circle-metric-spacing'\)/);
    assert.ok(!prefsSource.includes('addMeterStyle'));
    assert.ok(!prefsSource.includes('addProviderLayout'));
});

test('a throwing widget renderer leaves an error row instead of a blank popup', () => {
    assert.match(extensionSource, /_replaceMenu\('Cannot render quotas'/);
    assert.match(extensionSource, /logError\(error, 'agent-quota: widget layout failed'\)/);
});

test('remembered Codex workspaces are stored before the layout migration and drive both paths', () => {
    const render = extensionSource.slice(extensionSource.indexOf('    _renderPayload(payload) {'));
    const remember = render.indexOf('this._rememberCodexWorkspaces(statuses)');
    const migrate = render.indexOf('this._migrateWorkspaceLayoutIds(statuses)');
    assert.ok(remember >= 0 && migrate > remember, 'migration must run after remembering workspaces');
    // The migration reads the remembered list, not the filtered statuses.
    const body = extensionSource.slice(extensionSource.indexOf('    _migrateWorkspaceLayoutIds(statuses = []) {'));
    const method = body.slice(0, body.indexOf('    /** Saved gauge order'));
    assert.match(method, /get_strv\('codex-workspace-options'\)/);
    assert.match(method, /codexWorkspaceIds: parseWorkspaceOptions\(/);
    assert.match(layoutModelSource,
        /migrateBareProviderLayoutJson\(poolMigration\.layout, 'codex', codexWorkspaceIds\)/);
    assert.match(extensionSource, /expandFailedWorkspaceStatuses\(/);
});

test('parseWorkspaceOptions reads the stored JSON entries in order and skips bad ones', () => {
    assert.deepEqual(
        parseWorkspaceOptions([
            JSON.stringify({id: 'ws-A', label: 'Team · a'}),
            'not json',
            JSON.stringify({id: '', label: 'x'}),
            JSON.stringify({id: 'ws-B'}),
            JSON.stringify({id: 'ws-C', label: 7}),
        ]),
        [{id: 'ws-A', label: 'Team · a'}, {id: 'ws-B', label: ''}, {id: 'ws-C', label: ''}],
    );
    assert.deepEqual(parseWorkspaceOptions(undefined), []);
});

test('gauge-percent and show-org-name schema keys are wired into prefs and extension', () => {
    const gauge = schema.match(/<key name="gauge-percent" type="s">([\s\S]*?)<\/key>/);
    assert.ok(gauge, 'schema lacks gauge-percent');
    assert.match(gauge[1], /<default>'percent'<\/default>/);
    assert.match(gauge[1], /<choice value="hidden"\/>/);
    assert.match(webSource, /Number inside rings/);
    assert.match(extensionSource, /get_string\('gauge-percent'\)/);
    assert.match(extensionSource, /get_int\('gauge-percent-offset'\)/);
    assert.match(extensionSource, /get_int\('gauge-percent-font-size'\)/);
    assert.match(extensionSource, /get_int\('gauge-label-font-size'\)/);
    assert.match(extensionSource, /get_int\('gauge-reset-font-size'\)/);
    assert.match(webSource, /gauge-percent-offset/);
    assert.match(webSource, /gauge-percent-font-size/);
    assert.match(webSource, /gauge-label-font-size/);
    assert.match(webSource, /gauge-reset-font-size/);
    assert.match(webSource, /Hidden gauges/);
    assert.match(extensionSource, /filterVisibleMetrics\(/);
    assert.match(extensionSource, /_rememberMetricOptions\(/);
    assert.ok(!extensionSource.includes('zipProviderRows'));

    const org = schema.match(/<key name="show-org-name" type="b">([\s\S]*?)<\/key>/);
    assert.ok(org, 'schema lacks show-org-name');
    assert.match(org[1], /<default>true<\/default>/);
    assert.match(extensionSource, /get_boolean\('show-org-name'\)/);
});

// --- widget-style global grid ---

test('widget layout schema and renderer are wired', () => {
    assert.match(schema, /<key name="popup-layout" type="s">/);
    assert.match(schema, /<key name="layout-columns" type="i">/);
    assert.match(schema, /<key name="layout-gap" type="i">/);
    assert.match(schema, /<key name="layout-padding" type="i">/);
    assert.match(schema, /<key name="layout-gauge-spacing" type="i">/);
    assert.match(webSource, /renderLayout/);
    assert.match(webSource, /layout-padding/);
    assert.match(webSource, /layout-gauge-spacing/);
    assert.match(extensionSource, /get_int\('layout-padding'\)/);
    assert.match(extensionSource, /get_int\('layout-gauge-spacing'\)/);
    assert.match(webSource, /gaugeArcAngles\(/);
    assert.match(webSource, /moveGauge\(/);
    assert.match(webSource, /parseLayout\(/);
    assert.match(webSource, /saveChange\(/);
    assert.match(extensionSource, /parseLayoutAtColumns\(/);
    // Workspace-keyed ids: the legacy bare `codex` entry is migrated once, and
    // the migration's own popup-layout and hidden-accounts writes must not
    // trigger a nested render.
    assert.match(extensionSource, /persistMigratedSettings\(/);
    assert.match(extensionSource, /migrateStoredLayout\(stored\)/);
    assert.match(layoutModelSource, /migrateBareProviderLayoutJson\(/);
    assert.match(extensionSource,
        /\(key === 'popup-layout' \|\| key === 'hidden-accounts'\s*\|\| key === 'hidden-pools' \|\| key === 'hidden-metrics'\s*\|\| key === 'topbar-metrics'\)\s*&& this\._migratingLayout/);
    assert.match(extensionSource, /layoutGrid\(/);
    assert.match(extensionSource, /agent-quota-widget-card/);
    assert.match(extensionSource, /Clutter\.FixedLayout/);
    // Layout-only: no user-facing classic switch and no bar mode.
    assert.ok(!prefsSource.includes('Use widget layout'));
    assert.ok(!prefsSource.includes('addMeterStyle'));
    assert.ok(!prefsSource.includes('Progress style'));
    assert.ok(!prefsSource.includes('addProviderLayout'));
    assert.ok(!extensionSource.includes("get_string('popup-layout')\n            &&"));
});

test('widget layout uses one global reset rule', () => {
    const prefs = {
        has: key => key === 'show-reset-when-full-global',
        getBoolean: key => key === 'show-reset-when-full-global',
    };
    const full = {label: '7d', value: '100%', pct: 100, reset: '—'};
    assert.equal(shouldShowResetGlobal(prefs, full), true);
    assert.equal(resetTextGlobal(prefs, full), '-');
    const scheduled = {label: '5h', value: '20%', pct: 20, reset: 'in 2h'};
    assert.equal(shouldShowResetGlobal(prefs, scheduled), true);
    assert.equal(resetTextGlobal(prefs, scheduled), 'in 2h');
    assert.equal(shouldShowResetGlobal({has: () => true, getBoolean: () => false}, full), false);
});

test('global reset helpers tolerate a schema that lacks the global key', () => {
    // An unknown key reaching getBoolean throws in GSettings; has() must guard it.
    const prefs = {
        has: () => false,
        getBoolean: key => {
            throw new Error(`unexpected getBoolean(${key})`);
        },
    };
    const full = {label: '7d', value: '100%', pct: 100, reset: '—'};
    assert.equal(shouldShowResetGlobal(prefs, full), false);
    assert.equal(resetTextGlobal(prefs, full), '—');
    const scheduled = {label: '5h', value: '20%', pct: 20, reset: 'in 2h'};
    assert.equal(shouldShowResetGlobal(prefs, scheduled), true);
    assert.equal(resetTextGlobal(prefs, scheduled), 'in 2h');
});

test('the full rule follows the floored gauge percentage', () => {
    const on = {has: () => true, getBoolean: () => true};
    const off = {has: () => true, getBoolean: () => false};
    const at = (pct, reset) => ({label: '7d', value: `${pct}%`, pct, reset});
    // 99.95 and 99.97 draw as 99% with a not-full arc: the countdown stays
    // visible even when "show reset when full" is off.
    for (const pct of [99.95, 99.97, 99.99]) {
        assert.equal(circlePercentText(pct), '99%');
        assert.equal(shouldShowResetGlobal(off, at(pct, 'in 2h')), true, String(pct));
        assert.equal(shouldShowReset(off, at(pct, 'in 2h'), 'claude'), true, String(pct));
        assert.equal(resetTextGlobal(off, at(pct, 'in 2h')), 'in 2h', String(pct));
        assert.equal(resetText(off, at(pct, 'in 2h'), 'claude'), 'in 2h', String(pct));
        // Without a reset time a not-full metric has nothing to show.
        assert.equal(resetTextGlobal(on, at(pct, '—')), '—', String(pct));
        assert.equal(shouldShowResetGlobal(on, at(pct, '—')), false, String(pct));
    }
    // Only a gauge that reads 100% is full.
    assert.equal(circlePercentText(100), '100%');
    assert.equal(shouldShowResetGlobal(off, at(100, 'in 2h')), false);
    assert.equal(shouldShowResetGlobal(on, at(100, 'in 2h')), true);
    assert.equal(shouldShowResetGlobal(on, at(100, '—')), true);
    assert.equal(resetTextGlobal(on, at(100, '—')), '-');
    assert.equal(shouldShowResetGlobal(off, at(120, '—')), false);
    // Non-percentage metrics are never full.
    const balance = {label: 'bal', value: '$5', pct: null, reset: '—'};
    assert.equal(shouldShowResetGlobal(on, balance), false);
});

test('widget reset text collapses no-reset sentences to a dash', () => {
    const prefs = {has: () => true, getBoolean: () => true};
    const planned = {label: '7d', value: '100%', pct: 100, reset: 'No reset planned'};
    assert.equal(resetTextGlobal(prefs, planned), '-');
    const scheduled = {label: '7d', value: '100%', pct: 100, reset: 'No reset scheduled'};
    assert.equal(resetTextGlobal(prefs, scheduled), '-');
    const missing = {label: '7d', value: '100%', pct: 100, reset: '—'};
    assert.equal(resetTextGlobal(prefs, missing), '-');
});

test('extension seeds initial popup item and enforces subprocess timeout', () => {
    assert.ok(extensionSource.includes('Loading quotas…'));
    assert.ok(extensionSource.includes('SUBPROCESS_TIMEOUT_SECONDS'));
    assert.ok(extensionSource.includes('Promise.allSettled('));
    assert.ok(!extensionSource.includes('Promise.all('));
});

// A GSettings stand-in whose set_* emit `changed::<key>` synchronously, like a
// local write does, so the extension's own handler can re-enter itself.
function fakeSettings(values) {
    const handlers = [];
    const writes = [];
    const fake = {
        values,
        writes,
        get_strv: key => [...values[key]],
        set_strv(key, value) {
            writes.push(key);
            values[key] = [...value];
            for (const handler of handlers)
                handler(key);
        },
        get_string: key => values[key],
        set_string(key, value) {
            writes.push(key);
            values[key] = value;
            for (const handler of handlers)
                handler(key);
        },
        onChanged: handler => handlers.push(handler),
    };
    return fake;
}

test('label migrator rewrites stale hidden-metrics once and is idempotent', () => {
    const settings = fakeSettings({
        'hidden-metrics': ['claude:7d Sonnet', 'go:Weekly', 'codex:5h'],
        'metric-options': [],
        'popup-layout': '',
    });
    const migrate = createMetricLabelMigrator(settings);
    settings.onChanged(key => {
        if (key === 'hidden-metrics')
            migrate(['hidden-metrics']);
    });
    assert.equal(migrate(['hidden-metrics']), 1);
    assert.deepEqual(settings.values['hidden-metrics'], ['claude:Sonnet 7d', 'go:7d', 'codex:5h']);
    // The nested `changed` emission was ignored, and a later echo is a no-op.
    assert.deepEqual(settings.writes, ['hidden-metrics']);
    assert.equal(migrate(['hidden-metrics']), 0);
    assert.deepEqual(settings.writes, ['hidden-metrics']);
});

test('label migrator handles a stale file copy pushed after enable', () => {
    const settings = fakeSettings({'hidden-metrics': ['codex:5h'], 'metric-options': [], 'popup-layout': ''});
    const migrate = createMetricLabelMigrator(settings);
    let handled = 0;
    settings.onChanged(key => {
        if (key !== 'hidden-metrics')
            return;
        handled++;
        migrate(['hidden-metrics']);
    });
    // The settings server later writes old spellings straight into dconf.
    settings.set_strv('hidden-metrics', ['gemini:Claude/GPT 5h', 'gemini:C/C 5h']);
    assert.deepEqual(settings.values['hidden-metrics'], ['gemini:C/C 5h']);
    // push, our migrated write; the nested call from the push handler runs
    // (not yet inside a migration), the one from our write is skipped.
    assert.equal(handled, 2);
    assert.equal(settings.writes.length, 2);
});

test('label migrator migrates the layout and reports errors without throwing', () => {
    const layout = JSON.stringify({columns: 3, providers: [{id: 'claude', order: ['5h', '7d Sonnet']}]});
    const settings = fakeSettings({'hidden-metrics': [], 'metric-options': [], 'popup-layout': layout});
    assert.equal(createMetricLabelMigrator(settings)(), 1);
    assert.deepEqual(JSON.parse(settings.values['popup-layout']).providers[0].order, ['5h', 'Sonnet 7d']);
    const errors = [];
    const broken = createMetricLabelMigrator({get_strv() { throw new Error('boom'); }}, e => errors.push(e.message));
    assert.equal(broken(['hidden-metrics']), 0);
    assert.deepEqual(errors, ['boom']);
    // A failure must not leave the guard stuck.
    assert.equal(broken(['hidden-metrics']), 0);
    assert.equal(errors.length, 2);
});

test('label migrator removes retired Gemini gauges from all saved keys once', () => {
    const settings = fakeSettings({
        'hidden-metrics': ['gemini:Argon 7d', 'gemini:Gemini 5h', 'claude:Argon 7d'],
        'metric-options': ['gemini:ARGON 7d', 'gemini:C/C 7d', 'gemini:Jargon 7d'],
        'popup-layout': JSON.stringify({columns: 3, providers: [
            {id: 'gemini', col: 1, order: ['Argon 7d 2', 'Gemini 5h', 'Claude/GPT 7d']},
            {id: 'claude', col: 0, order: ['Argon 7d']},
        ]}),
    });
    const migrate = createMetricLabelMigrator(settings);

    assert.equal(migrate(), 3);
    assert.deepEqual(settings.values['hidden-metrics'], ['gemini:Gemini 5h', 'claude:Argon 7d']);
    assert.deepEqual(settings.values['metric-options'], ['gemini:C/C 7d', 'gemini:Jargon 7d']);
    assert.deepEqual(JSON.parse(settings.values['popup-layout']), {columns: 3, providers: [
        {id: 'gemini', col: 1, order: ['Gemini 5h', 'C/C 7d']},
        {id: 'claude', col: 0, order: ['Argon 7d']},
    ]});
    assert.equal(migrate(), 0);
});

test('normalizeThresholds keeps red strictly below amber', () => {
    assert.deepEqual(normalizeThresholds(30, 10), {warning: 30, critical: 10});
    assert.deepEqual(normalizeThresholds(30, 90), {warning: 90, critical: 30});
    assert.deepEqual(normalizeThresholds(30, 30), {warning: 30, critical: 29});
    assert.deepEqual(normalizeThresholds(1, 1), {warning: 1, critical: 0});
    assert.deepEqual(normalizeThresholds(undefined, 'x'), {warning: 30, critical: 10});
    assert.deepEqual(normalizeThresholds(500, -5), {warning: 99, critical: 0});
});

test('threshold readers show amber for an inverted hand-edited pair', () => {
    // warning 30, critical 90 would otherwise paint every gauge <= 90% red;
    // swapped, the amber band (30, 90] is back.
    assert.equal(thresholdState(50, 30, 90), 'warning');
    assert.equal(thresholdState(20, 30, 90), 'critical');
    assert.equal(thresholdState(95, 30, 90), 'ok');
    assert.equal(thresholdState(25, 30, 10), 'warning');
    assert.equal(thresholdState(10, 30, 10), 'critical');
    assert.equal(thresholdState(31, 30, 10), 'ok');
    const settings = {'warning-threshold': 30, 'critical-threshold': 90};
    assert.equal(gaugeTone(60, settings), 'warning');
    assert.equal(gaugeTone(60, {}), 'ok');
    assert.equal(gaugeTone(5, {}), 'critical');
});

test('constrainThresholdEdit pushes the other slider to keep red below amber', () => {
    const saved = {'warning-threshold': 30, 'critical-threshold': 10};
    assert.deepEqual(constrainThresholdEdit('warning-threshold', 5, saved),
        {'warning-threshold': 5, 'critical-threshold': 4});
    // The sibling restarts from the saved pair, so dragging back restores it.
    assert.deepEqual(constrainThresholdEdit('warning-threshold', 40, saved),
        {'warning-threshold': 40, 'critical-threshold': 10});
    assert.deepEqual(constrainThresholdEdit('critical-threshold', 60, saved),
        {'warning-threshold': 61, 'critical-threshold': 60});
    assert.deepEqual(constrainThresholdEdit('critical-threshold', 98, saved),
        {'warning-threshold': 99, 'critical-threshold': 98});
    assert.deepEqual(constrainThresholdEdit('warning-threshold', 1, saved),
        {'warning-threshold': 1, 'critical-threshold': 0});
    // Out-of-range input is clamped; an inverted saved pair is normalised first.
    assert.deepEqual(constrainThresholdEdit('warning-threshold', 200, saved),
        {'warning-threshold': 99, 'critical-threshold': 10});
    assert.deepEqual(constrainThresholdEdit('warning-threshold', 95, {'warning-threshold': 30, 'critical-threshold': 90}),
        {'warning-threshold': 95, 'critical-threshold': 30});
});

test('extension wires the hidden-metrics migration and the top bar icon', () => {
    assert.ok(extensionSource.includes("connect('changed::hidden-metrics'"));
    assert.ok(extensionSource.includes('this._settings.disconnect(this._hiddenMetricsSignal)'));
    // The icon severity comes from the payload's per-metric state and the
    // shared [display] thresholds, not from GSettings.
    assert.ok(extensionSource.includes('topbarIconState('));
    assert.ok(extensionSource.includes("_settings.get_string('topbar-icon-mode')"));
    assert.ok(!extensionSource.includes("get_int('warning-threshold')"));
    // Neutral and empty scopes leave the icon uncoloured.
    assert.ok(extensionSource.includes("state && state !== 'neutral'"));
    // The picker only offers gauges the icon can judge, and a pinned scope
    // reaches past the popup's hidden gauges.
    assert.ok(extensionSource.includes('metric.pct === null || metric.pct === undefined || metric.insufficient'));
    assert.ok(extensionSource.includes("this._settings.get_strv('topbar-metrics').length"));
    // A pinned scope still reaches past hidden gauges; the unpinned scope
    // follows the popup, so hidden pool cards contribute nothing to the icon.
    assert.match(extensionSource,
        /\? statuses\n\s*: filterHiddenPoolMetrics\(\n\s*visible, this\._settings\.get_strv\('hidden-pools'\), this\._splitPoolKeys \?\? null\)/);
    // Only providers that are split at render time filter the icon, so a
    // stale hidden entry cannot hide a merged card's gauges.
    assert.match(extensionSource, /this\._splitPoolKeys = new Set\(\[\.\.\.this\._poolSplit\]\n\s*\.filter\(key => this\._visiblePoolOptions\.some\(option => option\.key === key\)\)\)/);
    // The popup expands exactly those keys (with the visible-pool fallback).
    assert.match(extensionSource, /const splitForRender = this\._splitPoolKeys\n\s*\?\? new Set\(\[\.\.\.\(this\._poolSplit \?\? new Set\(\)\)\]/);
});

// --- mergeMetricOptions keeps gauges of providers the Layout editor removed ---

const okStatus = (key, ...labels) => ({key, state: 'ok', metrics: labels.map(label => ({label}))});
const KNOWN = ['claude', 'codex', 'copilot'];

test('mergeMetricOptions keeps remembered gauges of known providers that are not enabled', () => {
    const merged = mergeMetricOptions(['claude:5h', 'claude:7d', 'codex:5h'], [okStatus('codex', '5h')], KNOWN);
    assert.deepEqual(merged, ['codex:5h', 'claude:5h', 'claude:7d']);
});

test('mergeMetricOptions prunes providers that are no longer known', () => {
    const merged = mergeMetricOptions(['gone:5h', 'claude:5h'], [okStatus('codex', '5h')], KNOWN);
    assert.deepEqual(merged, ['codex:5h', 'claude:5h']);
});

test('mergeMetricOptions keeps every remembered provider when no known list is given', () => {
    const merged = mergeMetricOptions(['other:x', 'claude:5h'], [okStatus('codex', '5h')]);
    assert.deepEqual(merged, ['codex:5h', 'other:x', 'claude:5h']);
});

test('mergeMetricOptions replaces fresh providers, keeps failed ones, ignores empty status sets', () => {
    const current = ['claude:5h', 'claude:old', 'codex:5h'];
    assert.deepEqual(
        mergeMetricOptions(current, [okStatus('claude', '5h', '7d'), {key: 'codex', state: 'net_err', metrics: []}], KNOWN),
        ['claude:5h', 'claude:7d', 'codex:5h'],
    );
    assert.deepEqual(mergeMetricOptions(current, [], KNOWN), current);
});

test('retired Gemini gauges stay hidden and disappear from metric options', () => {
    const remembered = ['gemini:Argon 7d', 'gemini:C/C 7d', 'claude:Argon 7d'];
    const reported = [okStatus('gemini', 'Argon 7d', 'C/C 7d'), okStatus('claude', 'Argon 7d')];
    const failed = [{key: 'gemini', state: 'net_err', metrics: []}];

    assert.deepEqual(filterVisibleMetrics(reported), [okStatus('gemini', 'C/C 7d'), reported[1]]);
    assert.deepEqual(parseMetricOptions(remembered), new Map([
        ['gemini', ['C/C 7d']], ['claude', ['Argon 7d']],
    ]));
    assert.deepEqual(mergeMetricOptions(remembered, reported), remembered.slice(1));
    assert.deepEqual(mergeMetricOptions(remembered, failed), remembered.slice(1));
});

// --- mergeWorkspaceOptions keeps workspaces whose fetch failed this cycle ---

const ws = (id, label = id) => JSON.stringify({id, label});

test('mergeWorkspaceOptions keeps a workspace missing from this cycle', () => {
    const merged = mergeWorkspaceOptions([ws('a', 'Plus · a'), ws('b', 'Team · b')], [{id: 'a', label: 'Plus · a'}]);
    assert.deepEqual(merged, [ws('a', 'Plus · a'), ws('b', 'Team · b')]);
});

test('mergeWorkspaceOptions updates labels in place and appends new workspaces', () => {
    const merged = mergeWorkspaceOptions(
        [ws('a', 'old'), ws('b')],
        [{id: 'c', label: 'C'}, {id: 'b', label: 'B new'}],
    );
    assert.deepEqual(merged, [ws('a', 'old'), ws('b', 'B new'), ws('c', 'C')]);
});

test('mergeWorkspaceOptions leaves the stored list alone for an empty fresh list', () => {
    const previous = [ws('a'), 'not json'];
    assert.deepEqual(mergeWorkspaceOptions(previous, []), previous);
    assert.deepEqual(mergeWorkspaceOptions(previous, null), previous);
    assert.deepEqual(mergeWorkspaceOptions(undefined, []), []);
});

test('mergeWorkspaceOptions result is identical to the stored value when nothing changed', () => {
    const previous = [ws('a', 'A'), ws('b', 'B')];
    assert.deepEqual(mergeWorkspaceOptions(previous, [{id: 'b', label: 'B'}, {id: 'a', label: 'A'}]), previous);
});

test('mergeWorkspaceOptions falls back to the id as label, drops unparsable and duplicate entries', () => {
    const merged = mergeWorkspaceOptions([ws('a'), 'garbage', ws('a', 'dup')], [{id: 'z'}, {id: ''}, null]);
    assert.deepEqual(merged, [ws('a'), ws('z')]);
});

test('mergeWorkspaceOptions caps the list, dropping the oldest unseen workspaces first', () => {
    const previous = Array.from({length: 4}, (_, index) => ws(`w${index}`));
    const merged = mergeWorkspaceOptions(previous, [{id: 'w1'}, {id: 'new'}], 4);
    assert.deepEqual(merged, [ws('w1'), ws('w2'), ws('w3'), ws('new')]);
    assert.equal(MAX_REMEMBERED_WORKSPACES, 50);
});

test('mergeWorkspaceOptions never drops a workspace seen this cycle to satisfy the cap', () => {
    const merged = mergeWorkspaceOptions([ws('old'), ws('a')], [{id: 'a'}, {id: 'b'}], 2);
    assert.deepEqual(merged, [ws('a'), ws('b')]);
});

test('flooredPercent absorbs float representation error but nothing real', () => {
    // Remaining derived as 100 - utilization can land just below the whole
    // number; the CLI prints it as 86%.
    const remaining = 85.99999999999999;
    assert.ok(remaining < 86);
    assert.equal(flooredPercent(remaining), 86);
    assert.equal(circlePercentText(remaining), '86%');
    assert.equal(displayMetricValue({label: '5h', value: '86%', pct: remaining}), '86%');
    // Representation-level error below 1e-9 counts as the whole number.
    assert.equal(flooredPercent(99.99999999999999), 100);
    assert.equal(isFullPercent(99.99999999999999), true);
    // Real fractions still floor, and 99.x is never full.
    for (const pct of [99.95, 99.97, 99.99, 99.9999]) {
        assert.equal(flooredPercent(pct), 99, String(pct));
        assert.equal(isFullPercent(pct), false, String(pct));
    }
    assert.equal(flooredPercent(85.5), 85);
    assert.equal(flooredPercent(0.4), 0);
    // Clamped to 0..100, junk reads as 0.
    assert.equal(flooredPercent(100.5), 100);
    assert.equal(flooredPercent(-3), 0);
    assert.equal(flooredPercent(NaN), 0);
    assert.equal(flooredPercent(undefined), 0);
    assert.equal(isFullPercent(null), false);
});

test('legacy Claude labels treat a trailing integer as part of the model name', () => {
    assert.equal(migrateMetricLabel('claude', '7d Sonnet'), 'Sonnet 7d');
    assert.equal(migrateMetricLabel('claude', '7d Sonnet 4'), 'Sonnet 4 7d');
    assert.equal(migrateMetricLabel('claude', '7d Sonnet 4.5'), 'Sonnet 4.5 7d');
    assert.equal(migrateMetricLabel('claude', '7d Claude Design'), 'Claude Design 7d');
    // The bare window's own dedup label is not a model name.
    assert.equal(migrateMetricLabel('claude', '7d 2'), '7d 2');
    assert.equal(migrateMetricLabel('claude', '7d'), '7d');
    // Already current labels and other providers are untouched.
    assert.equal(migrateMetricLabel('claude', 'Sonnet 7d 2'), 'Sonnet 7d 2');
    assert.equal(migrateMetricLabel('codex', '7d Sonnet 2'), '7d Sonnet 2');
});

test('wrappedLineCount word-wraps into the cell and breaks overlong words', () => {
    // 56 px at 11 px text: 8 characters per line.
    assert.equal(wrappedLineCount('', 56, 11), 0);
    assert.equal(wrappedLineCount('   ', 56, 11), 0);
    assert.equal(wrappedLineCount('Balance', 56, 11), 1);
    assert.equal(wrappedLineCount('$5.20', 56, 11), 1);
    assert.equal(wrappedLineCount('a b c d', 56, 11), 1);
    assert.equal(wrappedLineCount('12.00 total', 56, 11), 2);
    assert.equal(wrappedLineCount('abcdefghijklmnopqrst', 56, 11), 3);
    // Wider cells and smaller fonts need fewer lines; the count never drops below 1 for text.
    const value = '12.00 total (0.00 granted, 12.00 topped up)';
    assert.ok(wrappedLineCount(value, 56, 11) > wrappedLineCount(value, 120, 11));
    assert.ok(wrappedLineCount(value, 56, 11) > wrappedLineCount(value, 56, 8));
    assert.equal(wrappedLineCount('x', 0, 11), 1);
});

test('textMetricCellHeight stacks label, value and reset for a balance', () => {
    const base = {label: 'Balance', value: '$5.20', width: 56, labelFontSize: 11, resetFontSize: 10};
    const short = textMetricCellHeight(base);
    // One label line + one value line + padding allowance.
    assert.equal(short, Math.ceil(2 * 11 * 1.3 + 4));
    // A reset row and wrapped long values make it taller.
    assert.ok(textMetricCellHeight({...base, resetText: 'in 3d'}) > short);
    const long = textMetricCellHeight({
        ...base, label: 'USD', value: '12.00 total (0.00 granted, 12.00 topped up)',
    });
    assert.ok(long > short + 4 * 11 * 1.3);
    // The long value needs more room than a ring cell, so the row must grow...
    const ring = widgetCellHeight({radius: 16, labelFontSize: 11, resetFontSize: 10, hasReset: false});
    assert.ok(long > ring);
    // ...while a plain balance fits the ring cell and leaves rows unchanged.
    assert.ok(short <= ring);
    // Spacing is added once, between label and value.
    assert.equal(textMetricCellHeight({...base, spacing: 3}), short + 3);
});

test('the popup hides account cards and migrates the bare go entry to the first Go account', () => {
    const render = extensionSource.slice(extensionSource.indexOf('    _renderPayload(payload) {'));
    const codex = render.indexOf('filterCodexStatuses(');
    const hidden = render.indexOf("filterHiddenAccounts(statuses, this._settings.get_strv('hidden-accounts'))");
    const remember = render.indexOf('this._rememberMetricOptions(statuses)');
    assert.ok(codex >= 0 && hidden > codex && remember > hidden);
    const body = extensionSource.slice(extensionSource.indexOf('    _migrateWorkspaceLayoutIds(statuses = []) {'));
    const method = body.slice(0, body.indexOf('    /** Saved gauge order'));
    assert.match(method, /migrateStoredLayout\(stored\)/);
    assert.match(method, /persistMigratedSettings\(/);
    // The comparison is against the snapshot read before any migration, never
    // an intermediate (pool-migrated) layout.
    assert.ok(!method.includes('const current = poolMigration.layout'));
    assert.match(method, /persistMigratedSettings\(\s*this\._settings, stored, migrateStoredLayout\(stored\)\)/);
    // The account-id chain itself lives in layout-model; title-based entries
    // rename before the bare `go` entry moves, and the top-bar pins follow in
    // the same pass.
    assert.match(layoutModelSource, /status\?\.key === 'go' && status\.workspace_id/);
    assert.match(layoutModelSource,
        /titleMigrated = migrateAccountTitleLayoutJson\(/);
    assert.match(layoutModelSource,
        /migrateBareAccountLayoutJson\(titleMigrated, 'go', goAccountIds\)/);
    assert.match(layoutModelSource,
        /migrateAccountTitleTopbarPins\(\s*'go', goAccounts, poolMigration\.metrics\['topbar-metrics'\]\)/);
    // Claude saved accounts move the bare `claude` entry to their first
    // account card with the same rule (their ids were never title-based).
    assert.match(layoutModelSource, /status\?\.key === 'claude' && status\.workspace_id/);
    assert.match(layoutModelSource,
        /migrateBareAccountLayoutJson\([\s\S]*?'claude', claudeAccountIds\)/);
    assert.doesNotMatch(layoutModelSource, /migrateAccountTitleLayoutJson\([^)]*'claude'/);
    // Account ids are fixed over every account before the hidden ones go.
    const ids = render.indexOf("this._accountLayoutIds = accountLayoutIdMap(statuses, ['go', 'claude', 'codex', 'gemini', 'zen'])");
    assert.ok(ids >= 0 && ids < hidden);
    // Pool-split statuses are expanded before ids are assigned, then the
    // shared pool mapping overrides their ids (the ids the layout page builds).
    const expand = render.indexOf('expandPoolStatuses(');
    const accountIds = render.indexOf(
        'withAccountLayoutIds(\n                poolStatuses, assignLayoutIds(poolStatuses), this._accountLayoutIds)');
    const poolIds = render.indexOf('withPoolLayoutIds(\n            poolStatuses,');
    assert.ok(expand >= 0 && poolIds > expand && accountIds > poolIds);
    // Hidden pool cards stay out of the popup and its split detection.
    assert.match(extensionSource, /isPoolHidden\(option\.key, option\.pool, hiddenPools, option\.workspace \?\? ''\)/);
    // The popup persists the resolved suffix per pool so ids stay stable
    // when another pool appears or disappears.
    // The popup refreshes suffixes through the shared helper and keeps the
    // remembered ones when the provider has no account identity this refresh.
    assert.match(extensionSource, /refreshPoolOptionSuffixes\(\n\s*key, entries,/);
    assert.match(extensionSource, /this\._poolAccountsByKey\?\.\[key\] \?\? \{\}/);
});

// --- Issue #53: pool-split cards ---

const REPO_DIR = new URL('..', import.meta.url).pathname;
const SCHEMA_PATH = `${REPO_DIR}gnome-shell-extension/schemas/org.gnome.shell.extensions.agent-quota.gschema.xml`;

test('a pool-split card derives its label from the pool name; the custom label still wins', () => {
    const plan = {plan: 'Pro', name: 'Gemini', key: 'gemini'};
    const options = {showCardTitle: true, showOrgName: true, showUserInfo: true};
    assert.equal(providerHeaderLabels({...plan, pool: 'C/C'}, options).title, 'C/C');
    assert.equal(providerHeaderLabels({...plan, pool: 'C/C', user: 'a@b.c'}, options).user, 'a@b.c');
    // A user label from #58 overrides the pool name.
    assert.equal(providerHeaderLabels({...plan, pool: 'C/C'}, {...options, customTitle: 'Mine'}).title, 'Mine');
    // A merged card (no pool) keeps the plan label.
    assert.equal(providerHeaderLabels({...plan}, options).title, 'Pro');
});

test('pool identities are remembered per provider in one extension-owned key', () => {
    const schema = readFileSync(SCHEMA_PATH, 'utf8');
    assert.match(schema, /<key name="pool-options" type="as">/);
    const server = readFileSync(`${REPO_DIR}gnome-shell-extension/settings_server.py`, 'utf8');
    assert.match(server, /"pool-options",\n/);
    // The key belongs to the extension: never pushed from or mirrored into
    // config.toml, like the other detected-state keys.
    const owned = server.slice(server.indexOf('EXTENSION_OWNED_KEYS = frozenset({'),
        server.indexOf('})', server.indexOf('EXTENSION_OWNED_KEYS = frozenset({')) + 2);
    assert.match(owned, /"pool-options"/);
    // The popup writes it and ignores its own write echo.
    assert.match(extensionSource, /mergePoolOptions\(\s*this\._settings\.get_strv\('pool-options'\), statuses\)/);
    assert.match(extensionSource, /key === 'pool-options'/);
    // The split state is read from the saved layout against the remembered pools.
    assert.match(extensionSource, /poolSplitKeys\(\s*this\._settings\.get_string\('popup-layout'\),/);
});

test('the layout editor offers split and merge for providers with pools', () => {
    const editor = readFileSync(`${REPO_DIR}gnome-shell-extension/web-settings/layout-editor.js`, 'utf8');
    assert.match(editor, /text: 'Quota pools'/);
    assert.match(editor, /Split \$\{providerTitle\(provider\.id\)\} into pools/);
    assert.match(editor, /Merge \$\{providerTitle\(provider\.id\)\} pools/);
    assert.match(editor, /splitProviderIntoPools\(layout, providerId, data\)/);
    assert.match(editor, /mergeProviderPools\(layout, providerId, data\)/);
});

test('the appearance preview labels a pool card with the pool name', () => {
    const appearance = readFileSync(`${REPO_DIR}gnome-shell-extension/web-settings/appearance.js`, 'utf8');
    assert.match(appearance, /info\.pool \? providerName : \(SAMPLE_PLANS\[providerId\]/);
});

test('hidden pool cards have their own extension-owned setting', () => {
    const schema = readFileSync(SCHEMA_PATH, 'utf8');
    assert.match(schema, /<key name="hidden-pools" type="as">/);
    const server = readFileSync(`${REPO_DIR}gnome-shell-extension/settings_server.py`, 'utf8');
    assert.match(server, /"hidden-pools",\n/);
    const owned = server.slice(server.indexOf('EXTENSION_OWNED_KEYS = frozenset({'),
        server.indexOf('})', server.indexOf('EXTENSION_OWNED_KEYS = frozenset({')) + 2);
    assert.match(owned, /"hidden-pools"/);
    // The layout endpoint accepts it with the other per-card lists.
    assert.match(server, /\{"hidden-metrics", "codex-workspaces", "hidden-accounts", "hidden-pools"\}/);
});
