#!/usr/bin/env bash
#
# Post-deploy preflight probe for a CAS cloud tenant.
#
# Verifies every deployment layer of an already-deployed tenant INDEPENDENTLY
# and prints a single pass/fail matrix naming every failing layer. It reports;
# it never fixes (a verification artifact, not a deploy step). It is distinct
# from deploy/smoke.sh / bff-smoke.sh, which build+boot a container image
# locally -- this probe targets a live, remote environment over its public
# HTTPS endpoints plus an operator-supplied bearer token.
#
# Every check carries an ANTI-COINCIDENTAL CONTROL: a negative/expected-failure
# result (e.g. a 401) is credited only when a paired positive control (the OAuth
# discovery doc returning 200) proves the edge is genuinely live. A blanket edge
# failure (everything 404s) once made every probe "look as predicted"; the
# controls exist to catch exactly that.
#
# The interactive browser leg -- a human's OIDC sign-in and the delegated SAGE
# token the BFF acquires after it -- is inherently interactive and is NOT exercised
# here. This gate covers everything up to that login: the front-channel config
# (the BFF advertises a well-formed Entra authorization_url), BFF liveness, and
# the custom-domain TLS chain. The post-login user round-trip is confirmed once,
# by a manual browser sign-in, after a tenant's first bring-up.
#
# Usage:
#   deploy/cloud-preflight.sh            run the probe (reads the env below)
#   deploy/cloud-preflight.sh --dry-run  enumerate the check registry, no network
#
# Required environment:
#   AUTH_TOKEN                 Entra bearer token for the SAGE audience (obtained
#                              out of band, e.g. `az account get-access-token
#                              --scope <audience>/.default` -- the v2 endpoint, so
#                              the issuer matches APIM and the SAGE backend; this
#                              script never mints it)
#   SAGE_FQDN or BASE_DOMAIN   public SAGE host; SAGE_FQDN defaults to
#                              sage.<BASE_DOMAIN>, CAS_FQDN to cas.<BASE_DOMAIN>
#
# Optional environment (tenant parameters and operator/test seams):
#   CAS_FQDN                   public BFF host (default cas.<BASE_DOMAIN>)
#   SAGE_BASE_URL/CAS_BASE_URL override scheme+host (default https://<fqdn>)
#   PREFLIGHT_EXPECTED_VAULTS  comma-list of vault ids the server must have registered
#   PREFLIGHT_EXPECTED_ASUID   expected asuid TXT verification token
#   PREFLIGHT_VAULT_SOURCE     asserted vault_source_backend (default document_store),
#                              compared with the one the stack config serves
#   PREFLIGHT_CHECKS           comma-list allowlist of check ids to run
#   PREFLIGHT_SKIP             comma-list denylist of check ids to skip
#                              (a control character in any of these, in the
#                              hosts and URLs, the CNAME suffixes,
#                              PREFLIGHT_RESOURCE_GROUP,
#                              PREFLIGHT_EXPECTED_PG_MAJOR or
#                              PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS is refused before any
#                              check runs, as is a PREFLIGHT_CHECKS or
#                              PREFLIGHT_SKIP entry naming no registered check,
#                              and a selection that leaves no check to run)
#   PREFLIGHT_RESOLVE_CMD      DNS resolver invoked as `<cmd> <name> <type>`
#                              (default: dig +short)
#   PREFLIGHT_TLS_PROBE_CMD    TLS cert probe invoked as `<cmd> <host>`, prints
#                              the certificate SAN (default: openssl s_client)
#   PREFLIGHT_TLS_CHAIN_PROBE_CMD  TLS-chain probe invoked as `<cmd> <host>`,
#                              prints "<cert_count> <verify_code>" for the served
#                              chain (default: openssl s_client -showcerts)
#   PREFLIGHT_TLS_EXPIRY_PROBE_CMD  TLS expiry probe invoked as `<cmd> <host>`,
#                              prints the served leaf certificate's openssl
#                              "notAfter=..." line (default: openssl s_client)
#   PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS  days before expiry at which the served
#                              wildcard certificate fails the preflight
#                              (default: 30; empty means the default; anything
#                              but a non-negative integer is refused before any
#                              check runs)
#   PREFLIGHT_CURL_CMD         HTTP client (default: curl); seamed by the gate to
#                              drive probes offline
#   PREFLIGHT_MCP_PROBE_CMD    MCP round-trip probe invoked as
#                              `<cmd> --base-url <u> --mount <m> --mode <mode>`;
#                              reads the bearer from AUTH_TOKEN in the env, prints
#                              a one-line verdict, exits 0 on success (default:
#                              python3 <script-dir>/mcp_preflight_probe.py)
#   PREFLIGHT_RESOURCE_TOKEN_PROBE_CMD  resource-registration probe invoked as
#                              `<cmd> <resource-uri>`; exits 0 iff a token scoped
#                              <resource-uri>/.default mints, diagnostics on
#                              stderr, stdout discarded (no default: unset SKIPs
#                              the registration check; CI arms it with
#                              <script-dir>/resource-token-probe.sh, which needs
#                              an authenticated az session)
#   PREFLIGHT_POSTGRES_VERSION_PROBE_CMD  live Postgres major probe invoked as
#                              `<cmd> <resource-group>`; prints the major on
#                              stdout, exits 0 (no default: unset SKIPs the
#                              version check; CI arms it with
#                              <script-dir>/postgres-version-probe.sh, which
#                              needs an authenticated az session)
#   PREFLIGHT_FOUNDRY_PROBE_CMD  Foundry deployment probe invoked as
#                              `<cmd> <resource-group> <foundry-resource>
#                              <deployment> <identity>`; prints
#                              `<state>|<model>|<local-auth>|<grants>`, exits 0
#                              (no default: unset SKIPs the check; CI arms it with
#                              <script-dir>/foundry-probe.sh, which needs an
#                              authenticated az session)
#   PREFLIGHT_SAGE_IDENTITY    name of SAGE's managed identity, whose grant the
#                              Foundry probe looks for (no default: unset SKIPs)
#   PREFLIGHT_EXPECTED_PG_MAJOR  the declared Postgres major the live server is
#                              held to, and PREFLIGHT_RESOURCE_GROUP the group to
#                              probe. Passed in rather than read from
#                              versions.json here.
#   PREFLIGHT_SLEEP_CMD        retry delay command (default: sleep)
#   PREFLIGHT_CLOCK_CMD        offline readiness clock in monotonic milliseconds
#   PREFLIGHT_WARMUP_MAX_ATTEMPTS   shared budget of connection-level (000) probe
#                              retries before the gate fails (default: 36)
#   PREFLIGHT_WARMUP_INTERVAL_SECONDS  seconds between warm-up retries
#                              (default: 5; with the default budget, ~180s total)
#   EXPECTED_SAGE_CNAME_SUFFIX expected sage CNAME target suffix (azure-api.net)
#   EXPECTED_CAS_CNAME_SUFFIX  expected cas CNAME target suffix
#                              (azurecontainerapps.io)
#
# Exit status: 0 iff no check FAILed (SKIP does not fail the run); non-zero
# otherwise. Targets bash 3.2 (the stock macOS interpreter) -- no associative
# arrays.
#
# Governed by CAS-ADR-042 (deployment profiles).
set -euo pipefail

# Directory of this script, so it can locate sibling helpers (the MCP probe)
# regardless of the caller's working directory.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# --------------------------------------------------------------------------- #
# Check registry (parallel indexed arrays -- bash 3.2 has no associative ones) #
# --------------------------------------------------------------------------- #
IDS=()
FNS=()
PREDS=()
CTRLS=()

register() { # id fn prediction control
  IDS+=("$1")
  FNS+=("$2")
  PREDS+=("$3")
  CTRLS+=("$4")
}

# Per-check verdicts are stored in dynamically-named `result_<id>` vars so a
# downstream qualifier can read an upstream verdict (bash 3.2, no maps).
set_result() { eval "result_$1=\"\$2\""; }
get_result() { eval "printf '%s' \"\${result_$1:-}\""; }

# --------------------------------------------------------------------------- #
# HTTP + resolver helpers (set globals; never echo to stdout)                 #
# --------------------------------------------------------------------------- #
HTTP_CODE=""
HTTP_BODY=""
HTTP_HEADERS=""
HTTP_DIAG=""
VAULT_FIRST_ID=""
STACK_CONFIG_FETCHED=""
STACK_CONFIG_BODY=""
STACK_CONFIG_DIAG=""
DETAIL_MSG=""
MCP_PROBE_RC=""
MCP_PROBE_OUT=""

# A freshly-activated container revision can be briefly unroutable, surfacing as
# a connection-level curl failure (HTTP_CODE 000) even though the app is healthy
# -- the ingress has not yet placed the new revision in service. The probe
# tolerates that with a bounded warm-up retry keyed STRICTLY on 000: any real
# HTTP status (incl. 4xx/5xx) returns on the first attempt, so a genuine fault
# fails fast. The budget is shared across all probes and armed once, so a true
# outage exhausts it on the first check and every later 000 fails fast rather
# than multiplying the wait by the check count.
#
# A 000 is a connection-level failure that does not by itself distinguish "not
# yet routable" from "TLS handshake refused" from "DNS". So a terminal 000 is
# decoded from curl's exit code (HTTP_DIAG) and surfaced on the FAIL line, and a
# warm-up engagement leaves a one-line breadcrumb on stderr -- turning an opaque
# 000 into a diagnosis instead of a guess. See CAS-ADR-042.
WARMUP_BUDGET_REMAINING=""

# Decode a curl exit status into a human-readable connection-level failure
# reason. Each phrase embeds the literal `curl <code>` so the matrix line is an
# unambiguous, greppable signal: curl 7/28 ~ not-yet-routable/timeout (a wider
# warm-up budget can help), curl 35/51/60 ~ TLS/cert (a binding defect a budget
# cannot fix), curl 6 ~ DNS.
curl_exit_reason() { # curl-exit-code
  case "$1" in
    6) printf 'DNS resolution failed (curl 6)' ;;
    7) printf 'connection refused / not yet routable (curl 7)' ;;
    28) printf 'connection timed out (curl 28)' ;;
    35) printf 'TLS/SSL handshake failed (curl 35)' ;;
    51) printf 'TLS certificate verification failed (curl 51)' ;;
    56) printf 'network data receive failure (curl 56)' ;;
    60) printf 'TLS certificate not trusted (curl 60)' ;;
    *) printf 'connection-level failure (curl %s)' "$1" ;;
  esac
}

# One probe attempt: sets HTTP_CODE (status, or 000 on a connection failure),
# HTTP_BODY, HTTP_HEADERS (the raw response-header block, so a check can assert on
# a header such as Access-Control-Allow-Origin), and HTTP_DIAG (the decoded
# curl-exit reason on a 000, empty on a real status -- so a downstream FAIL line
# can name *why* a 000 occurred). curl's exit code is captured, not discarded. The
# HTTP client is seamable (PREFLIGHT_CURL_CMD) so the gate can drive it offline;
# left at its default it is plain curl.
_curl_once() { # curl-arg...
  local code rc
  if code="$($PREFLIGHT_CURL_CMD -sS -o "$WORKDIR/body" -D "$WORKDIR/headers" -w '%{http_code}' "$@" 2>/dev/null)"; then
    rc=0
  else
    rc=$?
  fi
  # Preserve both signals for readiness. Curl may receive an HTTP status
  # before the body transfer fails. Other checks keep their original policy.
  CURL_STATUS="$code"
  CURL_EXIT="$rc"
  if [ "$rc" -ne 0 ]; then
    HTTP_CODE=000
    HTTP_DIAG="$(curl_exit_reason "$rc")"
  else
    HTTP_CODE="$code"
    HTTP_DIAG=""
  fi
  HTTP_BODY="$(cat "$WORKDIR/body" 2>/dev/null || true)"
  HTTP_HEADERS="$(cat "$WORKDIR/headers" 2>/dev/null || true)"
}

# Only the inventory gate opts in. Its dynamically scoped clock is shared
# across polls; the run-wide 000 retry counter still belongs to the transport.
_warmup_request() {
  if [ "$bounded" = yes ]; then
    vault_remaining || return 1
    _curl_once --max-time "$(vault_seconds "$vault_left")" "$@"
    if [ "$CURL_EXIT" -ne 0 ] && [[ "$CURL_STATUS" =~ ^[1-5][0-9][0-9]$ ]]; then
      HTTP_CODE="$CURL_STATUS"
      HTTP_DIAG="incomplete transfer (curl $CURL_EXIT)"
    fi
  else
    _curl_once "$@"
  fi
}

# Probe with the warm-up retry. Returns as soon as any real status arrives;
# retries only a connection-level 000, drawing on the shared budget.
_probe_with_warmup() { # curl-arg...
  local bounded=no
  if [ "$1" = --vault-readiness ]; then
    bounded=yes
    shift
  fi
  _warmup_request "$@" || return 1
  [ "$HTTP_CODE" != 000 ] && return 0
  if [ -z "$WARMUP_BUDGET_REMAINING" ]; then
    WARMUP_BUDGET_REMAINING="$PREFLIGHT_WARMUP_MAX_ATTEMPTS"
    # First 000 of the run: leave one breadcrumb naming the decoded reason and
    # the budget, so a human watching the live CI log understands the pause.
    if [ "$WARMUP_BUDGET_REMAINING" -gt 0 ]; then
      printf 'preflight: warm-up engaged (%s); retrying up to %s more time(s)...\n' \
        "$HTTP_DIAG" "$WARMUP_BUDGET_REMAINING" >&2
    fi
  fi
  while [ "$WARMUP_BUDGET_REMAINING" -gt 0 ]; do
    WARMUP_BUDGET_REMAINING=$((WARMUP_BUDGET_REMAINING - 1))
    if [ "$bounded" = yes ]; then
      vault_delay "$PREFLIGHT_WARMUP_INTERVAL_SECONDS" || return 1
    else
      $PREFLIGHT_SLEEP_CMD "$PREFLIGHT_WARMUP_INTERVAL_SECONDS"
    fi
    _warmup_request "$@" || return 1
    [ "$HTTP_CODE" != 000 ] && return 0
  done
  return 0
}

http_get() { # url [bearer-token]
  local url="$1" auth="${2:-}"
  if [ -n "$auth" ]; then
    _probe_with_warmup -H "Authorization: Bearer $auth" "$url"
  else
    _probe_with_warmup "$url"
  fi
}

http_get_browser() { # url   (tokenless; a human-browser Accept header)
  _probe_with_warmup -H "Accept: text/html" "$1"
}

# A cross-origin GET: the tokenless request a browser-context reader issues,
# carrying the Origin header that makes the response's Access-Control-Allow-*
# headers meaningful (a CORS header returned to an origin-less request says
# nothing). Sets HTTP_HEADERS so a check can assert the header landed on the
# actual response rather than on a preflight OPTIONS -- a distinction that
# matters because the two are answered by different edge operations.
http_get_origin() { # url
  _probe_with_warmup -H "Origin: https://cors-probe.invalid" "$1"
}

http_post() { # url json-body [bearer-token]
  local url="$1" data="$2" auth="${3:-}"
  if [ -n "$auth" ]; then
    _probe_with_warmup -H "Content-Type: application/json" \
      -H "Authorization: Bearer $auth" --data "$data" "$url"
  else
    _probe_with_warmup -H "Content-Type: application/json" --data "$data" "$url"
  fi
}

# A CORS preflight: an OPTIONS carrying the origin + request-method/-headers a
# browser sends ahead of the real cross-origin call. Sets HTTP_CODE and
# HTTP_HEADERS so a check can assert the preflight was answered with the
# Access-Control-Allow-* headers (the preflight-CORS fix). The Origin is a placeholder --
# the assertion is on the response headers, not the echoed origin.
http_options() { # url
  _probe_with_warmup -X OPTIONS \
    -H "Origin: https://cors-probe.invalid" \
    -H "Access-Control-Request-Method: POST" \
    -H "Access-Control-Request-Headers: authorization,content-type" \
    "$1"
}

# A transfer-endpoint probe: a deliberately-invalid one-time transfer token on
# the token-gated byte legs. The expected answer is the app's structured 410 --
# reaching it proves the dedicated APIM operation exists AND its policy skipped
# validate-jwt (a 401 means the edge intercepted the tokenless request instead).
http_put_transfer_probe() { # url token
  _probe_with_warmup -X PUT -H "X-Upload-Token: $2" --data "preflight-probe" "$1"
}

http_get_transfer_probe() { # url token
  _probe_with_warmup -H "X-Download-Token: $2" "$1"
}

_is_2xx() { # status-code
  [ "$1" -ge 200 ] && [ "$1" -lt 300 ]
}

resolve_record() { # type name -> records, one per line
  local type="$1" name="$2"
  $PREFLIGHT_RESOLVE_CMD "$name" "$type" 2>/dev/null || true
}

# Default TLS probe: print the leaf certificate's subjectAltName. Overridable
# via PREFLIGHT_TLS_PROBE_CMD (the gate stubs it to exercise the control logic).
default_tls_probe() { # host
  local host="$1"
  openssl s_client -connect "${host}:443" -servername "$host" </dev/null 2>/dev/null \
    | openssl x509 -noout -ext subjectAltName 2>/dev/null
}

# Default TLS-chain probe: print "<cert_count> <verify_code>" for the chain the
# host serves -- how many certificates are in the served chain, and openssl's
# verify return code. A complete, trusted chain is >=2 certs (leaf + issuing
# intermediate) with verify 0. Azure Container Apps serves a bound env
# certificate's PFX bytes verbatim, so a leaf-only PFX serves a 1-cert chain that
# strict clients reject (curl 60) even when the leaf SAN is valid -- a hole the
# SAN-only kv_wildcard_tls check cannot see. Overridable via
# PREFLIGHT_TLS_CHAIN_PROBE_CMD (the gate stubs it offline).
default_tls_chain_probe() { # host
  local host="$1" out count verify
  out="$(echo | openssl s_client -connect "${host}:443" -servername "$host" -showcerts 2>/dev/null)"
  count="$(printf '%s' "$out" | grep -c 'BEGIN CERTIFICATE' || true)"
  verify="$(printf '%s' "$out" | sed -n 's/.*Verify return code: \([0-9][0-9]*\).*/\1/p' | head -1)"
  [ -z "$verify" ] && verify=99
  printf '%s %s' "$count" "$verify"
}

# Default TLS-expiry probe: print the served leaf certificate's "notAfter=..."
# line, in openssl's fixed "Mon DD HH:MM:SS YYYY GMT" form. Overridable via
# PREFLIGHT_TLS_EXPIRY_PROBE_CMD (the gate stubs it offline).
default_tls_expiry_probe() { # host
  local host="$1"
  echo | openssl s_client -connect "${host}:443" -servername "$host" 2>/dev/null \
    | openssl x509 -noout -enddate 2>/dev/null
}

# Parse an openssl "notAfter=Mon DD HH:MM:SS YYYY GMT" line into two globals:
# NOT_AFTER_EPOCH (seconds since the epoch, UTC) and NOT_AFTER_DATE
# (YYYY-MM-DD). Pure shell arithmetic, so GNU and BSD date never disagree about
# the parse. Returns 1, leaving both empty, on anything else.
parse_not_after() { # line
  local rest mon day hms year zone month h m s y era yoe doy doe days
  NOT_AFTER_EPOCH=""
  NOT_AFTER_DATE=""
  rest="${1#notAfter=}"
  # Only the fields below may reach the unquoted split, never a glob pattern.
  case "$rest" in *[!A-Za-z0-9:\ ]*) return 1 ;; esac
  # shellcheck disable=SC2086 # word splitting absorbs openssl's padded day
  set -- $rest
  [ "$#" -eq 5 ] || return 1
  mon="$1" day="$2" hms="$3" year="$4" zone="$5"
  [ "$zone" = GMT ] || return 1
  case "$mon" in
    Jan) month=1 ;; Feb) month=2 ;; Mar) month=3 ;; Apr) month=4 ;;
    May) month=5 ;; Jun) month=6 ;; Jul) month=7 ;; Aug) month=8 ;;
    Sep) month=9 ;; Oct) month=10 ;; Nov) month=11 ;; Dec) month=12 ;;
    *) return 1 ;;
  esac
  case "$day" in '' | *[!0-9]*) return 1 ;; esac
  case "$year" in [0-9][0-9][0-9][0-9]) : ;; *) return 1 ;; esac
  case "$hms" in [0-9][0-9]:[0-9][0-9]:[0-9][0-9]) : ;; *) return 1 ;; esac
  day=$((10#$day))
  [ "$day" -ge 1 ] && [ "$day" -le 31 ] || return 1
  h=$((10#${hms%%:*}))
  m=${hms#*:}
  m=$((10#${m%%:*}))
  s=$((10#${hms##*:}))
  y=$((10#$year))
  # Days from 1970-01-01 to the civil date (proleptic Gregorian).
  [ "$month" -le 2 ] && y=$((y - 1))
  era=$((y / 400))
  yoe=$((y - era * 400))
  if [ "$month" -gt 2 ]; then
    doy=$(((153 * (month - 3) + 2) / 5 + day - 1))
  else
    doy=$(((153 * (month + 9) + 2) / 5 + day - 1))
  fi
  doe=$((yoe * 365 + yoe / 4 - yoe / 100 + doy))
  days=$((era * 146097 + doe - 719468))
  NOT_AFTER_EPOCH=$((days * 86400 + h * 3600 + m * 60 + s))
  NOT_AFTER_DATE="$(printf '%04d-%02d-%02d' "$((10#$year))" "$month" "$day")"
  return 0
}

# Run the MCP round-trip probe against a mount and capture its outcome into
# globals: MCP_PROBE_RC (exit code) and MCP_PROBE_OUT (its one-line verdict). The
# bearer token is read by the probe from AUTH_TOKEN in the environment, never
# argv, so it never lands in the process table. Seamable via
# PREFLIGHT_MCP_PROBE_CMD so the gate can stub it offline; left at its default it
# is the sibling Python helper (stdlib-only, so it runs on a bare CI runner that
# has no project virtualenv). Invoked only from within run_check, where errexit
# is already disabled, so a non-zero probe is captured rather than aborting.
mcp_probe() { # mount mode
  MCP_PROBE_OUT="$($PREFLIGHT_MCP_PROBE_CMD --base-url "$SAGE_BASE_URL" --mount "$1" --mode "$2" 2>/dev/null)"
  MCP_PROBE_RC=$?
}

# --------------------------------------------------------------------------- #
# Checks -- each sets DETAIL_MSG (single line) and returns 0=PASS 1=FAIL 2=SKIP #
# --------------------------------------------------------------------------- #
edge_is_live() { # control: the OAuth discovery doc must answer 200 unauth
  http_get "$SAGE_BASE_URL/.well-known/oauth-protected-resource"
  [ "$HTTP_CODE" = 200 ]
}

check_edge_discovery() {
  http_get "$SAGE_BASE_URL/.well-known/oauth-protected-resource"
  if [ "$HTTP_CODE" = 200 ]; then
    DETAIL_MSG="discovery doc 200 unauth (edge policy live)"
    return 0
  fi
  DETAIL_MSG="expected 200 from the discovery doc, got $HTTP_CODE"
  return 1
}

check_edge_mcp_unauth() {
  http_get "$SAGE_BASE_URL/mcp"
  local mcp="$HTTP_CODE"
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); /mcp $mcp is the blanket-failure trap, not auth-gating"
    return 1
  fi
  if [ "$mcp" = 401 ]; then
    DETAIL_MSG="/mcp 401 unauth (auth-gated) with the discovery-200 control held"
    return 0
  fi
  DETAIL_MSG="expected 401 from /mcp unauth, got $mcp (auth not enforced?)"
  return 1
}

check_edge_browser_redirect() {
  # A tokenless human browser (Accept: text/html) must be 302'd to the CAS app,
  # while a tokenless machine client (default Accept) still 401s. Probing both
  # makes the check discriminate Accept-routing from a blanket redirect; the
  # discovery-200 control guards against crediting either look on a dead edge.
  if ! edge_is_live; then
    http_get_browser "$SAGE_BASE_URL/mcp"
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); browser $HTTP_CODE is the blanket trap, not a redirect"
    return 1
  fi
  http_get_browser "$SAGE_BASE_URL/mcp"
  local browser="$HTTP_CODE"
  http_get "$SAGE_BASE_URL/mcp"
  local machine="$HTTP_CODE"
  if [ "$browser" = 302 ] && [ "$machine" = 401 ]; then
    DETAIL_MSG="browser (Accept: text/html) 302 to app; machine 401 held (Accept-routing, not blanket)"
    return 0
  fi
  if [ "$browser" != 302 ]; then
    DETAIL_MSG="expected 302 for Accept: text/html, got $browser (redirect not firing) with machine $machine"
    return 1
  fi
  DETAIL_MSG="browser 302 but machine got $machine not 401 (blanket redirect, not Accept-routing)"
  return 1
}

check_edge_cors_preflight() {
  # A browser-context MCP client sends a CORS preflight OPTIONS before the real
  # request; APIM must answer it anonymously (2xx + Access-Control-Allow-*) ahead
  # of validate-jwt, or the browser blocks the call. Probe the anonymous
  # /register and the authed /mcp -- both preflights route through the catch-all,
  # so both must carry CORS headers. The discovery-200 control guards against
  # crediting a preflight status on a dead edge.
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); a preflight status is the blanket trap, not CORS handling"
    return 1
  fi
  http_options "$SAGE_BASE_URL/register"
  local reg_code="$HTTP_CODE" reg_hdrs="$HTTP_HEADERS"
  http_options "$SAGE_BASE_URL/mcp"
  local mcp_code="$HTTP_CODE" mcp_hdrs="$HTTP_HEADERS"
  local reg_cors=no mcp_cors=no
  grep -qi 'access-control-allow-origin' <<<"$reg_hdrs" && reg_cors=yes
  grep -qi 'access-control-allow-origin' <<<"$mcp_hdrs" && mcp_cors=yes
  if _is_2xx "$reg_code" && _is_2xx "$mcp_code" && [ "$reg_cors" = yes ] && [ "$mcp_cors" = yes ]; then
    DETAIL_MSG="OPTIONS /register $reg_code and /mcp $mcp_code carry Access-Control-Allow-* (preflight answered before the JWT gate)"
    return 0
  fi
  DETAIL_MSG="preflight not answered: /register $reg_code (cors=$reg_cors), /mcp $mcp_code (cors=$mcp_cors) -- validate-jwt still gating the preflight OPTIONS"
  return 1
}

check_edge_dcr_registration() {
  # A standards MCP client (Claude Desktop, the claude.ai connector) POSTs a DCR
  # request to /register and parses the response against its full
  # client-information schema before it ever reaches /authorize. Two fields in
  # that response gate the sign-in, and both slipped past the earlier gates:
  #   * redirect_uris -- a required, non-empty array in the client's parse; a
  #     response that omits it makes the client report "couldn't register" on a
  #     correct 201 with a valid client_id (the exact failure this check exists
  #     to catch).
  #   * scope -- must be resource-qualified (a "<resource>/Sage.Access" form);
  #     the bare "Sage.Access" leaves Entra unable to bind the scope to SAGE and
  #     it rejects /authorize (AADSTS650053). WHICH resource prefix is advertised
  #     is gated separately by edge_resource_identity.
  # The discovery-200 control guards against crediting a response shape on a dead
  # edge. This is a read-only probe: the facade registers nothing, so the POST has
  # no side effect.
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); a /register body shape is the blanket trap, not real DCR handling"
    return 1
  fi
  http_post "$SAGE_BASE_URL/register" \
    '{"redirect_uris":["https://claude.ai/api/mcp/auth_callback"],"token_endpoint_auth_method":"none","grant_types":["authorization_code"],"response_types":["code"]}'
  local code="$HTTP_CODE" body="$HTTP_BODY"
  local ruris=no scope_ok=no
  grep -qE '"redirect_uris"[[:space:]]*:[[:space:]]*\[[[:space:]]*"' <<<"$body" && ruris=yes
  grep -qE '"scope"[[:space:]]*:[[:space:]]*"[^"]*/Sage\.Access[[:space:]"]' <<<"$body" && scope_ok=yes
  if _is_2xx "$code" && [ "$ruris" = yes ] && [ "$scope_ok" = yes ]; then
    DETAIL_MSG="/register $code returns non-empty redirect_uris and a resource-qualified scope (a standards MCP client can complete DCR)"
    return 0
  fi
  DETAIL_MSG="/register $code with redirect_uris=$ruris scope_qualified=$scope_ok -- a standards MCP client would fail its registration parse or bind the scope to the wrong resource"
  return 1
}

check_edge_resource_identity() {
  # The advertised OAuth identity must be the public SAGE host itself. Two
  # independent mechanisms break on a mismatch: (1) an MCP client rejects a
  # protected-resource-metadata `resource` that does not match the server origin
  # it connected to (RFC 9728 confused-deputy protection -- the reference client
  # throws "Protected resource ... does not match expected"); (2) the client
  # composes its RFC 8707 `resource` authorize parameter from these documents,
  # and Entra rejects the request pre-authentication when that parameter is not
  # consistent with the requested scope's resource (AADSTS9010010,
  # invalid_target). Advertising the internal *.azure-api.net gateway host, or
  # an api://-form scope prefix, therefore fails a standards client before the
  # login page ever renders -- and both reached prod because no gate compared
  # the advertised identity against the public host. The discovery-200 control
  # guards the blanket-edge trap.
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); an advertised-identity match is the blanket trap, not identity coherence"
    return 1
  fi
  # Regex-escape the dots in the base URL so the ERE matches the host literally.
  local esc_base
  esc_base="$(printf '%s' "$SAGE_BASE_URL" | sed 's/[.]/\\./g')"
  http_get "$SAGE_BASE_URL/.well-known/oauth-protected-resource"
  local prm_body="$HTTP_BODY"
  local res_ok=no prm_scope_ok=no reg_scope_ok=no
  grep -qE "\"resource\"[[:space:]]*:[[:space:]]*\"${esc_base}\"" <<<"$prm_body" && res_ok=yes
  grep -qE "\"${esc_base}/Sage\.Access\"" <<<"$prm_body" && prm_scope_ok=yes
  http_post "$SAGE_BASE_URL/register" \
    '{"redirect_uris":["https://claude.ai/api/mcp/auth_callback"],"token_endpoint_auth_method":"none","grant_types":["authorization_code"],"response_types":["code"]}'
  grep -qE "\"scope\"[[:space:]]*:[[:space:]]*\"${esc_base}/Sage\.Access[[:space:]\"]" <<<"$HTTP_BODY" && reg_scope_ok=yes
  if [ "$res_ok" = yes ] && [ "$prm_scope_ok" = yes ] && [ "$reg_scope_ok" = yes ]; then
    DETAIL_MSG="advertised resource, scopes_supported, and /register scope all carry $SAGE_BASE_URL (identity coherent with the public host)"
    return 0
  fi
  DETAIL_MSG="advertised identity is not the public host: resource=$res_ok prm_scope=$prm_scope_ok register_scope=$reg_scope_ok -- a standards MCP client fails RFC 9728 origin validation or Entra rejects its resource parameter (AADSTS9010010)"
  return 1
}

check_edge_advertises_offline_access() {
  # The public MCP client requests the bare OIDC offline_access scope so Entra
  # issues it a refresh token; without it a v2 access token (60-90 min) expires
  # with no silent renewal, forcing a fresh /authorize round trip every hour or
  # two (CAS-ADR-042). The edge must advertise offline_access in BOTH the
  # protected-resource-metadata scopes_supported AND the /register scope string,
  # or a standards client never asks for it. WHICH scope prefix carries the
  # resource identity is gated by edge_resource_identity; this asserts the
  # separate offline_access token specifically, so a regression that keeps
  # Sage.Access intact while dropping offline_access is caught here rather than
  # sliding through green. The discovery-200 control guards the blanket-edge trap.
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); an offline_access advertisement is the blanket trap, not a real refresh-token scope"
    return 1
  fi
  http_get "$SAGE_BASE_URL/.well-known/oauth-protected-resource"
  local prm_ok=no reg_ok=no
  grep -qE '"offline_access"' <<<"$HTTP_BODY" && prm_ok=yes
  http_post "$SAGE_BASE_URL/register" \
    '{"redirect_uris":["https://claude.ai/api/mcp/auth_callback"],"token_endpoint_auth_method":"none","grant_types":["authorization_code"],"response_types":["code"]}'
  grep -qE '"scope"[[:space:]]*:[[:space:]]*"[^"]*offline_access' <<<"$HTTP_BODY" && reg_ok=yes
  if [ "$prm_ok" = yes ] && [ "$reg_ok" = yes ]; then
    DETAIL_MSG="scopes_supported and the /register scope both advertise offline_access (a standards MCP client requests a refresh token)"
    return 0
  fi
  DETAIL_MSG="offline_access advertisement missing: scopes_supported=$prm_ok register_scope=$reg_ok -- a standards MCP client won't request offline_access and its access token expires with no silent renewal"
  return 1
}

check_edge_advertises_grant_types() {
  # A conformant OAuth client reads the authorization-server metadata before it
  # acts and never attempts a grant the resource does not advertise, so an
  # unadvertised grant is indistinguishable from an unsupported one. The edge
  # honors two: authorization_code for the interactive browser flow, and
  # client_credentials for machine callers bearing the Sage.ReadWrite app role
  # (CAS-ADR-042). Each is asserted on its own rather than as one match over the
  # whole array, so dropping either -- while the document keeps 200ing and every
  # other edge check stays green -- is caught here instead of sliding through.
  # The discovery-200 control guards the blanket-edge trap.
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); an advertised grant set is the blanket trap, not a real grant advertisement"
    return 1
  fi
  http_get "$SAGE_BASE_URL/.well-known/oauth-authorization-server"
  local as_code="$HTTP_CODE" grants ac_ok=no cc_ok=no
  # Scope the match to the grant_types_supported array so a grant name appearing
  # in another field, or in a neighbouring array, cannot credit this check.
  grants="$(printf '%s' "$HTTP_BODY" \
    | sed -n 's/.*"grant_types_supported"[[:space:]]*:[[:space:]]*\[\([^]]*\)\].*/\1/p')"
  grep -qE '"authorization_code"' <<<"$grants" && ac_ok=yes
  grep -qE '"client_credentials"' <<<"$grants" && cc_ok=yes
  if [ "$as_code" = 200 ] && [ "$ac_ok" = yes ] && [ "$cc_ok" = yes ]; then
    DETAIL_MSG="grant_types_supported advertises authorization_code and client_credentials (a conformant client can reach the machine-to-machine leg, not just the interactive one)"
    return 0
  fi
  DETAIL_MSG="advertised grant set incomplete: as_metadata=$as_code authorization_code=$ac_ok client_credentials=$cc_ok -- a conformant client will not attempt an unadvertised grant, so the missing leg is unreachable even though the edge honors it"
  return 1
}

check_edge_serves_openapi_spec() {
  # The OpenAPI schema document must be fetchable WITHOUT a token, so a
  # developer outside the repository can generate a working client against a
  # deployment they only know the domain of. Gating it is self-defeating: the
  # document naming the token endpoint sat behind that same token, leaving a
  # first-time caller no entry point at all. Two independent legs have to be
  # open (SAGE's own auth exemption and a dedicated APIM operation whose policy
  # omits the base include), and either one regressing lands here as a 401.
  #
  # A 200 alone is not enough, so two further conditions run. The body must be
  # SAGE's own document declaring the bearer scheme: an image predating the
  # declaration serves a well-formed document that never mentions
  # authentication, which leaves the caller as stuck as a 401 would, so the
  # grep misses and this FAILs. And a still-gated surface must still answer
  # 401: publishing one document must not have widened into an open edge, which
  # would make the document's own 200 mean nothing. The discovery-200 control
  # guards the blanket-edge trap.
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); a schema document 200 is the blanket trap, not a real exemption"
    return 1
  fi
  http_get "$SAGE_BASE_URL/openapi.json"
  local spec_code="$HTTP_CODE" spec_body="$HTTP_BODY"
  if [ "$spec_code" != 200 ]; then
    DETAIL_MSG="/openapi.json returned $spec_code unauthenticated; a caller still needs a token to read the document that says how to obtain one (check the SAGE auth exemption and the APIM operation policy)"
    return 1
  fi
  if ! grep -qE '"title"[[:space:]]*:[[:space:]]*"SAGE Core API"' <<<"$spec_body"; then
    DETAIL_MSG="/openapi.json 200 but the body is not the SAGE Core API document (some other surface answered at that path)"
    return 1
  fi
  if ! grep -qE '"entraBearer"' <<<"$spec_body"; then
    DETAIL_MSG="/openapi.json 200 but declares no entraBearer security scheme; the document never states how to authenticate (image predates the declaration)"
    return 1
  fi
  # The document must also carry the authored prose, not just the generated
  # skeleton. The invariants, the transfer handshake, and the error-envelope
  # contract are read out of the committed specifications at startup; an image
  # built without them serves a document that looks complete -- every path
  # present, every explanation gone -- which a status code cannot distinguish
  # from a healthy one. The no-delete invariant stands in for the whole block.
  if ! grep -qF 'Documents are never deleted' <<<"$spec_body"; then
    DETAIL_MSG="/openapi.json 200 but carries none of the authored prose; the served document is the generated skeleton (check that the API specifications are in the image)"
    return 1
  fi
  # The document has to be loadable from a browser context too -- an API
  # explorer or a codegen UI fetches it by URL and reads
  # Access-Control-Allow-Origin off THIS response. The edge operation that
  # publishes it deliberately skips the API-level inbound policy, so it never
  # runs the API-level CORS handling and carries its own; nothing else asserts
  # that block reached the wire. The cross-origin preflight OPTIONS is answered
  # by a different operation, so a header there proves nothing about this one --
  # hence an Origin-bearing GET, and the assertion on its response.
  http_get_origin "$SAGE_BASE_URL/openapi.json"
  if [ "$HTTP_CODE" != 200 ]; then
    DETAIL_MSG="/openapi.json answered $HTTP_CODE to an Origin-bearing GET, expected 200; the schema document is not reachable from a browser context"
    return 1
  fi
  if ! grep -qi 'access-control-allow-origin' <<<"$HTTP_HEADERS"; then
    DETAIL_MSG="/openapi.json 200 to an Origin-bearing GET but the response carries no Access-Control-Allow-Origin; a browser-context reader cannot load the document (the publishing operation skips the API-level policy, so it needs its own CORS block)"
    return 1
  fi
  http_get "$SAGE_BASE_URL/mcp"
  if [ "$HTTP_CODE" != 401 ]; then
    DETAIL_MSG="control failed: /mcp answered $HTTP_CODE unauthenticated, expected 401; the edge gate has collapsed, so the schema document's 200 is not a deliberate exemption"
    return 1
  fi
  DETAIL_MSG="/openapi.json 200 unauth, is the SAGE document, declares entraBearer, carries the authored prose, and answers a cross-origin GET with Access-Control-Allow-Origin; /mcp still 401 (the exemption is one path, not an open edge)"
  return 0
}

check_edge_mount_discovery() {
  # Each MCP mount must steer a denied client to its RFC 9728 PATH-INSERTED
  # metadata document, and that document must advertise the PATH-CARRYING mount
  # URI as its resource. A client normalizes the advertised resource through a
  # URL serializer and sends the result as its RFC 8707 resource /authorize
  # parameter; a bare-origin resource serializes WITH a trailing slash
  # (https://host -> https://host/), a form Entra can neither match against a
  # registered identifier URI (byte-for-byte; AADSTS9010010) nor register as
  # one (invalid alias) -- so a client steered to a bare-host resource
  # dead-ends at /authorize with no registrable fix. Verified live on cor-prod.
  # Two legs per mount: the 401 challenge points at the mount document (not the
  # root), and the mount document 200s with the mount URI as resource. The
  # discovery-200 control guards the blanket-edge trap.
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); a challenge/document shape is the blanket trap, not mount discovery"
    return 1
  fi
  local esc_base
  esc_base="$(printf '%s' "$SAGE_BASE_URL" | sed 's/[.]/\\./g')"
  local detail="" ok=yes
  local mount
  for mount in /mcp /mcp_maint; do
    http_get "$SAGE_BASE_URL$mount"
    local challenge_ok=no
    # The closing quote anchors exactness: the /mcp challenge must point at
    # .../oauth-protected-resource/mcp", never the root doc or another mount's.
    grep -qE "resource_metadata=\"${esc_base}/\.well-known/oauth-protected-resource${mount}\"" <<<"$HTTP_HEADERS" && challenge_ok=yes
    http_get "$SAGE_BASE_URL/.well-known/oauth-protected-resource$mount"
    local doc_code="$HTTP_CODE" doc_res_ok=no
    grep -qE "\"resource\"[[:space:]]*:[[:space:]]*\"${esc_base}${mount}\"" <<<"$HTTP_BODY" && doc_res_ok=yes
    [ "$challenge_ok" = yes ] && [ "$doc_code" = 200 ] && [ "$doc_res_ok" = yes ] || ok=no
    detail="$detail $mount(challenge=$challenge_ok doc=$doc_code resource=$doc_res_ok)"
  done
  if [ "$ok" = yes ]; then
    DETAIL_MSG="each mount's 401 challenge points at its path-inserted metadata and each document advertises the path-carrying mount URI:$detail"
    return 0
  fi
  DETAIL_MSG="mount discovery incoherent:$detail -- a client steered to a bare-host resource serializes a trailing-slash form Entra can never match (AADSTS9010010)"
  return 1
}

check_edge_advertised_resources_registered() {
  # Every resource identity the edge advertises must be held by the directory
  # as a registered identifier URI, or a standards client steered to that
  # resource dead-ends at /authorize with invalid_target -- while every
  # app-scoped probe stays green, because nothing else here carries the
  # resource through an authorization round trip. This check makes that round
  # trip: it reads the resource out of each metadata document (the root and
  # the two path-inserted mount documents), then asks the authorization
  # server for a token scoped <resource>/.default via the seamed probe, which
  # is refused (AADSTS500011) exactly when the URI is unregistered. The
  # comparison is behavioral -- no Graph read, so the calling identity needs
  # no directory permission. An unset seam SKIPs (an operator shell without an
  # az session cannot ask the question; CI arms the seam). A document the
  # check cannot read FAILs rather than shrinking the probed set -- the
  # unreadable mount is exactly the one most likely to be broken. The
  # discovery-200 control guards the blanket-edge trap.
  if [ -z "$PREFLIGHT_RESOURCE_TOKEN_PROBE_CMD" ]; then
    DETAIL_MSG="skipped: PREFLIGHT_RESOURCE_TOKEN_PROBE_CMD unset -- directory registration of the advertised resources not verified"
    return 2
  fi
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); a mintable resource set is the blanket trap, not real registration coverage"
    return 1
  fi
  local resources="" doc_path res
  for doc_path in "" /mcp /mcp_maint; do
    http_get "$SAGE_BASE_URL/.well-known/oauth-protected-resource$doc_path"
    if [ "$HTTP_CODE" != 200 ]; then
      DETAIL_MSG="metadata document for '${doc_path:-root}' answered $HTTP_CODE, not 200; the advertised resource set cannot be fully read, so registration cannot be credited"
      return 1
    fi
    res="$(printf '%s' "$HTTP_BODY" \
      | sed -n 's/.*"resource"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)"
    if [ -z "$res" ]; then
      DETAIL_MSG="metadata document for '${doc_path:-root}' advertises no resource; the advertised set cannot be established"
      return 1
    fi
    case " $resources " in
      *" $res "*) : ;;
      *) resources="$resources $res" ;;
    esac
  done
  # Probe each distinct advertised resource. Stderr is captured for a bounded
  # AADSTS-code extraction; stdout is discarded outright so a probe that
  # printed a token could never reach the detail line.
  local missing="" refusal="" probe_err rc count=0
  # Split the accumulated set on whitespace alone. Pathname expansion applies to
  # the same unquoted expansion and would replace an advertised resource
  # carrying a glob character with whatever the runner's working directory
  # holds, so the URI probed would not be the URI the edge advertises.
  set -f
  for res in $resources; do
    count=$((count + 1))
    probe_err="$($PREFLIGHT_RESOURCE_TOKEN_PROBE_CMD "$res" 2>&1 >/dev/null)"
    rc=$?
    if [ "$rc" != 0 ]; then
      missing="$missing $res"
      if [ -z "$refusal" ]; then
        refusal="$(printf '%s' "$probe_err" | grep -oE 'AADSTS[0-9]+' | head -1)"
      fi
    fi
  done
  set +f
  if [ -z "$missing" ]; then
    DETAIL_MSG="all $count advertised resources mint a token scoped <resource>/.default (every identifier URI the edge steers a client to is registered in the directory)"
    return 0
  fi
  DETAIL_MSG="advertised but unregistered resource(s):$missing (token mint refused${refusal:+: $refusal}) -- a standards client steered there dead-ends at /authorize with invalid_target"
  return 1
}

check_postgres_major() {
  # The live Flexible Server runs the declared major.
  #
  # Every other version check in this repository compares tracked files with
  # each other: they establish that the repository is self-consistent, which is
  # a weaker claim than it looks. The repository can agree with itself about a
  # major the deployed server does not have -- that is the state this check
  # exists to report, and a repo-only gate would have reported nothing while it
  # was live. Out-of-band drift has reached this surface before.
  #
  # A control-plane read through the seamed probe, so no data-plane credential
  # and no route into the delegated subnet are needed. An unset seam, or an
  # unsupplied expectation or resource group, SKIPs: an operator shell without
  # an az session cannot ask the question, and CI arms all three.
  if [ -z "$PREFLIGHT_POSTGRES_VERSION_PROBE_CMD" ]; then
    DETAIL_MSG="skipped: PREFLIGHT_POSTGRES_VERSION_PROBE_CMD unset -- the live server's major not verified"
    return 2
  fi
  if [ -z "$PREFLIGHT_EXPECTED_PG_MAJOR" ] || [ -z "$PREFLIGHT_RESOURCE_GROUP" ]; then
    DETAIL_MSG="skipped: PREFLIGHT_EXPECTED_PG_MAJOR or PREFLIGHT_RESOURCE_GROUP unset -- nothing to hold the live server to"
    return 2
  fi
  local observed rc
  observed="$($PREFLIGHT_POSTGRES_VERSION_PROBE_CMD "$PREFLIGHT_RESOURCE_GROUP" 2>/dev/null)"
  rc=$?
  if [ "$rc" != 0 ]; then
    DETAIL_MSG="probe could not read a server major from resource group '$PREFLIGHT_RESOURCE_GROUP' (exit $rc); the deployed major is unknown, which is not the same as correct"
    return 1
  fi
  # Anti-coincidental control: an empty or non-numeric reading must not compare
  # equal to anything. Without this, a probe that printed nothing on a broken
  # az session would make the comparison below a comparison of two blanks.
  case "$observed" in
    ""|*[!0-9]*)
      DETAIL_MSG="control failed: probe returned '$observed', not a numeric major; the reading cannot be credited"
      return 1
      ;;
  esac
  if [ "$observed" != "$PREFLIGHT_EXPECTED_PG_MAJOR" ]; then
    DETAIL_MSG="live server is PostgreSQL major $observed, declared major is $PREFLIGHT_EXPECTED_PG_MAJOR -- the deployment and the repository disagree about the version SQL is written against"
    return 1
  fi
  DETAIL_MSG="live server major $observed matches the declared major (read from the control plane, not inferred from the template)"
  return 0
}

check_maintenance_mount() {
  # The canonical maintenance mount uses the ordinary authorization policy.
  local mount="$1"
  http_get "$SAGE_BASE_URL$mount"
  local unauth="$HTTP_CODE"
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); $mount $unauth is the blanket-failure trap, not auth-gating"
    return 1
  fi
  # The unauth-401 gate is itself the control that credits the authed handshake:
  # a blanket-200 surface would fail here (200 != 401), so a passing handshake
  # below is genuinely auth-gated, not a canned 200. Per CAS-ADR-034 the
  # maintenance mount is auth-gated, not authz-role-gated -- no maintainer role
  # is asserted; the same machine token works on every mount.
  if [ "$unauth" != 401 ]; then
    DETAIL_MSG="expected 401 from $mount unauth, got $unauth (maintenance mount auth not enforced?)"
    return 1
  fi
  mcp_probe "$mount" handshake
  if [ "$MCP_PROBE_RC" != 0 ]; then
    DETAIL_MSG="$mount 401 unauth held but the authenticated maintenance handshake failed [${MCP_PROBE_OUT:-no verdict}]"
    return 1
  fi
  DETAIL_MSG="$mount 401 unauth + authenticated handshake ok [$MCP_PROBE_OUT]; discovery-200 control held"
  return 0
}

check_mcp_maint() {
  check_maintenance_mount /mcp_maint
}

check_mcp_admin_retired() {
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery is not 200; a dead edge cannot prove retirement"
    return 1
  fi
  mcp_probe /mcp_maint roundtrip
  if [ "$MCP_PROBE_RC" != 0 ]; then
    DETAIL_MSG="control failed: canonical maintenance roundtrip failed"
    return 1
  fi
  local path token
  for path in /mcp_admin /mcp_admin/ /mcp_admin/sse /.well-known/oauth-protected-resource/mcp_admin; do
    for token in "" "$AUTH_TOKEN"; do
      http_get "$SAGE_BASE_URL$path" "$token"
      if [ "$HTTP_CODE" != 404 ] || grep -qi 'resource_metadata=' <<<"$HTTP_HEADERS"; then
        DETAIL_MSG="retired path $path must return 404 without an OAuth resource challenge (got $HTTP_CODE)"
        return 1
      fi
    done
  done
  http_post "$SAGE_BASE_URL/mcp_admin" '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"cas-preflight","version":"1"}}}' "$AUTH_TOKEN"
  if [ "$HTTP_CODE" != 404 ]; then
    DETAIL_MSG="retired MCP initialize returned $HTTP_CODE, expected 404"
    return 1
  fi
  DETAIL_MSG="retired mount and discovery are 404; canonical maintenance roundtrip succeeds"
  return 0
}

check_mcp_roundtrip() {
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); an MCP round-trip result would be the blanket-failure trap"
    return 1
  fi
  mcp_probe /mcp roundtrip
  if [ "$MCP_PROBE_RC" != 0 ]; then
    DETAIL_MSG="/mcp round-trip failed [${MCP_PROBE_OUT:-no verdict}]"
    return 1
  fi
  DETAIL_MSG="/mcp initialize + tools/list ok, unknown method -> JSON-RPC error [$MCP_PROBE_OUT]; discovery-200 control held"
  return 0
}

check_edge_authn_backend() {
  http_get "$SAGE_BASE_URL/sage_vaults" "$AUTH_TOKEN"
  if [ "$HTTP_CODE" != 200 ]; then
    DETAIL_MSG="authenticated /sage_vaults returned $HTTP_CODE (expected 200)"
    return 1
  fi
  local body
  body="$(printf '%s' "$HTTP_BODY" | sed -e 's/^[[:space:]]*//')"
  case "$body" in
    \{*)
      if grep -q '"vaults"' <<<"$body"; then
        DETAIL_MSG="authenticated request reached backend: 200 + vault list (backend-shaped, not a canned edge 200)"
        return 0
      fi
      ;;
  esac
  DETAIL_MSG="200 but body is not a vault list (possible canned edge response)"
  return 1
}

check_liveness() {
  http_get "$SAGE_BASE_URL/health"
  if [ "$HTTP_CODE" = 200 ] \
    && grep -qE '"status"[[:space:]]*:[[:space:]]*"ok"' <<<"$HTTP_BODY"; then
    DETAIL_MSG="/health 200 status=ok (process up; store-free, not vault/store readiness)"
    return 0
  fi
  DETAIL_MSG="/health unhealthy: code=$HTTP_CODE"
  return 1
}

check_ocr_capability() {
  # The running SAGE container probes its OCR toolchain at startup (ocrmypdf
  # importable + tesseract/ghostscript on PATH) and advertises the result on the
  # store-free /health envelope, so this out-of-container harness can confirm the
  # deployed image actually ships OCR. All three must report true. A stale image
  # predating the ocr field returns a healthy 200 *without* it -- the greps then
  # miss and the check FAILs. That is the anti-coincidental control: the field's
  # presence (and per-binary truth) is the container's real probe, not a blanket
  # 200. This is the gate that would have caught the toolchain-less image.
  http_get "$SAGE_BASE_URL/health"
  if [ "$HTTP_CODE" != 200 ]; then
    DETAIL_MSG="/health not 200 (code=$HTTP_CODE); cannot read OCR capability"
    return 1
  fi
  local missing=""
  grep -qE '"ocrmypdf"[[:space:]]*:[[:space:]]*true' <<<"$HTTP_BODY" \
    || missing="$missing ocrmypdf"
  grep -qE '"tesseract"[[:space:]]*:[[:space:]]*true' <<<"$HTTP_BODY" \
    || missing="$missing tesseract"
  grep -qE '"ghostscript"[[:space:]]*:[[:space:]]*true' <<<"$HTTP_BODY" \
    || missing="$missing ghostscript"
  if [ -n "$missing" ]; then
    DETAIL_MSG="/health OCR capability missing or false:$missing (image lacks the OCR toolchain or predates the ocr field)"
    return 1
  fi
  DETAIL_MSG="/health advertises OCR toolchain: ocrmypdf+tesseract+ghostscript all true"
  return 0
}

check_transfer_upload_gate() {
  # PUT /upload with a garbage token must come back as the app's structured
  # 410 transfer_token_invalid: that single status proves the dedicated APIM
  # operation routes, its policy skipped validate-jwt, and the SAGE app's
  # token check answered. A 401 means the edge intercepted the tokenless
  # request (operation missing or its policy inherited <base/>); a 404 means
  # the operation or the app route is absent.
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); upload probe is the blanket-failure trap"
    return 1
  fi
  http_put_transfer_probe "$SAGE_BASE_URL/upload" "preflight-probe.invalid"
  if [ "$HTTP_CODE" = 410 ] && grep -q 'transfer_token_invalid' <<<"$HTTP_BODY"; then
    DETAIL_MSG="/upload 410 transfer_token_invalid unauth (operation live, jwt skipped, app token gate answered)"
    return 0
  fi
  if [ "$HTTP_CODE" = 401 ]; then
    DETAIL_MSG="/upload 401: validate-jwt intercepted the tokenless byte leg (operation missing or policy inherits <base/>)"
    return 1
  fi
  DETAIL_MSG="expected 410 transfer_token_invalid from /upload, got $HTTP_CODE"
  return 1
}

check_transfer_download_gate() {
  # GET /download/{id} with a garbage token: same three-way discrimination as
  # the upload probe, on the templated operation (an undeclared template
  # parameter surfaces here as the gateway's generic 404).
  if ! edge_is_live; then
    DETAIL_MSG="control failed: discovery doc not 200 (edge not live); download probe is the blanket-failure trap"
    return 1
  fi
  http_get_transfer_probe "$SAGE_BASE_URL/download/preflightprobe" "preflight-probe.invalid"
  if [ "$HTTP_CODE" = 410 ] && grep -q 'transfer_token_invalid' <<<"$HTTP_BODY"; then
    DETAIL_MSG="/download/{id} 410 transfer_token_invalid unauth (operation live, jwt skipped, app token gate answered)"
    return 0
  fi
  if [ "$HTTP_CODE" = 401 ]; then
    DETAIL_MSG="/download/{id} 401: validate-jwt intercepted the tokenless byte leg (operation missing or policy inherits <base/>)"
    return 1
  fi
  DETAIL_MSG="expected 410 transfer_token_invalid from /download/{id}, got $HTTP_CODE"
  return 1
}

# The stack configuration the tenant loaded at start, fetched once per run and
# shared by the checks that read it. Returns non-zero when it is not served. The
# decoded reason for a connection-level failure is kept with the code, so every
# reader's FAIL line names it, not only the first.
fetch_stack_config() {
  if [ -z "$STACK_CONFIG_FETCHED" ]; then
    http_get "$STACK_CONFIG_URL" "$AUTH_TOKEN"
    STACK_CONFIG_FETCHED="$HTTP_CODE"
    STACK_CONFIG_DIAG="$HTTP_DIAG"
    STACK_CONFIG_BODY=""
    [ "$HTTP_CODE" = 200 ] && STACK_CONFIG_BODY="$HTTP_BODY"
  fi
  HTTP_CODE="$STACK_CONFIG_FETCHED"
  HTTP_DIAG="$STACK_CONFIG_DIAG"
  [ "$STACK_CONFIG_FETCHED" = 200 ]
}

stack_config_vault_source_backend() {
  printf '%s' "$STACK_CONFIG_BODY" \
    | grep -oE '"vault_source_backend"[[:space:]]*:[[:space:]]*"[^"]*"' \
    | head -1 | sed -E 's/.*"([^"]*)"$/\1/'
}

# One string field of the abstraction section, not any key of that name.
stack_config_abstraction_field() {
  printf '%s' "$STACK_CONFIG_BODY" \
    | grep -oE '"abstraction"[[:space:]]*:[[:space:]]*\{[^}]*"'"$1"'"[[:space:]]*:[[:space:]]*"[^"]*"' \
    | head -1 | sed -E 's/.*"([^"]*)"$/\1/'
}

stack_config_abstraction_provider() {
  stack_config_abstraction_field provider
}

# Monotonic milliseconds. The offline harness advances its clock on simulated
# requests and sleeps, including the transport retries inside a single poll.
vault_now() {
  if [ -n "${PREFLIGHT_CLOCK_CMD:-}" ]; then
    "$PREFLIGHT_CLOCK_CMD"
  else
    python3 -c 'import time; print(time.monotonic_ns() // 1000000)'
  fi
}

vault_remaining() {
  local now
  now="$(vault_now)" || return 1
  [[ "$now" =~ ^[0-9]+$ ]] || return 1
  vault_elapsed=$((now - vault_start))
  vault_left=$((180000 - vault_elapsed))
  [ "$vault_left" -gt 0 ]
}

vault_seconds() {
  printf '%d.%03d' "$(($1 / 1000))" "$(($1 % 1000))"
}

vault_delay() {
  vault_remaining || return 1
  # Warm-up accepts fractional seconds. Never evaluate an environment
  # value as shell arithmetic or let a long interval exceed the deadline.
  [[ "$1" =~ ^([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?$ ]] || return 1
  if LC_ALL=C awk -v delay="$1" -v left="$vault_left" 'BEGIN {exit !(delay * 1000 > left)}'; then
    "$PREFLIGHT_SLEEP_CMD" "$(vault_seconds "$vault_left")"
  else
    "$PREFLIGHT_SLEEP_CMD" "$1"
  fi
}

# Read the original bytes. A stray "id" elsewhere in a response is not a
# vault, and malformed data must never be mistaken for a loading registry.
vault_ids() {
  python3 -c '
import json, sys

def reject(value):
    raise ValueError

def unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError
    return obj

try:
    body = sys.stdin.buffer.read().decode("utf-8")
    data = json.loads(body, parse_constant=reject, object_pairs_hook=unique)
    rows = data["vaults"]
    if not isinstance(rows, list) or type(data["count"]) is not int or data["count"] != len(rows):
        raise ValueError
    ids = [row["id"] for row in rows]
    if any(not isinstance(v, str) or not v or any(ord(c) < 32 or ord(c) == 127 for c in v)
           for v in ids) or len(set(ids)) != len(ids):
        raise ValueError
    print("\n".join(ids))
except (KeyError, TypeError, ValueError, RecursionError):
    sys.exit(1)
' < "$WORKDIR/body" 2>/dev/null
}

check_vault_load() {
  local vault_start vault_elapsed=0 vault_left attempt=0 ids shortfall=""
  if ! vault_start="$(vault_now)" || ! [[ "$vault_start" =~ ^[0-9]+$ ]]; then
    DETAIL_MSG="readiness clock unavailable"
    return 1
  fi
  while :; do
    _probe_with_warmup --vault-readiness -H "Authorization: Bearer $AUTH_TOKEN" "$SAGE_BASE_URL/sage_vaults" || break
    attempt=$((attempt + 1))
    vault_remaining || break
    printf 'preflight: vault_load attempt=%s elapsed=%ss HTTP %s\n' \
      "$attempt" "$(vault_seconds "$vault_elapsed")" "$HTTP_CODE" >&2
    if [ "$CURL_EXIT" -ne 0 ] && [ "$HTTP_CODE" != 000 ]; then
      DETAIL_MSG="/sage_vaults HTTP $HTTP_CODE with incomplete transfer"
      return 1
    fi
    if [ "$HTTP_CODE" != 200 ]; then
      DETAIL_MSG="expected 200 from /sage_vaults, got $HTTP_CODE"
      return 1
    fi
    if ! ids="$(vault_ids)"; then
      DETAIL_MSG="malformed /sage_vaults inventory"
      return 1
    fi
    if vault_inventory_ready "$ids"; then
      vault_remaining || break
      VAULT_FIRST_ID="${ids%%$'\n'*}"
      return 0
    fi
    shortfall="$DETAIL_MSG"
    printf 'preflight: vault_load %s\n' "$shortfall" >&2
    vault_delay 5 || break
  done
  DETAIL_MSG="vault readiness stopped after $(vault_seconds "$vault_elapsed")s: ${shortfall:-no successful inventory}"
  printf 'preflight: vault_load attempts=%s elapsed=%ss %s\n' "$attempt" "$(vault_seconds "$vault_elapsed")" "$DETAIL_MSG" >&2
  return 1
}

# A GitHub Actions log is public. There, a vault is named by its position in
# PREFLIGHT_EXPECTED_VAULTS, and documents and platform hosts are not named.
in_public_log() {
  [ "${GITHUB_ACTIONS:-}" = true ]
}

vault_inventory_ready() {
  local ids="$1" count missing v advertised found position=0
  if [ -z "$ids" ]; then
    DETAIL_MSG="/sage_vaults 200 but zero vaults"
    return 1
  fi
  count="$(printf '%s\n' "$ids" | wc -l | tr -d ' ')"
  missing=""
  local IFS=','
  # The list is split on the comma alone. Pathname expansion is suppressed for
  # the split: it applies to the same unquoted expansion, and would replace an
  # id carrying a glob character with whatever the deploy runner's working
  # directory happens to hold -- a file named for a vault would credit an id
  # that never loaded.
  set -f
  for v in $PREFLIGHT_EXPECTED_VAULTS; do
    position=$((position + 1))
    [ -z "$v" ] && continue
    # Compared as a string, never as a pattern: the id is matched with the
    # shell's own string equality against each advertised id in turn, so no
    # character in it carries meaning. A grep would not do -- even with -F a
    # newline inside the expected id is read as a separator between patterns,
    # which credits a multi-line value by whichever of its lines matches.
    found=""
    while IFS= read -r advertised; do
      if [ "$advertised" = "$v" ]; then
        found=yes
        break
      fi
    done <<<"$ids"
    if [ -z "$found" ]; then
      if in_public_log; then
        missing="$missing #$position"
      else
        missing="$missing $v"
      fi
    fi
  done
  set +f
  if [ -n "$missing" ]; then
    DETAIL_MSG="$count vault(s) loaded but missing expected id(s):$missing"
    return 1
  fi
  DETAIL_MSG="$count vault(s) loaded; expected id(s) present"
  return 0
}

check_retrieval_pg() {
  local vid total ctrl
  resolve_probe_vault
  vid="$PROBE_VAULT_ID"
  if [ -z "$vid" ]; then
    DETAIL_MSG="skipped: no vault id available to probe (vault_load produced none)"
    return 2
  fi
  http_post "$SAGE_BASE_URL/sage_vaults/$vid/discover" '{"mode":"catalog","limit":1}' "$AUTH_TOKEN"
  if [ "$HTTP_CODE" != 200 ]; then
    in_public_log && vid="the probed vault"
    DETAIL_MSG="catalog discover on '$vid' returned $HTTP_CODE (Postgres path unhealthy)"
    return 1
  fi
  total="$(printf '%s' "$HTTP_BODY" \
    | grep -oE '"total_available"[[:space:]]*:[[:space:]]*[0-9]+' | grep -oE '[0-9]+$' | head -1)"
  if [ -z "$total" ]; then
    DETAIL_MSG="catalog discover 200 but no total_available field (not a DiscoverResponse)"
    return 1
  fi
  # Anti-coincidental control: a deterministic probe with no document_id must be
  # rejected 4xx by the app, proving requests are processed (not blanket-statused).
  http_post "$SAGE_BASE_URL/sage_vaults/$vid/discover" '{"mode":"deterministic"}' "$AUTH_TOKEN"
  ctrl="$HTTP_CODE"
  case "$ctrl" in
    4[0-9][0-9]) : ;;
    *)
      DETAIL_MSG="control failed: deterministic probe returned $ctrl, expected 4xx (app may not be processing requests)"
      return 1
      ;;
  esac
  DETAIL_MSG="catalog total_available=$total (real SQL ran); deterministic negative control $ctrl"
  return 0
}

# --------------------------------------------------------------------------- #
# Read-only Core API sweep                                                     #
#                                                                             #
# The REST adapter is the deployment's least-exercised surface: the web client #
# covers it only when a human is using it, and SAGE's own tools call the       #
# service layer in process rather than over HTTP, so routine traffic never     #
# reaches it. These checks measure that surface instead of assuming it, one    #
# check per router-group cluster so a failure names the group that broke.      #
#                                                                             #
# Every probe is a read or a pure computation. Nothing here ingests, transits  #
# a lifecycle, writes metadata, or creates an edge -- and because the backend  #
# authorizes on a single global scope/role gate rather than per route, that    #
# restraint is the harness author's to keep, not the server's to enforce.      #
# See CAS-ADR-042.                                                             #
# --------------------------------------------------------------------------- #

# A well-formed vault id and document id that cannot exist. Both clear their
# shape validators, so each reaches the registry/store lookup that answers 404.
# That 404 is the sweep's anti-coincidental control: an edge answering 200 for a
# resource that does not exist cannot tell a real read from a canned one, so its
# healthy-looking reads prove nothing and must not be credited.
ABSENT_VAULT_ID="preflight-probe-absent"
ABSENT_DOCUMENT_ID="00000000_preflight_probe_absent"

PROBE_VAULT_ID=""
DOC_FIRST_ID=""
SWEEP_FAILURES=""
# Outcomes a sweep leg is allowed to return on a healthy deployment: not a 200,
# but not a fault either. Recorded separately from SWEEP_FAILURES and surfaced
# on the PASS line, so an operator sees which leg took the exception and why
# rather than reading an unqualified green.
SWEEP_TOLERATED=""

# Resolve the vault the sweep probes: reuse the id vault_load captured, and
# re-fetch when a sweep check is selected on its own. Leaves PROBE_VAULT_ID empty
# when no vault is available, which the callers report as SKIP -- an empty
# registry is vault_load's failure to name, not theirs.
resolve_probe_vault() {
  PROBE_VAULT_ID="$VAULT_FIRST_ID"
  [ -n "$(get_result vault_load)" ] && return 0
  http_get "$SAGE_BASE_URL/sage_vaults" "$AUTH_TOKEN"
  [ "$HTTP_CODE" = 200 ] || return 0
  local ids
  ids="$(vault_ids)" || return 0
  PROBE_VAULT_ID="${ids%%$'\n'*}"
  return 0
}

# Resolve a document to read via a catalog discover, setting DOC_FIRST_ID.
# Returns 0 when one was found, 1 when the probe itself failed (non-200), and 2
# when the endpoint answered but the vault holds no documents. That three-way
# split is the point: a deployment whose vaults are empty is a legitimate state
# the sweep must tolerate, while a broken retrieval endpoint must NOT hide behind
# the same verdict.
#
# The id is matched on the document-id shape (8 hex + "_" + slug) rather than on
# the first "id" key in the envelope, so a vault id or an edge id cannot be
# mistaken for a document id.
resolve_probe_document() { # vault-id
  DOC_FIRST_ID=""
  http_post "$SAGE_BASE_URL/sage_vaults/$1/discover" \
    '{"mode":"catalog","limit":1}' "$AUTH_TOKEN"
  [ "$HTTP_CODE" = 200 ] || return 1
  DOC_FIRST_ID="$(printf '%s' "$HTTP_BODY" \
    | grep -oE '"[0-9a-f]{8}_[a-z0-9_]+"' | head -1 | tr -d '"')"
  [ -n "$DOC_FIRST_ID" ] || return 2
  return 0
}

# GET one read-only endpoint and require a 200 whose body carries `marker`.
# Records a miss in SWEEP_FAILURES naming the endpoint and the observed code
# rather than returning, so one run reports EVERY failing endpoint instead of
# stopping at the first -- the same independence the check matrix gives layers.
#
# A caller may name ONE non-200 outcome the endpoint is allowed to return on a
# healthy deployment, as a (status, error-code marker) pair. The pair is
# deliberate: a status alone would swallow every other condition the route
# reports under that status, so the body has to name the specific error code for
# the exception to apply. Anything else at that status stays a failure.
#
# Only the endpoint and the observed status are ever recorded. The bodies here
# include a vault's full configuration and preflight output lands in a deploy
# log, so no response body reaches a reported string.
sweep_get() { # url label marker what [tolerated-status] [tolerated-error-marker]
  local tolerated_status="${5:-}" tolerated_marker="${6:-}"
  http_get "$1" "$AUTH_TOKEN"
  if [ "$HTTP_CODE" != 200 ]; then
    if [ -n "$tolerated_status" ] && [ "$HTTP_CODE" = "$tolerated_status" ] &&
      grep -q "$tolerated_marker" <<<"$HTTP_BODY"; then
      SWEEP_TOLERATED="$SWEEP_TOLERATED $2 $HTTP_CODE $tolerated_marker;"
      return 0
    fi
    SWEEP_FAILURES="$SWEEP_FAILURES $2 $HTTP_CODE (expected 200);"
    return 0
  fi
  if ! grep -q "$3" <<<"$HTTP_BODY"; then
    SWEEP_FAILURES="$SWEEP_FAILURES $2 200 but no $4;"
  fi
  return 0
}

check_core_api_vault_reads() {
  resolve_probe_vault
  if [ -z "$PROBE_VAULT_ID" ]; then
    DETAIL_MSG="skipped: no vault id available to probe (vault_load produced none)"
    return 2
  fi
  local base="$SAGE_BASE_URL/sage_vaults/$PROBE_VAULT_ID"
  SWEEP_FAILURES=""
  sweep_get "$base/stats" "/stats" '"total_documents"' "total_documents (not a VaultStatsResponse)"
  sweep_get "$base/config" "/config" '"edge_inference"' "edge_inference (not a vault config)"
  sweep_get "$base/pending-metadata" "/pending-metadata" '"total_available"' "total_available (not a PendingMetadataPage)"
  sweep_get "$base/staging-edges" "/staging-edges" '"items"' "items (not a StagingEdgeListResponse)"
  if [ -n "$SWEEP_FAILURES" ]; then
    DETAIL_MSG="vault-scoped read(s) failed:$SWEEP_FAILURES"
    return 1
  fi
  http_get "$SAGE_BASE_URL/sage_vaults/$ABSENT_VAULT_ID/stats" "$AUTH_TOKEN"
  if [ "$HTTP_CODE" != 404 ]; then
    DETAIL_MSG="control failed: an absent vault answered $HTTP_CODE, expected 404 -- the four green reads cannot be credited when the endpoint does not discriminate"
    return 1
  fi
  DETAIL_MSG="4 vault-scoped reads 200 with expected shapes (stats/config/pending-metadata/staging-edges); absent-vault negative control 404"
  return 0
}

check_core_api_document_reads() {
  resolve_probe_vault
  if [ -z "$PROBE_VAULT_ID" ]; then
    DETAIL_MSG="skipped: no vault id available to probe (vault_load produced none)"
    return 2
  fi
  local base="$SAGE_BASE_URL/sage_vaults/$PROBE_VAULT_ID" rc tolerated_note="" read_note=""
  resolve_probe_document "$PROBE_VAULT_ID"
  rc=$?
  if [ "$rc" = 1 ]; then
    DETAIL_MSG="catalog probe for a document returned $HTTP_CODE (expected 200): the retrieval endpoint is unhealthy, which is not the same as an empty vault"
    return 1
  fi
  if [ "$rc" = 2 ]; then
    DETAIL_MSG="skipped: catalog probe 200 but the vault holds no documents (endpoint healthy, nothing to read)"
    return 2
  fi
  SWEEP_FAILURES=""
  SWEEP_TOLERATED=""
  sweep_get "$base/documents/$DOC_FIRST_ID" "/documents/{id}" \
    "\"$DOC_FIRST_ID\"" "the requested document id echoed back"
  # The probe reads whichever document a limit:1 catalog page returns, and the
  # catalog cannot be filtered on projection presence, so the document it lands
  # on may legitimately have no stored chunks -- mid-pipeline, or awaiting
  # reabstraction. The headings route reports exactly that as 404
  # `no_projection`, which is a property of that document rather than a fault in
  # the route, so it is tolerated HERE and nowhere else. Every other 404 the
  # route can return, `document_not_found` included, still fails: the document
  # read above just succeeded on this id, so the store denying it is real.
  sweep_get "$base/documents/$DOC_FIRST_ID/headings" "/documents/{id}/headings" \
    '"headings"' "a headings list" 404 '"no_projection"'
  http_post "$base/traverse" "{\"start_id\":\"$DOC_FIRST_ID\",\"depth\":1}" "$AUTH_TOKEN"
  if [ "$HTTP_CODE" != 200 ]; then
    SWEEP_FAILURES="$SWEEP_FAILURES /traverse $HTTP_CODE (expected 200);"
  elif ! grep -q "\"$DOC_FIRST_ID\"" <<<"$HTTP_BODY"; then
    SWEEP_FAILURES="$SWEEP_FAILURES /traverse 200 but the response does not echo start_id;"
  fi
  if [ -n "$SWEEP_FAILURES" ]; then
    DETAIL_MSG="document-scoped read(s) failed:$SWEEP_FAILURES"
    return 1
  fi
  http_get "$base/documents/$ABSENT_DOCUMENT_ID" "$AUTH_TOKEN"
  if [ "$HTTP_CODE" != 404 ]; then
    DETAIL_MSG="control failed: an absent document answered $HTTP_CODE from /documents/{id}, expected 404"
    return 1
  fi
  http_post "$base/traverse" "{\"start_id\":\"$ABSENT_DOCUMENT_ID\"}" "$AUTH_TOKEN"
  if [ "$HTTP_CODE" != 404 ]; then
    DETAIL_MSG="control failed: an absent start_id answered $HTTP_CODE from /traverse, expected 404"
    return 1
  fi
  [ -n "$SWEEP_TOLERATED" ] && tolerated_note=" tolerated:$SWEEP_TOLERATED"
  in_public_log || read_note=" on '$DOC_FIRST_ID'"
  DETAIL_MSG="document-scoped reads healthy$read_note (document/headings/traverse, each echoing the requested id);$tolerated_note absent-document negative controls 404"
  return 0
}

check_core_api_parse_filename() {
  resolve_probe_vault
  if [ -z "$PROBE_VAULT_ID" ]; then
    DETAIL_MSG="skipped: no vault id available to probe (vault_load produced none)"
    return 2
  fi
  local url="$SAGE_BASE_URL/sage_vaults/$PROBE_VAULT_ID/parse-filename" body
  http_post "$url" '{"filename":"preflight-probe.md","source_type":"markdown"}' "$AUTH_TOKEN"
  if [ "$HTTP_CODE" != 200 ]; then
    DETAIL_MSG="/parse-filename $HTTP_CODE (expected 200)"
    return 1
  fi
  body="$(printf '%s' "$HTTP_BODY" | sed -e 's/^[[:space:]]*//')"
  case "$body" in
    \{*) : ;;
    *)
      DETAIL_MSG="/parse-filename 200 but the body is not a JSON object"
      return 1
      ;;
  esac
  # An unknown source_type is not a member of the request model's enum, so a
  # processing app rejects it at the request boundary. A 2xx here means bodies
  # are not being validated, which would make the parse above meaningless.
  http_post "$url" \
    '{"filename":"preflight-probe.md","source_type":"preflight-probe-invalid"}' "$AUTH_TOKEN"
  case "$HTTP_CODE" in
    4[0-9][0-9]) : ;;
    *)
      DETAIL_MSG="control failed: an unknown source_type returned $HTTP_CODE, expected 4xx (request bodies may not be validated at all)"
      return 1
      ;;
  esac
  DETAIL_MSG="/parse-filename 200 with a parse result (pure computation; no vault state touched); unknown source_type rejected $HTTP_CODE"
  return 0
}

check_kv_wildcard_tls() {
  local out esc
  out="$($PREFLIGHT_TLS_PROBE_CMD "$SAGE_FQDN" 2>/dev/null || true)"
  if [ -z "$out" ]; then
    DETAIL_MSG="TLS probe returned no certificate data for $SAGE_FQDN"
    return 1
  fi
  esc="$(printf '%s' "$BASE_DOMAIN" | sed 's/[.[\*^$/]/\\&/g')"
  # Bounded on the right as well, so a SAN for a longer name that merely
  # begins with the domain (*.<domain>.parked.net) is not credited.
  if grep -qE "\*\.$esc([^A-Za-z0-9.-]|\$)" <<<"$out"; then
    DETAIL_MSG="leaf cert SAN covers *.$BASE_DOMAIN (Key Vault wildcard-tls resolved)"
    return 0
  fi
  DETAIL_MSG="handshake ok but cert SAN does not cover *.$BASE_DOMAIN (wrong/parked cert)"
  return 1
}

check_wildcard_tls_expiry() {
  # Both custom hostnames serve the one wildcard certificate, administered
  # outside this deployment, so letting it lapse takes both down together. The
  # Key Vault expiry notice is the signal between deploys; this is the backstop
  # at deploy time. Each host is read in its own right: the gateway and the
  # container-apps environment fetch a renewed version on separate schedules,
  # so one can still serve the old certificate after the other has moved on.
  local now host out rc days read_note report="" near="" status=0
  now="$(date -u +%s)"
  for host in "$SAGE_FQDN" "$CAS_FQDN"; do
    out="$($PREFLIGHT_TLS_EXPIRY_PROBE_CMD "$host" 2>/dev/null)" && rc=0 || rc=$?
    if [ "$rc" != 0 ] || ! parse_not_after "$out"; then
      read_note=""
      [ -n "$out" ] && read_note=", read \"$out\""
      report="$report${report:+; }$host expiry unreadable (probe exit $rc$read_note)"
      status=1
      continue
    fi
    # Floor division; bash rounds toward zero, so step down for a past date.
    days=$(((NOT_AFTER_EPOCH - now) / 86400))
    [ "$NOT_AFTER_EPOCH" -lt "$now" ] && [ $(((NOT_AFTER_EPOCH - now) % 86400)) -ne 0 ] \
      && days=$((days - 1))
    if [ "$NOT_AFTER_EPOCH" -le "$now" ]; then
      report="$report${report:+; }$host expired $NOT_AFTER_DATE ($((-days)) days ago)"
      near="$near${near:+, }$host"
    else
      report="$report${report:+; }$host expires $NOT_AFTER_DATE ($days days)"
      [ "$days" -le "$PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS" ] && near="$near${near:+, }$host"
    fi
  done
  if [ "$status" != 0 ]; then
    DETAIL_MSG="$report -- an unreadable expiry is unknown, not current"
    return 1
  fi
  if [ -n "$near" ]; then
    DETAIL_MSG="$report -- $near within the ${PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS}-day window; renew the wildcard certificate (docs/process/key-vault-secrets.md)"
    return 1
  fi
  DETAIL_MSG="$report (outside the ${PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS}-day window)"
  return 0
}

check_kv_anthropic() {
  # The key is fetched eagerly at startup, and only for the hosted provider, so
  # registered vaults say something about it only when that provider is the one
  # the tenant loaded. The provider is read from the stack configuration; the
  # key itself is still inferred, never read.
  if [ "$(get_result vault_load)" != PASS ]; then
    DETAIL_MSG="skipped: inferred from vault load; vault_load did not pass before this check"
    return 2
  fi
  local provider
  if ! fetch_stack_config; then
    DETAIL_MSG="stack config not readable ($STACK_CONFIG_URL returned $HTTP_CODE); the abstraction provider is unknown"
    return 1
  fi
  provider="$(stack_config_abstraction_provider)"
  case "$provider" in
    anthropic)
      DETAIL_MSG="inferred: provider=anthropic and vaults registered => the eager Key Vault anthropic-api-key fetch_secret succeeded at startup (not a direct KV read)"
      return 0
      ;;
    foundry)
      DETAIL_MSG="skipped: provider=foundry signs in by managed identity and reads no key; see foundry_deployment"
      return 2
      ;;
    stub)
      DETAIL_MSG="skipped: provider=stub makes no Key Vault fetch at startup, so there is no key to infer"
      return 2
      ;;
    "")
      DETAIL_MSG="stack config carries no abstraction provider; the Key Vault fetch cannot be inferred"
      return 1
      ;;
  esac
  DETAIL_MSG="unexpected abstraction provider '$provider' for a cloud tenant (expected anthropic, foundry or stub)"
  return 1
}

check_foundry_deployment() {
  # The Foundry route signs in lazily, so vaults registering says nothing about
  # it. The deployment the tenant's own stack configuration names is read from
  # the control plane instead, with who may call it and whether a key could.
  # This does not show the model answering; only an abstract does.
  local provider model resource observed rc state served auth grants
  if ! fetch_stack_config; then
    DETAIL_MSG="stack config not readable ($STACK_CONFIG_URL returned $HTTP_CODE); the abstraction provider is unknown"
    return 1
  fi
  provider="$(stack_config_abstraction_provider)"
  if [ -z "$provider" ]; then
    DETAIL_MSG="stack config carries no abstraction provider"
    return 1
  fi
  if [ "$provider" != foundry ]; then
    DETAIL_MSG="skipped: provider=$provider does not use Foundry"
    return 2
  fi
  if [ -z "$PREFLIGHT_FOUNDRY_PROBE_CMD" ] || [ -z "$PREFLIGHT_RESOURCE_GROUP" ] || [ -z "$PREFLIGHT_SAGE_IDENTITY" ]; then
    DETAIL_MSG="skipped: PREFLIGHT_FOUNDRY_PROBE_CMD, PREFLIGHT_RESOURCE_GROUP or PREFLIGHT_SAGE_IDENTITY unset -- the Foundry deployment not verified"
    return 2
  fi
  model="$(stack_config_abstraction_field model)"
  resource="$(stack_config_abstraction_field foundry_resource)"
  if [ -z "$model" ] || [ -z "$resource" ]; then
    DETAIL_MSG="stack config selects foundry but names no model or no foundry_resource"
    return 1
  fi
  observed="$($PREFLIGHT_FOUNDRY_PROBE_CMD "$PREFLIGHT_RESOURCE_GROUP" "$resource" "$model" "$PREFLIGHT_SAGE_IDENTITY" 2>/dev/null)"
  rc=$?
  if [ "$rc" != 0 ]; then
    DETAIL_MSG="probe could not read deployment '$model' on '$resource' (exit $rc); its state is unknown"
    return 1
  fi
  IFS='|' read -r state served auth grants <<EOF
$observed
EOF
  if [ "$state" != Succeeded ] || [ "$served" != "$model" ]; then
    DETAIL_MSG="deployment on '$resource' is state='$state' model='$served', expected Succeeded and '$model'"
    return 1
  fi
  if [ "$auth" != disabled ]; then
    DETAIL_MSG="key sign-in is not disabled on '$resource' (read '$auth')"
    return 1
  fi
  case "$grants" in
    ""|*[!0-9]*|0)
      DETAIL_MSG="$PREFLIGHT_SAGE_IDENTITY is not shown to hold model invocation on '$resource' (read '$grants')"
      return 1
      ;;
  esac
  DETAIL_MSG="deployment '$model' on '$resource' Succeeded, key sign-in disabled, callable by $PREFLIGHT_SAGE_IDENTITY (control plane; no request was sent to the model)"
  return 0
}

check_bff_liveness() {
  http_get "$CAS_BASE_URL/health"
  if [ "$HTTP_CODE" = 200 ] \
    && grep -qE '"status"[[:space:]]*:[[:space:]]*"ok"' <<<"$HTTP_BODY"; then
    DETAIL_MSG="BFF /health 200 status=ok (process up; store-free)"
    return 0
  fi
  DETAIL_MSG="BFF /health unhealthy: code=$HTTP_CODE"
  return 1
}

check_bff_auth_configured() {
  http_get "$CAS_BASE_URL/app/auth/me"
  local me="$HTTP_CODE"
  if [ "$me" = 503 ]; then
    DETAIL_MSG="control: /app/auth/me 503 auth_not_configured (BFF OIDC config did not resolve)"
    return 1
  fi
  http_get "$CAS_BASE_URL/app/auth/login"
  if [ "$HTTP_CODE" != 200 ]; then
    DETAIL_MSG="/app/auth/login returned $HTTP_CODE (expected 200 with an authorization_url)"
    return 1
  fi
  if grep -q 'login.microsoftonline.com' <<<"$HTTP_BODY" \
    && grep -q 'client_id' <<<"$HTTP_BODY"; then
    DETAIL_MSG="OIDC front-channel configured (authorization_url -> Entra w/ client_id); /app/auth/me=$me. NB: bff-client-secret is back-channel/login-only, out of unattended scope"
    return 0
  fi
  DETAIL_MSG="/app/auth/login 200 but authorization_url is not a well-formed Entra URL"
  return 1
}

check_bff_custom_domain_tls() {
  local out count verify
  out="$($PREFLIGHT_TLS_CHAIN_PROBE_CMD "$CAS_FQDN" 2>/dev/null || true)"
  count="${out%% *}"
  verify="${out##* }"
  case "$count" in
    '' | *[!0-9]*)
      DETAIL_MSG="TLS chain probe returned no usable result for $CAS_FQDN (handshake failed?)"
      return 1
      ;;
  esac
  if [ "$count" -lt 1 ]; then
    DETAIL_MSG="no certificate served by $CAS_FQDN (TLS handshake produced no chain)"
    return 1
  fi
  if [ "$count" -lt 2 ]; then
    DETAIL_MSG="incomplete chain: $CAS_FQDN served $count cert (leaf only; issuing intermediate missing) -- strict clients reject it (curl 60) though the leaf SAN is valid; ACA serves the env-cert PFX verbatim"
    return 1
  fi
  if [ "$verify" != 0 ]; then
    DETAIL_MSG="$CAS_FQDN served $count certs but the chain does not verify as trusted (openssl code $verify)"
    return 1
  fi
  DETAIL_MSG="$CAS_FQDN serves a complete, trusted chain ($count certs; verify 0)"
  return 0
}

# Whether any resolved name ends with the expected suffix at a label boundary:
# the name is the suffix itself, or ends with ".<suffix>". The trailing root dot
# is dropped and case is ignored, since DNS names are case-insensitive. Compared
# as strings, so no character of the suffix carries pattern meaning.
cname_matches_suffix() { # records suffix
  local records="$1" want line
  want="$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')"
  want="${want%.}"
  [ -z "$want" ] && return 1
  while IFS= read -r line; do
    line="$(printf '%s' "$line" | tr '[:upper:]' '[:lower:]')"
    line="${line%.}"
    [ -z "$line" ] && continue
    if [ "$line" = "$want" ]; then
      return 0
    fi
    case "$line" in
      *".$want") return 0 ;;
    esac
  done <<<"$records"
  return 1
}

check_dns_cname() { # fqdn suffix
  local fqdn="$1" suffix="$2" got control
  got="$(resolve_record CNAME "$fqdn")"
  control="$(resolve_record CNAME "cas-preflight-nxdomain-control.$fqdn")"
  if [ -n "$control" ]; then
    in_public_log && control="a target"
    DETAIL_MSG="control failed: bogus name resolved ('$control') -> resolver is wildcarding; '$fqdn' not creditable"
    return 1
  fi
  if cname_matches_suffix "$got" "$suffix"; then
    in_public_log && got="a target"
    DETAIL_MSG="$fqdn CNAME -> '$got' (matches '$suffix'); NXDOMAIN control held"
    return 0
  fi
  in_public_log && got="${got:+a target}"
  DETAIL_MSG="$fqdn CNAME '$got' does not match the expected target '$suffix'"
  return 1
}

check_dns_sage_cname() { check_dns_cname "$SAGE_FQDN" "$EXPECTED_SAGE_CNAME_SUFFIX"; }
check_dns_cas_cname() { check_dns_cname "$CAS_FQDN" "$EXPECTED_CAS_CNAME_SUFFIX"; }

check_dns_asuid_txt() {
  local name="asuid.$CAS_FQDN" got control
  got="$(resolve_record TXT "$name")"
  control="$(resolve_record TXT "asuid.cas-preflight-nxdomain-control.$CAS_FQDN")"
  if [ -n "$control" ]; then
    DETAIL_MSG="control failed: bogus asuid resolved -> resolver is wildcarding"
    return 1
  fi
  if [ -z "$got" ]; then
    DETAIL_MSG="no TXT at $name (domain-verification record absent)"
    return 1
  fi
  if [ -n "$PREFLIGHT_EXPECTED_ASUID" ]; then
    # Each record is compared whole, with its surrounding quotes removed, so a
    # longer value that merely contains the expected id is not credited.
    local record
    while IFS= read -r record; do
      record="${record#\"}"
      record="${record%\"}"
      if [ "$record" = "$PREFLIGHT_EXPECTED_ASUID" ]; then
        DETAIL_MSG="$name TXT matches the expected verification id"
        return 0
      fi
    done <<<"$got"
    DETAIL_MSG="$name TXT does not match the expected verification id"
    return 1
  fi
  DETAIL_MSG="$name TXT present; value unvalidated (PREFLIGHT_EXPECTED_ASUID not supplied)"
  return 0
}

check_sharepoint_discovery() {
  # The expected vaults are registered (vault_load) and the served stack
  # configuration names the vault-source binding their source files use. A
  # tenant still on the filesystem binding registers its vaults just the
  # same, so the binding is compared, not assumed. Vaults are registered
  # from the database, so this check does not show that the server can
  # reach SharePoint.
  if [ "$(get_result vault_load)" != PASS ]; then
    DETAIL_MSG="skipped: depends on vault_load (the binding is compared only once the expected vaults are registered)"
    return 2
  fi
  local served asserted
  asserted="$PREFLIGHT_VAULT_SOURCE"
  [ "$asserted" = unset ] && asserted=document_store
  if ! fetch_stack_config; then
    DETAIL_MSG="stack config not readable ($STACK_CONFIG_URL returned $HTTP_CODE); the vault-source binding is unknown"
    return 1
  fi
  served="$(stack_config_vault_source_backend)"
  if [ -z "$served" ]; then
    DETAIL_MSG="stack config carries no vault_source_backend; the vault-source binding is unknown"
    return 1
  fi
  if [ "$served" != "$asserted" ]; then
    DETAIL_MSG="served vault_source_backend=$served but the tenant asserts $asserted"
    return 1
  fi
  if [ "$served" != document_store ]; then
    DETAIL_MSG="skipped: the tenant is on the $served binding, not SharePoint (vault_source_backend=$served served and asserted)"
    return 2
  fi
  DETAIL_MSG="expected vaults registered; the served vault_source_backend=document_store binding matches the tenant's; SharePoint reachability is not probed"
  return 0
}

# --------------------------------------------------------------------------- #
# Registry (order matters: vault_load precedes its downstream qualifiers)      #
# --------------------------------------------------------------------------- #
register edge_discovery check_edge_discovery \
  "OAuth discovery doc 200 unauthenticated" \
  "is itself the positive control crediting every other edge negative"
register edge_mcp_unauth check_edge_mcp_unauth \
  "/mcp 401 unauthenticated" \
  "credited only when the discovery doc returns 200 (edge live, not blanket-404)"
register edge_browser_redirect check_edge_browser_redirect \
  "a browser (Accept: text/html) is 302-redirected to the CAS app" \
  "the machine Accept must still 401 with the discovery-200 control held, proving Accept-routing not a blanket redirect"
register edge_cors_preflight check_edge_cors_preflight \
  "OPTIONS /register and /mcp answer 2xx with Access-Control-Allow-* (preflight answered before the JWT gate)" \
  "a 2xx without the CORS header, or the preflight-specific 401, is the coincidental-pass trap; credited only with the discovery-200 control held"
register edge_dcr_registration check_edge_dcr_registration \
  "POST /register returns a non-empty redirect_uris array and a resource-qualified scope (a standards MCP client completes DCR then binds the scope to SAGE)" \
  "a 2xx whose body omits redirect_uris or advertises the bare 'Sage.Access' is the coincidental-pass trap; credited only with the discovery-200 control held"
register edge_resource_identity check_edge_resource_identity \
  "the advertised resource, scopes_supported, and /register scope all carry the public SAGE base URL (RFC 9728 origin match; Entra accepts the client's RFC 8707 resource parameter)" \
  "an internal-gateway resource or api://-form scope prefix is the coincidental-pass trap (both 200 fine at the edge yet fail a standards client); credited only with the discovery-200 control held"
register edge_advertises_offline_access check_edge_advertises_offline_access \
  "scopes_supported and the /register scope both advertise offline_access (the public MCP client requests a refresh token so its session survives past the access-token lifetime)" \
  "offline_access dropped from either leg on a genuinely-live edge is the regression trap (Sage.Access stays intact so every other edge check is green); credited only with the discovery-200 control held"
register edge_advertises_grant_types check_edge_advertises_grant_types \
  "the authorization-server metadata advertises both authorization_code and client_credentials (a conformant client can reach the machine-to-machine leg, not just the interactive one)" \
  "either grant dropped from a genuinely-live edge is the regression trap (the document keeps 200ing and every other edge check stays green); credited only with the discovery-200 control held"
register edge_serves_openapi_spec check_edge_serves_openapi_spec \
  "GET /openapi.json returns 200 unauthenticated carrying SAGE's own document with its entraBearer scheme, and answers a cross-origin GET with Access-Control-Allow-Origin (an outside developer can generate a working client from the deployment alone, browser-context readers included)" \
  "a 200 that is some other document, or one declaring no security scheme, is the coincidental-pass trap; /mcp must still 401 so an open edge cannot credit it; discovery-200 credits the fetch"
register edge_mount_discovery check_edge_mount_discovery \
  "each MCP mount's 401 challenge points at its path-inserted metadata document, whose resource is the path-carrying mount URI" \
  "a bare-host resource is the coincidental-pass trap (200s fine, but serializes to a trailing-slash form Entra can neither match nor register -- AADSTS9010010); credited only with the discovery-200 control held"
register edge_advertised_resources_registered check_edge_advertised_resources_registered \
  "every resource identity the edge advertises mints a token scoped <resource>/.default (each identifier URI a client is steered to is registered in the directory)" \
  "an advertised-but-unregistered resource on a live edge is the trap: every document 200s and every app-scoped probe stays green, and only a round trip carrying the resource is refused (AADSTS500011); SKIP when the token-probe seam is unset; credited only with the discovery-200 control held"
register mcp_maint check_mcp_maint \
  "/mcp_maint 401 unauthenticated and an authenticated maintenance handshake succeeds" \
  "the unauth-401 gate credits the authed handshake (auth-gated, not a canned 200); discovery-200 credits the 401"
register mcp_admin_retired check_mcp_admin_retired \
  "retired MCP Admin transport and metadata return 404 without an OAuth challenge" \
  "live discovery and a successful canonical maintenance roundtrip reject blanket-failure coincidence"
register mcp_roundtrip check_mcp_roundtrip \
  "/mcp completes a JSON-RPC initialize + tools/list returning a well-formed result" \
  "an unknown method must come back a JSON-RPC error (requests are processed, not blanket-statused); credited only with discovery-200 held"
register edge_authn_backend check_edge_authn_backend \
  "authenticated /sage_vaults 200 with a vault-list body" \
  "a backend-shaped vault list distinguishes a real backend from a canned edge 200"
register liveness check_liveness \
  "/health 200 status=ok" \
  "store-free endpoint; credited only as process-up, not store/vault readiness"
register ocr_capability check_ocr_capability \
  "/health advertises ocr with ocrmypdf, tesseract, and ghostscript all true (the cloud image ships the OCR toolchain)" \
  "a stale image predating the ocr field, or any binary false, FAILs -- the field is the container's real find_spec/which probe, not a canned 200"
register transfer_upload_gate check_transfer_upload_gate \
  "tokenless PUT /upload answers the app's 410 transfer_token_invalid" \
  "410 (not 401/404) proves the dedicated operation + no-base policy + app token gate together"
register transfer_download_gate check_transfer_download_gate \
  "tokenless GET /download/{id} answers the app's 410 transfer_token_invalid" \
  "410 (not 401/404) proves the templated operation + no-base policy + app token gate together"
register vault_load check_vault_load \
  "/sage_vaults lists >=1 vault including the expected ids" \
  "contrast with /health-green: an empty registry after 180s fails readiness"
register retrieval_pg check_retrieval_pg \
  "catalog discover 200 with total_available (a real SQL query ran)" \
  "a deterministic probe must be rejected 4xx, proving requests are processed not blanket-statused"
register core_api_vault_reads check_core_api_vault_reads \
  "the vault-scoped read endpoints (stats, config, pending-metadata, staging-edges) each answer 200 with their own response shape" \
  "an absent-but-well-formed vault id must answer 404; an edge that 200s a vault that does not exist cannot credit any of the four reads"
register core_api_document_reads check_core_api_document_reads \
  "a document resolved from the catalog answers 200 on the document, headings, and traverse routes, each echoing the requested id" \
  "an absent-but-well-formed document id must 404 on both routes; a vault with no documents SKIPs, but a non-200 catalog probe FAILs so a broken endpoint cannot hide behind the empty-vault verdict"
register core_api_parse_filename check_core_api_parse_filename \
  "the pure-computation filename parser answers 200 with a parse result, touching no vault state" \
  "an unknown source_type must be rejected 4xx at the request boundary, proving bodies are validated rather than blanket-statused"
register postgres_major check_postgres_major \
  "live Flexible Server major equals the declared major" \
  "a non-numeric or empty probe reading fails rather than comparing two blanks; unset seam SKIPs"
register kv_wildcard_tls check_kv_wildcard_tls \
  "leaf cert SAN covers the wildcard base domain" \
  "a wrong/parked cert subject fails even though the handshake succeeds"
register wildcard_tls_expiry check_wildcard_tls_expiry \
  "the certificate each custom hostname serves expires outside PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS (default 30), with both expiries reported" \
  "each host is read separately, so one host inside the window fails though the other is far from it; an unreadable or unparseable expiry fails rather than passing as unknown"
register kv_anthropic check_kv_anthropic \
  "anthropic-api-key resolved (inferred from vault registration under the served anthropic provider)" \
  "rides vault_load not /health; SKIP if vault_load did not pass or the served provider is stub (no fetch); FAIL if the provider cannot be read or is one a cloud tenant cannot load"
register foundry_deployment check_foundry_deployment \
  "the Foundry deployment the served stack config names is provisioned with that model, keyless, and callable by SAGE's identity" \
  "SKIP unless the served provider is foundry; an unreadable, blank or differing reading FAILs rather than passing as unknown"
register bff_liveness check_bff_liveness \
  "BFF /health 200 status=ok" \
  "store-free; credited only as BFF process-up"
register bff_auth_configured check_bff_auth_configured \
  "/app/auth/login 200 with an Entra authorization_url + client_id" \
  "credited only when /app/auth/me is not 503 (auth genuinely configured)"
register bff_custom_domain_tls check_bff_custom_domain_tls \
  "cas custom domain serves a complete, trusted certificate chain (leaf + intermediate, verify 0)" \
  "a leaf-only chain with a valid SAN must FAIL -- ACA serves the env-cert PFX verbatim, so a missing intermediate fails strict clients (curl 60) though the leaf is correct"
register dns_sage_cname check_dns_sage_cname \
  "sage CNAME resolves to the expected gateway target" \
  "a bogus control name must NXDOMAIN, proving the resolver is not wildcarding"
register dns_cas_cname check_dns_cas_cname \
  "cas CNAME resolves to the expected app target" \
  "a bogus control name must NXDOMAIN, proving the resolver is not wildcarding"
register dns_asuid_txt check_dns_asuid_txt \
  "asuid TXT domain-verification record resolves" \
  "a bogus control name must NXDOMAIN; value matched against the operator-supplied token"
register sharepoint_discovery check_sharepoint_discovery \
  "expected vaults registered and served on the SharePoint document-store binding" \
  "the served vault_source_backend must be document_store and match PREFLIGHT_VAULT_SOURCE; SKIP if vault_load did not pass or the tenant asserts the filesystem binding"

# --------------------------------------------------------------------------- #
# Driver                                                                       #
# --------------------------------------------------------------------------- #
usage_and_exit() { # code [message...]
  local code="$1"
  shift || true
  if [ "$#" -gt 0 ]; then
    printf 'preflight: %s\n\n' "$*" >&2
  fi
  cat >&2 <<'EOF'
Usage: cloud-preflight.sh [--dry-run]

Post-deploy preflight probe for a CAS cloud tenant. Checks every layer
independently and prints a single pass/fail matrix; it reports, it never fixes.

Required environment:
  AUTH_TOKEN                 Entra bearer token for the SAGE audience
  SAGE_FQDN or BASE_DOMAIN   public SAGE host (sage.<BASE_DOMAIN>)

Optional: CAS_FQDN, SAGE_BASE_URL, CAS_BASE_URL, PREFLIGHT_EXPECTED_VAULTS,
PREFLIGHT_EXPECTED_ASUID, PREFLIGHT_VAULT_SOURCE, PREFLIGHT_CHECKS,
PREFLIGHT_SKIP, PREFLIGHT_RESOLVE_CMD, PREFLIGHT_TLS_PROBE_CMD,
PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS (default 30). See the header of this script for
the full reference.

A control character in PREFLIGHT_EXPECTED_VAULTS, the check lists,
PREFLIGHT_VAULT_SOURCE, PREFLIGHT_EXPECTED_ASUID, the hosts and URLs, the CNAME
suffixes, PREFLIGHT_RESOURCE_GROUP, PREFLIGHT_EXPECTED_PG_MAJOR or
PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS is refused before any check runs, as is an
expiry window that is not a whole number of days, a PREFLIGHT_CHECKS or
PREFLIGHT_SKIP entry that
names no registered check (--dry-run lists them) and a selection that leaves no
check to run.
EOF
  exit "$code"
}

# The tenant parameters refused below hold ids, lists of ids, a backend name,
# a token, hosts, URLs and host suffixes, so a value carrying a control character is
# malformed rather than exotic: none of them can contain one. It is refused
# here, before any network call, rather than left to a check -- where a newline
# splits the banner or a matrix row, is read by grep -F as a second pattern,
# makes a check id match nothing, or turns every probe into an opaque curl
# failure. AUTH_TOKEN is deliberately not among them: the refusal echoes the
# value, and a bearer token is never printed. The refusal is scoped to control
# characters alone: a space, a dot, a glob character or an empty element is
# left for the checks to compare literally.
#
# A comma-list is reported entry by entry, split exactly as its consumers split
# it, so a two-line entry reads as one; a single-valued variable is reported
# whole. Either way the value is shown %q-escaped.
refuse_control_characters_in_lists() { # var...
  local name value v bad
  for name in "$@"; do
    value="${!name:-}"
    case "$value" in
      *[[:cntrl:]]*) : ;;
      *) continue ;;
    esac
    bad=""
    local IFS=','
    set -f
    for v in $value; do
      case "$v" in
        *[[:cntrl:]]*) bad="$bad $(printf '%q' "$v")" ;;
      esac
    done
    set +f
    usage_and_exit 2 "$name carries a control character in entry(ies):$bad -- the value is malformed"
  done
}

refuse_control_characters_in_values() { # var...
  local name value
  for name in "$@"; do
    value="${!name:-}"
    case "$value" in
      *[[:cntrl:]]*)
        usage_and_exit 2 "$name carries a control character: $(printf '%q' "$value") -- the value is malformed"
        ;;
    esac
  done
}

# An allowlist naming no registered check selects nothing, and the run would
# pass on an empty matrix; a denylist entry naming nothing skips nothing while
# reading as a skip. Both are refused, naming each unknown entry. An empty
# element is no id at all, so it is skipped rather than refused.
refuse_unknown_check_ids() { # var...
  local name value v bad
  for name in "$@"; do
    value="${!name:-}"
    bad=""
    local IFS=','
    set -f
    for v in $value; do
      [ -z "$v" ] && continue
      in_csv "$v" "$(IFS=','; printf '%s' "${IDS[*]}")" || bad="$bad $(printf '%q' "$v")"
    done
    set +f
    if [ -n "$bad" ]; then
      usage_and_exit 2 "$name names no registered check:$bad -- see --dry-run for the check ids"
    fi
  done
}

do_dry_run() {
  local i
  for i in "${!IDS[@]}"; do
    printf 'CHECK %s | prediction: %s | control: %s\n' "${IDS[$i]}" "${PREDS[$i]}" "${CTRLS[$i]}"
  done
  exit 0
}

in_csv() { # needle csv
  case ",$2," in
    *",$1,"*) return 0 ;;
    *) return 1 ;;
  esac
}

is_selected() { # id
  if [ -n "$PREFLIGHT_CHECKS" ] && ! in_csv "$1" "$PREFLIGHT_CHECKS"; then
    return 1
  fi
  if [ -n "$PREFLIGHT_SKIP" ] && in_csv "$1" "$PREFLIGHT_SKIP"; then
    return 1
  fi
  return 0
}

run_check() { # id fn
  local id="$1" fn="$2" rc status
  DETAIL_MSG="(no detail)"
  HTTP_DIAG=""
  set +e
  "$fn"
  rc=$?
  set -e
  case "$rc" in
    0) status=PASS ;;
    2) status=SKIP ;;
    *) status=FAIL ;;
  esac
  # A failed transfer leaves HTTP_DIAG naming curl's decoded exit
  # reason; surface it on the FAIL line so an opaque 000 becomes a diagnosis.
  # Empty for completed transfers, including intact 4xx/5xx responses.
  if [ "$status" = FAIL ] && [ -n "$HTTP_DIAG" ]; then
    DETAIL_MSG="$DETAIL_MSG [last probe: $HTTP_DIAG]"
  fi
  set_result "$id" "$status"
  printf '%-4s %-22s %s\n' "$status" "$id" "$DETAIL_MSG"
  [ "$status" = FAIL ] && return 1
  return 0
}

# Decode and log the bearer token's iss/aud/ver claims (diagnostic only, never
# the token itself). The audience form a v2.0 access token carries -- the bare
# application-id GUID vs the api://<app-id> URI -- determines whether the APIM
# edge and the SAGE backend accept it; surfacing the observed claim shape makes
# an audience/issuer mismatch self-evident in the deploy log instead of inferred.
# Best-effort: a non-JWT token or a missing python3 degrades to "unavailable",
# never failing the preflight. The token is passed through the environment, not
# argv, so it never lands in the process table.
emit_token_claims() {
  if ! command -v python3 >/dev/null 2>&1; then
    echo "token-claims: unavailable (python3 not found)" >&2
    return 0
  fi
  local decoded
  decoded="$(_PF_DIAG_TOKEN="$AUTH_TOKEN" python3 -c '
import base64, json, os

token = os.environ.get("_PF_DIAG_TOKEN", "")
parts = token.split(".")
if len(parts) != 3:
    raise SystemExit(1)
segment = parts[1]
segment += "=" * (-len(segment) % 4)
claims = json.loads(base64.urlsafe_b64decode(segment))
print("iss=%s aud=%s ver=%s" % (claims.get("iss"), claims.get("aud"), claims.get("ver")))
' 2>/dev/null)" || true
  if [ -n "$decoded" ]; then
    echo "token-claims: $decoded" >&2
  else
    echo "token-claims: unavailable (not a decodable JWT)" >&2
  fi
}

main() {
  local fail=0 i id
  echo "=== CAS cloud preflight :: sage=$SAGE_FQDN cas=$CAS_FQDN ===" >&2
  emit_token_claims
  for i in "${!IDS[@]}"; do
    id="${IDS[$i]}"
    is_selected "$id" || continue
    if ! run_check "$id" "${FNS[$i]}"; then
      fail=1
    fi
  done
  echo "=== preflight complete (exit $fail) ===" >&2
  exit "$fail"
}

# --------------------------------------------------------------------------- #
# Entry                                                                        #
# --------------------------------------------------------------------------- #
DRY_RUN=0
case "${1:-}" in
  --dry-run) DRY_RUN=1 ;;
  -h | --help) usage_and_exit 0 ;;
  "") : ;;
  *) usage_and_exit 2 "unknown argument: $1" ;;
esac
[ "${PREFLIGHT_DRY_RUN:-0}" = 1 ] && DRY_RUN=1
if [ "$DRY_RUN" = 1 ]; then
  do_dry_run
fi

# Required-input validation (fail fast, before any network call).
[ -z "${AUTH_TOKEN:-}" ] && usage_and_exit 2 "AUTH_TOKEN is required"
if [ -z "${SAGE_FQDN:-}" ] && [ -z "${BASE_DOMAIN:-}" ]; then
  usage_and_exit 2 "SAGE_FQDN or BASE_DOMAIN is required"
fi
refuse_control_characters_in_lists PREFLIGHT_EXPECTED_VAULTS PREFLIGHT_CHECKS PREFLIGHT_SKIP
refuse_control_characters_in_values PREFLIGHT_VAULT_SOURCE PREFLIGHT_EXPECTED_ASUID \
  BASE_DOMAIN SAGE_FQDN CAS_FQDN SAGE_BASE_URL CAS_BASE_URL \
  PREFLIGHT_RESOURCE_GROUP PREFLIGHT_EXPECTED_PG_MAJOR PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS \
  EXPECTED_SAGE_CNAME_SUFFIX EXPECTED_CAS_CNAME_SUFFIX
refuse_unknown_check_ids PREFLIGHT_CHECKS PREFLIGHT_SKIP

# Derive endpoints and apply tenant-parameter / seam defaults.
BASE_DOMAIN="${BASE_DOMAIN:-}"
SAGE_FQDN="${SAGE_FQDN:-sage.$BASE_DOMAIN}"
# The base domain is derived before it seeds the CAS host, so a caller supplying
# only SAGE_FQDN gets cas.<that domain>.
[ -z "$BASE_DOMAIN" ] && BASE_DOMAIN="${SAGE_FQDN#*.}"
CAS_FQDN="${CAS_FQDN:-cas.$BASE_DOMAIN}"
SAGE_BASE_URL="${SAGE_BASE_URL:-https://$SAGE_FQDN}"
STACK_CONFIG_URL="$SAGE_BASE_URL/sage_vaults/maintenance/stack-config"
CAS_BASE_URL="${CAS_BASE_URL:-https://$CAS_FQDN}"
PREFLIGHT_EXPECTED_VAULTS="${PREFLIGHT_EXPECTED_VAULTS:-}"
PREFLIGHT_EXPECTED_ASUID="${PREFLIGHT_EXPECTED_ASUID:-}"
PREFLIGHT_VAULT_SOURCE="${PREFLIGHT_VAULT_SOURCE:-unset}"
PREFLIGHT_CHECKS="${PREFLIGHT_CHECKS:-}"
PREFLIGHT_SKIP="${PREFLIGHT_SKIP:-}"
PREFLIGHT_RESOLVE_CMD="${PREFLIGHT_RESOLVE_CMD:-dig +short}"
PREFLIGHT_TLS_PROBE_CMD="${PREFLIGHT_TLS_PROBE_CMD:-default_tls_probe}"
PREFLIGHT_TLS_CHAIN_PROBE_CMD="${PREFLIGHT_TLS_CHAIN_PROBE_CMD:-default_tls_chain_probe}"
PREFLIGHT_TLS_EXPIRY_PROBE_CMD="${PREFLIGHT_TLS_EXPIRY_PROBE_CMD:-default_tls_expiry_probe}"
PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS="${PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS:-30}"
case "$PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS" in
  *[!0-9]*)
    usage_and_exit 2 "PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS must be a non-negative whole number of days, not '$PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS'"
    ;;
esac
PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS=$((10#$PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS))
PREFLIGHT_CURL_CMD="${PREFLIGHT_CURL_CMD:-curl}"
PREFLIGHT_MCP_PROBE_CMD="${PREFLIGHT_MCP_PROBE_CMD:-python3 $SCRIPT_DIR/mcp_preflight_probe.py}"
PREFLIGHT_RESOURCE_TOKEN_PROBE_CMD="${PREFLIGHT_RESOURCE_TOKEN_PROBE_CMD:-}"
PREFLIGHT_POSTGRES_VERSION_PROBE_CMD="${PREFLIGHT_POSTGRES_VERSION_PROBE_CMD:-}"
PREFLIGHT_FOUNDRY_PROBE_CMD="${PREFLIGHT_FOUNDRY_PROBE_CMD:-}"
PREFLIGHT_SAGE_IDENTITY="${PREFLIGHT_SAGE_IDENTITY:-}"
PREFLIGHT_EXPECTED_PG_MAJOR="${PREFLIGHT_EXPECTED_PG_MAJOR:-}"
PREFLIGHT_RESOURCE_GROUP="${PREFLIGHT_RESOURCE_GROUP:-}"
PREFLIGHT_SLEEP_CMD="${PREFLIGHT_SLEEP_CMD:-sleep}"
PREFLIGHT_WARMUP_MAX_ATTEMPTS="${PREFLIGHT_WARMUP_MAX_ATTEMPTS:-36}"
PREFLIGHT_WARMUP_INTERVAL_SECONDS="${PREFLIGHT_WARMUP_INTERVAL_SECONDS:-5}"
EXPECTED_SAGE_CNAME_SUFFIX="${EXPECTED_SAGE_CNAME_SUFFIX:-azure-api.net}"
EXPECTED_CAS_CNAME_SUFFIX="${EXPECTED_CAS_CNAME_SUFFIX:-azurecontainerapps.io}"

# A selection that leaves no check to run would pass on an empty matrix: an
# allowlist of empty elements, or a denylist covering the whole allowlist.
selected=0
for i in "${!IDS[@]}"; do
  is_selected "${IDS[$i]}" && selected=$((selected + 1))
done
if [ "$selected" -eq 0 ]; then
  usage_and_exit 2 "PREFLIGHT_CHECKS and PREFLIGHT_SKIP together select no check -- the run would pass on an empty matrix"
fi

WORKDIR="$(mktemp -d 2>/dev/null || mktemp -d -t cas-preflight)"
trap 'rm -rf "$WORKDIR"' EXIT

main
