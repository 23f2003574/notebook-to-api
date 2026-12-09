import asyncio
import inspect

import backend.dashboard as dashboard


def test_lifespan_shuts_the_plugin_event_system_down_when_it_is_mounted():
    source = inspect.getsource(dashboard._dashboard_lifespan)
    assert "experimental_routers_enabled()" in source and "get_hook_event_system().shutdown" in source


def test_shutdown_cancels_handlers_that_outlive_the_timeout():
    from backend.plugins.event_system import HookEventSystem

    system = HookEventSystem()

    async def scenario():
        gate = asyncio.Event()

        async def stuck(event):
            gate.set()
            await asyncio.sleep(60)

        task = asyncio.get_running_loop().create_task(stuck(None))
        system._handler_tasks.add(task)
        await gate.wait()
        cancelled = await system.shutdown(timeout=0.2)
        return cancelled, task.cancelled()

    assert asyncio.run(scenario()) == (1, True)
