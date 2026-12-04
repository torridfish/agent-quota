// Top bar icon severity: the icon must never look healthier than the worst
// gauge it is supposed to represent, and a pinned window must be able to drive
// the icon on its own (a dozen full providers used to average a nearly spent
// window back to green).

import assert from 'node:assert/strict';
import test from 'node:test';

import {
    stateFromRemaining,
    topbarIconState,
    topbarMetricKey,
    topbarMetrics,
} from '../gnome-shell-extension/meter-layout.js';

const THRESHOLDS = {warning_threshold: 30, critical_threshold: 10};

function status(key, plan, metrics, extra = {}) {
    return {key, name: key, plan, metrics, ...extra};
}

function gauge(label, pct, extra = {}) {
    return {label, pct, is_remaining: true, ...extra};
}

// The shape that motivated the feature: many gauges near 100, one at 8.
const SCREENSHOT = [
    status('claude', 'Team', [gauge('5h', 100), gauge('7d', 88), gauge('Fable 7d', 88)]),
    status('copilot', 'Business', [gauge('5h', 100), gauge('7d', 100)]),
    status('go', '', [gauge('5h', 100), gauge('7d', 91), gauge('30d', 96)]),
    status('zai', 'Pro', [gauge('5h', 100), gauge('7d', 8)]),
    status('gemini', 'Pro', [gauge('Gemini 5h', 100), gauge('Gemini 7d', 99), gauge('Agron 7d', 23),
        gauge('C/C 5h', 100), gauge('C/C 7d', 85)]),
];

test('worst mode reports the least healthy gauge, not the mean', () => {
    const mean = topbarIconState(SCREENSHOT, {mode: 'average', thresholds: THRESHOLDS});
    assert.equal(mean, 'ok', 'mean of the screenshot is still green');
    assert.equal(
        topbarIconState(SCREENSHOT, {mode: 'worst', thresholds: THRESHOLDS}),
        'critical',
    );
});

test('worst mode falls back to warning when nothing is critical', () => {
    const statuses = [status('claude', 'Pro', [gauge('5h', 100), gauge('7d', 23)])];
    assert.equal(topbarIconState(statuses, {mode: 'worst', thresholds: THRESHOLDS}), 'warning');
});

test('neutral mode never colours the icon', () => {
    assert.equal(topbarIconState(SCREENSHOT, {mode: 'neutral', thresholds: THRESHOLDS}), 'neutral');
});

test('a pay-as-you-go gauge at 95% spent turns the icon critical on its own', () => {
    const statuses = [status('openrouter', 'API', [
        {label: 'Spend', pct: 95, is_remaining: false},
    ])];
    assert.equal(topbarIconState(statuses, {mode: 'average', thresholds: THRESHOLDS}), 'critical');
    assert.equal(topbarIconState(statuses, {mode: 'worst', thresholds: THRESHOLDS}), 'critical');
});

test('average mode inverts spend metrics before averaging', () => {
    // 92% of the budget is spent, so only 8% remains: critical, not healthy.
    const statuses = [status('openrouter', 'API', [
        {label: 'Spend', pct: 92, is_remaining: false},
    ])];
    assert.equal(topbarIconState(statuses, {mode: 'average', thresholds: THRESHOLDS}), 'critical');
});

test('average mode mixes windows only after normalizing polarity', () => {
    const statuses = [status('mix', '', [
        gauge('5h', 100),
        {label: 'Spend', pct: 80, is_remaining: false},
    ])];
    // (100 + 20) / 2 = 60 -> ok
    assert.equal(topbarIconState(statuses, {mode: 'average', thresholds: THRESHOLDS}), 'ok');
});

test('the backend state wins over a local re-derivation', () => {
    const statuses = [status('zen', '', [
        {label: 'Balance', pct: 95, is_remaining: false, state: 'critical'},
    ])];
    const entries = topbarMetrics(statuses, [], null);
    assert.equal(entries[0].state, 'critical');
    assert.equal(topbarIconState(statuses, {mode: 'worst'}), 'critical');
});

test('pinned gauges replace the visible scope', () => {
    const pinned = [topbarMetricKey(SCREENSHOT[0], '5h')];
    assert.equal(
        topbarIconState(SCREENSHOT, {mode: 'worst', pinned, thresholds: THRESHOLDS}),
        'ok',
        'the pinned Team 5h window is full',
    );
    const zai = [topbarMetricKey(SCREENSHOT[3], '7d')];
    assert.equal(
        topbarIconState(SCREENSHOT, {mode: 'worst', pinned: zai, thresholds: THRESHOLDS}),
        'critical',
    );
});

test('a pinned gauge that is missing leaves the icon uncoloured', () => {
    const pinned = ['claude:Team:7d'];
    const statuses = [status('claude', 'Team', [gauge('5h', 8)])];
    assert.equal(topbarIconState(statuses, {mode: 'worst', pinned, thresholds: THRESHOLDS}), 'neutral');
});

test('pinned keys separate the Team and Business cards', () => {
    const team = status('claude', 'Team', [gauge('5h', 100)]);
    const business = status('claude', 'Business', [gauge('5h', 8)]);
    const statuses = [team, business];
    assert.notEqual(topbarMetricKey(team, '5h'), topbarMetricKey(business, '5h'));
    // Team stays green while Business goes red for the same gauge label.
    assert.equal(
        topbarIconState(statuses, {mode: 'worst', pinned: [topbarMetricKey(team, '5h')], thresholds: THRESHOLDS}),
        'ok',
    );
    assert.equal(
        topbarIconState(statuses, {mode: 'worst', pinned: [topbarMetricKey(business, '5h')], thresholds: THRESHOLDS}),
        'critical',
    );
});

test('workspace_id wins over plan in the pin key', () => {
    const statuses = status('codex', 'Team', [gauge('5h', 40)], {workspace_id: 'ws_1'});
    assert.equal(topbarMetricKey(statuses, '5h'), 'codex:ws_1:5h');
});

test('muted gauges never drive the icon', () => {
    const entries = topbarMetrics([status('claude', 'Team', [
        gauge('5h', 8, {muted: true}),
        gauge('7d', 100),
    ])], [], THRESHOLDS);
    assert.equal(entries.length, 1);
    assert.equal(topbarIconState([status('claude', 'Team', [gauge('5h', 8, {muted: true}), gauge('7d', 100)])],
        {mode: 'worst', thresholds: THRESHOLDS}), 'ok');
});

test('metrics without a percentage are ignored', () => {
    const entries = topbarMetrics([status('claude', 'Team', [
        {label: 'Credits', pct: null, is_remaining: true},
    ])], [], THRESHOLDS);
    assert.deepEqual(entries, []);
});

test('state is taken from the backend when present and derived otherwise', () => {
    const withState = topbarMetrics([status('claude', 'Team', [
        gauge('5h', 100, {state: 'critical'}),
    ])], [], THRESHOLDS);
    assert.equal(withState[0].state, 'critical');

    const derived = topbarMetrics([status('claude', 'Team', [gauge('5h', 12)])], [], THRESHOLDS);
    assert.equal(derived[0].state, 'warning');
});

test('stateFromRemaining honours custom thresholds', () => {
    assert.equal(stateFromRemaining(25, {warning_threshold: 25, critical_threshold: 5}), 'warning');
    assert.equal(stateFromRemaining(5, {warning_threshold: 25, critical_threshold: 5}), 'critical');
    assert.equal(stateFromRemaining(26, {warning_threshold: 25, critical_threshold: 5}), 'ok');
    assert.equal(stateFromRemaining(null, THRESHOLDS), 'ok');
    assert.equal(stateFromRemaining('not-a-number', THRESHOLDS), 'ok');
});

test('an inverted or equal payload pair cannot let red swallow amber', () => {
    // Same rule as the CLI's _normalize_threshold_pair: the payload is
    // normalized by the backend, but a strange one must stay safe.
    const inverted = {warning_threshold: 5, critical_threshold: 20};
    assert.equal(stateFromRemaining(15, inverted), 'warning');
    assert.equal(stateFromRemaining(3, inverted), 'critical');
    assert.equal(stateFromRemaining(25, inverted), 'ok');
    const equal = {warning_threshold: 10, critical_threshold: 10};
    assert.equal(stateFromRemaining(10, equal), 'warning');
    assert.equal(stateFromRemaining(9, equal), 'critical');
    // Missing keys fall back to 30/10.
    assert.equal(stateFromRemaining(25, {}), 'warning');
    assert.equal(stateFromRemaining(5, null), 'critical');
});

test('a zero-balance credit gauge never drives or inflates the icon', () => {
    // The real Codex shape: an exhausted balance reports pct 100 as a
    // remaining percentage with insufficient set. It renders grey in the CLI
    // and the popup, so it must not count as a healthy full gauge here
    // (it would inflate `average` and mask real warnings).
    const statuses = [status('codex', 'Business', [
        {label: 'Credits', pct: 100, is_remaining: true, is_credit: true, insufficient: true},
        gauge('5h', 100),
    ])];
    assert.deepEqual(
        topbarMetrics(statuses, [], THRESHOLDS).map(entry => entry.key),
        ['codex:Business:5h'],
    );
    assert.equal(topbarIconState(statuses, {mode: 'worst', thresholds: THRESHOLDS}), 'ok');
    // Alone, an exhausted balance leaves the icon uncoloured.
    const only = [status('codex', 'Business', [
        {label: 'Credits', pct: 100, is_remaining: true, is_credit: true, insufficient: true},
    ])];
    assert.equal(topbarIconState(only, {mode: 'worst', thresholds: THRESHOLDS}), 'neutral');
    assert.equal(topbarIconState(only, {mode: 'average', thresholds: THRESHOLDS}), 'neutral');
});

test('empty status list leaves the icon uncoloured', () => {
    assert.equal(topbarIconState([], {mode: 'worst', thresholds: THRESHOLDS}), 'neutral');
    assert.equal(topbarIconState(undefined, {mode: 'average', thresholds: THRESHOLDS}), 'neutral');
});

test('every pinned gauge missing from the payload is an empty scope', () => {
    const statuses = [status('claude', 'Team', [gauge('5h', 8)])];
    assert.equal(
        topbarIconState(statuses, {mode: 'worst', pinned: ['zai:Pro:7d'], thresholds: THRESHOLDS}),
        'neutral',
    );
    // A pinned gauge that IS present keeps its own verdict.
    assert.equal(
        topbarIconState(statuses, {mode: 'worst', pinned: ['claude:Team:5h'], thresholds: THRESHOLDS}),
        'critical',
    );
});
