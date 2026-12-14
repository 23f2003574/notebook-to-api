from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from collections import OrderedDict
from threading import Lock
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from backend.retention import retention_limit

from .cluster_analytics import ClusterAnalyticsService, get_cluster_analytics_service
from .distributed_scheduler import DistributedScheduler, get_distributed_scheduler
from .job_dispatcher import DispatchRequest, DistributedJobDispatcher, get_job_dispatcher

QUEUED = "queued"
ASSIGNED = "assigned"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"

_TERMINAL_STATES = {COMPLETED, FAILED, CANCELLED}
_PROGRESS_BY_STATE = {
    QUEUED: 0.0,
    ASSIGNED: 0.25,
    RUNNING: 0.6,
    COMPLETED: 1.0,
    FAILED: 1.0,
    CANCELLED: 1.0,
}


@dataclass(frozen=True)
class ExecutionState:
    """A single state transition recorded in an execution's history."""

    state: str
    occurred_at: datetime
    detail: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "occurred_at": self.occurred_at.isoformat(),
            "detail": self.detail,
        }


@dataclass
class ExecutionSession:
    """The distributed lifecycle of a single submitted job."""

    execution_id: str
    job_id: str
    capability: str
    worker_id: Optional[str]
    state: str
    progress: float = 0.0
    result: Optional[dict] = None
    error: Optional[str] = None
    attempt: int = 1
    history: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "execution_id": self.execution_id,
            "job_id": self.job_id,
            "capability": self.capability,
            "worker_id": self.worker_id,
            "state": self.state,
            "progress": self.progress,
            "result": self.result,
            "error": self.error,
            "attempt": self.attempt,
            "history": [event.to_dict() for event in self.history],
        }


class ExecutionCoordinator:
    """Coordinates a job's distributed lifecycle on top of the dispatcher: queued -> ... -> terminal."""

    def __init__(
        self,
        dispatcher: DistributedJobDispatcher,
        *,
        scheduler: Optional[DistributedScheduler] = None,
        analytics: Optional[ClusterAnalyticsService] = None,
    ) -> None:
        self._dispatcher = dispatcher
        self._scheduler = scheduler
        self._analytics = analytics
        self._sessions: OrderedDict = OrderedDict()
        self._submitting: set = set()
        self._max_sessions = retention_limit("NOTEBOOK_API_COORDINATOR_SESSIONS_MAX")
        self._lock = Lock()

    def submit(
        self,
        job_id: str,
        capability: str,
        *,
        priority: int = 0,
        policy: str = "least_loaded",
        payload: Optional[dict] = None,
        format: str = "json",
        affinity_worker_id: Optional[str] = None,
    ) -> ExecutionSession:
        if not job_id:
            raise ValueError("job_id must be non-empty")
        if not capability:
            raise ValueError("capability must be non-empty")

        with self._lock:
            existing = self._sessions.get(job_id)
            if (existing is not None and existing.state not in _TERMINAL_STATES) or job_id in self._submitting:
                raise ValueError(f"execution '{job_id}' is already in progress")
            attempt = existing.attempt + 1 if existing is not None else 1
            carried_history = list(existing.history) if existing is not None else []
            # Claim the id before leaving the lock so two concurrent submits cannot both
            # pass the check above and dispatch the same job twice.
            self._submitting.add(job_id)

        try:
            reserved = False
            try:
                if self._scheduler is not None:
                    plan = self._scheduler.schedule(
                        job_id, capability, priority=priority, affinity_worker_id=affinity_worker_id
                    )
                    if plan.decision.worker_id is not None:
                        reserved = self._scheduler.reserve(job_id)

                request = DispatchRequest(job_id=job_id, capability=capability, priority=priority, policy=policy)
                result = self._dispatcher.dispatch(request, payload=payload, format=format)
            finally:
                # Whether or not dispatch succeeded, the placement hold ends here; leaving it
                # would count against the worker's load forever.
                if self._scheduler is not None and (reserved or self._scheduler.get_plan(job_id) is not None):
                    self._scheduler.release(job_id)

            state = ASSIGNED if result.worker_id else QUEUED
            detail = result.reason if attempt == 1 else f"attempt {attempt}: {result.reason or 'resubmitted'}"
            session = ExecutionSession(
                execution_id=job_id,
                job_id=job_id,
                capability=capability,
                worker_id=result.worker_id,
                state=state,
                progress=_PROGRESS_BY_STATE[state],
                attempt=attempt,
                history=carried_history
                + [ExecutionState(state=state, occurred_at=datetime.now(timezone.utc), detail=detail)],
            )
            with self._lock:
                self._sessions[job_id] = session
                self._sessions.move_to_end(job_id)
                self._evict_finished()
            return session
        finally:
            with self._lock:
                self._submitting.discard(job_id)

    def _evict_finished(self) -> None:
        """Keep at most ``_max_sessions`` sessions, dropping the oldest *finished* ones first."""
        overflow = len(self._sessions) - self._max_sessions
        for job_id in list(self._sessions):
            if overflow <= 0:
                break
            if self._sessions[job_id].state in _TERMINAL_STATES:
                del self._sessions[job_id]
                overflow -= 1

    def get_session(self, execution_id: str) -> Optional[ExecutionSession]:
        return self._sessions.get(execution_id)

    def reassign(self, execution_id: str) -> ExecutionSession:
        with self._lock:
            session = self._sessions.get(execution_id)
            if session is None:
                raise KeyError(execution_id)
            if session.state in _TERMINAL_STATES:
                raise ValueError(f"execution '{execution_id}' is already in terminal state '{session.state}'")

            result = self._dispatcher.reassign(execution_id)
            new_state = ASSIGNED if result.worker_id else QUEUED
            detail = f"reassigned to {result.worker_id}" if result.worker_id else (result.reason or "no worker available")
            session.worker_id = result.worker_id
            self._transition(session, new_state, detail=detail)
            return session

    def monitor(self, execution_id: str) -> ExecutionSession:
        with self._lock:
            session = self._sessions.get(execution_id)
            if session is None:
                raise KeyError(execution_id)
            if session.state in _TERMINAL_STATES:
                return session

            dispatch = self._dispatcher.get_dispatch(execution_id)
            if self._reconcile_with_dispatch(session, dispatch):
                return session
            if session.state == QUEUED and dispatch is not None and dispatch.worker_id is not None:
                self._transition(session, ASSIGNED, worker_id=dispatch.worker_id, detail=f"assigned to {dispatch.worker_id}")
            elif session.state == ASSIGNED:
                self._transition(session, RUNNING, detail="execution started")
            return session

    def complete(
        self,
        execution_id: str,
        *,
        success: bool = True,
        result: Optional[dict] = None,
        error: Optional[str] = None,
    ) -> ExecutionSession:
        with self._lock:
            session = self._sessions.get(execution_id)
            if session is None:
                raise KeyError(execution_id)
            if session.state in _TERMINAL_STATES:
                raise ValueError(f"execution '{execution_id}' is already in terminal state '{session.state}'")

            self._dispatcher.release(execution_id)
            # A job that finished before it was ever placed must leave the dispatch queue too.
            self._dispatcher.dequeue(execution_id)
            if success:
                session.result = result
                self._transition(session, COMPLETED, detail="execution completed")
            else:
                session.error = error
                self._transition(session, FAILED, detail=error or "execution failed")

            if self._analytics is not None:
                self._analytics.record(
                    session.capability,
                    worker_count=0,
                    active_jobs=0,
                    queue_depth=len(self._dispatcher.queue_status()),
                    completed_count=1 if success else 0,
                    failed_count=0 if success else 1,
                    scheduling_latency_ms=self._scheduling_latency_ms(session),
                )
            return session

    def cancel(self, execution_id: str) -> ExecutionSession:
        with self._lock:
            session = self._sessions.get(execution_id)
            if session is None:
                raise KeyError(execution_id)
            if session.state in _TERMINAL_STATES:
                raise ValueError(f"execution '{execution_id}' is already in terminal state '{session.state}'")

            self._dispatcher.cancel(execution_id)
            self._transition(session, CANCELLED, detail="execution cancelled")
            return session

    def list_executions(self, *, state: Optional[str] = None) -> list:
        with self._lock:
            sessions = list(self._sessions.values())
        if state is not None:
            sessions = [session for session in sessions if session.state == state]
        return sorted(sessions, key=lambda session: session.execution_id)

    def _reconcile_with_dispatch(self, session: ExecutionSession, dispatch) -> bool:
        """Bring an assigned or running session in line with the dispatcher, which owns job placement: a job the
        dispatcher moved to another worker (a removed worker's jobs are reassigned) or put back in the queue must not
        keep reporting the old worker. Returns whether the session changed. Called with the lock held; never touches
        terminal sessions."""
        if dispatch is None or session.state not in (ASSIGNED, RUNNING):
            return False
        if dispatch.status == "queued" or dispatch.worker_id is None:
            previous = session.worker_id
            session.worker_id = None
            self._transition(session, QUEUED, detail=f"requeued from {previous}: {dispatch.reason or 'no worker available'}")
            return True
        if dispatch.worker_id != session.worker_id:
            previous = session.worker_id
            self._transition(
                session, ASSIGNED, worker_id=dispatch.worker_id,
                detail=f"reassigned from {previous} to {dispatch.worker_id}" + (f": {dispatch.reason}" if dispatch.reason else ""),
            )
            return True
        return False

    def _transition(
        self,
        session: ExecutionSession,
        new_state: str,
        *,
        worker_id: Optional[str] = None,
        detail: Optional[str] = None,
    ) -> None:
        session.state = new_state
        if worker_id is not None:
            session.worker_id = worker_id
        session.progress = _PROGRESS_BY_STATE[new_state]
        session.history.append(ExecutionState(state=new_state, occurred_at=datetime.now(timezone.utc), detail=detail))

    def _scheduling_latency_ms(self, session: ExecutionSession) -> Optional[float]:
        if not session.history:
            return None
        created_at = session.history[0].occurred_at
        assigned_event = next((event for event in session.history if event.state == ASSIGNED), None)
        if assigned_event is None:
            return None
        return (assigned_event.occurred_at - created_at).total_seconds() * 1000


_execution_coordinator = ExecutionCoordinator(
    get_job_dispatcher(), scheduler=get_distributed_scheduler(), analytics=get_cluster_analytics_service()
)


def get_execution_coordinator() -> ExecutionCoordinator:
    return _execution_coordinator


router = APIRouter(prefix="/cluster/executions", tags=["execution-coordinator"])


@router.post("")
def submit_endpoint(
    payload: dict,
    coordinator: ExecutionCoordinator = Depends(get_execution_coordinator),
) -> dict:
    try:
        session = coordinator.submit(
            job_id=payload["job_id"],
            capability=payload["capability"],
            priority=payload.get("priority", 0),
            policy=payload.get("policy", "least_loaded"),
            payload=payload.get("payload"),
            format=payload.get("format", "json"),
            affinity_worker_id=payload.get("affinity_worker_id"),
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return session.to_dict()


@router.get("")
def list_executions_endpoint(
    state: Optional[str] = None,
    coordinator: ExecutionCoordinator = Depends(get_execution_coordinator),
) -> list:
    return [session.to_dict() for session in coordinator.list_executions(state=state)]


@router.get("/{execution_id}")
def monitor_endpoint(
    execution_id: str,
    coordinator: ExecutionCoordinator = Depends(get_execution_coordinator),
) -> dict:
    try:
        session = coordinator.monitor(execution_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"execution '{execution_id}' not found")
    return session.to_dict()


@router.delete("/{execution_id}")
def cancel_endpoint(
    execution_id: str,
    coordinator: ExecutionCoordinator = Depends(get_execution_coordinator),
) -> dict:
    try:
        session = coordinator.cancel(execution_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"execution '{execution_id}' not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return session.to_dict()
