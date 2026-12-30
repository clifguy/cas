# Security policy

## Reporting a vulnerability

Please report suspected vulnerabilities privately through GitHub's private
vulnerability reporting: the **Report a vulnerability** button on this
repository's **Security** tab.
Do not open a public issue, pull request, or discussion for a suspected
vulnerability.

A useful report includes:

- the component affected (the SAGE Core API, the MCP surfaces, the CAS
  Application or its backend, the container images, or the deployment
  templates under `infra/`);
- the version or commit you tested against;
- steps to reproduce, and what an attacker gains.

Fixes are developed in the advisory's private fork and published together
with the advisory once released.

## Supported versions

Only the latest release on the default branch receives security fixes. There
are no maintained release branches.

## Scope

In scope: code, configuration, workflows and deployment templates in this
repository.

Out of scope: vulnerabilities in third-party dependencies that are already
publicly disclosed (report those upstream; this repository tracks them through
Dependabot and the dependency audits in CI), and findings that require an
already-compromised host or administrator credentials.

## Reviewing scanner exceptions

The CAS repository owner reviews each recorded exception by its UTC due date
or when its stated revisit condition occurs, whichever comes first. The
offline review gate rejects overdue records starting the following UTC day.
It runs in required CI and the weekly Security workflow. Checkov and
Dependabot continue to use their committed acceptances until the repository
owner explicitly renews or retires them. Trivy applies its native expiry.

- **Checkov.** Match each entry in [the review file](infra/checkov-exception-reviews.yml)
  to the exact file, resource and check ID in [the native baseline](infra/checkov-baseline.json).
  When retiring an exception, remove both entries and run the ARM scan again.
- **Dependabot.** Update [the triage allowlist](.github/dependabot-triage-allowlist.yml)
  for the exact advisory, ecosystem, package and manifest path. Retire the
  entry when the package no longer needs the deferral. A changed identity
  needs a new decision reference. Triage automatically
  excludes alerts without a published fix.
- **pip-audit.** An accepted advisory is an `--ignore-vuln` flag in the
  `dependency-audit` job of [the Dependency audit workflow](.github/workflows/dependency-audit.yml),
  with its reason in the job comment. [Its test](tests/infra/test_dependency_audit_exceptions.py)
  records the last affected version, `reviewed_on` and `review_due`, and fails
  in required CI once `uv.lock` moves past that version or the review is
  overdue. Retire the flag, the reason and the record together.
- **Trivy.** Use the [native ignore file](.trivyignore.yaml) for the
  vulnerability ID, `statement` and `expired_at`, with the `owner`,
  `reviewed_on` and Git `decision_ref`. Write the expiry as an unquoted
  YAML date, for example `expired_at: 2027-03-12`. Trivy can stop suppressing
  on that date even though the review remains timely through the UTC day.
  Retire the entry once the image scan can pass without it.

To renew a Checkov or Dependabot decision, reassess the exact scope and current
exposure, record the rationale, owner and next revisit condition, update the
Git decision reference, and set `reviewed_on` and a new `review_due` within
90 days. Renew Trivy entries by updating the native rationale and setting
`expired_at` within 90 days of the new `reviewed_on`, along with the owner
and decision reference. Renew a pip-audit entry by rechecking for a fixed
release and the exposure, then updating both dates in its test. For an offline check, run
`.venv/bin/python -m scripts.check_scanner_exception_reviews`. Pass
`--today YYYY-MM-DD` to test a specific UTC date.
