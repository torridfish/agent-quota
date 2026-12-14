// Provider popup header helpers.
//
// The popup shows the plan next to the provider icon because the icon already
// identifies the provider. `showOrgName` only changes presentation: for
// Claude/Codex it removes the trailing "(workspace)" from Team/Business plan
// labels. Payloads, caches, and CLI output are never rewritten.  A custom card
// label, when the user saved one, replaces the plan/name text; hide-title
// hides the custom label too.

const ORG_PLAN_PROVIDERS = new Set(['claude', 'codex']);
const ORG_SUFFIX = /\s*\([^()]*\)\s*$/;

export function providerPlan(status, showOrgName = true) {
    const plan = status?.plan || status?.name || '';
    // A saved Codex account title is user text, not a workspace plan: hiding
    // organization names must not strip a parenthesized part of it.
    if (showOrgName || !ORG_PLAN_PROVIDERS.has(status?.key) || status?.account === true)
        return plan;
    // A saved Claude account title occupies the plan field, and it is the
    // user's own text: "Work (EU)" must not become "Work" (it would then be
    // indistinguishable from "Work (US)").  The single browser account has no
    // workspace id and still gets the Claude org suffix removed.
    if (status?.key === 'claude' && status.workspace_id)
        return plan;
    return plan.replace(ORG_SUFFIX, '').trim();
}

export function providerUser(status, showUserInfo = true) {
    if (!showUserInfo)
        return '';
    return status?.user || '';
}

export function providerHeaderLabels(status, {
    showCardTitle = true,
    showOrgName = true,
    showUserInfo = true,
    customTitle = '',
} = {}) {
    if (!showCardTitle)
        return {title: '', user: ''};
    // A custom label replaces the derived plan/name; the user label is a
    // separate column and stays governed by showUserInfo.
    // A pool-split card derives its label from the quota pool it shows; the
    // plan keeps driving the top-bar pin scope (see topbarMetricKey) and the
    // merged card keeps its plan label.
    // A pool card derives its label from the pool it shows; the pool status
    // carries `poolLabel`, which adds a stable account ordinal when several
    // accounts share that pool (so the cards stay distinguishable when user
    // info is hidden).
    const poolTitle = typeof status?.poolLabel === 'string' && status.poolLabel
        ? status.poolLabel
        : (typeof status?.pool === 'string' ? status.pool : '');
    return {
        title: customTitle || poolTitle || providerPlan(status, showOrgName),
        user: providerUser(status, showUserInfo),
    };
}

/** Compare the natural width of the icon and title with the header width. */
export function providerTitleOverflows(span, titleRowWidth, headerWidth) {
    return span === 1 && titleRowWidth > headerWidth;
}

/** The failure reason that appears when the pointer is over the header. */
export function providerFailureMessage(status) {
    if (!status || status.state === 'ok' || !status.error)
        return '';
    return String(status.error);
}
