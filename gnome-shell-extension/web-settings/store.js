import {api, isConfigNotPersisted} from './api.js';
import {
    accountLayoutIds,
    ambiguousLegacyAccountLayoutIds,
    codexLayoutId,
    fitParsedLayout,
    LAYOUT_ID_SUFFIX_PATTERN,
    layoutToJson,
    MAX_LAYOUT_ROW,
    migrateAccountTitleHiddenEntries,
    migrateAccountTitleLayoutJson,
    migrateAccountTitleTopbarPins,
    normalizeCardTitle,
    normalizeLayoutColumns,
    normalizeMetricOrder,
    packLayout,
    parseLayout,
    poolCardHints,
    poolCardIds,
    poolCardKey,
    poolNamesAcross,
    poolNamesFor,
    poolSplitKeys,
    PREVIEW_METRICS_UNAVAILABLE,
    providerGridSpan,
    sanitizeLayoutSuffix,
} from '../layout-model.js';
import {isRetiredMetricLabel, normalizeProviderOrder, parseMetricOptions, parsePoolOptions, poolMetricLabels} from '../meter-layout.js';
import {
    effectiveWorkspaceIds,
    hiddenAccountsAfterToggle,
    hiddenAccountsWithShown,
    hiddenPoolEntry,
    isPoolHidden,
    parseHiddenPoolEntries,
    prunedHiddenPools,
    prunedHiddenAccounts,
    selectionAfterWorkspaceToggle,
    shownAccountIds,
} from '../workspace-selection.js';

export const state = {
    data: null,
    settings: {},
    layout: null,
    loading: false,
    error: null,
    // Why config.toml cannot be used (server's `configError`), or null.
    configError: null,
};

// settings_server.py MAX_LAYOUT_PROVIDERS: validate_layout rejects more.
export const MAX_SAVED_LAYOUT_ENTRIES = 100;

const events = new EventTarget();
let saveCount = 0;
let toastTimer = 0;

// Every write goes through one FIFO queue.  The settings server handles
// requests on concurrent threads, so overlapping requests could land in any
// order and persist an earlier edit last.  Local state is still updated
// synchronously (the page stays responsive); only the network is serialized.
let queue = Promise.resolve();
let pending = 0;
let needsReload = false;
// Last value the server confirmed per key.  Failure rollback restores this,
// not whatever a control wrote into `state.settings` while the user dragged.
let committed = {};

// Transient, unsaved values shown while a control is being dragged.  They live
// beside `state.settings` (never in it), so an abandoned drag cannot leave a
// value that the server never confirmed in the settings map or in the
// comparisons saveSetting/saveChange make against it.  Read them through
// previewedSettings(); writing a key via saveSetting/saveChange, hydrating,
// or clearPreview() drops them.
let previews = {};

/** Show `value` for `key` in previews only; state.settings is not touched. */
export function previewSetting(key, value) {
    previews[key] = value;
}

export function hasPreview(key) {
    return key in previews;
}

/** Drop the preview of one key, or of every key when called without one. */
export function clearPreview(key) {
    if (key === undefined)
        previews = {};
    else
        delete previews[key];
}

/** state.settings with any live previews laid over it; for renderers only. */
export function previewedSettings() {
    return Object.keys(previews).length ? {...state.settings, ...previews} : state.settings;
}

function sameValue(a, b) {
    return JSON.stringify(a) === JSON.stringify(b);
}

// Bumped by every queued write; a server re-read that started before the
// latest write may predate it and must not be applied.
let editEpoch = 0;

function enqueue(task) {
    pending += 1;
    editEpoch += 1;
    const run = queue.then(task);
    queue = run.then(() => {}, () => {});
    return run.finally(() => {
        pending -= 1;
        reloadIfNeeded();
    });
}

function reloadIfNeeded() {
    if (pending === 0 && needsReload) {
        needsReload = false;
        reloadWhenIdle();
    }
}

// After a failed write the page may hold values the server never accepted.
// Re-read the server state once the queue is empty.  The re-read is dropped
// when a write started meanwhile (it could clobber that optimistic change or
// predate it), but `needsReload` stays armed until a hydrate actually
// succeeds, so the next idle point tries again.
async function reloadWhenIdle() {
    const epoch = editEpoch;
    try {
        const data = await api.state();
        if (pending > 0 || epoch !== editEpoch) {
            needsReload = true;
            reloadIfNeeded();
            return;
        }
        hydrate(data);
        emit('reload', {});
    } catch (_error) {
        // The failed save already showed an error; a dead server is reported
        // by the connection listener.  Retry after the next write settles.
        needsReload = true;
    }
}

export function subscribe(type, callback) {
    const listener = event => callback(event.detail);
    events.addEventListener(type, listener);
    return () => events.removeEventListener(type, listener);
}

function emit(type, detail = {}) {
    events.dispatchEvent(new CustomEvent(type, {detail}));
}

export function showToast(message, isError = false) {
    const element = document.getElementById('toast');
    if (!element)
        return;
    element.textContent = message;
    element.classList.toggle('error', isError);
    element.classList.add('show');
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => element.classList.remove('show'), 3200);
}

// A write the server applied but could not mirror to config.toml.  The value
// stays; the page shows the reason in its banner and toast.
function noteConfigNotPersisted(error) {
    state.configError = error.configError ?? error.message;
    showToast(error.message, true);
    emit('config-error', {message: state.configError});
}

// One event per change, so a finished save never flashes an idle state
// before "Saved".  `saving` stays true while another write is still in
// flight, so an early success cannot show "Saved" over an unfinished save.
function setSaving(delta, saved = false) {
    saveCount = Math.max(0, saveCount + delta);
    emit('save-status', {saving: saveCount > 0, count: saveCount, saved});
}

/**
 * What the save indicator shows for a 'save-status' event.  Any save in
 * flight wins; otherwise "saved" only when the event says a write succeeded.
 * A failed save (saving false, no `saved`) goes back to idle instead of
 * leaving the previous "Saving…" on screen; the failure itself is reported
 * by the toast and the banner.
 */
export function saveStatusView(detail) {
    if (detail.saving)
        return {kind: 'saving', text: 'Saving…'};
    if (detail.saved)
        return {kind: 'saved', text: 'Saved'};
    return {kind: 'idle', text: ''};
}

export function followsConfigFile(data = state.data) {
    return Boolean(data && !data.settings['override-providers']
        && data.settings['use-cli-config'] !== false);
}

export function enabledProviderIds(data = state.data) {
    if (!data)
        return [];
    const allIds = data.providers.map(provider => provider.id);
    const ordered = normalizeProviderOrder(data.settings['provider-order'] ?? [], allIds);
    if (followsConfigFile(data)) {
        // Mirror the popup and the CLI's _resolve_keys: without an override it
        // shows config.toml's list, but a list with no known provider is not a
        // usable selection and falls back to every provider.
        if (!Array.isArray(data.cliEnabled))
            return ordered;
        const enabled = new Set(data.cliEnabled);
        const usable = ordered.filter(id => enabled.has(id));
        return usable.length ? usable : ordered;
    }
    const selected = new Set(data.settings.providers ?? []);
    return ordered.filter(id => selected.has(id));
}

/**
 * Settings that make `ids` exactly the providers shown in the popup.  Picking
 * providers in this page always takes over from config.toml.
 */
export function providerSelectionSettings(ids) {
    return {'override-providers': true, providers: [...ids]};
}

/** The provider a layout card id belongs to: `codex:<workspace>` -> `codex`. */
export function cardProviderId(id) {
    const text = String(id ?? '');
    const split = text.indexOf(':');
    return split > 0 ? text.slice(0, split) : text;
}

/** Codex workspaces the page knows (the server's remembered list). */
export function workspaceOptions(data = state.data) {
    return (data?.workspaces ?? []).filter(option =>
        option && typeof option.id === 'string' && option.id);
}

/**
 * The remembered workspaces the popup shows: `codex-workspaces` is the
 * selection, and an empty one means all of them (like the extension).  A
 * selection that matches no remembered workspace also shows all of them, so
 * the editor never ends up with Codex enabled and no card.  The rule lives in
 * `effectiveWorkspaceIds`, shared with the popup.
 */
export function selectedWorkspaces(data = state.data) {
    const options = workspaceOptions(data);
    const configured = data?.settings?.['codex-workspaces'] ?? [];
    const shown = new Set(effectiveWorkspaceIds(options.map(option => option.id), configured));
    return options.filter(option => shown.has(option.id));
}

function workspaceCard(option, data) {
    const provider = data?.providers?.find(item => item.id === 'codex');
    const label = typeof option.label === 'string' && option.label && option.label !== option.id
        ? option.label
        : `${provider?.title ?? 'Codex'} \u00b7 ${option.id}`;
    return {
        id: codexLayoutId(option.id),
        providerId: 'codex',
        workspaceId: option.id,
        title: label,
    };
}

/**
 * Providers whose saved accounts each get a card (`<provider>:<suffix>`) and
 * whose cards the `hidden-accounts` key hides.  Codex is here only while
 * accounts are saved in codex.conf: without them its cards come from the
 * remembered workspaces and `codex-workspaces` selects them.
 */
export const ACCOUNT_PROVIDER_IDS = ['go', 'claude', 'codex', 'gemini', 'zen'];

/**
 * The server-snapshot fields that carry each account provider's saved
 * accounts (`{index, title, workspaceId}`, keys never included) and the error
 * shown when its credential file cannot be read.
 */
const ACCOUNT_STATE_FIELDS = {
    go: {accounts: 'goAccounts', error: 'goAccountsError'},
    claude: {accounts: 'claudeAccounts', error: 'claudeAccountsError'},
    gemini: {accounts: 'geminiAccounts', error: 'geminiAccountsError'},
    codex: {accounts: 'codexAccounts', error: 'codexAccountsError'},
    zen: {accounts: 'zenWorkspaces', error: 'zenWorkspacesError'},
};

/**
 * Quota pools the backend remembered (`pool-options`, written by the popup)
 * as `{key, pool}` objects, in stored order.  A provider that is not listed
 * has no known pools, so it cannot be split into pool cards.
 */
export function poolOptionsList(data = state.data) {
    return parsePoolOptions(data?.settings?.['pool-options'] ?? []);
}

/** Distinct pool names the provider remembers, across every account. */
export function providerPoolNames(providerId, data = state.data) {
    return poolNamesAcross(poolOptionsList(data)
        .filter(option => option.key === providerId));
}

/**
 * Quota pool cards the user hid (`hidden-pools`), as `{key, pool}` objects.
 * A hidden pool keeps its saved layout entry and gauge shape; it is only
 * excluded from the popup, the cards and the split detection until it is
 * shown again.
 */
export function hiddenPools(data = state.data) {
    // `hidden-pools` stores JSON objects {key, pool, workspace?};
    // workspace-selection owns the parser so the popup and the page read the
    // same list.  A scoped entry only counts while that account still reports
    // the pool, so the tray never offers a card that cannot exist.
    const options = poolOptionsList(data);
    const tokens = new Set(options.map(option => `${option.key}\n${option.pool}`));
    const scoped = new Set(options
        .filter(option => option.workspace)
        .map(option => `${option.key}\n${option.workspace}\n${option.pool}`));
    return parseHiddenPoolEntries(data?.settings?.['hidden-pools'] ?? [])
        .filter(entry => {
            if (!tokens.has(`${entry.key}\n${entry.pool}`))
                return false;
            return !entry.workspace
                || scoped.has(`${entry.key}\n${entry.workspace}\n${entry.pool}`);
        });
}

/**
 * Remembered pools of `providerId` with at least one visible card, in stored
 * order.  `includeHidden` is for the split action, which shows every
 * remembered pool again.  A pool hidden for one account can still be visible
 * through another account's card (hidden-pools entries are account-aware).
 */
export function visiblePoolNames(providerId, data = state.data, includeHidden = false) {
    const names = providerPoolNames(providerId, data);
    if (includeHidden)
        return names;
    const hidden = data?.settings?.['hidden-pools'] ?? [];
    return names.filter(pool => poolCards(providerId, data).some(card =>
        card.pool === pool
        && !isPoolHidden(card.providerId, card.pool, hidden, card.workspaceId ?? '')));
}

/**
 * One card per remembered pool of `providerId` (or per account and pool when
 * the provider also has account cards), with the ids poolCardIds resolves for
 * the whole remembered pool list.  The derived label is the pool name; an
 * account provider's card also names its account.  Hidden pools are included:
 * callers that render or enable cards filter them with visiblePoolNames.
 */
export function poolCards(providerId, data = state.data) {
    const options = poolOptionsList(data).filter(option => option.key === providerId);
    // Identity covers every remembered pool, so membership filtering never
    // renumbers a card.
    const pools = poolNamesAcross(options);
    if (!pools.length)
        return [];
    const accounts = accountOptions(providerId, data);
    if (!accounts.length) {
        const ids = poolCardIds(providerId, pools, null,
            poolCardHints(options));
        return pools.map(pool => ({
            id: ids.get(poolCardKey('', pool)),
            providerId,
            pool,
            title: pool,
        }));
    }
    // One card per (account, pool) that account reports: the account suffixes
    // are the ones the account cards use (accountLayoutIds), so the popup's
    // composed ids match, and an account keeps only its own pools when the
    // remembered list is account-scoped.  Stored card suffixes are keyed by
    // the same account suffix.
    const accountIds = accountLayoutIds(providerId, accounts.map(option => option.id));
    const suffixes = accountIds.map(id => id.slice(providerId.length + 1));
    const workspaceSuffix = {};
    accounts.forEach((account, index) => {
        workspaceSuffix[account.id] = suffixes[index];
    });
    const ids = poolCardIds(providerId, pools, suffixes,
        poolCardHints(options, workspaceSuffix));
    const provider = data?.providers?.find(item => item.id === providerId);
    const cards = [];
    accounts.forEach((account, index) => {
        for (const pool of poolNamesFor(options, account.id)) {
            cards.push({
                id: ids.get(poolCardKey(suffixes[index], pool)),
                providerId,
                pool,
                workspaceId: account.id,
                title: `${provider?.title ?? providerId} \u00b7 ${account.label} \u00b7 ${pool}`,
            });
        }
    });
    return cards;
}

/**
 * Providers the user split into per-pool cards: the saved popup-layout holds
 * a card id poolCardIds generates for the provider's VISIBLE remembered
 * pools (poolSplitKeys answers the same question the popup asks, with the
 * same account suffixes and the same collision-resolved ids).  A provider
 * whose every pool is hidden is not split: it renders its merged card.
 */
export function poolSplitProviders(data = state.data) {
    const options = poolOptionsList(data);
    // Identity comes from EVERY remembered pool, hidden or not, and the
    // shared detection validates saved entries against the current
    // account-and-pool membership, so the popup and the page always agree.
    // Visibility only decides which providers still render cards.
    const split = poolSplitKeys(
        data?.settings?.['popup-layout'] ?? '',
        options,
        poolAccounts(data),
    );
    const hidden = data?.settings?.['hidden-pools'] ?? [];
    for (const key of [...split]) {
        // Account-aware: one account's pool card can stay visible while
        // another account's copy of it is hidden.
        const visible = poolCards(key, data).some(card =>
            !isPoolHidden(card.providerId, card.pool, hidden, card.workspaceId ?? ''));
        if (!visible)
            split.delete(key);
    }
    return split;
}

/**
 * Whether the account behind a pool card is shown (`hidden-accounts`).  A
 * pool card without an account is always shown.  The popup filters the
 * account statuses before pool expansion, so the editor uses this rule to
 * build the same card list.
 */
export function poolCardAccountShown(card, data = state.data) {
    if (!card?.workspaceId || !ACCOUNT_PROVIDER_IDS.includes(card.providerId))
        return true;
    const shown = shownAccountIds(
        card.providerId,
        accountOptions(card.providerId, data).map(option => option.id),
        data?.settings?.['hidden-accounts'] ?? []);
    return shown.includes(card.workspaceId);
}

/**
 * Hidden pool entries the tray may offer to restore.  The popup can show a
 * card again only through the account's own visibility: an account-scoped
 * entry of a HIDDEN account is left out (the account is restored on the
 * Providers page, which then makes its chips appear again).  Provider-wide
 * entries are always offered.
 */
export function restorableHiddenPools(data = state.data) {
    return hiddenPools(data).filter(entry =>
        poolCardAccountShown(
            {providerId: entry.key, workspaceId: entry.workspace ?? ''}, data));
}

/**
 * Pool cards of `providerId` that the popup shows: identities from every
 * remembered pool and configured account, filtered by the same visibility
 * rules the popup applies afterwards (hidden pools and hidden accounts).  An
 * empty list means the provider is not split or shows its merged card.
 */
export function shownPoolCards(providerId, data = state.data) {
    if (!poolSplitProviders(data).has(providerId))
        return [];
    const hidden = data?.settings?.['hidden-pools'] ?? [];
    return poolCards(providerId, data).filter(card =>
        !isPoolHidden(card.providerId, card.pool, hidden, card.workspaceId ?? '')
        && poolCardAccountShown(card, data));
}

/**
 * `{providerId: {workspaceId: accountSuffix}}` for the account providers: the
 * membership-aware account mapping split detection needs, so a saved card is
 * only valid while that account actually reports its pool.
 */
function poolAccounts(data = state.data) {
    const result = {};
    for (const providerId of ACCOUNT_PROVIDER_IDS) {
        const ids = accountOptions(providerId, data).map(option => option.id);
        if (!ids.length)
            continue;
        const suffixes = accountLayoutIds(providerId, ids)
            .map(id => id.slice(providerId.length + 1));
        const accounts = {};
        ids.forEach((workspace, index) => {
            accounts[workspace] = suffixes[index];
        });
        result[providerId] = accounts;
    }
    return result;
}

/**
 * Saved accounts of `providerId` as `{id, label}`: `id` is the raw
 * `workspace_id` the backend reports for the account (the server's
 * `workspaceId`), `label` its title.  Empty when the provider has no saved
 * account (OpenCode Go then uses the single auth.json key; Claude and Codex
 * use their CLI config directories and ambient sign-in).  Those providers
 * keep the bare card id.
 */
export function accountOptions(providerId, data = state.data) {
    const fields = ACCOUNT_STATE_FIELDS[providerId];
    if (!fields || !data?.providers?.some(provider => provider.id === providerId))
        return [];
    const seen = new Set();
    const options = [];
    for (const account of data?.[fields.accounts] ?? []) {
        const id = account?.workspaceId;
        if (typeof id !== 'string' || !id || seen.has(id))
            continue;
        seen.add(id);
        options.push({id, label: typeof account.title === 'string' && account.title ? account.title : id});
    }
    return options;
}

/**
 * One card per saved account of `providerId`.  The ids come from
 * accountLayoutIds, so they match the ids the popup gives the statuses.
 */
export function accountCards(providerId, data = state.data) {
    const options = accountOptions(providerId, data);
    const ids = accountLayoutIds(providerId, options.map(option => option.id));
    const provider = data?.providers?.find(item => item.id === providerId);
    return options.map((option, index) => ({
        id: ids[index],
        providerId,
        workspaceId: option.id,
        title: `${provider?.title ?? providerId} \u00b7 ${option.label}`,
    }));
}

/** The account cards of `providerId` that the popup shows (`hidden-accounts`). */
export function shownAccountCards(providerId, data = state.data) {
    const cards = accountCards(providerId, data);
    const shown = new Set(shownAccountIds(
        providerId, cards.map(card => card.workspaceId), data?.settings?.['hidden-accounts'] ?? []));
    return cards.filter(card => shown.has(card.workspaceId));
}

/**
 * Every card the Layout page can show: one per provider, except Codex, which
 * has one per remembered workspace (`codex:<suffix>`), the providers in
 * ACCOUNT_PROVIDER_IDS, which have one per saved account, and the providers
 * the user split into pool cards, which have one per remembered pool
 * (`<provider>:<pool suffix>`).  With no workspace or account known Codex and
 * OpenCode Go are the single bare provider card.  A split provider shows only
 * its pool cards: the merged card is reachable again through the tray's
 * merge action, never by adding the bare card beside its pools (the popup
 * renders one or the other, so a bare entry would be a card that never
 * fills).
 */
export function layoutCards(data = state.data) {
    if (!data)
        return [];
    const options = workspaceOptions(data);
    const split = poolSplitProviders(data);
    const seen = new Set();
    const cards = [];
    const add = card => {
        if (!seen.has(card.id)) {
            seen.add(card.id);
            cards.push(card);
        }
    };
    for (const provider of data.providers) {
        const accounts = ACCOUNT_PROVIDER_IDS.includes(provider.id) && !split.has(provider.id)
            ? accountCards(provider.id, data)
            : [];
        const pools = shownPoolCards(provider.id, data);
        // Saved Codex accounts replace the workspace cards of the browser
        // sign-in (the same rule the popup follows).
        if (provider.id === 'codex' && options.length && !accounts.length) {
            for (const option of options)
                add(workspaceCard(option, data));
        } else if (accounts.length) {
            accounts.forEach(add);
        } else if (pools.length) {
            pools.forEach(add);
        } else {
            add({id: provider.id, providerId: provider.id, title: provider.title ?? provider.id});
        }
    }
    return cards;
}

/**
 * The card id that owns a legacy bare `codex` layout entry: the first
 * workspace in the remembered list (`codex-workspace-options`, whose stored
 * order is stable), whatever `codex-workspaces` selects and whether or not a
 * refresh succeeded.  The extension's migration uses the same rule.  Null
 * while no workspace is remembered (Codex is then the bare `codex` card).
 */
export function legacyCodexCardId(data = state.data) {
    const [first] = workspaceOptions(data);
    return first ? codexLayoutId(first.id) : null;
}

/**
 * The card that owns the legacy bare entry of each multi-card provider:
 * `{codex, go}`.  For Codex see legacyCodexCardId; for an account provider it
 * is the card of the FIRST saved account (the extension's migration uses the
 * first account the backend reports, the same one).  Null while that provider
 * has a single bare card.
 */
export function legacyCardIds(data = state.data) {
    const codexAccounts = accountCards('codex', data);
    // With saved Codex accounts active, the bare `codex` entry belongs to the
    // first account card; without them it keeps the remembered-workspace rule
    // the extension's migration uses.
    const result = {
        codex: codexAccounts.length ? codexAccounts[0].id : legacyCodexCardId(data),
    };
    for (const providerId of ACCOUNT_PROVIDER_IDS) {
        if (providerId === 'codex')
            continue;
        result[providerId] = accountCards(providerId, data)[0]?.id ?? null;
    }
    return result;
}

/**
 * Raw workspace ids per multi-card provider (`{codex, go}`): the remembered
 * Codex workspaces and the saved accounts.  mergeDisabledProviders uses them
 * to keep the saved entries of known cards and prune the others.
 */
export function cardWorkspaceIds(data = state.data) {
    // The account list is null (unknown) while the account file cannot be
    // read; an empty list is a known one and prunes every account entry.
    // Codex cards are either the remembered browser workspaces or the saved
    // accounts, depending on the active mode, and the prune keeps BOTH sets so
    // an account-mode save never deletes a browser workspace layout (and
    // removing the accounts brings that layout back).
    const codexUnknown = Boolean(data?.codexAccountsError);
    const codexIds = [
        ...workspaceOptions(data).map(option => option.id),
        ...(codexUnknown ? [] : accountOptions('codex', data).map(option => option.id)),
    ];
    const result = {
        codex: codexUnknown ? null : [...new Set(codexIds)],
    };
    for (const providerId of ACCOUNT_PROVIDER_IDS) {
        if (providerId === 'codex')
            continue;
        const fields = ACCOUNT_STATE_FIELDS[providerId];
        result[providerId] = data?.[fields.error]
            ? null
            : accountOptions(providerId, data).map(option => option.id);
    }
    return result;
}

// A `legacyCardId` argument is either one card id (Codex, the older form) or
// a `{provider: cardId}` map from legacyCardIds.
function legacyCardMap(legacy) {
    if (legacy && typeof legacy === 'object')
        return legacy;
    return {codex: legacy ?? null};
}

// A `workspaceIds` argument is either the Codex workspace ids (the older
// form) or a `{provider: ids}` map from cardWorkspaceIds.
function workspaceIdMap(ids) {
    if (Array.isArray(ids))
        return {codex: ids};
    return ids && typeof ids === 'object' ? ids : {};
}

// A `poolIds` argument is a `{provider: [layoutId]}` map (the ids
// poolCardIds resolved for the remembered pools); anything else prunes no
// pool entry.
function poolIdMap(poolIds) {
    return poolIds && typeof poolIds === 'object' ? poolIds : {};
}

/**
 * Ids of the cards the popup shows now: enabled providers, Codex by
 * workspace, OpenCode Go by saved account.
 */
export function enabledCardIds(data = state.data) {
    if (!data)
        return [];
    const options = workspaceOptions(data);
    const split = poolSplitProviders(data);
    const ids = [];
    for (const id of enabledProviderIds(data)) {
        const accounts = ACCOUNT_PROVIDER_IDS.includes(id) && !split.has(id)
            ? shownAccountCards(id, data) : [];
        const pools = shownPoolCards(id, data);
        if (id === 'codex' && options.length && !accountOptions('codex', data).length) {
            for (const option of selectedWorkspaces(data)) {
                const card = codexLayoutId(option.id);
                if (!ids.includes(card))
                    ids.push(card);
            }
        } else if (accounts.length) {
            for (const card of accounts) {
                if (!ids.includes(card.id))
                    ids.push(card.id);
            }
        } else if (pools.length) {
            for (const card of pools) {
                if (!ids.includes(card.id))
                    ids.push(card.id);
            }
        } else if (!ids.includes(id)) {
            ids.push(id);
        }
    }
    return ids;
}

/** Title, icon provider and workspace of a card id (works for stale ids too). */
export function cardInfo(id, data = state.data) {
    const known = layoutCards(data).find(card => card.id === id);
    if (known)
        return known;
    const providerId = cardProviderId(id);
    const provider = data?.providers?.find(item => item.id === providerId);
    return {id, providerId, title: provider?.title ?? id};
}

/**
 * Settings that make `cardIds` exactly the cards in the popup: the provider
 * selection (a provider is on while any of its cards is) and, for Codex, the
 * `codex-workspaces` selection the Providers page toggles.  The workspace
 * selection is only touched while a workspace card remains: dropping the last
 * Codex card turns the provider off and leaves the selection as it was, and
 * adding a workspace card back to a disabled Codex selects just that card.
 * The account cards of ACCOUNT_PROVIDER_IDS work the same way through
 * `hidden-accounts`: while at least one of them remains, every account card
 * that is not in `cardIds` is hidden and the others are shown.
 */
export function cardSelectionSettings(cardIds, data = state.data) {
    const providerIds = [];
    for (const id of cardIds) {
        const provider = cardProviderId(id);
        if (!providerIds.includes(provider))
            providerIds.push(provider);
    }
    const settings = providerSelectionSettings(providerIds);
    const options = workspaceOptions(data);
    const shown = new Set(cardIds);
    const chosen = options.filter(option => shown.has(codexLayoutId(option.id)));
    if (chosen.length) {
        const configured = data?.settings?.['codex-workspaces'] ?? [];
        const available = [...new Set(options.map(option => option.id))];
        // Same normalisation as the Providers page toggle (empty = all, ids
        // that are no longer remembered stay), applied once per workspace:
        // this sets the whole selection where that toggles one workspace.
        // Selecting first means the selection can never pass through empty
        // (selectionAfterWorkspaceToggle answers null for that).
        const wanted = new Set(chosen.map(option => option.id));
        let next = configured;
        for (const active of [true, false]) {
            for (const id of available) {
                if (wanted.has(id) !== active)
                    continue;
                next = selectionAfterWorkspaceToggle(available, next, id, active) ?? next;
            }
        }
        if (!sameValue(next, configured))
            settings['codex-workspaces'] = next;
    }
    const configuredHidden = data?.settings?.['hidden-accounts'] ?? [];
    let hidden = configuredHidden;
    for (const providerId of ACCOUNT_PROVIDER_IDS) {
        const cards = accountCards(providerId, data);
        const kept = cards.filter(card => shown.has(card.id));
        if (!kept.length)
            continue;
        hidden = hiddenAccountsWithShown(
            providerId, cards.map(card => card.workspaceId), hidden,
            kept.map(card => card.workspaceId));
    }
    if (!sameValue(hidden, configuredHidden))
        settings['hidden-accounts'] = hidden;
    return settings;
}

export function metricMap(data = state.data) {
    if (!data)
        return new Map();
    const hidden = new Set(data.settings['hidden-metrics'] ?? []);
    const grouped = parseMetricOptions(data.settings['metric-options'] ?? []);
    const result = new Map();
    for (const {id} of data.providers) {
        const labels = grouped.get(id);
        // An empty array means that the user hid every remembered gauge.
        // The placeholder also lets a card retain its saved order before detection.
        result.set(id, labels
            ? labels.filter(label => !hidden.has(`${id}:${label}`))
            : PREVIEW_METRICS_UNAVAILABLE);
    }
    // Every Codex workspace card uses the provider's metric options.
    if (result.has('codex')) {
        for (const option of workspaceOptions(data))
            result.set(codexLayoutId(option.id), result.get('codex'));
    }
    // So does every account card.
    for (const providerId of ACCOUNT_PROVIDER_IDS) {
        if (!result.has(providerId))
            continue;
        for (const card of accountCards(providerId, data))
            result.set(card.id, result.get(providerId));
    }
    // A pool card shows only the gauges of its pool: the backend names a
    // metric label `<pool> <window>`, so the pool name is the label prefix.
    // A provider with no remembered gauges keeps the placeholder for its
    // pool cards too (they have none to show either).  Hidden pools keep
    // their entries so the saved shape returns when they are shown again.
    for (const option of poolOptionsList(data)) {
        if (!result.has(option.key))
            continue;
        const labels = result.get(option.key);
        const pools = providerPoolNames(option.key, data);
        for (const card of poolCards(option.key, data)) {
            result.set(card.id,
                Array.isArray(labels) ? poolMetricLabels(labels, card.pool, pools) : []);
        }
    }
    return result;
}

/**
 * `layout` at exactly `columns` grid columns: cards wider than that are
 * clamped to it and cards that no longer fit where they were are re-packed
 * into the first free slot.  The column count is the user's maximum, never
 * derived from the cards.
 */
export function fitLayoutToColumns(layout, metrics, columns) {
    const fitted = fitParsedLayout({...layout, providers: layout?.providers ?? []}, metrics, columns);
    return packLayout(fitted, metrics, {columns: fitted.columns});
}

/**
 * The saved layout JSON as the view needs it: forced to `columns` (a saved
 * layout carries its own count, which parseLayout would otherwise prefer),
 * positions that no longer fit dropped, and a legacy bare `codex` entry handed
 * to `legacyCardId` (see legacyCodexCardId) when that card is in `cardIds` and
 * has no entry of its own.  `legacyCardId` may also be a `{provider: cardId}`
 * map (legacyCardIds); each bare provider entry then follows the same rule.  When it is not in `cardIds` (its workspace is
 * unselected) the bare entry is left as it is, and no other card takes it.
 * Unparseable input is returned unchanged.  Nothing is written back here;
 * mergeDisabledProviders drops the bare entry when the layout is next saved
 * with that card in the view.
 */
export function adaptSavedLayout(raw, {
    cardIds = [], columns, metrics = new Map(), legacyCardId = null,
} = {}) {
    if (typeof raw !== 'string' || !raw)
        return raw;
    let parsed;
    try {
        parsed = JSON.parse(raw);
    } catch (_error) {
        return raw;
    }
    if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.providers))
        return raw;
    let entries = parsed.providers.filter(entry => entry && typeof entry === 'object')
        .map(entry => Array.isArray(entry.order) ? {
            ...entry,
            order: entry.order.filter(label =>
                !isRetiredMetricLabel(cardProviderId(entry.id), label)),
        } : entry);
    for (const [providerId, cardId] of Object.entries(legacyCardMap(legacyCardId))) {
        if (!cardId || !cardIds.includes(cardId) || entries.some(entry => entry.id === cardId))
            continue;
        const bare = entries.findIndex(entry => entry.id === providerId);
        if (bare >= 0) {
            entries = entries.map((entry, index) =>
                index === bare ? {...entry, id: cardId} : entry);
        }
    }
    return JSON.stringify(fitParsedLayout({...parsed, providers: entries}, metrics, columns));
}

/**
 * Decide what importing a layout file does.  An import restores card
 * positions and gauge order only: it never changes the provider selection
 * (`providers`, `override-providers`, `use-cli-config`).  The export holds just
 * the layout (no selection), so a file lists the cards that were shown when it
 * was written, and a card missing from it is not a request to hide it: it
 * keeps its current state and is placed by the packer.  Entries for cards that
 * are not enabled now, or for unknown providers, are ignored.
 *
 * Returns `{layout, repacked}` (the layout for the enabled cards, `repacked`
 * the number of them the file had no entry for) or `{error}` with nothing to
 * write.  The file must be a JSON object with a `providers` array in which at
 * least one entry has a known provider or per-workspace card id, and at least
 * one such entry must be an enabled card.
 */
export function planLayoutImport(text, {
    enabledIds = [], cardIds = [], knownProviderIds = [], columns, metrics = new Map(),
    legacyCardId = null, currentLayout = null,
} = {}) {
    let parsed;
    try {
        parsed = JSON.parse(text);
    } catch (_error) {
        return {error: 'the file is not valid JSON.'};
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)
        || !Array.isArray(parsed.providers))
        return {error: 'the file is not a layout (expected an object with a "providers" list).'};
    const known = new Set(knownProviderIds);
    const recognised = parsed.providers.filter(entry =>
        entry && typeof entry === 'object' && isPersistableLayoutId(entry.id, known));
    if (!recognised.length)
        return {error: 'the file has no card for a provider this install knows.'};
    // The imported width never wins: the popup keeps the user's maximum.  A
    // legacy bare codex entry goes to the first workspace.
    const adapted = adaptSavedLayout(text, {cardIds, columns, metrics, legacyCardId});
    const adaptedEntries = JSON.parse(adapted).providers
        .filter(entry => entry && typeof entry === 'object' && typeof entry.id === 'string');
    const listed = new Set(adaptedEntries.map(entry => entry.id));
    // Presence of the field matters, not its parsed value: parseLayout drops an
    // empty title, so an omitted field and an explicit "" would otherwise be
    // indistinguishable.  Keep the first entry for an id, as parseLayout does.
    const importedEntries = new Map();
    for (const entry of adaptedEntries) {
        if (!importedEntries.has(entry.id))
            importedEntries.set(entry.id, entry);
    }
    const matched = enabledIds.filter(id => listed.has(id)).length;
    if (!matched)
        return {error: 'none of the cards in the file is shown in the popup.'};
    const parsedLayout = parseLayout(adapted, enabledIds, metrics, {columns, gaugeColumns: columns});
    // An import restores what the file contains; it is not a request to reset
    // the rest.  A card the file omits keeps its current gauge shape, order
    // and custom label.  A card the file lists without a title field keeps its
    // current label (files from before custom labels have no title field), but
    // an explicit empty title clears the override.
    const previous = new Map((currentLayout?.providers ?? []).map(provider => [provider.id, provider]));
    const merged = parsedLayout.providers.map(provider => {
        const saved = previous.get(provider.id);
        if (!saved)
            return provider;
        const next = {...provider};
        if (!listed.has(provider.id)) {
            next.gaugeColumns = normalizeLayoutColumns(saved.gaugeColumns, columns);
            if (Array.isArray(saved.order))
                next.order = [...saved.order];
            // The saved position was fitted to the old width.  Drop it so the
            // packer places the card by its restored shape instead of keeping
            // coordinates that may collide or leave gaps.
            delete next.col;
            delete next.row;
        }
        const imported = importedEntries.get(provider.id);
        const hasTitleField = Boolean(imported
            && Object.prototype.hasOwnProperty.call(imported, 'title'));
        if (!hasTitleField && saved.title)
            next.title = saved.title;
        return next;
    });
    const layout = packLayout({...parsedLayout, providers: merged}, metrics, {columns});
    return {layout, repacked: enabledIds.length - matched};
}

export function buildLayout(data = state.data) {
    if (!data)
        return null;
    // The popup width is the user's `layout-columns` maximum, whatever the
    // saved layout says or the cards need.
    const columns = normalizeLayoutColumns(data.settings['layout-columns']);
    const metrics = metricMap(data);
    const ids = enabledCardIds(data);
    return parseLayout(
        adaptSavedLayout(data.settings['popup-layout'] ?? '', {
            cardIds: ids, columns, metrics, legacyCardId: legacyCardIds(data),
        }),
        ids,
        metrics,
        {columns, gaugeColumns: columns},
    );
}

/**
 * Whether `id` is a known provider id or a per-workspace card id of the form
 * `<knownProviderId>:<suffix>` (see codexLayoutId / assignLayoutIds), the
 * cards of Codex workspaces.  Keep the suffix rules in sync with
 * validate_layout in settings_server.py.
 */
function isPersistableLayoutId(id, known) {
    if (typeof id !== 'string')
        return false;
    if (known.has(id))
        return true;
    const split = id.indexOf(':');
    return split > 0 && known.has(id.slice(0, split))
        && LAYOUT_ID_SUFFIX_PATTERN.test(id.slice(split + 1));
}

function parseSavedProviders(previousRaw) {
    try {
        const previous = typeof previousRaw === 'string' && previousRaw
            ? JSON.parse(previousRaw)
            : null;
        return Array.isArray(previous?.providers) ? previous.providers : [];
    } catch (_error) {
        return [];
    }
}

/** A saved entry reduced to id, gaugeColumns, order, title and in-range col/row. */
function sanitizeSavedEntry(entry, fallbackColumns) {
    const item = {id: entry.id};
    item.gaugeColumns = normalizeLayoutColumns(entry.gaugeColumns, fallbackColumns);
    item.order = Array.isArray(entry.order)
        ? entry.order.filter(label => typeof label === 'string')
        : [];
    const title = normalizeCardTitle(entry.title);
    if (title)
        item.title = title;
    // Columns are at most MAX_LAYOUT_COLUMNS wide; the server allows a col up
    // to 100.  Rows share the packer's MAX_LAYOUT_ROW.
    for (const [axis, max] of [['col', 100], ['row', MAX_LAYOUT_ROW]]) {
        if (Number.isInteger(entry[axis]) && entry[axis] >= 0 && entry[axis] <= max)
            item[axis] = entry[axis];
    }
    return item;
}

/**
 * The layout to persist: the editable view (enabled providers only) plus the
 * saved entries of known providers that are currently disabled.  Without
 * this, toggling a provider off and then editing the layout would drop its
 * card order, columns and position, and re-enabling it would start from the
 * default.  Entries for per-workspace cards (`codex:<workspace id>`) are kept
 * the same way: a workspace that is not selected is preserved like a disabled
 * provider.  The legacy bare `codex` entry belongs to `legacyCardId` (the
 * first remembered workspace): it is dropped once that card is in the view,
 * since adaptSavedLayout handed it over (it must never be saved under a
 * second id too), and kept untouched while that card is not in the view, so
 * the extension's migration still finds it.  Without a `legacyCardId` (no
 * workspace remembered) it is dropped once the view has any workspace card.
 * The popup parses the saved layout with its enabled ids, so extra entries
 * are ignored there until the provider is enabled again.
 *
 * Account cards (`go:<suffix>`) follow the same rules with `legacyCardId` and
 * `workspaceIds` given as `{provider: value}` maps (legacyCardIds,
 * cardWorkspaceIds); a single value is Codex's.
 *
 * Workspace entries do not live forever.  The remembered list is capped, so
 * ids rotate; without pruning `popup-layout` would grow until the server's
 * MAX_LAYOUT_PROVIDERS cap rejects every save.  With `workspaceIds` (the
 * remembered workspace ids, from workspaceOptions), a saved `codex:<suffix>`
 * entry is dropped unless it is the card of a remembered workspace (whether
 * slot) or is already in the view.  Known providers keep their entry, and an
 * empty or missing `workspaceIds` prunes nothing (nothing is remembered yet,
 * or the list could not be read).  For an account provider a missing (null)
 * list prunes nothing, but an empty list is the known saved list and prunes
 * every `<provider>:<suffix>` entry. Ambiguous title IDs are retained only
 * while their account titles remain configured.
 *
 * Pool card entries (`<provider>:<pool suffix>`, or the composed
 * `<provider>:<account>@<pool>` ids) follow the same rule with `poolIds`
 * (`{provider: [resolved layout ids]}`): an entry of a remembered pool is
 * kept while the provider is off the grid or split, including a hidden pool
 * (whose saved shape must survive), and a provider whose merged card is in
 * the view keeps none, so a merge really persists.  Finally the total never
 * exceeds MAX_SAVED_LAYOUT_ENTRIES: when over, the entries that match no
 * known provider and no remembered workspace go first, last saved first.
 */
export function mergeDisabledProviders(
    view, previousRaw, knownIds, legacyCardId = null, workspaceIds = null,
    ambiguousAccountIds = null, poolIds = null,
) {
    if (!view)
        return view;
    const known = new Set(knownIds ?? []);
    const present = new Set(view.providers.map(provider => provider.id));
    const legacy = legacyCardMap(legacyCardId);
    // Bare provider entries that a card in the view has taken over.
    const bareConsumed = new Set(Object.entries(legacy)
        .filter(([providerId, cardId]) => (cardId
            ? present.has(cardId)
            : view.providers.some(provider => provider.id.startsWith(`${providerId}:`))))
        .map(([providerId]) => providerId));
    // Both id schemes: the plain `<provider>:<sanitised id>` the page uses
    // for Codex cards and assignLayoutIds' collision-resolved ids the popup
    // saves under.
    const remembered = new Map();
    const workspaceMap = workspaceIdMap(workspaceIds);
    const ambiguousMap = ambiguousAccountIds && typeof ambiguousAccountIds === 'object'
        ? ambiguousAccountIds : {};
    const rememberedProviders = new Set([
        ...Object.keys(workspaceMap), ...Object.keys(ambiguousMap),
    ]);
    for (const providerId of rememberedProviders) {
        const ids = workspaceMap[providerId];
        const ambiguous = Array.isArray(ambiguousMap[providerId])
            ? ambiguousMap[providerId] : [];
        // An empty Codex list means "nothing remembered yet"; an empty
        // account list is the known saved list, so it prunes every entry.
        if ((!Array.isArray(ids) || (providerId === 'codex' && !ids.length))
            && !ambiguous.length)
            continue;
        const knownWorkspaces = Array.isArray(ids) ? ids : [];
        remembered.set(providerId, new Set([
            ...knownWorkspaces.map(id => `${providerId}:${sanitizeLayoutSuffix(id)}`),
            ...accountLayoutIds(providerId, knownWorkspaces),
            ...ambiguous,
        ]));
    }
    // Quota pool cards survive like workspace cards: a pool the popup no
    // longer reports is pruned once the ok payload that dropped it is
    // remembered, an empty list means "no pools any more" and prunes every
    // entry of that provider, and a provider the map does not know prunes
    // nothing.  The ids are the shared poolCardIds ids, so a collision-
    // resolved or composed id is kept exactly as it was saved.
    //
    // A provider whose merged card is in the view is NOT split: its previous
    // pool entries are dropped here.  Without this, merging would not
    // persist (the retained entries would make poolSplitKeys split it again
    // on reload).  Hidden pools keep their entries, because they are still
    // remembered pools and their saved shape returns when they are shown.
    for (const [providerId, ids] of Object.entries(poolIdMap(poolIds))) {
        if (!Array.isArray(ids))
            continue;
        const set = remembered.get(providerId) ?? new Set();
        // A merged provider keeps no pool entries: the empty set prunes them.
        // That is a bare provider card (`gemini`), or, for a provider with
        // accounts, any of its non-pool cards (`go:<account>`), which is what
        // its merged layout holds.
        const poolIds = new Set(ids.map(String));
        const merged = present.has(providerId)
            || [...present].some(id => cardProviderId(id) === providerId && !poolIds.has(id));
        if (!merged) {
            for (const id of ids)
                set.add(String(id));
        }
        remembered.set(providerId, set);
    }
    const rememberedFor = id => remembered.get(cardProviderId(id)) ?? null;
    // A card the page still has a reason to keep: a known provider (even a
    // disabled one) or a remembered workspace or account.
    const wanted = id => known.has(id) || (rememberedFor(id)?.has(id) ?? false);
    const kept = [];
    for (const entry of parseSavedProviders(previousRaw)) {
        if (!entry || typeof entry.id !== 'string' || !isPersistableLayoutId(entry.id, known)
            || present.has(entry.id) || bareConsumed.has(entry.id))
            continue;
        const ids = entry.id.includes(':') ? rememberedFor(entry.id) : null;
        if (ids && !ids.has(entry.id))
            continue;
        present.add(entry.id);
        kept.push(sanitizeSavedEntry(entry, view.columns));
    }
    let result = kept;
    const room = Math.max(0, MAX_SAVED_LAYOUT_ENTRIES - view.providers.length);
    if (kept.length > room) {
        // Unwanted entries first, then (only if still over) wanted ones; both
        // from the end of the saved list, so the earliest slots survive.
        let excess = kept.length - room;
        const drop = new Set();
        for (const wantedPass of [false, true]) {
            for (let index = kept.length - 1; index >= 0 && excess > 0; index--) {
                if (wanted(kept[index].id) === wantedPass && !drop.has(index)) {
                    drop.add(index);
                    excess -= 1;
                }
            }
        }
        result = kept.filter((_entry, index) => !drop.has(index));
    }
    return result.length ? {...view, providers: [...view.providers, ...result]} : view;
}

/**
 * `layout` with a card for `providerId` appended (not yet placed on the
 * grid), for adding a provider from the tray.  When the saved layout still
 * holds an entry for it (kept by mergeDisabledProviders while the provider
 * was off), that entry seeds the card: its gauge columns and gauge order
 * survive (reconciled against `metrics`: vanished labels dropped, new ones
 * appended; an empty or unknown metric list keeps the saved order as-is), and
 * its col/row stay as a placement hint only when they still fit inside the
 * grid.  Otherwise packLayout/placeProvider put the card in the first free
 * slot.  With nothing saved the card gets the defaults.  A layout that
 * already has the provider is returned unchanged.  `legacyCardId` (see
 * legacyCodexCardId, or a `{provider: cardId}` map from legacyCardIds) is the
 * card that falls back to the legacy bare provider entry when it has none of
 * its own, as adaptSavedLayout does.
 */
export function addProviderEntry(
    layout, providerId, previousRaw, metrics = new Map(), knownIds = null, legacyCardId = null,
) {
    if (layout.providers.some(provider => provider.id === providerId))
        return layout;
    const columns = normalizeLayoutColumns(layout.columns);
    const available = metrics.has(providerId) ? metrics.get(providerId) : null;
    const known = knownIds ? new Set(knownIds) : null;
    const savedEntries = parseSavedProviders(previousRaw);
    const usable = !known || isPersistableLayoutId(providerId, known);
    const owner = cardProviderId(providerId);
    const saved = usable
        ? savedEntries.find(entry => entry && entry.id === providerId)
            ?? (providerId !== owner && providerId === legacyCardMap(legacyCardId)[owner]
                ? savedEntries.find(entry => entry && entry.id === owner)
                : undefined)
        : undefined;
    let entry;
    if (saved) {
        entry = {...sanitizeSavedEntry(saved, columns), id: providerId};
        entry.order = normalizeMetricOrder(entry.order, Array.isArray(available) ? available : []);
        const hasHint = 'col' in entry && 'row' in entry;
        if (hasHint) {
            const span = providerGridSpan(entry, available, columns);
            if (entry.col + span.w > columns)
                delete entry.col;
        }
        if (!hasHint || !('col' in entry)) {
            delete entry.col;
            delete entry.row;
        }
    } else {
        entry = {id: providerId, gaugeColumns: columns, order: Array.isArray(available) ? available : []};
    }
    return {...layout, providers: [...layout.providers, entry]};
}

/**
 * `layout` with provider `providerId` split into one card per remembered
 * pool (the tray's split action).  Every current card of the provider (the
 * merged card, or pool cards of an earlier split) is removed and each pool
 * card is appended by addProviderEntry, so a saved entry for that pool seeds
 * its gauge shape and the pool's own gauges (metricMap) seed a fresh one.
 * Positions are dropped: the packer places the new cards.
 *
 * Returns `{layout, cardIds}` with the pool cards in remembered pool order;
 * `cardIds` is empty (and the layout unchanged) when the provider has no
 * remembered pools, so a provider the backend has not reported pools for
 * cannot be split.
 */
export function splitProviderIntoPools(layout, providerId, data = state.data) {
    // Splitting shows every remembered pool again, but hidden ACCOUNTS stay
    // hidden: their pool cards would never render in the popup, so they must
    // not appear in the editor either (same rule as shownPoolCards).
    const cards = poolCards(providerId, data)
        .filter(card => poolCardAccountShown(card, data));
    if (!cards.length || !layout)
        return {layout, cardIds: []};
    const stripped = {
        ...layout,
        providers: (layout?.providers ?? [])
            .filter(provider => cardProviderId(provider.id) !== providerId),
    };
    const metrics = metricMap(data);
    const knownIds = data?.providers?.map(provider => provider.id) ?? null;
    const previousRaw = data?.settings?.['popup-layout'] ?? '';
    const legacy = legacyCardIds(data);
    let next = stripped;
    const cardIds = [];
    for (const card of cards) {
        if (cardIds.includes(card.id))
            continue;
        cardIds.push(card.id);
        next = addProviderEntry(next, card.id, previousRaw, metrics, knownIds, legacy);
    }
    return {layout: next, cardIds};
}

// The saved entry of `id` in the `popup-layout` JSON, or null.  Used to tell a
// legitimately saved merged card from a fresh one, so merging never rebuilds
// over a saved order and width.
function savedProviderEntry(raw, id) {
    try {
        const parsed = typeof raw === 'string' && raw ? JSON.parse(raw) : null;
        const entries = Array.isArray(parsed?.providers) ? parsed.providers : [];
        return entries.find(entry => entry && typeof entry === 'object' && entry.id === id) ?? null;
    } catch (_error) {
        return null;
    }
}

/**
 * `layout` with every pool card of `providerId` removed and the provider's
 * merged card added back (the tray's merge action).  addProviderEntry seeds
 * the merged card from the saved bare entry that the layout still holds, so
 * its gauge order and width return; only when no such entry exists (the last
 * persist pruned it while the provider was split) is the shape rebuilt from
 * the pool cards' orders and the first pool card's width.
 * Returns `{layout, cardId}` with the bare card id.
 */
export function mergeProviderPools(layout, providerId, data = state.data) {
    if (!layout)
        return {layout, cardId: null};
    const removed = (layout?.providers ?? [])
        .filter(provider => cardProviderId(provider.id) === providerId);
    const stripped = {
        ...layout,
        providers: (layout?.providers ?? [])
            .filter(provider => cardProviderId(provider.id) !== providerId),
    };
    const metrics = metricMap(data);
    const previousRaw = data?.settings?.['popup-layout'] ?? '';
    const next = addProviderEntry(
        stripped, providerId, previousRaw, metrics,
        data?.providers?.map(provider => provider.id) ?? null, legacyCardIds(data));
    const merged = next.providers.find(provider => provider.id === providerId);
    const available = metrics.get(providerId);
    if (!savedProviderEntry(previousRaw, providerId) && removed.length
        && merged && Array.isArray(available)) {
        // No saved merged card survived the split: rebuild its gauge order and
        // width from the pool cards, in card order.
        merged.order = normalizeMetricOrder(
            removed.flatMap(provider => provider.order ?? []), available);
        const width = removed.find(provider => Number.isInteger(provider.gaugeColumns))?.gaugeColumns;
        if (width !== undefined)
            merged.gaugeColumns = normalizeLayoutColumns(
                width, normalizeLayoutColumns(layout.columns));
    }
    return {
        layout: {...next, providers: next.providers.map(provider =>
            provider.id === providerId ? (merged ?? provider) : provider)},
        cardId: providerId,
    };
}

/**
 * `layout` with the card(s) of one pool restored (the tray's show action).
 * Removing every pool card turns the provider off, so showing a pool has to
 * bring the provider back with that pool's card instead of only editing
 * `hidden-pools`.  `workspace` narrows the restore to one account's card.
 * Returns `{layout, cardIds}`; `cardIds` lists the restored card ids (the
 * merged provider card when the provider has no pool card to restore).
 */
export function showPoolCards(layout, key, pool, data = state.data, workspace = '') {
    if (!layout)
        return {layout, cardIds: []};
    const cards = poolCards(key, data).filter(card =>
        card.pool === pool
        && (!workspace || card.workspaceId === workspace)
        && poolCardAccountShown(card, data));
    const knownIds = data?.providers?.map(provider => provider.id) ?? null;
    const previousRaw = data?.settings?.['popup-layout'] ?? '';
    const metrics = metricMap(data);
    const legacy = legacyCardIds(data);
    let next = layout;
    const cardIds = [];
    const restore = id => {
        if (next.providers.some(provider => provider.id === id))
            return;
        next = addProviderEntry(next, id, previousRaw, metrics, knownIds, legacy);
        cardIds.push(id);
    };
    for (const card of cards)
        restore(card.id);
    if (!cards.length && !workspace)
        // No pool card exists for it: bring the merged provider back so it is
        // not left disabled.  A scoped request names one account's card, so a
        // vanished pair restores nothing instead of the bare provider.
        restore(key);
    return {layout: next, cardIds};
}

/** `hidden-pools` with every entry of provider `key` removed (a split or a
 * merge shows every pool again).  Returns `entries` when nothing matched. */
export function hiddenPoolsClearedFor(key, entries) {
    const list = parseHiddenPoolEntries(entries);
    if (!list.some(entry => entry.key === key))
        return entries;
    return list
        .filter(entry => entry.key !== key)
        .map(entry => hiddenPoolEntry(entry.key, entry.pool, entry.workspace ?? ''));
}

export function hydrate(data) {
    state.data = data;
    state.settings = {...data.settings};
    // Forget hidden pool entries of pools the backend no longer reports, so
    // the list does not grow when a pool disappears (the layout entries are
    // pruned by mergeDisabledProviders).
    const remembered = {};
    const scoped = {};
    for (const option of poolOptionsList({settings: state.settings})) {
        (remembered[option.key] ??= []).push(option.pool);
        if (!option.workspace)
            continue;
        (scoped[option.key] ??= {});
        (scoped[option.key][option.workspace] ??= []).push(option.pool);
    }
    const saved = state.settings['hidden-pools'] ?? [];
    const pruned = prunedHiddenPools(saved, remembered, scoped);
    if (!sameValue(pruned, saved))
        state.settings['hidden-pools'] = pruned;
    previews = {};
    committed = structuredClone(state.settings);
    // Keep the state object and the render model pointing at one settings
    // map; buildLayout()/enabledProviderIds() read through state.data.
    state.data.settings = state.settings;
    state.layout = buildLayout(data);
    state.error = null;
    state.configError = typeof data.configError === 'string' ? data.configError : null;
}

const MAX_LOAD_ATTEMPTS = 3;

// Settings that still use the title-based account ids from before #45.  The
// current ids are key fingerprints, so the saved layout entries, hidden
// entries and top-bar pins are renamed to the ids of the accounts the server
// reports.  Returns the changed keys, or null when nothing needs a write.
function accountTitleIdChanges(data) {
    const accounts = Array.isArray(data?.goAccounts) ? data.goAccounts : [];
    if (!accounts.length)
        return null;
    const settings = data.settings ?? {};
    const savedLayout = settings['popup-layout'];
    const layout = migrateAccountTitleLayoutJson(savedLayout, 'go', accounts);
    const savedHidden = settings['hidden-accounts'];
    const hidden = migrateAccountTitleHiddenEntries('go', accounts, savedHidden ?? []);
    const savedPins = settings['topbar-metrics'];
    const pins = migrateAccountTitleTopbarPins('go', accounts, savedPins ?? []);
    const changes = {};
    if (layout !== savedLayout)
        changes.layout = layout;
    if (!sameValue(hidden, savedHidden ?? []))
        changes.hidden = hidden;
    if (!sameValue(pins, savedPins ?? []))
        changes.pins = pins;
    return Object.keys(changes).length ? changes : null;
}

// Persist a one-time account-id migration.  `popup-layout` is only accepted by
// the layout endpoint (POST /api/layout), which takes the layout object plus
// the settings it may carry next to it (hidden-accounts here); the plain
// settings endpoint rejects it as extension-owned.  Top-bar pins live in a
// user-facing key, so they go through the settings endpoint.
async function persistAccountIdChanges(changes) {
    const previous = {
        'popup-layout': state.settings['popup-layout'],
        'hidden-accounts': state.settings['hidden-accounts'],
        'topbar-metrics': state.settings['topbar-metrics'],
    };
    const applied = {};
    if (changes.layout !== undefined) {
        state.settings['popup-layout'] = changes.layout;
        applied['popup-layout'] = changes.layout;
    }
    if (changes.hidden !== undefined) {
        state.settings['hidden-accounts'] = changes.hidden;
        applied['hidden-accounts'] = changes.hidden;
    }
    if (changes.pins !== undefined) {
        state.settings['topbar-metrics'] = changes.pins;
        applied['topbar-metrics'] = changes.pins;
    }
    state.layout = buildLayout();
    setSaving(1);
    let succeeded = false;
    try {
        await enqueue(async () => {
            let unmirrored = null;
            const errors = [];
            const rollback = (keys, error) => {
                for (const key of keys) {
                    if (!sameValue(state.settings[key], applied[key]))
                        continue;
                    state.settings[key] = previous[key];
                }
                errors.push(error);
                needsReload = true;
            };
            const markApplied = keys => {
                for (const key of keys)
                    committed[key] = structuredClone(applied[key]);
            };
            const write = async (keys, operation) => {
                try {
                    await operation();
                    markApplied(keys);
                } catch (error) {
                    // The server returns this error after it applies the
                    // setting to GSettings. Keep that value and report only
                    // the failed config.toml mirror.
                    if (isConfigNotPersisted(error)) {
                        unmirrored ??= error;
                        markApplied(keys);
                    } else {
                        rollback(keys, error);
                    }
                }
            };

            if (changes.layout !== undefined) {
                const keys = ['popup-layout'];
                const layoutSettings = {};
                if (changes.hidden !== undefined) {
                    keys.push('hidden-accounts');
                    layoutSettings['hidden-accounts'] = changes.hidden;
                }
                await write(keys, () => api.layout(JSON.parse(changes.layout), layoutSettings));
            } else if (changes.hidden !== undefined) {
                await write(['hidden-accounts'], () =>
                    api.setting('hidden-accounts', changes.hidden));
            }
            if (changes.pins !== undefined) {
                await write(['topbar-metrics'], () =>
                    api.setting('topbar-metrics', changes.pins));
            }

            if (unmirrored)
                noteConfigNotPersisted(unmirrored);
            if (errors.length) {
                state.layout = buildLayout();
                for (const error of errors) {
                    showToast(error.message, true);
                    emit('save-error', {error});
                }
                // One event after state.layout is rebuilt, so a synchronous
                // render sees the rolled-back settings (as saveChange does).
                emit('rollback', {});
            } else {
                succeeded = !unmirrored;
            }
        });
    } catch (_error) {
        return;
    } finally {
        setSaving(-1, succeeded);
    }
}

// Fetch a server snapshot that cannot predate a queued write: wait for the
// queue to drain first, and fetch again when a write started during the
// request (the snapshot may miss it).  Returns null when edits keep arriving
// for MAX_LOAD_ATTEMPTS fetches; the local state is the newer one then.
async function fetchSettledState() {
    for (let attempt = 0; attempt < MAX_LOAD_ATTEMPTS; attempt++) {
        while (pending > 0)
            await queue;
        const epoch = editEpoch;
        const data = await api.state();
        if (pending === 0 && epoch === editEpoch)
            return data;
        // Nothing to keep yet (first load): any snapshot beats none.
        if (state.data === null)
            return data;
    }
    return null;
}

export async function loadState() {
    state.loading = true;
    emit('loading', {loading: true});
    try {
        const data = await fetchSettledState();
        const migrated = data === null ? null : accountTitleIdChanges(data);
        if (data !== null)
            hydrate(data);
        // Persist the one-time id migration through the endpoint each key
        // actually accepts (layout through /api/layout, pins through
        // /api/settings); a rejected write rolls back and reloads like any
        // other setting.  The ids are fingerprints after this, so later title
        // changes write none.
        if (migrated)
            await persistAccountIdChanges(migrated);
        emit('reload', {});
    } catch (error) {
        state.error = error.message;
        emit('reload', {error});
        throw error;
    } finally {
        state.loading = false;
        emit('loading', {loading: false});
    }
}

export async function refreshState() {
    await loadState();
}

// Settings that feed buildLayout(); changing one re-derives state.layout.
const LAYOUT_SETTING_KEYS = new Set([
    'popup-layout', 'layout-columns', 'layout-gap', 'layout-padding',
    'layout-gauge-spacing', 'providers', 'codex-workspaces', 'hidden-accounts', 'hidden-pools',
    'provider-order', 'hidden-metrics', 'override-providers', 'use-cli-config',
]);

/**
 * Optimistic single-key save.  `saveSetting` owns the optimistic update: it
 * applies the value locally right away, queues the request, and on failure
 * rolls back to the last server-confirmed value (unless a newer edit of the
 * same key replaced it), re-renders and shows an error.  Callers should not
 * write `state.settings[key]` themselves before calling it.
 */
export function saveSetting(key, value) {
    // The value is now the saved one; the transient preview has done its job.
    delete previews[key];
    state.settings[key] = value;
    if (LAYOUT_SETTING_KEYS.has(key))
        state.layout = buildLayout();
    setSaving(1);
    return enqueue(async () => {
        let succeeded = false;
        try {
            let response;
            try {
                response = await api.setting(key, value);
                succeeded = true;
            } catch (error) {
                // dconf has the value; only config.toml is stale.  Keep it.
                if (!isConfigNotPersisted(error))
                    throw error;
                response = {value};
                noteConfigNotPersisted(error);
            }
            committed[key] = response.value;
            if (sameValue(state.settings[key], value))
                state.settings[key] = response.value;
            return response.value;
        } catch (error) {
            if (sameValue(state.settings[key], value)) {
                // No committed value means the key was never saved: remove it
                // again (like rollbackApplied) instead of storing undefined.
                if (key in committed)
                    state.settings[key] = committed[key];
                else
                    delete state.settings[key];
                if (LAYOUT_SETTING_KEYS.has(key))
                    state.layout = buildLayout();
            }
            needsReload = true;
            showToast(error.message, true);
            emit('save-error', {key, error});
            emit('rollback', {key});
            throw error;
        } finally {
            setSaving(-1, succeeded);
        }
    });
}

/**
 * Toggle one Codex workspace on the Providers page.  The new selection is
 * derived from the current `codex-workspaces` at call time, never from a value
 * captured at render time: saveSetting applies its value locally right away,
 * so a second toggle made before the first request finishes builds on the
 * first one instead of undoing it.  Returns null when the toggle would leave
 * no workspace visible (nothing is saved); otherwise the saveSetting promise,
 * which callers should catch.
 */
export function toggleWorkspace(workspaceId, active) {
    const available = workspaceOptions(state.data).map(option => option.id);
    const configured = state.settings['codex-workspaces'] ?? [];
    const next = selectionAfterWorkspaceToggle(available, configured, workspaceId, active);
    return next === null ? null : saveSetting('codex-workspaces', next);
}

/**
 * Show or hide one saved account card of `providerId` (`hidden-accounts`) on
 * the Providers page.  Like toggleWorkspace, the new list is derived from the
 * current setting at call time.  Returns null when the toggle would hide the
 * last shown account (nothing is saved); otherwise the saveSetting promise,
 * which callers should catch.
 */
export function toggleAccount(providerId, workspaceId, active) {
    const ids = accountOptions(providerId, state.data).map(option => option.id);
    const configured = state.settings['hidden-accounts'] ?? [];
    const next = hiddenAccountsAfterToggle(providerId, ids, configured, workspaceId, active);
    return next === null ? null : saveSetting('hidden-accounts', next);
}

/**
 * Set the popup's maximum width (`layout-columns`).  A saved layout is
 * repacked for the new width and written in the same request, since the popup
 * prefers the column count stored in the layout over the setting; without a
 * saved layout only the setting is written.  Resolves like saveChange or
 * saveSetting, so callers should catch.
 */
export function saveLayoutColumns(value) {
    const current = normalizeLayoutColumns(state.settings['layout-columns']);
    const columns = normalizeLayoutColumns(value, current);
    const saved = state.settings['popup-layout'];
    if (typeof saved === 'string' && saved && state.layout) {
        return saveChange({
            settings: {'layout-columns': columns},
            layout: fitLayoutToColumns(state.layout, metricMap(), columns),
        });
    }
    return saveSetting('layout-columns', columns);
}

function persistedLayout(layout, previousRaw) {
    return mergeDisabledProviders(
        layout, previousRaw, state.data?.providers.map(provider => provider.id),
        legacyCardIds(), cardWorkspaceIds(), {
            // Only Go had title-based account ids before #45, so only Go needs
            // the ambiguous-id guard.  Claude ids are fingerprints from day
            // one and every account id is covered by cardWorkspaceIds.
            go: ambiguousLegacyAccountLayoutIds('go', state.data?.goAccounts ?? []),
        }, poolCardIdsMap());
}

// Resolved pool card ids per provider (`{gemini: ['gemini:Gemini', ...]}`),
// the pruning list of mergeDisabledProviders for pool card entries.
function poolCardIdsMap(data = state.data) {
    const map = {};
    for (const option of poolOptionsList(data)) {
        if (!(option.key in map))
            map[option.key] = poolCards(option.key, data).map(card => card.id);
    }
    return map;
}

// Settings POST /api/layout applies together with the layout in one
// all-or-nothing write, sent under the same key names.  The layout editor's
// hide/show/undo actions change `hidden-metrics`, `codex-workspaces` and
// `hidden-accounts` along with the layout, so they travel in that request
// too.  Anything else goes through /api/settings first.
const LAYOUT_BATCH_KEYS = new Set([
    'provider-order', 'providers', 'override-providers',
    'hidden-metrics', 'codex-workspaces', 'hidden-accounts', 'hidden-pools',
    'layout-columns', 'layout-gap', 'layout-padding', 'layout-gauge-spacing',
]);

/**
 * Apply several settings and a layout as one user action.  Local state is
 * updated first so the editor can re-render immediately; requests then run
 * in the queue.  With a layout, every setting the layout endpoint supports
 * travels inside that single request (one atomic write, one popup refresh);
 * other settings are posted before it.  Without a layout, several changed
 * keys travel in one atomic /api/settings/batch request (a single key uses
 * /api/settings).  On failure unsaved values are rolled
 * back to the last confirmed ones (unless a newer edit replaced them) and the
 * page re-reads the server state once the queue has drained.  Never rejects;
 * resolves to success.
 */
export async function saveChange({settings = {}, layout = null} = {}) {
    const changed = Object.entries(settings).filter(([key, value]) =>
        !sameValue(state.settings[key], value));
    // Every key this call writes into local state, with the value it wrote.
    const applied = {};
    for (const key of Object.keys(settings))
        delete previews[key];
    for (const [key, value] of changed) {
        state.settings[key] = value;
        applied[key] = value;
    }
    const previousRaw = state.settings['popup-layout'];
    if (layout) {
        state.settings['popup-layout'] = layoutToJson(layout);
        state.settings['layout-columns'] = layout.columns;
    }
    state.layout = buildLayout();
    const finalLayout = state.layout;
    let persisted = null;
    if (layout) {
        persisted = persistedLayout(finalLayout, previousRaw);
        state.settings['popup-layout'] = layoutToJson(persisted);
        state.settings['layout-columns'] = finalLayout.columns;
        applied['popup-layout'] = state.settings['popup-layout'];
        applied['layout-columns'] = finalLayout.columns;
    }
    const batched = {};
    const separate = [];
    for (const [key, value] of changed) {
        if (persisted && LAYOUT_BATCH_KEYS.has(key))
            batched[key] = value;
        else
            separate.push([key, value]);
    }
    if (persisted)
        batched['layout-columns'] = finalLayout.columns;
    setSaving(1);
    try {
        return await enqueue(async () => {
            let succeeded = false;
            let completed = false;
            try {
                // A config_not_persisted answer means the write did apply, so
                // the remaining requests still run and nothing is rolled back.
                let unmirrored = null;
                const tolerate = async call => {
                    try {
                        await call();
                    } catch (error) {
                        if (!isConfigNotPersisted(error))
                            throw error;
                        unmirrored = error;
                    }
                };
                if (!persisted && separate.length > 1) {
                    // One user action that changes several keys (e.g. the
                    // provider source switch) is one atomic request, so the
                    // extension never refreshes from a half-applied selection
                    // and a failure leaves none of the keys committed.
                    await tolerate(() => api.settingsBatch(Object.fromEntries(separate)));
                    for (const [key, value] of separate)
                        committed[key] = value;
                } else {
                    for (const [key, value] of separate) {
                        await tolerate(() => api.setting(key, value));
                        committed[key] = value;
                    }
                }
                if (persisted) {
                    await tolerate(() => api.layout(persisted, batched));
                    committed['popup-layout'] = applied['popup-layout'];
                    for (const [key, value] of Object.entries(batched))
                        committed[key] = value;
                }
                if (unmirrored)
                    noteConfigNotPersisted(unmirrored);
                else
                    succeeded = true;
                completed = true;
            } catch (error) {
                rollbackApplied(applied);
                needsReload = true;
                showToast(error.message, true);
                emit('save-error', {error});
                emit('rollback', {});
            } finally {
                setSaving(-1, succeeded);
            }
            return completed;
        });
    } catch (_error) {
        return false;
    }
}

// Restore the last server-confirmed value of every key this failed save wrote,
// unless a newer edit has since replaced it.
function rollbackApplied(applied) {
    for (const [key, value] of Object.entries(applied)) {
        if (!sameValue(state.settings[key], value) || sameValue(committed[key], value))
            continue;
        if (key in committed)
            state.settings[key] = structuredClone(committed[key]);
        else
            delete state.settings[key];
    }
    state.layout = buildLayout();
}

/**
 * Save one provider secret.  Like every settings write this goes through the
 * queue, so `pending` and `editEpoch` cover it: a /api/state read that started
 * before the secret was written must not be applied over the result.
 */
export async function saveSecret(provider, key, value) {
    setSaving(1);
    let succeeded = false;
    try {
        return await enqueue(async () => {
            const response = await api.secret(provider, key, value);
            state.data.secrets[provider] = response.configured;
            succeeded = true;
            return response.configured;
        });
    } catch (error) {
        showToast(error.message, true);
        throw error;
    } finally {
        setSaving(-1, succeeded);
    }
}

/**
 * Replace the saved account list of `providerId` (keys are never returned).
 * Queued with the settings writes for the same reason as saveSecret: a
 * /api/state read that started before this save may carry the old list, and
 * it must not hydrate over the saved one (issue #49).
 */
async function saveAccounts(providerId, apiCall, accounts, expected = null) {
    setSaving(1);
    let succeeded = false;
    try {
        return await enqueue(async () => {
            const response = await apiCall(accounts, expected);
            const saved = response[providerId === 'zen' ? 'workspaces' : 'accounts'];
            const fields = ACCOUNT_STATE_FIELDS[providerId];
            const wasUnreadable = Boolean(state.data?.[fields.error]);
            // The accounts before the save, or null when the account file was
            // unreadable.
            const previousIds = wasUnreadable ? null
                : (state.data?.[fields.accounts] ?? [])
                    .map(account => account.workspaceId).filter(Boolean);
            state.data[fields.accounts] = saved;
            state.data[fields.error] = null;
            if (Array.isArray(saved) && response.errors?.length) {
                Object.defineProperty(saved, 'errors', {
                    value: response.errors,
                    enumerable: false,
                });
            }
            // The account list decides which of the provider's cards exist.
            state.layout = buildLayout();
            // Forget hidden entries of accounts that are gone (see
            // prunedHiddenAccounts).  The entries are first pruned against the
            // accounts before the save: entries that already showed every
            // account (the file changed outside this page, or a failed write)
            // must not hide an account that was shown when one is added or
            // renamed.  saveSetting reports its own failure.
            const configured = state.settings['hidden-accounts'] ?? [];
            const current = wasUnreadable ? configured
                : prunedHiddenAccounts(providerId, previousIds, configured);
            const ids = (saved ?? []).map(account => account.workspaceId).filter(Boolean);
            const pruned = prunedHiddenAccounts(providerId, ids, current);
            if (!sameValue(pruned, configured))
                saveSetting('hidden-accounts', pruned).catch(() => {});
            // The popup can still report pools from before the account edit.
            // Keep unscoped entries for agy and other providers' preferences.
            if (providerId === 'gemini') {
                const pools = state.settings['hidden-pools'] ?? [];
                const kept = pools.filter(raw => {
                    const entry = parseHiddenPoolEntries([raw])[0];
                    return entry?.key !== providerId || !entry.workspace || ids.includes(entry.workspace);
                });
                if (kept.length !== pools.length)
                    saveSetting('hidden-pools', kept).catch(() => {});
            }
            succeeded = true;
            return saved;
        });
    } catch (error) {
        showToast(error.message, true);
        throw error;
    } finally {
        setSaving(-1, succeeded);
    }
}

/** Replace the saved OpenCode Go account list (see saveAccounts). */
export async function saveGoAccounts(accounts, expected = null) {
    return saveAccounts('go', api.goAccounts, accounts, expected);
}

/** Replace the saved Claude CLI config directory list (see saveAccounts). */
export async function saveClaudeAccounts(accounts, expected = null) {
    return saveAccounts('claude', api.claudeAccounts, accounts, expected);
}

/** Replace the saved Zen workspace list in zen.conf (see saveAccounts). */
export async function saveZenWorkspaces(workspaces, expected = null) {
    return saveAccounts('zen', api.zenWorkspaces, workspaces, expected);
}

/** Replace the saved Codex CLI config directory list (see saveAccounts). */
export async function saveCodexAccounts(accounts, expected = null) {
    return saveAccounts('codex', api.codexAccounts, accounts, expected);
}

/** Replace the saved Gemini refresh tokens and titles in gemini.conf. */
export async function saveGeminiAccounts(accounts, expected = null) {
    return saveAccounts('gemini', api.geminiAccounts, accounts, expected);
}

function applyCliSignInAccounts(provider, response) {
    const accounts = response?.accounts
        ?? (provider === 'claude' ? response?.claudeAccounts : response?.codexAccounts);
    if (!Array.isArray(accounts))
        return;
    const field = provider === 'claude' ? 'claudeAccounts' : 'codexAccounts';
    state.data[field] = accounts;
    try {
        state.layout = buildLayout();
    } catch (_error) {
        // A partial test state may not carry layout settings yet.
    }
}

function cliSignInSignature(signIn) {
    if (!signIn || typeof signIn !== 'object')
        return JSON.stringify(signIn ?? null);
    const copy = {...signIn};
    delete copy.expiresIn;
    // CLI output diagnostics do not affect the visible sign-in controls. In
    // particular, later prompt lines must not replace an input the user is
    // still filling in.
    delete copy.message;
    return JSON.stringify(copy);
}

/** Start or cancel one official CLI sign-in and remember its state. */
export async function startCliSignIn(provider, options = {}) {
    setSaving(1);
    let succeeded = false;
    try {
        const response = await enqueue(async () => {
            const result = await api.cliSignIn(provider, {action: 'start', ...options});
            applyCliSignInAccounts(provider, result);
            state.data.cliSignIns = {...(state.data.cliSignIns ?? {}), ...(result.signIns ?? {})};
            return result;
        });
        succeeded = true;
        emit('cli-signin', {provider, state: response.signIn, changed: true});
        return response.signIn;
    } catch (error) {
        showToast(error.message, true);
        throw error;
    } finally {
        setSaving(-1, succeeded);
    }
}

export async function cancelCliSignIn(provider) {
    const result = await api.cliSignIn(provider, {action: 'cancel'});
    applyCliSignInAccounts(provider, result);
    state.data.cliSignIns = {...(state.data.cliSignIns ?? {}), ...(result.signIns ?? {})};
    emit('cli-signin', {provider, state: result.signIn, changed: true});
    return result.signIn;
}

export async function submitCliSignInCode(provider, code) {
    const result = await api.cliSignIn(provider, {action: 'code', code});
    applyCliSignInAccounts(provider, result);
    state.data.cliSignIns = {...(state.data.cliSignIns ?? {}), ...(result.signIns ?? {})};
    emit('cli-signin', {provider, state: result.signIn, changed: true});
    return result.signIn;
}

export async function refreshCliSignIn(provider) {
    const previous = state.data.cliSignIns?.[provider] ?? null;
    const result = await api.cliSignIn(provider, {action: 'status'});
    applyCliSignInAccounts(provider, result);
    state.data.cliSignIns = {...(state.data.cliSignIns ?? {}), ...(result.signIns ?? {})};
    const next = state.data.cliSignIns?.[provider] ?? result.signIn ?? null;
    const changed = cliSignInSignature(previous) !== cliSignInSignature(next);
    emit(changed ? 'cli-signin' : 'cli-signin-countdown', {
        provider,
        state: next,
        changed,
    });
    return result.signIn;
}

/** Save the Gemini plan and user labels (agy does not report them). */
export async function saveGeminiLabels(labels) {
    setSaving(1);
    let succeeded = false;
    try {
        return await enqueue(async () => {
            const response = await api.geminiLabels(labels);
            state.data.geminiLabels = response.labels;
            succeeded = true;
            return response.labels;
        });
    } catch (error) {
        showToast(error.message, true);
        throw error;
    } finally {
        setSaving(-1, succeeded);
    }
}

export async function stopServer() {
    try {
        await api.stop();
        document.getElementById('server-dot')?.classList.add('bad');
        document.getElementById('server-state').textContent = 'Server stopped';
        showToast('Settings server stopped.');
    } catch (error) {
        showToast(error.message, true);
    }
}

export function providerById(id) {
    return state.data?.providers.find(provider => provider.id === id) ?? null;
}

export function providerTitle(id) {
    return providerById(id)?.title ?? id;
}

