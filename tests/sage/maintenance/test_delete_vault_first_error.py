"""An in-process delete reports the first teardown error and still runs every step."""

import asyncio
import logging

import pytest

from sage.maintenance.delete_vault import delete_vault
from tests.sage.maintenance.test_delete_vault import (
    _common,
    _SpyProvisioner,
    _SpyServices,
    built_vault,  # noqa: F401
)

pytestmark = pytest.mark.asyncio

STEPS = ["stop_worker", "close_timing", "close_storage"]


def _services(failing: dict[str, BaseException]):
    log: list[str] = []
    services = _SpyServices(log)

    async def stop_worker(*, restamp=True):
        services.ingestion_service.restamp_arg = restamp
        _step("stop_worker")

    def _step(name):
        log.append(name)
        if name in failing:
            raise failing[name]

    async def close_storage():
        _step("close_storage")

    services.ingestion_service.stop_worker = stop_worker
    services.close_timing = lambda: _step("close_timing")
    services.close_storage = close_storage
    return services, log


@pytest.mark.parametrize(
    "failing",
    [
        ("stop_worker", "close_storage"),
        ("stop_worker", "close_timing"),
        ("close_timing", "close_storage"),
        tuple(STEPS),
        ("stop_worker",),
        ("close_timing",),
        ("close_storage",),
    ],
    ids="+".join,
)
async def test_the_first_teardown_error_is_reported(built_vault, capsys, caplog, failing):  # noqa: F811
    services, log = _services({name: RuntimeError(f"{name} failed") for name in failing})
    provisioner = _SpyProvisioner()
    with caplog.at_level(logging.ERROR):
        code = await delete_vault(
            **_common(
                built_vault, provisioner=provisioner, registry={built_vault.vault_id: services}
            )
        )
    reported = capsys.readouterr().err
    assert code == 4
    assert log == STEPS
    assert services.ingestion_service.restamp_arg is False
    assert provisioner.dropped == []
    assert f"error during teardown: {failing[0]} failed" in reported
    for later in failing[1:]:
        assert f"{later} failed" in caplog.text


async def test_a_cancellation_outranks_an_ordinary_error(built_vault, caplog):  # noqa: F811
    """Rival: the last failure wins, which reports the ordinary error as a refusal."""
    services, log = _services(
        {
            "stop_worker": RuntimeError("stop_worker failed"),
            "close_timing": asyncio.CancelledError(),
            "close_storage": RuntimeError("close_storage failed"),
        }
    )
    provisioner = _SpyProvisioner()
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
        await delete_vault(
            **_common(
                built_vault, provisioner=provisioner, registry={built_vault.vault_id: services}
            )
        )
    assert log == STEPS
    assert provisioner.dropped == []
    assert "stop_worker failed" in caplog.text
    assert "close_storage failed" in caplog.text
