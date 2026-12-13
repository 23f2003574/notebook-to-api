from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from threading import Lock
from typing import Callable, Optional
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from backend.retention import bounded_log

_LOG = logging.getLogger(__name__)


class EventType(str, Enum):
    PLUGIN_LOADED = "PluginLoaded"
    PLUGIN_ENABLED = "PluginEnabled"
    REQUEST_STARTED = "RequestStarted"
    REQUEST_COMPLETED = "RequestCompleted"
    COMPILATION_FINISHED = "CompilationFinished"


class UnknownHookError(KeyError):
    pass


class HookAlreadyRegisteredError(ValueError):
    pass


class UnknownSubscriptionError(KeyError):
    pass


def _event_type_value(event_type) -> str:
    return event_type.value if isinstance(event_type, EventType) else event_type


@dataclass(frozen=True)
class PluginEvent:
    """A single occurrence of a runtime event, published through the event bus."""

    event_type: str
    payload: dict
    source: Optional[str]
    timestamp: datetime

    def to_dict(self) -> dict:
        return {
            "event_type": self.event_type,
            "payload": dict(self.payload),
            "source": self.source,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass(frozen=True)
class HookRegistration:
    """A plugin's subscription to an event type."""

    hook_id: str
    event_type: str
    plugin: str
    handler: Callable
    priority: int = 0
    filter_fn: Optional[Callable] = field(default=None, compare=False)

    def to_dict(self) -> dict:
        return {
            "hook_id": self.hook_id,
            "event_type": self.event_type,
            "plugin": self.plugin,
            "priority": self.priority,
        }


class HookEventSystem:
    """A publish/subscribe event bus that lets plugins react to runtime events.

    Subscriptions are ordered by ``priority`` (lower runs first). Handlers may
    be plain callables or coroutine functions; :meth:`emit` dispatches sync
    handlers directly and best-effort schedules async ones, while
    :meth:`aemit` awaits both kinds properly from async code.
    """

    def __init__(self) -> None:
        self._hooks: dict = {}
        self._subscriptions: dict = {}
        self._by_event_type: dict = {}
        self._event_log = bounded_log("NOTEBOOK_API_PLUGIN_EVENT_LOG_MAX")
        self._lock = Lock()
        self._handler_tasks: set = set()  # strong references: the loop itself only keeps weak ones
        self._handler_failures = 0
        self._failure_log = bounded_log("NOTEBOOK_API_PLUGIN_HANDLER_FAILURE_LOG_MAX", 1_000)

    def _is_known_event_type(self, event_type: str) -> bool:
        return event_type in {member.value for member in EventType} or event_type in self._hooks

    def register_hook(self, name: str, description: str = "") -> dict:
        with self._lock:
            if name in self._hooks:
                raise HookAlreadyRegisteredError(name)
            self._hooks[name] = {"name": name, "description": description}
            return dict(self._hooks[name])

    def unregister_hook(self, name: str) -> None:
        with self._lock:
            if name not in self._hooks:
                raise UnknownHookError(name)
            del self._hooks[name]

    def subscribe(
        self,
        event_type,
        plugin: str,
        handler: Callable,
        *,
        priority: int = 0,
        filter_fn: Optional[Callable] = None,
    ) -> HookRegistration:
        event_type_value = _event_type_value(event_type)
        if not self._is_known_event_type(event_type_value):
            raise UnknownHookError(event_type_value)
        registration = HookRegistration(
            hook_id=uuid4().hex,
            event_type=event_type_value,
            plugin=plugin,
            handler=handler,
            priority=priority,
            filter_fn=filter_fn,
        )
        with self._lock:
            self._subscriptions[registration.hook_id] = registration
            self._by_event_type.setdefault(event_type_value, []).append(registration.hook_id)
        return registration

    def unsubscribe(self, hook_id: str) -> None:
        with self._lock:
            registration = self._subscriptions.pop(hook_id, None)
            if registration is None:
                raise UnknownSubscriptionError(hook_id)
            ids = self._by_event_type.get(registration.event_type)
            if ids and hook_id in ids:
                ids.remove(hook_id)

    def _matching_registrations(self, event: PluginEvent) -> list:
        with self._lock:
            hook_ids = list(self._by_event_type.get(event.event_type, ()))
            registrations = [self._subscriptions[hid] for hid in hook_ids if hid in self._subscriptions]
        registrations.sort(key=lambda registration: registration.priority)
        return [registration for registration in registrations if self._filter_accepts(registration, event)]

    def _filter_accepts(self, registration: "HookRegistration", event: PluginEvent) -> bool:
        """A filter that raises excludes only its own registration; delivery to the others goes on."""
        if registration.filter_fn is None:
            return True
        try:
            return bool(registration.filter_fn(event))
        except Exception as exc:  # noqa: BLE001 - one plugin's broken filter must not stop delivery to the others
            self._record_handler_failure(registration.filter_fn, event, exc, registration=registration, stage="filter")
            return False

    def _record_event(self, event_type, payload, source) -> PluginEvent:
        event = PluginEvent(
            event_type=_event_type_value(event_type),
            payload=dict(payload or {}),
            source=source,
            timestamp=datetime.now(timezone.utc),
        )
        with self._lock:
            self._event_log.append(event)
        return event

    def emit(self, event_type, payload: Optional[dict] = None, source: Optional[str] = None) -> PluginEvent:
        """Publish an event synchronously. Async handlers are dispatched best-effort.

        A handler (or filter) that raises an ordinary exception is recorded as a failure and the event still
        reaches every later handler, in priority order. Process-control exceptions (KeyboardInterrupt,
        SystemExit) are not caught.
        """
        event = self._record_event(event_type, payload, source)
        for registration in self._matching_registrations(event):
            if inspect.iscoroutinefunction(registration.handler):
                self._dispatch_async_best_effort(registration.handler, event)
                continue
            try:
                registration.handler(event)
            except Exception as exc:  # noqa: BLE001 - isolate plugins from each other, as the async path does
                self._record_handler_failure(registration.handler, event, exc, registration=registration)
        return event

    def _dispatch_async_best_effort(self, handler: Callable, event: PluginEvent) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                asyncio.run(handler(event))
            except Exception as exc:  # noqa: BLE001 - one failing handler must not stop the others
                self._record_handler_failure(handler, event, exc)
            return
        task = loop.create_task(handler(event), name=f"plugin-event-{event.event_type}")
        with self._lock:
            self._handler_tasks.add(task)
        task.add_done_callback(lambda done, h=handler, e=event: self._handler_done(done, h, e))

    def _record_handler_failure(
        self,
        handler: Callable,
        event: PluginEvent,
        exc: Optional[BaseException] = None,
        *,
        registration: Optional["HookRegistration"] = None,
        stage: str = "handler",
    ) -> None:
        with self._lock:
            self._handler_failures += 1
            self._failure_log.append({
                "event_type": event.event_type,
                "plugin": registration.plugin if registration is not None else None,
                "hook_id": registration.hook_id if registration is not None else None,
                "stage": stage,
                "handler": getattr(handler, "__qualname__", repr(handler)),
                "error": type(exc).__name__ if exc is not None else None,
                "at": datetime.now(timezone.utc).isoformat(),
            })
        _LOG.error("plugin event handler %s failed for %s", getattr(handler, "__qualname__", repr(handler)), event.event_type,
                   exc_info=exc if exc is not None else True)

    def _handler_done(self, task: "asyncio.Task", handler: Callable, event: PluginEvent) -> None:
        """Runs when a handler task ends: drop the reference and observe the outcome so nothing is left unretrieved."""
        with self._lock:
            self._handler_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()  # retrieving it marks the exception as observed
        if exc is not None:
            self._record_handler_failure(handler, event, exc)

    def pending_handler_count(self) -> int:
        with self._lock:
            return len(self._handler_tasks)

    @property
    def handler_failure_count(self) -> int:
        with self._lock:
            return self._handler_failures

    async def drain(self, timeout: Optional[float] = None) -> bool:
        """Wait for every scheduled handler task to finish; False if `timeout` passed first (the tasks keep running)."""
        with self._lock:
            tasks = list(self._handler_tasks)
        if not tasks:
            return True
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        return not pending

    async def shutdown(self, timeout: float = 5.0) -> int:
        """Let handlers finish for up to `timeout`, then cancel the rest and wait for them; returns how many were cancelled."""
        if await self.drain(timeout):
            return 0
        with self._lock:
            tasks = list(self._handler_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    def recent_handler_failures(self) -> list:
        """The most recent handler and filter failures (bounded), oldest first, without exception messages."""
        with self._lock:
            return [dict(entry) for entry in self._failure_log]

    async def aemit(self, event_type, payload: Optional[dict] = None, source: Optional[str] = None) -> PluginEvent:
        """Publish an event and await every handler, sync or async, before returning. Failures are isolated
        exactly as in :meth:`emit`; cancellation of the awaiting task still propagates."""
        event = self._record_event(event_type, payload, source)
        for registration in self._matching_registrations(event):
            try:
                if inspect.iscoroutinefunction(registration.handler):
                    await registration.handler(event)
                else:
                    registration.handler(event)
            except Exception as exc:  # noqa: BLE001 - asyncio.CancelledError is a BaseException and is not caught
                self._record_handler_failure(registration.handler, event, exc, registration=registration)
        return event

    def list_events(
        self,
        event_type: Optional[str] = None,
        source: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list:
        with self._lock:
            events = list(self._event_log)
        if event_type is not None:
            events = [event for event in events if event.event_type == event_type]
        if source is not None:
            events = [event for event in events if event.source == source]
        if limit is not None:
            events = events[-limit:]
        return events

    def list_subscriptions(self, event_type: Optional[str] = None) -> list:
        with self._lock:
            if event_type is not None:
                hook_ids = list(self._by_event_type.get(event_type, ()))
                return [self._subscriptions[hid] for hid in hook_ids if hid in self._subscriptions]
            return list(self._subscriptions.values())


_hook_event_system = HookEventSystem()


def get_hook_event_system() -> HookEventSystem:
    return _hook_event_system


router = APIRouter(prefix="/plugins", tags=["plugins-events"])


@router.post("/hooks", status_code=201)
def register_hook_endpoint(
    payload: dict = Body(default={}),
    system: HookEventSystem = Depends(get_hook_event_system),
) -> dict:
    name = payload.get("name", "")
    if not name:
        raise HTTPException(status_code=422, detail="hook name is required")
    try:
        return system.register_hook(name, payload.get("description", ""))
    except HookAlreadyRegisteredError as exc:
        raise HTTPException(status_code=409, detail=f"hook '{exc}' is already registered")


@router.delete("/hooks/{hook}", status_code=204)
def unregister_hook_endpoint(
    hook: str,
    system: HookEventSystem = Depends(get_hook_event_system),
) -> None:
    try:
        system.unregister_hook(hook)
    except UnknownHookError:
        raise HTTPException(status_code=404, detail="unknown hook")


@router.get("/events")
def list_events_endpoint(
    event_type: Optional[str] = Query(default=None),
    source: Optional[str] = Query(default=None),
    limit: Optional[int] = Query(default=None),
    system: HookEventSystem = Depends(get_hook_event_system),
) -> list:
    return [event.to_dict() for event in system.list_events(event_type=event_type, source=source, limit=limit)]
