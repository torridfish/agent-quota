import Cairo from 'cairo';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Pango from 'gi://Pango';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

import {
    effectiveWorkspaceIds,
    filterCodexStatuses,
    filterHiddenAccounts,
    filterHiddenPoolMetrics,
    isPoolHidden,
} from './workspace-selection.js';
import {
    resetText,
    resetTextGlobal,
    shouldShowReset,
    shouldShowResetGlobal,
} from './reset-display.js';
import {providerFailureMessage, providerHeaderLabels, providerTitleOverflows} from './provider-header.js';
import {
    accountLayoutIdMap,
    assignLayoutIds,
    expandFailedWorkspaceStatuses,
    expandPoolStatuses,
    layoutGrid,
    migrateAccountTitleHiddenEntries,
    migrateAccountTitleLayoutJson,
    migrateAccountTitleTopbarPins,
    migrateBareAccountLayoutJson,
    migrateBareProviderLayoutJson,
    migratePoolNameSettings,
    LAYOUT_ID_SUFFIX_MAX,
    parseLayoutAtColumns,
    poolCardKey,
    poolNamesAcross,
    poolSplitKeys,
    refreshPoolOptionSuffixes,
    withAccountLayoutIds,
    withPoolLayoutIds,
} from './layout-model.js';
import {
    circleGaugeLayout,
    circlePercentText,
    createMetricLabelMigrator,
    displayMetricValue,
    filterVisibleMetrics,
    flooredPercent,
    gaugeArcAngles,
    gaugeHoverText,
    GAUGE_END_ANGLE,
    GAUGE_START_ANGLE,
    isPercentageMetric,
    isRetiredMetricLabel,
    meterFillColor,
    mergeMetricOptions,
    mergePoolOptions,
    mergeWorkspaceOptions,
    parsePoolOptions,
    parseWorkspaceOptions,
    normalizeGaugePercentMode,
    orderProviderStatuses,
    poolMetricLabels,
    stateFromRemaining,
    textMetricCellHeight,
    topbarIconState,
    topbarMetricKey,
    widgetCellHeight,
} from './meter-layout.js';

const DEFAULT_REFRESH_SECONDS = 60;
const SUBPROCESS_TIMEOUT_SECONDS = 35;
const MAX_STDERR_LOG_CHARS = 4000;
const COMMAND = 'agent-quota';
const UI_REVISION = 'provider-widget-v38';
const PROVIDER_KEYS = ['claude', 'codex', 'copilot', 'zai', 'gemini', 'go', 'zen', 'openrouter', 'deepseek', 'moonshot'];
const PROVIDER_NAMES = {
    claude: 'Claude',
    codex: 'Codex',
    copilot: 'Copilot',
    zai: 'Z.ai',
    gemini: 'Gemini',
    go: 'OpenCode',
    zen: 'OpenCode Zen',
    openrouter: 'OpenRouter',
    deepseek: 'DeepSeek',
    moonshot: 'Kimi',
};
// Providers whose cookie-auth backend still honours --browser.  OpenCode Go
// migrated to the official API (opencode auth login) and ignores it.
const BROWSER_PROVIDER_KEYS = new Set(['claude', 'codex', 'copilot', 'zen']);

function commandArgs(extensionDir) {
    // The installed extension bundles the Python backend. This keeps the
    // top-bar feature usable without a separately installed agent-quota CLI.
    const backend = extensionDir.get_child('agent_quota.py');
    const localUv = GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', 'uv']);
    const uv = GLib.find_program_in_path('uv') ??
        (GLib.file_test(localUv, GLib.FileTest.IS_EXECUTABLE) ? localUv : null);
    if (uv && backend.query_exists(null))
        return [uv, 'run', '--directory', extensionDir.get_path(), 'python', 'agent_quota.py', '--json'];
    return [GLib.find_program_in_path(COMMAND) ??
        GLib.build_filenamev([GLib.get_home_dir(), '.local', 'bin', COMMAND]), '--json'];
}

const AgentQuotaIndicator = GObject.registerClass({},
class AgentQuotaIndicator extends PanelMenu.Button {
    _init(extensionDir, settings, openPreferences) {
        super._init(0.0, 'Agent Quota');
        this._extensionDir = extensionDir;
        this._settings = settings;
        this._openPreferences = openPreferences;

        this._icon = new St.Icon({
            gicon: Gio.FileIcon.new(this._extensionDir.get_child('gauge-symbolic.svg')),
            style_class: 'agent-quota-icon',
            x_align: Clutter.ActorAlign.CENTER,
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._iconBox = new St.Widget({
            layout_manager: new Clutter.BinLayout(),
            style_class: 'agent-quota-icon-box',
        });
        this._iconBox.add_child(this._icon);
        this.add_child(this._iconBox);
        this._refreshId = 0;
        this._requestInFlight = false;
        this._refreshPending = false;
        this._subprocesses = new Set();
        this._timeoutIds = new Set();
        this._destroyed = false;
        this._lastPayload = null;
        // Layout ids of account cards over every account (see _renderPayload).
        this._accountLayoutIds = new Map();
        // Bridge for reset-display.js: hides schema membership so a provider
        // unknown to the schema cannot crash get_boolean during rendering.
        this._prefs = {
            has: key => this._settings.settings_schema.has_key(key),
            getBoolean: key => this._settings.get_boolean(key),
        };
        this._migratingLayout = false;
        this._settingsSignal = this._settings.connect('changed', (_settings, key) => {
            if (key === 'codex-workspace-options' || key === 'metric-options' || key === 'topbar-metric-options' || key === 'pool-options')
                return;
            // Our own layout-id migration writes: the render that triggered
            // them reads the migrated values itself, a nested render would
            // duplicate the menu items.
            if ((key === 'popup-layout' || key === 'hidden-accounts'
                || key === 'hidden-pools' || key === 'hidden-metrics'
                || key === 'topbar-metrics') && this._migratingLayout)
                return;
            if (key === 'refresh-seconds') {
                this._scheduleRefresh();
                return;
            }
            if (key === 'use-cli-config' || key === 'override-providers' || key === 'providers' || key.startsWith('browser-')) {
                this._refresh();
                return;
            }
            this._renderCurrent();
        });
        // The title fit depends on the current Shell font and theme scale.
        this._themeContext = St.ThemeContext.get_for_stage(global.stage);
        this._themeSignal = this._themeContext.connect_after('changed', () => this._renderCurrent());

        this.menu.connect('open-state-changed', (_menu, open) => {
            if (open)
                this._refresh();
            else
                this._hideTooltip();
        });

        // GNOME Shell's PopupMenu.open() is a no-op when the menu is empty.
        // Seed a placeholder item so clicking the indicator opens the popup
        // immediately after login while the initial backend fetch is running.
        this.menu.addMenuItem(new PopupMenu.PopupMenuItem('Loading quotas…', {reactive: false}));
        this._appendSettingsAction();

        this._scheduleRefresh();
    }

    _scheduleRefresh() {
        if (this._refreshId)
            GLib.source_remove(this._refreshId);
        this._refresh();
        this._refreshId = GLib.timeout_add_seconds(
            GLib.PRIORITY_DEFAULT,
            Math.max(10, this._settings.get_int('refresh-seconds') || DEFAULT_REFRESH_SECONDS),
            () => {
                this._refresh();
                return GLib.SOURCE_CONTINUE;
            });
    }

    _refresh() {
        // Provider selection can change while a fetch is still running.  Do
        // not lose that change: complete the current request, then fetch the
        // newly selected set straight away.
        if (this._requestInFlight) {
            this._refreshPending = true;
            return;
        }

        this._requestInFlight = true;
        this._refreshPending = false;
        const overrideProviders = this._settings.get_boolean('override-providers') || !this._settings.get_boolean('use-cli-config');
        if (overrideProviders) {
            const providers = this._settings.get_strv('providers')
                .filter(provider => PROVIDER_KEYS.includes(provider));
            Promise.allSettled(providers.map(provider => this._runAgentQuota(provider)))
                .then(settled => {
                    if (this._destroyed)
                        return;
                    if (settled.length && settled.every(item => item.status === 'rejected')) {
                        this._setIconState('neutral');
                        this._replaceMenu('Cannot run agent-quota', settled[0].reason?.message ?? String(settled[0].reason));
                        this._finishRefresh();
                        return;
                    }
                    const statuses = settled.flatMap((item, index) => {
                        if (item.status === 'fulfilled')
                            return item.value.payload.statuses ?? [];
                        const key = providers[index];
                        return [{
                            key,
                            name: PROVIDER_NAMES[key] ?? key,
                            state: 'net_err',
                            error: item.reason?.message ?? String(item.reason),
                            metrics: [],
                        }];
                    });
                    const stderr = settled
                        .filter(item => item.status === 'fulfilled' && item.value.stderr)
                        .map(item => item.value.stderr)
                        .join('\n');
                    // Every subprocess reads the same config.toml, so the first
                    // payload that carries thresholds describes all of them.
                    const display = settled
                        .map(item => item.status === 'fulfilled' ? item.value.payload.display : null)
                        .find(candidate => candidate) ?? null;
                    this._render({statuses, display}, stderr);
                    this._finishRefresh();
                });
            return;
        }

        this._runAgentQuota(null)
            .then(({payload, stderr}) => {
                if (this._destroyed)
                    return;
                this._render(payload, stderr);
                this._finishRefresh();
            })
            .catch(error => {
                if (this._destroyed)
                    return;
                this._setIconState('neutral');
                this._replaceMenu('Cannot run agent-quota', error.message);
                this._finishRefresh();
            });
    }

    _finishRefresh() {
        this._requestInFlight = false;
        if (this._refreshPending && !this._destroyed)
            this._refresh();
    }

    _runAgentQuota(provider) {
        const args = commandArgs(this._extensionDir);
        if (provider)
            args.push('--only', provider);
        // Per-provider browser preferences apply with or without the provider
        // override, so choosing a browser never replaces config.toml's set.
        for (const key of BROWSER_PROVIDER_KEYS) {
            if (provider && key !== provider)
                continue;
            const browser = this._settings.get_string(`browser-${key}`);
            if (browser)
                args.push('--provider-browser', `${key}=${browser}`);
        }
        return new Promise((resolve, reject) => {
            // Gio.Subprocess.new throws synchronously when the executable is
            // missing or not executable.  Constructing it inside the executor
            // turns that into a rejection so the refresh error path (and the
            // in-flight flag release) still runs instead of escaping.
            let process;
            try {
                process = Gio.Subprocess.new(
                    args, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
            } catch (error) {
                reject(error);
                return;
            }
            this._subprocesses.add(process);
            let timedOut = false;
            const timeoutId = GLib.timeout_add_seconds(
                GLib.PRIORITY_DEFAULT,
                SUBPROCESS_TIMEOUT_SECONDS,
                () => {
                    this._timeoutIds.delete(timeoutId);
                    timedOut = true;
                    try {
                        process.force_exit();
                    } catch (_error) {
                        // The process may have exited just as the timer fired.
                    }
                    return GLib.SOURCE_REMOVE;
                });
            this._timeoutIds.add(timeoutId);
            process.communicate_utf8_async(null, null, (_proc, result) => {
                if (this._timeoutIds.delete(timeoutId))
                    GLib.source_remove(timeoutId);
                this._subprocesses.delete(process);
                try {
                    const [, stdout, stderr] = process.communicate_utf8_finish(result);
                    if (timedOut) {
                        reject(new Error(`Timed out after ${SUBPROCESS_TIMEOUT_SECONDS}s`));
                        return;
                    }
                    resolve({payload: JSON.parse(stdout), stderr});
                } catch (error) {
                    if (timedOut) {
                        reject(new Error(`Timed out after ${SUBPROCESS_TIMEOUT_SECONDS}s`));
                        return;
                    }
                    reject(error);
                }
            });
        });
    }

    _render(payload, stderr) {
        // Log CLI warnings here, once per fetch and before any rendering
        // branch can return early (the widget popup returns on success).
        const warning = (stderr ?? '').trim();
        if (warning) {
            log(`agent-quota: ${warning.length > MAX_STDERR_LOG_CHARS
                ? `${warning.slice(0, MAX_STDERR_LOG_CHARS)}... (truncated)`
                : warning}`);
        }
        this._lastPayload = payload;
        this._renderPayload(payload);
    }

    _renderCurrent() {
        if (this._lastPayload)
            this._renderPayload(this._lastPayload);
    }

    _renderPayload(payload) {
        let statuses = (payload.statuses ?? []).filter(status => PROVIDER_KEYS.includes(status.key));
        // Remember first: the layout-id migration below reads the remembered
        // workspace list, so the first success after install must have
        // stored it by then.
        this._rememberCodexWorkspaces(statuses);
        this._migrateWorkspaceLayoutIds(statuses);
        const overrideProviders = this._settings.get_boolean('override-providers') || !this._settings.get_boolean('use-cli-config');
        if (overrideProviders) {
            const selected = new Set(this._settings.get_strv('providers'));
            statuses = statuses.filter(status => selected.has(status.key));
        }
        const configuredOrder = this._settings.get_strv('provider-order');
        statuses = orderProviderStatuses(
            statuses,
            configuredOrder.length ? configuredOrder : (overrideProviders ? this._settings.get_strv('providers') : []),
        );
        // Resolve the selection against the remembered workspaces, not the
        // ones that answered: a selected workspace that failed this cycle
        // must stay selected.
        statuses = filterCodexStatuses(
            statuses,
            parseWorkspaceOptions(this._settings.get_strv('codex-workspace-options'))
                .map(option => option.id),
            this._settings.get_strv('codex-workspaces'),
        );
        // Account cards of other providers (OpenCode Go) that the user hid.
        // Their layout ids are fixed first, over every account, so hiding one
        // account never changes the id of another (see accountLayoutIdMap).
        this._accountLayoutIds = accountLayoutIdMap(statuses, ['go']);
        // The resolved suffix of each account card id (`abc123` in
        // `go:abc123`).  A composed pool card reuses it, so an id with both an
        // account and a pool is `go:abc123@C_C` in the popup and in the page.
        this._accountSuffixes = new Map();
        // Membership-aware account mapping for split detection: each raw
        // workspace id to the account suffix it resolved to, per provider.
        this._poolAccountsByKey = {};
        for (const [statusKey, id] of this._accountLayoutIds) {
            const separator = id.indexOf(':');
            const suffix = id.slice(separator + 1);
            const split = statusKey.indexOf('\n');
            const key = statusKey.slice(0, split);
            const workspace = statusKey.slice(split + 1);
            this._accountSuffixes.set(statusKey, suffix);
            (this._poolAccountsByKey[key] ??= {})[workspace] = suffix;
        }
        // Quota pools the backend reports, remembered for the layout editor's
        // pool split (and for a failed split provider's placeholder cards).
        this._rememberPoolOptions(statuses);
        // Which providers the user split into per-pool cards: the saved layout
        // holds their pool card ids, matched against the remembered pools.
        // The mapping uses EVERY remembered pool, hidden or not, so hiding one
        // pool never renumbers the others; visibility only decides which of
        // the resulting cards are rendered.
        this._poolOptions = parsePoolOptions(this._settings.get_strv('pool-options'));
        const hiddenPools = this._settings.get_strv('hidden-pools');
        this._visiblePoolOptions = this._poolOptions.filter(option =>
            !isPoolHidden(option.key, option.pool, hiddenPools, option.workspace ?? ''));
        this._poolSplit = poolSplitKeys(
            this._settings.get_string('popup-layout'),
            this._poolOptions,
            this._poolAccountsByKey,
        );
        // The split providers that still have a visible pool: only their
        // cards render, so only their hidden pools may filter the gauges the
        // popup shows (the icon and the popup use this one set).
        this._splitPoolKeys = new Set([...this._poolSplit]
            .filter(key => this._visiblePoolOptions.some(option => option.key === key)));
        statuses = filterHiddenAccounts(statuses, this._settings.get_strv('hidden-accounts'));
        this._rememberMetricOptions(statuses);
        this._rememberTopbarMetricOptions(statuses);
        const visible = filterVisibleMetrics(
            statuses,
            this._settings.get_strv('hidden-metrics'),
        );
        const failed = visible.filter(status => status.state !== 'ok');

        // The icon colour follows the same severity rules as the popup. A
        // pinned gauge keeps driving the icon even when the popup hides it
        // (the pin list is the icon's own scope); an empty list follows the
        // gauges the popup actually shows, so a hidden pool card contributes
        // nothing to it.  A red icon means quota is exhausted.  Keep that
        // meaning even when a provider request failed, and add a small badge
        // for the failure.
        const iconScope = this._settings.get_strv('topbar-metrics').length
            ? statuses
            : filterHiddenPoolMetrics(
                visible, this._settings.get_strv('hidden-pools'), this._splitPoolKeys ?? null);
        this._setIconState(this._iconState(iconScope));
        this._setErrorBadge(failed.length > 0);

        this._hideTooltip();
        this.menu.removeAll();
        if (!visible.length) {
            this.menu.addMenuItem(new PopupMenu.PopupMenuItem('No providers enabled'));
            this._appendSettingsAction();
            return;
        }

        // Failed providers keep their card shape with grey placeholder
        // gauges, so one broken fetch never reflows the whole popup.
        try {
            this._renderWidgetPopup(visible, {
                showCardTitle: this._settings.get_boolean('show-card-title'),
                showUserInfo: this._settings.get_boolean('show-user-info'),
                showOrgName: this._settings.get_boolean('show-org-name'),
                spacing: this._settings.get_int('circle-metric-spacing'),
                circleRadius: this._settings.get_int('circle-radius'),
                gaugePercentMode: normalizeGaugePercentMode(this._settings.get_string('gauge-percent')),
            });
            this._appendSettingsAction();
        } catch (error) {
            // Never leave the popup blank when the renderer throws: show the
            // reason in a plain row and keep the Settings action reachable.
            logError(error, 'agent-quota: widget layout failed');
            this._replaceMenu('Cannot render quotas', this._shortError(error?.message ?? error));
        }
    }

    _addProviderHeader(container, provider, status, options) {
        // A saved custom label overrides the plan/name derived from the
        // status; hide-title still hides both.
        const {title, user} = providerHeaderLabels(status, {...options, customTitle: provider.title});
        const {x, y, width, height} = provider.header;
        const titleRow = new St.BoxLayout({
            x, y, height,
            x_expand: true,
            style_class: title || user ? 'agent-quota-header-with-label' : '',
        });
        container.add_child(titleRow);
        const providerIcon = this._providerIcon(status.key, status.name || PROVIDER_NAMES[status.key]);
        if (providerIcon)
            titleRow.add_child(providerIcon);
        const singleColumnTitle = provider.w === 1 && Boolean(title);
        let hideTitle = false;
        if (title) {
            const providerLabel = new St.Label({
                text: title,
                style_class: status.state === 'ok' ? 'agent-quota-provider' : 'agent-quota-error',
                x_expand: true,
                y_expand: true,
                y_align: Clutter.ActorAlign.CENTER,
            });
            providerLabel.clutter_text.ellipsize = Pango.EllipsizeMode.END;
            providerLabel.clutter_text.single_line_mode = true;
            titleRow.add_child(providerLabel);
            if (singleColumnTitle) {
                // Resolve the style even if the popup is still closed. Measure
                // before setting a fixed width.
                titleRow.ensure_style();
                providerIcon?.ensure_style();
                providerLabel.ensure_style();
                const [, naturalWidth] = titleRow.get_preferred_width(-1);
                hideTitle = providerTitleOverflows(provider.w, naturalWidth, width);
                if (hideTitle) {
                    providerLabel.destroy();
                    titleRow.remove_style_class_name('agent-quota-header-with-label');
                }
            }
        }
        if (user && !hideTitle && provider.w !== 1) {
            const sourceLabel = new St.Label({
                text: user,
                style_class: 'agent-quota-source',
                y_expand: true,
                y_align: Clutter.ActorAlign.CENTER,
            });
            sourceLabel.clutter_text.ellipsize = Pango.EllipsizeMode.END;
            sourceLabel.clutter_text.single_line_mode = true;
            titleRow.add_child(sourceLabel);
        }
        titleRow.width = width;
        // The whole header remains a tooltip target, including in icon-only mode.
        const failure = providerFailureMessage(status);
        if (failure)
            this._trackTooltip(titleRow, failure, true);
    }

    _widgetCellHeight(statuses, spacing, radius) {
        let hasReset = false;
        for (const status of statuses) {
            for (const metric of status.metrics ?? []) {
                if (shouldShowResetGlobal(this._prefs, metric)) {
                    hasReset = true;
                    break;
                }
            }
            if (hasReset)
                break;
        }
        // Shared with the settings preview (web-settings/gauge-preview.js).
        return widgetCellHeight({
            radius,
            spacing,
            percentFontSize: this._settings.get_int('gauge-percent-font-size'),
            percentOffsetPct: this._settings.get_int('gauge-percent-offset'),
            labelFontSize: this._settings.get_int('gauge-label-font-size'),
            resetFontSize: this._settings.get_int('gauge-reset-font-size'),
            hasReset,
        });
    }

    /** The reset line a text-only metric shows, or '' when it shows none. */
    _textMetricResetText(metric) {
        return shouldShowResetGlobal(this._prefs, metric)
            ? resetTextGlobal(this._prefs, metric)
            : '';
    }

    _textMetricCellHeight(metric, width, spacing) {
        return textMetricCellHeight({
            label: metric.label,
            value: displayMetricValue(metric),
            resetText: this._textMetricResetText(metric),
            width,
            spacing,
            labelFontSize: this._settings.get_int('gauge-label-font-size'),
            resetFontSize: this._settings.get_int('gauge-reset-font-size'),
        });
    }

    _renderWidgetPopup(shownStatuses, options) {
        const {spacing, circleRadius, gaugePercentMode} = options;
        // A failed Codex fetch has no workspace id.  Expand it into one
        // placeholder per remembered (and selected) workspace that did not
        // respond, so every card keeps its saved id, position and shape.
        // Stale ids that match no remembered workspace select all of them,
        // exactly as filterCodexStatuses and the settings page do.
        const rememberedWorkspaces = parseWorkspaceOptions(
            this._settings.get_strv('codex-workspace-options'),
        );
        const statuses = expandFailedWorkspaceStatuses(
            shownStatuses,
            'codex',
            rememberedWorkspaces,
            effectiveWorkspaceIds(
                rememberedWorkspaces.map(option => option.id),
                this._settings.get_strv('codex-workspaces'),
            ),
        );
        // A provider the user split into pool cards renders one card per
        // visible quota pool (see expandPoolStatuses); every other status
        // passes through.  The merged card's ids, positions and shapes stay
        // saved.
        const visiblePools = this._visiblePoolOptions
            ?? parsePoolOptions(this._settings.get_strv('pool-options'));
        const splitForRender = this._splitPoolKeys
            ?? new Set([...(this._poolSplit ?? new Set())]
                .filter(key => visiblePools.some(option => option.key === key)));
        const poolStatuses = expandPoolStatuses(
            statuses,
            splitForRender,
            visiblePools,
            this._poolOptions ?? visiblePools,
        );
        // Codex reports one status per workspace, all with key 'codex'; the
        // layout needs a unique id per card.  Hidden-metric keys and the
        // remembered metric options stay per provider (status.key).
        // Pool statuses then take the shared pool card ids (the same
        // poolCardIds mapping the layout page builds), composed with the
        // account suffix when the provider has accounts AND pools.  The
        // mapping uses every remembered pool, so a hidden pool never changes
        // the id of a visible one.
        const layoutIds = withPoolLayoutIds(
            poolStatuses,
            withAccountLayoutIds(
                poolStatuses, assignLayoutIds(poolStatuses), this._accountLayoutIds),
            this._poolOptions ?? visiblePools,
            this._accountSuffixes ?? new Map(),
        );
        const metricsByProvider = new Map();
        const hiddenMetrics = new Set(this._settings.get_strv('hidden-metrics'));
        const savedOrders = this._savedLayoutOrders();
        poolStatuses.forEach((status, index) => {
            const id = layoutIds[index];
            if (status.state === 'ok') {
                metricsByProvider.set(
                    id,
                    (status.metrics ?? []).map(metric => metric.label).filter(Boolean),
                );
            } else {
                // A failed provider reports no metrics.  Feed the layout its
                // saved gauge order (minus hidden labels) so the card keeps
                // the exact shape it had when the provider was healthy.
                // A card with a workspace id is keyed by that workspace alone
                // and must not borrow the bare provider entry (which belongs
                // to a status without a workspace id).  A pool card borrows
                // only the labels of its pool.
                const pool = typeof status.pool === 'string' ? status.pool : '';
                const saved = savedOrders.get(id)
                    ?? (status.workspace_id && !pool ? null : savedOrders.get(status.key))
                    ?? [];
                const poolNames = pool
                    ? poolNamesAcross((this._poolOptions ?? [])
                        .filter(option => option.key === status.key))
                    : [];
                metricsByProvider.set(
                    id,
                    (pool ? poolMetricLabels(saved, pool, poolNames) : saved)
                        .filter(label => !isRetiredMetricLabel(status.key, label) &&
                            !hiddenMetrics.has(`${status.key}:${label}`)),
                );
            }
        });
        const columns = this._settings.get_int('layout-columns');
        const gaugeSpacing = this._settings.get_int('layout-gauge-spacing');
        const cardGap = this._settings.get_int('layout-gap');
        // layout-columns is the maximum width: it overrides the count saved
        // inside popup-layout, exactly as the settings page does.
        const layout = parseLayoutAtColumns(
            this._settings.get_string('popup-layout'),
            layoutIds,
            metricsByProvider,
            {columns, gaugeColumns: columns},
        );
        const padding = this._settings.get_int('layout-padding');
        const cellWidth = Math.max(56, Math.ceil(2 * circleRadius + 24)) + 2 * padding;
        const headerHeight = 24 + 2 * padding;
        const cellHeight = this._widgetCellHeight(
            poolStatuses,
            spacing,
            circleRadius,
        ) + 2 * padding;
        // Metrics without a percentage (balances) render as wrapped text in
        // one gauge cell; their rows grow to fit the wrapped lines.
        const textMetrics = new Map();
        poolStatuses.forEach((status, index) => {
            if (status.state !== 'ok')
                return;
            for (const metric of status.metrics ?? []) {
                if (!isPercentageMetric(metric))
                    textMetrics.set(`${layoutIds[index]}\u0000${metric.label}`, metric);
            }
        });
        const textWidth = Math.max(1, cellWidth - 2 * padding);
        const grid = layoutGrid(layout, metricsByProvider, {
            cellWidth,
            columnGap: gaugeSpacing,
            rowGap: gaugeSpacing,
            headerHeight,
            cellHeight,
            padding,
            cardGap,
            cellHeightFor: (id, label) => {
                const metric = textMetrics.get(`${id}\u0000${label}`);
                return metric ? this._textMetricCellHeight(metric, textWidth, spacing) : 0;
            },
        });
        const container = new St.Widget({
            layout_manager: new Clutter.FixedLayout(),
            width: grid.width,
            height: grid.height,
            style_class: 'agent-quota-widget-grid',
        });
        const item = new PopupMenu.PopupBaseMenuItem({
            reactive: false,
            can_focus: false,
            style_class: 'agent-quota-widget-menu-item',
        });
        item.style = `width: ${grid.width}px; padding: 0;`;
        item.add_child(container);
        this.menu.addMenuItem(item);

        const statusById = new Map(poolStatuses.map((status, index) => [layoutIds[index], status]));
        for (const provider of grid.providers) {
            const status = statusById.get(provider.id);
            if (!status)
                continue;
            // The card is only the background: headers and gauges are placed
            // directly on the global grid so every card shares the same tracks.
            const card = new St.Widget({
                style_class: 'agent-quota-widget-card',
                x: provider.card.x,
                y: provider.card.y,
                width: provider.card.width,
                height: provider.card.height,
                reactive: false,
            });
            container.add_child(card);

            this._addProviderHeader(container, provider, status, options);

            for (const gauge of provider.gauges) {
                const failed = status.state !== 'ok';
                const metric = failed
                    ? null
                    : (status.metrics ?? []).find(item => item.label === gauge.label);
                const cell = !metric
                    ? this._failedGaugeCell(gauge.label, circleRadius, spacing)
                    : isPercentageMetric(metric)
                        ? this._circleMetricCell(
                            metric,
                            status.key,
                            circleRadius,
                            'below',
                            spacing,
                            gaugePercentMode,
                            true,
                        )
                        : this._textMetricCell(metric, spacing);
                cell.x = gauge.x;
                cell.y = gauge.y;
                cell.width = gauge.width;
                cell.height = gauge.height;
                container.add_child(cell);
            }
        }
    }

    _appendSettingsAction() {
        if (!this._settings.get_boolean('show-settings-action'))
            return;
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        const settingsItem = new PopupMenu.PopupImageMenuItem('Settings', 'emblem-system-symbolic');
        settingsItem.connect('activate', () => this._openPreferences());
        this.menu.addMenuItem(settingsItem);
    }

    _rememberMetricOptions(statuses) {
        // Merge rather than replace: a provider whose fetch failed keeps its
        // remembered gauges so the settings page can still list them.
        const current = this._settings.get_strv('metric-options');
        const unique = mergeMetricOptions(current, statuses, PROVIDER_KEYS);
        if (current.length !== unique.length || current.some((value, index) => value !== unique[index]))
            this._settings.set_strv('metric-options', unique);
    }

    _rememberTopbarMetricOptions(statuses) {
        // Rebuilt every render: the popup is the only source of the friendly
        // labels (plan · account · gauge), so the settings page never parses
        // the provider:workspace:label keys itself.  Only gauges the icon can
        // actually judge are offered: a text balance (no percentage) and a
        // zero-balance gauge (insufficient, rendered grey) would be dead
        // checkboxes that never affect the icon colour.
        const options = [];
        for (const status of statuses) {
            const title = [status.plan || status.name, status.user].filter(Boolean).join(' · ');
            for (const metric of status.metrics ?? []) {
                if (!metric.label || metric.pct === null || metric.pct === undefined || metric.insufficient)
                    continue;
                options.push(JSON.stringify({
                    key: topbarMetricKey(status, metric.label),
                    label: title ? `${title} · ${metric.label}` : metric.label,
                }));
            }
        }
        const unique = [...new Set(options)];
        const current = this._settings.get_strv('topbar-metric-options');
        if (current.length !== unique.length || current.some((value, index) => value !== unique[index]))
            this._settings.set_strv('topbar-metric-options', unique);
    }

    _rememberPoolOptions(statuses) {
        const merged = mergePoolOptions(
            this._settings.get_strv('pool-options'), statuses);
        const options = parsePoolOptions(merged);
        // Resolve one layout suffix per pool and persist it.  A pool keeps
        // the suffix it resolved to before, so when a colliding pool
        // disappears the survivor does not rename and inherit the other
        // card's saved entry.
        const byKey = new Map();
        for (const option of options) {
            let entries = byKey.get(option.key);
            if (!entries) {
                entries = [];
                byKey.set(option.key, entries);
            }
            entries.push(option);
        }
        // refreshPoolOptionSuffixes keeps a remembered suffix when the
        // provider's accounts have no identity this refresh, so an absent
        // provider cannot wash its composed ids back to plain ones.
        const stored = [];
        for (const [key, entries] of byKey) {
            for (const entry of refreshPoolOptionSuffixes(
                key, entries, this._poolAccountsByKey?.[key] ?? {},
            )) {
                stored.push(JSON.stringify({
                    key,
                    pool: entry.pool,
                    ...(entry.workspace ? {workspace: entry.workspace} : {}),
                    ...(entry.suffix ? {suffix: entry.suffix} : {}),
                }));
            }
        }
        const current = this._settings.get_strv('pool-options');
        if (current.length !== stored.length || current.some((value, index) => value !== stored[index]))
            this._settings.set_strv('pool-options', stored);
    }

    _rememberCodexWorkspaces(statuses) {
        const fresh = statuses
            .filter(status => status.key === 'codex' && status.state === 'ok' && status.workspace_id)
            .map(status => ({
                id: status.workspace_id,
                label: [status.plan, status.user].filter(Boolean).join(' · ') || status.workspace_id,
            }));
        // Merge rather than replace: a workspace whose fetch failed this cycle
        // has no workspace_id, so it must stay listed in the settings page.
        const current = this._settings.get_strv('codex-workspace-options');
        const options = mergeWorkspaceOptions(current, fresh);
        if (current.length !== options.length || current.some((value, index) => value !== options[index]))
            this._settings.set_strv('codex-workspace-options', options);
    }

    _replaceMenu(title, detail) {
        this._setErrorBadge(true);
        this._hideTooltip();
        this.menu.removeAll();
        this.menu.addMenuItem(new PopupMenu.PopupMenuItem(title));
        if (detail)
            this.menu.addMenuItem(new PopupMenu.PopupMenuItem(detail));
        // Errors and empty provider lists are exactly when configuration
        // needs correcting; keep the Settings action reachable.
        this._appendSettingsAction();
    }

    _shortError(error) {
        const line = String(error || 'Unknown provider error').replace(/\s+/g, ' ').trim();
        return line.length > 160 ? `${line.slice(0, 157)}…` : line;
    }

    _hideTooltip(anchor = null) {
        if (!this._tooltip || (anchor && this._tooltip.anchor !== anchor))
            return;
        const {label} = this._tooltip;
        this._tooltip = null;
        label.destroy();
    }

    _trackTooltip(anchor, text, error = false) {
        anchor.reactive = true;
        anchor.track_hover = true;
        anchor.connect('notify::hover', () => {
            if (anchor.hover)
                this._showTooltip(anchor, text, error);
            else
                this._hideTooltip(anchor);
        });
        anchor.connect('destroy', () => this._hideTooltip(anchor));
    }

    _showTooltip(anchor, text, error) {
        if (this._destroyed || !this.menu.isOpen)
            return;
        this._hideTooltip();
        const label = new St.Label({
            text,
            style_class: error ? 'agent-quota-tooltip error' : 'agent-quota-tooltip',
            reactive: false,
        });
        label.clutter_text.line_wrap = true;
        label.clutter_text.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
        // St.Label ellipsizes by default; a wrapped tooltip must not lose its
        // tail when the width is clamped to the monitor or the CSS max-width.
        label.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;
        global.stage.add_child(label);
        this._tooltip = {anchor, label};

        const monitor = Main.layoutManager.findMonitorForActor(anchor) ?? global.stage;
        const minX = Math.max(0, monitor.x) + 4;
        const minY = Math.max(0, monitor.y) + 4;
        const right = Math.min(global.stage.width, monitor.x + monitor.width) - 4;
        const bottom = Math.min(global.stage.height, monitor.y + monitor.height) - 4;
        const [, naturalWidth] = label.get_preferred_width(-1);
        const labelWidth = Math.min(Math.ceil(naturalWidth), Math.max(1, right - minX));
        label.set_width(labelWidth);
        const [, naturalHeight] = label.get_preferred_height(labelWidth);
        const labelHeight = Math.ceil(naturalHeight);
        const [x, y] = anchor.get_transformed_position();
        const [width, height] = anchor.get_transformed_size();
        const left = error ? x : x + (width - labelWidth) / 2;
        const above = y - labelHeight - 6;
        const top = above >= minY ? above : y + height + 6;
        label.set_position(
            Math.max(minX, Math.min(Math.round(left), right - labelWidth)),
            Math.max(minY, Math.min(Math.round(top), bottom - labelHeight)),
        );
    }

    /**
     * Cards used to be keyed by list position: the first Codex workspace owned
     * the bare `codex` entry.  They are now keyed by workspace id, so rename
     * that legacy entry to the FIRST remembered workspace
     * (`codex-workspace-options`) once and persist it.  The rule ignores the
     * workspace selection and fetch failures (see migrateBareProviderEntry in
     * layout-model.js).  No-op without a bare entry, while no workspace is
     * remembered yet, or when that workspace already has an entry.
     *
     * OpenCode Go follows the same rule with its saved accounts: the bare `go`
     * entry goes to the FIRST account.  The extension does not read go.conf,
     * so the account list is the Go statuses of this payload, which the
     * backend returns in saved-account order (a failed account still reports
     * its workspace id).  The settings page hands the entry to the first
     * account of its `goAccounts` list, the same account.
     *
     * Account cards also used to be keyed by title.  Their current ids are key
     * fingerprints, so saved title-based layout entries, hidden entries and
     * top-bar pins are renamed here, with the same account list (title plus
     * current id).  This is a one-time upgrade: once the ids are fingerprints,
     * a title change no longer touches them.
     */
    _migrateWorkspaceLayoutIds(statuses = []) {
        if (this._migratingLayout)
            return;
        this._migratingLayout = true;
        try {
            const remembered = parseWorkspaceOptions(
                this._settings.get_strv('codex-workspace-options')).map(option => option.id);
            // A backend naming change renames saved pool cards and options
            // before anything reads the layout this refresh.
            const freshPoolsByKey = {};
            for (const status of statuses) {
                if (status.state !== 'ok')
                    continue;
                for (const metric of status.metrics ?? []) {
                    if (typeof metric?.pool !== 'string' || !metric.pool)
                        continue;
                    const pools = freshPoolsByKey[status.key] ??= [];
                    if (!pools.includes(metric.pool))
                        pools.push(metric.pool);
                }
            }
            const metricEntries = {
                'hidden-metrics': this._settings.get_strv('hidden-metrics'),
                'metric-options': this._settings.get_strv('metric-options'),
                'topbar-metrics': this._settings.get_strv('topbar-metrics'),
            };
            const poolMigration = migratePoolNameSettings(
                this._settings.get_string('popup-layout'),
                this._settings.get_strv('pool-options'),
                this._settings.get_strv('hidden-pools'),
                freshPoolsByKey,
                metricEntries,
            );
            for (const [listKey, entries] of Object.entries(poolMigration.metrics ?? {})) {
                const stored = this._settings.get_strv(listKey);
                if (entries.length !== stored.length
                    || entries.some((value, index) => value !== stored[index]))
                    this._settings.set_strv(listKey, entries);
            }
            const storedOptions = this._settings.get_strv('pool-options');
            if (poolMigration.options.length !== storedOptions.length
                || poolMigration.options.some((value, index) => value !== storedOptions[index]))
                this._settings.set_strv('pool-options', poolMigration.options);
            const storedHiddenPools = this._settings.get_strv('hidden-pools');
            if (poolMigration.hidden.length !== storedHiddenPools.length
                || poolMigration.hidden.some((value, index) => value !== storedHiddenPools[index]))
                this._settings.set_strv('hidden-pools', poolMigration.hidden);
            const current = poolMigration.layout;
            const goAccounts = statuses
                .filter(status => status.key === 'go' && status.workspace_id)
                .map(status => ({
                    title: typeof status.plan === 'string' ? status.plan : '',
                    workspaceId: String(status.workspace_id),
                }));
            const goAccountIds = goAccounts.map(account => account.workspaceId);
            // Title-based entries rename before the bare `go` entry moves, so
            // the newer title entry keeps its account when both exist.
            const titleMigrated = migrateAccountTitleLayoutJson(
                migrateBareProviderLayoutJson(current, 'codex', remembered),
                'go', goAccounts);
            const migrated = migrateBareAccountLayoutJson(titleMigrated, 'go', goAccountIds);
            if (migrated !== current)
                this._settings.set_string('popup-layout', migrated);
            const hidden = this._settings.get_strv('hidden-accounts');
            const migratedHidden = migrateAccountTitleHiddenEntries('go', goAccounts, hidden);
            if (migratedHidden !== hidden)
                this._settings.set_strv('hidden-accounts', migratedHidden);
            const pins = this._settings.get_strv('topbar-metrics');
            const migratedPins = migrateAccountTitleTopbarPins('go', goAccounts, pins);
            if (migratedPins !== pins)
                this._settings.set_strv('topbar-metrics', migratedPins);
        } catch (error) {
            logError(error, 'agent-quota: layout id migration failed');
        } finally {
            this._migratingLayout = false;
        }
    }

    /** Saved gauge order per provider id, parsed straight from popup-layout. */
    _savedLayoutOrders() {
        const orders = new Map();
        try {
            const parsed = JSON.parse(this._settings.get_string('popup-layout') || '{}');
            for (const entry of parsed?.providers ?? []) {
                if (entry && typeof entry.id === 'string' && Array.isArray(entry.order))
                    orders.set(entry.id, entry.order.filter(label => typeof label === 'string' && label));
            }
        } catch (_error) {
            // Malformed JSON: parseLayout tolerates it too; failed providers
            // then simply render without placeholder gauges.
        }
        return orders;
    }

    /**
     * Grey stand-in for a gauge whose provider fetch failed: the full arc in
     * grey with the usual label, so the card keeps its shape while the data
     * is missing.
     */
    _failedGaugeCell(label, circleRadius, spacing = 0) {
        return this._circleMetricCell(
            {label, value: '', pct: null, is_remaining: true, muted: false, insufficient: false},
            '',
            circleRadius,
            'below',
            spacing,
            'hidden',
            true,
            true,
        );
    }

    _setErrorBadge(show) {
        if (show && !this._errorBadge) {
            this._errorBadge = new St.Label({
                text: '!',
                style_class: 'agent-quota-error-badge',
                x_align: Clutter.ActorAlign.END,
                y_align: Clutter.ActorAlign.END,
            });
            this._iconBox.add_child(this._errorBadge);
        } else if (!show && this._errorBadge) {
            this._errorBadge.destroy();
            this._errorBadge = null;
        }
    }

    _providerIcon(provider, accessibleName) {
        const file = this._extensionDir.get_child('icons')
            .get_child(`provider-${provider}-symbolic.svg`);
        if (!file.query_exists(null))
            return null;
        // A fixed box keeps every provider icon on the same pixel footprint;
        // the SVGs are normalized so their visible artwork matches too.
        const box = new St.Widget({
            layout_manager: new Clutter.BinLayout(),
            style_class: 'agent-quota-provider-icon-box',
            width: 18,
            height: 18,
            x_expand: false,
            y_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        box.add_child(new St.Icon({
            gicon: Gio.FileIcon.new(file),
            accessible_name: accessibleName,
            icon_size: 18,
            style_class: 'agent-quota-provider-icon',
            x_align: Clutter.ActorAlign.CENTER,
            y_align: Clutter.ActorAlign.CENTER,
        }));
        return box;
    }

    /**
     * Cell for a metric without a percentage (a pay-as-you-go balance): label,
     * value and reset stacked and centered like a circle cell's text, wrapped
     * instead of ellipsized so the whole value stays readable.  The grid sizes
     * its row from textMetricCellHeight (meter-layout.js).
     */
    _textMetricCell(metric, spacing = 0) {
        const labelFontSize = this._settings.get_int('gauge-label-font-size');
        const resetFontSize = this._settings.get_int('gauge-reset-font-size');
        const cell = new St.BoxLayout({
            vertical: true,
            x_expand: true,
            y_align: Clutter.ActorAlign.START,
            style_class: 'agent-quota-text-cell',
        });
        const addLine = (text, styleClass, fontSize) => {
            const line = new St.Label({
                text,
                style_class: styleClass,
                style: `font-size: ${fontSize}px;`,
                x_expand: true,
                x_align: Clutter.ActorAlign.CENTER,
            });
            const clutterText = line.clutter_text;
            clutterText.line_wrap = true;
            clutterText.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
            clutterText.ellipsize = Pango.EllipsizeMode.NONE;
            clutterText.line_alignment = Pango.Alignment.CENTER;
            cell.add_child(line);
            return line;
        };
        const insufficient = metric.insufficient ? ' agent-quota-insufficient' : '';
        addLine(metric.label,
            `agent-quota-metric agent-quota-circle-label below${insufficient}`, labelFontSize);
        const value = addLine(displayMetricValue(metric),
            `agent-quota-metric agent-quota-text-value${insufficient}`, labelFontSize);
        value.style += ` margin-top: ${spacing}px;`;
        const reset = this._textMetricResetText(metric);
        if (reset)
            addLine(reset, 'agent-quota-reset agent-quota-circle-reset below', resetFontSize);
        return cell;
    }

    _circleMetricCell(metric, providerKey, circleRadius, circleTextPosition = 'below', spacing = 0, gaugePercentMode = 'percent', useGlobalReset = false, failed = false) {
        const below = circleTextPosition !== 'right';
        const labelFontSize = this._settings.get_int('gauge-label-font-size');
        const resetFontSize = this._settings.get_int('gauge-reset-font-size');
        const cell = new St.BoxLayout({
            vertical: below,
            x_expand: true,
            y_align: Clutter.ActorAlign.START,
            style_class: below ? 'agent-quota-circle-cell below' : 'agent-quota-circle-cell',
        });
        // The gauge-to-label gap follows the metric spacing setting instead of
        // the fixed CSS value.
        cell.style = `spacing: ${spacing}px;`;
        const ring = this._circleMeter(metric.pct, metric.is_remaining, metric.muted, circleRadius, metric.insufficient, gaugePercentMode, failed, metric.state);
        const hoverText = failed ? '' : gaugeHoverText(metric, gaugePercentMode);
        if (hoverText)
            this._trackTooltip(ring, hoverText);
        if (below)
            ring.x_align = Clutter.ActorAlign.CENTER;
        cell.add_child(ring);

        const textCol = new St.BoxLayout({
            vertical: true,
            x_expand: true,
            x_align: below ? Clutter.ActorAlign.CENTER : Clutter.ActorAlign.START,
            y_align: Clutter.ActorAlign.START,
            style_class: below ? 'agent-quota-circle-text below' : 'agent-quota-circle-text',
        });
        const label = new St.Label({
            text: metric.label,
            style_class: metric.insufficient
                ? (below
                    ? 'agent-quota-metric agent-quota-circle-label below agent-quota-insufficient'
                    : 'agent-quota-metric agent-quota-circle-label agent-quota-insufficient')
                : (below
                    ? 'agent-quota-metric agent-quota-circle-label below'
                    : 'agent-quota-metric agent-quota-circle-label'),
            style: `font-size: ${labelFontSize}px;`,
            x_expand: true,
            x_align: below ? Clutter.ActorAlign.CENTER : Clutter.ActorAlign.START,
        });
        label.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        label.clutter_text.single_line_mode = true;
        textCol.add_child(label);

        const showReset = !failed && (useGlobalReset
            ? shouldShowResetGlobal(this._prefs, metric)
            : shouldShowReset(this._prefs, metric, providerKey));
        if (showReset) {
            const resetLabel = new St.Label({
                text: useGlobalReset
                    ? resetTextGlobal(this._prefs, metric)
                    : resetText(this._prefs, metric, providerKey),
                style_class: below
                    ? 'agent-quota-reset agent-quota-circle-reset below'
                    : 'agent-quota-reset agent-quota-circle-reset',
                style: `font-size: ${resetFontSize}px;`,
                x_expand: true,
                x_align: below ? Clutter.ActorAlign.CENTER : Clutter.ActorAlign.START,
            });
            resetLabel.clutter_text.ellipsize = Pango.EllipsizeMode.END;
            resetLabel.clutter_text.single_line_mode = true;
            textCol.add_child(resetLabel);
        }

        cell.add_child(textCol);
        return cell;
    }

    _circleMeter(pct, isRemaining, muted = false, circleRadius = 16, insufficient = false, gaugePercentMode = 'percent', failed = false, backendState = null) {
        // The arc and its number use the same floored value.  A failed fetch
        // renders the full arc in grey with no number: same shape, no data.
        const displayPct = failed ? 100 : flooredPercent(pct);
        // The colour follows the raw value, like the CLI bar and the tray
        // icon: 30.9% left must not turn amber at a threshold of 30 just
        // because the number is floored to 30.  The backend's own `state`
        // wins when present, so the gauges never re-derive the polarity.
        const state = !failed && backendState ? backendState
            : this._meterState(failed || pct === null || pct === undefined
                ? displayPct
                : Math.max(0, Math.min(100, pct)), isRemaining);
        const [r, g, b, a] = failed
            ? [0x8a / 255, 0x8a / 255, 0x8a / 255, 1.0]
            : meterFillColor(state, isRemaining, muted, insufficient);
        // All ring geometry comes from circleGaugeLayout, shared with the grid
        // row height and the settings preview.  The container always reserves
        // the number's height (even when it is hidden or the fetch failed), so
        // labels line up across cells of one row.
        const {
            width,
            height: gaugeHeight,
            stroke: strokeWidth,
            percentFont: fontSize,
            offset: offsetPx,
            centerY,
        } = circleGaugeLayout(
            circleRadius,
            this._settings.get_int('gauge-percent-font-size'),
            this._settings.get_int('gauge-percent-offset'),
        );
        const percentText = failed ? '' : circlePercentText(pct, gaugePercentMode);
        const container = new St.Widget({
            layout_manager: new Clutter.BinLayout(),
            style_class: 'agent-quota-circle-meter',
            width,
            height: gaugeHeight,
            style: `width: ${width}px; height: ${gaugeHeight}px;`,
            y_align: Clutter.ActorAlign.START,
        });
        const area = new St.DrawingArea({
            width,
            height: gaugeHeight,
            x_expand: true,
            y_expand: true,
        });
        area.connect('repaint', () => {
            const cr = area.get_context();
            const [w] = area.get_surface_size();
            const cx = w / 2;
            const cy = centerY;
            const radius = Math.max(1, (w - strokeWidth) / 2 - 0.5);

            cr.setOperator(Cairo.Operator.CLEAR);
            cr.paint();
            cr.setOperator(Cairo.Operator.OVER);
            cr.setLineWidth(strokeWidth);
            // Flat ends keep the gap edges clean; no rounded needle-like cap.
            cr.setLineCap(Cairo.LineCap.BUTT);

            // The opening never moves: only the green remainder shrinks.
            cr.setSourceRGBA(1, 1, 1, 0.16);
            cr.arc(cx, cy, radius, GAUGE_START_ANGLE, GAUGE_END_ANGLE);
            cr.stroke();

            const arc = gaugeArcAngles(displayPct, strokeWidth, radius);
            if (arc) {
                cr.setSourceRGBA(r, g, b, a);
                cr.arc(cx, cy, radius, arc.startAngle, arc.endAngle);
                cr.stroke();
            }

            cr.$dispose();
        });
        container.add_child(area);

        if (percentText) {
            const pctLabel = new St.Label({
                text: percentText,
                style_class: insufficient
                    ? 'agent-quota-circle-pct agent-quota-insufficient'
                    : 'agent-quota-circle-pct',
                style: `font-size: ${fontSize}px;`,
                x_align: Clutter.ActorAlign.CENTER,
                y_align: Clutter.ActorAlign.CENTER,
                x_expand: true,
                y_expand: true,
            });
            pctLabel.clutter_text.line_alignment = Pango.Alignment.CENTER;
            pctLabel.translation_y = Math.round(centerY + offsetPx - gaugeHeight / 2);
            // Let St.Label centre the text in the gauge; the previous ink-extent
            // nudge over-corrected wide values such as "100".
            container.add_child(pctLabel);
        }
        return container;
    }

    _setIconState(state) {
        for (const name of ['ok', 'warning', 'critical', 'error'])
            this._icon.remove_style_class_name(`agent-quota-${name}`);
        // 'neutral' (and null) keeps the Shell's default symbolic colour: an
        // uncoloured icon must not read as the healthy green.
        if (state && state !== 'neutral')
            this._icon.add_style_class_name(`agent-quota-${state}`);
    }

    _meterState(pct, isRemaining = true) {
        if (pct === null || pct === undefined)
            return 'ok';
        // Fallback for backends that predate per-metric state: mirror the
        // backend rule through the same helper, polarity flip included.
        const remaining = isRemaining ? Number(pct) : 100 - Number(pct);
        return stateFromRemaining(remaining, this._lastPayload?.display ?? null);
    }

    _iconState(statuses) {
        return topbarIconState(statuses, {
            mode: this._settings.get_string('topbar-icon-mode'),
            pinned: this._settings.get_strv('topbar-metrics'),
            thresholds: this._lastPayload?.display ?? null,
        });
    }

    destroy() {
        this._destroyed = true;
        if (this._settingsSignal)
            this._settings.disconnect(this._settingsSignal);
        this._themeContext.disconnect(this._themeSignal);
        if (this._refreshId)
            GLib.source_remove(this._refreshId);
        for (const timeoutId of this._timeoutIds)
            GLib.source_remove(timeoutId);
        this._timeoutIds.clear();
        for (const subprocess of this._subprocesses) {
            try {
                subprocess.force_exit();
            } catch (_error) {
                // The process may have exited between the check and cleanup.
            }
        }
        this._subprocesses.clear();
        this._hideTooltip();
        this._setErrorBadge(false);
        super.destroy();
    }
});

export default class AgentQuotaExtension extends Extension {
    enable() {
        log(`agent-quota: loaded ${UI_REVISION}`);
        this._theme = St.ThemeContext.get_for_stage(global.stage).get_theme();
        this._stylesheetFile = this.dir.get_child('stylesheet.css');
        this._theme.load_stylesheet(this._stylesheetFile);

        this._settings = this.getSettings();
        // v5 exposed this as one global switch. Preserve an explicit old
        // choice when upgrading, then let each provider be configured alone.
        if (this._settings.get_user_value('show-reset-when-full')?.deepUnpack()) {
            for (const provider of PROVIDER_KEYS) {
                const key = `show-reset-when-full-${provider}`;
                if (this._settings.get_user_value(key) === null)
                    this._settings.set_boolean(key, true);
            }
        }
        // The widget layout replaced the per-provider reset switches with one
        // global rule.  Preserve an explicit old provider choice on upgrade.
        if (this._settings.get_user_value('show-reset-when-full-global') === null
            && PROVIDER_KEYS.some(provider =>
                this._settings.get_user_value(`show-reset-when-full-${provider}`)?.deepUnpack())) {
            this._settings.set_boolean('show-reset-when-full-global', true);
        }
        this._labelMigrator = createMetricLabelMigrator(
            this._settings,
            error => log(`agent-quota: label migration failed: ${error}`),
        );
        this._migrateLegacyMetricLabels();
        // The settings server can restore old hidden labels from config.toml.
        // The migrator ignores its own writes and skips current values.
        this._hiddenMetricsSignal = this._settings.connect('changed::hidden-metrics', () => {
            this._migrateLegacyMetricLabels(['hidden-metrics']);
        });
        this._indicator = new AgentQuotaIndicator(
            this.dir,
            this._settings,
            () => this.openPreferences(),
        );
        Main.panel.addToStatusArea('agent-quota', this._indicator, 1, 'right');
    }

    /**
     * Update renamed gauge labels and remove retired labels from saved settings.
     * See the migration rules in meter-layout.js.
     */
    _migrateLegacyMetricLabels(keys) {
        this._labelMigrator?.(keys);
    }

    disable() {
        if (this._hiddenMetricsSignal && this._settings)
            this._settings.disconnect(this._hiddenMetricsSignal);
        this._hiddenMetricsSignal = 0;
        this._labelMigrator = null;
        this._indicator?.menu?.close({animate: false});
        this._indicator?.destroy();
        this._indicator = null;
        this._settings = null;
        if (this._stylesheetFile) {
            this._theme.unload_stylesheet(this._stylesheetFile);
            this._stylesheetFile = null;
        }
    }
}
