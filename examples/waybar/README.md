# waybar module for agent-quota

A waybar custom module that renders the agent-quota state file (issue #55).
It reads a JSON file that `agent-quota --write-state` keeps current, so the
panel never spawns the Python backend; see `docs/state-file.md` for the file
format.

`agent-quota-waybar.sh` requires `jq`. It prints exactly one compact JSON
line, because waybar parses each output line independently:

- `text`: the worst single metric, for example `Claude 7d 8%`.
- `tooltip`: every metric of every provider, one per line, plus a note when
  any provider's cached data is older than that provider's own TTL. Failed
  providers are always listed with their state and error.
- `class`: `ok`, `warning`, or `critical`. A failed provider makes it
  `critical` (an all-failed state reads `agent-quota error` instead of a
  healthy-looking empty module). `warning` is used when provider data is
  stale, and when the writer has not run for `AGENT_QUOTA_MAX_AGE` seconds
  (the text then reads `agent-quota stale`).

The writer age is measured at read time from `generated_at`, so a stopped
writer is detected even when its last snapshot was fresh. Provider freshness
is evaluated separately, with the TTL the fetch actually applied (60 seconds
for most providers, 120 for Gemini, OpenCode Go and OpenCode Zen, 15 for a Go
entry with errors).

Metrics without a remaining percentage (for example a currency balance) are
skipped in the text and tooltip.

## Setup

1. Copy the script somewhere on your `PATH` (or reference it by absolute
   path) and make it executable:

   ```bash
   install -m 755 agent-quota-waybar.sh ~/.local/bin/agent-quota-waybar
   ```

2. Keep the state file fresh. A systemd user unit is one way:

   ```ini
   # ~/.config/systemd/user/agent-quota.service
   [Unit]
   Description=agent-quota state file writer

   [Service]
   ExecStart=%h/.local/bin/agent-quota --write-state %h/.cache/agent-quota/state.json --interval 60
   Restart=on-failure

   [Install]
   WantedBy=default.target
   ```

   ```bash
   systemctl --user enable --now agent-quota.service
   ```

   Only one writer may run per state file: the writer holds
   `<state>.lock`, and a second instance exits with a message instead of
   racing. systemd's `Restart=on-failure` will retry a failed writer, but a
   duplicate unit entry cannot start.

3. Add the module to your waybar config:

   ```jsonc
   {
     "custom/agent-quota": {
       "exec": "~/.local/bin/agent-quota-waybar",
       "return-type": "json",
       "interval": 30,
       "format": "{text}",
       "tooltip": true,
       // style the classes the script emits:
       // custom/agent-quota.warning etc.
       "on-click": "agent-quota"
     }
   }
   ```

   and add `custom/agent-quota` to a bar's `modules-right`.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_QUOTA_STATE` | `$XDG_CACHE_HOME/agent-quota/state.json`, then `~/.cache/agent-quota/state.json` | State file to read. |
| `AGENT_QUOTA_MAX_AGE` | `600` | Seconds since `generated_at` after which the writer counts as stopped. |

If the state file is missing or unreadable, the module shows `agent-quota`
with the path and the start command in the tooltip, styled `critical`.
