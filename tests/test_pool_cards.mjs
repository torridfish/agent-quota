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
    poolCardIds,
    refreshPoolOptionSuffixes,
    migratePoolNameSettings,
    migrateStoredLayout,
    persistMigratedSettings,
    poolCardKey,
    poolNameMigrations,
    poolSplitKeys,
    poolCardHints,
    poolSuffixHints,
    poolSuffixes,
    setProviderTitle,
    withPoolLayoutIds,
} = layout;

const meters = await loadModule('meter-layout.js');
const {
    filterVisibleMetrics,
    mergePoolOptions,
    parsePoolOptions,
    poolMetricLabels,
    topbarIconState,
} = meters;

const selection = await loadModule('workspace-selection.js');
const {providerHeaderLabels} = await loadModule('provider-header.js');
const {
    filterHiddenPoolMetrics,
    hiddenPoolEntry,
    hiddenPoolTokens,
    hiddenPoolsWith,
    isPoolHidden,
    parseHiddenPoolEntries,
    prunedHiddenPools,
} = selection;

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

// The ids the popup assigns: assignLayoutIds over the expanded statuses, then
// the shared pool mapping (the same two calls extension.js makes).
function popupIds(statuses, pools, accountSuffixByStatusKey = new Map()) {
    const expanded = expandPoolStatuses(statuses, new Set(pools.map(option => option.key)), pools);
    return withPoolLayoutIds(
        expanded,
        assignLayoutIds(expanded),
        pools,
        accountSuffixByStatusKey,
    );
}

test('pool card ids sanitise the pool name into the layout suffix grammar', () => {
    const ids = poolCardIds('gemini', ['Gemini', 'C/C']);
    assert.equal(ids.get(poolCardKey('', 'Gemini')), 'gemini:Gemini');
    assert.equal(ids.get(poolCardKey('', 'C/C')), 'gemini:C_C');
    // The id stays inside the grammar the settings server validates
    // (`_LAYOUT_ID_SUFFIX`), so a pool card survives a layout save.
    assert.match(ids.get(poolCardKey('', 'C/C')), /^[a-z]+:[A-Za-z0-9._:#@+=-]{1,64}$/);
});

test('one shared pool-suffix mapping resolves punctuation and counter collisions', () => {
    const pools = ['C/C', 'C_C', 'C_C#2'];
    assert.deepEqual([...poolSuffixes(pools)], [
        ['C/C', 'C_C'],
        ['C_C', 'C_C#3'],
        ['C_C#2', 'C_C#2'],
    ]);
    assert.deepEqual([...poolCardIds('gemini', pools)], [
        [poolCardKey('', 'C/C'), 'gemini:C_C'],
        [poolCardKey('', 'C_C'), 'gemini:C_C#3'],
        [poolCardKey('', 'C_C#2'), 'gemini:C_C#2'],
    ]);
    // The mapping is stable whatever order the pools arrive in.
    assert.deepEqual(
        new Map(poolSuffixes(['C_C#2', 'C_C', 'C/C'])),
        new Map(poolSuffixes(pools)),
    );
    // Truncation collisions resolve the same way.
    const long = 'x'.repeat(60);
    const truncated = poolSuffixes([`${long}1`, `${long}2`]);
    assert.notEqual(truncated.get(`${long}1`), truncated.get(`${long}2`));
});

test('the popup and the editor derive the same ids for adversarial pool names', () => {
    const pools = ['C/C', 'C_C', 'C_C#2'];
    const options = pools.map(pool => ({key: 'gemini', pool}));
    const popup = popupIds([geminiStatus({metrics: pools.map(pool => ({label: `${pool} 5h`, pool}))})], options);
    const editor = [...poolCardIds('gemini', pools).values()];
    assert.deepEqual(popup, editor);
    // The shared mapping distinguishes every card, so each is placeable.
    assert.equal(new Set(popup).size, pools.length);
});

test('expandPoolStatuses splits an ok status by pool in first-appearance order', () => {
    const statuses = expandPoolStatuses([geminiStatus()], ['gemini'], POOLS);
    assert.deepEqual(statuses.map(status => status.pool), ['Gemini', 'C/C']);
    assert.deepEqual(statuses[0].metrics.map(metric => metric.label), ['Gemini 5h', 'Gemini 7d']);
    assert.deepEqual(statuses[1].metrics.map(metric => metric.label), ['C/C 5h']);
    assert.equal(statuses[0].key, 'gemini');
    // The shared mapping gives each pool its own card id.
    assert.deepEqual(popupIds([geminiStatus()], POOLS), ['gemini:Gemini', 'gemini:C_C']);
});

test('expandPoolStatuses keeps a payload without pool identities unsplit', () => {
    const status = {key: 'gemini', state: 'ok', metrics: [{label: '5h', pct: 50}]};
    assert.deepEqual(expandPoolStatuses([status], ['gemini'], POOLS), [status]);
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
    const failed = geminiStatus({state: 'auth_err', metrics: []});
    assert.deepEqual(expandPoolStatuses([failed], ['gemini'], []), [failed]);
});

test('statuses of unsplit providers pass through expandPoolStatuses untouched', () => {
    const claude = {key: 'claude', state: 'ok', metrics: [{label: '5h', pool: 'Claude'}]};
    assert.deepEqual(expandPoolStatuses([claude, geminiStatus()], ['gemini'], POOLS)[0], claude);
});

test('an account provider composes account and pool ids once, in both consumers', () => {
    const account = 'abc123def456';
    const pools = ['Gemini', 'C/C'];
    const options = pools.map(pool => ({key: 'go', pool}));
    const accountSuffixes = accountLayoutIds('go', [account]).map(id => id.slice('go:'.length));
    const accountSuffixByStatusKey = new Map([['go\n' + account, accountSuffixes[0]]]);
    const statuses = [
        {key: 'go', name: 'OpenCode', workspace_id: account, state: 'ok',
            metrics: pools.map(pool => ({label: `${pool} 5h`, pool}))},
    ];
    const popup = popupIds(statuses, options, accountSuffixByStatusKey).sort();
    const editor = [...poolCardIds('go', pools, accountSuffixes).values()].sort();
    assert.deepEqual(popup, editor);
    // Two distinct cards, never the account id twice (the pre-fix bug).
    assert.equal(new Set(popup).size, pools.length);
    assert.ok(popup.every(id => id.startsWith(`go:${accountSuffixes[0]}@`)), popup.join());
    // Split detection matches the generated ids, including composed ones.
    const saved = JSON.stringify({providers: popup.map(id => ({id}))});
    assert.deepEqual([...poolSplitKeys(saved, options, {go: accountSuffixes})], ['go']);
});

test('poolSplitKeys flags a provider whose layout holds one of its pool ids', () => {
    const raw = JSON.stringify({providers: [{id: 'gemini:Gemini'}, {id: 'claude'}]});
    assert.deepEqual([...poolSplitKeys(raw, POOLS)], ['gemini']);
    // An entry for an unknown pool never splits a provider on its own.
    assert.deepEqual([...poolSplitKeys(raw, [{key: 'gemini', pool: 'Aurora'}])], []);
    // A pool name containing '@' still matches (ids are compared, never parsed).
    const at = [{key: 'gemini', pool: 'a@b'}];
    assert.deepEqual([...poolSplitKeys(JSON.stringify({providers: [{id: 'gemini:a@b'}]}), at)], ['gemini']);
    // The @-composed account and pool form matches through generated ids too.
    const composed = JSON.stringify({providers: [{id: 'go:abc123def456@C_C'}]});
    assert.deepEqual([...poolSplitKeys(composed, [{key: 'go', pool: 'C/C'}], {go: ['abc123def456']})], ['go']);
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
    const hidden = migrateAccountTitleHiddenEntries('go', accounts, ['go:Work', 'gemini:Gemini']);
    assert.deepEqual(hidden, ['go:abc123def456', 'gemini:Gemini']);
    const pins = migrateAccountTitleTopbarPins('go', accounts, ['go:Work:7d', 'gemini:Pro:Gemini 5h']);
    assert.deepEqual(pins, ['go:abc123def456:7d', 'gemini:Pro:Gemini 5h']);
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
    const failed = [{key: 'gemini', state: 'net_err', metrics: []}];
    assert.deepEqual(parsePoolOptions(mergePoolOptions(previous, failed)), [
        {key: 'gemini', pool: 'Gemini'},
        {key: 'gemini', pool: 'C/C'},
        {key: 'gemini', pool: 'Aurora'},
    ]);
    const empty = [{key: 'gemini', state: 'ok', metrics: []}];
    assert.deepEqual(mergePoolOptions(previous, empty), []);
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

test('hidden-pools entries hide one pool at a time and prune lost pools', () => {
    const entries = [hiddenPoolEntry('gemini', 'C/C')];
    assert.deepEqual(parseHiddenPoolEntries(entries), [{key: 'gemini', pool: 'C/C'}]);
    assert.deepEqual([...hiddenPoolTokens(entries)], ['gemini\nC/C']);
    // Showing a pool removes only its entry.
    assert.deepEqual(hiddenPoolsWith('gemini', 'C/C', entries, false), []);
    assert.deepEqual(
        hiddenPoolsWith('gemini', 'Gemini', entries, true),
        [hiddenPoolEntry('gemini', 'C/C'), hiddenPoolEntry('gemini', 'Gemini')],
    );
    // Entries of a remembered pool survive; entries of a lost pool and of an
    // unknown provider are dropped only for a provider the map lists.
    assert.deepEqual(
        prunedHiddenPools(entries, {gemini: ['Gemini']}),
        [],
    );
    assert.deepEqual(
        prunedHiddenPools(entries, {gemini: ['Gemini', 'C/C']}),
        entries,
    );
    assert.deepEqual(prunedHiddenPools(entries, {}), entries);
});

// ---- store.js: the layout page's split, merge and visibility plumbing ----

globalThis.window = {
    location: {search: '?token=t'},
    setTimeout: () => 0,
    clearTimeout: () => {},
};
globalThis.document = {getElementById: () => null};

const store = await import('../gnome-shell-extension/web-settings/store.js');
const {
    addProviderEntry,
    buildLayout,
    cardProviderId,
    cardSelectionSettings,
    enabledCardIds,
    hiddenPools,
    hiddenPoolsClearedFor,
    hydrate,
    layoutCards,
    legacyCardIds,
    mergeDisabledProviders,
    mergeProviderPools,
    metricMap,
    poolCards,
    poolSplitProviders,
    providerPoolNames,
    restorableHiddenPools,
    saveChange,
    showPoolCards,
    shownPoolCards,
    splitProviderIntoPools,
    state,
    visiblePoolNames,
} = store;

const allIds = ['claude', 'gemini'];

// A scripted settings server: records the payloads, answers every write OK.
function installServer() {
    const log = {finished: []};
    globalThis.fetch = async (path, {method = 'GET', body = null} = {}) => {
        const payload = body ? JSON.parse(body) : null;
        if (path === '/api/state')
            return {ok: true, json: async () => structuredClone(serverState)};
        const entry = {path, payload};
        log.finished.push(entry);
        return {ok: true, json: async () => ({key: payload?.key, value: payload?.value, ok: true})};
    };
    return log;
}

let serverState = null;

function baseData(extra = {}) {
    serverState = null;
    const data = {
        providers: [{id: 'claude'}, {id: 'gemini', title: 'Gemini'}],
        secrets: {},
        cliEnabled: null,
        goAccounts: [],
        settings: {
            providers: allIds,
            'override-providers': true,
            'use-cli-config': false,
            'provider-order': allIds,
            'layout-columns': 3,
            'popup-layout': '',
            'hidden-metrics': [],
            'hidden-pools': [],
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
    return data;
}

function splitData(extra = {}) {
    return baseData({
        'popup-layout': JSON.stringify({
            columns: 3,
            providers: [
                {id: 'claude', order: ['5h']},
                {id: 'gemini:Gemini', order: ['Gemini 5h', 'Gemini 7d']},
                {id: 'gemini:C_C', order: ['C/C 5h']},
            ],
        }),
        ...extra,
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

test('the editor lists the same collision-resolved ids the popup renders', () => {
    const pools = ['C/C', 'C_C', 'C_C#2'];
    const data = baseData({
        'pool-options': pools.map(pool => JSON.stringify({key: 'gemini', pool})),
        'metric-options': pools.flatMap(pool => [`gemini:${pool} 5h`]),
    });
    const editor = poolCards('gemini', data).map(card => card.id);
    const popup = popupIds([{
        key: 'gemini', state: 'ok',
        metrics: pools.map(pool => ({label: `${pool} 5h`, pool})),
    }], pools.map(pool => ({key: 'gemini', pool})));
    assert.deepEqual(editor, popup);
    // Each card has its own metric list: the metric map never overwrites one
    // colliding pool with another.
    const metrics = metricMap(data);
    assert.deepEqual(metrics.get(editor[0]), ['C/C 5h']);
    assert.deepEqual(metrics.get(editor[1]), ['C_C 5h']);
    assert.deepEqual(metrics.get(editor[2]), ['C_C#2 5h']);
});

test('a provider is split exactly when its saved layout holds a pool entry', () => {
    assert.deepEqual([...poolSplitProviders(baseData())], []);
    assert.deepEqual([...poolSplitProviders(splitData())], ['gemini']);
});

test('a split provider shows only its pool cards, the merged one otherwise', () => {
    const merged = layoutCards(baseData()).map(card => card.id);
    assert.deepEqual(merged, ['claude', 'gemini']);
    const split = layoutCards(splitData());
    assert.deepEqual(split.map(card => card.id), ['claude', 'gemini:Gemini', 'gemini:C_C']);
    assert.deepEqual(split[1].pool, 'Gemini');
    assert.equal(split[1].title, 'Gemini');
});

test('enabled cards and metric maps follow the split', () => {
    const split = splitData();
    assert.deepEqual(enabledCardIds(split), ['claude', 'gemini:Gemini', 'gemini:C_C']);
    const metrics = metricMap(split);
    assert.deepEqual(metrics.get('gemini:Gemini'), ['Gemini 5h', 'Gemini 7d']);
    assert.deepEqual(metrics.get('gemini:C_C'), ['C/C 5h']);
    assert.deepEqual(metrics.get('gemini'), ['Gemini 5h', 'Gemini 7d', 'C/C 5h']);
    const hidden = splitData({'hidden-metrics': ['gemini:Gemini 7d']});
    assert.deepEqual(metricMap(hidden).get('gemini:Gemini'), ['Gemini 5h']);
    hydrate(split);
    assert.deepEqual(state.layout.providers.map(provider => provider.id),
        ['claude', 'gemini:Gemini', 'gemini:C_C']);
    assert.deepEqual(buildLayout(split).providers.map(provider => provider.id),
        ['claude', 'gemini:Gemini', 'gemini:C_C']);
});

test('card selection settings keep the provider enabled while its pool cards remain', () => {
    const data = splitData();
    const settings = cardSelectionSettings(['claude', 'gemini:Gemini', 'gemini:C_C'], data);
    assert.deepEqual(settings.providers, ['claude', 'gemini']);
    assert.equal(settings['override-providers'], true);
    const without = cardSelectionSettings(['claude'], data);
    assert.deepEqual(without.providers, ['claude']);
});

test('splitProviderIntoPools replaces the merged card with pool cards', () => {
    const data = baseData();
    hydrate(data);
    const current = state.layout;
    const {layout: next, cardIds} = splitProviderIntoPools(current, 'gemini', data);
    assert.deepEqual(cardIds, ['gemini:Gemini', 'gemini:C_C']);
    assert.deepEqual(next.providers.map(provider => provider.id), ['claude', 'gemini:Gemini', 'gemini:C_C']);
    assert.deepEqual(next.providers[1].order, ['Gemini 5h', 'Gemini 7d']);
    assert.deepEqual(next.providers[2].order, ['C/C 5h']);
    const without = splitProviderIntoPools(current, 'claude', data);
    assert.deepEqual(without.cardIds, []);
    assert.equal(without.layout, current);
});

test('mergeProviderPools removes the pool cards and restores the merged card', () => {
    const data = splitData();
    hydrate(data);
    const {layout: next, cardId} = mergeProviderPools(state.layout, 'gemini', data);
    assert.equal(cardId, 'gemini');
    assert.deepEqual(next.providers.map(provider => provider.id), ['claude', 'gemini']);
    // No saved merged entry survived the split: rebuild from the pool cards.
    assert.deepEqual(next.providers[1].order, ['Gemini 5h', 'Gemini 7d', 'C/C 5h']);
});

test('merging keeps a saved merged card order and width (finding 5)', () => {
    const data = baseData({
        'popup-layout': JSON.stringify({
            columns: 3,
            providers: [
                {id: 'claude', order: ['5h']},
                {id: 'gemini:Gemini', gaugeColumns: 2, order: ['Gemini 7d', 'Gemini 5h']},
                {id: 'gemini:C_C', order: ['C/C 5h']},
                // The merged card was saved with the default order and a
                // custom one-column width before the provider was split.
                {id: 'gemini', gaugeColumns: 1, order: ['Gemini 5h', 'Gemini 7d', 'C/C 5h']},
            ],
        }),
    });
    hydrate(data);
    const {layout: next} = mergeProviderPools(state.layout, 'gemini', data);
    const merged = next.providers.find(provider => provider.id === 'gemini');
    assert.equal(merged.gaugeColumns, 1);
    assert.deepEqual(merged.order, ['Gemini 5h', 'Gemini 7d', 'C/C 5h']);
});

test('removing one pool card is persisted as hidden and survives reload (finding 2)', async () => {
    const log = installServer();
    const data = splitData();
    hydrate(data);
    // The editor's remove action: drop the card and hide its pool.
    const removed = state.layout.providers.filter(provider => provider.id !== 'gemini:C_C');
    await saveChange({
        settings: {
            ...cardSelectionSettings(removed.map(provider => provider.id)),
            'hidden-pools': hiddenPoolsWith('gemini', 'C/C', state.settings['hidden-pools'] ?? [], true),
        },
        layout: {...state.layout, providers: removed},
    });
    const saved = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload;
    assert.deepEqual(saved.settings['hidden-pools'], [hiddenPoolEntry('gemini', 'C/C')]);
    // The hidden pool keeps its saved entry (so its shape returns when it is
    // shown again), but it is not an enabled card.
    assert.ok(saved.layout.providers.some(provider => provider.id === 'gemini:C_C'));
    // Immediately after the save the card stays gone.
    assert.deepEqual(enabledCardIds(), ['claude', 'gemini:Gemini']);
    // Reload from the server state.
    hydrate({...data, settings: {...data.settings,
        'popup-layout': JSON.stringify(saved.layout),
        'hidden-pools': saved.settings['hidden-pools']}});
    assert.deepEqual(enabledCardIds(), ['claude', 'gemini:Gemini']);
    assert.deepEqual(visiblePoolNames('gemini'), ['Gemini']);
    assert.deepEqual(hiddenPools().map(entry => entry.pool), ['C/C']);
    // The popup renders only the visible pool.
    const visible = parsePoolOptions(state.settings['pool-options']).filter(option =>
        !hiddenPoolTokens(state.settings['hidden-pools']).has(`${option.key}\n${option.pool}`));
    assert.deepEqual(popupIds([geminiStatus()], visible), ['gemini:Gemini']);
});

test('hiding every pool makes the provider merged, not blank', () => {
    const hidden = {
        'popup-layout': JSON.stringify({
            columns: 3,
            providers: [
                {id: 'claude', order: ['5h']},
                {id: 'gemini:Gemini', order: ['Gemini 5h']},
                {id: 'gemini:C_C', order: ['C/C 5h']},
            ],
        }),
        'hidden-pools': [
            hiddenPoolEntry('gemini', 'Gemini'),
            hiddenPoolEntry('gemini', 'C/C'),
        ],
    };
    const data = baseData(hidden);
    assert.deepEqual([...poolSplitProviders(data)], []);
    assert.deepEqual(layoutCards(data).map(card => card.id), ['claude', 'gemini']);
    assert.deepEqual(enabledCardIds(data), ['claude', 'gemini']);
    // Split and merge clear the hidden entries of the provider.
    assert.deepEqual(
        hiddenPoolsClearedFor('gemini', data.settings['hidden-pools']),
        [],
    );
});

test('split, save, merge, save, reload stays merged (finding 1)', async () => {
    const log = installServer();
    const data = splitData();
    hydrate(data);
    assert.deepEqual(enabledCardIds(), ['claude', 'gemini:Gemini', 'gemini:C_C']);
    // Save the split once, as the editor would.
    await saveChange({layout: state.layout});
    const splitSaved = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload;
    assert.ok(splitSaved.layout.providers.some(provider => provider.id === 'gemini:Gemini'));
    // Merge and save through the same path.
    const {layout: merged} = mergeProviderPools(state.layout, 'gemini', data);
    await saveChange({layout: merged});
    const mergedSaved = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload;
    assert.deepEqual(
        mergedSaved.layout.providers.map(provider => provider.id).sort(),
        ['claude', 'gemini'],
        'the merged layout must not retain the pool entries',
    );
    assert.deepEqual([...poolSplitProviders({settings: {
        'popup-layout': JSON.stringify(mergedSaved.layout),
        'pool-options': mergedSaved.settings?.['pool-options'] ?? data.settings['pool-options'],
    }})], []);
    // Reload from the persisted payload: the provider stays merged.
    const reloaded = {...data, settings: {...data.settings,
        'popup-layout': JSON.stringify(mergedSaved.layout)}};
    hydrate(reloaded);
    assert.deepEqual(enabledCardIds(), ['claude', 'gemini']);
    assert.deepEqual(layoutCards().map(card => card.id), ['claude', 'gemini']);
    // Undoing the split (a snapshot with the merged layout) takes the same
    // path and must also stay merged.
    const hidden = splitData();
    hydrate(hidden);
    await saveChange({layout: {...state.layout, providers:
        state.layout.providers.filter(provider => cardProviderId(provider.id) !== 'gemini')}});
    const undone = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload;
    assert.ok(!undone.layout.providers.some(provider => provider.id.startsWith('gemini:')));
});

test('mergeDisabledProviders keeps pool entries of split providers and drops a merged one', () => {
    const raw = splitData().settings['popup-layout'];
    const known = allIds;
    const legacy = {codex: null, go: null};
    const ids = {gemini: ['gemini:Gemini', 'gemini:C_C']};
    // A disabled split provider keeps its entries.
    const kept = mergeDisabledProviders({providers: []}, raw, known, legacy, null, {}, ids);
    assert.deepEqual(kept.providers.map(provider => provider.id),
        ['claude', 'gemini:Gemini', 'gemini:C_C']);
    // A pool the popup no longer reports is pruned.
    const pruned = mergeDisabledProviders(
        {providers: [{id: 'gemini:Gemini', order: []}]}, raw, known,
        legacy, null, {}, {gemini: ['gemini:Gemini']});
    assert.deepEqual(pruned.providers.map(provider => provider.id), ['gemini:Gemini', 'claude']);
    // An empty id list means the provider has no pools any more.
    const empty = mergeDisabledProviders({providers: []}, raw, known, legacy, null, {}, {gemini: []});
    assert.deepEqual(empty.providers.map(provider => provider.id), ['claude']);
    // A merged provider's pool entries are dropped (finding 1).
    const merged = mergeDisabledProviders(
        {providers: [{id: 'gemini', order: ['Gemini 5h']}]}, raw, known,
        legacy, null, {}, ids);
    assert.deepEqual(merged.providers.map(provider => provider.id), ['gemini', 'claude']);
    // A provider the map does not know prunes nothing (same as before pools).
    const unknown = mergeDisabledProviders({providers: []}, raw, known, legacy, null, {}, null);
    assert.deepEqual(unknown.providers.map(provider => provider.id),
        ['claude', 'gemini:Gemini', 'gemini:C_C']);
});

test('a split Go provider composes one card per account and pool in the editor', () => {
    const data = baseData({
        'provider-order': ['claude', 'go'],
        'pool-options': [
            JSON.stringify({key: 'go', pool: 'Gemini'}),
            JSON.stringify({key: 'go', pool: 'C/C'}),
        ],
        'metric-options': ['go:Gemini 5h', 'go:C/C 5h'],
        'popup-layout': '',
    });
    data.providers = [{id: 'claude'}, {id: 'go', title: 'OpenCode'}];
    data.goAccounts = [
        {title: 'Work', workspaceId: 'abc123def456'},
        {title: 'Home', workspaceId: '123456abcdef'},
    ];
    data.settings.providers = ['claude', 'go'];
    const cards = poolCards('go', data);
    assert.equal(cards.length, 4);
    const suffixes = accountLayoutIds('go', ['abc123def456', '123456abcdef'])
        .map(id => id.slice('go:'.length));
    const popup = popupIds([
        {key: 'go', workspace_id: 'abc123def456', state: 'ok',
            metrics: [{label: 'Gemini 5h', pool: 'Gemini'}, {label: 'C/C 5h', pool: 'C/C'}]},
        {key: 'go', workspace_id: '123456abcdef', state: 'ok',
            metrics: [{label: 'Gemini 5h', pool: 'Gemini'}, {label: 'C/C 5h', pool: 'C/C'}]},
    ], [
        {key: 'go', pool: 'Gemini'}, {key: 'go', pool: 'C/C'},
    ], new Map([
        ['go\nabc123def456', suffixes[0]],
        ['go\n123456abcdef', suffixes[1]],
    ]));
    assert.deepEqual(popup.sort(), cards.map(card => card.id).sort());
    assert.equal(new Set(popup).size, 4);
});

// ---- Review round 2: the cases that combine visibility, collisions and
// accounts.  Each test is named after the finding it pins. ----

test('hiding a colliding pool keeps the remaining pool id across save and reload (finding 1)', async () => {
    const pools = ['C/C', 'C_C'];
    const options = pools.map(pool => ({key: 'gemini', pool}));
    // The complete mapping gives C/C the plain suffix and C_C the counter.
    assert.deepEqual([...poolCardIds('gemini', pools)], [
        [poolCardKey('', 'C/C'), 'gemini:C_C'],
        [poolCardKey('', 'C_C'), 'gemini:C_C#2'],
    ]);
    const data = baseData({
        'pool-options': options.map(option => JSON.stringify(option)),
        'metric-options': ['gemini:C/C 5h', 'gemini:C_C 5h'],
        'hidden-pools': [hiddenPoolEntry('gemini', 'C/C')],
        // The remove action drops the hidden card's entry: only C_C's card
        // (under its collision-resolved id) is left in the saved layout.
        'popup-layout': JSON.stringify({columns: 3, providers: [
            {id: 'claude', order: ['5h']},
            {id: 'gemini:C_C#2', order: ['C_C 5h']},
        ]}),
    });
    hydrate(data);
    // The visible pool keeps its collision-resolved id, not the freed one.
    assert.deepEqual(shownPoolCards('gemini', data).map(card => card.id), ['gemini:C_C#2']);
    assert.deepEqual(enabledCardIds(), ['claude', 'gemini:C_C#2']);
    // The popup applies the same complete mapping, so hiding C/C leaves the
    // C_C card under its saved id.
    const status = {
        key: 'gemini', state: 'ok',
        metrics: [{label: 'C_C 5h', pool: 'C_C'}],
    };
    const expanded = expandPoolStatuses([status], new Set(['gemini']), [{key: 'gemini', pool: 'C_C'}]);
    assert.deepEqual(
        withPoolLayoutIds(expanded, assignLayoutIds(expanded), options),
        ['gemini:C_C#2'],
    );
    // Save through the editor path and reload: the split survives and the
    // remaining card keeps its entry.
    const log = installServer();
    await saveChange({layout: state.layout});
    const saved = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload;
    assert.ok(saved.layout.providers.some(provider => provider.id === 'gemini:C_C#2'));
    hydrate({...data, settings: {...data.settings,
        'popup-layout': JSON.stringify(saved.layout)}});
    assert.deepEqual(enabledCardIds(), ['claude', 'gemini:C_C#2']);
    assert.deepEqual([...poolSplitProviders()], ['gemini']);
});

test('hidden pool metrics never return when the visible pool has no gauges (finding 2)', () => {
    const visible = [{key: 'gemini', pool: 'Gemini'}];
    // Every Gemini gauge is hidden (filtered out before expansion); only the
    // hidden C/C metric is left in the status.
    const status = {key: 'gemini', state: 'ok', metrics: [{label: 'C/C 5h', pool: 'C/C'}]};
    const expanded = expandPoolStatuses([status], new Set(['gemini']), visible);
    assert.deepEqual(expanded.map(entry => entry.pool), ['Gemini']);
    assert.deepEqual(expanded[0].metrics, []);
    // A payload with no pool identities at all still passes through, so an
    // older backend keeps its merged card.
    const legacy = {key: 'gemini', state: 'ok', metrics: [{label: '5h', pct: 50}]};
    assert.deepEqual(expandPoolStatuses([legacy], new Set(['gemini']), visible), [legacy]);
});

test('hidden pools do not drive the unpinned top-bar icon (finding 3)', () => {
    const statuses = [{
        key: 'gemini', state: 'ok',
        metrics: [
            {label: 'Gemini 5h', pool: 'Gemini', pct: 95, remaining: 95, state: 'ok'},
            {label: 'C/C 5h', pool: 'C/C', pct: 0, remaining: 0, state: 'critical'},
        ],
    }];
    const hidden = [hiddenPoolEntry('gemini', 'C/C')];
    assert.equal(topbarIconState(statuses), 'critical');
    const filtered = filterHiddenPoolMetrics(statuses, hidden);
    assert.deepEqual(filtered[0].metrics.map(metric => metric.label), ['Gemini 5h']);
    assert.equal(topbarIconState(filtered), 'ok');
    // A metric without a pool belongs to the merged card and is kept.
    const merged = [{key: 'gemini', state: 'ok', metrics: [{label: '5h', pct: 10}]}];
    assert.deepEqual(filterHiddenPoolMetrics(merged, hidden), merged);
});

test('composed account and pool ids stay unique after truncation (finding 4)', () => {
    const account = '123456abcdef';
    const shared = 'x'.repeat(32);
    const pools = [`${shared}A`, `${shared}B`];
    const ids = [...poolCardIds('go', pools, [account]).values()];
    assert.equal(ids.length, 2);
    assert.equal(new Set(ids).size, 2);
    assert.ok(ids.every(id => id.length <= 'go:'.length + 64), ids.join());
    // A common prefix longer than the composed pool budget resolves with a
    // counter instead of collapsing onto one id.
    const long = ['y'.repeat(60) + 'A', 'y'.repeat(60) + 'B'];
    const longIds = [...poolCardIds('go', long, [account]).values()];
    assert.equal(new Set(longIds).size, 2);
    // Literal counter suffixes in the composed namespace stay distinct too.
    const counters = ['C/C', 'C_C', 'C_C#2'];
    const counterIds = [...poolCardIds('go', counters, [account]).values()];
    assert.equal(new Set(counterIds).size, 3);
    assert.ok(counterIds.every(id => id.length <= 'go:'.length + 64));
    // The popup composes the same ids as the editor for these names.
    const options = counters.map(pool => ({key: 'go', pool}));
    const suffixes = accountLayoutIds('go', [account]).map(id => id.slice('go:'.length));
    const popup = popupIds(
        [{key: 'go', workspace_id: account, state: 'ok',
            metrics: counters.map(pool => ({label: `${pool} 5h`, pool}))}],
        options,
        new Map([['go\n' + account, suffixes[0]]]),
    ).sort();
    assert.deepEqual(popup, counterIds.sort());
});

function goData(extra = {}) {
    const data = baseData({
        'provider-order': ['claude', 'go'],
        'pool-options': [
            JSON.stringify({key: 'go', pool: 'Gemini'}),
            JSON.stringify({key: 'go', pool: 'C/C'}),
        ],
        'metric-options': ['go:Gemini 5h', 'go:C/C 5h'],
        ...extra,
    });
    data.providers = [{id: 'claude'}, {id: 'go', title: 'OpenCode'}];
    data.goAccounts = [
        {title: 'Work', workspaceId: 'abc123def456'},
        {title: 'Home', workspaceId: '123456abcdef'},
    ];
    data.settings.providers = ['claude', 'go'];
    return data;
}

function goSplitLayout(accountIds) {
    const suffixes = accountLayoutIds('go', accountIds).map(id => id.slice('go:'.length));
    const ids = poolCardIds('go', ['Gemini', 'C/C'], suffixes);
    return JSON.stringify({
        columns: 3,
        providers: [
            {id: 'claude', order: ['5h']},
            ...[...ids.values()].map(id => ({id, order: []})),
        ],
    });
}

test('an account-scoped split merges and persists through reload (finding 5)', async () => {
    const accountIds = ['abc123def456'];
    const data = goData({
        'popup-layout': goSplitLayout(accountIds),
        providers: ['claude', 'go'],
    });
    data.goAccounts = data.goAccounts.filter(account => account.workspaceId === accountIds[0]);
    hydrate(data);
    assert.equal(enabledCardIds().length, 3);
    // Save the split, then merge and save through the same path.
    const log = installServer();
    await saveChange({layout: state.layout});
    const merged = mergeProviderPools(state.layout, 'go', data).layout;
    await saveChange({layout: merged});
    const saved = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload;
    assert.ok(!saved.layout.providers.some(provider => provider.id.includes('@')),
        'the merged layout must not retain account-scoped pool entries');
    hydrate({...data, settings: {...data.settings,
        'popup-layout': JSON.stringify(saved.layout)}});
    assert.deepEqual([...poolSplitProviders()], []);
    assert.deepEqual(enabledCardIds().sort(), ['claude', 'go:abc123def456'].sort());
});

test('splitting an account provider keeps hidden accounts hidden (finding 6)', () => {
    const data = goData({'hidden-accounts': ['go:123456abcdef']});
    hydrate(data);
    // Before the split the editor shows one account card.
    assert.deepEqual(enabledCardIds(), ['claude', 'go:abc123def456']);
    const {layout: split, cardIds} = splitProviderIntoPools(state.layout, 'go', data);
    assert.equal(cardIds.length, 2, 'only the visible account contributes cards');
    const suffixes = accountLayoutIds('go', ['abc123def456']).map(id => id.slice('go:'.length));
    const expected = [...poolCardIds('go', ['Gemini', 'C/C'], suffixes).values()];
    assert.deepEqual([...cardIds].sort(), [...expected].sort());
    // The cards the editor would show after the split match the popup's.
    const splitData = {...data, settings: {...data.settings, 'popup-layout': layoutToJson(split)}};
    hydrate(splitData);
    assert.deepEqual(shownPoolCards('go', splitData).map(card => card.id).sort(), [...expected].sort());
    assert.deepEqual(enabledCardIds().sort(), ['claude', ...expected].sort());
});

// ---- Review round 4: visibility, empty gauge lists and per-account pools ----

test('re-adding a merged provider shows every pool and keeps the icon critical (finding 1)', async () => {
    const log = installServer();
    const data = splitData();
    hydrate(data);
    // The editor's remove action, once per pool card.  Removing the last one
    // turns the provider off; every pool stays recorded as hidden.
    for (const cardId of ['gemini:Gemini', 'gemini:C_C']) {
        const pool = poolCards('gemini').find(card => card.id === cardId).pool;
        const removed = state.layout.providers.filter(provider => provider.id !== cardId);
        await saveChange({
            settings: {
                ...cardSelectionSettings(removed.map(provider => provider.id)),
                'hidden-pools': hiddenPoolsWith(
                    'gemini', pool, state.settings['hidden-pools'] ?? [], true),
            },
            layout: {...state.layout, providers: removed},
        });
    }
    assert.deepEqual([...poolSplitProviders()], []);
    assert.deepEqual(enabledCardIds(), ['claude']);
    // Re-add the merged provider from the tray: the editor clears its stale
    // hidden entries, so the popup and the icon both see every pool again.
    const merged = addProviderEntry(
        state.layout, 'gemini', state.settings['popup-layout'], metricMap(), allIds, legacyCardIds());
    await saveChange({
        settings: {
            ...cardSelectionSettings(['claude', 'gemini']),
            'hidden-pools': hiddenPoolsClearedFor(
                'gemini', state.settings['hidden-pools'] ?? []),
        },
        layout: merged,
    });
    const saved = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload;
    assert.deepEqual(saved.settings['hidden-pools'], []);
    assert.deepEqual(enabledCardIds(), ['claude', 'gemini']);
    assert.deepEqual([...poolSplitProviders()], []);
    // Exhausted quotas the merged card displays must colour the icon red,
    // even when a stale hidden entry is still stored.
    const statuses = [{key: 'gemini', state: 'ok', metrics: [
        {label: 'Gemini 5h', pool: 'Gemini', pct: 0, remaining: 0, state: 'critical'},
        {label: 'C/C 5h', pool: 'C/C', pct: 0, remaining: 0, state: 'critical'},
    ]}];
    const stale = [hiddenPoolEntry('gemini', 'Gemini'), hiddenPoolEntry('gemini', 'C/C')];
    assert.equal(topbarIconState(filterHiddenPoolMetrics(statuses, stale, poolSplitProviders())), 'critical');
    // While the provider IS split the same entries are honoured.
    assert.deepEqual(filterHiddenPoolMetrics(statuses, stale, new Set(['gemini']))[0].metrics, []);
});

test('hiding every gauge keeps the split cards in the popup (finding 2)', () => {
    const options = POOLS;
    const status = {key: 'gemini', state: 'ok', metrics: [
        {label: 'Gemini 5h', pool: 'Gemini'},
        {label: 'C/C 5h', pool: 'C/C'},
    ]};
    // hidden-metrics removes both gauges; the pool identities must remain
    // readable so the cards do not collapse into the merged one.
    const visible = filterVisibleMetrics([status], ['gemini:Gemini 5h', 'gemini:C/C 5h']);
    assert.deepEqual(visible[0].metrics, []);
    assert.equal(visible[0].has_pool_identities, true);
    const expanded = expandPoolStatuses(visible, new Set(['gemini']), options);
    assert.deepEqual(expanded.map(entry => entry.pool), ['Gemini', 'C/C']);
    assert.deepEqual(expanded.map(entry => entry.metrics), [[], []]);
    assert.deepEqual(
        withPoolLayoutIds(expanded, assignLayoutIds(expanded), options),
        ['gemini:Gemini', 'gemini:C_C'],
    );
    // A payload that genuinely lacks pool identities still merges.
    const legacy = filterVisibleMetrics([{key: 'gemini', state: 'ok', metrics: [{label: '5h'}]}], []);
    assert.deepEqual(expandPoolStatuses(legacy, new Set(['gemini']), options), legacy);
});

test('accounts with different pool lists keep their own pools (finding 3)', () => {
    const workspaceA = 'aaa111';
    const workspaceB = 'bbb222';
    const statusA = {key: 'go', workspace_id: workspaceA, state: 'ok',
        metrics: [{label: 'A 5h', pool: 'A'}]};
    const statusB = {key: 'go', workspace_id: workspaceB, state: 'ok',
        metrics: [{label: 'B 5h', pool: 'B'}]};
    const rememberedList = mergePoolOptions([], [statusA, statusB]);
    const options = parsePoolOptions(rememberedList);
    assert.deepEqual(options, [
        {key: 'go', pool: 'A', workspace: workspaceA},
        {key: 'go', pool: 'B', workspace: workspaceB},
    ]);
    // Fetch order does not change the remembered list.
    assert.deepEqual(parsePoolOptions(mergePoolOptions([], [statusB, statusA])), options);
    // Each account expands into its own pool only: no empty cross cards and
    // no lost metric.
    const expanded = expandPoolStatuses([statusA, statusB], ['go'], options);
    assert.deepEqual(expanded.map(entry => [entry.workspace_id, entry.pool]), [
        [workspaceA, 'A'],
        [workspaceB, 'B'],
    ]);
    // A failed account keeps its remembered pools while the ok one refreshes.
    const mixed = parsePoolOptions(mergePoolOptions(rememberedList, [
        {key: 'go', workspace_id: workspaceA, state: 'ok', metrics: [{pool: 'A2'}]},
        {key: 'go', workspace_id: workspaceB, state: 'net_err', metrics: []},
    ]));
    assert.deepEqual(mixed, [
        {key: 'go', pool: 'A2', workspace: workspaceA},
        {key: 'go', pool: 'B', workspace: workspaceB},
    ]);
    // A failed FIRST account does not stop the second from refreshing.
    const reversed = parsePoolOptions(mergePoolOptions(rememberedList, [
        {key: 'go', workspace_id: workspaceB, state: 'net_err', metrics: []},
        {key: 'go', workspace_id: workspaceA, state: 'ok', metrics: [{pool: 'A2'}]},
    ]));
    assert.deepEqual(reversed, mixed);
    // The editor builds one card per reported (account, pool) pair.
    const data = goData({'pool-options': options.map(option => JSON.stringify(option))});
    data.goAccounts = [
        {title: 'A', workspaceId: workspaceA},
        {title: 'B', workspaceId: workspaceB},
    ];
    const cards = poolCards('go', data);
    assert.equal(cards.length, 2);
    assert.deepEqual(cards.map(card => [card.workspaceId, card.pool]), [
        [workspaceA, 'A'],
        [workspaceB, 'B'],
    ]);
    // Their ids are the ones the popup composes for the same statuses.
    const accountIds = accountLayoutIds('go', [workspaceA, workspaceB]);
    const suffixMap = new Map([
        [`go\n${workspaceA}`, accountIds[0].slice('go:'.length)],
        [`go\n${workspaceB}`, accountIds[1].slice('go:'.length)],
    ]);
    const popup = withPoolLayoutIds(expanded, assignLayoutIds(expanded), options, suffixMap);
    assert.deepEqual(popup.sort(), cards.map(card => card.id).sort());
});

// ---- Review round 5: hidden-only account pools and membership changes ----

// `{workspaceId: resolved account suffix}` for provider `key`.
function accountSuffixByName(key, workspaceIds) {
    const ids = accountLayoutIds(key, workspaceIds);
    const map = {};
    workspaceIds.forEach((workspace, index) => {
        map[workspace] = ids[index].slice(key.length + 1);
    });
    return map;
}

test("hiding an account's only pool does not expose its metrics (finding 1)", () => {
    const workspaceA = 'aaa111';
    const workspaceB = 'bbb222';
    const allOptions = [
        {key: 'go', pool: 'A', workspace: workspaceA},
        {key: 'go', pool: 'B', workspace: workspaceB},
    ];
    const visible = [allOptions[1]];
    const statusA = {key: 'go', workspace_id: workspaceA, state: 'ok',
        metrics: [{label: 'A 5h', pool: 'A'}]};
    const statusB = {key: 'go', workspace_id: workspaceB, state: 'ok',
        metrics: [{label: 'B 5h', pool: 'B'}]};
    // Account A's only pool is hidden: it renders no card, and its metric must
    // not come back through the merged fallback.
    const expanded = expandPoolStatuses([statusA, statusB], ['go'], visible, allOptions);
    assert.deepEqual(expanded.map(entry => [entry.workspace_id, entry.pool]), [
        [workspaceB, 'B'],
    ]);
    const suffixes = accountSuffixByName('go', [workspaceA, workspaceB]);
    const suffixMap = new Map([
        [`go\n${workspaceA}`, suffixes[workspaceA]],
        [`go\n${workspaceB}`, suffixes[workspaceB]],
    ]);
    const popup = withPoolLayoutIds(expanded, assignLayoutIds(expanded), allOptions, suffixMap);
    assert.deepEqual(popup, [`go:${suffixes[workspaceB]}@B`]);
    // An account the remembered membership says nothing about keeps the
    // legacy merged fallback (an older backend).
    const unknown = {key: 'go', workspace_id: 'ccc333', state: 'ok',
        metrics: [{label: 'X 5h', pool: 'X'}]};
    assert.deepEqual(expandPoolStatuses([unknown], ['go'], visible, allOptions), [unknown]);
    // The editor shows the same single card.
    const data = goData({
        'pool-options': allOptions.map(option => JSON.stringify(option)),
        'hidden-pools': [hiddenPoolEntry('go', 'A')],
        'popup-layout': JSON.stringify({columns: 3, providers: [
            {id: 'claude', order: ['5h']},
            {id: popup[0], order: ['B 5h']},
        ]}),
    });
    data.goAccounts = [
        {title: 'A', workspaceId: workspaceA},
        {title: 'B', workspaceId: workspaceB},
    ];
    const cards = shownPoolCards('go', data);
    assert.deepEqual(cards.map(card => [card.workspaceId, card.pool]), [[workspaceB, 'B']]);
    assert.deepEqual(cards.map(card => card.id), popup);
});

test('split detection follows membership changes in both consumers (finding 2)', () => {
    const workspaceA = 'aaa111';
    const workspaceB = 'bbb222';
    const suffixes = accountSuffixByName('go', [workspaceA, workspaceB]);
    const accountsByKey = {go: suffixes};
    const layout = JSON.stringify({columns: 3, providers: [
        {id: 'claude', order: ['5h']},
        {id: `go:${suffixes[workspaceA]}@A`, order: []},
        {id: `go:${suffixes[workspaceB]}@B`, order: []},
    ]});
    const initial = [
        {key: 'go', pool: 'A', workspace: workspaceA},
        {key: 'go', pool: 'B', workspace: workspaceB},
    ];
    // Both consumers agree while each account reports the saved pool.
    assert.deepEqual([...poolSplitKeys(layout, initial, accountsByKey)], ['go']);
    const initialData = goData({'pool-options': initial.map(option => JSON.stringify(option)),
        'popup-layout': layout});
    initialData.goAccounts = [
        {title: 'A', workspaceId: workspaceA},
        {title: 'B', workspaceId: workspaceB},
    ];
    assert.deepEqual([...poolSplitProviders(initialData)], ['go']);
    // The memberships swap between fetches: neither saved combination is
    // valid any more, and both consumers must fall back to the merged cards.
    const swapped = [
        {key: 'go', pool: 'B', workspace: workspaceA},
        {key: 'go', pool: 'A', workspace: workspaceB},
    ];
    assert.deepEqual([...poolSplitKeys(layout, swapped, accountsByKey)], []);
    const swappedData = goData({'pool-options': swapped.map(option => JSON.stringify(option)),
        'popup-layout': layout});
    swappedData.goAccounts = [
        {title: 'A', workspaceId: workspaceA},
        {title: 'B', workspaceId: workspaceB},
    ];
    assert.deepEqual([...poolSplitProviders(swappedData)], []);
    // A layout holding a card of the new membership is split again.
    const moved = JSON.stringify({columns: 3, providers: [
        {id: 'claude', order: ['5h']},
        {id: `go:${suffixes[workspaceA]}@B`, order: []},
    ]});
    assert.deepEqual([...poolSplitKeys(moved, swapped, accountsByKey)], ['go']);
    const movedData = goData({'pool-options': swapped.map(option => JSON.stringify(option)),
        'popup-layout': moved});
    movedData.goAccounts = [
        {title: 'A', workspaceId: workspaceA},
        {title: 'B', workspaceId: workspaceB},
    ];
    assert.deepEqual([...poolSplitProviders(movedData)], ['go']);
});

// ---- Second-opinion review: P2/P3 findings ----

test('showing a hidden pool re-enables a provider whose cards were all removed (P2-1)', async () => {
    const log = installServer();
    const data = splitData();
    hydrate(data);
    for (const cardId of ['gemini:Gemini', 'gemini:C_C']) {
        const pool = poolCards('gemini').find(card => card.id === cardId).pool;
        const removed = state.layout.providers.filter(provider => provider.id !== cardId);
        await saveChange({
            settings: {
                ...cardSelectionSettings(removed.map(provider => provider.id)),
                'hidden-pools': hiddenPoolsWith(
                    'gemini', pool, state.settings['hidden-pools'] ?? [], true),
            },
            layout: {...state.layout, providers: removed},
        });
    }
    assert.deepEqual(enabledCardIds(), ['claude']);
    // The tray's show action restores the card and the provider with it.
    const hidden = hiddenPoolsWith(
        'gemini', 'Gemini', state.settings['hidden-pools'] ?? [], false);
    const {layout: next, cardIds} = showPoolCards(state.layout, 'gemini', 'Gemini', data);
    assert.deepEqual(cardIds, ['gemini:Gemini']);
    await saveChange({
        settings: {...cardSelectionSettings(next.providers.map(provider => provider.id)),
            'hidden-pools': hidden},
        layout: next,
    });
    const saved = log.finished.filter(entry => entry.path === '/api/layout').at(-1).payload;
    assert.ok(saved.settings.providers.includes('gemini'));
    assert.deepEqual(enabledCardIds(), ['claude', 'gemini:Gemini']);
    // The restored pool renders, the other one stays hidden.
    assert.deepEqual(shownPoolCards('gemini', {
        ...data,
        settings: {...data.settings, 'popup-layout': JSON.stringify(saved.layout),
            'hidden-pools': saved.settings['hidden-pools']},
    }).map(card => card.id), ['gemini:Gemini']);
});

test('a surviving colliding pool keeps its id and card settings (P2-2)', () => {
    // C/C held the plain suffix; when it disappears, C_C must keep C_C#2 and
    // not inherit the freed id.
    const hints = poolCardHints([{key: 'gemini', pool: 'C_C', suffix: 'C_C#2'}]);
    assert.deepEqual([...poolCardIds('gemini', ['C_C'], null, hints)],
        [[poolCardKey('', 'C_C'), 'gemini:C_C#2']]);
    assert.deepEqual([...poolCardIds('gemini', ['C_C'])],
        [[poolCardKey('', 'C_C'), 'gemini:C_C']]);
    // The remembered suffix survives the refresh that dropped the other pool.
    const previous = [
        JSON.stringify({key: 'gemini', pool: 'C/C', suffix: 'C_C'}),
        JSON.stringify({key: 'gemini', pool: 'C_C', suffix: 'C_C#2'}),
    ];
    assert.deepEqual(
        parsePoolOptions(mergePoolOptions(previous, [
            {key: 'gemini', state: 'ok', metrics: [{pool: 'C_C'}]},
        ])),
        [{key: 'gemini', pool: 'C_C', suffix: 'C_C#2'}],
    );
    // The saved entry, its order and its custom label stay with that id.
    const data = baseData({
        'pool-options': [JSON.stringify({key: 'gemini', pool: 'C_C', suffix: 'C_C#2'})],
        'metric-options': ['gemini:C_C 5h'],
        'popup-layout': JSON.stringify({columns: 3, providers: [
            {id: 'claude', order: ['5h']},
            {id: 'gemini:C_C#2', order: ['C_C 5h'], title: 'Survivor'},
        ]}),
    });
    assert.deepEqual(poolCards('gemini', data).map(card => card.id), ['gemini:C_C#2']);
    assert.deepEqual([...poolSplitProviders(data)], ['gemini']);
    hydrate(data);
    const entry = state.layout.providers.find(provider => provider.id === 'gemini:C_C#2');
    assert.equal(entry.title, 'Survivor');
    assert.deepEqual(entry.order, ['C_C 5h']);
});

test('hidden-pools entries can hide one account\'s card (P3-1)', () => {
    const workspaceA = 'aaa111';
    const workspaceB = 'bbb222';
    const scoped = [hiddenPoolEntry('go', 'A', workspaceA)];
    assert.deepEqual(parseHiddenPoolEntries(scoped),
        [{key: 'go', pool: 'A', workspace: workspaceA}]);
    assert.equal(isPoolHidden('go', 'A', scoped, workspaceA), true);
    assert.equal(isPoolHidden('go', 'A', scoped, workspaceB), false);
    // A legacy/provider-wide entry still hides every account.
    const wide = [hiddenPoolEntry('go', 'A')];
    assert.equal(isPoolHidden('go', 'A', wide, workspaceB), true);
    // Showing one account's entry keeps the other accounts' entries.
    assert.deepEqual(
        hiddenPoolsWith('go', 'A', [hiddenPoolEntry('go', 'B', workspaceB), ...scoped], false, workspaceA),
        [hiddenPoolEntry('go', 'B', workspaceB)],
    );
    // The editor keeps the other account's card while A's copy is hidden.
    const suffixes = accountSuffixByName('go', [workspaceA, workspaceB]);
    const options = [
        {key: 'go', pool: 'A', workspace: workspaceA},
        {key: 'go', pool: 'A', workspace: workspaceB},
    ];
    const data = goData({
        'pool-options': options.map(option => JSON.stringify(option)),
        'hidden-pools': scoped,
        'popup-layout': JSON.stringify({columns: 3, providers: [
            {id: 'claude', order: ['5h']},
            {id: `go:${suffixes[workspaceA]}@A`, order: []},
            {id: `go:${suffixes[workspaceB]}@A`, order: []},
        ]}),
    });
    data.goAccounts = [
        {title: 'A', workspaceId: workspaceA},
        {title: 'B', workspaceId: workspaceB},
    ];
    assert.deepEqual(shownPoolCards('go', data).map(card => card.workspaceId), [workspaceB]);
});

test('same-pool cards of different accounts get distinct titles (P3-2)', () => {
    const workspaceA = 'aaa111';
    const workspaceB = 'bbb222';
    const statuses = [
        {key: 'go', workspace_id: workspaceA, state: 'ok',
            metrics: [{label: 'A 5h', pool: 'A'}]},
        {key: 'go', workspace_id: workspaceB, state: 'ok',
            metrics: [{label: 'A 5h', pool: 'A'}]},
    ];
    const options = [
        {key: 'go', pool: 'A', workspace: workspaceA},
        {key: 'go', pool: 'A', workspace: workspaceB},
    ];
    const expanded = expandPoolStatuses(statuses, ['go'], options);
    const headerOptions = {showCardTitle: true, showOrgName: true, showUserInfo: false};
    assert.deepEqual(
        expanded.map(status => providerHeaderLabels(status, headerOptions).title),
        ['A \u00b7 1', 'A \u00b7 2'],
    );
    // A custom label still wins, and a pool only one account shows keeps the
    // plain pool name.
    assert.equal(providerHeaderLabels(expanded[0], {...headerOptions, customTitle: 'Mine'}).title, 'Mine');
    const single = expandPoolStatuses([statuses[0]], ['go'], [options[0]]);
    assert.equal(single[0].poolLabel, 'A');
    assert.equal(providerHeaderLabels(single[0], headerOptions).title, 'A');
});

// ---- Round 7: prefix labels, scoped pruning, composed id stability ----

test('a pool name that prefixes another does not steal its gauges (P2)', () => {
    const labels = ['Premium 5h', 'Premium Extended 5h', 'Premium Extended 7d'];
    const pools = ['Premium', 'Premium Extended'];
    assert.deepEqual(poolMetricLabels(labels, 'Premium', pools), ['Premium 5h']);
    assert.deepEqual(
        poolMetricLabels(labels, 'Premium Extended', pools),
        ['Premium Extended 5h', 'Premium Extended 7d'],
    );
    // The two-argument form keeps the older prefix rule.
    assert.deepEqual(
        poolMetricLabels(labels, 'Premium'),
        ['Premium 5h', 'Premium Extended 5h', 'Premium Extended 7d'],
    );
    // End to end: each pool card owns only its own gauges.
    const data = baseData({
        'pool-options': pools.map(pool => JSON.stringify({key: 'gemini', pool})),
        'metric-options': ['gemini:Premium 5h', 'gemini:Premium Extended 5h'],
        'popup-layout': JSON.stringify({columns: 3, providers: [
            {id: 'gemini:Premium', order: ['Premium 5h', 'Premium Extended 5h']},
            {id: 'gemini:Premium_Extended', order: ['Premium Extended 5h']},
        ]}),
    });
    const metrics = metricMap(data);
    assert.deepEqual(metrics.get('gemini:Premium'), ['Premium 5h']);
    assert.deepEqual(metrics.get('gemini:Premium_Extended'), ['Premium Extended 5h']);
});

test('scoped hidden entries follow account membership (P3)', () => {
    const workspaceA = 'aaa111';
    const workspaceB = 'bbb222';
    const options = [
        {key: 'go', pool: 'B', workspace: workspaceA},
        {key: 'go', pool: 'A', workspace: workspaceB},
    ];
    const data = goData({
        'pool-options': options.map(option => JSON.stringify(option)),
        'hidden-pools': [hiddenPoolEntry('go', 'A', workspaceA)],
    });
    data.goAccounts = [
        {title: 'A', workspaceId: workspaceA},
        {title: 'B', workspaceId: workspaceB},
    ];
    // Account A no longer reports pool A: its hidden entry is pruned and the
    // tray never offers a card that cannot exist.
    hydrate(data);
    assert.deepEqual(state.settings['hidden-pools'], []);
    assert.deepEqual(hiddenPools(), []);
    const {layout: shown, cardIds} = showPoolCards(state.layout, 'go', 'A', data, workspaceA);
    assert.deepEqual(cardIds, []);
    assert.equal(shown, state.layout);
    // A legacy provider-wide entry keeps the old rule: it survives while any
    // account still reports the pool.
    const legacy = goData({
        'pool-options': options.map(option => JSON.stringify(option)),
        'hidden-pools': [hiddenPoolEntry('go', 'A')],
    });
    legacy.goAccounts = data.goAccounts;
    hydrate(legacy);
    assert.deepEqual(state.settings['hidden-pools'], [hiddenPoolEntry('go', 'A')]);
});

test('composed ids stay stable when a truncation collision disappears (P3)', () => {
    const account = 'acct1';
    const prefix = 'y'.repeat(60);
    const pools = [`${prefix}A`, `${prefix}B`];
    const first = [...poolCardIds('go', pools, [account])];
    assert.equal(new Set(first.map(([, id]) => id)).size, 2);
    const hints = new Map(first.map(([key, id]) => [key, id.slice('go:'.length)]));
    const survivorId = first.find(([key]) => key.endsWith('B'))[1];
    // The first pool disappears: the survivor keeps its composed id instead
    // of taking the freed one.
    assert.deepEqual(
        [...poolCardIds('go', [pools[1]], [account], hints)].map(([, id]) => id),
        [survivorId],
    );
    // End to end through the editor helper and a stored composed suffix.
    const data = goData({
        'pool-options': [JSON.stringify({
            key: 'go', pool: pools[1], workspace: account,
            suffix: survivorId.slice('go:'.length),
        })],
        'metric-options': [`go:${pools[1]} 5h`],
    });
    data.goAccounts = [{title: 'A', workspaceId: account}];
    assert.deepEqual(poolCards('go', data).map(card => card.id), [survivorId]);
});

// ---- Round 9 re-review: stable unknown pools, absent providers, chips ----

test('the popup keeps composed ids when the provider is absent (round 9)', () => {
    const entries = [{key: 'go', pool: 'C_C', workspace: 'acct1', suffix: 'acct1@C_C#2'}];
    // The provider is absent from a refresh: no account identity is available,
    // so the stored suffix must stay instead of being recomputed from an
    // empty map.
    assert.deepEqual(refreshPoolOptionSuffixes('go', entries, {}), entries);
    // The provider is present again: the suffix re-resolves to the same
    // composed id.
    assert.deepEqual(
        refreshPoolOptionSuffixes('go', entries, {acct1: 'acct1'}),
        entries,
    );
});

test('the tray does not offer hidden pools of hidden accounts (round 9)', () => {
    const workspaceA = 'aaa111';
    const workspaceB = 'bbb222';
    const options = [
        {key: 'go', pool: 'B', workspace: workspaceA},
        {key: 'go', pool: 'B', workspace: workspaceB},
    ];
    const data = goData({
        'pool-options': options.map(option => JSON.stringify(option)),
        'hidden-pools': [
            hiddenPoolEntry('go', 'B', workspaceA),
            hiddenPoolEntry('go', 'B', workspaceB),
        ],
        'hidden-accounts': ['go:aaa111'],
        'popup-layout': JSON.stringify({columns: 3, providers: [
            {id: 'claude', order: ['5h']},
            {id: `go:${accountSuffixByName('go', [workspaceB])[workspaceB]}@B`, order: []},
        ]}),
    });
    data.goAccounts = [
        {title: 'A', workspaceId: workspaceA},
        {title: 'B', workspaceId: workspaceB},
    ];
    // Account A is hidden: the popup cannot show its card, so its restore
    // chip is not offered; account B's chip is.
    assert.deepEqual(restorableHiddenPools(data).map(entry => entry.workspace), [workspaceB]);
    // Unscoped entries stay offered.
    const unscoped = {...data, settings: {
        ...data.settings,
        'hidden-pools': [hiddenPoolEntry('go', 'B')],
    }};
    assert.deepEqual(
        restorableHiddenPools(unscoped).map(entry => entry.workspace ?? ''),
        [''],
    );
});

// ---- Round 11: backend pool rename upgrade path ----

test('saved cards follow a backend pool-name change (round 11)', () => {
    // Unknown groups moved from their first word to the full title.  An old
    // single-word name is migrated only when exactly one new pool extends it.
    assert.deepEqual(
        [...poolNameMigrations(['Aurora'], ['Aurora models'])],
        [['Aurora', 'Aurora models']],
    );
    // Ambiguous: two new pools extend the old name -> nothing is renamed.
    assert.deepEqual(
        [...poolNameMigrations(['Aurora'], ['Aurora models', 'Aurora extended'])],
        [],
    );
    // A multi-word old name is not a historical abbreviation.
    assert.deepEqual(
        [...poolNameMigrations(['Aurora models'], ['Aurora models extra'])],
        [],
    );
    // The new name already has remembered entries of its own.
    assert.deepEqual(
        [...poolNameMigrations(['Aurora', 'Aurora models'], ['Aurora models'])],
        [],
    );

    const layout = JSON.stringify({columns: 3, providers: [
        {id: 'claude', order: ['5h']},
        {id: 'gemini:Aurora', order: ['Aurora 5h'], title: 'Mine', col: 1, row: 0},
    ]});
    const options = [JSON.stringify({key: 'gemini', pool: 'Aurora', suffix: 'Aurora'})];
    const hidden = [hiddenPoolEntry('gemini', 'Aurora')];
    const migrated = migratePoolNameSettings(
        layout, options, hidden, {gemini: ['Aurora models']});
    const migratedLayout = JSON.parse(migrated.layout);
    const card = migratedLayout.providers.find(provider => provider.id === 'gemini:Aurora_models');
    assert.ok(card, 'the saved card moved to the new pool id');
    // Its custom label, position and gauge order survive; the gauge labels
    // themselves follow the pool name.
    assert.equal(card.title, 'Mine');
    assert.deepEqual(card.order, ['Aurora models 5h']);
    assert.equal(card.col, 1);
    assert.equal(migratedLayout.providers.some(provider => provider.id === 'gemini:Aurora'), false);
    // The remembered pool and the hidden entry follow; the suffix is
    // re-resolved for the new name.
    assert.deepEqual(parsePoolOptions(migrated.options), [{key: 'gemini', pool: 'Aurora models'}]);
    assert.deepEqual(parseHiddenPoolEntries(migrated.hidden),
        [{key: 'gemini', pool: 'Aurora models'}]);
    // Unrelated settings are returned untouched.
    const untouched = migratePoolNameSettings(layout, options, hidden, {gemini: ['Gemini']});
    assert.equal(untouched.layout, layout);
    assert.deepEqual(untouched.options, options);
    assert.deepEqual(untouched.hidden, hidden);
});

test('the upgraded pool card keeps its saved entry through hydrate (round 11)', () => {
    const layout = JSON.stringify({columns: 3, providers: [
        {id: 'claude', order: ['5h']},
        {id: 'gemini:Aurora', order: ['Aurora 5h'], title: 'Mine'},
    ]});
    const migrated = migratePoolNameSettings(
        layout,
        [JSON.stringify({key: 'gemini', pool: 'Aurora', suffix: 'Aurora'})],
        [],
        {gemini: ['Aurora models']},
    );
    const data = baseData({
        'popup-layout': migrated.layout,
        'pool-options': migrated.options,
        'metric-options': ['gemini:Aurora models 5h'],
    });
    hydrate(data);
    assert.deepEqual([...poolSplitProviders()], ['gemini']);
    const card = state.layout.providers.find(provider => provider.id === 'gemini:Aurora_models');
    assert.ok(card, 'the migrated card renders');
    assert.equal(card.title, 'Mine');
    assert.deepEqual(card.order, ['Aurora models 5h']);
});

test('the layout migration persists a renamed pool card (round 13)', () => {
    // The extension's migration path: snapshot stored settings, migrate, and
    // persist by comparing with the ORIGINAL snapshot.  No go/codex entry
    // needs account work here, which is exactly the case where comparing
    // against an intermediate value dropped the renamed layout.
    const layout = JSON.stringify({columns: 3, providers: [
        {id: 'claude', order: ['5h']},
        {id: 'gemini:Aurora', order: ['Aurora 5h'], title: 'Mine', col: 1, row: 0},
    ]});
    const stored = {
        layout,
        poolOptions: [JSON.stringify({key: 'gemini', pool: 'Aurora', suffix: 'Aurora'})],
        hiddenPools: [],
        hiddenAccounts: [],
        topbarMetrics: [],
        metricOptions: ['gemini:Aurora 5h'],
        hiddenMetrics: [],
        codexWorkspaceIds: [],
        statuses: [{key: 'gemini', state: 'ok',
            metrics: [{label: 'Aurora models 5h', pool: 'Aurora models'}]}],
    };
    const migrated = migrateStoredLayout(stored);
    assert.notEqual(migrated.layout, stored.layout);
    const written = new Map();
    const adapter = {
        set_string: (key, value) => written.set(key, value),
        set_strv: (key, value) => written.set(key, value),
    };
    persistMigratedSettings(adapter, stored, migrated);
    assert.ok(written.has('popup-layout'), 'the renamed layout must be persisted');
    assert.equal(written.get('popup-layout'), migrated.layout);
    assert.ok(written.has('pool-options'));
    assert.ok(written.has('metric-options'));
    // The persisted settings render the renamed card with its label, order
    // and position.
    hydrate(baseData({
        'popup-layout': written.get('popup-layout'),
        'pool-options': written.get('pool-options'),
        'metric-options': written.get('metric-options'),
    }));
    assert.deepEqual([...poolSplitProviders()], ['gemini']);
    const card = state.layout.providers.find(provider => provider.id === 'gemini:Aurora_models');
    assert.ok(card, 'the migrated card renders');
    assert.equal(card.title, 'Mine');
    assert.deepEqual(card.order, ['Aurora models 5h']);
    assert.equal(card.col, 1);
    // A second pass over the migrated values writes nothing.
    const settled = {
        ...stored,
        layout: migrated.layout,
        poolOptions: migrated.poolOptions,
        metricOptions: migrated.metricOptions,
    };
    const second = new Map();
    persistMigratedSettings(
        {set_string: (key, value) => second.set(key, value),
            set_strv: (key, value) => second.set(key, value)},
        settled,
        migrateStoredLayout(settled),
    );
    assert.equal(second.size, 0);
});

test('saved Codex accounts coexist with pool split and drive bare-entry migration', () => {
    const accounts = [
        {index: 1, title: 'Work', workspaceId: 'fp1'},
        {index: 2, title: 'Home', workspaceId: 'fp2'},
    ];
    const data = baseData({
        providers: ['claude', 'codex'],
        'pool-options': [JSON.stringify({key: 'codex', pool: 'Codex'})],
        'metric-options': ['claude:5h', 'codex:Codex 5h'],
        'hidden-accounts': [],
    });
    data.providers = [{id: 'claude'}, {id: 'codex', title: 'Codex'}];
    data.codexAccounts = accounts;

    // The bare `codex` entry goes to the first saved account while accounts
    // are active, and to the first remembered workspace without them.
    const migrated = migrateStoredLayout({
        layout: JSON.stringify({columns: 3, providers: [{id: 'codex'}]}),
        statuses: [
            {key: 'codex', state: 'ok', workspace_id: 'fp1', account: true},
            {key: 'codex', state: 'ok', workspace_id: 'fp2', account: true},
        ],
    });
    assert.deepEqual(
        JSON.parse(migrated.layout).providers.map(provider => provider.id),
        ['codex:fp1']);
    const browser = migrateStoredLayout({
        layout: JSON.stringify({columns: 3, providers: [{id: 'codex'}]}),
        codexWorkspaceIds: ['ws-a'],
        statuses: [{key: 'codex', state: 'ok', workspace_id: 'ws-a'}],
    });
    assert.deepEqual(
        JSON.parse(browser.layout).providers.map(provider => provider.id),
        ['codex:ws-a']);

    hydrate(data);
    assert.equal(store.legacyCardIds().codex, 'codex:fp1');
    assert.deepEqual(
        store.layoutCards(data).map(card => card.id),
        ['claude', 'codex:fp1', 'codex:fp2']);

    // Split into pools: the saved accounts compose with the pool id, and a
    // hidden account drops its own pool card.
    const poolIds = poolCardIds('codex', ['Codex'], ['fp1', 'fp2']);
    const splitLayout = JSON.stringify({
        columns: 3,
        providers: [
            {id: poolIds.get(poolCardKey('fp1', 'Codex'))},
            {id: poolIds.get(poolCardKey('fp2', 'Codex'))},
        ],
    });
    const splitOptions = data.settings['metric-options'];
    const split = {
        ...data,
        settings: {...data.settings, 'popup-layout': splitLayout,
            'metric-options': splitOptions},
    };
    const cards = store.layoutCards(split).filter(card => card.providerId === 'codex');
    assert.equal(cards.length, 2);
    assert.ok(cards.every(card => card.id.includes('@Codex')));
    const hidden = {
        ...split,
        settings: {...split.settings, 'hidden-accounts': ['codex:fp2']},
    };
    const shown = store.shownPoolCards('codex', hidden);
    assert.deepEqual([...new Set(shown.map(card => card.workspaceId))], ['fp1']);
});
