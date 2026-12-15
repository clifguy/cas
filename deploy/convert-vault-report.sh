#!/usr/bin/env bash
# Read the conversion execution's console output from Log Analytics.
# Usage: convert-vault-report.sh <workspace-id> <job-name> <execution-name>
# Ingestion can lag even after the first lines arrive. Query across a fixed
# window and print the last non-empty result. Report-only: always exits 0.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
WORKSPACE="${1:-}"
JOB="${2:-}"
EXECUTION="${3:-}"
ATTEMPTS=3
INTERVAL=15

notice() {
  printf '::notice title=Vault conversion report::%s\n' "$*"
}

safe_name() {
  case "$1" in
    ''|*[!a-z0-9-]*) return 1 ;;
    *) return 0 ;;
  esac
}

if [ -z "$WORKSPACE" ] || ! safe_name "$JOB" || ! safe_name "$EXECUTION"; then
  notice "A workspace id and safe job and execution names are required."
  exit 0
fi

QUERY="ContainerAppConsoleLogs_CL | where TimeGenerated > ago(1d) | where ContainerJobName_s == '$JOB' | where ContainerGroupName_s startswith '$EXECUTION-' | order by TimeGenerated asc | project Log_s"
ERRFILE="$(mktemp)" || exit 0
trap 'rm -f "$ERRFILE"' EXIT

REPORT=""
QUERY_ERROR=""
for ((attempt=1; attempt<=ATTEMPTS; attempt++)); do
  bash "$HERE/azure-federated-signin.sh" --if-stale || true
  if LINES="$(az monitor log-analytics query --workspace "$WORKSPACE" \
    --analytics-query "$QUERY" --query '[].Log_s' -o tsv 2>"$ERRFILE")"; then
    QUERY_ERROR=""
    if [ -n "$LINES" ]; then
      REPORT="$LINES"
    fi
  else
    QUERY_ERROR="$(head -n 1 "$ERRFILE")"
    QUERY_ERROR="${QUERY_ERROR:-no error text returned}"
  fi
  if [ "$attempt" -lt "$ATTEMPTS" ]; then
    sleep "$INTERVAL"
  fi
done

if [ -n "$REPORT" ]; then
  printf '%s\n' "$REPORT"
elif [ -n "$QUERY_ERROR" ]; then
  notice "Log Analytics query failed for $EXECUTION: $QUERY_ERROR"
else
  notice "No console output found for $EXECUTION. Try the query again after ingestion."
fi
exit 0
