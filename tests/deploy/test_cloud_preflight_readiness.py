"""Offline timing and inventory handoff through the real preflight matrix."""

from pathlib import Path
from subprocess import CompletedProcess

import pytest

from tests.deploy._preflight_harness import (
    _NEEDS_BASH,
    _base_env,
    _detail,
    _run,
    _verdicts,
    _write_stub_cmd,
)

pytestmark = _NEEDS_BASH

_EMPTY = '{"vaults":[],"count":0,"note":"private-body"}'
_PARTIAL = '{"vaults":[{"id":"early","description":"private-body"}],"count":1}'
_READY = '{"vaults":[{"id":"ready","description":"private-body"},{"id":"early"}],"count":2}'


def _probe(
    tmp_path: Path,
    steps: list[tuple[int, str, int]],
    expected: str = "ready",
    *,
    transfer_exit: int = 0,
    interval: str | None = None,
    checks: str = "vault_load,retrieval_pg",
) -> tuple[CompletedProcess[str], list[str]]:
    """Replay status, payload and elapsed milliseconds. A zero status fails transport."""
    (tmp_path / "now").write_text("0")
    (tmp_path / "steps").write_bytes(
        "".join(f"{status} {cost} {body}\n" for status, body, cost in steps).encode(
            "utf-8", "surrogateescape"
        )
    )
    clock = _write_stub_cmd(tmp_path, "clock", 'cat "$STATE/now"\n')
    sleep = _write_stub_cmd(
        tmp_path,
        "delay",
        r"""
cd "$STATE"
echo "sleep $1" >> trace
ms=$(awk -v s="$1" 'BEGIN {print s*1000}')
echo $(( $(cat now) + ms )) > now
""",
    )
    curl = _write_stub_cmd(
        tmp_path,
        "request",
        r"""
cd "$STATE"
authenticated=no
while [ "$#" -gt 1 ]; do
  case "$1" in
    -H)
      if [ "$2" = "Authorization: Bearer test-token" ]; then authenticated=yes; fi
      shift ;;
    -o) out=$2; shift ;;
    --max-time) cap=$2; shift ;;
    --data) data=$2; shift ;;
  esac
  shift
done
case "$1" in
  */sage_vaults)
    if [ "$authenticated" != yes ]; then
      echo unauthorized >> trace
      echo 401
      exit 0
    fi
    echo "get $(cat now) $cap" >> trace
    read -r status cost body < steps || exit 7
    tail -n +2 steps > rest && mv rest steps
    echo $(( $(cat now) + cost )) > now
    [ "$status" != 0 ] || exit 7
    printf '%s' "$body" > "$out"
    echo "$status"
    exit "$TRANSFER_EXIT" ;;
  */discover)
    echo "$1" >> trace
    echo '{"total_available":3}' > "$out"
    case "$data" in *deterministic*) echo 400;; *) echo 200;; esac ;;
  *) echo unexpected >> trace; echo 404 ;;
esac
""",
    )
    proc = _run(
        _base_env(
            "https://stub.invalid",
            **({"PREFLIGHT_WARMUP_INTERVAL_SECONDS": interval} if interval is not None else {}),
            STATE=str(tmp_path),
            TRANSFER_EXIT=str(transfer_exit),
            PREFLIGHT_CHECKS=checks,
            PREFLIGHT_EXPECTED_VAULTS=expected,
            PREFLIGHT_CURL_CMD=curl,
            PREFLIGHT_SLEEP_CMD=sleep,
            PREFLIGHT_CLOCK_CMD=clock,
        )
    )
    assert "test-token" not in proc.stdout + proc.stderr
    assert "private-body" not in proc.stdout + proc.stderr
    return proc, (tmp_path / "trace").read_text().splitlines()


@pytest.mark.parametrize("initial", [None, _EMPTY, _PARTIAL])
def test_ready_inventory_alone_feeds_retrieval(tmp_path: Path, initial: str | None) -> None:
    steps = [] if initial is None else [(200, initial, 0)]
    proc, trace = _probe(tmp_path, [*steps, (200, _READY, 0)])
    assert proc.returncode == 0, proc.stdout
    assert _verdicts(proc.stdout) == {"vault_load": "PASS", "retrieval_pg": "PASS"}
    waits = [] if initial is None else ["sleep 5", "get 5000 175.000"]
    assert trace == [
        "get 0 180.000",
        *waits,
        *(["https://stub.invalid/sage_vaults/ready/discover"] * 2),
    ]
    if initial:
        assert "attempt=2 elapsed=5" in proc.stderr
        assert (
            "zero vaults" if initial == _EMPTY else "missing expected id(s): ready"
        ) in proc.stderr


def test_without_expectations_still_needs_one_vault(tmp_path: Path) -> None:
    proc, trace = _probe(tmp_path, [(200, _EMPTY, 0), (200, _PARTIAL, 0)], "")
    assert proc.returncode == 0
    assert trace[1:3] == ["sleep 5", "get 5000 175.000"]
    assert trace[-1].endswith("/early/discover")


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, "private-body"),
        (403, "private-body"),
        (503, "private-body"),
        (200, '{"vaults":[{"id":"ready"}],"count":1}private-body'),
        (200, '{"vaults":[{}],"count":1}'),
        (200, '{"vaults":[],"count":1}'),
        (200, '{"id":"ready"}'),
    ],
)
def test_invalid_inventory_is_terminal(tmp_path: Path, status: int, body: str) -> None:
    proc, trace = _probe(tmp_path, [(status, body, 0)])
    assert proc.returncode == 1
    assert _verdicts(proc.stdout) == {"vault_load": "FAIL", "retrieval_pg": "SKIP"}
    assert ("malformed" if status == 200 else str(status)) in _detail(proc.stdout, "vault_load")
    assert trace == ["get 0 180.000"]


@pytest.mark.parametrize("body", [_EMPTY, _PARTIAL])
def test_expiry_keeps_last_shortfall_and_skips_dependents(tmp_path: Path, body: str) -> None:
    proc, trace = _probe(tmp_path, [(200, body, 0)] * 36)
    assert proc.returncode == 1
    assert _verdicts(proc.stdout) == {"vault_load": "FAIL", "retrieval_pg": "SKIP"}
    assert ("zero vaults" if body == _EMPTY else "missing expected id(s): ready") in _detail(
        proc.stdout, "vault_load"
    )
    assert trace == [
        line for t in range(0, 180, 5) for line in (f"get {t * 1000} {180 - t}.000", "sleep 5")
    ]
    assert "elapsed=180" in proc.stderr


def test_transport_and_inventory_share_deadline(tmp_path: Path) -> None:
    proc, trace = _probe(tmp_path, [(200, _PARTIAL, 160000), (0, "-", 4500), (200, _EMPTY, 1000)])
    assert proc.returncode == 1
    assert trace == [
        "get 0 180.000",
        "sleep 5",
        "get 165000 15.000",
        "sleep 5",
        "get 174500 5.500",
        "sleep 4.500",
    ]
    assert "zero vaults" in _detail(proc.stdout, "vault_load")


def test_transport_cannot_restart_clock(tmp_path: Path) -> None:
    proc, trace = _probe(tmp_path, [(200, _PARTIAL, 170000), (0, "-", 4000)])
    assert proc.returncode == 1
    assert trace == ["get 0 180.000", "sleep 5", "get 175000 5.000", "sleep 1.000"]
    assert "missing expected id(s): ready" in _detail(proc.stdout, "vault_load")


def test_late_success_cannot_pass(tmp_path: Path) -> None:
    proc, trace = _probe(tmp_path, [(200, _PARTIAL, 0), (200, _READY, 175000)])
    assert proc.returncode == 1
    assert trace == ["get 0 180.000", "sleep 5", "get 5000 175.000"]
    assert "missing expected id(s): ready" in _detail(proc.stdout, "vault_load")
    assert _verdicts(proc.stdout)["retrieval_pg"] == "SKIP"


def test_invalid_utf8_ends_readiness(tmp_path: Path) -> None:
    # surrogateescape writes a literal 0xff inside an otherwise valid inventory.
    invalid = _EMPTY.replace("private-body", "private-body\udcff")
    proc, trace = _probe(tmp_path, [(200, invalid, 0)])
    assert trace == ["get 0 180.000"]
    assert "malformed" in _detail(proc.stdout, "vault_load")
    assert _verdicts(proc.stdout) == {"vault_load": "FAIL", "retrieval_pg": "SKIP"}
    assert proc.returncode == 1


@pytest.mark.parametrize("status", [200, 403, 503])
def test_incomplete_transfer_with_http_status_is_terminal(tmp_path: Path, status: int) -> None:
    # Curl can receive a complete status line and still exit 18 (short body).
    proc, trace = _probe(tmp_path, [(status, _READY, 0)], transfer_exit=18)
    assert trace == ["get 0 180.000"]
    detail = _detail(proc.stdout, "vault_load")
    assert str(status) in detail and "curl 18" in detail
    assert _verdicts(proc.stdout) == {"vault_load": "FAIL", "retrieval_pg": "SKIP"}
    assert proc.returncode == 1


@pytest.mark.parametrize("interval", [".1", "0.1"])
def test_fractional_warmup_preserves_inventory_cadence(tmp_path: Path, interval: str) -> None:
    proc, trace = _probe(
        tmp_path, [(200, _PARTIAL, 0), (0, "-", 0), (200, _READY, 0)], interval=interval
    )
    assert proc.returncode == 0, proc.stdout
    assert trace == [
        "get 0 180.000",
        "sleep 5",
        "get 5000 175.000",
        f"sleep {interval}",
        "get 5100 174.900",
        "https://stub.invalid/sage_vaults/ready/discover",
        "https://stub.invalid/sage_vaults/ready/discover",
    ]


def test_failed_inventory_skips_every_vault_reader(tmp_path: Path) -> None:
    """Even if another request would succeed, a failed gate stops dependent reads."""
    readers = (
        "retrieval_pg",
        "core_api_vault_reads",
        "core_api_document_reads",
        "core_api_parse_filename",
    )
    proc, trace = _probe(
        tmp_path,
        [(403, "private-body", 0), (200, _READY, 0)],
        checks=",".join(("vault_load", *readers)),
    )
    assert proc.returncode == 1
    assert "403" in _detail(proc.stdout, "vault_load")
    assert trace == ["get 0 180.000"]
    assert _verdicts(proc.stdout) == {"vault_load": "FAIL", **dict.fromkeys(readers, "SKIP")}
