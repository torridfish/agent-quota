/**
 * The workspace ids a selection actually shows.  `rememberedIds` is the
 * remembered workspace list (`codex-workspace-options`), NOT the workspaces
 * that answered this cycle: a selected workspace whose fetch failed is still
 * remembered and must stay selected.  `configuredIds` is the saved
 * `codex-workspaces` list: empty means every remembered workspace, and a list
 * that matches no remembered workspace (only stale ids) also means every
 * remembered one, so Codex never ends up enabled with nothing to show.  A
 * list that matches some shows only those.  The popup, the status filter and
 * the settings page all use this one rule.
 */
export function effectiveWorkspaceIds(rememberedIds, configuredIds) {
    const remembered = [...new Set(rememberedIds)];
    const configured = new Set(configuredIds);
    if (!configured.size)
        return remembered;
    const chosen = remembered.filter(id => configured.has(id));
    return chosen.length ? chosen : remembered;
}

/**
 * Drop OK Codex statuses of workspaces the selection hides.  Failed Codex
 * statuses and other providers are always kept.  The selection is resolved
 * against `rememberedIds` (see effectiveWorkspaceIds); with nothing
 * remembered yet the workspaces that answered stand in for it.
 */
export function filterCodexStatuses(statuses, rememberedIds, configuredIds) {
    if (!configuredIds.length)
        return statuses;
    const okIds = statuses
        .filter(status => status.key === 'codex' && status.state === 'ok')
        .map(status => status.workspace_id);
    const shown = new Set(effectiveWorkspaceIds(
        rememberedIds.length ? rememberedIds : okIds,
        configuredIds,
    ));
    // A saved-account card (status.account, codex.conf) never carries a
    // workspace: the codex-workspaces selection chooses workspaces of the
    // browser sign-in only.
    return statuses.filter(status => status.key !== 'codex' || status.account === true
        || status.source === 'codex-home' || !status.workspace_id
        || status.state !== 'ok' || shown.has(status.workspace_id));
}

export function selectionAfterWorkspaceToggle(
    availableIds,
    configuredIds,
    workspaceId,
    active,
) {
    const available = [...new Set(availableIds)];
    const known = new Set(available);
    // A selection of only stale ids shows everything (effectiveWorkspaceIds),
    // so the toggle starts from "all", exactly as displayed.
    const baseline = available.some(id => configuredIds.includes(id)) ? configuredIds : [];
    const next = baseline.length
        ? new Set(baseline)
        : new Set(available);
    active ? next.add(workspaceId) : next.delete(workspaceId);

    const visible = available.filter(id => next.has(id));
    if (!visible.length)
        return null;

    const unavailable = [...new Set(baseline)].filter(id => !known.has(id));
    if (visible.length === available.length && !unavailable.length)
        return [];
    return [...visible, ...unavailable];
}

/**
 * The `hidden-accounts` entry of one account card: `<provider key>:<raw
 * workspace id>` (for example `go:Work`).  The provider key never holds ':',
 * so the first ':' separates the two parts even when the workspace id has one.
 */
export function hiddenAccountEntry(key, workspaceId) {
    return `${key}:${workspaceId}`;
}

/**
 * The account ids of provider `key` that the popup shows.  `accountIds` is
 * every account the caller knows; `hiddenEntries` is the saved
 * `hidden-accounts` list.  An account is shown unless its entry is listed,
 * and a list that hides every known account shows all of them, so a provider
 * that is on never ends up with no card (the same rule as
 * effectiveWorkspaceIds).  The popup and the settings page both use it.
 */
export function shownAccountIds(key, accountIds, hiddenEntries) {
    const ids = [...new Set((accountIds ?? []).map(String))];
    const hidden = new Set(hiddenEntries ?? []);
    const shown = ids.filter(id => !hidden.has(hiddenAccountEntry(key, id)));
    return shown.length ? shown : ids;
}

/**
 * Drop the statuses of account cards that `hidden-accounts` hides.  A status
 * with a `workspace_id` is an account card, except a Codex status, which is
 * one only when the backend marks it as a saved codex.conf account (its
 * workspaces keep their own codex-workspaces selection).  A status without a
 * workspace id (the single auth.json account, or a provider-wide failure) is
 * always kept.  The known accounts of a provider are the statuses that
 * report one, failed or not, so hiding every account shows all of them.
 */
export function filterHiddenAccounts(statuses, hiddenEntries) {
    const list = statuses ?? [];
    if (!(hiddenEntries ?? []).length)
        return list;
    // A Codex status is an account card only when the backend marks it as one
    // (a saved codex.conf account); the workspaces of the browser sign-in
    // keep their own codex-workspaces selection.
    const isAccount = status => status?.workspace_id !== undefined
        && status?.workspace_id !== null && String(status.workspace_id) !== ''
        && (status?.key !== 'codex' || status?.account === true);
    const idsByKey = new Map();
    for (const status of list) {
        if (!isAccount(status))
            continue;
        if (!idsByKey.has(status.key))
            idsByKey.set(status.key, []);
        idsByKey.get(status.key).push(String(status.workspace_id));
    }
    const shownByKey = new Map();
    for (const [key, ids] of idsByKey)
        shownByKey.set(key, new Set(shownAccountIds(key, ids, hiddenEntries)));
    return list.filter(status => !isAccount(status)
        || shownByKey.get(status.key).has(String(status.workspace_id)));
}

/**
 * `hidden-accounts` after the shown account set of provider `key` becomes
 * exactly `shownIds`: entries of other providers are kept as they are, and
 * the entries of `key` are replaced by one for each account in `accountIds`
 * that is not shown.  Entries of `key` for accounts that are no longer known
 * are dropped, so the list does not grow when accounts come and go.
 */
export function hiddenAccountsWithShown(key, accountIds, configuredEntries, shownIds) {
    const prefix = `${key}:`;
    const shown = new Set((shownIds ?? []).map(String));
    const ids = [...new Set((accountIds ?? []).map(String))];
    return [
        ...(configuredEntries ?? []).filter(entry => !String(entry).startsWith(prefix)),
        ...ids.filter(id => !shown.has(id)).map(id => hiddenAccountEntry(key, id)),
    ];
}

/**
 * `hidden-accounts` after the saved accounts of provider `key` became
 * `accountIds`: entries of accounts that are gone are dropped.  Every entry of
 * `key` is dropped when fewer than two accounts remain, or when the kept
 * entries hide every remaining account.  In both cases all the accounts are
 * shown now, and an old entry would hide one of them again when an account
 * is added.  Entries of other providers are kept.
 */
export function prunedHiddenAccounts(key, accountIds, configuredEntries) {
    const prefix = `${key}:`;
    const ids = new Set((accountIds ?? []).map(String));
    const kept = (configuredEntries ?? []).filter(entry => {
        const text = String(entry);
        if (!text.startsWith(prefix))
            return true;
        return ids.size >= 2 && ids.has(text.slice(prefix.length));
    });
    const hidden = new Set(kept.map(String));
    if ([...ids].every(id => hidden.has(hiddenAccountEntry(key, id))))
        return kept.filter(entry => !String(entry).startsWith(prefix));
    return kept;
}

/**
 * `hidden-accounts` after one account of provider `key` is shown (`active`)
 * or hidden.  The toggle starts from what is displayed now (shownAccountIds:
 * a list that hides every account shows all of them).  Returns null when the
 * toggle would hide the last shown account (nothing must be saved then).
 */
export function hiddenAccountsAfterToggle(key, accountIds, configuredEntries, workspaceId, active) {
    const shown = new Set(shownAccountIds(key, accountIds, configuredEntries));
    const id = String(workspaceId);
    if (active)
        shown.add(id);
    else
        shown.delete(id);
    if (!shown.size)
        return null;
    return hiddenAccountsWithShown(key, accountIds, configuredEntries, [...shown]);
}

// Quota pool visibility (`hidden-pools`).  Entries are JSON objects `{key,
// pool}` rather than `<key>:<pool>` strings because a backend pool name may
// itself contain ':'.  Pool cards of one provider are otherwise independent:
// hiding one never hides or renumbers another (the ids come from
// poolSuffixes/poolCardIds over the full remembered list).

/**
 * The `hidden-pools` entry that hides one pool of provider `key`.
 * `workspace` scopes it to one account of the provider; without it the pool is
 * hidden for every account (the legacy/provider-wide form).
 */
export function hiddenPoolEntry(key, pool, workspace = '') {
    const entry = {key: String(key), pool: String(pool)};
    if (workspace)
        entry.workspace = String(workspace);
    return JSON.stringify(entry);
}

/** Parsed `hidden-pools` entries as `{key, pool, workspace?}` objects
 * (invalid ones skipped). */
export function parseHiddenPoolEntries(entries) {
    const result = [];
    for (const entry of entries ?? []) {
        let option = null;
        try {
            option = JSON.parse(entry);
        } catch (_error) {
            continue;
        }
        if (!option || typeof option !== 'object')
            continue;
        if (typeof option.key !== 'string' || !option.key
            || typeof option.pool !== 'string' || !option.pool)
            continue;
        const workspace = typeof option.workspace === 'string' ? option.workspace : '';
        result.push(workspace
            ? {key: option.key, pool: option.pool, workspace}
            : {key: option.key, pool: option.pool});
    }
    return result;
}

/**
 * Set of `${key}\n${pool}` tokens of every hidden pool, ignoring the account
 * scope (a scoped entry still names its pool).  Use isPoolHidden when the
 * account matters.
 */
export function hiddenPoolTokens(entries) {
    return new Set(parseHiddenPoolEntries(entries).map(entry => `${entry.key}\n${entry.pool}`));
}

/**
 * Whether one pool card of `key` is hidden for `workspaceId`: a
 * provider-wide entry (no workspace) hides every account, and a scoped entry
 * hides only its own account.
 */
export function isPoolHidden(key, pool, entries, workspaceId = '') {
    const workspace = String(workspaceId ?? '');
    for (const entry of parseHiddenPoolEntries(entries)) {
        if (entry.key !== String(key) || entry.pool !== String(pool))
            continue;
        if (!entry.workspace || entry.workspace === workspace)
            return true;
    }
    return false;
}

/**
 * `hidden-pools` with the entry of one pool of `key` added (hidden) or
 * removed (shown), scoped to `workspace` when given.  The other entries are
 * kept as they are, and adding an entry twice writes it once.
 */
export function hiddenPoolsWith(key, pool, configuredEntries, hidden, workspace = '') {
    const exact = hiddenPoolEntry(key, pool, workspace);
    const kept = (configuredEntries ?? []).filter(entry => String(entry) !== exact);
    return hidden ? [...kept, exact] : kept;
}

/**
 * `hidden-pools` without invalid entries and without entries of pools that
 * are no longer remembered, so the list does not grow when a backend drops a
 * pool.  `remembered` is a `{key: [pool, ...]}` map of every remembered pool
 * of a provider.
 *
 * A SCOPED entry (`workspace`) is also checked against `scoped`
 * (`{key: {workspace: [pool, ...]}}`): an account that stopped reporting the
 * pool loses its entry, even when another account still reports the same
 * pool.  A provider or account the maps do not list is kept (nothing is known
 * about it); without `scoped` the older provider-wide rule applies.  Returns
 * the input array itself when nothing changes, so a caller can skip the
 * write.
 */
export function prunedHiddenPools(configuredEntries, remembered, scoped = null) {
    const configured = [...(configuredEntries ?? [])];
    const known = remembered && typeof remembered === 'object' ? remembered : {};
    const accounts = scoped && typeof scoped === 'object' ? scoped : null;
    const kept = configured.filter(entry => {
        const parsed = parseHiddenPoolEntries([entry])[0];
        if (!parsed)
            return false;
        const pools = Array.isArray(known[parsed.key]) ? known[parsed.key].map(String) : null;
        if (pools !== null && !pools.includes(parsed.pool))
            return false;
        if (!parsed.workspace || !accounts || !(parsed.key in accounts))
            return true;
        const accountPools = accounts[parsed.key]?.[parsed.workspace];
        return Array.isArray(accountPools) && accountPools.map(String).includes(parsed.pool);
    });
    return kept.length === configured.length ? configured : kept;
}

/**
 * `statuses` with the metrics of hidden pool cards removed, so a consumer
 * that judges the provider as a whole (the unpinned top-bar icon) sees only
 * the gauges the popup shows.  A status whose provider has no hidden pool is
 * returned as it is; a metric without a pool belongs to the merged card and
 * is kept.
 *
 * `splitKeys`, when given, limits the filtering to the providers that are
 * split at render time: a provider that returned to its merged card displays
 * every pool's gauges, so a stale hidden entry must not hide them from the
 * consumer.
 */
export function filterHiddenPoolMetrics(statuses, entries, splitKeys = null) {
    const list = statuses ?? [];
    const limited = splitKeys instanceof Set ? splitKeys : null;
    const parsed = parseHiddenPoolEntries(entries)
        .filter(entry => !limited || limited.has(entry.key));
    if (!parsed.length)
        return list;
    return list.map(status => {
        const key = String(status?.key ?? '');
        if (!parsed.some(entry => entry.key === key))
            return status;
        const workspace = status?.workspace_id === undefined || status?.workspace_id === null
            ? '' : String(status.workspace_id);
        const metrics = status.metrics ?? [];
        const kept = metrics.filter(metric => {
            const pool = typeof metric?.pool === 'string' ? metric.pool : '';
            return !parsed.some(entry => entry.key === key && entry.pool === pool
                && (!entry.workspace || entry.workspace === workspace));
        });
        if (kept.length === metrics.length)
            return status;
        return {...status, metrics: kept};
    });
}
