# waybar module for agent-quota

A waybar custom module that renders the agent-quota state file (issue #55).
It reads a JSON file that `agent-quota --write-state` keeps current, so the
panel never spawns the Python backend; see `docs/state-file.md` for the file
format.

`agent-quota-waybar.sh` requires `jq`. It prints one waybar module payload:

- `text`: the worst single metric, for example `Claude 7d 8%`.
- `tooltip`: every metric of every provider, one per line.
- `class`: `ok`, `warning`, or `critical` from the worst metric, or `stale`
  (mapped to the `warning` style) when the newest provider cache file is
  older than `AGENT_QUOTA_MAX_AGE` seconds, which usually means the writer
  stopped running.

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
| `AGENT_QUOTA_MAX_AGE` | `600` | Seconds after which the newest provider cache file counts as stale. |

If the state file is missing or unreadable, the module shows `agent-quota`
with the path and the start command in the tooltip, styled `critical`.
