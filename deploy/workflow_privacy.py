"""Keep tenant details out of public workflow logs.

A GitHub workflow log for a public repository is public. The runner hides a
setting stored as a secret, and never one stored as a variable, so every setting
that identifies a tenant is a secret. This module holds the list and covers what
the runner does not:

  protect                        Before the Azure sign-in: refuse a blank setting,
                                 and hide the parts that secrets are made of.
  hide-identity                  After the Azure sign-in: hide the signed-in
                                 identity's object id, which refusals name.
  run --output FILE -- COMMAND   Keep a command's output in FILE, and show its
                                 error text with identifiers replaced.
  scan --values FILE PATH...     Search downloaded logs for the real values,
                                 reporting setting names and counts only.

Standard library only: it runs before any dependency is installed.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
import zlib
from collections.abc import Iterator, Mapping
from pathlib import Path
from urllib.parse import quote

# Settings that identify a tenant. Each is an environment secret.
IDENTIFYING = (
    "AZURE_CLIENT_ID",
    "AZURE_TENANT_ID",
    "AZURE_SUBSCRIPTION_ID",
    "ACR_LOGIN_SERVER",
    "RESOURCE_GROUP_NAME",
    "SAGE_AUDIENCE",
    "PUBLISHER_EMAIL",
    "BFF_OIDC_CLIENT_ID",
    "MCP_CLIENT_ID",
    "BASE_DOMAIN",
    "POSTGRES_AAD_ADMIN_OBJECT_ID",
    "POSTGRES_AAD_ADMIN_PRINCIPAL_NAME",
    "SHAREPOINT_SITE_ID",
    "SHAREPOINT_DRIVE_ID",
    "FOUNDRY_ORGANIZATION_NAME",
    "PREFLIGHT_EXPECTED_VAULTS",
)
# Generic settings stay variables. Many are short, and hiding a value such as
# "40" would also blank those characters wherever else they occur.
REQUIRED_VARIABLES = (
    "ENVIRONMENT_NAME",
    "LOCATION",
    "POSTGRES_GENERATION",
    "PREFLIGHT_VAULT_SOURCE",
)
VARIABLES = {
    *REQUIRED_VARIABLES,
    "ABSTRACTION_PROVIDER",
    "FOUNDRY_CAPACITY",
    "FOUNDRY_COUNTRY_CODE",
    "FOUNDRY_INDUSTRY",
    "PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS",
    "SETTINGS_LEFT_BLANK",
}
# Settings a tenant can run without, once SETTINGS_LEFT_BLANK names them. A
# missing secret arrives blank, so a blank nobody declared is a mistake.
OPTIONAL = {
    "MCP_CLIENT_ID",
    "POSTGRES_AAD_ADMIN_OBJECT_ID",
    "POSTGRES_AAD_ADMIN_PRINCIPAL_NAME",
    "POSTGRES_GENERATION",
    "SHAREPOINT_SITE_ID",
    "SHAREPOINT_DRIVE_ID",
    "FOUNDRY_ORGANIZATION_NAME",
    "PREFLIGHT_EXPECTED_VAULTS",
    "PREFLIGHT_VAULT_SOURCE",
}
# Free text an operator types into a maintenance dispatch.
REQUEST_FIELDS = ("vault_id", "target", "target_extra", "confirm", "confirm_length", "reason")

# Recovery reads this line, followed by 64 hexadecimal digits, from an earlier log.
EVIDENCE_LINE = "Recovery evidence commitment "
GUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"


def damages_evidence(value: str) -> bool:
    """Whether hiding ``value`` could blank part of the line recovery reads."""
    return value in EVIDENCE_LINE or bool(re.fullmatch(r"[0-9a-fA-F]{1,7}", value))


def parts(name: str, value: str) -> set[str]:
    """The pieces of a setting that can appear in a log without the whole."""
    found = set(re.findall(GUID, value))
    if name in ("PREFLIGHT_EXPECTED_VAULTS", "SHAREPOINT_SITE_ID"):
        found |= {piece.strip() for piece in value.split(",")}
    if name == "ACR_LOGIN_SERVER":
        registry = value.split(".")[0]
        found.add(registry)
        # The template names every globally unique resource with the same suffix.
        unique = re.fullmatch(r"acr([a-z0-9]{13})", registry)
        if unique:
            found.add(unique[1])
    return found - {"", value}


def tenant_values(env: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Whole settings and their parts, each value mapped to its setting's name."""
    whole = {env[n].strip(): n for n in IDENTIFYING if env.get(n, "").strip()}
    pieces = {piece: name for value, name in whole.items() for piece in parts(name, value)}
    if env.get("ENVIRONMENT_NAME", "").strip():
        pieces["-" + env["ENVIRONMENT_NAME"].strip()] = "ENVIRONMENT_NAME"
    return whole, pieces


def request_values(env: Mapping[str, str]) -> dict[str, str]:
    """The operator's free text, for a run that carries a maintenance request."""
    path = env.get("GITHUB_EVENT_PATH")
    if not path or not Path(path).is_file():
        return {}
    inputs = json.loads(Path(path).read_text()).get("inputs") or {}
    if "vault_id" not in inputs:
        return {}
    return {
        line.strip(): field
        for field in REQUEST_FIELDS
        for line in str(inputs.get(field) or "").splitlines()
        if len(line.strip()) > 3 or (field == "vault_id" and line.strip())
    }


def setting_problems(env: Mapping[str, str]) -> list[str]:
    known = [n for n in (*IDENTIFYING, *REQUIRED_VARIABLES) if n in env]
    if not any(n in IDENTIFYING for n in known):
        return ["no tenant setting reached this step"]
    listed = {n.strip() for n in env.get("SETTINGS_LEFT_BLANK", "").split(",")} - {""}
    problems = [f"SETTINGS_LEFT_BLANK cannot name {n}" for n in sorted(listed - OPTIONAL)]
    problems += [f"{n} is blank" for n in known if not env[n].strip() and n not in listed]
    if env.get("ABSTRACTION_PROVIDER") == "foundry" and not env.get(
        "FOUNDRY_ORGANIZATION_NAME", "unchecked"
    ):
        problems.append("ABSTRACTION_PROVIDER is foundry but FOUNDRY_ORGANIZATION_NAME is blank")
    problems += [
        f"{name} is too short or too ordinary to hide without damaging release evidence"
        for value, name in tenant_values(env)[0].items()
        if damages_evidence(value)
    ]
    return problems


def protect(env: Mapping[str, str]) -> int:
    problems = setting_problems(env)
    if problems:
        for problem in problems:
            print(f"::error title=Tenant settings::{problem}", file=sys.stderr)
        return 1
    whole, pieces = tenant_values(env)
    hidden = {**request_values(env), **pieces, **whole}
    for value, name in hidden.items():
        if damages_evidence(value):
            # Nothing prints these parts; hiding one could break recovery instead.
            print(f"::notice title=Tenant settings::part of {name} is too short to hide")
        else:
            escaped = value.replace("%", "%25")
            print(f"::add-mask::{escaped}")
    print("Tenant settings are present and hidden.")
    return 0


def hide_identity(env: Mapping[str, str]) -> int:
    """Hide the object id of the identity this job signed in with.

    Azure names it when it refuses a call, and no setting holds it, so it is read
    from the sign-in's own token. The same token request serves an identity that
    can list no subscription.
    """
    try:
        token = subprocess.run(  # noqa: S603 - fixed argv
            ["az", "account", "get-access-token"]  # noqa: S607 - the runner's CLI
            + ["--resource", "https://management.azure.com/"]
            + ["--query", "accessToken", "--output", "tsv"],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        ).stdout.strip()
        claims = token.split(".")[1]
        claims += "=" * (-len(claims) % 4)
        identity = json.loads(base64.urlsafe_b64decode(claims))["oid"]
        if not re.fullmatch(GUID, identity):
            raise ValueError
    except subprocess.CalledProcessError as error:
        sys.stderr.write(redact(error.stderr or "", env))
        print("::error title=Azure sign-in::the identity could not be read", file=sys.stderr)
        return 1
    except (subprocess.TimeoutExpired, OSError, ValueError, LookupError, TypeError):
        print("::error title=Azure sign-in::the identity could not be read", file=sys.stderr)
        return 1
    print(f"::add-mask::{identity}")
    print("The signed-in identity is hidden.")
    return 0


def redact(text: str, env: Mapping[str, str]) -> str:
    """Error text with identifiers replaced; codes, messages and lines remain."""
    text = re.sub(
        r"(?i)\b(InstrumentationKey|AccountKey|SharedAccessKey)=[^\s\"']+", r"\1=***", text
    )

    def resource(match: re.Match[str]) -> str:
        kind = re.search(r"/providers/([\w.]+/\w+)", match[0])
        return f"[{kind[1] if kind else 'resource'}]"

    text = re.sub(r"/subscriptions/[^\s\"',;)]+", resource, text)
    text = re.sub(r"https?://(?!aka\.ms/|learn\.microsoft\.com/)[^\s\"',;)]+", "[url]", text)
    text = re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "[email]", text)
    text = re.sub(
        r"(?i)[\w.-]+\.(?:azurecr\.io|azure\.com|azure\.net|azure-api\.net|windows\.net"
        r"|azurecontainerapps\.io|sharepoint\.com|onmicrosoft\.com)\b",
        "[host]",
        text,
    )
    text = re.sub(GUID, "[id]", text)
    environment = env.get("ENVIRONMENT_NAME", "").strip()
    if environment:
        text = re.sub(rf"[\w-]*-{re.escape(environment)}(?![A-Za-z0-9_])[\w-]*", "[name]", text)
    whole, pieces = tenant_values(env)
    for value in sorted({*whole, *pieces}, key=len, reverse=True):
        if not damages_evidence(value):
            text = re.sub(re.escape(value), "***", text, flags=re.I)
    return text


def run(output: Path, command: list[str], env: Mapping[str, str]) -> int:
    with os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
        os.fchmod(out.fileno(), 0o600)
        try:
            result = subprocess.run(  # noqa: S603 - the caller's own argv, no shell
                command, stdout=out, stderr=subprocess.PIPE, check=False
            )
        except OSError as error:
            print(f"cannot run {command[0]}: {error.strerror}", file=sys.stderr)
            return 127
    sys.stderr.write(redact(result.stderr.decode(errors="replace"), env))
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


class UnreadableArchive(Exception):
    """An archive that could not be searched, named by its file."""


def texts(path: Path) -> Iterator[str]:
    """Every file under ``path``, names included, opening zip archives."""
    for file in sorted(path.rglob("*")) if path.is_dir() else [path]:
        # A download that failed part way, or saved an error reply, is not a log.
        if zipfile.is_zipfile(file) or file.suffix == ".zip":
            try:
                with zipfile.ZipFile(file) as archive:
                    entries = [
                        (entry.filename, archive.read(entry))
                        for entry in archive.infolist()
                        if not entry.is_dir()
                    ]
            except (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError) as error:
                raise UnreadableArchive(file.name) from error
            for name, content in entries:
                yield name + "\n" + content.decode(errors="replace")
        elif file.is_file():
            yield file.name + "\n" + file.read_text(errors="replace")


def searched(name: str, given: list[str]) -> list[str]:
    """What to search for: each value and the parts of it that can appear alone."""
    if name == "PREFLIGHT_EXPECTED_VAULTS":
        # The setting holds one comma-separated string; no log shows it whole.
        vaults = [piece.strip() for value in given for piece in value.split(",")]
        return list(dict.fromkeys(filter(None, vaults)))
    found = [v for value in given for v in (value, *sorted(parts(name, value)))]
    return list(dict.fromkeys(filter(None, found)))


def count(value: str, text: str, word: bool) -> int:
    """Occurrences in the forms a log uses: plain, in JSON, and in a URL."""
    forms = {value, json.dumps(value)[1:-1], quote(value, safe="")}
    edge = r"[A-Za-z0-9_]"
    return sum(
        len(
            re.findall(
                rf"(?<!{edge}){re.escape(f)}(?!{edge})" if word else re.escape(f), text, re.I
            )
        )
        for f in forms
    )


def ordinary_word(value: str) -> bool:
    """Whether this repository already uses ``value`` as a word."""
    found = subprocess.run(  # noqa: S603 - fixed argv
        ["git", "grep", "-qiwF", "-e", value],  # noqa: S607
        cwd=Path(__file__).resolve().parents[1],
        check=False,
    )
    return found.returncode == 0


def tally(values: dict[str, list[str]], paths: list[Path]) -> tuple[dict[str, int], int]:
    """Matches for each value, keyed by setting and position, and files read."""
    totals: dict[str, int] = {}
    files = 0
    for path in paths:
        for text in texts(path):
            files += 1
            for name, entries in values.items():
                for position, value in enumerate(entries, 1):
                    key = f"{name}[{position}]"
                    word = name == "PREFLIGHT_EXPECTED_VAULTS" or len(value) < 6
                    totals[key] = totals.get(key, 0) + count(value, text, word)
    return totals, files


def scan(values_path: Path, paths: list[Path]) -> int:
    if values_path.stat().st_mode & 0o077:
        print("the values file must be readable only by its owner", file=sys.stderr)
        return 2
    loaded = json.loads(values_path.read_text())
    # A value copied from a command often ends in a newline that no log repeats.
    given = {
        name: [str(value).strip() for value in (raw if isinstance(raw, list) else [raw])]
        for name, raw in loaded.items()
    }
    # A secret cannot be read back, so a gap here is an easy mistake, and a clean
    # result would say nothing about that setting.
    blank = [n for n, raw in given.items() if not raw or not all(raw)]
    if blank:
        for name in blank:
            print(f"{name} has no value; add it, or remove the name", file=sys.stderr)
        return 2
    values = {name: searched(name, raw) for name, raw in given.items()}
    expected = {f"{n}[{i}]" for n, entries in values.items() for i, _ in enumerate(entries, 1)}
    missing = [str(path) for path in paths if not path.exists()]
    if missing or not expected:
        print("nothing to scan for, or a path does not exist", file=sys.stderr)
        return 2

    # A clean result means nothing unless the same search finds a planted value.
    with tempfile.TemporaryDirectory() as folder:
        for name, entries in values.items():
            for position, value in enumerate(entries, 1):
                Path(folder, f"{name}-{position}").write_text(f"planted {value} here\n")
        control, _ = tally(values, [Path(folder)])
    if {key for key, total in control.items() if total} != expected:
        print("control failed: the scan did not find a planted value", file=sys.stderr)
        return 2
    print(f"control passed: {len(expected)} planted values found")

    try:
        totals, files = tally(values, paths)
    except UnreadableArchive as error:
        print(f"cannot read the archive {error}", file=sys.stderr)
        return 2
    if not files:
        print("no files to scan", file=sys.stderr)
        return 2
    vaults = values.get("PREFLIGHT_EXPECTED_VAULTS", [])
    manual = {
        f"PREFLIGHT_EXPECTED_VAULTS[{i}]" for i, v in enumerate(vaults, 1) if ordinary_word(v)
    }
    leaked = False
    unsure = False
    for key, total in sorted(totals.items()):
        if total and key in manual:
            unsure = True
            print(f"MANUAL CHECK {key}: {total} (also an ordinary word in this repository)")
        elif total:
            leaked = True
            print(f"FOUND {key}: {total}")
    print(f"scanned {files} files")
    return 1 if leaked else 3 if unsure else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Keep tenant details out of public logs.")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("protect")
    actions.add_parser("hide-identity")
    wrapper = actions.add_parser("run")
    wrapper.add_argument("--output", type=Path, required=True)
    wrapper.add_argument("command", nargs="+")
    search = actions.add_parser("scan")
    search.add_argument("--values", type=Path, required=True)
    search.add_argument("paths", type=Path, nargs="+")
    options = parser.parse_args(argv)
    if options.action == "protect":
        return protect(os.environ)
    if options.action == "hide-identity":
        return hide_identity(os.environ)
    if options.action == "run":
        return run(options.output, options.command, os.environ)
    return scan(options.values, options.paths)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
