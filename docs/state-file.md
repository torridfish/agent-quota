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
- The file is created with mode `0600` because the payload carries account
  identities (plan, user email, key fingerprints).
- A provider problem (expired cookie, network failure) is data, not a
  write failure: it shows up in the payload's `state` and `error` fields, and
  the exit code stays `0`.
- Exit codes: `0` when the file was written (or the loop ended normally),
  `2` when the file could not be written (missing directory, permission
  refused). The message goes to stderr, and the previous file, if any, stays
  intact.
- `--interval SECS` takes a minimum of 1. It requires `--write-state`, and
  `--write-state` cannot be combined with `--json`, `--watch`, or a
  subcommand. The loop follows retuned `[display]` thresholds between rounds,
  reports a failed write once on stderr, and retries on the next tick.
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
          "insufficient": false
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
- `workspace_id` and `identity`: the same account identities the GNOME popup
  uses for layout and hidden-card matching. For OpenCode Go,
  `workspace_id` is the API key fingerprint and `identity.key_fingerprint`
  repeats it, so a widget can match cards across restarts even after an
  account is renamed. `account_id` and `key_fingerprint` are lifted to the
  card for convenience; both are `""` when the provider has no such id.
- `state`: `ok`, `auth_err`, or `net_err` for the card as a whole;
  `error` carries a short reason. Provider errors never remove the card.
- `freshness`: the newest `~/.cache/agent-quota/<key>*.json` file's mtime, as
  `updated_at` (ISO 8601) and `age_seconds`; `ttl_seconds` is the shared
  cache TTL and `stale` is true once `age_seconds` reaches it. `null` when the
  provider wrote no cache file (a failed fetch, or a provider that never ran).
- `metrics[].remaining`: percent of quota still available, with pay-as-you-go
  spend already inverted, so a panel can compare and sort directly. `null`
  for a metric without a percentage (for example a currency balance);
  such a metric carries the amount in `value`.
- `metrics[].reset`: a short human countdown (`4h19′`) as the CLI renders it.
- No credentials: cookies, API keys, and tokens never appear in the payload.

## Example consumer

`examples/waybar/` contains a waybar custom-module script plus a config
snippet. It reads the state file, picks the worst metric, and maps
`schema_version` 1 cards onto waybar's `{text}`, `{tooltip}`, and class
output. Any panel language (Python, JavaScript, shell) can do the same from
the fields above.

## `--json` vs the state file

`--json` prints exactly the same payload to stdout, without the file write.
Use `--json` for one-shot integrations (scripts, the GNOME extension, which
spawns the CLI per refresh), and `--write-state --interval` when a panel
refreshes every few seconds and you do not want to spawn the Python backend
each time.
