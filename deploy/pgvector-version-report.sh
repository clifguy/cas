#!/usr/bin/env bash
# Surface the in-VNet Postgres bootstrap job's pgvector version report in a
# deploy run:
#
#   pgvector-version-report.sh <log-analytics-workspace-id> <job-name> <execution-name>
#
# The bootstrap job prints one line starting "pgvector version report:" that
# compares the vector extension installed in the application database with the
# server's library and the declared release. The job runs inside the VNet, so its
# console output is read back from Log Analytics, polling a bounded number of
# times because ingestion lags the execution.
#
# Report-only: this script always exits 0. A version behind the declared release
# raises a warning annotation; a missing line, a failed query or an inconclusive
# report raises a notice, and a failed query's notice carries the CLI's error code.
# The log is public, so no notice names the workspace, the job or its execution.
# A line that carries the update hint also raises a notice naming the deploy input
# that performs the update. It never changes the database.
#
# PGVECTOR_REPORT_ATTEMPTS and PGVECTOR_REPORT_INTERVAL (seconds) bound the poll;
# the defaults fit inside the calling step's own timeout.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
ATTEMPTS="${PGVECTOR_REPORT_ATTEMPTS:-5}"
INTERVAL="${PGVECTOR_REPORT_INTERVAL:-30}"
PREFIX="pgvector version report:"

notice() {
  echo "::notice title=pgvector version report::$*"
}

WORKSPACE="${1:-}"
JOB="${2:-}"
EXECUTION="${3:-}"

# The job and execution names are interpolated into the query, so they must be
# plain Container Apps resource names.
safe_name() {
  case "$1" in
    ''|*[!a-z0-9-]*) return 1 ;;
    *) return 0 ;;
  esac
}

if [ -z "$WORKSPACE" ] || ! safe_name "$JOB" || ! safe_name "$EXECUTION"; then
  notice "skipped: a workspace id, job name and execution name are required"
  exit 0
fi

QUERY="ContainerAppConsoleLogs_CL | where TimeGenerated > ago(1d) | where ContainerJobName_s == '$JOB' | where ContainerGroupName_s startswith '$EXECUTION-' | where Log_s startswith '$PREFIX' | order by TimeGenerated desc | project Log_s | take 1"

ERRFILE="$(mktemp)"
trap 'rm -f "$ERRFILE"' EXIT

LINE=""
QUERY_ERROR=""
attempt=1
while [ "$attempt" -le "$ATTEMPTS" ]; do
  # A Log Analytics token is a new scope, minted with the sign-in's assertion.
  bash "$HERE/azure-federated-signin.sh" --if-stale || true
  if LINE="$(az monitor log-analytics query --workspace "$WORKSPACE" \
    --analytics-query "$QUERY" --query "[0].Log_s" -o tsv 2>"$ERRFILE")"; then
    QUERY_ERROR=""
  else
    LINE=""
    # The code alone: the message around it names the workspace.
    QUERY_ERROR="$(grep -oE '\([A-Za-z]+\)' "$ERRFILE" | head -n 1 | tr -d '()')"
    QUERY_ERROR="${QUERY_ERROR:-the CLI gave no error code}"
  fi
  if [ -n "$LINE" ]; then
    break
  fi
  if [ "$attempt" -lt "$ATTEMPTS" ]; then
    sleep "$INTERVAL"
  fi
  attempt=$((attempt + 1))
done

if [ -z "$LINE" ] && [ -n "$QUERY_ERROR" ]; then
  notice "query failed after $ATTEMPTS attempt(s): $QUERY_ERROR"
  exit 0
fi
if [ -z "$LINE" ]; then
  notice "no report line found after $ATTEMPTS attempt(s); ingestion may lag. docs/process/postgres-entra-bootstrap.md says how to read it later"
  exit 0
fi

echo "$LINE"
case "$LINE" in
  *status=installed-behind*|*status=library-behind*)
    echo "::warning title=pgvector extension behind::$LINE" ;;
  *status=current*) ;;
  *)
    notice "$LINE" ;;
esac
case "$LINE" in
  *"(update manually"*)
    notice "to update the extension, re-run this deploy with update_pgvector_extension=true (see docs/process/postgres-entra-bootstrap.md)" ;;
esac
exit 0
