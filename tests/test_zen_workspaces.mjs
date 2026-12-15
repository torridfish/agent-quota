import assert from 'node:assert/strict';
import test from 'node:test';
import {
    accountLayoutIdMap, assignLayoutIds, expandPoolStatuses, migrateStoredLayout,
    persistMigratedSettings, withPoolLayoutIds,
} from '../gnome-shell-extension/layout-model.js';
import {filterHiddenAccounts, hiddenPoolEntry} from '../gnome-shell-extension/workspace-selection.js';
import {providerPlan} from '../gnome-shell-extension/provider-header.js';

globalThis.window = {location: {search: '?token=t'}, setTimeout: () => 0, clearTimeout() {}};
globalThis.document = {getElementById: () => null};
const store = await import('../gnome-shell-extension/web-settings/store.js');
const workspaces = [
    {index: 1, workspaceId: 'wrk_a', title: 'Team (EU)'},
    {index: 3, workspaceId: 'wrk_b', title: ''},
];
const statuses = workspaces.map(({workspaceId, title}, i) => ({
    key: 'zen', workspace_id: workspaceId, plan: title || workspaceId,
    state: i ? 'ok' : 'net_err', metrics: i ? [{pool: 'Paid'}, {pool: 'Free'}] : [],
}));

function zenData(settings = {}) {
    return {
        providers: [{id: 'zen', title: 'OpenCode Zen'}],
        zenWorkspaces: workspaces, zenWorkspacesError: null,
        settings: {
            providers: ['zen'], 'override-providers': true, 'provider-order': ['zen'],
            'metric-options': ['zen:Balance'], 'layout-columns': 3, 'popup-layout': '',
            ...settings,
        },
    };
}

test('the layout editor and popup agree on Zen card identity, labels and visibility', () => {
    const hidden = ['zen:wrk_a'];
    store.hydrate(zenData({'hidden-accounts': hidden}));
    assert.deepEqual(store.layoutCards().map(c => c.id), assignLayoutIds(statuses));
    assert.deepEqual(store.layoutCards().map(c => c.title), ['OpenCode Zen · Team (EU)', 'OpenCode Zen · wrk_b']);
    assert.equal(providerPlan(statuses[0], false), 'Team (EU)');
    assert.deepEqual(store.enabledCardIds(), assignLayoutIds(filterHiddenAccounts(statuses, hidden)));
    assert.deepEqual(store.cardSelectionSettings(['zen:wrk_a'])['hidden-accounts'], ['zen:wrk_b']);
    assert.equal(store.legacyCardIds().zen, 'zen:wrk_a');
    store.hydrate({...zenData(), zenWorkspaces: []});
    assert.deepEqual(store.enabledCardIds(), ['zen']);
    assert.deepEqual(store.cardWorkspaceIds().zen, []);
    store.hydrate({...zenData(), zenWorkspaces: [], zenWorkspacesError: 'unreadable'});
    assert.equal(store.cardWorkspaceIds().zen, null);
});

test('the first configured Zen workspace inherits the bare layout even on failure', () => {
    const stored = {
        layout: JSON.stringify({columns: 3, providers: [
            {id: 'zen', title: 'Mine', col: 1, order: ['Balance']}, {id: 'claude'},
        ]}),
        statuses: [...statuses, {key: 'claude', workspace_id: 'fp'}],
        hiddenAccounts: ['zen:wrk_a'],
    };
    const writes = [];
    const settings = {set_string: (key, value) => writes.push([key, value])};
    const migrated = migrateStoredLayout(stored);
    assert.deepEqual(JSON.parse(migrated.layout).providers, [
        {id: 'zen:wrk_a', title: 'Mine', col: 1, order: ['Balance']}, {id: 'claude:fp'},
    ]);
    persistMigratedSettings(settings, stored, migrated);
    assert.deepEqual(writes, [['popup-layout', migrated.layout]]);
    const next = {...stored, ...migrated};
    assert.deepEqual(persistMigratedSettings(settings, next, migrateStoredLayout(next)), []);
    assert.equal(migrateStoredLayout({...stored, statuses: [{key: 'zen'}]}).layout, stored.layout);
});

test('Zen pool cards share popup IDs and restore only visible workspace pools', () => {
    const options = workspaces.flatMap(({workspaceId}) => ['Paid', 'Free'].map(pool =>
        ({key: 'zen', workspace: workspaceId, pool})));
    const data = zenData({'pool-options': options.map(o => JSON.stringify(o))});
    const ids = accountLayoutIdMap(statuses, store.ACCOUNT_PROVIDER_IDS);
    const suffixes = new Map([...ids].map(([key, id]) => [key, id.slice('zen:'.length)]));
    const expanded = expandPoolStatuses(statuses, ['zen'], options);
    const popup = withPoolLayoutIds(expanded, assignLayoutIds(expanded), options, suffixes);
    const cards = store.poolCards('zen', data);
    assert.equal(cards.length, 4);
    assert.deepEqual(cards.map(card => card.id).sort(), popup.sort());
    data.settings['popup-layout'] = JSON.stringify({columns: 3, providers: cards.map(({id}) => ({id}))});
    data.settings['hidden-pools'] = [hiddenPoolEntry('zen', 'Paid', 'wrk_a')];
    assert.deepEqual(store.enabledCardIds(data).sort(), popup.filter(id => id !== 'zen:wrk_a@Paid'));
    assert.deepEqual(store.restorableHiddenPools(data).map(e => e.workspace), ['wrk_a']);
    data.settings['hidden-accounts'] = ['zen:wrk_a'];
    assert.deepEqual(store.restorableHiddenPools(data), []);
    assert.deepEqual(store.enabledCardIds(data).sort(), ['zen:wrk_b@Free', 'zen:wrk_b@Paid']);
});

test('a partial Zen save returns row errors while applying valid rows', async () => {
    store.hydrate(zenData());
    const saved = [{index: 1, workspaceId: 'wrk_a', title: 'x'.repeat(41)},
        {index: 2, workspaceId: 'wrk_b', title: 'Renamed'}];
    const errors = ['workspace 1: workspace title is longer than 40 characters'];
    globalThis.fetch = async () => ({ok: true, json: async () => ({workspaces: saved, errors})});
    const result = await store.saveZenWorkspaces(
        saved.map(({workspaceId, title}) => ({workspaceId, title})), workspaces);
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.deepEqual(result.errors, errors);
    assert.deepEqual(store.state.data.zenWorkspaces, saved);
});

test('the queued Zen save prunes removed workspace IDs and preserves other providers', async () => {
    store.hydrate(zenData({'hidden-accounts': ['zen:wrk_a', 'go:keep']}));
    const saved = [{...workspaces[1], index: 1}];
    globalThis.fetch = async (path, {body}) => ({ok: true, json: async () =>
        path === '/api/zen-workspaces' ? {workspaces: saved}
            : {ok: true, ...JSON.parse(body)}});
    await store.saveZenWorkspaces([{workspaceId: 'wrk_b', title: ''}], workspaces);
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.deepEqual(store.state.data.zenWorkspaces, saved);
    assert.deepEqual(store.state.settings['hidden-accounts'], ['go:keep']);
    assert.deepEqual(store.enabledCardIds(), ['zen:wrk_b']);
});
