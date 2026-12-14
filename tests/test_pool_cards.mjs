import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

function loadModule(name, path = '../gnome-shell-extension/') {
    const source = readFileSync(
        new URL(`${path}${name}`, import.meta.url),
        'utf8',
    );
    return import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}`);
}

const layout = await loadModule('layout-model.js');
const {
    accountLayoutIds,
    assignLayoutIds,
    expandPoolStatuses,
    layoutToJson,
    migrateAccountTitleHiddenEntries,
    migrateAccountTitleLayoutJson,
    migrateAccountTitleTopbarPins,
    migrateBareAccountLayoutJson,
    normalizeCardTitle,
    parseLayout,
    parseLayoutAtColumns,
    poolLayoutId,
    poolSplitKeys,
    scopeSuffix,
    setProviderTitle,
} = layout;

const meters = await loadModule('meter-layout.js');
const {
    mergePoolOptions,
    parsePoolOptions,
    poolMetricLabels,
} = meters;

const POOLS = [{key: 'gemini', pool: 'Gemini'}, {key: 'gemini', pool: 'C/C'}];

function geminiStatus({state = 'ok', metrics} = {}) {
    return {
        key: 'gemini',
        name: 'Gemini',
        state,
        error: state === 'ok' ? '' : 'agy is not signed in.',
        metrics: metrics ?? [
            {label: 'Gemini 5h', pct: 85, pool: 'Gemini'},
            {label: 'C/C 5h', pct: 70, pool: 'C/C'},
            {label: 'Gemini 7d', pct: 58, pool: 'Gemini'},
        ],
    };
}

test('pool card ids sanitise the pool name into the layout suffix grammar', () => {
    assert.equal(poolLayoutId('gemini', 'Gemini'), 'gemini:Gemini');
    assert.equal(poolLayoutId('gemini', 'C/C'), 'gemini:C_C');
    // The id stays inside the grammar the settings server validates
    // (`_LAYOUT_ID_SUFFIX`), so a pool card survives a layout save.
    assert.match(poolLayoutId('gemini', 'C/C'), /^[a-z]+:[A-Za-z0-9._:#@+=-]{1,64}$/);
});

test('a scope joins an account id and a pool with @, bounded to 64 characters', () => {
    assert.equal(scopeSuffix('abc123def456', 'C/C'), 'abc123def456@C_C');
    assert.equal(scopeSuffix('abc123def456', ''), 'abc123def456');
    assert.equal(scopeSuffix('', 'C/C'), 'C_C');
    const longWorkspace = 'w'.repeat(80);
    const suffix = scopeSuffix(longWorkspace, 'C/C');
    assert.ok(suffix.length <= 64, `${suffix.length} exceeds the suffix bound`);
    assert.ok(suffix.endsWith('@C_C'));
});

test('assignLayoutIds gives each pool status its pool card id', () => {
    const statuses = expandPoolStatuses([geminiStatus()], ['gemini'], POOLS);
    assert.deepEqual(assignLayoutIds(statuses), ['gemini:Gemini', 'gemini:C_C']);
});

test('assignLayoutIds disambiguates pools that sanitise to the same suffix', () => {
    const statuses = [
        {key: 'gemini', state: 'ok', pool: 'a/b', metrics: []},
        {key: 'gemini', state: 'ok', pool: 'a b', metrics: []},
    ];
    // Raw-id order claims the plain suffix: 'a b' sorts before 'a/b'.
    assert.deepEqual(assignLayoutIds(statuses), ['gemini:a_b#2', 'gemini:a_b']);
});

test('a status with an account id and a pool composes both into one id', () => {
    const statuses = [{key: 'go', workspace_id: 'abc123def456', state: 'ok', pool: 'C/C', metrics: []}];
    assert.deepEqual(assignLayoutIds(statuses), ['go:abc123def456@C_C']);
    // The account id alone still wins when no pool is set.
    assert.deepEqual(
        assignLayoutIds([{key: 'go', workspace_id: 'abc123def456', state: 'ok', metrics: []}]),
        ['go:abc123def456'],
    );
});

test('expandPoolStatuses splits an ok status by pool in first-appearance order', () => {
    const statuses = expandPoolStatuses([geminiStatus()], ['gemini'], POOLS);
    // One card per pool, not one per metric: the pools group their metrics.
    assert.deepEqual(statuses.map(status => status.pool), ['Gemini', 'C/C']);
    assert.deepEqual(statuses[0].metrics.map(metric => metric.label), ['Gemini 5h', 'Gemini 7d']);
    assert.deepEqual(statuses[1].metrics.map(metric => metric.label), ['C/C 5h']);
    // Shared fields stay on every pool status.
    assert.equal(statuses[0].key, 'gemini');
});

test('expandPoolStatuses keeps a payload without pool identities unsplit', () => {
    const status = {key: 'gemini', state: 'ok', metrics: [{label: '5h', pct: 50}]};
    assert.deepEqual(expandPoolStatuses([status], ['gemini'], POOLS), [status]);
    // A single unnamed group is the merged card, whatever the split flag says.
    const pooled = {key: 'gemini', state: 'ok', metrics: [{label: '5h', pct: 50, pool: ''}]};
    assert.deepEqual(expandPoolStatuses([pooled], ['gemini'], POOLS), [pooled]);
});

test('expandPoolStatuses turns a failed status into one placeholder per remembered pool', () => {
    const statuses = expandPoolStatuses([geminiStatus({state: 'auth_err', metrics: []})], ['gemini'], POOLS);
    assert.deepEqual(statuses.map(status => status.pool), ['Gemini', 'C/C']);
    for (const status of statuses) {
        assert.equal(status.state, 'auth_err');
        assert.deepEqual(status.metrics, []);
        assert.equal(status.placeholder, true);
    }
    // Without remembered pools the failed status passes through unchanged.
    const failed = geminiStatus({state: 'auth_err', metrics: []});
    assert.deepEqual(expandPoolStatuses([failed], ['gemini'], []), [failed]);
});

test('statuses of unsplit providers pass through expandPoolStatuses untouched', () => {
    const claude = {key: 'claude', state: 'ok', metrics: [{label: '5h', pool: 'Claude'}]};
    assert.deepEqual(expandPoolStatuses([claude, geminiStatus()], ['gemini'], POOLS)[0], claude);
});

test('poolSplitKeys flags a provider whose layout holds one of its pool ids', () => {
    const raw = JSON.stringify({providers: [{id: 'gemini:Gemini'}, {id: 'claude'}]});
    assert.deepEqual([...poolSplitKeys(raw, POOLS)], ['gemini']);
    // An entry for an unknown pool never splits a provider on its own.
    assert.deepEqual([...poolSplitKeys(raw, [{key: 'gemini', pool: 'Aurora'}])], []);
    // The @-composed account and pool form counts too.
    const composed = JSON.stringify({providers: [{id: 'go:abc123def456@C_C'}]});
    assert.deepEqual([...poolSplitKeys(composed, [{key: 'go', pool: 'C/C'}])], ['go']);
    assert.equal(poolSplitKeys('', POOLS).size, 0);
    assert.equal(poolSplitKeys('not json', POOLS).size, 0);
});

test('a pool card parsed from the saved layout keeps its own shape and label', () => {
    const saved = JSON.stringify({
        columns: 3,
        providers: [
            {id: 'gemini:Gemini', gaugeColumns: 2, order: ['Gemini 5h'], title: 'Gemini window'},
            {id: 'gemini:C_C', gaugeColumns: 1, order: ['C/C 5h']},
        ],
    });
    const ids = ['gemini:Gemini', 'gemini:C_C'];
    const metrics = new Map([
        ['gemini:Gemini', ['Gemini 5h', 'Gemini 7d']],
        ['gemini:C_C', ['C/C 5h']],
    ]);
    const parsed = parseLayout(saved, ids, metrics, {columns: 3, gaugeColumns: 3});
    assert.deepEqual(parsed.providers.map(provider => provider.id), ids);
    // A saved order keeps the labels it had; gauges the backend added since
    // the last save are appended (normalizeMetricOrder).
    assert.deepEqual(parsed.providers[0].order, ['Gemini 5h', 'Gemini 7d']);
    assert.equal(parsed.providers[0].gaugeColumns, 2);
    // The custom label from #58 survives on a pool card; an empty field
    // removes it so the derived pool name shows again.
    assert.equal(parsed.providers[0].title, 'Gemini window');
    const renamed = setProviderTitle(parsed, 'gemini:C_C', 'Claude & GPT');
    assert.equal(renamed.providers[1].title, 'Claude & GPT');
    const cleared = setProviderTitle(parsed, 'gemini:C_C', '');
    assert.equal('title' in cleared.providers[1], false);
    assert.equal(normalizeCardTitle('  pool\tlabel '), 'pool label');
});

test('the layout auto-fits pool cards that have no saved entry yet', () => {
    const ids = ['gemini:Gemini', 'gemini:C_C'];
    const metrics = new Map([
        ['gemini:Gemini', ['Gemini 5h', 'Gemini 7d']],
        ['gemini:C_C', ['C/C 5h']],
    ]);
    const parsed = parseLayoutAtColumns('', ids, metrics, {columns: 3, gaugeColumns: 3});
    assert.deepEqual(parsed.providers.map(provider => provider.id), ids);
    assert.deepEqual(parsed.providers[0].order, ['Gemini 5h', 'Gemini 7d']);
    assert.deepEqual(layoutToJson(parsed), layoutToJson(parseLayoutAtColumns('', ids, metrics, {columns: 3, gaugeColumns: 3})));
});

test('the #59 account migrations leave pool card entries of other providers alone', () => {
    const saved = JSON.stringify({
        columns: 3,
        providers: [
            {id: 'gemini:Gemini', order: ['Gemini 5h']},
            {id: 'go:Work', order: ['7d']},
        ],
    });
    const accounts = [
        {title: 'Work', workspaceId: 'abc123def456'},
        {title: 'Home', workspaceId: '123456abcdef'},
    ];
    const migrated = JSON.parse(migrateAccountTitleLayoutJson(saved, 'go', accounts));
    // The migration renames the saved title entry to the account's current
    // id; the gemini pool entry is untouched.
    assert.deepEqual(
        migrated.providers.map(provider => provider.id),
        ['gemini:Gemini', 'go:abc123def456'],
    );
    // Hidden entries and pins keep the pool provider out of their rewrite.
    const hidden = migrateAccountTitleHiddenEntries('go', accounts, ['go:Work', 'gemini:Gemini']);
    assert.deepEqual(hidden, ['go:abc123def456', 'gemini:Gemini']);
    const pins = migrateAccountTitleTopbarPins('go', accounts, ['go:Work:7d', 'gemini:Pro:Gemini 5h']);
    assert.deepEqual(pins, ['go:abc123def456:7d', 'gemini:Pro:Gemini 5h']);
    // The bare-entry migration never invents a bare pool provider entry.
    const bare = migrateBareAccountLayoutJson(saved, 'go', ['abc123def456', '123456abcdef']);
    assert.ok(JSON.parse(bare).providers.some(provider => provider.id === 'gemini:Gemini'));
});

test('accountLayoutIds is unchanged by pool ids on other providers', () => {
    assert.deepEqual(accountLayoutIds('go', ['abc123def456']), ['go:abc123def456']);
});

test('parsePoolOptions reads the remembered pool-options entries', () => {
    assert.deepEqual(
        parsePoolOptions([
            JSON.stringify({key: 'gemini', pool: 'Gemini'}),
            JSON.stringify({key: 'gemini', pool: 'C/C'}),
            'not json',
            JSON.stringify({key: 'gemini'}),
            JSON.stringify({pool: 'Gemini'}),
        ]),
        [{key: 'gemini', pool: 'Gemini'}, {key: 'gemini', pool: 'C/C'}],
    );
    assert.deepEqual(parsePoolOptions([]), []);
    assert.deepEqual(parsePoolOptions(null), []);
});

test('mergePoolOptions replaces the pools of providers that answered ok', () => {
    const previous = [
        JSON.stringify({key: 'gemini', pool: 'Gemini'}),
        JSON.stringify({key: 'gemini', pool: 'C/C'}),
        JSON.stringify({key: 'gemini', pool: 'Aurora'}),
    ];
    const fresh = [
        {key: 'gemini', state: 'ok', metrics: [{pool: 'C/C'}, {pool: 'Gemini'}, {pool: 'C/C'}]},
        {key: 'claude', state: 'ok', metrics: [{label: '5h'}]},
    ];
    const options = parsePoolOptions(mergePoolOptions(previous, fresh));
    assert.deepEqual(options, [
        {key: 'gemini', pool: 'C/C'},
        {key: 'gemini', pool: 'Gemini'},
    ]);
    // A failed fetch is not evidence a pool is gone.
    const failed = [{key: 'gemini', state: 'net_err', metrics: []}];
    assert.deepEqual(parsePoolOptions(mergePoolOptions(previous, failed)), [
        {key: 'gemini', pool: 'Gemini'},
        {key: 'gemini', pool: 'C/C'},
        {key: 'gemini', pool: 'Aurora'},
    ]);
    // An ok provider that reports no pools at all is pruned.
    const empty = [{key: 'gemini', state: 'ok', metrics: []}];
    assert.deepEqual(mergePoolOptions(previous, empty), []);
    // An absent provider keeps its entries; an empty status set changes nothing.
    assert.deepEqual(parsePoolOptions(mergePoolOptions(previous, [])), [
        {key: 'gemini', pool: 'Gemini'},
        {key: 'gemini', pool: 'C/C'},
        {key: 'gemini', pool: 'Aurora'},
    ]);
});

test('poolMetricLabels picks the labels that start with the pool name', () => {
    const labels = ['Gemini 5h', 'Gemini 7d', 'C/C 5h', 'C/C 7d'];
    assert.deepEqual(poolMetricLabels(labels, 'Gemini'), ['Gemini 5h', 'Gemini 7d']);
    assert.deepEqual(poolMetricLabels(labels, 'C/C'), ['C/C 5h', 'C/C 7d']);
    assert.deepEqual(poolMetricLabels(labels, 'Aurora'), []);
    assert.deepEqual(poolMetricLabels(labels, ''), []);
});

// ---- store.js: the layout page's split and merge plumbing ----

globalThis.window = {
    location: {search: '?token=t'},
    setTimeout: () => 0,
    clearTimeout: () => {},
};
globalThis.document = {getElementById: () => null};

const store = await import('../gnome-shell-extension/web-settings/store.js');
const {
    buildLayout,
    cardSelectionSettings,
    enabledCardIds,
    hydrate,
    layoutCards,
    mergeDisabledProviders,
    metricMap,
    mergeProviderPools,
    poolCards,
    poolSplitProviders,
    providerPoolNames,
    state,
    splitProviderIntoPools,
} = store;

const allIds = ['claude', 'gemini'];

function baseData(extra = {}) {
    return {
        providers: [{id: 'claude'}, {id: 'gemini', title: 'Gemini'}],
        secrets: {},
        cliEnabled: null,
        settings: {
            providers: allIds,
            'override-providers': true,
            'use-cli-config': false,
            'provider-order': allIds,
            'layout-columns': 3,
            'popup-layout': '',
            'hidden-metrics': [],
            'metric-options': ['claude:5h', 'gemini:Gemini 5h', 'gemini:Gemini 7d', 'gemini:C/C 5h'],
            'pool-options': [
                JSON.stringify({key: 'gemini', pool: 'Gemini'}),
                JSON.stringify({key: 'gemini', pool: 'C/C'}),
            ],
            'circle-radius': 20,
            'show-user-info': true,
            ...extra,
        },
    };
}

function splitLayout() {
    return JSON.stringify({
        columns: 3,
        providers: [
            {id: 'claude', order: ['5h']},
            {id: 'gemini:Gemini', order: ['Gemini 5h', 'Gemini 7d']},
            {id: 'gemini:C_C', order: ['C/C 5h']},
        ],
    });
}

test('poolCards lists one card per remembered pool with the pool name as label', () => {
    const data = baseData();
    assert.deepEqual(poolCards('gemini', data), [
        {id: 'gemini:Gemini', providerId: 'gemini', pool: 'Gemini', title: 'Gemini'},
        {id: 'gemini:C_C', providerId: 'gemini', pool: 'C/C', title: 'C/C'},
    ]);
    assert.deepEqual(poolCards('claude', data), []);
    assert.deepEqual(providerPoolNames('gemini', data), ['Gemini', 'C/C']);
});

test('a provider is split exactly when its saved layout holds a pool entry', () => {
    assert.deepEqual([...poolSplitProviders(baseData())], []);
    assert.deepEqual([...poolSplitProviders(baseData({'popup-layout': splitLayout()}))], ['gemini']);
});

test('a split provider shows only its pool cards, the merged one otherwise', () => {
    const merged = layoutCards(baseData()).map(card => card.id);
    assert.deepEqual(merged, ['claude', 'gemini']);
    const split = layoutCards(baseData({'popup-layout': splitLayout()}));
    assert.deepEqual(split.map(card => card.id), ['claude', 'gemini:Gemini', 'gemini:C_C']);
    assert.deepEqual(split[1].pool, 'Gemini');
    assert.equal(split[1].title, 'Gemini');
});

test('enabled cards and metric maps follow the split', () => {
    const split = baseData({'popup-layout': splitLayout()});
    assert.deepEqual(enabledCardIds(split), ['claude', 'gemini:Gemini', 'gemini:C_C']);
    const metrics = metricMap(split);
    assert.deepEqual(metrics.get('gemini:Gemini'), ['Gemini 5h', 'Gemini 7d']);
    assert.deepEqual(metrics.get('gemini:C_C'), ['C/C 5h']);
    assert.deepEqual(metrics.get('gemini'), ['Gemini 5h', 'Gemini 7d', 'C/C 5h']);
    // Hidden gauges stay per provider and hide the label on its pool card too.
    const hidden = baseData({
        'popup-layout': splitLayout(),
        'hidden-metrics': ['gemini:Gemini 7d'],
    });
    assert.deepEqual(metricMap(hidden).get('gemini:Gemini'), ['Gemini 5h']);
    // The built layout parses the pool entries and packs every pool card.
    hydrate(split);
    assert.deepEqual(state.layout.providers.map(provider => provider.id),
        ['claude', 'gemini:Gemini', 'gemini:C_C']);
    assert.deepEqual(buildLayout(split).providers.map(provider => provider.id),
        ['claude', 'gemini:Gemini', 'gemini:C_C']);
});

test('card selection settings keep the provider enabled while its pool cards remain', () => {
    const data = baseData({'popup-layout': splitLayout()});
    const settings = cardSelectionSettings(['claude', 'gemini:Gemini', 'gemini:C_C'], data);
    assert.deepEqual(settings.providers, ['claude', 'gemini']);
    assert.equal(settings['override-providers'], true);
    // Removing every pool card of the provider turns the provider off.
    const without = cardSelectionSettings(['claude'], data);
    assert.deepEqual(without.providers, ['claude']);
});

test('splitProviderIntoPools replaces the merged card with pool cards', () => {
    const data = baseData();
    hydrate(data);
    const layout = state.layout;
    const {layout: next, cardIds} = splitProviderIntoPools(layout, 'gemini', data);
    assert.deepEqual(cardIds, ['gemini:Gemini', 'gemini:C_C']);
    assert.deepEqual(next.providers.map(provider => provider.id), ['claude', 'gemini:Gemini', 'gemini:C_C']);
    // The pool gauges come from the pool's own labels, not the merged list.
    assert.deepEqual(next.providers[1].order, ['Gemini 5h', 'Gemini 7d']);
    assert.deepEqual(next.providers[2].order, ['C/C 5h']);
    // A provider without remembered pools cannot be split.
    const without = splitProviderIntoPools(layout, 'claude', data);
    assert.deepEqual(without.cardIds, []);
    assert.equal(without.layout, layout);
});

test('mergeProviderPools removes the pool cards and restores the merged card', () => {
    const data = baseData({'popup-layout': splitLayout()});
    hydrate(data);
    const {layout: next, cardId} = mergeProviderPools(state.layout, 'gemini', data);
    assert.equal(cardId, 'gemini');
    assert.deepEqual(next.providers.map(provider => provider.id), ['claude', 'gemini']);
    assert.deepEqual(next.providers[1].order, ['Gemini 5h', 'Gemini 7d', 'C/C 5h']);
    // A saved bare entry seeds the merged card's shape when it exists.
    const saved = baseData({
        'popup-layout': JSON.stringify({
            columns: 3,
            providers: [
                {id: 'claude', order: ['5h']},
                {id: 'gemini:Gemini', order: ['Gemini 5h']},
                {id: 'gemini', gaugeColumns: 2, order: ['C/C 5h', 'Gemini 5h']},
            ],
        }),
    });
    hydrate(saved);
    const {layout: restored} = mergeProviderPools(state.layout, 'gemini', saved);
    const merged = restored.providers.find(provider => provider.id === 'gemini');
    assert.equal(merged.gaugeColumns, 2);
    // The saved order is kept; gauges added since are appended.
    assert.deepEqual(merged.order, ['C/C 5h', 'Gemini 5h', 'Gemini 7d']);
});

test('mergeDisabledProviders keeps pool entries of disabled providers and prunes lost pools', () => {
    const view = JSON.parse(splitLayout());
    const known = allIds;
    const pools = {gemini: ['Gemini', 'C/C']};
    // Disabled provider: its entries stay.
    const legacy = {codex: null, go: null};
    const kept = mergeDisabledProviders({providers: []}, splitLayout(), known, legacy, null, {}, pools);
    assert.deepEqual(kept.providers.map(provider => provider.id),
        ['claude', 'gemini:Gemini', 'gemini:C_C']);
    // A pool the popup no longer reports is pruned: the ok payload that
    // dropped it also dropped it from the remembered pool list.
    const pruned = mergeDisabledProviders(
        {providers: [{id: 'gemini:Gemini', order: []}]}, splitLayout(), known,
        legacy, null, {}, {gemini: ['Gemini']});
    // The view's own cards come first, the kept saved entries after them.
    assert.deepEqual(pruned.providers.map(provider => provider.id), ['gemini:Gemini', 'claude']);
    // An empty pool list means the provider has no pools any more.
    const empty = mergeDisabledProviders({providers: []}, splitLayout(), known, legacy, null, {}, {gemini: []});
    assert.deepEqual(empty.providers.map(provider => provider.id), ['claude']);
    // A provider the map does not know prunes nothing (same as before pools).
    const unknown = mergeDisabledProviders({providers: []}, splitLayout(), known, legacy, null, {}, null);
    assert.deepEqual(unknown.providers.map(provider => provider.id),
        ['claude', 'gemini:Gemini', 'gemini:C_C']);
});
