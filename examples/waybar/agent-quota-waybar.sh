#!/bin/sh
# waybar custom module fed by the agent-quota state file (issue #55).
#
# Reads the JSON that `agent-quota --write-state PATH --interval SECS` keeps
# fresh, and prints one waybar module payload:
#   text    worst single metric, e.g. "Claude 5h 28%"
#   tooltip every metric of every provider, one per line
#   class   ok | warning | critical | stale
#
# Configuration (all optional):
#   AGENT_QUOTA_STATE    state file path
#                        (default: $XDG_CACHE_HOME/agent-quota/state.json,
#                        then ~/.cache/agent-quota/state.json)
#   AGENT_QUOTA_MAX_AGE  seconds after which the newest provider cache file
#                        counts as stale (default: 600). The writer stops
#                        refreshing when agent-quota dies; "stale" tells the
#                        panel apart from a genuinely low quota.
#
# Requires jq. See examples/waybar/README.md for the waybar config snippet
# and docs/state-file.md for the state file contract.

STATE="${AGENT_QUOTA_STATE:-}"
MAX_AGE="${AGENT_QUOTA_MAX_AGE:-600}"

case "$MAX_AGE" in
    "" | *[!0-9]*) MAX_AGE=600 ;;  # a bad value must not break the module
esac

if [ -z "$STATE" ]; then
    if [ -n "$XDG_CACHE_HOME" ]; then
        STATE="$XDG_CACHE_HOME/agent-quota/state.json"
    else
        STATE="$HOME/.cache/agent-quota/state.json"
    fi
fi

if [ ! -r "$STATE" ]; then
    printf '{"text":"agent-quota","tooltip":"state file not found: %s\\nStart it with:\\n  agent-quota --write-state %s --interval 60","class":"critical"}\n' \
        "$STATE" "$STATE"
    exit 0
fi

jq -r --argjson max_age "$MAX_AGE" --arg state "$STATE" '
  ([.statuses[]?.freshness.age_seconds // empty] | max // 0) as $age
  | ([.statuses[]? as $card
      | ($card.metrics // [])[]
      | select(.remaining != null)
      | {provider: $card.name, label: .label, remaining: .remaining, state: .state}]
    | sort_by(.remaining)) as $metrics
  | ($metrics[0] // null) as $worst
  | if $age > $max_age then
      {
        text: "agent-quota stale",
        tooltip: ("No refresh for \($age | round)s. Is the writer still running?\n  agent-quota --write-state \($state) --interval 60"),
        class: "warning"
      }
    elif $worst == null then
      {
        text: "agent-quota",
        tooltip: ("No quota metrics in \($state)"),
        class: "ok"
      }
    else
      {
        text: "\($worst.provider) \($worst.label) \($worst.remaining | round)%",
        tooltip: ([$metrics[]
                   | "\(.provider) \(.label): \(.remaining | round)% (\(.state))"]
                  | join("\n")),
        class: $worst.state
      }
    end
' "$STATE"
