import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

class FakeNode {
    constructor(tag = 'div', text = '') {
        this.tagName = String(tag).toUpperCase();
        this.children = [];
        this.dataset = {};
        this.attributes = {};
        this.listeners = {};
        this.className = '';
        this.textContent = text;
        this.innerHTML = '';
        this.disabled = false;
        this.classList = {
            _set: new Set(),
            add: (...names) => names.forEach(name => this.classList._set.add(name)),
            remove: (...names) => names.forEach(name => this.classList._set.delete(name)),
            toggle: (name, force) => {
                const on = force === undefined ? !this.classList._set.has(name) : Boolean(force);
                if (on) this.classList._set.add(name);
                else this.classList._set.delete(name);
                return on;
            },
            contains: name => this.classList._set.has(name),
        };
    }

    append(...nodes) {
        for (const node of nodes) {
            if (node === null || node === undefined)
                continue;
            this.children.push(node);
        }
    }

    prepend(...nodes) {
        this.children.unshift(...nodes);
    }

    replaceChildren(...nodes) {
        this.children = [...nodes];
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    addEventListener(type, callback) {
        (this.listeners[type] ??= []).push(callback);
    }

    dispatch(type, event = {}) {
        for (const callback of this.listeners[type] ?? [])
            callback(event);
    }

    click() {
        this.dispatch('click', {});
    }

    querySelectorAll() {
        return [];
    }

    matches() {
        return false;
    }
}

function textOf(node) {
    if (node === null || node === undefined)
        return '';
    if (typeof node === 'string')
        return node;
    const own = typeof node.textContent === 'string' ? node.textContent : '';
    return [own, ...(node.children ?? []).map(textOf)].filter(Boolean).join(' ');
}

function walk(node, visit) {
    if (!node || typeof node !== 'object')
        return;
    visit(node);
    for (const child of node.children ?? [])
        walk(child, visit);
}

globalThis.Node = FakeNode;
globalThis.window = {
    location: {search: '?token=t'},
    setTimeout: () => 0,
    clearTimeout: () => {},
    open: () => null,
};
globalThis.document = {
    getElementById: () => null,
    createElement: tag => new FakeNode(tag),
    createTextNode: text => new FakeNode('#text', text),
};

const store = await import('../gnome-shell-extension/web-settings/store.js');
const providers = await import('../gnome-shell-extension/web-settings/providers.js');

function hydrateSignIn(extra = {}) {
    store.hydrate({
        providers: [
            {id: 'claude', title: 'Claude', cli: true},
            {id: 'codex', title: 'Codex', cli: true},
        ],
        secrets: {},
        cliSignIns: {
            claude: {
                provider: 'claude',
                accountId: 'acct-1',
                accountTitle: 'Work',
                home: '/tmp/claude-homes/acct-1',
                command: 'CLAUDE_CONFIG_DIR=/tmp/claude-homes/acct-1 claude auth login',
                url: 'https://claude.ai/oauth/authorize?state=abc',
                code: 'ABCD-1234',
                state: 'waiting',
                error: '',
                message: '',
                returncode: null,
            },
        },
        claudeAccounts: [{index: 1, title: 'Work', workspaceId: 'acct-1'}],
        codexAccounts: [],
        goAccounts: [],
        zenWorkspaces: [],
        geminiAccounts: [],
        settings: {
            providers: ['claude', 'codex'], 'override-providers': true,
            'use-cli-config': false, 'provider-order': ['claude', 'codex'],
            'layout-columns': 3, 'popup-layout': '', 'hidden-metrics': [],
            'metric-options': [], 'hidden-accounts': [],
        },
        ...extra,
    });
}

test('the CLI sign-in panel shows the URL and device code', () => {
    hydrateSignIn();
    const panel = providers.cliSignInPanel('claude');
    const text = textOf(panel);
    assert.match(text, /https:\/\/claude\.ai\/oauth\/authorize\?state=abc/);
    assert.match(text, /ABCD-1234/);
    const labels = [];
    walk(panel, node => {
        if (node.tagName === 'BUTTON')
            labels.push(textOf(node));
    });
    assert.ok(labels.includes('Open URL'));
    assert.ok(labels.includes('Copy URL'));
    assert.ok(labels.includes('Copy code'));
    assert.ok(labels.includes('Restart CLI sign-in'));
});

test('retrying a sign-in reuses the existing account id', async () => {
    hydrateSignIn();
    const calls = [];
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = body ? JSON.parse(body) : null;
        calls.push({path, payload});
        return {
            ok: true,
            json: async () => ({
                signIn: {...store.state.data.cliSignIns.claude, state: 'waiting'},
                signIns: {claude: {...store.state.data.cliSignIns.claude, state: 'waiting'}},
            }),
        };
    };
    const panel = providers.cliSignInPanel('claude');
    let restart = null;
    walk(panel, node => {
        if (node.tagName === 'BUTTON' && textOf(node) === 'Restart CLI sign-in')
            restart = node;
    });
    assert.ok(restart);
    restart.click();
    await new Promise(resolve => setTimeout(resolve, 0));
    await new Promise(resolve => setTimeout(resolve, 0));
    const call = calls.find(entry => entry.path === '/api/cli-signin');
    assert.ok(call);
    assert.equal(call.payload.provider, 'claude');
    assert.equal(call.payload.accountId, 'acct-1');
    assert.equal(store.state.data.claudeAccounts.length, 1);
});

test('a polled CLI sign-in event updates state and the page rerenders', async () => {
    hydrateSignIn({
        cliSignIns: {
            claude: {
                provider: 'claude', accountId: 'acct-1', state: 'running',
                url: '', code: '', command: 'claude auth login',
            },
        },
    });
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = JSON.parse(body);
        assert.equal(path, '/api/cli-signin');
        assert.equal(payload.action, 'status');
        const updated = {
            provider: 'claude', accountId: 'acct-1', state: 'waiting',
            url: 'https://claude.ai/oauth/authorize?state=late',
            code: '', command: 'claude auth login',
        };
        return {ok: true, json: async () => ({signIn: updated, signIns: {claude: updated}})};
    };
    let events = 0;
    const unsubscribe = store.subscribe('cli-signin', () => {
        events += 1;
    });
    const updated = await store.refreshCliSignIn('claude');
    unsubscribe();
    assert.equal(updates(updated), updates(store.state.data.cliSignIns.claude));
    assert.equal(store.state.data.cliSignIns.claude.url, 'https://claude.ai/oauth/authorize?state=late');
    assert.equal(events, 1);
    const settings = readFileSync(
        new URL('../gnome-shell-extension/web-settings/settings.js', import.meta.url),
        'utf-8');
    assert.match(settings, /subscribe\('cli-signin'/);
});

function updates(value) {
    return JSON.stringify(value);
}
