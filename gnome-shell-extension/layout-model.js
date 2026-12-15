// Pure layout model for the widget-style popup.
//
// The popup uses one global grid for every provider.  A provider card spans a
// rectangle of that grid; its width comes from the number of gauge columns the
// user picked and its height comes from the number of gauge rows.  Positions
// are grid cells, never pixels, so every gauge in every card shares the same
// column tracks and row tracks.

export const LAYOUT_VERSION = 1;
export const DEFAULT_LAYOUT_COLUMNS = 3;
export const MAX_LAYOUT_COLUMNS = 5;
// A custom card label is one short line.  The settings server keeps the same
// bound (MAX_CARD_TITLE_LENGTH in settings_server.py), so a value this
// normalizes is always accepted there.
export const MAX_CARD_TITLE_LENGTH = 120;

/**
 * A custom card label as it is stored and rendered, or '' for none.  User text
 * stays text (never markup); control characters and line breaks collapse to
 * spaces because the card header is a single line.
 */
export function normalizeCardTitle(value) {
    if (typeof value !== 'string')
        return '';
    // Drop lone surrogates first so the removed characters cannot leave
    // double spaces behind, and trim after slicing so the length bound can
    // neither create a trailing space nor diverge from validate_layout in
    // settings_server.py.
    const cleaned = Array.from(value)
        .filter(character => {
            const code = character.codePointAt(0);
            return code < 0xd800 || code > 0xdfff;
        })
        .join('')
        .replace(/[\u0000-\u001f\u007f]+/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();
    // The bound counts code points, so slice the character array, never the
    // UTF-16 string.
    return Array.from(cleaned).slice(0, MAX_CARD_TITLE_LENGTH).join('').trim();
}

// Only the settings previews use this value in their metric map.
export const PREVIEW_METRICS_UNAVAILABLE = Symbol('preview metrics unavailable');
// The one row bound.  Saved coordinates come from dconf, which a user can
// hand-edit, so the packer never trusts a row past it (a huge row would make
// it allocate that many grid rows and freeze the Shell).  It is also the
// ceiling on grid rows the packer allocates, so every packed row is below it,
// and the settings server (validate_layout) and the web editor accept rows up
// to the same value: a packed layout always survives save and re-parse.
export const MAX_LAYOUT_ROW = 1000;

/** A saved col/row as a safe non-negative integer, or null when unusable. */
export function clampGridCoordinate(value, max) {
    if (!Number.isInteger(value))
        return null;
    return Math.max(0, Math.min(max, value));
}

/**
 * Grammar of the part of a layout id after `<providerKey>:`.  This is the one
 * definition in the JS code (`isPersistableLayoutId` in
 * web-settings/store.js imports it); the Python consumer that must stay in sync
 * is `_LAYOUT_ID_SUFFIX` / `validate_layout` in settings_server.py.  Anything
 * `assignLayoutIds` emits must match, or saving the layout drops that card or
 * fails the whole request.
 */
export const LAYOUT_ID_SUFFIX_PATTERN = /^[A-Za-z0-9._:#@+=-]{1,64}$/;
/** Longest layout id suffix, shared with the popup's pool suffix resolution
 * (extension.js imports it). */
export const LAYOUT_ID_SUFFIX_MAX = 64;

/**
 * Maps a raw workspace id onto the suffix grammar (disallowed chars become '_',
 * truncated to 64).  Deterministic and never empty: an id that sanitises to
 * nothing (an empty string) falls back to 'ws'.
 */
export function sanitizeLayoutSuffix(raw) {
    const suffix = String(raw ?? '')
        .replace(/[^A-Za-z0-9._:#@+=-]/g, '_')
        .slice(0, LAYOUT_ID_SUFFIX_MAX);
    return suffix || 'ws';
}

/**
 * Layout id of one Codex workspace card: `codex:<sanitised workspace id>`.
 * Pure: depends only on the workspace id, never on list position or on which
 * other workspaces are present.  Two raw ids that sanitise to the same suffix
 * share this id; `assignLayoutIds` disambiguates those with a `#n` counter.
 */
export function codexLayoutId(workspaceId) {
    return `codex:${sanitizeLayoutSuffix(workspaceId)}`;
}

// Room a resolved suffix keeps for a collision counter such as '#99' when it
// also has to carry a composed account part.
const COUNTER_RESERVE = 4;

/**
 * Claim the suffixes of `items`: every distinct plain suffix first (in the
 * order `items` arrives in), then a `#n` counter for the colliding ones, in
 * that same order.  A suffix, once resolved, is unique within `items` and
 * never longer than `budget`.  `items` entries carry `base` (the sanitized
 * candidate) and receive `resolved`.
 */
function claimSuffixes(items, budget) {
    const used = new Set();
    const pending = [];
    for (const item of items) {
        const base = item.base.slice(0, budget);
        if (used.has(base)) {
            pending.push(item);
        } else {
            used.add(base);
            item.resolved = base;
        }
    }
    for (const item of pending) {
        for (let n = 2; ; n++) {
            const counter = `#${n}`;
            const suffix = `${item.base.slice(0, Math.max(1, budget - counter.length))}${counter}`;
            if (!used.has(suffix)) {
                used.add(suffix);
                item.resolved = suffix;
                break;
            }
        }
    }
}

/**
 * Suffixes the caller already stored for these pools (`pool-options` entries
 * carry a `suffix` field once the previous resolution was persisted).  They
 * keep a pool's card id stable when another pool of the same provider
 * appears or disappears: a freed id that belonged to a DIFFERENT pool is
 * never reused.  The first occurrence of a pool wins.
 */
export function poolSuffixHints(poolOptions) {
    const hints = new Map();
    for (const option of poolOptions ?? []) {
        if (!option || typeof option.pool !== 'string' || !option.pool)
            continue;
        if (typeof option.suffix === 'string' && option.suffix && !hints.has(option.pool))
            hints.set(option.pool, option.suffix);
    }
    return hints;
}

/** The remembered suffix of `pool` from `hints` (Map or plain object), or ''. */
function hintSuffix(hints, pool) {
    if (!hints)
        return '';
    const value = hints instanceof Map ? hints.get(pool) : hints[pool];
    return typeof value === 'string' ? value : '';
}

/**
 * Suffixes the caller stored for whole CARDS, keyed by poolCardKey(account
 * suffix, pool).  A scoped `pool-options` entry stores the resolved COMPOSED
 * suffix of its account-and-pool card (`abc@C_C#2`), which is what keeps a
 * composed id stable when a truncation collision disappears; a provider-wide
 * entry stores the plain pool suffix.  `workspaceSuffix` maps an entry's raw
 * workspace id to the account suffix the account cards use.  Stored suffixes
 * written before composition scoping (no `@`) are ignored and recomputed.
 */
export function poolCardHints(poolOptions, workspaceSuffix = null) {
    const hints = new Map();
    for (const option of poolOptions ?? []) {
        if (!option || typeof option.pool !== 'string' || !option.pool)
            continue;
        if (typeof option.suffix !== 'string' || !option.suffix)
            continue;
        if (option.workspace) {
            if (!option.suffix.includes('@'))
                continue;
            const account = workspaceSuffix instanceof Map
                ? workspaceSuffix.get(option.workspace)
                : workspaceSuffix?.[option.workspace];
            if (!account)
                continue;
            const key = poolCardKey(String(account), option.pool);
            if (!hints.has(key))
                hints.set(key, option.suffix);
        } else {
            const key = poolCardKey('', option.pool);
            if (!hints.has(key))
                hints.set(key, option.suffix);
        }
    }
    return hints;
}

/**
 * Claim suffixes for `items` (`{base, hint?}` objects, in claim order):
 * remembered hints first, then every distinct plain base, then `#n` counters
 * for the rest.  A suffix, once resolved, is unique within `items` and never
 * longer than `limit`; `items` entries receive `resolved`.
 */
function claimScopedSuffixes(items, limit) {
    const used = new Set();
    const pending = [];
    for (const item of items) {
        const hint = item.hint ? item.hint.slice(0, limit) : '';
        if (!hint)
            continue;
        if (used.has(hint)) {
            pending.push(item);
            continue;
        }
        used.add(hint);
        item.resolved = hint;
    }
    for (const item of items) {
        if (item.resolved)
            continue;
        const base = item.base.slice(0, limit);
        if (used.has(base)) {
            pending.push(item);
            continue;
        }
        used.add(base);
        item.resolved = base;
    }
    for (const item of pending) {
        if (item.resolved)
            continue;
        for (let n = 2; ; n++) {
            const counter = `#${n}`;
            const suffix = `${item.base.slice(0, Math.max(1, limit - counter.length))}${counter}`;
            if (!used.has(suffix)) {
                used.add(suffix);
                item.resolved = suffix;
                break;
            }
        }
    }
}

/**
 * Resolved suffix of every remembered quota pool of one provider.
 *
 * Sanitised pool names (truncated to `budget`), resolved with the same
 * plain-suffix-first-then-`#n` counter rule as assignLayoutIds: plain
 * suffixes are claimed in raw-name code-unit order, then the colliding ones
 * get `#2`, `#3`, ... in that order, so no two pools of a provider share a
 * suffix.  This is the ONE mapping every consumer uses (popup rendering,
 * editor cards, metric maps, split detection and pruning), so a punctuation
 * collision such as `C/C` vs `C_C` resolves the same everywhere.
 *
 * `hints` (`poolSuffixHints` of the stored `pool-options`) are the suffixes
 * this provider resolved to before; they are claimed first, so a pool keeps
 * its card id when another colliding pool appears or disappears.  Returns a
 * Map from the raw pool name (first occurrence) to its suffix, inserted in
 * remembered order.
 */
export function poolSuffixes(pools, budget = LAYOUT_ID_SUFFIX_MAX, hints = null) {
    // A suffix shorter than a counter could not be made unique; keep the
    // budget above the counter reserve whatever a caller passes.
    const limit = Math.max(COUNTER_RESERVE + 1, Math.trunc(Number(budget)) || LAYOUT_ID_SUFFIX_MAX);
    const names = [];
    const seen = new Set();
    for (const pool of pools ?? []) {
        const name = String(pool ?? '');
        if (!name || seen.has(name))
            continue;
        seen.add(name);
        names.push(name);
    }
    const items = names.map((pool, index) => ({
        pool,
        index,
        base: sanitizeLayoutSuffix(pool).slice(0, limit),
        hint: hintSuffix(hints, pool),
    }));
    // Raw-name code-unit order (locale independent), then list order for
    // duplicate names: the same rule assignLayoutIds uses, so the plain
    // suffix goes to the same pool whatever order the pools arrive in.
    const compare = (a, b) => (a.pool < b.pool ? -1 : a.pool > b.pool ? 1 : 0);
    items.sort((a, b) => compare(a, b) || a.index - b.index);
    // Remembered suffixes are claimed before any plain suffix, so a pool that
    // already had `C_C#2` keeps it even when `C_C` disappeared and its own
    // plain suffix is free again.
    claimScopedSuffixes(items, limit);
    items.sort((a, b) => a.index - b.index);
    return new Map(items.map(item => [item.pool, item.resolved]));
}

/** Map key of one pool card: the account suffix (or '' when the provider has
 * no account cards) and the raw pool name. */
export function poolCardKey(accountSuffix, pool) {
    return `${accountSuffix ?? ''}\n${String(pool ?? '')}`;
}

/**
 * `entries` with a fresh `suffix` per card, the shape `_rememberPoolOptions`
 * persists.  `workspaceSuffix` maps an entry's raw workspace id to the
 * account suffix it resolved to THIS refresh.
 *
 * An account-scoped entry whose account has no identity this refresh (the
 * provider is absent from it, or the account stopped answering) keeps its
 * remembered suffix: recomputing from an empty map would wash a
 * collision-resolved composed id (`acct@C_C#2`) back to a plain one and
 * inherit another card.  A card with no id at all drops its suffix.
 */
export function refreshPoolOptionSuffixes(key, entries, workspaceSuffix = {}) {
    const pools = poolNamesAcross(entries);
    const accountSuffixes = [...new Set(Object.values(workspaceSuffix))];
    const ids = poolCardIds(
        key, pools,
        accountSuffixes.length ? accountSuffixes : null,
        poolCardHints(entries, workspaceSuffix),
    );
    return entries.map(entry => {
        const account = entry.workspace ? workspaceSuffix[entry.workspace] ?? '' : '';
        if (entry.workspace && !account)
            return {...entry};
        const id = ids.get(poolCardKey(account, entry.pool)) ?? '';
        if (!id.startsWith(`${key}:`))
            return {...entry};
        const suffix = id.slice(key.length + 1);
        if (suffix)
            return {...entry, suffix};
        const {suffix: _suffix, ...rest} = entry;
        return rest;
    });
}

/**
 * Layout ids of every quota pool card of provider `key`, keyed by/**
 * Layout ids of every quota pool card of provider `key`, keyed by
 * poolCardKey(accountSuffix, pool).
 *
 * `pools` are raw pool names in remembered order.  Without account suffixes
 * the id is `key:<pool suffix>` (for example `gemini:C_C`).  With them the
 * provider has one card per (account, pool) pair, `key:<account>@<pool>`,
 * using the account suffixes accountLayoutIds resolved for the account cards.
 *
 * The composed suffix is resolved inside the length budget that composition
 * leaves after the longest account part and a counter reserve, and collisions
 * are claimed in a stable order over the composed candidates.  Truncating the
 * pool part to a fixed width would let two pools that share a long prefix
 * collapse onto one id; resolving after truncation keeps every card distinct.
 * Both inputs are already collision-resolved, so the popup and the settings
 * page build the same ids from the same remembered lists.
 */
export function poolCardIds(key, pools, accountSuffixes = null, hints = null) {
    const names = [];
    const seen = new Set();
    for (const pool of pools ?? []) {
        const name = String(pool ?? '');
        if (!name || seen.has(name))
            continue;
        seen.add(name);
        names.push(name);
    }
    const accounts = [];
    for (const suffix of accountSuffixes ?? []) {
        const account = String(suffix ?? '');
        if (account && !accounts.includes(account))
            accounts.push(account);
    }
    // Stored per-card suffixes, keyed by poolCardKey(account suffix, pool).
    const cardHint = (accountSuffix, pool) => {
        if (!hints)
            return '';
        const key = poolCardKey(accountSuffix ?? '', pool);
        const value = hints instanceof Map ? hints.get(key) : hints?.[key];
        return typeof value === 'string' ? value : '';
    };
    const prefix = `${String(key)}:`;
    const result = new Map();
    if (!accounts.length) {
        const poolHints = new Map();
        for (const pool of names) {
            const hint = cardHint('', pool);
            if (hint)
                poolHints.set(pool, hint);
        }
        const suffixes = poolSuffixes(names, LAYOUT_ID_SUFFIX_MAX, poolHints);
        for (const pool of names)
            result.set(poolCardKey('', pool), `${prefix}${suffixes.get(pool)}`);
        return result;
    }
    // Composed ids: the plain pool suffix (remembered when the storage still
    // has one) is truncated into the composition budget, and the final
    // composed suffixes are claimed with their remembered values first, so a
    // truncation collision that disappears does not rename the survivor.
    const poolSuffixMap = poolSuffixes(names, LAYOUT_ID_SUFFIX_MAX, null);
    const budget = LAYOUT_ID_SUFFIX_MAX - COUNTER_RESERVE;
    const accountRoom = Math.max(1, budget - 2);
    const items = [];
    for (const account of accounts) {
        const accountPart = account.slice(0, accountRoom);
        for (const pool of names) {
            const room = Math.max(1, budget - accountPart.length - 1);
            const poolPart = poolSuffixMap.get(pool).slice(0, room);
            items.push({
                account,
                pool,
                base: `${accountPart}@${poolPart}`,
                hint: cardHint(account, pool),
            });
        }
    }
    // Stable claim order over the composed candidates, independent of the
    // order the accounts and pools arrived in.
    const compare = (a, b) => (a.base < b.base ? -1 : a.base > b.base ? 1 : 0);
    items.sort((a, b) => compare(a, b)
        || (a.account < b.account ? -1 : a.account > b.account ? 1 : 0)
        || (a.pool < b.pool ? -1 : a.pool > b.pool ? 1 : 0));
    claimScopedSuffixes(items, budget);
    for (const item of items)
        result.set(poolCardKey(item.account, item.pool), `${prefix}${item.resolved}`);
    return result;
}

/**
 * The stored settings after every one-time migration this release needs.
 *
 * `settings` is the snapshot read from GSettings before any migration:
 * `{layout, poolOptions, hiddenPools, hiddenAccounts, topbarMetrics,
 * metricOptions, hiddenMetrics, codexWorkspaceIds, statuses}` (the string
 * lists are the stored arrays, `codexWorkspaceIds` already parsed,
 * `statuses` this refresh's payload).  Returns the same fields with the pool
 * name migration and the Codex/OpenCode account-id migrations applied.
 *
 * The pool rename runs first, then the account migrations run on its result.
 * The caller must persist the result by comparing it with the ORIGINAL
 * snapshot (persistMigratedSettings), never with an intermediate value: a
 * pool rename changes the layout even when the account migrations leave it
 * untouched.
 */
export function migrateStoredLayout({
    layout = '',
    poolOptions = [],
    hiddenPools = [],
    hiddenAccounts = [],
    topbarMetrics = [],
    metricOptions = [],
    hiddenMetrics = [],
    codexWorkspaceIds = [],
    statuses = [],
} = {}) {
    const freshPoolsByKey = {};
    for (const status of statuses) {
        if (status?.state !== 'ok')
            continue;
        for (const metric of status.metrics ?? []) {
            if (typeof metric?.pool !== 'string' || !metric.pool)
                continue;
            const pools = freshPoolsByKey[status.key] ??= [];
            if (!pools.includes(metric.pool))
                pools.push(metric.pool);
        }
    }
    const poolMigration = migratePoolNameSettings(
        layout, poolOptions, hiddenPools, freshPoolsByKey, {
            'hidden-metrics': hiddenMetrics,
            'metric-options': metricOptions,
            'topbar-metrics': topbarMetrics,
        });
    const goAccounts = statuses
        .filter(status => status?.key === 'go' && status.workspace_id)
        .map(status => ({
            title: typeof status.plan === 'string' ? status.plan : '',
            workspaceId: String(status.workspace_id),
        }));
    const goAccountIds = goAccounts.map(account => account.workspaceId);
    // Claude saved accounts have the same stable fingerprint ids, but their
    // ids were never title-based (multi-account support starts with
    // fingerprints), so only the bare `claude` entry of the old single-browser
    // layout moves to the first account's card.
    const claudeAccountIds = statuses
        .filter(status => status?.key === 'claude' && status.workspace_id)
        .map(status => String(status.workspace_id));
    const geminiAccountIds = statuses
        .filter(status => status?.key === 'gemini' && status.workspace_id)
        .map(status => String(status.workspace_id));
    // Numbered Zen workspaces use workspace-id cards, even when a workspace
    // failed. Without numbered entries the single browser/legacy card stays.
    const zenAccountIds = statuses
        .filter(status => status?.key === 'zen' && status.workspace_id)
        .map(status => String(status.workspace_id));
    // Saved Codex accounts (codex.conf) use fingerprint card ids and replace
    // the browser workspace cards while they are active: the bare `codex`
    // entry then moves to the first account card, and without saved accounts
    // it keeps the remembered-workspace rule.
    const codexAccountIds = statuses
        .filter(status => status?.key === 'codex' && status.workspace_id
            && status.account === true)
        .map(status => String(status.workspace_id));
    const codexBare = codexAccountIds.length
        ? migrateBareAccountLayoutJson(poolMigration.layout, 'codex', codexAccountIds)
        : migrateBareProviderLayoutJson(poolMigration.layout, 'codex', codexWorkspaceIds);
    // Title-based entries rename before the bare `go` entry moves, so the
    // newer title entry keeps its account when both exist.
    const titleMigrated = migrateAccountTitleLayoutJson(
        codexBare, 'go', goAccounts);
    const claudeBare = migrateBareAccountLayoutJson(
        migrateBareAccountLayoutJson(titleMigrated, 'go', goAccountIds),
        'claude', claudeAccountIds);
    return {
        layout: migrateBareAccountLayoutJson(
            migrateBareAccountLayoutJson(claudeBare, 'gemini', geminiAccountIds),
            'zen', zenAccountIds),
        poolOptions: poolMigration.options,
        hiddenPools: poolMigration.hidden,
        hiddenAccounts: migrateAccountTitleHiddenEntries('go', goAccounts, hiddenAccounts),
        topbarMetrics: migrateAccountTitleTopbarPins(
            'go', goAccounts, poolMigration.metrics['topbar-metrics']),
        metricOptions: poolMigration.metrics['metric-options'],
        hiddenMetrics: poolMigration.metrics['hidden-metrics'],
    };
}

/**
 * Write the values of `migrated` that differ from the pre-migration `stored`
 * snapshot through a GSettings-like adapter (`get_strv`/`set_strv`/
 * `get_string`/`set_string`), returning the keys written.  The comparison is
 * against the ORIGINAL snapshot: a pool rename changes `popup-layout` even
 * when the later account migrations leave it untouched, and that must still
 * be persisted.
 */
export function persistMigratedSettings(settings, stored, migrated) {
    const written = [];
    if (migrated.layout !== stored.layout) {
        settings.set_string('popup-layout', migrated.layout);
        written.push('popup-layout');
    }
    const lists = {
        'pool-options': [stored.poolOptions, migrated.poolOptions],
        'hidden-pools': [stored.hiddenPools, migrated.hiddenPools],
        'hidden-accounts': [stored.hiddenAccounts, migrated.hiddenAccounts],
        'topbar-metrics': [stored.topbarMetrics, migrated.topbarMetrics],
        'metric-options': [stored.metricOptions, migrated.metricOptions],
        'hidden-metrics': [stored.hiddenMetrics, migrated.hiddenMetrics],
    };
    for (const [key, [previous, next]] of Object.entries(lists)) {
        const before = previous ?? [];
        const after = next ?? [];
        if (after.length === before.length && after.every((value, index) => value === before[index]))
            continue;
        settings.set_strv(key, after);
        written.push(key);
    }
    return written;
}

/**
 * Rename plan for remembered pool names that the backend renamed when its
 * naming rule changed (an unknown group moved from its first word to its full
 * title).  `remembered` are the pool names stored in the provider's
 * `pool-options`; `fresh` are the pool names it reports now.
 *
 * An old name is migrated only when it is gone from `fresh`, is a single word
 * (the historic unknown-group abbreviation), exactly one fresh name starts
 * with `<old> ` at a word boundary, and that fresh name has no entry of its
 * own.  Anything ambiguous is left alone, so two pools are never merged.
 * Returns a Map from the old raw name to the new raw name.
 */
export function poolNameMigrations(remembered, fresh) {
    const freshList = [...new Set((fresh ?? []).map(String).filter(Boolean))];
    const freshSet = new Set(freshList);
    const rememberedAll = new Set((remembered ?? []).map(String).filter(Boolean));
    const migrations = new Map();
    const claimed = new Set();
    for (const old of [...rememberedAll].sort()) {
        if (freshSet.has(old))
            continue;
        if (old.split(/\s+/).length !== 1)
            continue;
        const matches = freshList.filter(name =>
            !claimed.has(name) && !rememberedAll.has(name)
            && name.startsWith(`${old} `));
        if (matches.length !== 1)
            continue;
        migrations.set(old, matches[0]);
        claimed.add(matches[0]);
    }
    return migrations;
}

/**
 * Saved pool settings after applying `poolNameMigrations` for every provider
 * in `freshPoolsByKey` (`{key: [pool, ...]}` reported this refresh):
 * `pool-options` entries and `hidden-pools` entries are renamed, and saved
 * layout card ids `key:<old suffix>` (or composed `key:<account>@<old>`) are
 * renamed while keeping their title, order and position.  An entry whose
 * target id already exists is dropped (the target keeps its own settings).
 * A renamed `pool-options` entry loses its `suffix` because the id is
 * re-resolved for the new name.
 *
 * `layoutRaw`/`poolOptions`/`hiddenEntries` are the stored shapes (JSON string
 * and string arrays).  `metricEntries` may carry `hidden-metrics`,
 * `metric-options` and `topbar-metrics`: their labels start with the pool
 * name (`Aurora 5h`), so a renamed pool renames them too, and a card's saved
 * gauge order follows.  Returns the inputs unchanged when no provider needs a
 * rename.
 */
export function migratePoolNameSettings(
    layoutRaw, poolOptions, hiddenEntries, freshPoolsByKey = {}, metricEntries = {},
) {
    const stored = [];
    const rememberedByKey = new Map();
    for (const raw of poolOptions ?? []) {
        let option = null;
        try {
            option = JSON.parse(raw);
        } catch (_error) {
            option = null;
        }
        stored.push({raw, option});
        if (!option || typeof option.key !== 'string' || typeof option.pool !== 'string'
            || !option.key || !option.pool)
            continue;
        let names = rememberedByKey.get(option.key);
        if (!names) {
            names = [];
            rememberedByKey.set(option.key, names);
        }
        if (!names.includes(option.pool))
            names.push(option.pool);
    }
    const plans = new Map();
    for (const [key, fresh] of Object.entries(freshPoolsByKey ?? {})) {
        const migrations = poolNameMigrations(rememberedByKey.get(key) ?? [], fresh);
        if (migrations.size)
            plans.set(key, migrations);
    }
    if (!plans.size) {
        return {
            layout: layoutRaw,
            options: poolOptions,
            hidden: hiddenEntries,
            metrics: metricEntries,
        };
    }

    const options = [];
    for (const {raw, option} of stored) {
        const target = option && typeof option.key === 'string'
            ? plans.get(option.key)?.get(option.pool) : undefined;
        if (!target) {
            options.push(raw);
            continue;
        }
        const {suffix: _suffix, ...rest} = option;
        options.push(JSON.stringify({...rest, pool: target}));
    }
    const hidden = [];
    for (const raw of hiddenEntries ?? []) {
        let entry = null;
        try {
            entry = JSON.parse(raw);
        } catch (_error) {
            entry = null;
        }
        const target = entry && typeof entry.key === 'string'
            ? plans.get(entry.key)?.get(entry.pool) : undefined;
        hidden.push(target ? JSON.stringify({...entry, pool: target}) : raw);
    }

    // Rename a metric label that a pool rename moved: `Aurora 5h` becomes
    // `Aurora models 5h` in a `key:label` entry, a pinned
    // `key:<scope>:<label>` entry, or a card's saved order.
    const renameLabel = (key, label) => {
        const plan = plans.get(key);
        if (!plan)
            return null;
        for (const [oldPool, newPool] of plan) {
            if (label === oldPool || label.startsWith(`${oldPool} `))
                return `${newPool}${label.slice(oldPool.length)}`;
        }
        return null;
    };
    const renameMetricEntry = raw => {
        const text = String(raw ?? '');
        const separator = text.indexOf(':');
        if (separator <= 0)
            return raw;
        const key = text.slice(0, separator);
        const rest = text.slice(separator + 1);
        const scopeEnd = rest.lastIndexOf(':');
        const prefix = scopeEnd >= 0 ? rest.slice(0, scopeEnd + 1) : '';
        const label = scopeEnd >= 0 ? rest.slice(scopeEnd + 1) : rest;
        const renamed = renameLabel(key, label);
        return renamed === null ? raw : `${key}:${prefix}${renamed}`;
    };
    const metricSettings = {};
    for (const [listKey, entries] of Object.entries(metricEntries ?? {}))
        metricSettings[listKey] = (entries ?? []).map(renameMetricEntry);

    let layout = layoutRaw;
    const parsed = parseLayoutObject(layoutRaw);
    if (parsed) {
        const ids = new Set(parsed.providers
            .map(entry => (typeof entry?.id === 'string' ? entry.id : ''))
            .filter(Boolean));
        let changed = false;
        const providers = [];
        for (const entry of parsed.providers) {
            const id = typeof entry?.id === 'string' ? entry.id : '';
            const separator = id.indexOf(':');
            const plan = separator > 0 ? plans.get(id.slice(0, separator)) : null;
            if (!plan) {
                providers.push(entry);
                continue;
            }
            const key = id.slice(0, separator);
            const suffix = id.slice(separator + 1);
            const at = suffix.lastIndexOf('@');
            const tail = at > 0 ? suffix.slice(at + 1) : suffix;
            let target = null;
            for (const [oldPool, newPool] of plan) {
                if (tail === sanitizeLayoutSuffix(oldPool)) {
                    target = at > 0
                        ? `${key}:${suffix.slice(0, at + 1)}${sanitizeLayoutSuffix(newPool)}`
                        : `${key}:${sanitizeLayoutSuffix(newPool)}`;
                    break;
                }
            }
            if (!target || target === id) {
                providers.push(entry);
                continue;
            }
            if (ids.has(target))
                continue;  // the target keeps its own card
            ids.delete(id);
            ids.add(target);
            changed = true;
            const next = {...entry, id: target};
            if (Array.isArray(entry.order)) {
                next.order = entry.order.map(label => {
                    if (typeof label !== 'string')
                        return label;
                    const renamed = renameLabel(key, label);
                    return renamed === null ? label : renamed;
                });
            }
            providers.push(next);
        }
        if (changed)
            layout = JSON.stringify({...parsed, providers});
    }
    return {layout, options, hidden, metrics: metricSettings};
}

/**
 * Distinct pool names across `poolOptions` (`{key, pool, workspace?}` objects),
 * in first-appearance order.  This is the provider's identity namespace: the
 * ids poolCardIds builds come from it, so membership filtering never changes
 * them.
 */
export function poolNamesAcross(poolOptions) {
    const names = [];
    for (const option of poolOptions ?? []) {
        if (!option || typeof option.pool !== 'string' || !option.pool)
            continue;
        if (!names.includes(option.pool))
            names.push(option.pool);
    }
    return names;
}

/**
 * Pools one workspace may show, from `poolOptions` entries of its provider.
 *
 * An entry without `workspace` applies to every account; an entry with one
 * only to that account.  With no account-scoped entry at all (a merged
 * provider, or storage written before account scoping) every entry applies.
 * A provider-wide status (empty `workspaceId`) of an account-scoped provider
 * keeps the union when no plain entry exists, because it reports the provider
 * as a whole.
 */
export function poolNamesFor(poolOptions, workspaceId = '') {
    const entries = (poolOptions ?? []).filter(option =>
        option && typeof option.pool === 'string' && option.pool);
    const workspace = String(workspaceId ?? '');
    if (!entries.some(option => option.workspace))
        return poolNamesAcross(entries);
    const plain = entries.filter(option => !option.workspace);
    if (!workspace)
        return poolNamesAcross(plain.length ? plain : entries);
    return poolNamesAcross(entries.filter(option =>
        !option.workspace || option.workspace === workspace));
}

/**
 * Whether one status is a saved-account card of a provider in `keys`.
 *
 * For Codex only a status the backend marks as a saved codex.conf account
 * counts (`account === true`): the workspaces of the browser sign-in also
 * carry a workspace id, but they are workspace cards with their own
 * codex-workspaces selection, never account cards.
 */
function isAccountStatus(status, keys) {
    const key = status?.key;
    if (!keys?.includes(key) || !hasWorkspaceId(status))
        return false;
    return key === 'codex' ? status?.account === true : true;
}

/**
 * Layout ids of the account cards of provider `key`, one per raw workspace id
 * in `workspaceIds`, with the same collision rules as assignLayoutIds (the
 * popup gives these cards ids from their statuses the same way).
 */
export function accountLayoutIds(key, workspaceIds) {
    return assignLayoutIds((workspaceIds ?? []).map(id => ({key, workspace_id: String(id)})));
}

/**
 * Workspace ids the account cards used before their ids were key fingerprints:
 * the account title, and `<title>#<fingerprint prefix>` for a repeated title
 * (the rule in `go_accounts.workspace_ids` before #45).  `accounts` is
 * `{title, workspaceId}` in saved order, where `workspaceId` is the current
 * key-fingerprint id.  Only the settings migration uses this; new ids are
 * never built from a title.
 */
export function legacyAccountWorkspaceIds(accounts) {
    const seen = new Set();
    return (accounts ?? []).map(account => {
        const title = String(account?.title ?? '');
        let id = title;
        if (seen.has(id)) {
            const fingerprint = String(account?.workspaceId ?? '').split('#')[0].slice(0, 6);
            id = `${title}#${fingerprint}`;
            let counter = 2;
            while (seen.has(id))
                id = `${title}#${fingerprint}-${counter++}`;
        }
        seen.add(id);
        return id;
    });
}

// Accounts with a current id; the legacy-id rule needs both the title and
// the key fingerprint, and an account without an id has no saved card.
function accountIdAccounts(accounts) {
    return (accounts ?? []).filter(account =>
        account?.workspaceId !== undefined && account?.workspaceId !== null
        && String(account.workspaceId) !== '');
}

// A current Go account id is a 12-character lowercase SHA-256 prefix. Older
// collision IDs can use a shorter prefix, and duplicate keys can add `#2`.
// A title with one of these shapes is ambiguous with a current id. Preserve it
// instead of treating it as a legacy title or a stale account.
function isAmbiguousLegacyWorkspaceId(id) {
    return /^[0-9a-f]{8,12}(?:#(?:[0-9a-f]{6}|[2-9]|[1-9]\d+))?$/.test(String(id));
}

/**
 * Layout IDs that belong to configured accounts with ambiguous legacy IDs.
 * Keep the full account list when assigning IDs so legacy collision suffixes
 * stay identical to the IDs that the old popup and settings page produced.
 */
export function ambiguousLegacyAccountLayoutIds(key, accounts) {
    const list = accountIdAccounts(accounts);
    const legacyIds = legacyAccountWorkspaceIds(list);
    const layoutIds = accountLayoutIds(key, legacyIds);
    return layoutIds.filter((_id, index) =>
        isAmbiguousLegacyWorkspaceId(legacyIds[index]));
}

/**
 * Map from each account card's legacy title-based id to its current
 * key-fingerprint id.  `accounts` is `{title, workspaceId}` in saved order.
 * The old ids are rebuilt with the old rule and then run through
 * `assignLayoutIds`, so a collision-resolved id (a sanitised suffix that two
 * titles share) maps to the same account the popup used to give it.  Ids that
 * are already a current id are left alone: a title can look like a fingerprint.
 */
export function accountTitleIdMap(key, accounts) {
    const list = accountIdAccounts(accounts);
    const rawOldIds = legacyAccountWorkspaceIds(list);
    const oldIds = assignLayoutIds(rawOldIds.map(workspace_id => ({key, workspace_id})));
    const newIds = accountLayoutIds(key, list.map(account => String(account.workspaceId)));
    const current = new Set(newIds);
    const map = new Map();
    oldIds.forEach((oldId, index) => {
        const newId = newIds[index];
        if (oldId === newId || current.has(oldId)
            || isAmbiguousLegacyWorkspaceId(rawOldIds[index]))
            return;
        map.set(oldId, newId);
    });
    return map;
}

/**
 * `layout` with the legacy title-based entries of the account cards of `key`
 * renamed to their current key-fingerprint ids.  A layout that already has
 * the current entry drops the stale legacy entry instead of keeping two
 * entries for one card.  Returns `layout` itself when nothing changes.
 */
export function migrateAccountTitleEntries(layout, key, accounts) {
    const providers = layout?.providers;
    if (!Array.isArray(providers))
        return layout;
    const mapping = accountTitleIdMap(key, accounts);
    if (!mapping.size)
        return layout;
    const used = new Set(providers.map(entry => entry?.id));
    const migrated = [];
    let changed = false;
    for (const entry of providers) {
        const target = entry?.id ? mapping.get(entry.id) : undefined;
        if (!target || target === entry.id) {
            migrated.push(entry);
            continue;
        }
        changed = true;
        if (used.has(target))
            continue;
        used.add(target);
        migrated.push({...entry, id: target});
    }
    return changed ? {...layout, providers: migrated} : layout;
}

/** JSON wrapper around migrateAccountTitleEntries for the saved popup layout. */
export function migrateAccountTitleLayoutJson(raw, key, accounts) {
    if (!raw || typeof raw !== 'string' || !(accounts ?? []).length)
        return raw;
    let parsed;
    try {
        parsed = JSON.parse(raw);
    } catch (_error) {
        return raw;
    }
    if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.providers))
        return raw;
    const layout = migrateAccountTitleEntries(parsed, key, accounts);
    return layout === parsed ? raw : JSON.stringify(layout);
}

/**
 * `hidden-accounts` entries of `key` rewritten from the legacy title-based
 * account ids to the current key-fingerprint ids.  `accounts` is `{title,
 * workspaceId}` in saved order (see legacyAccountWorkspaceIds).  An entry whose
 * current form is already listed is dropped as stale, and entries of other
 * providers are kept as they are.  Returns `entries` itself when nothing
 * changes, so a caller can skip the write.
 */
export function migrateAccountTitleHiddenEntries(key, accounts, entries) {
    const list = accountIdAccounts(accounts);
    const configured = entries ?? [];
    if (!list.length)
        return configured;
    const oldIds = legacyAccountWorkspaceIds(list);
    const mapping = new Map();
    const present = new Set(configured.map(String));
    const currentIds = new Set(list.map(account => String(account.workspaceId)));
    oldIds.forEach((oldId, index) => {
        const newId = String(list[index].workspaceId);
        // Current ids take precedence over a title that happens to have the
        // same value. Preserve fingerprint-shaped legacy ids because their
        // saved string cannot identify which account owned the setting.
        if (currentIds.has(oldId) || isAmbiguousLegacyWorkspaceId(oldId))
            return;
        mapping.set(`${key}:${oldId}`, `${key}:${newId}`);
    });
    const migrated = [];
    let changed = false;
    for (const entry of configured) {
        const text = String(entry);
        if (!text.startsWith(`${key}:`)) {
            migrated.push(entry);
            continue;
        }
        const id = text.slice(key.length + 1);
        if (currentIds.has(id)) {
            migrated.push(entry);
            continue;
        }
        const target = mapping.get(text);
        if (target !== undefined) {
            changed = true;
            if (present.has(target))
                continue;
            present.add(target);
            migrated.push(target);
            continue;
        }
        if (isAmbiguousLegacyWorkspaceId(id)) {
            migrated.push(entry);
            continue;
        }
        changed = true;
    }
    return changed ? migrated : configured;
}

/**
 * `topbar-metrics` pin entries of `key` rewritten from the legacy title-based
 * account scope to the current key-fingerprint scope.  A pin is
 * `<provider>:<account>:<label>`; the bare `<provider>:<label>` pin of a
 * provider with no account id is kept.  Old entries that match no current
 * account are dropped as orphans, and entries already using a current id keep
 * their place.  `accounts` is `{title, workspaceId}` in saved order.  Returns
 * `pins` itself when nothing changes.
 */
export function migrateAccountTitleTopbarPins(key, accounts, pins) {
    const list = accountIdAccounts(accounts);
    const configured = pins ?? [];
    if (!list.length)
        return configured;
    const oldIds = legacyAccountWorkspaceIds(list);
    const mapping = new Map();
    const currentIds = new Set(list.map(account => String(account.workspaceId)));
    oldIds.forEach((oldId, index) => {
        const newId = String(list[index].workspaceId);
        // Current ids take precedence over a title that happens to have the
        // same value. Preserve fingerprint-shaped legacy ids because their
        // saved string cannot identify which account owned the setting.
        if (currentIds.has(oldId) || isAmbiguousLegacyWorkspaceId(oldId))
            return;
        mapping.set(oldId, newId);
    });
    const present = new Set(configured.map(String));
    const migrated = [];
    let changed = false;
    for (const entry of configured) {
        const text = String(entry);
        // A bare provider pin has no account scope, so it is not ours to
        // rewrite or prune.  Only `<provider>:<account>:<label>` is scoped.
        if (!text.startsWith(`${key}:`) || !text.slice(key.length + 1).includes(':')) {
            migrated.push(entry);
            continue;
        }
        const separator = text.lastIndexOf(':');
        const scope = text.slice(key.length + 1, separator);
        const label = text.slice(separator + 1);
        // Compare the complete account scope. Titles can contain colons, so a
        // prefix match could attach a removed account's pin to another account.
        if (currentIds.has(scope)) {
            migrated.push(entry);
            continue;
        }
        const newId = mapping.get(scope);
        if (newId !== undefined) {
            changed = true;
            const target = `${key}:${newId}:${label}`;
            if (present.has(target))
                continue;
            present.add(target);
            migrated.push(target);
            continue;
        }
        if (isAmbiguousLegacyWorkspaceId(scope)) {
            migrated.push(entry);
            continue;
        }
        // A scoped Go pin with no current account is a leftover title entry.
        changed = true;
    }
    return changed ? migrated : configured;
}

function hasWorkspaceId(status) {
    const id = status?.workspace_id;
    return id !== undefined && id !== null && String(id) !== '';
}

/**
 * Unique layout id for every status, stable for a given workspace.
 *
 * Providers normally appear once and keep their provider key.  Codex reports
 * one status per workspace, all with key 'codex'.  A status that has a
 * `workspace_id` ALWAYS gets `key:<sanitised workspace id>`, wherever it sits
 * in the list, so a card's saved layout entry follows its workspace when
 * another workspace fails, is deselected or reorders.  The workspace id is
 * sanitised to LAYOUT_ID_SUFFIX_PATTERN.  When different raw ids sanitise to
 * the same suffix, the one with the smallest raw id (then list order, for
 * duplicates of the very same id) keeps the plain suffix and the others get a
 * `#n` counter (still within 64 characters, truncating the workspace part),
 * assigned in raw-id order so fetch order never matters.
 *
 * A status WITHOUT a workspace id has no stable identity: the first keeps the
 * bare provider key (the id of its saved entry), later ones become
 * `key:#<index>`.  These never take a workspace's id.
 *
 * Pool-split statuses have no workspace identity of their own; their ids come
 * from withPoolLayoutIds, which applies the shared pool mapping after this
 * function.  They take part in the bare-key fallback only when the caller
 * does not override them.
 */
export function assignLayoutIds(statuses) {
    const list = statuses ?? [];
    const ids = new Array(list.length);
    const used = new Set();
    const withWorkspace = [];
    list.forEach((status, index) => {
        if (hasWorkspaceId(status)) {
            withWorkspace.push({
                index,
                key: String(status?.key ?? ''),
                raw: String(status.workspace_id),
                suffix: sanitizeLayoutSuffix(status.workspace_id),
            });
        }
    });
    // Code-unit order, so it is locale independent.
    const compare = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
    withWorkspace.sort((a, b) =>
        compare(a.key, b.key) || compare(a.raw, b.raw) || a.index - b.index);

    // First pass: every distinct plain id is claimed before any counter id is
    // generated, so a literal workspace id such as 'a#2' is never displaced.
    const pending = [];
    for (const item of withWorkspace) {
        const id = `${item.key}:${item.suffix}`;
        if (used.has(id)) {
            pending.push(item);
        } else {
            used.add(id);
            ids[item.index] = id;
        }
    }
    for (const item of pending) {
        let id;
        for (let n = 2; ; n++) {
            const counter = `#${n}`;
            const base = item.suffix.slice(0, LAYOUT_ID_SUFFIX_MAX - counter.length);
            id = `${item.key}:${base}${counter}`;
            if (!used.has(id))
                break;
        }
        used.add(id);
        ids[item.index] = id;
    }

    list.forEach((status, index) => {
        if (ids[index] !== undefined)
            return;
        const key = String(status?.key ?? '');
        let id = key;
        if (used.has(id)) {
            const suffix = `#${index}`;
            id = `${key}:${suffix}`;
            // Only reachable when a workspace id literally sanitised to '#<index>'.
            for (let n = 2; used.has(id); n++)
                id = `${key}:${suffix}#${n}`;
        }
        used.add(id);
        ids[index] = id;
    });
    return ids;
}

/**
 * `layoutIds` with the id of every pool status replaced by its shared pool
 * card id (poolCardIds).
 *
 * Only a status whose `pool` is one of `poolOptions` is replaced: a pool the
 * backend no longer reports keeps the fallback id from assignLayoutIds, so it
 * can never borrow another card's id.  `accountSuffixByStatusKey` maps
 * `accountStatusKey(status)` to the suffix accountLayoutIds resolved for that
 * account, so a provider with accounts AND pools composes the same
 * `<account>@<pool>` id the editor builds.  Statuses of unsplit providers
 * pass through unchanged.
 */
export function withPoolLayoutIds(
    statuses, layoutIds, poolOptions = [], accountSuffixByStatusKey = new Map(),
) {
    const poolsByKey = new Map();
    const optionsByKey = new Map();
    for (const option of poolOptions ?? []) {
        if (!option || typeof option.key !== 'string' || typeof option.pool !== 'string'
            || !option.key || !option.pool)
            continue;
        let pools = poolsByKey.get(option.key);
        if (!pools) {
            pools = [];
            poolsByKey.set(option.key, pools);
            optionsByKey.set(option.key, []);
        }
        optionsByKey.get(option.key).push(option);
        if (!pools.includes(option.pool))
            pools.push(option.pool);
    }
    if (!poolsByKey.size)
        return layoutIds;
    const idsByKey = new Map();
    return layoutIds.map((fallback, index) => {
        const status = statuses[index];
        const pool = typeof status?.pool === 'string' ? status.pool : '';
        const key = String(status?.key ?? '');
        const pools = poolsByKey.get(key);
        if (!pool || !pools || !pools.includes(pool))
            return fallback;
        if (!idsByKey.has(key)) {
            // Every resolved account suffix of this provider, so the composed
            // ids match the ones the layout page builds for its account cards.
            const accounts = [...new Set([...accountSuffixByStatusKey.entries()]
                .filter(([statusKey]) => statusKey.startsWith(`${key}\n`))
                .map(([, suffix]) => suffix)
                .filter(Boolean))];
            // workspaceSuffix for poolCardHints: `${key}\n${workspace}` to
            // the account suffix the ids use.
            const workspaceSuffix = {};
            for (const [statusKey, suffix] of accountSuffixByStatusKey) {
                if (statusKey.startsWith(`${key}\n`))
                    workspaceSuffix[statusKey.slice(key.length + 1)] = suffix;
            }
            idsByKey.set(key, poolCardIds(
                key, pools, accounts.length ? accounts : null,
                poolCardHints(optionsByKey.get(key), workspaceSuffix)));
        }
        const accountSuffix = hasWorkspaceId(status)
            ? accountSuffixByStatusKey.get(`${key}\n${String(status.workspace_id)}`) ?? ''
            : '';
        return idsByKey.get(key).get(poolCardKey(accountSuffix, pool)) ?? fallback;
    });
}

/**
 * One-time upgrade of a layout saved under the old id scheme, where the first
 * workspace status of a provider owned the bare provider key (`codex`).
 *
 * The bare entry belongs to the FIRST workspace of `workspaceIds`, the
 * remembered raw workspace ids (`codex-workspace-options`, whose stored order
 * is stable because new workspaces are appended).  The rule deliberately
 * ignores the workspace selection and which fetches failed this cycle, so the
 * popup and the settings page agree on who owns the legacy entry.  Returns a
 * new layout object with that entry renamed, or `layout` itself when nothing
 * applies: no bare entry, no remembered workspace yet (migrate later, once the
 * first successful fetch has remembered one), or the first workspace already
 * has an entry.  Applying it to its own result is therefore a no-op.
 */
export function migrateBareProviderEntry(layout, key, workspaceIds) {
    const first = (workspaceIds ?? []).find(id => id !== undefined && id !== null && String(id) !== '');
    if (first === undefined)
        return layout;
    const [id] = assignLayoutIds([{key, workspace_id: String(first)}]);
    return renameBareEntry(layout, key, id);
}

/**
 * The account-card form of migrateBareProviderEntry: the bare `key` entry
 * goes to the card of the FIRST account in `workspaceIds` (every account of
 * the provider, in saved order), with the id that accountLayoutIds gives it
 * over the whole list.  So when titles sanitise to the same suffix, the
 * entry goes to the same card that the settings page (legacyCardIds) and
 * the popup's render give that account.
 */
export function migrateBareAccountEntry(layout, key, workspaceIds) {
    const ids = (workspaceIds ?? []).filter(id => id !== undefined && id !== null && String(id) !== '');
    if (!ids.length)
        return layout;
    return renameBareEntry(layout, key, accountLayoutIds(key, ids)[0]);
}

// `layout` with its bare `key` entry renamed to `id`, or `layout` itself when
// there is no bare entry or `id` already has one.
function renameBareEntry(layout, key, id) {
    const providers = layout?.providers;
    if (!Array.isArray(providers))
        return layout;
    const bareIndex = providers.findIndex(entry => entry?.id === key);
    if (bareIndex < 0 || providers.some(entry => entry?.id === id))
        return layout;
    return {
        ...layout,
        providers: providers.map((entry, index) =>
            index === bareIndex ? {...entry, id} : entry),
    };
}

/**
 * JSON wrapper around migrateBareProviderEntry for the saved `popup-layout`.
 * Returns the input string unchanged when it is empty, invalid or needs no
 * migration.
 */
export function migrateBareProviderLayoutJson(raw, key, workspaceIds, migrate = migrateBareProviderEntry) {
    if (!raw || typeof raw !== 'string')
        return raw;
    let parsed;
    try {
        parsed = JSON.parse(raw);
    } catch (_error) {
        return raw;
    }
    if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.providers))
        return raw;
    const layout = migrate(parsed, key, workspaceIds);
    return layout === parsed ? raw : JSON.stringify(layout);
}

/** JSON wrapper around migrateBareAccountEntry for the saved `popup-layout`. */
export function migrateBareAccountLayoutJson(raw, key, workspaceIds) {
    return migrateBareProviderLayoutJson(raw, key, workspaceIds, migrateBareAccountEntry);
}

/**
 * Layout id of every account card of the providers in `keys`, computed over
 * ALL their statuses that report a workspace id: a Map from
 * accountStatusKey(status) to the id.  The popup computes it before it
 * drops hidden accounts, so hiding one account never changes the id of
 * another when their titles sanitise to the same suffix; the settings page
 * gives the same ids (accountLayoutIds over every saved account).
 */
export function accountLayoutIdMap(statuses, keys) {
    const accounts = (statuses ?? []).filter(status => isAccountStatus(status, keys));
    const ids = assignLayoutIds(accounts);
    return new Map(accounts.map((status, index) => [accountStatusKey(status), ids[index]]));
}

function accountStatusKey(status) {
    return `${status.key}\n${String(status.workspace_id)}`;
}

/**
 * `layoutIds` (from assignLayoutIds over the shown statuses) with the id of
 * each account card replaced by its id in `idMap` (accountLayoutIdMap).
 */
export function withAccountLayoutIds(statuses, layoutIds, idMap) {
    if (!idMap?.size)
        return layoutIds;
    return layoutIds.map((id, index) => {
        const status = statuses[index];
        return hasWorkspaceId(status) ? idMap.get(accountStatusKey(status)) ?? id : id;
    });
}

/**
 * The remembered workspace label is `[plan, user].filter(Boolean).join(' · ')`
 * (see `_rememberCodexWorkspaces`) or the bare workspace id.  Split it back so
 * a placeholder card's header follows the show-user-info / show-org-name
 * switches exactly like a healthy one.  Only a trailing part that looks like
 * an email counts as the user; anything else (a plan alone, a workspace id)
 * stays the plan.
 */
export function splitWorkspaceLabel(label) {
    const text = String(label ?? '').trim();
    const separator = text.lastIndexOf(' · ');
    if (separator > 0) {
        const user = text.slice(separator + 3).trim();
        if (/^[^\s@]+@[^\s@]+$/.test(user))
            return {plan: text.slice(0, separator).trim(), user};
    }
    return {plan: text, user: ''};
}

/**
 * Keep the cards of a provider whose fetch failed in the shape they had when
 * it was healthy.
 *
 * A failed status has no `workspace_id`, so `assignLayoutIds` would give it
 * the bare provider key: its saved `codex:<workspace>` entries would be
 * dropped as unknown ids and N workspace cards would collapse into one
 * header-only card at a default position.  Instead, every `key` status without
 * a workspace id is replaced, at the position of the first such status, by one
 * placeholder status per REMEMBERED workspace (`remembered`: `{id, label}` in
 * stable stored order) that no status with a workspace id covers, restricted
 * to `selectedIds` when that is not empty.  A placeholder is a copy of a
 * failed status (so its error is still reachable) carrying that workspace id
 * and, when known, its remembered label split into `plan` and `user` (see
 * splitWorkspaceLabel); `assignLayoutIds` then
 * gives it the same id as the healthy card.  Partial failure therefore turns
 * only the missing workspaces into placeholders and total failure turns every
 * selected remembered workspace into one.
 *
 * With no id-less status, no remembered workspace or nothing left to cover,
 * the statuses are returned unchanged (today's bare-key placeholder).  Pure:
 * returns a new array and never mutates its input.
 */
export function expandFailedWorkspaceStatuses(statuses, key, remembered = [], selectedIds = []) {
    const list = statuses ?? [];
    // Only a status that did not succeed can stand for missing workspaces: an
    // OK status whose account simply has no workspace id is a real card.
    const failed = list.filter(status =>
        status?.key === key && status.state !== 'ok' && !hasWorkspaceId(status));
    if (!failed.length)
        return list;
    const covered = new Set(list
        .filter(status => status?.key === key && hasWorkspaceId(status))
        .map(status => String(status.workspace_id)));
    const selected = new Set((selectedIds ?? []).map(String));
    const seen = new Set();
    const missing = [];
    for (const option of remembered ?? []) {
        const id = option?.id === undefined || option?.id === null ? '' : String(option.id);
        if (!id || seen.has(id) || covered.has(id))
            continue;
        seen.add(id);
        if (selected.size && !selected.has(id))
            continue;
        missing.push({id, label: option.label ? String(option.label) : ''});
    }
    if (!missing.length)
        return list;
    const placeholders = missing.map((workspace, index) => {
        const source = failed[index] ?? failed[0];
        const {plan, user} = splitWorkspaceLabel(workspace.label);
        return {
            ...source,
            workspace_id: workspace.id,
            ...(plan ? {plan} : {}),
            ...(user ? {user} : {}),
            placeholder: true,
        };
    });
    const result = [];
    let inserted = false;
    for (const status of list) {
        if (status?.key === key && !hasWorkspaceId(status)) {
            if (!inserted) {
                result.push(...placeholders);
                inserted = true;
            }
            continue;
        }
        result.push(status);
    }
    return result;
}

/**
 * Split the statuses of pool-split providers into one status per quota pool.
 *
 * A provider key in `splitKeys` (the set poolSplitKeys computes from the
 * saved layout and the remembered pools) whose status is ok becomes one
 * status per visible pool that account may show, from the `poolOptions`
 * entries (`{key, pool, workspace?}` objects) of its provider, in remembered
 * order.  Each status carries only that pool's metrics and `pool` set to its
 * name, so withPoolLayoutIds gives it the shared pool card id and the header
 * shows the pool name.  An entry without `workspace` applies to every
 * account; one with it only to that account, so two accounts with different
 * pool lists each keep only their own cards.  A hidden pool (`hidden-pools`)
 * and a pool the backend no longer reports get no status, even when the
 * payload still carries metrics for them.  A pool whose metrics were all
 * filtered out (hidden-metrics) keeps its status with an empty metric list,
 * so its card keeps its empty state instead of disappearing and a hidden
 * pool's metrics never return through a fallback.  A payload that carries no
 * pool identities at all (an older backend, or a provider without pools)
 * cannot be split and passes through unchanged, so an upgrade can never
 * blank a card.
 *
 * A failed status of a split provider becomes one placeholder per visible
 * remembered pool of that key, copying the failed status so its error stays
 * reachable, so every pool card keeps its saved id, position and shape while
 * the provider is down.  With no remembered pools the failed status passes
 * through unchanged.  A successful fetch reports every live pool, so there
 * is no placeholder for a remembered pool its ok status does not cover; the
 * card disappears and a later layout save prunes its entry
 * (mergeDisabledProviders).
 *
 * Pure: returns a new array and never mutates its input.
 */
export function expandPoolStatuses(
    statuses, splitKeys = [], poolOptions = [], allPoolOptions = poolOptions,
) {
    const list = statuses ?? [];
    const split = splitKeys instanceof Set ? splitKeys : new Set((splitKeys ?? []).map(String));
    if (!split.size)
        return list;
    const collect = source => {
        const byKey = new Map();
        for (const option of source ?? []) {
            if (!option || typeof option.key !== 'string' || typeof option.pool !== 'string'
                || !option.key || !option.pool || !split.has(option.key))
                continue;
            let options = byKey.get(option.key);
            if (!options) {
                options = [];
                byKey.set(option.key, options);
            }
            options.push(option);
        }
        return byKey;
    };
    const optionsByKey = collect(poolOptions);
    // The complete membership list, hidden pools included, tells an account
    // whose pools are all hidden apart from an account that has no pool
    // identity at all.
    const knownByKey = collect(allPoolOptions);
    // Account order per provider, for a stable suffix on a pool that several
    // accounts share: without user info, two same-pool cards would otherwise
    // carry the same title.
    const workspacesByKey = new Map();
    for (const status of list) {
        const key = String(status?.key ?? '');
        if (!key || status?.workspace_id === undefined || status?.workspace_id === null
            || String(status.workspace_id) === '')
            continue;
        let workspaces = workspacesByKey.get(key);
        if (!workspaces) {
            workspaces = [];
            workspacesByKey.set(key, workspaces);
        }
        const workspace = String(status.workspace_id);
        if (!workspaces.includes(workspace))
            workspaces.push(workspace);
    }
    for (const workspaces of workspacesByKey.values())
        workspaces.sort();
    // The derived label of a pool card: the pool name, plus a deterministic
    // account ordinal when more than one account can show that same pool.
    const poolLabelFor = (key, pool, workspace) => {
        const workspaces = workspacesByKey.get(key) ?? [];
        if (!workspace || workspaces.length < 2)
            return pool;
        const known = knownByKey.get(key) ?? optionsByKey.get(key) ?? [];
        const sharing = workspaces.filter(id => poolNamesFor(known, id).includes(pool));
        if (sharing.length < 2)
            return pool;
        return `${pool} \u00b7 ${sharing.indexOf(String(workspace)) + 1}`;
    };
    const result = [];
    for (const status of list) {
        const key = String(status?.key ?? '');
        if (!split.has(key)) {
            result.push(status);
            continue;
        }
        const options = optionsByKey.get(key) ?? [];
        const workspace = status?.workspace_id ?? '';
        // Pools this status may show.  An account-scoped pool list keeps a
        // card to the account that reports it; with no scoping every pool
        // applies (and the union keeps a status without a workspace id
        // usable).
        const allowed = poolNamesFor(options, workspace);
        if (!allowed.length) {
            // The account has known pools and every one of them is hidden:
            // it renders no card, and its metrics must not come back through
            // the merged fallback.  An account with no known pool identity
            // (an older backend) keeps that fallback.
            if (poolNamesFor(knownByKey.get(key) ?? options, workspace).length)
                continue;
            result.push(status);
            continue;
        }
        if (status?.state !== 'ok') {
            for (const pool of allowed) {
                result.push({
                    ...status,
                    pool,
                    poolLabel: poolLabelFor(key, pool, workspace),
                    metrics: [],
                    placeholder: true,
                });
            }
            continue;
        }
        const metrics = status.metrics ?? [];
        // Whether the payload supplied pool identities must be readable even
        // after every gauge was hidden (filterVisibleMetrics marks it), so a
        // split provider with no visible gauges keeps its per-pool cards
        // instead of collapsing to the merged card.
        const identified = status.has_pool_identities === true
            || metrics.some(metric => typeof metric?.pool === 'string' && metric.pool);
        if (!identified) {
            result.push(status);
            continue;
        }
        // One status per pool this account may show, even when every metric
        // of that pool was filtered out (hidden-metrics).  The card keeps its
        // empty state; a hidden pool's metrics are never exposed through a
        // fallback to the whole status.
        for (const pool of allowed) {
            result.push({
                ...status,
                pool,
                poolLabel: poolLabelFor(key, pool, workspace),
                metrics: metrics.filter(metric =>
                    typeof metric?.pool === 'string' && metric.pool === pool),
            });
        }
    }
    return result;
}

/**
 * Provider keys that are pool-split in the saved layout.  The one detection
 * rule: the popup and the layout page call it with the same remembered pool
 * list and the same account mapping, so they always agree.
 *
 * `layoutRaw` is the saved `popup-layout` JSON.  Ids are resolved over the
 * provider's full identity namespace (every remembered pool x every account,
 * see poolCardIds), then the saved entries are matched against the VALID
 * combinations: the (account, pool) pairs the remembered membership actually
 * reports.  `accountsByKey[key]` is either an array of resolved account
 * suffixes (no membership information: every generated combination counts) or
 * an object mapping each account's raw workspace id to its suffix, which is
 * membership-aware.  Matching generated ids (never parsing the saved suffix)
 * keeps detection consistent with rendering even when a pool name contains
 * `@` or the composed parts were truncated.
 *
 * `poolOptions` is the parsed `pool-options` list, complete: hidden pools are
 * included so their entries still validate.  Both callers then drop a split
 * provider with no visible pool (the editor and the popup compute the same
 * visible set), so a provider whose pool entries were all hidden does not
 * count as split and keeps its merged card.
 */
export function poolSplitKeys(layoutRaw, poolOptions = [], accountsByKey = {}) {
    const parsed = parseLayoutObject(layoutRaw);
    const entries = Array.isArray(parsed?.providers) ? parsed.providers : [];
    if (!entries.length)
        return new Set();
    const ids = new Set(entries
        .map(entry => (typeof entry?.id === 'string' ? entry.id : ''))
        .filter(Boolean));
    const optionsByKey = new Map();
    for (const option of poolOptions ?? []) {
        if (!option || typeof option.key !== 'string' || typeof option.pool !== 'string'
            || !option.key || !option.pool)
            continue;
        let options = optionsByKey.get(option.key);
        if (!options) {
            options = [];
            optionsByKey.set(option.key, options);
        }
        options.push(option);
    }
    const split = new Set();
    for (const [key, options] of optionsByKey) {
        const pools = poolNamesAcross(options);
        if (!pools.length)
            continue;
        const accounts = accountsByKey?.[key];
        const membership = accounts && !Array.isArray(accounts) && typeof accounts === 'object'
            ? accounts : null;
        const suffixes = membership
            ? [...new Set(Object.values(membership).map(String).filter(Boolean))]
            : Array.isArray(accounts)
                ? [...new Set(accounts.map(String).filter(Boolean))]
                : [];
        const cards = poolCardIds(
            key, pools, suffixes.length ? suffixes : null,
            poolCardHints(options, membership));
        let valid;
        if (!membership) {
            // No membership information: every generated combination counts.
            valid = [...cards.values()];
        } else {
            valid = [];
            for (const [workspace, suffix] of Object.entries(membership)) {
                for (const pool of poolNamesFor(options, workspace))
                    valid.push(cards.get(poolCardKey(String(suffix), pool)));
            }
        }
        if (valid.some(id => id && ids.has(id)))
            split.add(key);
    }
    return split;
}

export function normalizeLayoutColumns(value, fallback = DEFAULT_LAYOUT_COLUMNS) {
    const parsed = Math.trunc(Number(value));
    if (!Number.isFinite(parsed))
        return fallback;
    return Math.max(1, Math.min(MAX_LAYOUT_COLUMNS, parsed));
}

/**
 * Keep the user's metric order, but never show a metric that the provider no
 * longer reports.  New metrics are appended in the order the backend returned
 * them.  When the available list is empty (preferences before the first popup
 * fetch), the saved order is preserved as-is.
 */
export function normalizeMetricOrder(order, available = []) {
    const availableList = [];
    const availableSet = new Set();
    for (const label of available ?? []) {
        if (typeof label !== 'string' || !label || availableSet.has(label))
            continue;
        availableSet.add(label);
        availableList.push(label);
    }

    const result = [];
    const seen = new Set();
    for (const label of order ?? []) {
        if (typeof label !== 'string' || !label || seen.has(label))
            continue;
        if (availableList.length && !availableSet.has(label))
            continue;
        seen.add(label);
        result.push(label);
    }
    for (const label of availableList) {
        if (!seen.has(label)) {
            seen.add(label);
            result.push(label);
        }
    }
    return result;
}

/**
 * The card's effective shape.  A two-gauge provider asked for three columns
 * still occupies two columns: the card wraps its content instead of leaving an
 * empty third cell.
 */
export function providerGridSpan(provider, availableMetrics = null, columns = DEFAULT_LAYOUT_COLUMNS) {
    const gridColumns = normalizeLayoutColumns(columns);
    const detected = Array.isArray(availableMetrics);
    const order = detected && !availableMetrics.length
        ? []
        : normalizeMetricOrder(provider?.order, detected ? availableMetrics : []);
    const count = order.length;
    const requested = normalizeLayoutColumns(provider?.gaugeColumns, gridColumns);
    if (!count && availableMetrics === PREVIEW_METRICS_UNAVAILABLE) {
        // Reserve a row for the placeholder and room for the provider title.
        return {order, gaugeColumns: requested, gaugeRows: 1, w: Math.min(2, gridColumns), h: 2};
    }
    const gaugeColumns = count
        ? Math.min(requested, gridColumns, count)
        : 1;
    const gaugeRows = count ? Math.ceil(count / gaugeColumns) : 0;
    return {
        order,
        gaugeColumns,
        gaugeRows,
        w: gaugeColumns,
        h: 1 + gaugeRows,
    };
}

function ensureRows(occupied, row, columns) {
    // Hard bound: every allocated row is below MAX_LAYOUT_ROW, so a bad
    // coordinate never turns into a multi-million row allocation and every
    // caller below can index the rows it asked for (all of them clamp first).
    const last = Math.min(row, MAX_LAYOUT_ROW - 1);
    while (occupied.length <= last)
        occupied.push(Array(columns).fill(false));
}

function canPlace(occupied, row, col, w, h, columns) {
    if (col < 0 || row < 0 || col + w > columns || row + h > MAX_LAYOUT_ROW)
        return false;
    ensureRows(occupied, row + h - 1, columns);
    for (let y = row; y < row + h; y++) {
        for (let x = col; x < col + w; x++) {
            if (occupied[y][x])
                return false;
        }
    }
    return true;
}

function markPlaced(occupied, row, col, w, h, columns) {
    ensureRows(occupied, row + h - 1, columns);
    for (let y = row; y < row + h; y++) {
        for (let x = col; x < col + w; x++)
            occupied[y][x] = true;
    }
}

function firstFreeSlot(occupied, w, h, columns) {
    for (let row = 0; row + h <= MAX_LAYOUT_ROW; row++) {
        for (let col = 0; col + w <= columns; col++) {
            if (canPlace(occupied, row, col, w, h, columns))
                return {col, row};
        }
    }
    // Grid full (only reachable with absurd provider counts or a card taller
    // than every free gap): clamp.  The card goes to the last row it can occupy
    // without leaving the grid, in column 0, overlapping whatever is there.
    // Callers guarantee h <= MAX_LAYOUT_ROW, so this is always in bounds.
    return {col: 0, row: MAX_LAYOUT_ROW - h};
}

/**
 * providerGridSpan, bounded so the card fits the grid: gauges past the last
 * row the grid can hold are dropped from the card (a defined, deterministic
 * rule for hand-edited or absurd layouts), keeping h <= MAX_LAYOUT_ROW.
 */
function boundedGridSpan(provider, availableMetrics, columns) {
    const span = providerGridSpan(provider, availableMetrics, columns);
    if (span.h <= MAX_LAYOUT_ROW)
        return span;
    const order = span.order.slice(0, (MAX_LAYOUT_ROW - 1) * span.gaugeColumns);
    return {
        ...span,
        order,
        gaugeRows: Math.ceil(order.length / span.gaugeColumns),
        h: 1 + Math.ceil(order.length / span.gaugeColumns),
    };
}

function availableFor(metricsByProvider, id) {
    return metricsByProvider.has(id) ? metricsByProvider.get(id) : null;
}

/**
 * Resolve every provider to a non-overlapping grid rectangle.  Explicit
 * positions from the editor are kept when they fit; stale or colliding
 * positions are packed into the first free slot in provider order.
 */
export function packLayout(layout, metricsByProvider = new Map(), options = {}) {
    const columns = normalizeLayoutColumns(layout?.columns ?? options.columns);
    const providers = [];
    const occupied = [];

    for (const provider of layout?.providers ?? []) {
        if (!provider || typeof provider.id !== 'string' || !provider.id)
            continue;
        const available = availableFor(metricsByProvider, provider.id);
        const span = boundedGridSpan(provider, available, columns);
        const requestedCol = clampGridCoordinate(provider.col, columns - 1);
        const requestedRow = clampGridCoordinate(provider.row, MAX_LAYOUT_ROW);
        let position = null;
        if (requestedCol !== null && requestedRow !== null
            && canPlace(occupied, requestedRow, requestedCol, span.w, span.h, columns)) {
            position = {col: requestedCol, row: requestedRow};
        } else {
            position = firstFreeSlot(occupied, span.w, span.h, columns);
        }
        markPlaced(occupied, position.row, position.col, span.w, span.h, columns);
        providers.push({
            ...provider,
            col: position.col,
            row: position.row,
            w: span.w,
            h: span.h,
            order: span.order,
            gaugeColumns: span.gaugeColumns,
        });
    }

    // Drop rows that no card occupies.  Without this, shrinking a card from
    // three gauge rows to two leaves a blank row behind and the next card
    // starts far below the previous group.
    const rowMap = new Map();
    let nextRow = 0;
    for (let row = 0; row < occupied.length; row++) {
        if (occupied[row].some(Boolean))
            rowMap.set(row, nextRow++);
    }
    for (const provider of providers)
        provider.row = rowMap.get(provider.row) ?? provider.row;

    return {
        version: LAYOUT_VERSION,
        columns,
        providers,
    };
}

export function defaultLayout(providerIds = [], metricsByProvider = new Map(), options = {}) {
    const columns = normalizeLayoutColumns(options.columns);
    const gaugeColumns = normalizeLayoutColumns(options.gaugeColumns, columns);
    const providers = [];
    for (const id of providerIds ?? []) {
        if (typeof id !== 'string' || !id)
            continue;
        providers.push({id, gaugeColumns});
    }
    return packLayout({version: LAYOUT_VERSION, columns, providers}, metricsByProvider, options);
}

/** `entries` without the col/row of cards that no longer fit in `columns`. */
export function dropUnfitPositions(entries, metrics, columns) {
    return entries.map(entry => {
        if (!entry || !Number.isInteger(entry.col))
            return entry;
        const available = metrics.has(entry.id) ? metrics.get(entry.id) : null;
        const span = providerGridSpan(entry, available, columns);
        if (entry.col + span.w <= columns)
            return entry;
        const {col: _col, row: _row, ...rest} = entry;
        return rest;
    });
}

/**
 * A parsed layout object at exactly `columns` grid columns.  `columns` is the
 * user's maximum (the `layout-columns` setting), never derived from the saved
 * layout or its cards: the count stored inside the layout is overridden, and
 * cards that no longer fit where they were lose their position so the packer
 * re-places them.  This is the one rule the popup and the settings page share.
 */
export function fitParsedLayout(parsed, metrics, columns) {
    const count = normalizeLayoutColumns(columns);
    return {
        ...parsed,
        columns: count,
        providers: dropUnfitPositions(parsed.providers, metrics, count),
    };
}

function parseLayoutObject(raw) {
    if (!raw || typeof raw !== 'string')
        return null;
    let parsed;
    try {
        parsed = JSON.parse(raw);
    } catch (_error) {
        return null;
    }
    if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.providers))
        return null;
    return parsed;
}

/**
 * parseLayout for a caller that owns the column count (`options.columns`, the
 * `layout-columns` setting): a saved layout's own count is ignored and the
 * result is exactly that wide.  Unparseable input falls back to the default
 * layout, as parseLayout does.
 */
export function parseLayoutAtColumns(raw, providerIds = [], metricsByProvider = new Map(), options = {}) {
    const parsed = parseLayoutObject(raw);
    if (!parsed)
        return defaultLayout(providerIds, metricsByProvider, options);
    return resolveParsedLayout(
        fitParsedLayout(parsed, metricsByProvider, options.columns),
        providerIds, metricsByProvider, options);
}

/**
 * Parse the saved JSON.  Invalid JSON, unknown providers, and stale metric
 * labels are tolerated so an interrupted upgrade never hides a provider.  The
 * column count stored in the layout wins over `options.columns`; use
 * parseLayoutAtColumns when the caller's count must win.
 */
export function parseLayout(raw, providerIds = [], metricsByProvider = new Map(), options = {}) {
    const parsed = parseLayoutObject(raw);
    if (!parsed)
        return defaultLayout(providerIds, metricsByProvider, options);
    return resolveParsedLayout(parsed, providerIds, metricsByProvider, options);
}

function resolveParsedLayout(parsed, providerIds, metricsByProvider, options) {
    const columns = normalizeLayoutColumns(parsed.columns ?? options.columns);
    const gaugeDefault = normalizeLayoutColumns(options.gaugeColumns, columns);
    const known = new Set(providerIds ?? []);
    const byId = new Map();
    const ordered = [];

    for (const entry of parsed.providers) {
        if (!entry || typeof entry.id !== 'string' || !known.has(entry.id) || byId.has(entry.id))
            continue;
        byId.set(entry.id, entry);
        ordered.push(entry.id);
    }
    for (const id of providerIds ?? []) {
        if (!byId.has(id))
            ordered.push(id);
    }

    const providers = ordered.map(id => {
        const entry = byId.get(id) ?? {};
        const provider = {
            id,
            gaugeColumns: normalizeLayoutColumns(entry.gaugeColumns ?? gaugeDefault, columns),
            order: entry.order,
        };
        const title = normalizeCardTitle(entry.title);
        if (title)
            provider.title = title;
        const col = clampGridCoordinate(entry.col, columns - 1);
        const row = clampGridCoordinate(entry.row, MAX_LAYOUT_ROW);
        if (col !== null)
            provider.col = col;
        if (row !== null)
            provider.row = row;
        return provider;
    });

    return packLayout({version: LAYOUT_VERSION, columns, providers}, metricsByProvider, options);
}

export function layoutToJson(layout) {
    return JSON.stringify(layout ?? {});
}

function sum(values, start = 0, count = values.length) {
    let total = 0;
    for (let i = start; i < start + count; i++)
        total += values[i] ?? 0;
    return total;
}

/**
 * Pixel geometry for the global grid.  Row heights are content-driven: a row
 * containing a provider header is at least headerHeight tall, and a row
 * containing gauges is at least cellHeight tall.  Cards spanning several rows
 * sum those row heights, so gauges in different cards still share row tracks.
 * `options.cellHeightFor(providerId, label)` may return a taller content height
 * (without padding) for one gauge, such as a wrapped text-only metric; its row
 * grows to fit it and every other cell of that row follows.
 */
export function layoutGrid(layout, metricsByProvider = new Map(), options = {}) {
    const columns = normalizeLayoutColumns(layout?.columns ?? options.columns);
    const cellWidth = Math.max(1, Number(options.cellWidth) || 1);
    const columnGap = Math.max(0, Number(options.columnGap) || 0);
    const rowGap = Math.max(0, Number(options.rowGap) || 0);
    const headerHeight = Math.max(0, Number(options.headerHeight) || 0);
    const cellHeight = Math.max(0, Number(options.cellHeight) || 0);
    const padding = Math.max(0, Number(options.padding) || 0);
    const cardGap = Math.max(0, Number(options.cardGap) || 0);
    const cellHeightFor = typeof options.cellHeightFor === 'function'
        ? options.cellHeightFor
        : null;

    // Always pack: it is idempotent for an already packed layout and layouts
    // are a few dozen cards, so there is no cached "already packed" shortcut.
    const packed = packLayout(layout ?? {columns, providers: []}, metricsByProvider, {columns});
    const rowHeights = [];
    const resolved = [];
    for (const provider of packed.providers) {
        while (rowHeights.length < provider.row + provider.h)
            rowHeights.push(0);
        rowHeights[provider.row] = Math.max(rowHeights[provider.row], headerHeight);
        for (let i = 1; i < provider.h; i++)
            rowHeights[provider.row + i] = Math.max(rowHeights[provider.row + i], cellHeight);
        if (cellHeightFor) {
            provider.order.forEach((label, index) => {
                const row = provider.row + 1 + Math.floor(index / provider.gaugeColumns);
                const wanted = (Number(cellHeightFor(provider.id, label)) || 0) + 2 * padding;
                rowHeights[row] = Math.max(rowHeights[row], wanted);
            });
        }
        resolved.push({...provider, gaugeRows: provider.h - 1});
    }

    const rowOffsets = [];
    let cursor = 0;
    for (let row = 0; row < rowHeights.length; row++) {
        rowOffsets[row] = cursor;
        cursor += rowHeights[row] + (row < rowHeights.length - 1 ? rowGap : 0);
    }

    const providers = resolved.map(provider => {
        const x = provider.col * (cellWidth + columnGap);
        const y = rowOffsets[provider.row] ?? 0;
        const width = provider.w * cellWidth + (provider.w - 1) * columnGap;
        const height = sum(rowHeights, provider.row, provider.h)
            + (provider.h - 1) * rowGap;
        // Text must land on whole pixels.  Fractional positions (e.g. an odd
        // card gap divided by two) make GNOME Shell's text rendering look
        // twisted and colour-fringed at these small font sizes.
        const snap = value => Math.round(value);
        const cardX = snap(x + cardGap / 2);
        const cardY = snap(y + cardGap / 2);
        const cardWidth = Math.max(1, snap(width - cardGap));
        const cardHeight = Math.max(1, snap(height - cardGap));
        const contentX = cardX;
        const gauges = provider.order.map((label, index) => {
            const gaugeRow = provider.row + 1 + Math.floor(index / provider.gaugeColumns);
            return {
                label,
                x: snap(contentX + padding
                    + (index % provider.gaugeColumns) * (cellWidth + columnGap)),
                y: snap((rowOffsets[gaugeRow] ?? 0) + cardGap / 2 + padding),
                width: Math.max(1, snap(cellWidth - 2 * padding)),
                height: Math.max(1, snap((rowHeights[gaugeRow] ?? cellHeight) - 2 * padding)),
            };
        });
        const hasPlaceholder = provider.gaugeRows > 0 && !gauges.length;
        // Leave more room for the provider title on a narrow placeholder card.
        const horizontalPadding = hasPlaceholder ? Math.min(padding, 6) : padding;
        const placeholder = hasPlaceholder ? {
            x: snap(contentX + horizontalPadding),
            y: snap((rowOffsets[provider.row + 1] ?? 0) + cardGap / 2 + padding),
            width: Math.max(1, snap(cardWidth - 2 * horizontalPadding)),
            height: Math.max(1, snap(rowHeights[provider.row + 1] - 2 * padding)),
        } : null;
        return {
            ...provider,
            x,
            y,
            width,
            height,
            card: {
                x: cardX,
                y: cardY,
                width: cardWidth,
                height: cardHeight,
            },
            header: {
                x: snap(contentX + horizontalPadding),
                y: snap(y + cardGap / 2 + padding),
                width: Math.max(1, snap(cardWidth - 2 * horizontalPadding)),
                height: Math.max(1, snap((rowHeights[provider.row] ?? headerHeight) - 2 * padding)),
            },
            gauges,
            placeholder,
        };
    });

    return {
        columns,
        rows: rowHeights.length,
        rowHeights,
        padding,
        cardGap,
        width: columns * cellWidth + (columns - 1) * columnGap,
        height: cursor,
        providers,
    };
}

export function moveGauge(layout, providerId, fromIndex, toIndex) {
    const providers = (layout?.providers ?? []).map(provider => {
        if (provider.id !== providerId)
            return provider;
        const order = [...(provider.order ?? [])];
        if (fromIndex < 0 || fromIndex >= order.length)
            return provider;
        const target = Math.max(0, Math.min(order.length - 1, toIndex));
        const [moved] = order.splice(fromIndex, 1);
        order.splice(target, 0, moved);
        return {...provider, order};
    });
    return {...layout, providers};
}

/**
 * Drop a card at an explicit grid cell.  The dropped card wins
 * collisions: it is placed first and any card it lands on is re-packed
 * around it.  A provider missing from the layout is added (drag from the
 * "hidden" tray).
 */
export function placeProvider(layout, id, col, row, metricsByProvider = new Map(), options = {}) {
    const providers = (layout?.providers ?? []).map(provider => ({...provider}));
    const index = providers.findIndex(provider => provider.id === id);
    const columns = normalizeLayoutColumns(layout?.columns ?? options.columns);
    const entry = index >= 0
        ? providers.splice(index, 1)[0]
        : {
            id,
            gaugeColumns: normalizeLayoutColumns(options.gaugeColumns ?? columns, columns),
        };
    providers.unshift({...entry, col: Math.max(0, Math.trunc(col)), row: Math.max(0, Math.trunc(row))});
    return packLayout({...layout, columns, providers}, metricsByProvider, {...options, columns});
}

export function removeProvider(layout, id) {
    return {
        ...layout,
        providers: (layout?.providers ?? []).filter(provider => provider.id !== id),
    };
}

/** Put a gauge label at an index inside its card (re-showing a hidden gauge). */
export function insertGauge(layout, providerId, label, index) {
    const columns = normalizeLayoutColumns(layout?.columns);
    const providers = (layout?.providers ?? []).map(provider => {
        if (provider.id !== providerId)
            return provider;
        const previousOrder = (provider.order ?? []).filter(item => item !== label);
        const order = [...previousOrder];
        const target = Math.max(0, Math.min(order.length, Math.trunc(index)));
        order.splice(target, 0, label);
        const wasSingleRow = (provider.gaugeColumns ?? 1) >= previousOrder.length;
        const gaugeColumns = wasSingleRow
            ? Math.min(columns, order.length)
            : provider.gaugeColumns;
        return {...provider, gaugeColumns, order};
    });
    return {...layout, providers};
}

/** Provider ids in visual reading order: top to bottom, then left to right. */
export function layoutReadingOrder(layout) {
    return [...(layout?.providers ?? [])]
        .sort((a, b) => (a.row ?? 0) - (b.row ?? 0) || (a.col ?? 0) - (b.col ?? 0))
        .map(provider => provider.id);
}

export function setProviderGaugeColumns(layout, providerId, gaugeColumns, columns = layout?.columns) {
    const providers = (layout?.providers ?? []).map(provider =>
        provider.id === providerId
            ? {...provider, gaugeColumns: normalizeLayoutColumns(gaugeColumns, columns)}
            : provider);
    return {...layout, providers};
}

/**
 * `layout` with the custom label of one card set to `title`.  An empty or
 * whitespace-only value removes the override, so the card falls back to its
 * derived label; the field is omitted rather than stored empty.
 */
export function setProviderTitle(layout, providerId, title) {
    const normalized = normalizeCardTitle(title);
    const providers = (layout?.providers ?? []).map(provider => {
        if (provider.id !== providerId)
            return provider;
        if (normalized)
            return {...provider, title: normalized};
        const {title: _title, ...rest} = provider;
        return rest;
    });
    return {...layout, providers};
}
