import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

const source = readFileSync(
    new URL('../gnome-shell-extension/workspace-selection.js', import.meta.url),
    'utf8',
);
const encoded = Buffer.from(source).toString('base64');
const {
    effectiveWorkspaceIds,
    filterCodexStatuses,
    selectionAfterWorkspaceToggle,
} = await import(`data:text/javascript;base64,${encoded}`);

test('workspace filtering retains Codex errors and other providers', () => {
    const statuses = [
        {key: 'codex', state: 'ok', workspace_id: 'a'},
        {key: 'codex', state: 'ok', workspace_id: 'b'},
        {key: 'codex', state: 'auth_err', workspace_id: ''},
        {key: 'claude', state: 'ok', workspace_id: ''},
    ];

    assert.deepEqual(filterCodexStatuses(statuses, ['a', 'b'], ['a']), [
        statuses[0],
        statuses[2],
        statuses[3],
    ]);
});

test('empty workspace selection keeps every status', () => {
    const statuses = [{key: 'codex', state: 'ok', workspace_id: 'a'}];

    assert.strictEqual(filterCodexStatuses(statuses, ['a'], []), statuses);
});

test('workspace toggles preserve temporarily unavailable selections', () => {
    assert.deepEqual(
        selectionAfterWorkspaceToggle(['a', 'b'], ['a', 'stale'], 'b', true),
        ['a', 'b', 'stale'],
    );
});

test('selecting every known workspace normalizes to show all', () => {
    assert.deepEqual(
        selectionAfterWorkspaceToggle(['a', 'b'], ['a'], 'b', true),
        [],
    );
});

test('the final visible workspace cannot be deselected', () => {
    assert.equal(
        selectionAfterWorkspaceToggle(['a', 'b'], ['a', 'stale'], 'a', false),
        null,
    );
});

test('stale-only workspace selection shows every available workspace', () => {
    const statuses = [
        {key: 'codex', state: 'ok', workspace_id: 'a'},
        {key: 'codex', state: 'ok', workspace_id: 'b'},
        {key: 'codex', state: 'auth_err', workspace_id: ''},
        {key: 'claude', state: 'ok', workspace_id: ''},
    ];

    assert.deepEqual(filterCodexStatuses(statuses, ['a', 'b'], ['gone', 'stale']), statuses);
});

test('a partly stale workspace selection shows only the valid ids', () => {
    const statuses = [
        {key: 'codex', state: 'ok', workspace_id: 'a'},
        {key: 'codex', state: 'ok', workspace_id: 'b'},
        {key: 'claude', state: 'ok', workspace_id: ''},
    ];

    assert.deepEqual(filterCodexStatuses(statuses, ['a', 'b'], ['b', 'gone']), [
        statuses[1],
        statuses[2],
    ]);
});

test('a selected workspace that failed this cycle stays selected and hides the others', () => {
    const ok = id => ({key: 'codex', state: 'ok', workspace_id: id});
    const statuses = [
        {key: 'codex', state: 'auth_err', workspace_id: ''},
        ok('B'),
        ok('C'),
    ];

    // Remembered A, B, C; only A is selected and its fetch failed: the
    // selection still resolves to A, so B and C stay hidden and only the
    // failed status (the placeholder for A) is left.
    assert.deepEqual(filterCodexStatuses(statuses, ['A', 'B', 'C'], ['A']), [statuses[0]]);
    // The shared rule says the same thing the popup uses for its placeholders.
    assert.deepEqual(effectiveWorkspaceIds(['A', 'B', 'C'], ['A']), ['A']);
});

test('a selection absent from every remembered id falls back to all remembered workspaces', () => {
    const ok = id => ({key: 'codex', state: 'ok', workspace_id: id});
    const statuses = [
        {key: 'codex', state: 'auth_err', workspace_id: ''},
        ok('B'),
        ok('C'),
    ];

    assert.deepEqual(filterCodexStatuses(statuses, ['A', 'B', 'C'], ['gone']), statuses);
});

test('with nothing remembered yet the OK statuses stand in for the remembered ids', () => {
    const statuses = [
        {key: 'codex', state: 'ok', workspace_id: 'a'},
        {key: 'codex', state: 'ok', workspace_id: 'b'},
    ];

    assert.deepEqual(filterCodexStatuses(statuses, [], ['b']), [statuses[1]]);
    assert.deepEqual(filterCodexStatuses(statuses, [], ['gone']), statuses);
});

test('failed Codex statuses are always kept by the filter', () => {
    const statuses = [
        {key: 'codex', state: 'ok', workspace_id: 'a'},
        {key: 'codex', state: 'auth_err', workspace_id: 'b'},
    ];

    assert.deepEqual(filterCodexStatuses(statuses, ['a', 'b'], ['a']), statuses);
});

test('ambient Codex statuses survive saved workspace selections in both states', () => {
    const statuses = [
        {key: 'codex', state: 'ok', workspace_id: '', account: false, source: 'codex-home'},
        {key: 'codex', state: 'ok', workspace_id: 'cli', account: false, source: 'codex-home'},
        {key: 'codex', state: 'ok', workspace_id: 'ws-a', account: false},
    ];
    for (const selected of [[], ['ws-a'], ['cli']]) {
        const filtered = filterCodexStatuses(statuses, ['ws-a'], selected);
        assert.ok(filtered.includes(statuses[0]));
        assert.ok(filtered.includes(statuses[1]));
    }
    // A stale remembered "cli" entry is not needed once the ambient status has
    // the empty workspace id; browser workspace filtering is unchanged.
    assert.deepEqual(
        filterCodexStatuses([statuses[2]], ['ws-a'], ['ws-a']),
        [statuses[2]]);
});

test('the toggle baseline is the displayed selection, also for stale-only ids', () => {
    // codex-workspaces=['old'] with remembered a, b displays both on.
    assert.deepEqual(effectiveWorkspaceIds(['a', 'b'], ['old']), ['a', 'b']);
    // Turning b off from that display leaves a selected, not "nothing visible".
    assert.deepEqual(selectionAfterWorkspaceToggle(['a', 'b'], ['old'], 'b', false), ['a']);
    assert.deepEqual(selectionAfterWorkspaceToggle(['a', 'b'], ['old'], 'a', false), ['b']);
    // Turning an already-displayed workspace on normalises to "show all".
    assert.deepEqual(selectionAfterWorkspaceToggle(['a', 'b'], ['old'], 'b', true), []);
    // A partly stale selection still keeps its unavailable id.
    assert.deepEqual(
        selectionAfterWorkspaceToggle(['a', 'b', 'c'], ['a', 'old'], 'b', true),
        ['a', 'b', 'old'],
    );
});

test('effectiveWorkspaceIds is the one rule for empty, partial and stale selections', () => {
    assert.deepEqual(effectiveWorkspaceIds(['a', 'b'], []), ['a', 'b']);
    assert.deepEqual(effectiveWorkspaceIds(['a', 'b'], ['b', 'gone']), ['b']);
    assert.deepEqual(effectiveWorkspaceIds(['a', 'b'], ['gone']), ['a', 'b']);
    assert.deepEqual(effectiveWorkspaceIds([], ['gone']), []);
    assert.deepEqual(effectiveWorkspaceIds(['a', 'a', 'b'], ['gone']), ['a', 'b']);
});

const {
    filterHiddenAccounts,
    hiddenAccountsAfterToggle,
    hiddenAccountsWithShown,
    shownAccountIds,
} = await import(`data:text/javascript;base64,${encoded}`);

test('filterHiddenAccounts drops hidden account cards and keeps everything else', () => {
    const statuses = [
        {key: 'go', state: 'ok', workspace_id: 'Work'},
        {key: 'go', state: 'api_err', workspace_id: 'Home'},
        {key: 'go', state: 'ok', workspace_id: ''},
        {key: 'codex', state: 'ok', workspace_id: 'Work'},
        {key: 'claude', state: 'ok', workspace_id: ''},
    ];
    assert.deepEqual(filterHiddenAccounts(statuses, ['go:Home', 'codex:Work']),
        [statuses[0], statuses[2], statuses[3], statuses[4]]);
    assert.equal(filterHiddenAccounts(statuses, []), statuses);
    // Hiding every account of a provider shows all of them.
    assert.deepEqual(filterHiddenAccounts(statuses, ['go:Home', 'go:Work']), statuses);
});

test('shownAccountIds treats a workspace id with a colon as one id', () => {
    assert.deepEqual(shownAccountIds('go', ['a:b', 'c'], ['go:a:b']), ['c']);
});

test('hiddenAccountsWithShown rewrites only the entries of one provider', () => {
    assert.deepEqual(
        hiddenAccountsWithShown('go', ['Work', 'Home'], ['zen:x', 'go:Gone', 'go:Work'], ['Work']),
        ['zen:x', 'go:Home']);
});

test('hiddenAccountsAfterToggle starts from the displayed set and keeps one account shown', () => {
    assert.deepEqual(hiddenAccountsAfterToggle('go', ['Work', 'Home'], [], 'Home', false), ['go:Home']);
    assert.equal(hiddenAccountsAfterToggle('go', ['Work', 'Home'], ['go:Home'], 'Work', false), null);
    // A list that hides every account displays all, so hiding one hides only it.
    assert.deepEqual(
        hiddenAccountsAfterToggle('go', ['Work', 'Home'], ['go:Work', 'go:Home'], 'Home', false),
        ['go:Home']);
    assert.deepEqual(hiddenAccountsAfterToggle('go', ['Work', 'Home'], ['go:Home'], 'Home', true), []);
});

const {prunedHiddenAccounts} = await import(`data:text/javascript;base64,${encoded}`);

test('prunedHiddenAccounts drops gone accounts and every entry below two accounts', () => {
    const configured = ['zen:x', 'go:Work', 'go:Gone'];
    assert.deepEqual(prunedHiddenAccounts('go', ['Work', 'Home'], configured), ['zen:x', 'go:Work']);
    assert.deepEqual(prunedHiddenAccounts('go', ['Home'], ['go:Home', 'zen:x']), ['zen:x']);
    assert.deepEqual(prunedHiddenAccounts('go', [], configured), ['zen:x']);
});

test('prunedHiddenAccounts drops every entry when the kept entries hide all accounts', () => {
    // Work was the only shown account and it was removed: Home and Lab show
    // now, and must not be hidden again when a third account is added.
    const configured = ['zen:x', 'go:Home', 'go:Lab'];
    assert.deepEqual(prunedHiddenAccounts('go', ['Home', 'Lab'], configured), ['zen:x']);
    assert.deepEqual(prunedHiddenAccounts('go', ['Home', 'Lab', 'New'], configured), configured);
});

test('saved Codex accounts are account cards; browser workspaces are not', () => {
    const statuses = [
        {key: 'codex', state: 'ok', workspace_id: 'ws-1', account: false},
        {key: 'codex', state: 'ok', workspace_id: 'fp1', account: true, plan: 'Work'},
        {key: 'codex', state: 'ok', workspace_id: 'fp2', account: true, plan: 'Home'},
        {key: 'go', state: 'ok', workspace_id: 'Work'},
    ];
    // The workspace selection never touches saved-account cards.
    assert.deepEqual(filterCodexStatuses(statuses, ['ws-1'], ['ws-1']), statuses);
    // hidden-accounts does: hiding one Codex account hides only it, and the
    // workspace card is never an account.
    assert.deepEqual(
        filterHiddenAccounts(statuses, ['codex:fp1', 'codex:ws-1']),
        [statuses[0], statuses[2], statuses[3]]);
    assert.deepEqual(
        filterHiddenAccounts(statuses, ['codex:fp1', 'codex:fp2']), statuses);
    assert.deepEqual(
        hiddenAccountsAfterToggle('codex', ['fp1', 'fp2'], [], 'fp2', false),
        ['codex:fp2']);
});
