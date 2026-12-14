import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {
    accountLayoutIdMap, assignLayoutIds, expandPoolStatuses, migrateStoredLayout,
    withPoolLayoutIds,
} from '../gnome-shell-extension/layout-model.js';
import {filterHiddenAccounts, hiddenPoolEntry} from '../gnome-shell-extension/workspace-selection.js';

const extension = readFileSync(new URL('../gnome-shell-extension/extension.js', import.meta.url), 'utf8');
globalThis.window = {location: {search: '?token=t'}, setTimeout: () => 0, clearTimeout() {}};
globalThis.document = {getElementById: () => null};
const store = await import('../gnome-shell-extension/web-settings/store.js');

const work = 'abc123def456';
const home = 'def456abc123';
const accounts = [
    {index: 1, title: 'Work (EU)', workspaceId: work},
    {index: 2, title: 'Home', workspaceId: home},
];
const statuses = accounts.map(({title, workspaceId}, index) => ({
    key: 'gemini', workspace_id: workspaceId, plan: title, account: true,
    state: index ? 'ok' : 'auth_err', metrics: index ? [{label: 'C/C 5h', pool: 'C/C'}] : [],
}));
function data(settings = {}, saved = accounts) {
    return {
        providers: [{id: 'gemini', title: 'Gemini'}], geminiAccounts: saved,
        settings: {
            providers: ['gemini'], 'provider-order': ['gemini'], 'override-providers': true,
            'layout-columns': 3, 'metric-options': ['gemini:C/C 5h'], ...settings,
        },
    };
}

test('the popup resolves Gemini ids before hiding accounts, including errors', () => {
    const registration = extension.match(/this\._accountLayoutIds = accountLayoutIdMap\(statuses, \[(.*?)\]\)/);
    assert.ok(registration && registration.index < extension.indexOf('statuses = filterHiddenAccounts('));
    const keys = [...registration[1].matchAll(/'([^']+)'/g)].map(match => match[1]);
    assert.deepEqual([...accountLayoutIdMap(statuses, keys).values()], [`gemini:${work}`, `gemini:${home}`]);
    assert.deepEqual(filterHiddenAccounts(statuses, [`gemini:${home}`]), [statuses[0]]);
});

test('the agy card keeps its id and the first saved account inherits its layout once', () => {
    store.hydrate(data({}, []));
    assert.deepEqual(store.enabledCardIds(), ['gemini']);
    assert.deepEqual(store.cardWorkspaceIds().gemini, []);
    const layout = JSON.stringify({columns: 3, providers: [{id: 'gemini', order: ['C/C 5h'], title: 'Mine'}]});
    assert.equal(migrateStoredLayout({layout, statuses: [{key: 'gemini'}]}).layout, layout);
    const migrated = migrateStoredLayout({layout, statuses});
    assert.deepEqual(JSON.parse(migrated.layout).providers, [
        {id: `gemini:${work}`, order: ['C/C 5h'], title: 'Mine'},
    ]);
    assert.equal(migrateStoredLayout({...migrated, statuses}).layout, migrated.layout);
});

test('a Gemini rename retains the hidden card and an unreadable list preserves layout ids', () => {
    store.hydrate(data({'hidden-accounts': [`gemini:${home}`]}, [accounts[0], {...accounts[1], title: 'Lab'}]));
    assert.deepEqual(store.layoutCards().map(card => [card.id, card.title]), [
        [`gemini:${work}`, 'Gemini · Work (EU)'], [`gemini:${home}`, 'Gemini · Lab'],
    ]);
    assert.deepEqual(store.enabledCardIds(), [`gemini:${work}`]);
    assert.equal(store.cardWorkspaceIds({...data({}, []), geminiAccountsError: 'unreadable'}).gemini, null);
});

test('split Gemini cards use the same composed ids for a failed and a healthy account', () => {
    const options = [work, home].map(workspace => ({key: 'gemini', pool: 'C/C', workspace}));
    const ids = [work, home].map(id => `gemini:${id}@C_C`);
    const settings = {
        'pool-options': options.map(option => JSON.stringify(option)),
        'popup-layout': JSON.stringify({columns: 3, providers: ids.map(id => ({id, order: ['C/C 5h']}))}),
        'hidden-pools': [hiddenPoolEntry('gemini', 'C/C', work)],
    };
    store.hydrate(data(settings));
    assert.deepEqual(store.poolCards('gemini').map(card => card.id), ids);
    assert.deepEqual(store.enabledCardIds(), [ids[1]]);
    const expanded = expandPoolStatuses(statuses, new Set(['gemini']), options);
    const suffixes = new Map([work, home].map(id => [`gemini\n${id}`, id]));
    assert.deepEqual(withPoolLayoutIds(expanded, assignLayoutIds(expanded), options, suffixes), ids);
    assert.deepEqual(store.restorableHiddenPools().map(entry => entry.workspace), [work]);
    assert.deepEqual(store.restorableHiddenPools(data({...settings, 'hidden-accounts': [`gemini:${work}`]})), []);
});
