import assert from 'node:assert/strict';
import test from 'node:test';

// Render the provider card with the real UI helpers and store. Record the
// requests at the fetch boundary so edits also exercise api.js.
class Element {
    children = [];
    dataset = {};
    classList = {add() {}};
    value = '';
    textContent = '';
    constructor(tag) { this.tag = tag; }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children.filter(Boolean); }
    setAttribute(key, value) { this[key] = value; }
    addEventListener(event, handler) { this[event] = handler; }
    all() { return [this, ...this.children.flatMap(child => child.all())]; }
    querySelector(tag) { return this.all().find(node => node.tag === tag); }
    get text() { return this.all().map(node => node.textContent).join(' '); }
}

const content = new Element('main');
globalThis.Node = Element;
globalThis.window = {location: {search: '?token=test'}};
globalThis.document = {
    createElement: tag => new Element(tag),
    createTextNode: textContent => Object.assign(new Element('#text'), {textContent}),
    getElementById: id => id === 'content' ? content : null,
    querySelectorAll: () => content.all().filter(node => node.dataset.accountControl),
};
const {hydrate} = await import('../gnome-shell-extension/web-settings/store.js');
const {renderProviders} = await import('../gnome-shell-extension/web-settings/providers.js');
const first = {workspaceId: 'wrk_abc', title: ''};
const second = {workspaceId: 'wrk_def', title: ' Work '};
const indexed = entries => entries.map((entry, i) => ({index: i + 1, ...entry}));
const buttons = label => content.all().filter(node => node.tag === 'button' && node.text.trim() === label);
const inputs = type => content.all().filter(node => node.tag === 'input' && node.type === type);

function open(entries = [], error = null) {
    hydrate({
        providers: [{id: 'zen', title: 'OpenCode Zen', browser: true}],
        settings: {providers: ['zen'], 'override-providers': true, 'hidden-accounts': []},
        zenWorkspaces: indexed(entries), zenWorkspacesError: error,
    });
    renderProviders(content);
    const expand = content.all().find(node => node.className === 'provider-expand');
    if (expand['aria-expanded'] === 'false')
        expand.click();
    const writes = [];
    globalThis.fetch = async (path, {method, body}) => {
        const payload = JSON.parse(body);
        writes.push({path, method, payload});
        const response = payload.workspaces ? {workspaces: indexed(payload.workspaces)} : payload;
        return {ok: true, json: async () => ({ok: true, ...response})};
    };
    return writes;
}

function post(workspaces, prior) {
    return {path: '/api/zen-workspaces', method: 'POST', payload: {workspaces, expected: indexed(prior)}};
}

test('Zen shows discovery and fallback instructions and adds plain IDs with optional titles', async () => {
    const writes = open();
    assert.match(content.text, /https:\/\/opencode.ai\/console\/api\/orgs/);
    assert.match(content.text, /WORKSPACE_ID/);
    assert.equal(inputs('password').length, 0);
    const [id] = inputs('text');
    assert.match(id.placeholder, /wrk_/);
    id.value = first.workspaceId;
    await buttons('Add workspace')[0].click();
    assert.deepEqual(writes, [post([first], [])]);
    assert.ok(content.text.includes(first.workspaceId));
    assert.equal(inputs('text')[0].value, '');
    const [, nextId, nextTitle] = inputs('text');
    nextId.value = second.workspaceId;
    nextTitle.value = second.title;
    await buttons('Add workspace')[0].click();
    assert.deepEqual(writes[1], post([first, {...second, title: 'Work'}], [first]));
});

test('Zen trims outer whitespace from a workspace title before saving', async () => {
    const writes = open([first, second]);
    inputs('text')[1].value = '  Office (EU)  ';
    await buttons('Rename')[1].click();
    assert.deepEqual(writes, [
        post([first, {...second, title: 'Office (EU)'}], [first, second]),
    ]);
});

test('Zen can clear a title, remove a workspace and clear the list with fresh expected indexes', async () => {
    const writes = open([first, second]);
    const renamed = {...second, title: ''};
    inputs('text')[1].value = '';
    await buttons('Rename')[1].click();
    await buttons('Remove')[0].click();
    await buttons('Clear workspaces')[0].click();
    assert.deepEqual(writes, [
        post([first, renamed], [first, second]),
        post([renamed], [first, renamed]),
        post([], [renamed]),
    ]);
    assert.match(content.text, /WORKSPACE_ID/);
});

test('Zen hides workspace cards through hidden-accounts and keeps one visible', async () => {
    const writes = open([first, second]);
    const toggle = inputs('checkbox')[1];
    assert.match(toggle.title, /wrk_abc/);
    toggle.checked = false;
    await toggle.change();
    assert.equal(inputs('checkbox')[1].checked, false);
    const last = inputs('checkbox')[2];
    last.checked = false;
    await last.change();
    assert.equal(inputs('checkbox')[2].checked, true);
    assert.deepEqual(writes.map(write => write.payload), [{key: 'hidden-accounts', value: ['zen:wrk_abc']}]);
});

test('Zen accepts workspace ID punctuation and rejects unrelated input before posting', async () => {
    const writes = open();
    const [id] = inputs('text');
    id.value = 'unrelated input';
    await buttons('Add workspace')[0].click();
    assert.deepEqual(writes, []);
    const entry = {workspaceId: 'wrk_a-b_C', title: ''};
    id.value = entry.workspaceId;
    await buttons('Add workspace')[0].click();
    assert.deepEqual(writes, [post([entry], [])]);
});

test('Zen prevents writes when zen.conf cannot be read', async () => {
    const writes = open([first], 'File unavailable');
    assert.match(content.text, /zen.conf could not be read/);
    assert.equal(buttons('Add workspace')[0].disabled, true);
    assert.equal(buttons('Clear workspaces').length, 0);
    assert.equal(buttons('Remove').length, 0);
    assert.deepEqual(writes, []);
});
