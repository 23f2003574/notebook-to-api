"""Async plugin event handlers are owned until they finish: referenced, observed, cleaned up and cancellable."""
import asyncio
import gc
import logging

import pytest

from backend.plugins.event_system import EventType, HookEventSystem


@pytest.fixture
def system():
    return HookEventSystem()


def test_a_handler_survives_garbage_collection_until_it_finishes(system):
    done = []

    async def handler(event):
        await asyncio.sleep(0.05)
        gc.collect()
        done.append(event.event_type)

    async def main():
        system.subscribe(EventType.PLUGIN_LOADED, "p", handler)
        system.emit(EventType.PLUGIN_LOADED)
        gc.collect()
        assert system.pending_handler_count() == 1
        assert await system.drain(2)
    asyncio.run(main())
    assert done == [EventType.PLUGIN_LOADED.value] and system.pending_handler_count() == 0


def test_failures_are_logged_counted_and_do_not_stop_other_handlers(system, caplog):
    ran = []

    async def bad(event):
        raise RuntimeError("handler exploded")

    async def good(event):
        ran.append(1)

    async def main():
        system.subscribe(EventType.PLUGIN_LOADED, "p", bad, priority=1)
        system.subscribe(EventType.PLUGIN_LOADED, "p", good, priority=2)
        with caplog.at_level(logging.ERROR):
            system.emit(EventType.PLUGIN_LOADED)
            await system.drain(2)
    asyncio.run(main())
    assert ran == [1] and system.handler_failure_count == 1
    assert any("handler exploded" in (r.exc_text or "") or r.exc_info for r in caplog.records)


def test_no_unretrieved_task_exception_is_reported(system, recwarn):
    async def bad(event):
        raise ValueError("x")

    async def main():
        system.subscribe(EventType.PLUGIN_LOADED, "p", bad)
        loop = asyncio.get_running_loop()
        seen = []
        loop.set_exception_handler(lambda l, ctx: seen.append(ctx))
        system.emit(EventType.PLUGIN_LOADED)
        await system.drain(2)
        gc.collect()
        await asyncio.sleep(0)
        return seen
    assert asyncio.run(main()) == []


def test_without_a_running_loop_a_failing_handler_does_not_raise(system):
    async def bad(event):
        raise RuntimeError("boom")

    system.subscribe(EventType.PLUGIN_LOADED, "p", bad)
    system.emit(EventType.PLUGIN_LOADED)
    assert system.handler_failure_count == 1


def test_shutdown_cancels_slow_handlers_and_empties_the_registry(system):
    async def slow(event):
        await asyncio.sleep(30)

    async def main():
        system.subscribe(EventType.PLUGIN_LOADED, "p", slow)
        for _ in range(3):
            system.emit(EventType.PLUGIN_LOADED)
        assert system.pending_handler_count() == 3
        assert await system.shutdown(timeout=0.05) == 3
        assert system.pending_handler_count() == 0
    asyncio.run(main())
    assert system.handler_failure_count == 0  # a cancellation is not a failure


def test_concurrent_dispatch_tracks_every_task_exactly_once(system):
    async def handler(event):
        await asyncio.sleep(0.01)

    async def main():
        system.subscribe(EventType.PLUGIN_LOADED, "p", handler)
        for _ in range(50):
            system.emit(EventType.PLUGIN_LOADED)
        assert system.pending_handler_count() == 50
        assert await system.drain(5) and system.pending_handler_count() == 0
    asyncio.run(main())
