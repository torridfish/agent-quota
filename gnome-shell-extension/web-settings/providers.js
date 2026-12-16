import {
    cancelCliSignIn,
    enabledProviderIds,
    followsConfigFile,
    providerSelectionSettings,
    refreshCliSignIn,
    saveChange,
    saveClaudeAccounts,
    saveCodexAccounts,
    saveGeminiAccounts,
    saveGeminiLabels,
    saveGoAccounts,
    saveSecret,
    saveSetting,
    saveZenWorkspaces,
    showToast,
    startCliSignIn,
    state,
    submitCliSignInCode,
    toggleAccount,
    toggleWorkspace,
} from './store.js';
import {normalizeProviderOrder} from '../meter-layout.js';
import {effectiveWorkspaceIds, shownAccountIds} from '../workspace-selection.js';
import {
    button,
    h,
    icon,
    panel,
    row,
    segmentedControl,
    selectControl,
    statusPill,
    switchControl,
    uiIcon,
} from './ui.js';

// Which provider cards are expanded survives re-renders (e.g. after a save).
const openIds = new Set();
// A shared account editor write is in flight. Module scope so a
// re-render cannot reset it and let a second request carry a stale expected list.
let accountsBusy = false;
// The same guard for the Claude account editor, kept separate so a write in
// one provider's editor cannot block the other's.
let claudeAccountsBusy = false;
// Lock each token editor across renders during its own save.
const busyAccountEditors = new Set();

const REFRESH_PRESETS = [
    [30, '30 seconds'],
    [60, '1 minute'],
    [120, '2 minutes'],
    [300, '5 minutes'],
    [600, '10 minutes'],
    [900, '15 minutes'],
    [1800, '30 minutes'],
    [3600, '1 hour'],
];

function rerender() {
    renderProviders(document.getElementById('content'));
}

function signInBrowserText(browser) {
    const name = browser ? browser[0].toUpperCase() + browser.slice(1) : '';
    return name ? `Browser sign-in · ${name}` : 'Browser sign-in';
}

/** One short line saying how this provider authenticates, and whether it is ready. */
function connectionSummary(provider) {
    if (provider.id === 'go') {
        if (state.data.goAccountsError)
            return {text: 'go.conf could not be read', tone: 'warn'};
        const count = state.data.goAccounts?.length ?? 0;
        if (count)
            return {text: `${count} account${count === 1 ? '' : 's'} from go.conf`, tone: ''};
        return {text: 'Single key from opencode auth.json', tone: 'muted'};
    }
    if (provider.id === 'gemini') {
        if (state.data.geminiAccountsError)
            return {text: 'gemini.conf could not be read', tone: 'warn'};
        const count = state.data.geminiAccounts?.length ?? 0;
        if (count)
            return {text: `${count} account${count === 1 ? '' : 's'} from gemini.conf`, tone: ''};
    }
    if (provider.id === 'zen') {
        if (state.data.zenWorkspacesError)
            return {text: 'zen.conf could not be read', tone: 'warn'};
        const count = state.data.zenWorkspaces?.length ?? 0;
        if (count)
            return {text: `${count} workspace${count === 1 ? '' : 's'} from zen.conf`, tone: ''};
    }
    if (provider.id === 'claude') {
        if (state.data.claudeAccountsError)
            return {text: 'Claude CLI config directories could not be read', tone: 'warn'};
        const count = state.data.claudeAccounts?.length ?? 0;
        if (count)
            return {text: `${count} CLI config director${count === 1 ? 'y' : 'ies'}`, tone: ''};
        return {text: 'User CLI account (~/.claude, read-only)', tone: 'muted'};
    }
    if (provider.id === 'codex') {
        if (state.data.codexAccountsError)
            return {text: 'Codex CLI config directories could not be read', tone: 'warn'};
        const count = state.data.codexAccounts?.length ?? 0;
        if (count)
            return {text: `${count} CLI config director${count === 1 ? 'y' : 'ies'}`, tone: ''};
        return {text: 'User CLI account (~/.codex, read-only)', tone: 'muted'};
    }
    if (provider.secret) {
        const configured = Boolean(state.data.secrets[provider.id]);
        if (configured)
            return {text: 'Token saved', tone: ''};
        if (provider.browser)
            return {text: signInBrowserText(state.settings[`browser-${provider.id}`]), tone: 'muted'};
        return {text: 'Token needed', tone: 'warn'};
    }
    if (provider.browser)
        return {text: signInBrowserText(state.settings[`browser-${provider.id}`]), tone: 'muted'};
    if (provider.command)
        return {text: `Uses “${provider.command}”`, tone: 'muted'};
    return {text: '', tone: 'muted'};
}

function secretEditor(provider) {
    const secret = provider.secret;
    const configured = Boolean(state.data.secrets[provider.id]);
    const input = h('input', {
        type: 'password',
        placeholder: configured ? 'Paste new value to replace' : 'Paste key or token',
        autocomplete: 'new-password',
        spellcheck: false,
    });
    const save = button('Save', {
        className: 'button primary',
        onClick: async () => {
            if (!input.value) {
                showToast('Paste a value first.', true);
                return;
            }
            try {
                await saveSecret(provider.id, secret.key, input.value);
                showToast(`${provider.title}: ${secret.label} saved.`);
                rerender();
            } catch (_error) {
                // saveSecret already surfaced the error.
            }
        },
    });
    input.addEventListener('keydown', event => {
        if (event.key === 'Enter')
            save.click();
    });
    const clear = button('Remove', {
        className: 'button danger',
        disabled: !configured,
        onClick: async () => {
            try {
                await saveSecret(provider.id, secret.key, '');
                showToast(`${provider.title}: ${secret.label} removed.`);
                rerender();
            } catch (_error) {
                // saveSecret already surfaced the error.
            }
        },
    });

    return h('div', {class: 'row secret-row'},
        h('div', {class: 'row-copy'},
            h('div', {class: 'row-title'}, secret.label, ' ',
                statusPill(configured ? 'Saved' : 'Not set', configured ? '' : 'muted')),
            h('div', {class: 'row-desc',
                text: `Kept in ~/.config/agent-quota/${provider.id}.conf, readable only by you. A saved value is never shown again.`})),
        h('div', {class: 'secret-controls'}, input, save, clear));
}

function workspaceEditor() {
    const options = state.data.workspaces ?? [];
    if (!options.length) {
        return row('Workspaces',
            'Open the Agent Quota popup once so your Codex workspaces can be listed here.',
            statusPill('None found yet', 'muted'));
    }
    const allIds = options.map(option => option.id);
    const configured = state.settings['codex-workspaces'] ?? [];
    // The displayed selection is the shared rule (stale-only ids show every
    // workspace, like the popup); the toggle below starts from the same
    // baseline inside toggleWorkspace.
    const selected = new Set(effectiveWorkspaceIds(allIds, configured));
    const rows = options.map(option => {
        const toggle = switchControl(selected.has(option.id), async active => {
            // Resolved at click time (not from `configured`, which is the
            // render-time selection) so quick successive toggles compose.
            const saving = toggleWorkspace(option.id, active);
            if (saving === null) {
                showToast('Keep at least one workspace visible.', true);
                rerender();
                return;
            }
            await saving.catch(() => {});
            rerender();
        });
        return h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: option.label}),
                h('div', {class: 'row-desc', text: option.id})),
            h('div', {class: 'row-control'}, toggle));
    });
    const shownCount = options.filter(option => selected.has(option.id)).length;
    const label = shownCount < options.length
        ? `Showing ${shownCount} of ${options.length} workspaces.`
        : `Showing all ${options.length} workspaces.`;
    return h('div', {class: 'workspace-group'},
        row('Workspaces', label,
            configured.length
                ? button('Show all', {
                    className: 'button ghost',
                    onClick: async () => {
                        await saveSetting('codex-workspaces', []).catch(() => {});
                        rerender();
                    },
                })
                : null),
        rows);
}

function browserEditor(provider) {
    if (!provider.browser)
        return null;
    const key = `browser-${provider.id}`;
    const browsers = state.data.browsers ?? [''];
    const options = [
        {value: '', label: 'Try each browser'},
        ...browsers.filter(browser => browser).map(browser => ({
            value: browser,
            label: browser[0].toUpperCase() + browser.slice(1),
        })),
    ];
    return row('Read sign-in from',
        `The browser where you are logged in to ${provider.title}. Agent Quota reads its cookies locally.`,
        selectControl(options, state.settings[key] ?? '', async value => {
            await saveSetting(key, value).catch(() => {});
            rerender();
        }));
}

const ACCOUNT_EDITOR = {
    zen: {
        field: 'zenWorkspaces',
        save: saveZenWorkspaces,
        title: 'OpenCode Zen workspaces',
        file: 'zen.conf',
        savedLine: count => `${count} workspace${count === 1 ? '' : 's'} saved in zen.conf. Clear the list to use WORKSPACE_ID or the default browser workspace.`,
        emptyLine: 'Zen uses WORKSPACE_ID from zen.conf or the default browser workspace.',
        emptyAction: 'Clear workspaces',
        cleared: 'Saved Zen workspaces removed.',
        rowDesc: 'Leave the title blank to show the workspace ID.',
        keyPlaceholder: 'wrk_...',
        added: 'Zen workspace added.',
        addDesc: 'While signed in, open https://opencode.ai/console/api/orgs and copy the workspace ID (wrk_...).',
        keyLabel: 'Workspace ID',
    },
    go: {
        field: 'goAccounts',
        save: saveGoAccounts,
        title: 'OpenCode Go accounts',
        file: 'go.conf',
        savedLine: count => `${count} key${count === 1 ? '' : 's'} saved in ~/.config/agent-quota/go.conf.`,
        emptyLine: 'No extra keys saved: the single key in opencode auth.json is used.',
        emptyAction: 'Use auth.json only',
        cleared: 'Saved OpenCode Go accounts removed.',
        rowDesc: 'API key saved. The title is shown on its popup card.',
        keyPlaceholder: 'Paste API key',
        added: 'OpenCode Go account added.',
        addDesc: 'Each key becomes its own card, titled by you.',
        keyLabel: 'API key',
    },
    codex: {
        field: 'codexAccounts',
        save: saveCodexAccounts,
        title: 'Codex accounts',
        file: 'codex-homes',
        savedLine: count => `${count} CLI config director${count === 1 ? 'y' : 'ies'} in ~/.config/agent-quota/codex-homes.`,
        emptyLine: 'No extra CLI config directories: the account in ~/.codex is read-only.',
        emptyAction: 'Remove all Codex accounts',
        cleared: 'Saved Codex accounts removed.',
        rowDesc: 'Codex CLI config directory (CODEX_HOME). The title is shown on its popup card.',
        keyPlaceholder: '',
        added: 'Codex account directory added. Complete the CLI sign-in.',
        addDesc: 'Add a directory, then sign in with CODEX_HOME=<dir> codex login in its own config directory.',
        keyLabel: 'Account title',
    },
};

const cliPollTimers = new Map();
let cliPollingEnabled = true;

export function setCliPollingEnabled(enabled) {
    cliPollingEnabled = Boolean(enabled);
    if (!cliPollingEnabled) {
        for (const timer of cliPollTimers.values())
            window.clearTimeout(timer);
        cliPollTimers.clear();
        return;
    }
    for (const [providerId, signIn] of Object.entries(state.data?.cliSignIns ?? {})) {
        if (['starting', 'running', 'waiting'].includes(signIn?.state))
            scheduleCliPoll(providerId);
    }
}

function formatCliCountdown(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds) || 0));
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    return `${minutes}:${String(rest).padStart(2, '0')}`;
}

function scheduleCliPoll(providerId) {
    if (!cliPollingEnabled || cliPollTimers.has(providerId))
        return;
    const tick = async () => {
        cliPollTimers.delete(providerId);
        const active = state.data?.cliSignIns?.[providerId];
        if (!cliPollingEnabled || !active || !['starting', 'running', 'waiting'].includes(active.state))
            return;
        try {
            await refreshCliSignIn(providerId);
        } catch (_error) {
            // A failed poll leaves the last known state; the user can retry.
        }
        const next = state.data?.cliSignIns?.[providerId];
        if (cliPollingEnabled && next && ['starting', 'running', 'waiting'].includes(next.state)) {
            if (next.expiresIn !== undefined && next.expiresIn !== null
                && Number.isFinite(Number(next.expiresIn)) && Number(next.expiresIn) <= 0) {
                try {
                    await cancelCliSignIn(providerId);
                } catch (_error) {
                    // cancelCliSignIn already surfaced the error.
                }
                return;
            }
            cliPollTimers.set(providerId, window.setTimeout(tick, 1500));
        }
    };
    cliPollTimers.set(providerId, window.setTimeout(tick, 800));
}

function cliSignInStatus(providerId) {
    const title = providerId === 'claude' ? 'Claude' : 'Codex';
    const signIn = state.data?.cliSignIns?.[providerId] ?? null;
    const active = signIn && ['starting', 'running', 'waiting'].includes(signIn.state);
    const countdown = active && Number.isFinite(Number(signIn.expiresIn)) && Number(signIn.expiresIn) > 0
        ? ` · expires in ${formatCliCountdown(signIn.expiresIn)}`
        : '';
    return signIn
        ? `CLI sign-in ${signIn.state}${signIn.accountTitle ? ` for ${signIn.accountTitle}` : ''}${countdown}`
        : `Sign in with the official CLI in its own ${providerId === 'claude' ? 'CLAUDE_CONFIG_DIR' : 'CODEX_HOME'} directory. No browser cookie or pasted token is used.`;
}

export function updateCliSignInCountdown(providerId) {
    if (typeof document.querySelector !== 'function')
        return false;
    const status = document.querySelector('[data-cli-signin-countdown]');
    if (!status)
        return false;
    status.textContent = cliSignInStatus(providerId);
    return true;
}

export function updateCliSignInPanel(providerId) {
    if (typeof document.querySelector !== 'function')
        return false;
    const existing = document.querySelector(`[data-cli-sign-in-provider="${providerId}"]`);
    if (!existing)
        return false;
    const fresh = cliSignInPanel(providerId);
    if (typeof existing.replaceWith === 'function') {
        existing.replaceWith(fresh);
        return true;
    }
    if (existing.parentNode && typeof existing.parentNode.replaceChild === 'function') {
        existing.parentNode.replaceChild(fresh, existing);
        return true;
    }
    existing.children = fresh.children;
    existing.textContent = fresh.textContent;
    existing.className = fresh.className;
    return true;
}

export function cliSignInPanel(providerId) {
    const title = providerId === 'claude' ? 'Claude' : 'Codex';
    const signIn = state.data.cliSignIns?.[providerId] ?? null;
    const envVar = providerId === 'claude' ? 'CLAUDE_CONFIG_DIR' : 'CODEX_HOME';
    const fallbackCommand = `${envVar}=<dir> ${providerId === 'claude' ? 'claude auth login' : 'codex login'}`;
    const command = signIn?.command || fallbackCommand;
    const copyText = async (text, label) => {
        try {
            await navigator.clipboard.writeText(text);
            showToast(`${label} copied.`);
        } catch (_error) {
            showToast(`Could not copy ${label.toLowerCase()}.`, true);
        }
    };
    const cancel = signIn && ['starting', 'running', 'waiting'].includes(signIn.state)
        ? button('Cancel sign-in', {
            className: 'button danger',
            onClick: async () => {
                try {
                    await cancelCliSignIn(providerId);
                    rerender();
                } catch (_error) {
                    // cancelCliSignIn surfaced the error.
                }
            },
        })
        : null;
    const active = signIn && ['starting', 'running', 'waiting'].includes(signIn.state);
    const status = cliSignInStatus(providerId);
    const details = [];
    if (signIn?.url) {
        details.push(h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: 'Sign-in URL'}),
                h('div', {class: 'row-desc', text: signIn.url})),
            h('div', {class: 'secret-controls'},
                button('Open URL', {
                    className: 'button ghost',
                    onClick: () => window.open(signIn.url, '_blank', 'noopener,noreferrer'),
                }),
                button('Copy URL', {
                    className: 'button ghost',
                    onClick: () => copyText(signIn.url, 'URL'),
                }))));
    }
    if (signIn?.code) {
        details.push(h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: 'Device code'}),
                h('div', {class: 'row-desc', text: signIn.code})),
            h('div', {class: 'secret-controls'},
                button('Copy code', {
                    className: 'button ghost',
                    onClick: () => copyText(signIn.code, 'Code'),
                }))));
    }
    if (signIn?.error)
        details.push(row('Sign-in error', signIn.error, statusPill('Failed', 'warn')));
    if (active && signIn?.needsCode && !signIn?.codeSubmitted) {
        const codeInput = h('input', {
            type: 'text',
            placeholder: 'Paste the code from the browser',
            autocomplete: 'off',
            spellcheck: false,
            'aria-label': 'Sign-in code',
        });
        const submit = button('Submit code', {
            className: 'button primary',
            onClick: async () => {
                const value = codeInput.value.trim();
                if (!value) {
                    showToast('Paste the code from the browser first.', true);
                    return;
                }
                try {
                    await submitCliSignInCode(providerId, value);
                    rerender();
                } catch (_error) {
                    // submitCliSignInCode already surfaced the error.
                }
            },
        });
        codeInput.addEventListener('keydown', event => {
            if (event.key === 'Enter')
                submit.click();
        });
        details.push(row('Sign-in code',
            'Paste the code shown after signing in at the URL above. The CLI reads it from its input pipe.',
            h('div', {class: 'secret-controls'}, codeInput, submit)));
    }
    return h('div', {
        class: 'workspace-group',
        dataset: {cliSignInProvider: providerId},
    },
        h('div', {class: 'row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: `${title} CLI sign-in`}),
                h('div', {class: 'row-desc'},
                    h('span', {
                        dataset: {cliSigninCountdown: '1'},
                        text: status,
                    }))),
            h('div', {class: 'row-control secret-controls'}, cancel)),
        row('Sign-in command',
            'Run the CLI in this account directory, or use Sign in on an account row or Add account to start it and surface its URL or device code.',
            button('Copy command', {
                className: 'button ghost',
                onClick: () => copyText(command, 'Command'),
            })),
        h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: 'Copyable CLI command'}),
                h('div', {class: 'row-desc', text: command}))),
        ...details);
}

function accountsEditor(providerId) {
    const copy = ACCOUNT_EDITOR[providerId];
    const zen = providerId === 'zen';
    const cliDirectory = providerId === 'codex';
    const {save, field} = copy;
    const error = state.data[`${field}Error`];
    const accounts = error ? [] : state.data[field] ?? [];
    // The page's view of the list, sent with every write so a stale tab cannot
    // edit a different account after the indexes were renumbered. Codex and
    // Zen also send the workspace ID to detect replacements with the same title.
    const withId = providerId === 'codex' || zen;
    const expected = () => accounts.map(account => ({
        index: account.index,
        title: account.title,
        ...(withId && account.workspaceId ? {workspaceId: account.workspaceId} : {}),
    }));
    // Zen keeps literal titles and public IDs. Go and Codex reference stored
    // credentials by index and keep the resolved titles stable across removals.
    const keptEntries = list => list.map(account => zen
        ? {workspaceId: account.workspaceId, title: account.title}
        : {index: account.index, title: account.title});
    // One write at a time: a second request would carry the expected list from
    // before the first one landed and be refused as stale.
    const mark = (node, baseDisabled = false) => {
        node.dataset.accountControl = '1';
        node.dataset.accountDisabled = baseDisabled ? '1' : '0';
        node.disabled = baseDisabled || accountsBusy;
        return node;
    };
    const setBusy = value => {
        accountsBusy = value;
        for (const control of document.querySelectorAll('[data-account-control]'))
            control.disabled = value || control.dataset.accountDisabled === '1';
    };
    const once = async action => {
        if (accountsBusy)
            return;
        setBusy(true);
        try {
            await action();
        } finally {
            setBusy(false);
        }
    };
    // A partial Zen save applies valid rows and returns row errors. Show the
    // first error instead of the generic success message in that case.
    const announce = (result, message) => {
        const warning = result?.errors?.[0];
        showToast(warning || message, Boolean(warning));
    };

    // Which account cards the popup shows (`hidden-accounts`).  The switch
    // only appears with two or more accounts: the last shown account cannot
    // be hidden (turn the provider off instead).
    const shownIds = new Set(shownAccountIds(
        providerId, accounts.map(account => account.workspaceId).filter(Boolean),
        state.settings['hidden-accounts'] ?? []));
    const visibility = account => {
        if (accounts.length < 2 || !account.workspaceId)
            return null;
        const control = switchControl(shownIds.has(account.workspaceId), async active => {
            // Resolved at click time so quick successive toggles compose.
            const saving = toggleAccount(providerId, account.workspaceId, active);
            if (saving === null) {
                showToast(zen ? 'Keep at least one workspace visible.' : 'Keep at least one account visible.', true);
                rerender();
                return;
            }
            await saving.catch(() => {});
            rerender();
        }, 'Show', {title: `Show ${account.title || account.workspaceId} in the popup`});
        // Disabled with the other account controls while a write is in flight.
        mark(control.querySelector('input'));
        return control;
    };

    const accountRows = accounts.map(account => {
        const input = h('input', {
            type: 'text',
            value: account.title,
            maxlength: 40,
            placeholder: zen ? account.workspaceId : null,
            'aria-label': zen ? `Title for ${account.workspaceId}` : `Title for ${copy.title.replace(/ accounts$/, '')} account ${account.index}`,
        });
        const rename = mark(button('Rename', {
            className: 'button',
            onClick: () => once(async () => {
                const title = input.value.trim();
                if (!zen && !title) {
                    showToast('Enter a title first.', true);
                    return;
                }
                try {
                    const result = await save(keptEntries(accounts.map(entry =>
                        entry === account ? {...entry, title} : entry)), expected());
                    announce(result, zen ? 'Workspace title saved.' : `Account ${account.index} renamed to ${title}.`);
                    rerender();
                } catch (_error) {
                    // save already surfaced the error.
                }
            }),
        }));
        input.addEventListener('keydown', event => {
            if (event.key === 'Enter')
                rename.click();
        });
        const retry = cliDirectory
            ? mark(button('Sign in', {
                className: 'button',
                title: 'Start CLI sign-in for this account',
                onClick: () => once(async () => {
                    try {
                        await startCliSignIn('codex', {accountId: account.workspaceId}).catch(() => {});
                        scheduleCliPoll('codex');
                        rerender();
                    } catch (_error) {
                        // startCliSignIn already surfaced the error.
                    }
                }),
            }))
            : null;
        return h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: zen ? account.workspaceId : `Account ${account.index}`}),
                h('div', {class: 'row-desc', text: copy.rowDesc})),
            h('div', {class: 'secret-controls'},
                visibility(account),
                retry,
                input,
                rename,
                mark(button('Remove', {
                    className: 'button danger',
                    onClick: () => once(async () => {
                        try {
                            const result = await save(
                                keptEntries(accounts.filter(entry => entry !== account)), expected());
                            announce(result, zen ? 'Workspace removed.' : `Account ${account.index} removed.`);
                            rerender();
                        } catch (_error) {
                            // save already surfaced the error.
                        }
                    }),
                }))));
    });

    const keyInput = cliDirectory ? null : h('input', {
        type: zen ? 'text' : 'password',
        placeholder: copy.keyPlaceholder,
        autocomplete: zen ? 'off' : 'new-password',
        spellcheck: false,
        'aria-label': copy.keyLabel,
    });
    const refreshInput = null;
    const titleInput = h('input', {
        type: 'text',
        placeholder: 'Title (optional)',
        maxlength: 40,
    });
    const add = mark(button(zen ? 'Add workspace' : 'Add account', {
        className: 'button primary',
        onClick: () => once(async () => {
            const title = titleInput.value.trim();
            if (cliDirectory) {
                try {
                    const result = await save([...keptEntries(accounts), title ? {title} : {}], expected());
                    const created = Array.isArray(result) ? result[result.length - 1] : null;
                    announce(result, copy.added);
                    if (created?.workspaceId) {
                        await startCliSignIn('codex', {accountId: created.workspaceId}).catch(() => {});
                        scheduleCliPoll('codex');
                    }
                    rerender();
                } catch (_error) {
                    // save already surfaced the error.
                }
                return;
            }
            const key = keyInput.value.trim();
            if (zen && !/^wrk_[A-Za-z0-9_-]+$/.test(key)) {
                showToast('Enter a workspace ID that starts with wrk_.', true);
                return;
            }
            if (!key) {
                showToast(`Paste an ${copy.keyLabel.toLowerCase()} first.`, true);
                return;
            }
            const entry = zen ? {workspaceId: key, title} : {key};
            if (!zen && title)
                entry.title = title;
            try {
                const result = await save([...keptEntries(accounts), entry], expected());
                announce(result, copy.added);
                rerender();
            } catch (_error) {
                // save already surfaced the error.
            }
        }),
    }), Boolean(error));
    for (const node of [keyInput, refreshInput, titleInput]) {
        node?.addEventListener('keydown', event => {
            if (event.key === 'Enter')
                add.click();
        });
    }

    const errorRow = error
        ? row(zen ? 'Workspace file' : 'Account file', error, statusPill('Error', 'warn'))
        : null;
    const count = accounts.length;
    return h('div', {class: 'workspace-group'},
        row(copy.title,
            error
                ? `${copy.file} could not be read. Fix its permissions or contents, then reload.`
                : count
                    ? copy.savedLine(count)
                    : copy.emptyLine,
            error
                ? null
                : count
                    ? mark(button(copy.emptyAction, {
                        className: 'button ghost',
                        onClick: () => once(async () => {
                            try {
                                const result = await save([], expected());
                                announce(result, copy.cleared);
                                rerender();
                            } catch (_error) {
                                // save already surfaced the error.
                            }
                        }),
                    }))
                : null),
        errorRow,
        accountRows,
        h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: zen ? 'Add a workspace' : 'Add an account'}),
                h('div', {class: 'row-desc', text: copy.addDesc})),
            h('div', {class: 'secret-controls'}, keyInput, refreshInput, titleInput, add)));
}

// The Claude account editor mirrors goAccountsEditor deliberately: each
// provider keeps its own copy so a change to one provider page cannot alter
// the other's controls, and the two provider branches merge independently.
function claudeAccountsEditor() {
    const accounts = state.data.claudeAccounts ?? [];
    // The page's view of the list, sent with every write so a stale tab cannot
    // edit a different account after the indexes were renumbered.  The
    // workspaceId is the immutable CLI config directory id, so a replaced
    // directory (same index and title) is still detected as a different account.
    const expected = () => accounts.map(account => ({
        index: account.index,
        title: account.title,
        workspaceId: account.workspaceId,
    }));
    // Titles here are the resolved ones, so saving a row makes its default
    // explicit; that keeps the title stable when another account is removed.
    const keptEntries = list => list.map(account => ({index: account.index, title: account.title}));
    // One write at a time: a second request would carry the expected list from
    // before the first one landed and be refused as stale.
    const mark = (node, baseDisabled = false) => {
        node.dataset.claudeAccountControl = '1';
        node.dataset.claudeDisabled = baseDisabled ? '1' : '0';
        node.disabled = baseDisabled || claudeAccountsBusy;
        return node;
    };
    const setBusy = value => {
        claudeAccountsBusy = value;
        for (const control of document.querySelectorAll('[data-claude-account-control]'))
            control.disabled = value || control.dataset.claudeDisabled === '1';
    };
    const once = async action => {
        if (claudeAccountsBusy)
            return;
        setBusy(true);
        try {
            await action();
        } finally {
            setBusy(false);
        }
    };

    // Which account cards the popup shows (`hidden-accounts`).  The switch
    // only appears with two or more accounts: the last shown account cannot
    // be hidden (turn the provider off instead).
    const shownIds = new Set(shownAccountIds(
        'claude', accounts.map(account => account.workspaceId).filter(Boolean),
        state.settings['hidden-accounts'] ?? []));
    const visibility = account => {
        if (accounts.length < 2 || !account.workspaceId)
            return null;
        const control = switchControl(shownIds.has(account.workspaceId), async active => {
            // Resolved at click time so quick successive toggles compose.
            const saving = toggleAccount('claude', account.workspaceId, active);
            if (saving === null) {
                showToast('Keep at least one account visible.', true);
                rerender();
                return;
            }
            await saving.catch(() => {});
            rerender();
        }, 'Show', {title: `Show ${account.title} in the popup`});
        // Disabled with the other account controls while a write is in flight.
        mark(control.querySelector('input'));
        return control;
    };

    const accountRows = accounts.map(account => {
        const input = h('input', {
            type: 'text',
            value: account.title,
            maxlength: 40,
            'aria-label': `Title for Claude account ${account.index}`,
        });
        const rename = mark(button('Rename', {
            className: 'button',
            onClick: () => once(async () => {
                const title = input.value.trim();
                if (!title) {
                    showToast('Enter a title first.', true);
                    return;
                }
                try {
                    await saveClaudeAccounts(keptEntries(accounts).map(entry =>
                        entry.index === account.index ? {...entry, title} : entry), expected());
                    showToast(`Account ${account.index} renamed to ${title}.`);
                    rerender();
                } catch (_error) {
                    // saveClaudeAccounts already surfaced the error.
                }
            }),
        }));
        input.addEventListener('keydown', event => {
            if (event.key === 'Enter')
                rename.click();
        });
        const retry = mark(button('Sign in', {
            className: 'button',
            title: 'Start CLI sign-in for this account',
            onClick: () => once(async () => {
                try {
                    await startCliSignIn('claude', {accountId: account.workspaceId}).catch(() => {});
                    scheduleCliPoll('claude');
                    rerender();
                } catch (_error) {
                    // startCliSignIn already surfaced the error.
                }
            }),
        }));
        return h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: `Account ${account.index}`}),
                h('div', {class: 'row-desc', text: 'Claude CLI config directory (CLAUDE_CONFIG_DIR). The title is shown on its popup card.'})),
            h('div', {class: 'secret-controls'},
                visibility(account),
                retry,
                input,
                rename,
                mark(button('Remove', {
                    className: 'button danger',
                    onClick: () => once(async () => {
                        try {
                            await saveClaudeAccounts(keptEntries(accounts)
                                .filter(entry => entry.index !== account.index), expected());
                            showToast(`Account ${account.index} removed.`);
                            rerender();
                        } catch (_error) {
                            // saveClaudeAccounts already surfaced the error.
                        }
                    }),
                }))));
    });

    const titleInput = h('input', {
        type: 'text',
        placeholder: 'Title (optional)',
        maxlength: 40,
    });
    const add = mark(button('Add account', {
        className: 'button primary',
        onClick: () => once(async () => {
            const title = titleInput.value.trim();
            try {
                const result = await saveClaudeAccounts([
                    ...keptEntries(accounts),
                    title ? {title} : {},
                ], expected());
                const created = Array.isArray(result) ? result[result.length - 1] : null;
                showToast('Claude account directory added. Complete the CLI sign-in.');
                if (created?.workspaceId) {
                    await startCliSignIn('claude', {accountId: created.workspaceId}).catch(() => {});
                    scheduleCliPoll('claude');
                }
                rerender();
            } catch (_error) {
                // saveClaudeAccounts already surfaced the error.
            }
        }),
    }), Boolean(state.data.claudeAccountsError));
    titleInput.addEventListener('keydown', event => {
        if (event.key === 'Enter')
            add.click();
    });

    const errorRow = state.data.claudeAccountsError
        ? row('Account directories', state.data.claudeAccountsError, statusPill('Error', 'warn'))
        : null;
    const count = accounts.length;
    return h('div', {class: 'workspace-group'},
        row('Claude accounts',
            state.data.claudeAccountsError
                ? 'Claude CLI config directories could not be read. Fix their permissions or contents, then reload.'
                : count
                    ? `${count} CLI config director${count === 1 ? 'y' : 'ies'} in ~/.config/agent-quota/claude-homes.`
                    : 'No extra CLI config directories: the account in ~/.claude is read-only.',
            state.data.claudeAccountsError
                ? null
                : count
                    ? mark(button('Remove all Claude accounts', {
                        className: 'button ghost',
                        onClick: () => once(async () => {
                            try {
                                await saveClaudeAccounts([], expected());
                                showToast('Saved Claude accounts removed.');
                                rerender();
                            } catch (_error) {
                                // saveClaudeAccounts already surfaced the error.
                            }
                        }),
                    }))
                : null),
        errorRow,
        accountRows,
        h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: 'Add an account'}),
                h('div', {class: 'row-desc',
                    text: 'Add a directory, then sign in with CLAUDE_CONFIG_DIR=<dir> claude auth login in its own config directory.'})),
            h('div', {class: 'secret-controls'}, titleInput, add)));
}

function geminiAccountsEditor() {
    return tokenAccountsEditor({
        id: 'gemini', name: 'Gemini', credential: 'refresh token',
        accounts: state.data.geminiAccounts ?? [], error: state.data.geminiAccountsError,
        save: (entries, expected) => saveGeminiAccounts(entries, expected),
        fallback: 'agy',
        instructions: 'Set GEMINI_CLIENT_ID and GEMINI_CLIENT_SECRET in ~/.config/agent-quota/gemini.conf. Use your own OAuth client with those credentials to obtain a refresh token for each account. Paste each token manually to add its card.',
    });
}

function tokenAccountsEditor({id, name, credential, accounts, error, save, fallback, instructions}) {
    // The page's view of the list, sent with every write so a stale tab cannot
    // edit a different account after the indexes were renumbered.  The
    // workspaceId is the account's fingerprint, so a replaced credential
    // (same index and title) is still detected as a different account.
    const expected = () => accounts.map(account => ({
        index: account.index,
        title: account.title,
        workspaceId: account.workspaceId,
    }));
    // Titles here are the resolved ones, so saving a row makes its default
    // explicit; that keeps the title stable when another account is removed.
    const keptEntries = list => list.map(account => ({index: account.index, title: account.title}));
    // One write at a time: a second request would carry the expected list from
    // before the first one landed and be refused as stale.
    const mark = node => {
        node.dataset.tokenAccountControl = id;
        node.dataset.baseDisabled = error ? '1' : '0';
        node.disabled = Boolean(error) || busyAccountEditors.has(id);
        return node;
    };
    const setBusy = value => {
        if (value)
            busyAccountEditors.add(id);
        else
            busyAccountEditors.delete(id);
        for (const control of document.querySelectorAll(`[data-token-account-control="${id}"]`))
            control.disabled = value || control.dataset.baseDisabled === '1';
    };
    const once = async action => {
        if (error || busyAccountEditors.has(id))
            return;
        setBusy(true);
        try {
            await action();
        } finally {
            setBusy(false);
        }
    };

    // Which account cards the popup shows (`hidden-accounts`).  The switch
    // only appears with two or more accounts: the last shown account cannot
    // be hidden (turn the provider off instead).
    const shownIds = new Set(shownAccountIds(
        id, accounts.map(account => account.workspaceId).filter(Boolean),
        state.settings['hidden-accounts'] ?? []));
    const visibility = account => {
        if (accounts.length < 2 || !account.workspaceId)
            return null;
        const control = switchControl(shownIds.has(account.workspaceId), async active => {
            // Resolved at click time so quick successive toggles compose.
            const saving = toggleAccount(id, account.workspaceId, active);
            if (saving === null) {
                showToast('Keep at least one account visible.', true);
                rerender();
                return;
            }
            await saving.catch(() => {});
            rerender();
        }, 'Show', {title: `Show ${account.title} in the popup`});
        // Disabled with the other account controls while a write is in flight.
        mark(control.querySelector('input'));
        return control;
    };

    const accountRows = accounts.map(account => {
        const input = h('input', {
            type: 'text',
            value: account.title,
            maxlength: 40,
            'aria-label': `Title for ${name} account ${account.index}`,
        });
        const rename = mark(button('Rename', {
            className: 'button',
            onClick: () => once(async () => {
                const title = input.value.trim();
                if (!title) {
                    showToast('Enter a title first.', true);
                    return;
                }
                try {
                    await save(keptEntries(accounts).map(entry =>
                        entry.index === account.index ? {...entry, title} : entry), expected());
                    showToast(`Account ${account.index} renamed to ${title}.`);
                    rerender();
                } catch (_error) {
                    // The store already surfaced the error.
                }
            }),
        }));
        input.addEventListener('keydown', event => {
            if (event.key === 'Enter')
                rename.click();
        });
        return h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: `Account ${account.index}`}),
                h('div', {class: 'row-desc', text: `Saved ${credential}. The title is shown on its popup card.`})),
            h('div', {class: 'secret-controls'},
                visibility(account),
                input,
                rename,
                mark(button('Remove', {
                    className: 'button danger',
                    onClick: () => once(async () => {
                        try {
                            await save(keptEntries(accounts)
                                .filter(entry => entry.index !== account.index), expected());
                            showToast(`Account ${account.index} removed.`);
                            rerender();
                        } catch (_error) {
                            // The store already surfaced the error.
                        }
                    }),
                }))));
    });

    const keyInput = h('input', {
        type: 'password',
        placeholder: `Paste ${credential}`,
        autocomplete: 'new-password',
        spellcheck: false,
    });
    const titleInput = h('input', {
        type: 'text',
        placeholder: 'Title (optional)',
        maxlength: 40,
    });
    const add = mark(button('Add account', {
        className: 'button primary',
        onClick: () => once(async () => {
            const key = keyInput.value.trim();
            if (!key) {
                showToast(`Paste a ${credential} first.`, true);
                return;
            }
            const title = titleInput.value.trim();
            try {
                await save([
                    ...keptEntries(accounts),
                    title ? {key, title} : {key},
                ], expected());
                showToast(`${name} account added.`);
                rerender();
            } catch (_error) {
                // The store already surfaced the error.
            }
        }),
    }));
    keyInput.addEventListener('keydown', event => {
        if (event.key === 'Enter')
            add.click();
    });
    titleInput.addEventListener('keydown', event => {
        if (event.key === 'Enter')
            add.click();
    });

    const errorRow = error
        ? row('Account file', error, statusPill('Error', 'warn'))
        : null;
    const count = accounts.length;
    return h('div', {class: 'workspace-group'},
        row(`${name} accounts`,
            error
                ? `${id}.conf could not be read. Fix its permissions or contents, then reload.`
                : count
                    ? `${count} ${credential}${count === 1 ? '' : 's'} saved in ~/.config/agent-quota/${id}.conf.`
                    : `No ${credential}s saved. Using ${fallback === 'agy' ? 'agy' : 'the signed-in browser account'}.`,
            error
                ? null
                : count
                    ? mark(button(`Use ${fallback} only`, {
                        className: 'button ghost',
                        onClick: () => once(async () => {
                            try {
                                await save([], expected());
                                showToast(`Saved ${name} accounts removed.`);
                                rerender();
                            } catch (_error) {
                                // The store already surfaced the error.
                            }
                        }),
                    }))
                : null),
        errorRow,
        accountRows,
        h('div', {class: 'row sub-row'},
            h('div', {class: 'row-copy'},
                h('div', {class: 'row-title', text: 'Add an account'}),
                h('div', {class: 'row-desc',
                    text: instructions})),
            h('div', {class: 'secret-controls'}, keyInput, titleInput, add)));
}

function geminiLabelsEditor() {
    const labels = state.data.geminiLabels ?? {plan: '', user: ''};
    const input = (value, placeholder, label) => h('input', {
        type: 'text',
        value,
        placeholder,
        maxlength: 120,
        spellcheck: false,
        'aria-label': label,
    });
    const planInput = input(labels.plan, 'Plan, e.g. Pro', 'Gemini plan label');
    const userInput = input(labels.user, 'User, e.g. your email', 'Gemini user label');
    const save = button('Save', {
        className: 'button primary',
        onClick: async () => {
            // One save at a time, so two responses cannot arrive out of order.
            if (save.disabled)
                return;
            const controls = [planInput, userInput, save];
            for (const control of controls)
                control.disabled = true;
            try {
                await saveGeminiLabels({plan: planInput.value.trim(), user: userInput.value.trim()});
                showToast('Gemini labels saved.');
                rerender();
            } catch (_error) {
                // saveGeminiLabels already surfaced the error.
            } finally {
                for (const control of controls)
                    control.disabled = false;
            }
        },
    });
    for (const node of [planInput, userInput]) {
        node.addEventListener('keydown', event => {
            // Enter that confirms an input method candidate is not a save.
            if (event.key === 'Enter' && !event.isComposing)
                save.click();
        });
    }
    const saved = Boolean(labels.plan || labels.user);
    return h('div', {class: 'row secret-row'},
        h('div', {class: 'row-copy'},
            h('div', {class: 'row-title'}, 'Plan and user labels', ' ',
                statusPill(saved ? 'Saved' : 'Not set', saved ? '' : 'muted')),
            h('div', {class: 'row-desc',
                text: 'agy does not report the plan or the account, so type them here. They are only shown on the card. Clear a field to remove it. Kept in ~/.config/agent-quota/gemini.conf.'})),
        h('div', {class: 'secret-controls'}, planInput, userInput, save));
}

function providerBody(provider) {
    const parts = [];
    if (provider.login) {
        const host = new URL(provider.login).host;
        parts.push(row('Sign in',
            provider.secret && !provider.browser
                ? `Create or copy your ${provider.secret.label.toLowerCase()} on ${host}.`
                : `Log in on ${host} in your browser, then come back here.`,
            button(`Open ${host}`, {
                className: 'button ghost',
                iconName: 'external',
                onClick: () => window.open(provider.login, '_blank', 'noopener,noreferrer'),
            })));
    }
    if (provider.command) {
        parts.push(row('Sign in',
            `Run this in a terminal once: ${provider.command}`,
            button('Copy command', {
                className: 'button ghost',
                iconName: 'terminal',
                onClick: async () => {
                    try {
                        await navigator.clipboard.writeText(provider.command);
                        showToast('Command copied.');
                    } catch (_error) {
                        showToast('Could not copy the command.', true);
                    }
                },
            })));
    }
    const browser = browserEditor(provider);
    if (browser)
        parts.push(browser);
    if (provider.secret)
        parts.push(secretEditor(provider));
    if (provider.id === 'claude' || provider.id === 'codex') {
        const active = state.data.cliSignIns?.[provider.id];
        if (active && ['starting', 'running', 'waiting'].includes(active.state))
            scheduleCliPoll(provider.id);
        parts.push(cliSignInPanel(provider.id));
    }
    if (provider.id === 'go' || provider.id === 'codex' || provider.id === 'zen')
        parts.push(accountsEditor(provider.id));
    if (provider.id === 'claude')
        parts.push(claudeAccountsEditor());
    if (provider.id === 'gemini')
        parts.push(geminiAccountsEditor(), geminiLabelsEditor());
    if (provider.id === 'codex') {
        // Saved Codex CLI directories take precedence over the ambient account.
        parts.push((state.data.codexAccounts ?? []).length
            ? row('Ambient Codex account',
                'Saved directories are shown while any are present. Remove them above to use the read-only account from CODEX_HOME or ~/.codex.')
            : row('Ambient Codex account',
                'The read-only account from CODEX_HOME or ~/.codex is shown while no saved account directories exist.'));
    }
    return h('div', {class: 'provider-body'}, parts);
}

async function setShown(id, shown) {
    const allIds = state.data.providers.map(provider => provider.id);
    const ordered = normalizeProviderOrder(state.settings['provider-order'] ?? [], allIds);
    const next = new Set(enabledProviderIds());
    shown ? next.add(id) : next.delete(id);
    await saveChange({settings: providerSelectionSettings(ordered.filter(key => next.has(key)))});
    rerender();
}

function sourcePanel() {
    const following = followsConfigFile();
    const cliList = state.data.cliEnabled;
    const refresh = Number(state.settings['refresh-seconds']) || 60;
    const presets = REFRESH_PRESETS.some(([seconds]) => seconds === refresh)
        ? REFRESH_PRESETS
        : [...REFRESH_PRESETS, [refresh, `${refresh} seconds`]].sort((a, b) => a[0] - b[0]);

    const source = panel(null, null,
        row('Which providers to show',
            following
                ? (Array.isArray(cliList)
                    ? `${cliList.length} providers enabled in config.toml — switch to Manual to edit here.`
                    : 'Providers come from config.toml — switch to Manual to edit here.')
                : 'Chosen with the switches below.',
            segmentedControl([
                {value: 'here', label: 'Manual', title: 'Pick providers with the switches below'},
                {value: 'config', label: 'Use config.toml', title: 'Follow the enabled list in config.toml'},
            ], following ? 'config' : 'here', async value => {
                if (value === 'config') {
                    await saveChange({settings: {'override-providers': false, 'use-cli-config': true}});
                } else {
                    await saveChange({settings: providerSelectionSettings(enabledProviderIds())});
                }
                rerender();
            })),
        row('Check for new quota every',
            'How often the popup asks each provider for fresh numbers.',
            selectControl(presets.map(([value, label]) => ({value, label})), refresh,
                value => saveSetting('refresh-seconds', Number(value)).catch(() => {}))),
    );
    source.classList.add('source-panel');
    return source;
}

export function renderProviders(container) {
    const shown = new Set(enabledProviderIds());
    const following = followsConfigFile();
    const cards = state.data.providers.map(provider => {
        const summary = connectionSummary(provider);
        const isOpen = openIds.has(provider.id);
        const card = h('section', {class: `provider-card${isOpen ? ' open' : ''}${shown.has(provider.id) ? '' : ' off'}`});
        const toggleOpen = () => {
            isOpen ? openIds.delete(provider.id) : openIds.add(provider.id);
            rerender();
        };
        const showSwitch = switchControl(shown.has(provider.id), active => setShown(provider.id, active), '', {
            disabled: following,
            title: following ? 'Managed by config.toml — switch to Manual to choose providers here' : '',
        });
        showSwitch.querySelector('input')?.setAttribute('aria-label', `Show ${provider.title} in the popup`);
        const head = h('div', {class: 'provider-summary'},
            icon(provider.id),
            h('button', {
                class: 'provider-expand',
                type: 'button',
                'aria-expanded': String(isOpen),
                title: isOpen ? 'Hide sign-in options' : 'Sign-in options',
                onClick: toggleOpen,
            },
            h('span', {class: 'provider-copy'},
                h('span', {class: 'provider-name', text: provider.title}),
                h('span', {class: `provider-status ${summary.tone}`.trim(), text: summary.text})),
            uiIcon('chevron', 'chevron')),
            h('div', {class: 'provider-show', title: shown.has(provider.id) ? 'Shown in the popup' : 'Not shown in the popup'},
                showSwitch,
                h('span', {
                    class: `switch-lock${following ? '' : ' is-empty'}`,
                    title: following ? 'Enabled by config.toml — switch to Manual to edit' : '',
                    'aria-label': following ? 'Enabled by config.toml' : null,
                },
                    following ? uiIcon('lock') : null)));
        card.append(head);
        if (isOpen)
            card.append(providerBody(provider));
        return card;
    });

    const listHead = h('div', {class: 'list-head'},
        h('span', {class: 'list-title', text: 'Services'}),
        statusPill(following
            ? `${shown.size} of ${state.data.providers.length} from config.toml`
            : `${shown.size} of ${state.data.providers.length} shown`, 'muted'));

    const byId = new Map(state.data.providers.map((provider, index) => [provider.id, cards[index]]));
    const order = state.data.providers.map(provider => provider.id);
    const enabled = order.filter(id => shown.has(id));
    const disabled = order.filter(id => !shown.has(id));
    const group = (title, ids) => ids.length
        ? h('div', {class: 'provider-group'},
            h('div', {class: 'group-label', text: title}),
            h('div', {class: 'provider-list'}, ids.map(id => byId.get(id))))
        : null;

    container.replaceChildren(
        sourcePanel(),
        listHead,
        group('Shown in popup', enabled),
        group('Not shown in popup', disabled),
        h('p', {class: 'footnote'},
            'Order, size and which gauges each provider shows are arranged on the ',
            h('a', {href: '#layout', text: 'Layout'}),
            ' page.'),
    );
}
