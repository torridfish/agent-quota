# agent-quota

> One quota tracker for the AI coding tools you actually use: a terminal table, a GNOME popup, and a shared provider backend.

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square)](pyproject.toml)
[![GNOME 50](https://img.shields.io/badge/GNOME-50-4A86CF?style=flat-square)](#gnome-popup)
[![License: MIT](https://img.shields.io/badge/license-MIT-2f7d5a?style=flat-square)](LICENSE)

<p align="center">
  <img src="./assets/preview.png" alt="agent-quota CLI table next to the GNOME popup with provider cards, gauges, and reset countdowns" width="100%">
</p>

<p align="center">
  <sub><strong>CLI</strong> — scriptable terminal tables &nbsp;&nbsp;·&nbsp;&nbsp; <strong>GNOME popup</strong> — a shared gauge grid in the top panel</sub>
</p>

`agent-quota` displays subscription windows, rate limits, credits, and prepaid balances. The supported providers are **Claude**, **OpenAI Codex**, **GitHub Copilot**, **Z.ai**, **Gemini (Antigravity)**, **OpenCode**, **OpenRouter**, **DeepSeek**, and **Kimi (Moonshot AI)**. It reuses per-account CLI config directories, browser cookies for the remaining cookie-based providers, API keys, local CLI credentials, and the output of official CLIs. It never stores passwords.

## Why

- **Plan around resets, not guesses.** See the remaining percentage, the reset countdown, and which window is actually blocking you.
- **Two surfaces, one rulebook.** The terminal table, the GNOME popup, and the top-bar icon share the provider adapters, the cache, the credential handling, and the warning/critical thresholds in `config.toml`, so they cannot disagree about what is amber or red.
- **Credit balances.** The CLI and popup show balances for Codex workspace credits, OpenCode Zen, OpenRouter, DeepSeek, and Kimi.
- **Make the popup yours.** Arrange provider cards on a shared grid, reorder gauges, and tune spacing, padding, gauge size, and percentage display.
- **Privacy-first.** Credentials stay in local config files, CLI config directories, or browser sessions. The GNOME settings page runs on localhost and writes API keys write-only.

## Install

### CLI

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
# from a clone
uv sync
uv run agent-quota

# or install it as a uv tool
uv tool install .
agent-quota
```

### GNOME popup

The GNOME popup is delivered by a **GNOME Shell extension**. It supports GNOME 50 on Wayland and X11.

```bash
./install-gnome-extension.sh
gnome-extensions enable agent-quota@torridfish
```

The installer packages the Python backend into the extension and refreshes the matching global `agent-quota` command, keeping terminal and popup output in sync. `uv` is required. The browser settings server uses the system `/usr/bin/python3` with PyGObject (`python3-gi`); on Debian/Ubuntu install it with:

```bash
sudo apt install python3-gi
```

On GNOME 50 Wayland, log out and back in once after installing or updating if the installer reports that the in-memory extension module is still old.

## Quick start

```bash
agent-quota                       # one-shot CLI table
agent-quota setup                 # choose providers and save config.toml
agent-quota --watch               # refresh every 15 seconds
agent-quota --watch 30            # custom refresh interval
agent-quota --only claude,codex   # one-off provider subset
agent-quota --view usage          # usage-based limits only
agent-quota --view payg           # pay-as-you-go balances only
agent-quota --no-user             # hide the User column
agent-quota --json                # machine-readable JSON for integrations
agent-quota --write-state ~/.cache/agent-quota/state.json --interval 60
                                  # keep a state file fresh for panel widgets
```

`--json` keeps the same severity decisions as the tables: every metric carries `state` (`ok`/`warning`/`critical`) and `remaining` (percent still available, with pay-as-you-go metrics already inverted), and the payload repeats the active `display` thresholds, so an integration never has to re-derive the rules. The payload also carries the account identities the popup matches cards by (`workspace_id`, `account_id`, `key_fingerprint`) and per-provider cache freshness timestamps; `docs/state-file.md` documents every field.

Click the gauge in the right side of the GNOME top bar to open the **GNOME popup**. The colour of the top-bar icon itself is a configurable summary of your gauges (see "Top bar icon" below); a small `!` badge always means one or more provider fetches failed. Long provider errors are capped so the popup stays usable.

Open **Settings** at the bottom of the popup, or run `gnome-extensions prefs agent-quota@torridfish`, to configure the extension in your browser. The GTK window is only a short-lived launcher; the settings page is the browser app.

## Features

### CLI

- Terminal tables for usage windows and pay-as-you-go balances, with colour thresholds, reset countdowns, and optional plan/user metadata.
- Watch mode, provider subsets, usage/payg views, JSON output, atomic state-file writing for panel widgets, and per-provider cookie-browser selection where a provider still uses cookies.
- Stable cache files under `~/.cache/agent-quota/`, safe for concurrent one-shot and watch runs.

### Other desktop environments

The backend is desktop-independent; the GNOME extension is one frontend among several. `agent-quota --write-state PATH --interval SECS` atomically rewrites a JSON state file that panel widgets for KDE Plasma, XFCE, MATE, waybar, polybar, and other desktops read directly, without spawning the Python backend on every refresh. `docs/state-file.md` documents the file format and exit codes, and `examples/waybar/` ships a working waybar custom-module script.

### GNOME popup

- One shared gauge grid across every provider card: gauges line up on the same columns and rows across cards.
- A visual layout editor with drag-to-arrange cards, drag-to-reorder gauges, card gauge-column controls, undo/redo, reset, and JSON import/export.
- A provider with several quota pools (for example Antigravity) can be split into one card per pool from the layout editor's Quota pools section, so each pool is placed and labelled on its own; the merge action puts the single card back, and removing one pool card hides only that pool until it is shown again. A custom card label still overrides the pool name.
- Shared controls for grid columns (1–5), gauge spacing, card gap, card padding, and reset display.
- Gauge styling controls: 240° arc, percentage text mode, percentage offset, font sizes, and gauge radius.
- Provider headers with icon, plan, and optional user/organisation information.
- A localhost settings server with a one-time token, write-only credential handling, and automatic idle shutdown.

## Providers

| Provider | Source | What it shows |
|---|---|---|
| **Claude** | One CLI config directory per account (`claude-homes`, `CLAUDE_CONFIG_DIR`) | Reported 5-hour, 7-day and scoped weekly windows per account |
| **OpenAI Codex** | One CLI config directory per account (`codex-homes`, `CODEX_HOME`) | Standard-seat 5-hour/7-day windows; workspace credit allowance when spend controls expose it; legacy usage-based seats show credits only |
| **GitHub Copilot** | GitHub PAT or browser cookies | Monthly included Copilot quota and remaining allowance |
| **Z.ai** | API token (web JWT or GLM Coding Plan key) | Quota windows and remaining allowance |
| **Gemini (Antigravity)** | `agy -p /usage` (or saved OAuth accounts) | 5-hour and 7-day windows for Gemini, C/C, and other supported pools |
| **OpenCode Go** | `opencode auth login`, or several API keys in `go.conf` | 5-hour, 7-day, and 30-day windows per account |
| **OpenCode Zen** | Browser cookies, or several workspace IDs in `zen.conf` | Workspace credit balance per workspace |
| **OpenRouter** | Management API key | Credit balance |
| **DeepSeek** | API key | Prepaid credit balance |
| **Kimi (Moonshot AI)** | API key | Available balance, including cash/voucher split |

Pay-as-you-go balances are secondary to subscription windows, but remain first-class rows. Usage-based bars show the **remaining** allowance; colour shifts to yellow below 30% and red below 10%. When a provider-wide 7-day window is exhausted, its other percentage bars turn muted gray-green because they are no longer actionable. Rows without a percentage render as plain text. A zero Codex workspace credit balance keeps its percentage but renders neutral gray because the seat cannot spend it.

## Authentication

| Provider | Authentication |
|---|---|
| Claude | Sign in with the official Claude CLI in each account directory: `CLAUDE_CONFIG_DIR=~/.config/agent-quota/claude-homes/<id> claude auth login`. The account in `~/.claude` is read only (see below). |
| Codex | Sign in with the official Codex CLI in each account directory: `CODEX_HOME=~/.config/agent-quota/codex-homes/<id> codex login`. The account in `~/.codex` is read only (see below). |
| Copilot | Put a GitHub PAT with **Plan (read)** permission in `~/.config/agent-quota/copilot.conf`, or be logged into github.com for org-managed Copilot. |
| Z.ai | Put a web JWT or GLM Coding Plan API key in `~/.config/agent-quota/zai.conf`. |
| Gemini (Antigravity) | Install the `agy` CLI and run `agy` once to sign in. Optionally, write the plan and user labels or saved OAuth accounts in `~/.config/agent-quota/gemini.conf` (see below). |
| OpenCode Go | Run `opencode auth login` once; the key is read from `~/.local/share/opencode/auth.json`. For several accounts, add keys to `~/.config/agent-quota/go.conf` (see below). |
| OpenCode Zen | Be logged into [opencode.ai](https://opencode.ai/zen). For several workspaces, add IDs to `~/.config/agent-quota/zen.conf` (see below). |
| OpenRouter | Put a management key in `~/.config/agent-quota/openrouter.conf`. |
| DeepSeek | Put an API key in `~/.config/agent-quota/deepseek.conf`. |
| Kimi | Put an API key in `~/.config/agent-quota/moonshot.conf`. |

Supported cookie sources for the remaining cookie-based providers (Copilot and OpenCode Zen): `chrome`, `chromium`, `brave`, `edge`, `firefox`, `helium`. The first one with a valid session wins. Override the order with `--browser <name>` (repeatable), or for one provider with `--provider-browser KEY=NAME` (repeatable), for example:

```bash
agent-quota --browser firefox
agent-quota --browser firefox --provider-browser copilot=chrome
```

Claude and Codex no longer use browser cookies; each account is a CLI config directory with its own cache identity.

## Configuration

The first time you run `agent-quota` without a config file, it prompts you to choose which providers to monitor and writes `~/.config/agent-quota/config.toml`:

```toml
# agent-quota configuration
# Edit this file or run `agent-quota setup` to change.
enabled = ["claude", "codex", "copilot"]

[display]
# Shared by the CLI, the gauges, and the top-bar icon.
warning-threshold = 30    # remaining % that turns a bar yellow
critical-threshold = 10   # remaining % that turns a bar red
```

Each table has exactly one owner. `[gnome]` is the portable copy of the extension's own settings: the settings server writes it on every change and pushes it back into GSettings when it starts, so the file wins. `[display]` holds the thresholds, which have no dconf key at all: the settings page reads and writes them here directly, and the CLI reads the same table, so terminal bars, GNOME gauges, and the top-bar icon judge severity with one set of numbers. Both keys are optional and fall back to 30/10; spend-based (pay-as-you-go) bars invert them, so a balance that is 80% spent reads as 20% left. Only whole numbers are accepted, and a hand-edited pair with red at or above amber is normalized (swapped, or red lowered by one when equal) so red can never swallow every amber value. If you tuned the old GSettings thresholds, re-enter them once on the Appearance page.

For API-auth providers, `agent-quota setup` offers to collect the key inline and writes the matching per-provider config file. Re-run `agent-quota setup` any time to change the selection or update saved keys. `--only` overrides the configured set for one invocation. If stdin/stdout are not a TTY, the prompt is skipped and the tool falls back to all providers.

### Copilot

```ini
# ~/.config/agent-quota/copilot.conf
GITHUB_TOKEN=github_pat_...   # fine-grained PAT with "Plan (read)" permission
COPILOT_QUOTA=300             # monthly included quota; default 300
```

Org-managed Copilot accounts can omit `GITHUB_TOKEN`; the tool falls back to the GitHub Copilot settings page using browser cookies.

### Z.ai

```ini
# ~/.config/agent-quota/zai.conf
ZAI_TOKEN=your-Z.ai-api-key   # web JWT or GLM Coding Plan key
```

For a web session JWT: open [z.ai](https://z.ai), open DevTools → Network, find an `api.z.ai` request, and copy the `Authorization` value **without** the `Bearer ` prefix. GLM Coding Plan API keys are also accepted. The monitor expects the raw token, and Coding Plan tools must use the dedicated `https://api.z.ai/api/coding/paas/v4` endpoint; the general endpoint does not consume Coding Plan quota.

### OpenRouter

```ini
# ~/.config/agent-quota/openrouter.conf
OPENROUTER_API_KEY=sk-or-...
```

Use a management key with access to `GET /api/v1/credits`.

### Kimi (Moonshot AI)

```ini
# ~/.config/agent-quota/moonshot.conf
MOONSHOT_API_KEY=sk-...
```

Create a key at <https://platform.moonshot.ai/console/api-keys>. The row shows the available balance with its cash and voucher split. `available_balance` gates API calls; at zero, Moonshot returns `exceeded_current_quota_error`, which the row flags as `exhausted`. `cash_balance` can go negative, meaning the account is in debt. The international platform (`api.moonshot.ai`) bills in USD. China-platform users add:

```ini
MOONSHOT_BASE_URL=https://api.moonshot.cn/v1
```

The balance endpoint does not report a currency, so the host is used to infer it.

### Gemini (Antigravity)

With no saved accounts, the quota comes from the official CLI: agent-quota runs `agy -p /usage --output-format json` and reads the quota pools from the JSON result. This slash command does not start a model turn, so it does not use quota. In this mode, agent-quota does not read the `agy` OAuth token and does not call Google endpoints directly. If the result shows a model turn or comes from a command other than `/usage`, agent-quota shows an error and does not use the output. When `agy` is not on `PATH`, agent-quota also looks in `~/.local/bin/agy` and `/usr/local/bin/agy`. Before it asks for the quota, agent-quota runs `agy login --status`, which does not open a browser. agent-quota runs `/usage` only when this check reports that `agy` is signed in, because a signed-out `/usage` opens a browser login on every refresh. If `agy` is not signed in, agent-quota shows that you must run `agy login`. If the check fails (for example, an old `agy` that does not have `--status`), agent-quota shows an error. The check and `/usage` together have 25 seconds; after that, agent-quota stops `agy` and the processes that it started.

Antigravity shares quota across model families. Supported pools, including `Gemini` and `C/C`, can report 5-hour and 7-day windows. Usage within a pool is proportional to token cost.

`agy` does not report the plan or the account email. To show them, write them yourself, the same way as the OpenCode Go card titles. `agent-quota setup`, or **Providers → Gemini (Antigravity)** in the GNOME settings page, writes this file for you. In setup, press Enter to keep a saved value, or type `-` to remove it. On the settings page, clear a field to remove it:

```ini
# ~/.config/agent-quota/gemini.conf
GEMINI_PLAN=Pro
GEMINI_USER=you@example.com
```

Both keys are optional. When a key is not set, agent-quota shows the same default as for any provider without a plan or user. agent-quota reads the file on every refresh, so a change shows at once. These two labels apply to the `agy` card. Saved accounts use their titles instead. The file also holds the OAuth client and refresh tokens for saved accounts, described below.

### Gemini accounts

`agy` holds one sign-in. To show more than one Gemini account, add refresh tokens to `~/.config/agent-quota/gemini.conf`:

```ini
GEMINI_CLIENT_ID=your-client-id
GEMINI_CLIENT_SECRET=your-client-secret
GEMINI_REFRESH_TOKEN_1=refresh-token-for-work
GEMINI_TITLE_1=Work
GEMINI_REFRESH_TOKEN_2=refresh-token-for-home
GEMINI_TITLE_2=Home
```

`GEMINI_TITLE_<n>` is optional and must be unique. Without a title, the first free name from `Gemini`, `Gemini 2`, and later names is used. `GEMINI_ID_<n>` is the optional immutable card id. The tool writes it on the next save or token refresh, using the fingerprint of the current refresh token so an existing layout keeps its card. It never changes on its own, so a refresh-token rotation, a replaced token that keeps the id, or a rename does not move the card. Delete the line and the next save derives a new id from the current token. The GNOME settings page adds, renames, hides, and removes up to 10 accounts. A hand-written file can hold more. The first save removes stale spellings such as `GEMINI_REFRESH_TOKEN_0`. `GEMINI_PLAN` and `GEMINI_USER` still apply to the `agy` card.

With no refresh tokens, the provider keeps the `agy` behavior above. With one or more refresh tokens, the provider stops using `agy` and reads quota through Google OAuth and the Cloud Code API. Each account becomes one card with the identity `gemini:<stable id>` and its title in the `plan` field. A rename and automatic refresh-token rotation keep the card ID, position, gauge settings, hidden state, and account-scoped hidden pools. With two or more accounts, the **Show** switch on each account row (**Providers → Gemini**) hides or shows its card. The layout page and pool split also keep per-account cards. Saved accounts use `~/.cache/agent-quota/gemini-accounts.json`. Each access token is cached separately with mode 0600 in `~/.cache/agent-quota/gemini-token-<stable id>.json`. Errors are retried after 15 seconds, and an error card keeps the account title and id. Account requests run concurrently with four shared slots and a per-account deadline, so a slow or rejected account does not hide the other cards. Token exchanges run concurrently outside the credential-file lock, so a slow exchange does not block other accounts or a settings save. A short-lived `GEMINI_REFRESHING_<fingerprint>` marker prevents two processes from exchanging the same refresh token at the same time; a marker older than 30 seconds expires. A rotated refresh token returned by Google is written back to `gemini.conf` in a short locked compare-and-swap edit without renumbering the other accounts.

Quota requests use the `antigravity/cli/<version>` client identity reported by the installed `agy`, try `daily-cloudcode-pa.googleapis.com` before `cloudcode-pa.googleapis.com`, fall back to the CLI project cache when `loadCodeAssist` returns no project, and backfill a missing Gemini 5h bucket from `fetchAvailableModels`. Response bodies are limited to 4 MB before JSON decoding.

An unreadable or invalid UTF-8 `gemini.conf` shows an error card. It does not fall back to `agy` and does not remove saved access-token caches. Only a missing file or a readable file without refresh tokens uses the `agy` fallback.

#### Create a refresh token manually

When `GEMINI_CLIENT_ID` and `GEMINI_CLIENT_SECRET` are both set, the provider uses that Google OAuth client for token refresh. When neither is set, it falls back to the OAuth client credentials embedded in the installed `agy` binary. The binary does not supply extra refresh tokens. User-configured client credentials take priority. To create one token for another Google account:

1. Create a **Web application** OAuth client in the Google Cloud Console. Add `https://developers.google.com/oauthplayground` as an authorized redirect URI.
2. Open the [OAuth Playground](https://developers.google.com/oauthplayground/). Open its settings and select **Use your own OAuth credentials**. Enter the client ID and secret from step 1.
3. Select the `https://www.googleapis.com/auth/cloud-platform` scope. Authorize with the Google account that you want to add, then exchange the authorization code for tokens with offline access.
4. Copy the refresh token into `GEMINI_REFRESH_TOKEN_<n>`. Repeat the authorization with another Google account for each additional refresh token. All tokens can use the same client ID and secret.

Google documents this OAuth flow, but it does not publish `retrieveUserQuotaSummary` as a public API for user-created OAuth clients. Google can reject a refresh token or quota request even when token refresh succeeds. The account card then shows the error. A Google Cloud project in OAuth **Testing** status can also give refresh tokens that expire after seven days for sensitive scopes.

The settings server exposes saved account titles and fingerprints at `GET/POST /api/gemini-accounts`. Refresh tokens and client secrets are write-only and are never returned by the API, CLI JSON, or state file.

### Codex plans and usage

Standard-seat Codex reports its included 5-hour and 7-day windows. When workspace spend controls expose one, it also shows the monthly credit allowance used after included usage is exhausted. Legacy usage-based Codex seats have no included windows, so the workspace credit allowance replaces them. Both seat types use `Business (<workspace name>)` for the plan label. Each saved CLI directory is shown as its own account card. When no saved directories exist, the extension shows the read-only ambient account from `CODEX_HOME`, or `~/.codex` when that variable is unset.

### Codex accounts

Each Codex account is a directory owned by agent-quota under `~/.config/agent-quota/codex-homes/<id>/`. Sign in with the official Codex CLI in that directory:

```bash
CODEX_HOME=~/.config/agent-quota/codex-homes/<id> codex login
```

The CLI writes `<dir>/auth.json`. agent-quota reads `tokens.access_token`, `tokens.refresh_token` and `tokens.account_id` (or recovers the account id from the token JWT) and calls `GET https://chatgpt.com/backend-api/wham/usage` with the `ChatGPT-Account-Id` header. OpenAI API keys (`OPENAI_API_KEY`) and personal access tokens (`personal_access_token`) are distinguished from OAuth and are refused for `wham/usage` with a message that tells you to run `codex login`.

On an expired or rejected token in a directory agent-quota owns, it exchanges the refresh token under the shared credential-file lock. The exchange runs before the fetch deadline reserve, so a one-shot run does not exit in the middle of a rotation, and two processes never exchange the same single-use refresh token twice. The new tokens are written back to `auth.json` only when the file still holds the snapshot that started the refresh (compare-and-swap), with private `0600` permissions and every other field preserved.

When `CODEX_HOME` is set in the user's shell, agent-quota reads that directory as the ambient Codex account. Otherwise it reads `~/.codex`. Ambient accounts are read only. agent-quota never refreshes or writes their files. If an ambient token is expired or rejected, the card says to sign in again with the CLI.

**Adding and removing accounts.** **Providers → Codex** in the GNOME settings page adds a directory, starts `codex login` for it, and shows the CLI's browser URL or device code with copy and open controls. It does not embed a browser. Each directory becomes its own card, titled by you; the title is stored in the directory's private `account.json`. Removing an account removes its directory. `agent-quota setup` can also create an empty directory and prints the sign-in command.

**Card identity.** A card's layout id is its directory id and never changes when you rename the account or rotate tokens. New directories get a random immutable id.

**Migration from `codex.conf`.** Releases before this one read pasted tokens from `~/.config/agent-quota/codex.conf`. On first run, each saved legacy account becomes an empty directory named from its old card id (`CODEX_ID_<n>` when present, otherwise the refresh/access token fingerprint). Its old card id is kept so the layout card, gauge columns and hidden state survive. The old `codex.conf` file stays readable for one release, but its pasted tokens are never copied into the new directory. The card shows a migration message that tells you to re-authenticate with the CLI in that directory; after you sign in there, the card uses the same id. Pasted `CODEX_ACCESS_TOKEN_<n>` and `CODEX_REFRESH_TOKEN_<n>` accounts are no longer accepted by the settings page or setup.

### Claude accounts

Each Claude account is a directory owned by agent-quota under `~/.config/agent-quota/claude-homes/<id>/`. Sign in with the official Claude CLI in that directory:

```bash
CLAUDE_CONFIG_DIR=~/.config/agent-quota/claude-homes/<id> claude auth login
```

The CLI writes `<dir>/.credentials.json`. agent-quota reads the `claudeAiOauth` access token and calls `GET https://api.anthropic.com/api/oauth/usage` with the Claude Code OAuth beta header. The endpoint needs the `user:profile` scope; a sign-in that lacks it gets a message that tells you to sign in again with the CLI. The provider tolerates optional response fields: missing 5-hour or 7-day windows, scoped weekly `limits`, credits and extra usage are all optional. For directories that agent-quota owns, it refreshes an expired or rejected access token at `https://platform.claude.com/v1/oauth/token`. It saves rotated credentials under the shared file lock after it verifies the account metadata and credential snapshot. An ambient account is read only and is never refreshed or written.

When `CLAUDE_CONFIG_DIR` is set in the user's shell, agent-quota reads that directory as the ambient Claude account. Otherwise it reads `~/.claude`. If an ambient token is expired or rejected, the card says to sign in again with the CLI. For sign-in, the settings page searches the inherited `PATH` and common CLI install directories, including `~/.local/bin`, `/usr/local/bin`, npm, nvm, bun, volta, pnpm and fnm locations.

**Adding and removing accounts.** **Providers → Claude** in the GNOME settings page adds a directory, starts `claude auth login` for it, and surfaces the CLI's browser URL or device code with copy and open controls. Each directory becomes its own card, titled by you. Removing an account removes its directory. `agent-quota setup` can also create an empty directory and prints the sign-in command.

**Card identity.** A card's layout id is its directory id and never changes when you rename the account or sign in again.

**Migration from `claude.conf`.** On first run, each legacy `CLAUDE_SESSION_KEY_<n>` account in `~/.config/agent-quota/claude.conf` becomes an empty directory named from its session-key fingerprint, which was its old card id. The old card id is kept so the layout survives. The old `claude.conf` stays readable for one release, but its pasted session keys are never copied into the new directory. The card shows a migration message that asks you to re-authenticate with the CLI in that directory; after you sign in there, the card uses the same id. Pasted session keys are no longer accepted by the settings page or setup.

### OpenCode Go accounts

By default the Go provider reads the single key that `opencode auth login` stores in `~/.local/share/opencode/auth.json`. To show several subscriptions at once, list each key in `~/.config/agent-quota/go.conf`:

```ini
GO_API_KEY_1=sk-...
GO_TITLE_1=Personal
GO_API_KEY_2=sk-...
GO_TITLE_2=Work
```

Each key becomes its own card. `GO_TITLE_<n>` is the card title and must be unique; without it the first free `Go N` is used. `agent-quota setup`, or **Providers → OpenCode** in the GNOME settings page, writes this file for you and asks for a title with every key. The editors add up to 10 accounts; more keys in the file are still shown. Stale spellings such as `GO_API_KEY_0` or `GO_API_KEY_01` are ignored and removed on the next save.

In the GNOME extension, each saved account has its own card on the **Layout** page, so you can set its position and gauges separately. With two or more accounts, the **Show** switch on each account row (**Providers → OpenCode**) hides or shows that card in the popup; you can also drag a card to the tray on the Layout page. At least one account stays visible while OpenCode Go is on. A card's layout follows its API key, so renaming an account keeps its position, gauge columns, gauge order and hidden state. Replacing the key gives it a new card.

### OpenCode Zen workspaces

Without numbered entries, the balance shown is the workspace selected by `WORKSPACE_ID`, or the first workspace listed by the console API:

```ini
# ~/.config/agent-quota/zen.conf
WORKSPACE_ID=wrk_xxxxxxxxxxxxxxxx
```

To show several workspaces as separate cards, list numbered workspace IDs. `WORKSPACE_TITLE_<n>` is optional and keeps its punctuation and inner whitespace; leading and trailing whitespace is trimmed. Without a title the card title is the workspace ID. You can save up to 10 workspaces.

```ini
# ~/.config/agent-quota/zen.conf
WORKSPACE_ID_1=wrk_xxxxxxxxxxxxxxxx
WORKSPACE_TITLE_1=Personal
WORKSPACE_ID_2=wrk_yyyyyyyyyyyyyyyy
WORKSPACE_TITLE_2=Work (EU)
```

While signed in at opencode.ai, open https://opencode.ai/console/api/orgs in the browser and read the `id` of each workspace. **Providers → OpenCode Zen** in the GNOME settings page adds, renames and removes these workspaces. Each card uses `zen:<workspace ID>` in the layout and supports the shared Show switch, custom card labels and workspace-scoped hidden pools. To return to the single card, clear every numbered entry. `WORKSPACE_ID` remains the fallback and stays untouched by saves from the editor.

The balance is cached for 120 seconds per workspace. Workspace IDs, titles and browser selection are part of the cache identity, so an edit fetches again. A failing workspace keeps its error card and does not hide balances from healthy workspaces. Failed workspace fetches are not cached, so the next refresh tries again.

## GNOME popup

The GNOME popup is the visual surface of the GNOME Shell extension. Click the top-bar gauge to open a shared grid of provider cards, each with its own gauges and reset countdowns. The popup is designed for a quick glance: the icon stays compact, while the popup can show every provider and window you care about.

Open **Settings** at the bottom of the popup, or run:

```bash
gnome-extensions prefs agent-quota@torridfish
```

The extension launches a local settings server and opens the settings page in your browser. The browser app has four sections:

- **General** — override the `config.toml` provider set, choose which providers appear, reorder them, and set the refresh interval.
- **Providers** — per-provider authentication and display options: CLI sign-in (copyable command plus browser URL, device code or manual code entry), ambient and saved CLI accounts, cookie browser for the remaining cookie-based providers, write-only API keys, and displayed gauges.
- **Layout** — the shared widget-grid editor. Drag cards, drag gauges, choose gauge columns, adjust grid columns/spacing/padding, undo/redo, reset, and import/export JSON.
- **Appearance** — quota colours (stored in `[display]`, read by the CLI, no dconf copy), the top bar icon mode and gauge selection, gauge radius, percentage mode/offset/fonts, user/organisation header switches, and the Settings action.

The settings server binds to `127.0.0.1` on a random port, uses a per-launch access token, and stops after 30 minutes without activity. The browser page also has a **Stop server** button. API keys are write-only: the page can report whether a credential is configured, but never reads the existing value back. Credential files stay under `~/.config/agent-quota/` with `0600` permissions.

The GTK Preferences window is only a launcher. Once the browser settings page opens, the launcher closes; the server keeps running for the browser tab.

Gauges use a 240° arc with a fixed 120° opening at the bottom. The green remainder is anchored at the lower-left edge and shrinks from the right edge back toward it as quota is consumed; the arc ends are flat rather than rounded. **Gauge percentage** places `99%`, `99`, or no value in that opening, with an optional fixed font size (`0` keeps it proportional to the radius). Popup percentages are always floored (99.6 → 99) so the number can never read above the arc. The provider icon sits next to the plan instead of the provider name.

**Top bar icon.** The icon colour follows the same severity rules as the gauges, but the scope is yours to choose. **Worst gauge** never looks healthier than your least healthy window; **Average** keeps the older mean behaviour, applied after pay-as-you-go metrics are converted to *remaining*; **No colour** leaves the icon neutral, while the error badge still reports failed providers. **Top bar gauges** pins the scope to specific windows, which matters once several providers share a window label: Claude's `Team 5h` and `Business 5h` are separate choices, and pinning one leaves the icon following it even while the popup shows everything. Select nothing to follow the gauges visible in the popup. Pins survive a provider that is temporarily missing from the payload, so a failing fetch does not silently unpin it.

**Appearance → Show user information** controls the account name on the right side of each provider header (one-column cards show only the plan); switching it off leaves only the plan. **Show organization name** controls the trailing workspace in Claude/Codex `Team (…)` and `Business (…)` plans. Both are presentation-only, GNOME-only switches: they do not change the payload, cache, or CLI output, and they are not data redaction — the extension still fetches and stores the same account data.

If the widget layout ever throws while rendering, the popup shows a plain "Cannot render quotas" row with the reason instead of staying blank.

## Caching

Agent Quota caches results in `~/.cache/agent-quota/`. Claude and Codex cache each account separately under a key derived from its config directory id, title and directory path; the cached identity also records a credential-file digest, so a changed credential invalidates that account while other accounts stay cached. The cache lasts 60 seconds for most providers and 120 seconds for Z.ai, Codex accounts, OpenCode Go, OpenCode Zen, Gemini, and saved Gemini accounts. A saved Gemini result with an error lasts 15 seconds. Refreshed Gemini access tokens use one private file for each stable account id. Concurrent runs coordinate through `.updating` marker files. If a cache write fails, the CLI warns once on stderr and the reported freshness still uses the fetch time.

## Privacy

- Browser cookies (for providers that still use them), API keys, local CLI credentials, and OAuth refresh tokens are reused; no passwords are stored. Saved Gemini accounts also store the user's OAuth client ID and secret in `gemini.conf` with mode 0600.
- Claude and Codex accounts live in `~/.config/agent-quota/claude-homes/<id>/` and `~/.config/agent-quota/codex-homes/<id>/`; the user's own `~/.claude` and `~/.codex` sign-ins are read only.
- API keys live only in `~/.config/agent-quota/*.conf` with restrictive permissions.
- The GNOME settings page is served only on `127.0.0.1`, requires a per-launch token, and never exposes saved secret values.
- `agent-quota` reads a small set of known credential, cache, and config locations. It does not crawl the filesystem or scan shell history.
- `--json` and `--write-state` expose quota data only; neither includes credentials. Providers report HTTP status and reason without copying response bodies, a provider removes its own credential from response metadata (values and keys) before formatting or caching, and every string in a payload (errors, identities, metric text, dictionary keys) receives a final redaction pass before output.

## Development

```bash
uv sync
uv run agent-quota

# run the full test suite
uv run python -m unittest discover -s tests
node --test tests/*.mjs
```

Each provider also has a standalone debug CLI:

```bash
uv run python -m providers.claude
uv run python -m providers.codex
uv run python -m providers.copilot
uv run python -m providers.zai
uv run python -m providers.zen
uv run python -m providers.go
uv run python -m providers.openrouter
uv run python -m providers.deepseek
uv run python -m providers.moonshot
```

## Credits

Originally based on [waybar-ai-usage](https://github.com/NihilDigit/waybar-ai-usage) by [@NihilDigit](https://github.com/NihilDigit).

## License

MIT — see [LICENSE](LICENSE).
