import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

class FakeNode {
    constructor(tag = 'div', text = '') {
        this.tagName = String(tag).toUpperCase();
        this.children = [];
        this.attributes = {};
        this.dataset = new Proxy({}, {
            set: (target, name, value) => {
                target[name] = value;
                const attribute = String(name).replace(/[A-Z]/g, letter => `-${letter.toLowerCase()}`);
                this.attributes[`data-${attribute}`] = String(value);
                return true;
            },
        });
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

    replaceWith(node) {
        this.replacedWith = node;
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
let activeSignInPanels = [];
function firstMatching(node, attribute, value) {
    let found = null;
    walk(node, candidate => {
        if (found === null && candidate.attributes?.[attribute] === value)
            found = candidate;
    });
    return found;
}
globalThis.document = {
    activeElement: null,
    getElementById: () => null,
    querySelector: selector => {
        const scoped = selector.match(/^\[data-cli-sign-in-provider="([^"]+)"\] \[data-cli-signin-countdown\]$/);
        if (scoped) {
            const panel = activeSignInPanels.find(candidate =>
                candidate.attributes['data-cli-sign-in-provider'] === scoped[1]);
            return panel ? firstMatching(panel, 'data-cli-signin-countdown', '1') : null;
        }
        if (selector === '[data-cli-sign-in-provider="claude"]')
            return activeSignInPanels.find(candidate =>
                candidate.attributes['data-cli-sign-in-provider'] === 'claude') ?? null;
        if (selector === '[data-cli-signin-countdown]') {
            for (const panel of activeSignInPanels) {
                const found = firstMatching(panel, 'data-cli-signin-countdown', '1');
                if (found)
                    return found;
            }
        }
        return null;
    },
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
    let cancel = null;
    walk(panel, node => {
        if (node.tagName === 'BUTTON' && textOf(node) === 'Cancel sign-in')
            cancel = node;
    });
    assert.ok(cancel);
    assert.equal(cancel.attributes['aria-labelledby'], 'cli-signin-title-claude');
    assert.equal(cancel.attributes['aria-describedby'], 'cli-signin-status-claude');
    assert.ok(!labels.includes('Start CLI sign-in'));
    assert.ok(!labels.includes('Restart CLI sign-in'));
    assert.ok(labels.includes('Cancel sign-in'));
});

test('starting a sign-in applies the account list from the response', async () => {
    hydrateSignIn({
        claudeAccounts: [],
        cliSignIns: {},
    });
    const calls = [];
    const updated = {
        provider: 'claude', accountId: 'acct-new', accountTitle: 'New',
        state: 'waiting', url: '', code: '', command: 'claude auth login',
    };
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = body ? JSON.parse(body) : null;
        calls.push({path, payload});
        return {
            ok: true,
            json: async () => ({
                signIn: updated,
                signIns: {claude: updated},
                accounts: [{index: 1, title: 'New', workspaceId: 'acct-new'}],
            }),
        };
    };
    await store.startCliSignIn('claude', {accountId: 'acct-new'});
    assert.equal(calls[0].path, '/api/cli-signin');
    assert.equal(calls[0].payload.provider, 'claude');
    assert.equal(calls[0].payload.accountId, 'acct-new');
    assert.deepEqual(store.state.data.claudeAccounts,
        [{index: 1, title: 'New', workspaceId: 'acct-new'}]);
    const panel = providers.cliSignInPanel('claude');
    const labels = [];
    walk(panel, node => {
        if (node.tagName === 'BUTTON')
            labels.push(textOf(node));
    });
    assert.ok(!labels.includes('Start CLI sign-in'));
    assert.ok(!labels.includes('Restart CLI sign-in'));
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
    assert.match(settings, /activeTab !== 'providers'/);
    const providersSource = readFileSync(
        new URL('../gnome-shell-extension/web-settings/providers.js', import.meta.url),
        'utf-8');
    assert.doesNotMatch(providersSource, /subscribe\('cli-signin'/);
});

test('manual-flow CLI sign-in shows a code field and submits it', async () => {
    const waiting = {
        provider: 'claude', accountId: 'acct-manual', accountTitle: 'Work',
        state: 'waiting', needsCode: true, codeSubmitted: false,
        url: 'https://claude.ai/oauth/authorize?z-' + 'A'.repeat(43),
        code: '', error: '', message: '', returncode: null,
        command: 'CLAUDE_CONFIG_DIR=/tmp/home claude auth login',
    };
    hydrateSignIn({cliSignIns: {claude: waiting}});
    const calls = [];
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = JSON.parse(body);
        calls.push({path, payload});
        const updated = {...waiting, needsCode: false, codeSubmitted: true};
        return {
            ok: true,
            json: async () => ({signIn: updated, signIns: {claude: updated}}),
        };
    };
    const panel = providers.cliSignInPanel('claude');
    assert.match(textOf(panel), /Sign-in code/);
    let inputNode = null;
    let submit = null;
    walk(panel, node => {
        if (node.tagName === 'INPUT')
            inputNode = node;
        if (node.tagName === 'BUTTON' && textOf(node) === 'Submit code')
            submit = node;
    });
    assert.ok(inputNode);
    assert.ok(submit);
    inputNode.value = 'ABCD-1234-CODE';
    submit.click();
    await new Promise(resolve => setTimeout(resolve, 0));
    await new Promise(resolve => setTimeout(resolve, 0));
    const call = calls.find(entry => entry.path === '/api/cli-signin');
    assert.ok(call);
    assert.equal(call.payload.provider, 'claude');
    assert.equal(call.payload.action, 'code');
    assert.equal(call.payload.code, 'ABCD-1234-CODE');
    assert.equal(store.state.data.cliSignIns.claude.codeSubmitted, true);
    assert.equal(store.state.data.cliSignIns.claude.needsCode, false);
});

test('countdown updates through the actual DOM attribute and preserves code input focus', async () => {
    const waiting = {
        provider: 'claude', accountId: 'acct-manual', accountTitle: 'Work',
        state: 'waiting', needsCode: true, codeSubmitted: false, expiresIn: 901,
        url: 'https://claude.ai/oauth/authorize?z-' + 'A'.repeat(43),
        code: '', error: '', message: '', returncode: null,
        command: 'claude auth login',
    };
    hydrateSignIn({cliSignIns: {claude: waiting}});
    activeSignInPanels = [providers.cliSignInPanel('claude')];
    const selector = '[data-cli-sign-in-provider="claude"]';
    const activeSignInPanel = activeSignInPanels[0];
    assert.equal(document.querySelector(selector), activeSignInPanel);
    assert.equal(activeSignInPanel.attributes['data-cli-sign-in-provider'], 'claude');
    let inputNode = null;
    walk(activeSignInPanel, node => {
        if (node.tagName === 'INPUT')
            inputNode = node;
    });
    assert.ok(inputNode);
    inputNode.value = 'not submitted';
    document.activeElement = inputNode;
    let expiresIn = 901;
    let messageNumber = 0;
    globalThis.fetch = async () => {
        expiresIn -= 1;
        messageNumber += 1;
        const next = {...waiting, expiresIn, message: `CLI prompt ${messageNumber}`};
        return {ok: true, json: async () => ({signIn: next, signIns: {claude: next}})};
    };
    const off = store.subscribe('cli-signin-countdown', () => {
        providers.updateCliSignInCountdown('claude');
    });
    await store.refreshCliSignIn('claude');
    assert.match(document.querySelector('[data-cli-signin-countdown]').textContent, /15:00/);
    await store.refreshCliSignIn('claude');
    off();
    assert.match(document.querySelector('[data-cli-signin-countdown]').textContent, /14:59/);
    assert.equal(document.activeElement, inputNode);
    assert.equal(inputNode.value, 'not submitted');
    assert.equal(activeSignInPanel.replacedWith, undefined);
});

test('each provider countdown updates its own panel when both are expanded', () => {
    const claudeSignIn = {
        provider: 'claude', accountId: 'claude-id', accountTitle: 'Claude Work',
        state: 'waiting', expiresIn: 900, url: '', code: '',
    };
    const codexSignIn = {
        provider: 'codex', accountId: 'codex-id', accountTitle: 'Codex Work',
        state: 'running', expiresIn: 900, url: '', code: '',
    };
    hydrateSignIn({cliSignIns: {claude: claudeSignIn, codex: codexSignIn}});
    const claudePanel = providers.cliSignInPanel('claude');
    const codexPanel = providers.cliSignInPanel('codex');
    activeSignInPanels = [claudePanel, codexPanel];
    const claudeStatus = document.querySelector(
        '[data-cli-sign-in-provider="claude"] [data-cli-signin-countdown]');
    const codexStatus = document.querySelector(
        '[data-cli-sign-in-provider="codex"] [data-cli-signin-countdown]');
    assert.match(claudeStatus.textContent, /Claude Work · expires in 15:00/);
    assert.match(codexStatus.textContent, /Codex Work · expires in 15:00/);

    store.state.data.cliSignIns.codex.expiresIn = 870;
    providers.updateCliSignInCountdown('codex');
    assert.match(claudeStatus.textContent, /Claude Work · expires in 15:00/);
    assert.match(codexStatus.textContent, /Codex Work · expires in 14:30/);
});

test('a Codex poll redraws Claude when its session ended in the merged snapshot', async () => {
    const claudeBefore = {
        provider: 'claude', accountId: 'claude-id', accountTitle: 'Claude Work',
        state: 'running', url: '', code: '', message: '', error: '',
    };
    const codexCurrent = {
        provider: 'codex', accountId: 'codex-id', accountTitle: 'Codex Work',
        state: 'waiting', url: '', code: '', message: '', error: '',
    };
    const claudeAfter = {...claudeBefore, state: 'done', returncode: 0};
    hydrateSignIn({cliSignIns: {claude: claudeBefore, codex: codexCurrent}});
    globalThis.fetch = async () => ({
        ok: true,
        json: async () => ({
            signIn: codexCurrent,
            signIns: {claude: claudeAfter, codex: codexCurrent},
        }),
    });
    const events = [];
    const off = store.subscribe('cli-signin', detail => events.push(detail));
    await store.refreshCliSignIn('codex');
    off();
    assert.ok(events.some(event => event.provider === 'claude' && event.state.state === 'done'));
});

test('a Codex poll redraws Claude when its URL first appears in the merged snapshot', async () => {
    const claudeBefore = {
        provider: 'claude', accountId: 'claude-id', accountTitle: 'Claude Work',
        state: 'running', url: '', code: '', needsCode: false, message: '', error: '',
    };
    const codexCurrent = {
        provider: 'codex', accountId: 'codex-id', accountTitle: 'Codex Work',
        state: 'waiting', url: '', code: '', message: '', error: '',
    };
    const claudeAfter = {
        ...claudeBefore,
        state: 'waiting',
        url: 'https://claude.ai/oauth/authorize?state=cross-provider',
        needsCode: true,
    };
    hydrateSignIn({cliSignIns: {claude: claudeBefore, codex: codexCurrent}});
    globalThis.fetch = async () => ({
        ok: true,
        json: async () => ({
            signIn: codexCurrent,
            signIns: {claude: claudeAfter, codex: codexCurrent},
        }),
    });
    const events = [];
    const off = store.subscribe('cli-signin', detail => events.push(detail));
    await store.refreshCliSignIn('codex');
    off();
    assert.ok(events.some(event =>
        event.provider === 'claude'
        && event.state.url === 'https://claude.ai/oauth/authorize?state=cross-provider'));
});

test('changed sign-in events do not redraw the whole Providers page', () => {
    const settings = readFileSync(
        new URL('../gnome-shell-extension/web-settings/settings.js', import.meta.url),
        'utf-8');
    const subscriber = settings.match(/subscribe\('cli-signin',[\s\S]*?\n\}\);/)?.[0] ?? '';
    assert.match(subscriber, /updateCliSignInPanel\(providerId\)/);
    assert.doesNotMatch(subscriber, /render\(\)/);
});

test('leaving Providers stops polls and returning resumes active sign-in polling', async () => {
    hydrateSignIn({cliSignIns: {
        claude: {provider: 'claude', accountId: 'acct-1', state: 'running', expiresIn: 500},
    }});
    const callbacks = new Map();
    let nextTimer = 1;
    const oldSetTimeout = window.setTimeout;
    const oldClearTimeout = window.clearTimeout;
    window.setTimeout = callback => {
        const id = nextTimer++;
        callbacks.set(id, callback);
        return id;
    };
    window.clearTimeout = id => callbacks.delete(id);
    let requests = 0;
    let release;
    globalThis.fetch = async () => {
        requests += 1;
        await new Promise(resolve => { release = resolve; });
        const active = {...store.state.data.cliSignIns.claude};
        return {ok: true, json: async () => ({signIn: active, signIns: {claude: active}})};
    };
    try {
        providers.setCliPollingEnabled(true);
        assert.equal(callbacks.size, 1);
        const [timerId, tick] = callbacks.entries().next().value;
        callbacks.delete(timerId);
        const inFlight = tick();
        while (!release)
            await new Promise(resolve => setTimeout(resolve, 0));
        providers.setCliPollingEnabled(false);
        release();
        await inFlight;
        assert.equal(requests, 1);
        assert.equal(callbacks.size, 0);
        providers.setCliPollingEnabled(true);
        assert.equal(callbacks.size, 1);
        assert.equal(requests, 1);
    } finally {
        providers.setCliPollingEnabled(false);
        window.setTimeout = oldSetTimeout;
        window.clearTimeout = oldClearTimeout;
    }
});

test('a tab return during an in-flight poll does not start a second poll chain', async () => {
    hydrateSignIn({cliSignIns: {
        claude: {provider: 'claude', accountId: 'acct-1', state: 'running', expiresIn: 500},
    }});
    const callbacks = new Map();
    let nextTimer = 1;
    const oldSetTimeout = window.setTimeout;
    const oldClearTimeout = window.clearTimeout;
    window.setTimeout = callback => {
        const id = nextTimer++;
        callbacks.set(id, callback);
        return id;
    };
    window.clearTimeout = id => callbacks.delete(id);
    let requests = 0;
    let release;
    globalThis.fetch = async () => {
        requests += 1;
        await new Promise(resolve => { release = resolve; });
        const active = {...store.state.data.cliSignIns.claude};
        return {ok: true, json: async () => ({signIn: active, signIns: {claude: active}})};
    };
    try {
        providers.setCliPollingEnabled(true);
        const [firstId, firstTick] = callbacks.entries().next().value;
        callbacks.delete(firstId);
        const inFlight = firstTick();
        while (!release)
            await new Promise(resolve => setTimeout(resolve, 0));
        providers.setCliPollingEnabled(false);
        providers.setCliPollingEnabled(true);
        assert.equal(callbacks.size, 1);
        const activeTimer = [...callbacks.keys()][0];
        assert.notEqual(activeTimer, firstId);
        release();
        await inFlight;
        assert.equal(requests, 1);
        assert.deepEqual([...callbacks.keys()], [activeTimer]);
    } finally {
        providers.setCliPollingEnabled(false);
        window.setTimeout = oldSetTimeout;
        window.clearTimeout = oldClearTimeout;
    }
});

test('the CLI sign-in panel shows a countdown for the timeout', () => {
    hydrateSignIn();
    store.state.data.cliSignIns.claude.expiresIn = 900;
    const panel = providers.cliSignInPanel('claude');
    assert.match(textOf(panel), /expires in 15:00/);
});

test('an unchanged poll does not emit a full render event', async () => {
    const same = {
        provider: 'claude', accountId: 'acct-1', accountTitle: 'Work',
        state: 'waiting', url: 'https://claude.ai/oauth/authorize?state=abc',
        code: 'ABCD-1234', error: '', message: '', returncode: null,
    };
    hydrateSignIn({cliSignIns: {claude: same}});
    globalThis.fetch = async (path, {body = null} = {}) => {
        const payload = JSON.parse(body);
        assert.equal(path, '/api/cli-signin');
        assert.equal(payload.action, 'status');
        return {ok: true, json: async () => ({signIn: {...same}, signIns: {claude: {...same}}})};
    };
    let renders = 0;
    let countdowns = 0;
    const off = store.subscribe('cli-signin', () => {
        renders += 1;
    });
    const offCountdown = store.subscribe('cli-signin-countdown', () => {
        countdowns += 1;
    });
    await store.refreshCliSignIn('claude');
    off();
    offCountdown();
    assert.equal(renders, 0);
    assert.equal(countdowns, 1);
});

function updates(value) {
    return JSON.stringify(value);
}
