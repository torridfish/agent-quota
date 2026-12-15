# The agent-quota state file

`agent-quota` ships one data payload and three surfaces:

| Surface | Command | Consumer |
|---|---|---|
| Terminal tables | `agent-quota` | the CLI |
| JSON on stdout | `agent-quota --json` | the GNOME Shell extension, scripts |
| State file on disk | `agent-quota --write-state PATH [--interval SECS]` | panel widgets of any desktop environment |

The state file exists so a KDE Plasma widget, an XFCE or MATE applet, a waybar
or polybar module, or any other panel can read the quota state without
spawning the Python backend on every refresh. A small writer process keeps the
file current; the panel just reads a JSON file.

## Writing the state file

One shot (write once, exit):

```bash
agent-quota --write-state ~/.cache/agent-quota/state.json
```

Loop mode (rewrite every 60 seconds until interrupted):

```bash
agent-quota --write-state ~/.cache/agent-quota/state.json --interval 60
```

Behavior both modes share:

- The write is atomic. The payload goes to a temp file in the target directory
  and is renamed over the target, so a reader always sees either the previous
  file or the new one in full, never a partial write. No locking is needed on
  the reader side.
- One writer per state file. The writer holds an exclusive `flock` on
  `<path>.lock` for its whole lifetime; a second `--write-state` instance
  refuses to start with exit code `2` and a message naming the lock, so an
  older snapshot cannot overwrite a newer one. The lock file stays on disk
  (`0600`) after the writer exits: removing it would let two later processes
  lock different inodes and both believe they are alone.
- The file is created with mode `0600` because the payload carries account
  identities (plan, user email, key fingerprints).
- A provider problem (expired CLI sign-in, network failure) is data, not a
  write failure: it shows up in the payload's `state` and `error` fields, and
  the exit code stays `0`.
- Exit codes: `0` when the file was written (or the loop ended normally),
  `2` when the file could not be written (missing directory, permission
  refused, or a target that is not a file such as `.` or `/`). The message
  goes to stderr, and the previous file, if any, stays intact. An empty
  `--write-state` value is rejected the same way rather than silently
  falling back to table output.
- `--interval SECS` takes a minimum of 1. It requires `--write-state`, and
  `--write-state` cannot be combined with `--json`, `--watch`, or a
  subcommand. Rounds are scheduled against a monotonic deadline: `SECS` is the
  start-to-start spacing, not a sleep after the work, so a 10-second fetch with
  `--interval 60` still starts the next round 60 seconds after the previous
  one. A round that overruns one or more deadlines skips the missed slots
  instead of bursting to catch up. The loop follows retuned `[display]`
  thresholds between rounds, reports a failed write once on stderr, and retries
  on the next round.
- `SIGINT` and `SIGTERM` end the loop cleanly with exit code `0`.

A systemd user unit is one way to run the writer:

```ini
[Unit]
Description=agent-quota state file writer

[Service]
ExecStart=%h/.local/bin/agent-quota --write-state %h/.cache/agent-quota/state.json --interval 60
Restart=on-failure

[Install]
WantedBy=default.target
```

## File format

One JSON object, UTF-8, followed by a newline. `schema_version` is `1` today;
when a field changes meaning, the version number changes too, so a panel can
detect the break instead of misreading the data.

```json
{
  "schema_version": 1,
  "generated_at": "2026-02-14T09:30:00.123456+00:00",
  "updated_at": "2026-02-14T09:30:00.123456+00:00",
  "display": {"warning_threshold": 30, "critical_threshold": 10},
  "statuses": [
    {
      "key": "claude",
      "name": "Claude",
      "mode": "usage",
      "plan": "Pro",
      "user": "ada@example.com",
      "source": "browser",
      "workspace_id": "ws-1",
      "identity": {
        "plan": "Pro",
        "user_name": "ada@example.com",
        "account_id": "acc-123",
        "workspace_id": "ws-1",
        "key_fingerprint": "fp:abcd"
      },
      "account_id": "acc-123",
      "key_fingerprint": "fp:abcd",
      "account": false,
      "state": "ok",
      "error": "",
      "freshness": {
        "file": "claude.json",
        "updated_at": "2026-02-14T09:30:00+00:00",
        "age_seconds": 12.345,
        "ttl_seconds": 60,
        "stale": false
      },
      "metrics": [
        {
          "label": "5h",
          "value": "72%",
          "pct": 72.0,
          "state": "ok",
          "remaining": 72.0,
          "reset": "4h19′",
          "is_remaining": true,
          "muted": false,
          "insufficient": false,
          "pool": ""
        }
      ]
    }
  ]
}
```

Field notes:

- `schema_version`: integer, the payload contract version.
- `generated_at`: when this payload was built (ISO 8601, UTC offset).
  `updated_at` is the historical alias from `--json` and carries the same
  instant. Neither says when the data was fetched; `freshness` does.
- `display`: the resolved `[display]` thresholds. A metric is `warning` or
  `critical` when its `remaining` percent is at or below them, so a panel
  never re-derives the rules.
- `statuses`: one card per enabled provider account, in provider order.
- `key` / `name` / `mode`: provider id, display name, and `usage` or `payg`.
- `plan` / `user` / `source`: what the popup header shows.
- `account`: boolean, true for one card of a saved multi-account provider
  (Claude and Codex CLI directories, OpenCode Go keys, and saved Gemini
  accounts). A workspace card of an ambient CLI sign-in
  has `workspace_id` set but `account` false. The same flag is repeated
  inside the `identity` block for Codex cards.
- `workspace_id` and `identity`: the same account identities the GNOME popup
  uses for layout and hidden-card matching. For OpenCode Go, Codex account
  cards and Claude session-key account cards, `workspace_id` is the
  credential fingerprint and `identity.key_fingerprint` repeats it, so a
  widget can match cards across restarts even after an account is renamed.
  A numbered OpenCode Zen workspace uses its raw `wrk_...` workspace ID as
  `workspace_id`. Its `plan` is the saved `WORKSPACE_TITLE_<n>`, or the
  workspace ID when no title is saved. `identity.workspace_id` repeats the
  ID, `identity.account_title` repeats the title, and `source` is `browser`.
  A workspace keeps its card ID when its title changes or the list is
  renumbered. With no numbered entries, Zen keeps the bare `zen` card for
  `WORKSPACE_ID` or the browser default workspace.
  Codex account cards also carry `identity.account: true` and
  `identity.account_title`; Claude account cards carry `source: "session
  key"`. Saved Gemini account cards carry `source: "oauth"`,
  `identity.account: true`, and `identity.account_title`. Their `plan` is the
  saved title verbatim, their `workspace_id` is the saved `GEMINI_ID` or the
  initial refresh-token fingerprint, and an error card keeps both fields. The
  id stays fixed across refresh-token rotation, so widgets keep matching the
  card after Google rotates the credential. The single fallback `agy` card uses
  `key: "gemini"`, an empty `workspace_id`, and `account: false`.
  `account_id` and `key_fingerprint` are lifted to the card for
  convenience; both are `""` when the provider has no such id. The identity
  block is whitelisted to a fixed set of account fields (plan, team,
  organization, user, account and workspace ids, source, `account_title`)
  and every string is redacted; the `account` boolean is preserved as-is and
  unknown provider fields never reach the payload.
- `state`: `ok`, `auth_err`, or `net_err` for the card as a whole;
  `error` carries a short reason. Provider errors never remove the card.
  Providers do not copy HTTP response bodies into errors: an HTTP failure is
  reported as its status and standard reason (`HTTP 401 Unauthorized
  (OpenRouter)`), and numeric conversion errors name the field only
  (`API error: total_credits is not a finite number`), never the raw value.
  A provider that formats server-supplied data into a message removes the
  credential it holds. Error text then passes through `redact_secrets` as a
  second line of defense: bearer tokens, quoted values (including embedded
  spaces, `#`, and escaped characters), query parameters (`?key=`,
  `?token=`), whole Authorization and Cookie headers with several
  assignments, short labelled values, and well-known credential shapes
  (`sk-...`, GitHub tokens, Google API keys, JWTs) become `[redacted]`, so a
  rejected credential cannot reach the file. A `password` or `passwd` label
  always redacts the value that follows, regardless of case, length, or
  numeric content, including values that contain `=` (a following
  `name=value` assignment is not part of the value); adjacent credential
  labels (`token password summerhouse`) are redacted as one credential, and
  quoted values are covered. A bare prose value may also contain `=` (a
  Base64 token ending in `=` or `==` is redacted), while a following
  `name=value` assignment is handled by the assignment pass. An ordinary
  prose prefix in the same clause (a
  date, or `token expired`) does not stop the scan, so a later password is
  still redacted. The date exemption applies only to a display name
  (`Session 2026-04-14` is prose, not a credential); `access_token
  2026-04-14` is a credential and is redacted.
- `freshness`: the cache file the fetch actually used, reported as `file`,
  `updated_at` (ISO 8601 mtime) and `age_seconds`, with `stale` true once
  `age_seconds` reaches `ttl_seconds`. `ttl_seconds` is the effective TTL that
  fetch applied, not a global default: 60 seconds for most providers, 120 for
  Gemini, OpenCode Go and OpenCode Zen, and 15 for an OpenCode Go entry that
  carries errors. A browser-scoped cache (`claude:firefox.json`) is reported
  by its own name. Each numbered Zen workspace has its own cache file, named
  from its workspace ID, title and browser, so a title change fetches again
  and one workspace's age does not describe another card. Auxiliary caches
  such as `copilot_user.json` (username metadata, one-hour lifetime) are
  never used as a card's freshness source. Saved Gemini accounts report
  `gemini-accounts.json`, or 15 seconds while a card has an error. Access
  tokens from saved Gemini accounts use separate private files
  (`gemini-token-<stable id>.json`) and are not quota freshness sources.
  `null` when the fetch used no cache at all (it failed before reading or
  writing one). If writing the cache fails, the provider warns once on
  stderr and its freshness uses the fetch time, not the stale mtime of the
  file left on disk.
- `age_seconds` is measured when the payload is written. A reader must add the
  time since `generated_at` to get the data age at read time; the waybar
  example shows how. A stopped writer otherwise leaves a frozen, fresh-looking
  `age_seconds` forever.
- `metrics[].remaining`: percent of quota still available, with pay-as-you-go
  spend already inverted, so a panel can compare and sort directly. `null`
  for a metric without a percentage (for example a currency balance);
  such a metric carries the amount in `value`.
- `metrics[].label`, `value`, and `reset`: metric text is provider-supplied
  too, so it is redacted like every other string. Numeric fields are
  validated with finite checks: a balance that is not a finite number renders
  as `0`, valid balances keep their decimal precision (`12345.67` is not
  rounded), and a malformed or non-finite percentage becomes JSON `null`
  instead of escaping into the payload. Absurd magnitudes (an exponent above
  1000, or more than 1000 digits) are rejected and render as `0`, so a
  hostile `1e999999999` cannot exhaust memory. The writer uses
  `allow_nan=False`, so a non-standard JSON number fails the write rather
  than reaching the file.
- `metrics[].reset`: a short human countdown (`4h19′`) as the CLI renders it.
- `metrics[].pool`: the quota pool name for providers with multiple pools
  (for example Gemini's `Gemini` / `C/C`), empty when the provider has none;
  it feeds the GNOME pool-split card identities and is available to external
  widgets that mirror them.
- No credentials: cookies, API keys, and tokens never appear in the payload.
  Every string in the payload, including metric text, nested identity values,
  and dictionary keys, receives a final redaction pass. A provider that knows
  its own credential removes the exact value from response-derived text at the
  boundary, before formatting or caching: Z.ai scrubs the whole response
  (values and keys, so `data.level` and unknown `limits[].type` cannot reach
  the plan or a metric label in a formatted or case-changed shape) and scrubs
  again when reading a cache written by an earlier version.

## Example consumer

`examples/waybar/` contains a waybar custom-module script plus a config
snippet. It emits exactly one compact JSON line (waybar parses each output
line on its own), reads the state file, picks the worst metric, computes the
writer age at read time from `generated_at`, flags stale provider data using
`freshness.ttl_seconds`, and maps the result onto waybar's `{text}`,
`{tooltip}`, and class output. Any panel language (Python, JavaScript, shell)
can do the same from the fields above.

## `--json` vs the state file

`--json` prints exactly the same payload to stdout, without the file write.
Use `--json` for one-shot integrations (scripts, the GNOME extension, which
spawns the CLI per refresh), and `--write-state --interval` when a panel
refreshes every few seconds and you do not want to spawn the Python backend
each time.
