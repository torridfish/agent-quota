import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

// store.js reads window/document at call time and api.js reads the token at
// import time, so stub the browser globals before importing them.
globalThis.window = {
    location: {search: '?token=t'},
    setTimeout: () => 0,
    clearTimeout: () => {},
};
globalThis.document = {getElementById: () => null};

const store = await import('../gnome-shell-extension/web-settings/store.js');
const layoutModel = await import('../gnome-shell-extension/layout-model.js');
const {filterHiddenAccounts} = await import('../gnome-shell-extension/workspace-selection.js');
const {hydrate} = store;

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

const EXTENSION_SOURCE = readFileSync(
    new URL('../gnome-shell-extension/extension.js', import.meta.url), 'utf-8');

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

// A saved Claude account list, ids as the server reports them (session-key
// fingerprints; the literal strings here only need to be distinct).
function claudeData(extra = {}, accounts = [
    {index: 1, title: 'Work', workspaceId: 'fp-work'},
    {index: 2, title: 'Home', workspaceId: 'fp-home'},
]) {
    const data = baseData({
        providers: ['claude', 'codex'],
        'provider-order': ['claude', 'codex', 'zai'],
        'metric-options': ['claude:5h', 'claude:7d', 'codex:5h'],
        'hidden-accounts': [],
        ...extra,
    });
    data.providers = [
        {id: 'claude', title: 'Claude'},
        {id: 'codex', title: 'Codex'},
        {id: 'zai', title: 'Z.ai'},
    ];
    data.claudeAccounts = accounts;
    data.claudeAccountsError = null;
    return data;
}

function fakeClaudeAccountsSave(accounts, log = []) {
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = body ? JSON.parse(body) : null;
        log.push({path, payload});
        if (path === '/api/claude-accounts')
            return {ok: true, json: async () => ({accounts})};
        return {ok: true, json: async () => ({key: payload?.key, value: payload?.value, ok: true})};
    };
    return log;
}

test('each saved Claude account gets its own layout card keyed by its workspace id', () => {
    hydrate(claudeData());
    const cards = store.layoutCards().filter(card => card.providerId === 'claude');
    assert.deepEqual(cards.map(card => card.id), ['claude:fp-work', 'claude:fp-home']);
    assert.deepEqual(cards.map(card => card.title), ['Claude · Work', 'Claude · Home']);
    assert.deepEqual(store.enabledCardIds(), ['claude:fp-work', 'claude:fp-home', 'codex']);
    // The popup builds the same ids from the workspace ids of its statuses.
    assert.deepEqual(
        layoutModel.accountLayoutIds('claude', ['fp-work', 'fp-home']),
        cards.map(card => card.id));
});

test('renaming a Claude account keeps its card id and hidden state', () => {
    const before = layoutModel.accountLayoutIds('claude', ['fp-work', 'fp-home']);
    const hidden = ['claude:fp-home'];
    const statuses = titles => titles.map((title, index) => ({
        key: 'claude',
        workspace_id: before[index].split(':')[1],
        plan: title,
        state: 'ok',
    }));
    // The saved ids follow the session key, so a rename shows the same card.
    assert.deepEqual(
        layoutModel.accountLayoutIds('claude', ['fp-work', 'fp-home']), before);
    hydrate(claudeData({'hidden-accounts': hidden}, [
        {index: 1, title: 'Office', workspaceId: 'fp-work'},
        {index: 2, title: 'Home', workspaceId: 'fp-home'},
    ]));
    assert.deepEqual(
        store.layoutCards().filter(card => card.providerId === 'claude')
            .map(card => card.id),
        ['claude:fp-work', 'claude:fp-home']);
    // The hidden account stays hidden after the rename, and the other card
    // still shows.
    assert.deepEqual(
        filterHiddenAccounts(statuses(['Office', 'Home']), hidden)
            .map(status => status.plan),
        ['Office']);
});

test('a single Claude account without saved keys keeps the bare provider card', () => {
    const data = claudeData({}, []);
    hydrate(data);
    assert.deepEqual(
        store.layoutCards().filter(card => card.providerId === 'claude').map(card => card.id),
        ['claude']);
    assert.deepEqual(store.cardWorkspaceIds().claude, []);
});

test('an unreadable claude.conf keeps account layout entries instead of pruning them', () => {
    const data = claudeData({}, []);
    data.claudeAccountsError = 'claude.conf could not be read';
    hydrate(data);
    assert.equal(store.cardWorkspaceIds().claude, null);
});

test('saveClaudeAccounts posts to the Claude endpoint and forgets removed accounts', async () => {
    const log = fakeClaudeAccountsSave([
        {index: 1, title: 'Home', workspaceId: 'fp-home'},
    ]);
    hydrate(claudeData({'hidden-accounts': ['claude:fp-home', 'zen:x']}));
    await store.saveClaudeAccounts([{index: 2, title: 'Home'}], []);
    await sleep(0);
    assert.ok(log.some(entry => entry.path === '/api/claude-accounts'));
    assert.equal(log.find(entry => entry.path === '/api/claude-accounts').payload.accounts.length, 1);
    // The hidden entry of the removed account is dropped; other providers stay.
    assert.deepEqual(store.state.settings['hidden-accounts'], ['zen:x']);
    assert.deepEqual(
        store.layoutCards().filter(card => card.providerId === 'claude').map(card => card.id),
        ['claude:fp-home']);
});

test('saveClaudeAccounts sends the rendered snapshot with each workspace id', async () => {
    const log = fakeClaudeAccountsSave([
        {index: 1, title: 'Office', workspaceId: 'fp-work'},
    ]);
    hydrate(claudeData());
    const expected = (store.state.data.claudeAccounts ?? []).map(
        ({index, title, workspaceId}) => ({index, title, workspaceId}));
    await store.saveClaudeAccounts([{index: 1, title: 'Office'}], expected);
    const call = log.find(entry => entry.path === '/api/claude-accounts');
    assert.deepEqual(call.payload.expected, [
        {index: 1, title: 'Work', workspaceId: 'fp-work'},
        {index: 2, title: 'Home', workspaceId: 'fp-home'},
    ]);
});

test('the Claude account editor sends the workspace id with its snapshot', () => {
    const source = readFileSync(
        new URL('../gnome-shell-extension/web-settings/providers.js', import.meta.url),
        'utf-8');
    const body = source.slice(
        source.indexOf('function claudeAccountsEditor()'),
        source.indexOf('function geminiLabelsEditor()'));
    assert.match(body, /workspaceId: account\.workspaceId/);
    assert.match(body, /saveClaudeAccounts\(/);
});

test('the first Claude account inherits the legacy bare claude layout entry', () => {
    const raw = JSON.stringify({columns: 3, providers: [{id: 'claude', order: ['5h', '7d']}]});
    const ids = ['fp-work', 'fp-home'];
    const migrated = JSON.parse(
        layoutModel.migrateBareAccountLayoutJson(raw, 'claude', ids));
    assert.equal(migrated.providers[0].id, layoutModel.accountLayoutIds('claude', ids)[0]);
    assert.deepEqual(migrated.providers[0].order, ['5h', '7d']);
    // Applying it twice is a no-op, and no account keeps the bare entry.
    assert.equal(
        layoutModel.migrateBareAccountLayoutJson(JSON.stringify(migrated), 'claude', ids),
        JSON.stringify(migrated));
});

test('the shared stored-layout migration moves the bare claude entry with Go', () => {
    const stored = {
        layout: JSON.stringify({
            columns: 3,
            providers: [{id: 'claude', order: ['5h']}, {id: 'go', order: ['7d']}],
        }),
        poolOptions: [],
        hiddenPools: [],
        hiddenAccounts: ['claude:Old title', 'zen:x'],
        topbarMetrics: [],
        metricOptions: [],
        hiddenMetrics: [],
        codexWorkspaceIds: [],
        statuses: [
            {key: 'claude', workspace_id: 'fp-work', plan: 'Work', state: 'ok', metrics: []},
            {key: 'go', workspace_id: 'g1', plan: 'Personal', state: 'ok', metrics: []},
            {key: 'go', workspace_id: 'g2', plan: 'Home lab', state: 'ok', metrics: []},
        ],
    };
    const migrated = layoutModel.migrateStoredLayout(stored);
    const providers = JSON.parse(migrated.layout).providers;
    assert.deepEqual(
        providers.map(entry => entry.id),
        [layoutModel.accountLayoutIds('claude', ['fp-work'])[0],
            layoutModel.accountLayoutIds('go', ['g1', 'g2'])[0]]);
    assert.deepEqual(providers.map(entry => entry.order), [['5h'], ['7d']]);
    // The Claude id was never title-based, so its hidden entry is untouched.
    assert.deepEqual(migrated.hiddenAccounts, ['claude:Old title', 'zen:x']);
    // A second pass is a no-op.
    const again = layoutModel.migrateStoredLayout({...stored, layout: migrated.layout});
    assert.equal(again.layout, migrated.layout);
});

test('the popup migrates the bare claude entry and keys Claude cards like Go', () => {
    const render = EXTENSION_SOURCE.slice(
        EXTENSION_SOURCE.indexOf('    _renderPayload(payload) {'));
    const method = EXTENSION_SOURCE.slice(
        EXTENSION_SOURCE.indexOf('    _migrateWorkspaceLayoutIds(statuses = []) {'));
    // The shared snapshot-and-persist flow runs every migration, Claude's
    // included (see migrateStoredLayout in layout-model.js).
    assert.match(method, /persistMigratedSettings\(\s*this\._settings, stored, migrateStoredLayout\(stored\)\)/);
    const model = readFileSync(
        new URL('../gnome-shell-extension/layout-model.js', import.meta.url), 'utf-8');
    assert.match(model, /status\?\.key === 'claude' && status\.workspace_id/);
    assert.match(model, /migrateBareAccountLayoutJson\([\s\S]*?'claude', claudeAccountIds\)/);
    const ids = render.indexOf(
        "this._accountLayoutIds = accountLayoutIdMap(statuses, ['go', 'claude', 'codex', 'gemini', 'zen'])");
    assert.ok(ids >= 0, 'Claude account ids are fixed over every account');
});
