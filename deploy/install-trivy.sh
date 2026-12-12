#!/usr/bin/env bash
set -euo pipefail
read -r TRIVY_VERSION TRIVY_SHA256 < <(python3 deploy/release_images.py scanner)
url="https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-64bit.tar.gz"
curl -sSfL "$url" -o "${RUNNER_TEMP}/trivy.tar.gz"
echo "${TRIVY_SHA256}  ${RUNNER_TEMP}/trivy.tar.gz" | sha256sum -c -
mkdir -p "${RUNNER_TEMP}/trivy"
tar -xzf "${RUNNER_TEMP}/trivy.tar.gz" -C "${RUNNER_TEMP}/trivy" trivy
