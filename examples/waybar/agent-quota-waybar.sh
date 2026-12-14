#!/bin/sh
# waybar custom module fed by the agent-quota state file (issue #55).
#
# Reads the JSON that `agent-quota --write-state PATH --interval SECS` keeps
# fresh, and prints ONE waybar module payload on one line (waybar parses each
# output line independently):
#   text    worst single metric, e.g. "Claude 5h 28%"
#   tooltip every metric of every provider, one per line
#   class   ok | warning | critical
#
# Configuration (all optional):
#   AGENT_QUOTA_STATE    state file path
#                        (default: $XDG_CACHE_HOME/agent-quota/state.json,
#                        then ~/.cache/agent-quota/state.json)
#   AGENT_QUOTA_MAX_AGE  seconds after which the state counts as stale
#                        (default: 600). The writer age is measured at read
#                        time from `generated_at`, so a stopped writer is
#                        detected even when its last snapshot was fresh.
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

# Build the missing-file response with jq too, so a path with quotes or
# backslashes still produces valid JSON.
if [ ! -r "$STATE" ]; then
    jq -cn --arg state "$STATE" '{
        text: "agent-quota",
        tooltip: ("state file not found: " + $state
                  + "\nStart it with:\n  agent-quota --write-state "
                  + $state + " --interval 60"),
        class: "critical"
    }'
    exit 0
fi

jq -c --argjson max_age "$MAX_AGE" --arg state "$STATE" '
  def epoch:
    capture("^(?<d>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})")
    | .d + "Z" | fromdateiso8601;

  # Writer age is evaluated NOW, not when the file was written: freshness ages
  # in the payload were measured at write time and stop growing once the
  # writer dies.
  (try (.generated_at | epoch) catch null) as $generated
  | (if $generated == null then 0 else (now - $generated) end) as $writer_age

  # Failed provider cards are data too: list them even when they expose no
  # metric, so an all-auth-err state never looks healthy.
  | ([.statuses[]? | select(.state != "ok")
      | "\(.name // .key // "?"): \(.state // "error")"
        + (if (.error // "") != "" then ": " + .error else "" end)]
    ) as $failed

  | ([.statuses[]? as $card
      | ($card.metrics // [])[]
      | select(.remaining != null)
      | {
          provider: $card.name,
          label: .label,
          remaining: .remaining,
          state: .state,
          # Data age at read time: time since the snapshot plus the cache age
          # the writer measured.
          stale: (if $card.freshness == null then false
                  else ($writer_age + ($card.freshness.age_seconds // 0))
                       >= ($card.freshness.ttl_seconds // 0) end)
        }]
    | sort_by(.remaining)) as $metrics

  | ($metrics[0] // null) as $worst
  | ([$metrics[] | select(.stale) | .provider] | unique) as $stale
  | if $writer_age > $max_age then
      {
        text: "agent-quota stale",
        tooltip: ("The writer has not refreshed for \($writer_age | round)s."
                  + "\n  agent-quota --write-state \($state) --interval 60"
                  + (if ($failed | length) > 0
                     then "\n" + ($failed | join("\n")) else "" end)),
        class: "warning"
      }
    elif $worst == null then
      {
        text: (if ($failed | length) > 0
               then "agent-quota error" else "agent-quota" end),
        tooltip: (($failed + ["No quota metrics in \($state)"]) | join("\n")),
        class: (if ($failed | length) > 0 then "critical" else "ok" end)
      }
    else
      {
        text: "\($worst.provider) \($worst.label) \($worst.remaining | round)%",
        tooltip: ([$metrics[]
                   | "\(.provider) \(.label): \(.remaining | round)% (\(.state))"]
                  + (if ($stale | length) > 0
                     then ["", "stale provider data: \($stale | join(", "))"]
                     else [] end)
                  + (if ($failed | length) > 0
                     then [""] + $failed else [] end)
                  | join("\n")),
        class: (if ($failed | length) > 0 then "critical"
                elif ($stale | length) > 0 and $worst.state == "ok"
                then "warning" else $worst.state end)
      }
    end
' "$STATE"
