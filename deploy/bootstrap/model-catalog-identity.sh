#!/usr/bin/env bash
# Create the identity the scheduled abstraction-model check signs in as, able to
# read Azure's model catalog and nothing else in this subscription. This is the
# executable substance of "The check's identity" in
# docs/process/azure-deployment.md.
#
# It creates, or verifies when they exist:
#
#   an Entra application and its service principal;
#   a custom role holding the single catalog-read action;
#   that role's assignment at subscription scope, where the catalog is read;
#   one federated credential, for this repository's `model-catalog` GitHub
#   environment, so no secret is stored.
#
# Everything that exists is checked before anything is written, and the
# credential, which is what lets GitHub sign in, is written last. It refuses an
# application that carries any other federated credential, a client secret or
# certificate, or any other role assignment that applies to this subscription,
# and a role whose actions were changed by hand. It does not look at other
# subscriptions, directory roles, group memberships or API permissions.
#
# Safe to re-run. Runs under the operator's own rights.
#
# Inputs: SUBSCRIPTION_ID and REPO (<owner>/<repo>). Prints the client id last.
set -euo pipefail

: "${SUBSCRIPTION_ID:?set SUBSCRIPTION_ID}"
: "${REPO:?set REPO to <owner>/<repo>}"

APP_NAME="cas-model-catalog-reader"
CREDENTIAL_NAME="github-environment-model-catalog"
SUBJECT="repo:${REPO}:environment:model-catalog"
ISSUER="https://token.actions.githubusercontent.com"
AUDIENCE="api://AzureADTokenExchange"
SCOPE="/subscriptions/${SUBSCRIPTION_ID}"
ROLE="CAS model catalog reader (${SUBSCRIPTION_ID})"
ACTION="Microsoft.CognitiveServices/locations/models/read"

# New directory objects and roles take a moment to become visible, and a listing
# can briefly omit one that exists.
ATTEMPTS=6
DELAY="${MODEL_CATALOG_RETRY_DELAY:-10}"

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

# Runs "$@" until it prints something, for listings that lag.
wait_for() {
  local out attempt=1
  while :; do
    out="$("$@")" || return 1
    if [ -n "$out" ]; then
      printf '%s\n' "$out"
      return 0
    fi
    [ "$attempt" -lt "$ATTEMPTS" ] || return 0
    attempt=$((attempt + 1))
    sleep "$DELAY"
  done
}

# --- Reads ---

credentials() {
  az ad app federated-credential list --id "$APP_ID" \
    --query "[].join('|', [subject || '', issuer || '', join(',', audiences || \`[]\`)])" -o tsv
}

role_id() {
  az role definition list --custom-role-only true --name "$ROLE" --scope "$SCOPE" \
    --query "[0].id" -o tsv
}

# The whole grant, since a role can be widened through any part of it.
role_shape() {
  az role definition list --custom-role-only true --name "$ROLE" --scope "$SCOPE" \
    --query "[].join('|', [to_string(length(permissions)), \
join(',', permissions[0].actions), join(',', permissions[0].notActions), \
join(',', permissions[0].dataActions), join(',', permissions[0].notDataActions), \
join(',', assignableScopes)])" -o tsv
}

# Lists by object id, so it needs no directory lookup of a new principal. A role
# whose name Azure has not resolved is shown by its definition id instead.
assignments() {
  az role assignment list --all --subscription "$SUBSCRIPTION_ID" \
    --query "[?principalId=='${PRINCIPAL_ID}'].join('|', [roleDefinitionName || roleDefinitionId, scope])" -o tsv
}

# What the identity holds, read again while the listing is empty or names a role
# only by id. The last answer is returned as it stands, so a role that never
# resolves is refused rather than taken for nothing held.
held_assignments() {
  local rows attempt=1
  while :; do
    rows="$(assignments)" || return 1
    if { [ -n "$rows" ] && ! printf '%s\n' "$rows" | grep -q '^/'; } || [ "$attempt" -ge "$ATTEMPTS" ]; then
      printf '%s' "$rows"
      return 0
    fi
    attempt=$((attempt + 1))
    sleep "$DELAY"
  done
}

check_role_shape() {
  local shape expected="1|${ACTION}||||${SCOPE}"
  shape="$(wait_for role_shape)"
  [ "$shape" = "$expected" ] || fail "role '$ROLE' is [$shape], expected [$expected]"
}

# --- Check whatever exists, before writing anything ---

APP_ID=""
PRINCIPAL_ID=""
existing_credentials=""
held=""

apps="$(az ad app list --filter "displayName eq '${APP_NAME}'" --query "[].appId" -o tsv)"
case "$(printf '%s' "$apps" | grep -c .)" in
  0) ;;
  1) APP_ID="$apps" ;;
  *) fail "more than one application is named '$APP_NAME'; remove the extra one and re-run" ;;
esac

if [ -n "$APP_ID" ]; then
  secrets="$(az ad app show --id "$APP_ID" \
    --query "length([passwordCredentials, keyCredentials][])" -o tsv)"
  [ "$secrets" = "0" ] || fail "the application carries a client secret or certificate; remove it"
  existing_credentials="$(credentials)"
  if [ -n "$existing_credentials" ] && [ "$existing_credentials" != "${SUBJECT}|${ISSUER}|${AUDIENCE}" ]; then
    fail "the application's federated credentials are [$existing_credentials], expected only [${SUBJECT}|${ISSUER}|${AUDIENCE}]"
  fi
  PRINCIPAL_ID="$(az ad sp list --filter "appId eq '${APP_ID}'" --query "[0].id" -o tsv)"
fi

if [ -n "$PRINCIPAL_ID" ]; then
  secrets="$(az ad sp show --id "$PRINCIPAL_ID" \
    --query "length([passwordCredentials, keyCredentials][])" -o tsv)"
  [ "$secrets" = "0" ] || fail "the service principal carries a client secret or certificate; remove it"
  held="$(held_assignments)"
  if [ -n "$held" ] && [ "$held" != "${ROLE}|${SCOPE}" ]; then
    fail "the identity holds [$held], expected only [${ROLE}|${SCOPE}]"
  fi
fi

ROLE_ID="$(role_id)"
[ -z "$ROLE_ID" ] || check_role_shape

# --- Create what is missing ---

if [ -z "$APP_ID" ]; then
  APP_ID="$(az ad app create --display-name "$APP_NAME" --query appId -o tsv)"
  [ -n "$APP_ID" ] || fail "creating the application returned no client id"
  echo "created application: $APP_NAME"
fi

if [ -z "$PRINCIPAL_ID" ]; then
  attempt=1
  until PRINCIPAL_ID="$(az ad sp create --id "$APP_ID" --query id -o tsv)" && [ -n "$PRINCIPAL_ID" ]; do
    [ "$attempt" -lt "$ATTEMPTS" ] || fail "the service principal could not be created; re-run in a minute"
    attempt=$((attempt + 1))
    sleep "$DELAY"
  done
  echo "created service principal"
fi

if [ -z "$ROLE_ID" ]; then
  if ! err="$(az role definition create --output none --role-definition "{
    \"Name\": \"${ROLE}\",
    \"Description\": \"Reads the regional model catalog and nothing else.\",
    \"Actions\": [\"${ACTION}\"],
    \"NotActions\": [],
    \"AssignableScopes\": [\"${SCOPE}\"]
  }" 2>&1)"; then
    # A name collision means the role exists but was not listed; it is resolved
    # and checked below like any other existing role.
    case "$err" in
      *RoleDefinitionWithSameNameExists*) echo "role '$ROLE' exists though it was not listed" >&2 ;;
      *) fail "$err" ;;
    esac
  else
    echo "created role: $ROLE"
  fi
  ROLE_ID="$(wait_for role_id)"
  [ -n "$ROLE_ID" ] || fail "the role is not listed yet; re-run in a minute"
  check_role_shape
fi

if [ -z "$held" ]; then
  attempt=1
  until az role assignment create --assignee-object-id "$PRINCIPAL_ID" \
    --assignee-principal-type ServicePrincipal --role "$ROLE_ID" --scope "$SCOPE" --output none; do
    [ "$attempt" -lt "$ATTEMPTS" ] || fail "the role could not be assigned; re-run in a minute"
    attempt=$((attempt + 1))
    sleep "$DELAY"
  done
  echo "granted: $ROLE at $SCOPE"
  held="$(held_assignments)"
  [ "$held" = "${ROLE}|${SCOPE}" ] ||
    fail "the identity holds [$held], expected only [${ROLE}|${SCOPE}]"
fi

if [ -z "$existing_credentials" ]; then
  az ad app federated-credential create --id "$APP_ID" --parameters "{
    \"name\": \"${CREDENTIAL_NAME}\",
    \"issuer\": \"${ISSUER}\",
    \"subject\": \"${SUBJECT}\",
    \"audiences\": [\"${AUDIENCE}\"]
  }" --output none
  echo "created federated credential: $SUBJECT"
fi

echo "client id: $APP_ID"
