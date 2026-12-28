#!/usr/bin/env bash
# Report the state of a Foundry model deployment and whether one identity may
# call it:
#
#   foundry-probe.sh <resource-group> <foundry-resource> <deployment> <identity>
#
# Prints one line, `<state>|<model>|<local-auth>|<grants>`:
#
#   state       the deployment's provisioning state, e.g. Succeeded
#   model       the model it serves
#   local-auth  `disabled` when key sign-in is off on the resource, else `enabled`
#   grants      how many Cognitive Services User assignments the named managed
#               identity holds on the resource itself
#
# Azure's assignment listing can briefly omit a grant that exists, so a zero is
# read again, FOUNDRY_PROBE_ATTEMPTS times in all (default 6), waiting
# FOUNDRY_PROBE_DELAY seconds between reads (default 10).
#
# Exits non-zero, printing nothing to stdout, when any of it cannot be read.
# Control-plane reads only, under an authenticated az session: no token for the
# model is requested and nothing is generated or billed.
#
# Targets bash 3.2 (the stock macOS interpreter).
#
# Governed by CAS-ADR-042 (deployment profiles).
set -euo pipefail

if [ "$#" -ne 4 ] || [ -z "$1" ] || [ -z "$2" ] || [ -z "$3" ] || [ -z "$4" ]; then
  echo "usage: foundry-probe.sh <resource-group> <foundry-resource> <deployment> <identity>" >&2
  exit 2
fi

principal="$(az identity show --resource-group "$1" --name "$4" \
  --query principalId --output tsv)"
account="$(az cognitiveservices account show --resource-group "$1" --name "$2" \
  --query "join('|', [id, to_string(properties.disableLocalAuth)])" --output tsv)"
deployment="$(az cognitiveservices account deployment show --resource-group "$1" --name "$2" \
  --deployment-name "$3" \
  --query "join('|', [properties.provisioningState, properties.model.name])" --output tsv)"
scope="${account%%|*}"
if [ -z "$principal" ] || [ -z "$scope" ] || [ -z "$deployment" ]; then
  echo "the identity, the Foundry resource or its deployment could not be read" >&2
  exit 1
fi

attempt=1
while :; do
  grants="$(az role assignment list --scope "$scope" --role "Cognitive Services User" \
    --fill-principal-name false \
    --query "length([?principalId=='$principal'])" --output tsv)"
  if [ "$grants" != 0 ] || [ "$attempt" -ge "${FOUNDRY_PROBE_ATTEMPTS:-6}" ]; then
    break
  fi
  attempt=$((attempt + 1))
  sleep "${FOUNDRY_PROBE_DELAY:-10}"
done

local_auth=enabled
[ "${account#*|}" != "true" ] || local_auth=disabled
printf '%s|%s|%s\n' "$deployment" "$local_auth" "$grants"
