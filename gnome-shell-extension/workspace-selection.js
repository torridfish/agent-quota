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
