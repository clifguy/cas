# Edge vocabulary in 3.12

This supplement records the effect of the 3.12 release on existing vaults
and on operators returning to the preceding build. The published tag and
[release history](../fs/manifest.json) remain unchanged.

## What changed for callers

Before the conversion, every vault accepted `covers`, `bundles_with` and
`instantiated_from`. The owner approved this one withdrawal
without prior deprecation or 30 days' notice. This decision created no
general exemption from the deprecation policy.
A vault kept each name it used in a stored edge, a staged candidate or
its configuration. Operators could also explicitly request a definition
during conversion. Other vaults must declare the name before accepting it.

Use [discovery](edge-vocabulary.md) in the target vault before choosing
a type. An application that used to assume `covers` was always available
must now check for it. The built-in filename rule makes no suggestion
when that type is absent or retired.

## Returning to the preceding build

Rolling back the application images leaves converted data in place.
The following limits applied to the build immediately preceding 3.12.
They are additional to the deployment's recovery and compatibility checks.

| Limit | Operator action |
| --- | --- |
| The old build may try to write an optional type that the vault lacks. Batch ingest can retain the files but lose a `covers` suggestion. | While the new build still serves, check each vault and provide every optional definition needed by the old build, with its original policy and write availability. |
| The old staging confirmation omits the policy required by the converted database. | Leave candidates pending until a compatible build serves the vault. |
| The old build reads legacy configuration. Changes in Postgres do not propagate to that configuration or vice versa. | Capture the current configuration before switching, reconcile the legacy declarations and reapply intervening edits through `update_vault_config` on return. |

Do not switch if the preceding build cannot read the current types or if
the necessary legacy declarations are unavailable. Follow the applicable
[deployment procedure](../process/azure-deployment.md) for recovery
eligibility and verification. This historical record does not establish
that a particular release is still eligible for rollback.
