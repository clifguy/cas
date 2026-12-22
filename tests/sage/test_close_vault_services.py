"""Teardown order and failure precedence for a single service bundle."""

from types import SimpleNamespace

import pytest

from sage import mcp_init


def _bundle(errors):
    steps = []

    def record(step):
        steps.append(step)
        if step in errors:
            raise errors[step]

    async def stop(*, restamp: bool = True):
        record("worker")

    async def close():
        record("storage")

    return SimpleNamespace(
        ingestion_service=SimpleNamespace(stop_worker=stop),
        close_timing=lambda: record("timing"),
        close_storage=close,
    ), steps


@pytest.mark.parametrize(
    "failures",
    [("timing",), ("worker", "timing"), ("timing", "storage"), ("worker",), ("storage",), ()],
)
async def test_close_order_and_first_failure(failures, caplog):
    errors = {key: OSError(key) for key in failures}
    services, steps = _bundle(errors)
    if failures:
        with pytest.raises(OSError) as caught:
            await mcp_init.close_vault_services(services)
        assert caught.value is errors[failures[0]]
    else:
        await mcp_init.close_vault_services(services)
    assert steps == ["worker", "timing", "storage"]
    for key in failures[1:]:
        assert any(r.exc_info and r.exc_info[1] is errors[key] for r in caplog.records)


async def test_close_after_failure_logs_and_returns(caplog):
    error = OSError("timing")
    services, steps = _bundle({"timing": error})
    close = getattr(mcp_init, "close_vault_services_after_failure", mcp_init.close_vault_services)
    try:
        await close(services)
    finally:
        assert steps == ["worker", "timing", "storage"]
    assert any(r.exc_info and r.exc_info[1] is error for r in caplog.records)


@pytest.mark.parametrize("after_failure", [False, True])
@pytest.mark.parametrize("step", ["timing", "storage"])
async def test_cancellation_after_worker_error_propagates(step, after_failure, caplog):
    import asyncio

    error = OSError("worker")
    services, steps = _bundle({"worker": error})

    def cancel_timing():
        steps.append("timing")
        raise asyncio.CancelledError

    async def cancel_storage():
        steps.append("storage")
        asyncio.current_task().cancel()
        await asyncio.sleep(0)

    if step == "storage":
        services.close_storage = cancel_storage
    else:
        services.close_timing = cancel_timing
    close = (
        mcp_init.close_vault_services_after_failure
        if after_failure
        else mcp_init.close_vault_services
    )
    task = asyncio.create_task(close(services))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert steps == ["worker", "timing", "storage"]
    assert any(r.exc_info and r.exc_info[1] is error for r in caplog.records)
