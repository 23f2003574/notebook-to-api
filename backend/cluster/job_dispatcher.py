from __future__ import annotations

import heapq
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from backend.retention import retention_limit

from .task_serializer import SerializedTask, TaskSerializationEngine, get_task_serialization_engine
from .worker_discovery import WorkerDiscoveryService, get_worker_discovery_service

_VALID_POLICIES = {"round_robin", "least_loaded", "capability_match", "priority"}

QUEUE_LIMIT_ENV = "NOTEBOOK_API_DISPATCH_QUEUE_MAX"
HISTORY_LIMIT_ENV = "NOTEBOOK_API_DISPATCH_HISTORY_MAX"
DEFAULT_QUEUE_LIMIT = 10_000
DEFAULT_HISTORY_LIMIT = 10_000


class DispatcherOverloadedError(RuntimeError):
    """The pending queue is full; the caller should back off and retry."""

    def __init__(self, depth: int, limit: int) -> None:
        super().__init__(f"dispatch queue is full ({depth}/{limit} jobs waiting)")
        self.depth = depth
        self.limit = limit


class WorkerHasJobsError(RuntimeError):
    """Removing the worker would strand jobs that still hold a slot on it."""

    def __init__(self, worker_id: str, job_ids: list) -> None:
        super().__init__(
            f"worker '{worker_id}' still holds {len(job_ids)} job(s); reassign them or remove it with reassign=true"
        )
        self.worker_id = worker_id
        self.job_ids = job_ids


@dataclass(frozen=True)
class DispatchRequest:
    """A request to run a job on a worker with the given capability."""

    job_id: str
    capability: str
    priority: int = 0
    policy: str = "least_loaded"

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "capability": self.capability,
            "priority": self.priority,
            "policy": self.policy,
        }


@dataclass(frozen=True)
class DispatchResult:
    """The outcome of attempting to dispatch a job."""

    job_id: str
    worker_id: Optional[str]
    status: str
    assigned_at: Optional[datetime]
    reason: Optional[str]

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "worker_id": self.worker_id,
            "status": self.status,
            "assigned_at": self.assigned_at.isoformat() if self.assigned_at else None,
            "reason": self.reason,
        }


class DistributedJobDispatcher:
    """Assigns jobs to worker nodes using a pluggable selection policy, queuing what it can't place."""

    def __init__(
        self,
        discovery: WorkerDiscoveryService,
        *,
        default_policy: str = "least_loaded",
        serializer: Optional[TaskSerializationEngine] = None,
        max_queue_depth: Optional[int] = None,
        max_history: Optional[int] = None,
    ) -> None:
        self._discovery = discovery
        self._default_policy = default_policy
        self._serializer = serializer or get_task_serialization_engine()
        self._dispatches: dict = {}
        self._requests: dict = {}
        self._serialized: dict = {}
        # Min-heap of (-priority, seq, job_id). ``_queued`` maps job_id -> seq and is the
        # source of truth: heap entries whose seq no longer matches are stale and skipped.
        self._queue: list = []
        self._queued: dict = {}
        self._max_queue_depth = max_queue_depth or retention_limit(QUEUE_LIMIT_ENV, DEFAULT_QUEUE_LIMIT)
        self._max_history = max_history or retention_limit(HISTORY_LIMIT_ENV, DEFAULT_HISTORY_LIMIT)
        self._finished: OrderedDict = OrderedDict()
        self._rejected = 0
        # Jobs currently holding a worker slot. Load is incremented and decremented only
        # through this set so a repeated release/cancel/reassign cannot free a slot that
        # belongs to a different job.
        self._held: set = set()
        self._seq = 0
        self._round_robin_cursor: dict = {}
        self._lock = Lock()

    @property
    def discovery(self):
        return self._discovery

    def select_worker(self, request: DispatchRequest):
        policy = request.policy or self._default_policy
        if policy not in _VALID_POLICIES:
            raise ValueError(f"unsupported dispatch policy '{policy}'; expected one of {sorted(_VALID_POLICIES)}")

        if policy == "round_robin":
            candidates = self._discovery.available_workers(capability=request.capability)
            return self._select_round_robin(request.capability, candidates)
        if policy == "capability_match":
            candidates = self._discovery.available_workers(capability=request.capability)
            return sorted(candidates, key=lambda worker: worker.worker_id)[0] if candidates else None
        # "least_loaded" and "priority" both place the job on the least-busy eligible worker;
        # priority instead affects queue ordering when no worker is available yet.
        return self._discovery.least_loaded(capability=request.capability)

    def _select_round_robin(self, capability: str, candidates: list):
        if not candidates:
            return None
        candidates = sorted(candidates, key=lambda worker: worker.worker_id)
        index = self._round_robin_cursor.get(capability, 0) % len(candidates)
        self._round_robin_cursor[capability] = index + 1
        return candidates[index]

    def dispatch(
        self,
        request: DispatchRequest,
        *,
        payload: Optional[dict] = None,
        format: str = "json",
    ) -> DispatchResult:
        if not request.job_id:
            raise ValueError("job_id must be non-empty")
        if not request.capability:
            raise ValueError("capability must be non-empty")

        policy = request.policy or self._default_policy
        if policy not in _VALID_POLICIES:
            # Reject before any state is recorded so a bad request leaves nothing behind.
            raise ValueError(f"unsupported dispatch policy '{policy}'; expected one of {sorted(_VALID_POLICIES)}")

        task = self._serializer.serialize(
            request.job_id,
            request.capability,
            payload,
            priority=request.priority,
            policy=request.policy,
            format=format,
        )

        with self._lock:
            if request.job_id in self._held:
                raise ValueError(f"job '{request.job_id}' already holds a worker slot; release or cancel it first")
            self._remove_from_queue(request.job_id)
            self._finished.pop(request.job_id, None)
            self._requests[request.job_id] = request
            self._serialized[request.job_id] = task
            worker = self.select_worker(request)
            if worker is None and len(self._queued) >= self._max_queue_depth:
                self._requests.pop(request.job_id, None)
                self._serialized.pop(request.job_id, None)
                self._rejected += 1
                raise DispatcherOverloadedError(len(self._queued), self._max_queue_depth)
            if worker is None:
                self._enqueue(request.job_id)
                result = DispatchResult(
                    job_id=request.job_id,
                    worker_id=None,
                    status="queued",
                    assigned_at=None,
                    reason="no available worker with required capability",
                )
            else:
                self._acquire(request.job_id, worker.worker_id)
                result = DispatchResult(
                    job_id=request.job_id,
                    worker_id=worker.worker_id,
                    status="dispatched",
                    assigned_at=datetime.now(timezone.utc),
                    reason=None,
                )
            self._dispatches[request.job_id] = result
            return result

    def reassign(self, job_id: str) -> DispatchResult:
        with self._lock:
            request = self._requests.get(job_id)
            previous = self._dispatches.get(job_id)
            if request is None or previous is None:
                raise KeyError(job_id)

            self._free(job_id)
            self._remove_from_queue(job_id)

            worker = self.select_worker(request)
            if worker is None:
                self._enqueue(job_id)
                result = DispatchResult(
                    job_id=job_id,
                    worker_id=None,
                    status="queued",
                    assigned_at=None,
                    reason="no available worker with required capability",
                )
            else:
                self._acquire(job_id, worker.worker_id)
                result = DispatchResult(
                    job_id=job_id,
                    worker_id=worker.worker_id,
                    status="dispatched",
                    assigned_at=datetime.now(timezone.utc),
                    reason=None,
                )
            self._dispatches[job_id] = result
            return result

    def cancel(self, job_id: str) -> bool:
        """Abandon a job: release any held worker load and discard its dispatch history."""
        with self._lock:
            previous = self._dispatches.get(job_id)
            if previous is None:
                return False
            self._free(job_id)
            self._remove_from_queue(job_id)
            self._dispatches.pop(job_id, None)
            self._requests.pop(job_id, None)
            self._serialized.pop(job_id, None)
            self._finished.pop(job_id, None)
            return True

    def jobs_on_worker(self, worker_id: str) -> list:
        """Ids of the jobs currently holding a slot on ``worker_id``."""
        with self._lock:
            return self._jobs_on_worker(worker_id)

    def remove_worker(self, worker_id: str, *, reassign: bool = False, registry=None) -> dict:
        """Unregister a worker without stranding the jobs it holds.

        With jobs still assigned, removal is refused (WorkerHasJobsError) unless ``reassign`` is set; then the
        worker is unregistered first, so it can no longer be chosen, and each of its jobs is moved to another
        eligible worker or back to the queue (whatever its depth: an accepted job is never dropped). The check,
        the removal and the reassignment happen under the dispatcher's lock, so a concurrent dispatch cannot
        place a new job on the worker in between. Returns ``{"removed": bool, "reassigned": [...]}``; removed is
        False when the worker was not registered.
        """
        registry = registry if registry is not None else self._discovery.registry
        with self._lock:
            jobs = self._jobs_on_worker(worker_id)
            if jobs and not reassign:
                raise WorkerHasJobsError(worker_id, jobs)
            removed = registry.unregister(worker_id)
            moved = []
            for job_id in jobs:
                self._free(job_id)
                self._remove_from_queue(job_id)
                request = self._requests[job_id]
                worker = self.select_worker(request)
                reason = f"worker '{worker_id}' was removed"
                if worker is None:
                    self._enqueue(job_id)
                    result = DispatchResult(
                        job_id=job_id, worker_id=None, status="queued", assigned_at=None,
                        reason=f"{reason}; no available worker with required capability",
                    )
                else:
                    self._acquire(job_id, worker.worker_id)
                    result = DispatchResult(
                        job_id=job_id, worker_id=worker.worker_id, status="dispatched",
                        assigned_at=datetime.now(timezone.utc), reason=reason,
                    )
                self._dispatches[job_id] = result
                moved.append(result.to_dict())
            if removed or jobs:
                self._discovery.forget(worker_id)
            return {"worker_id": worker_id, "removed": removed, "reassigned": moved}

    def _jobs_on_worker(self, worker_id: str) -> list:
        return sorted(
            job_id
            for job_id in self._held
            if (dispatch := self._dispatches.get(job_id)) is not None and dispatch.worker_id == worker_id
        )

    def release(self, job_id: str) -> bool:
        """Free the worker slot held by a finished job, keeping its dispatch history intact."""
        with self._lock:
            freed = self._free(job_id)
            if freed:
                self._finished[job_id] = None
                self._evict_history()
            return freed

    def dequeue(self, job_id: str) -> bool:
        """Drop a still-waiting job from the queue, keeping its dispatch history.

        Used when a queued job reaches a terminal state without ever being placed, so it
        does not linger in the queue (and in its depth) after it has already finished.
        """
        with self._lock:
            if job_id not in self._queued:
                return False
            self._remove_from_queue(job_id)
            return True

    def queue_status(self) -> list:
        with self._lock:
            queued = sorted(entry for entry in self._queue if self._queued.get(entry[2]) == entry[1])
            requests = {job_id: self._requests[job_id] for _, _, job_id in queued}
        statuses = []
        for position, (_, _, job_id) in enumerate(queued):
            request = requests[job_id]
            statuses.append(
                {
                    "job_id": job_id,
                    "capability": request.capability,
                    "priority": request.priority,
                    "policy": request.policy,
                    "position": position,
                }
            )
        return statuses

    def stats(self) -> dict:
        """Current queue depth, its limit and how much work has been refused so far."""
        with self._lock:
            return {
                "queue_depth": len(self._queued),
                "queue_limit": self._max_queue_depth,
                "rejected": self._rejected,
                "tracked_jobs": len(self._dispatches),
                "history_limit": self._max_history,
            }

    def get_dispatch(self, job_id: str) -> Optional[DispatchResult]:
        return self._dispatches.get(job_id)

    def get_serialized_task(self, job_id: str) -> Optional[SerializedTask]:
        return self._serialized.get(job_id)

    def _acquire(self, job_id: str, worker_id: str) -> None:
        self._discovery.increment_load(worker_id)
        self._held.add(job_id)

    def _free(self, job_id: str) -> bool:
        """Release the worker slot held by ``job_id``. Returns False if it held none."""
        if job_id not in self._held:
            return False
        self._held.discard(job_id)
        previous = self._dispatches.get(job_id)
        if previous is not None and previous.worker_id is not None:
            self._discovery.decrement_load(previous.worker_id)
        return True

    def _enqueue(self, job_id: str) -> None:
        self._seq += 1
        self._queued[job_id] = self._seq
        heapq.heappush(self._queue, (-self._requests[job_id].priority, self._seq, job_id))

    def _remove_from_queue(self, job_id: str) -> None:
        if self._queued.pop(job_id, None) is None:
            return
        # Lazy deletion keeps removal O(1); compact once stale entries dominate the heap.
        if len(self._queue) > 2 * len(self._queued) + 64:
            self._queue = [e for e in self._queue if self._queued.get(e[2]) == e[1]]
            heapq.heapify(self._queue)

    def _evict_history(self) -> None:
        while len(self._finished) > self._max_history:
            job_id, _ = self._finished.popitem(last=False)
            if job_id in self._held or job_id in self._queued:
                continue
            self._dispatches.pop(job_id, None)
            self._requests.pop(job_id, None)
            self._serialized.pop(job_id, None)


_job_dispatcher = DistributedJobDispatcher(get_worker_discovery_service())


def get_job_dispatcher() -> DistributedJobDispatcher:
    return _job_dispatcher


router = APIRouter(prefix="/cluster/dispatch", tags=["job-dispatcher"])


@router.post("")
def dispatch_endpoint(
    payload: dict,
    dispatcher: DistributedJobDispatcher = Depends(get_job_dispatcher),
) -> dict:
    try:
        request = DispatchRequest(
            job_id=payload["job_id"],
            capability=payload["capability"],
            priority=payload.get("priority", 0),
            policy=payload.get("policy", "least_loaded"),
        )
        result = dispatcher.dispatch(
            request,
            payload=payload.get("payload"),
            format=payload.get("format", "json"),
        )
    except DispatcherOverloadedError as exc:
        return JSONResponse(
            status_code=503,
            content={"detail": str(exc), "queue_depth": exc.depth, "queue_limit": exc.limit},
            headers={"Retry-After": "5"},
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return result.to_dict()


@router.get("/stats")
def dispatch_stats_endpoint(
    dispatcher: DistributedJobDispatcher = Depends(get_job_dispatcher),
) -> dict:
    return dispatcher.stats()


@router.get("/queue")
def queue_status_endpoint(
    dispatcher: DistributedJobDispatcher = Depends(get_job_dispatcher),
) -> list:
    return dispatcher.queue_status()


@router.get("/{job_id}")
def get_dispatch_endpoint(
    job_id: str,
    dispatcher: DistributedJobDispatcher = Depends(get_job_dispatcher),
) -> dict:
    result = dispatcher.get_dispatch(job_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"job '{job_id}' not found")
    return result.to_dict()


@router.post("/reassign")
def reassign_endpoint(
    payload: dict,
    dispatcher: DistributedJobDispatcher = Depends(get_job_dispatcher),
) -> dict:
    job_id = payload.get("job_id")
    if not job_id:
        raise HTTPException(status_code=422, detail="job_id is required")
    try:
        result = dispatcher.reassign(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"job '{job_id}' not found")
    return result.to_dict()
