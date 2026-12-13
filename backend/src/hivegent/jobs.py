"""Generic in-process background-job framework.

A reusable layer for running asynchronous work off the request path with
live status, bounded document concurrency, cooperative cancellation, and a
per-owner event feed.  A feature submits a coroutine plus metadata; the
manager runs it as a task of :data:`~hivegent.aio.background`, tracks its lifecycle, and
broadcasts every state change to subscribers (the SSE feed consumes
these).

The feed also carries :class:`~hivegent.tools.changes.WorkspaceChanged`,
:class:`ConversationsChanged`, :class:`SkillsChanged`, and :class:`SourceChanged`, so a client
learns that its state changed through the one channel it already watches
instead of a second push mechanism invented per feature.  :meth:`JobManager.publish` reaches every subscription
of one owner, and a subscription also follows the workspaces its owner may
read, for which :meth:`JobManager.notify` offers each one the event those
let it see, whoever caused the change.

The registry is in-memory only: jobs do not survive a process restart.
Each feature keeps its own durable state consistent when a job is
cancelled or fails, e.g. the document pipeline rolls its workspace and
SQL writes back.  The framework itself knows nothing about documents; it
carries only generic, JSON-serialisable status fields so any subsystem
can reuse it.
"""

import contextlib
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal, TypedDict, Unpack
from uuid import UUID

import anyio
from anyio import TaskHandle
from anyio.streams.memory import MemoryObjectSendStream
from exar.helpers import new_id

from .aio import background
from .audit import audit
from .auth import Lease, leases
from .config import settings
from .shared.l10n import Localized
from .shared.models import ApiModel
from .store import User
from .tools.changes import WorkspaceChanged

__all__ = [
    "ADMINS",
    "ConversationActivity",
    "ConversationsChanged",
    "FeedEvent",
    "FeedReady",
    "JobContext",
    "JobManager",
    "JobProgress",
    "JobStatus",
    "JobView",
    "JobWork",
    "Reservation",
    "SkillsChanged",
    "SourceChanged",
    "manager",
]

logger = logging.getLogger(__name__)

ADMINS = "role:admin"
"""The owner of what every admin follows, such as a source's sync, which no user id can name."""


def _owners(user: User) -> frozenset[str]:
    """Whose jobs and events a person may follow or cancel."""
    user.require_person()

    return frozenset({user.id, ADMINS} if user.is_admin else {user.id})


JobStatus = Literal["queued", "running", "succeeded", "failed", "cancelled"]

_TERMINAL: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})

_JOB_FAILED = Localized(en="Job failed", de="Auftrag fehlgeschlagen")
_AUTHORIZATION_EXPIRED = Localized(
    en="The sign-in that queued this job expired, please try again",
    de="Die Anmeldung, die diesen Auftrag eingereiht hat, ist abgelaufen, bitte erneut versuchen",
)


class JobProgress(ApiModel, frozen=True):
    """Discrete progress of a job, e.g. files processed in a collection."""

    current: int
    total: int


def _percent(progress: JobProgress) -> int:
    """Integer completion percent, used to coalesce high-frequency updates."""
    if progress.total <= 0:
        return 100
    return progress.current * 100 // progress.total


def _error_message(exc: BaseException) -> str:
    """Human-readable message for a failed job, without coupling to a framework.

    Prefers a ``detail`` attribute (so a FastAPI ``HTTPException`` surfaces its
    message instead of the ``"<status>: <detail>"`` ``str()`` form) and falls
    back to ``str(exc)``.  The job task inherits the submitting request's
    context, so the fallback reads that request's language.
    """
    detail = getattr(exc, "detail", None)
    return str(detail) if detail else (str(exc) or _JOB_FAILED.current)


class JobView(ApiModel, frozen=True):
    """Immutable, JSON-serialisable snapshot of a job, used as the wire model.

    The single shape the SSE feed and REST listing emit and the client
    renders.  Carries only generic fields so the same model serves every
    feature that submits jobs.

    ``created_at``/``updated_at`` are monotonic timestamps (:func:`time.monotonic`),
    used purely to order snapshots and drop stale ones.  They are never displayed as
    wall-clock time, so a backward clock adjustment cannot freeze a job's UI.
    """

    id: str
    kind: str
    title: str
    status: JobStatus
    created_at: float
    updated_at: float
    stage: str | None = None
    progress: JobProgress | None = None
    error: str | None = None


class FeedReady(ApiModel, frozen=True):
    """Sentinel marking the end of a subscription's initial replay.

    Emitted once, after every retained job has been replayed on connect and
    before any live change, so a (re)connecting client can tell the seed of
    current state apart from later transitions: it can show jobs that were
    already running without re-announcing them, and ignore jobs that finished
    before it connected instead of flashing a stale completion.
    """

    type: Literal["ready"] = "ready"


class ConversationsChanged(ApiModel, frozen=True):
    """Marks a change to the owner's conversations, which a client lists again."""

    type: Literal["conversations-changed"] = "conversations-changed"


class ConversationActivity(ApiModel, frozen=True):
    """Marks a turn starting or the delegated tasks changing in one of the owner's conversations.

    A client showing the conversation follows a turn it did not start, such as
    one a finished task woke, and reads the tasks again.
    """

    type: Literal["conversation-activity"] = "conversation-activity"
    conversation_id: UUID
    kind: Literal["turn", "tasks"]


class SkillsChanged(ApiModel, frozen=True):
    """Marks a change to a skill library the subscriber sees, whose list a client reads again."""

    type: Literal["skills-changed"] = "skills-changed"


class SourceChanged(ApiModel, frozen=True):
    """Marks a change to the sync state of a source, which an admin's client lists again."""

    type: Literal["source-changed"] = "source-changed"


type FeedEvent = (
    JobView
    | FeedReady
    | WorkspaceChanged
    | ConversationsChanged
    | ConversationActivity
    | SkillsChanged
    | SourceChanged
)


class _Changes(TypedDict, total=False):
    """The fields of a job's snapshot that a transition changes."""

    status: JobStatus
    stage: str | None
    progress: JobProgress | None
    error: str | None


@dataclass(slots=True, eq=False)
class _Job:
    """Mutable runtime record: the current wire snapshot plus its control fields.

    The owner is used for access control and the task for cancellation,
    neither of which crosses the wire.
    """

    view: JobView
    owner: str
    spooled: int = 0
    task: TaskHandle[None] | None = None

    def update(self, **changes: Unpack[_Changes]) -> None:
        """Replace the snapshot with one carrying *changes*, so a published one stays frozen at its moment."""
        self.view = self.view.model_copy(update={**changes, "updated_at": monotonic()})


@dataclass(slots=True, frozen=True, eq=False)
class _Subscription:
    """Whose jobs a feed subscription receives, the workspaces it follows, and its queue."""

    owners: frozenset[str]
    follows: frozenset[str]
    send: MemoryObjectSendStream[FeedEvent]

    def enqueue(self, event: FeedEvent) -> None:
        """Close a full feed so the client reconnects and refreshes missed changes."""
        try:
            self.send.send_nowait(event)
        except anyio.WouldBlock:
            self.send.close()
        except anyio.ClosedResourceError:
            pass  # The subscriber is draining the last events before reconnecting.


@dataclass(slots=True, frozen=True)
class JobContext:
    """Handle a running job uses to report its progress.

    Cancellation is delivered as anyio's cancellation raised into the work
    coroutine, which rolls its own side effects back before re-raising,
    awaiting only in a shielded scope, since every other await is cancelled too.
    """

    _job: _Job
    _notify: Callable[[_Job], None]

    def set_stage(self, stage: str) -> None:
        """Set the human-readable stage label and broadcast the change."""
        self._job.update(stage=stage)
        self._notify(self._job)

    def set_progress(self, current: int, total: int) -> None:
        """Set discrete progress, broadcasting only when the percent advances.

        The stored progress is always fresh, but a snapshot is pushed to
        subscribers only when the integer percent changes or the work
        completes, so a 10k-file job emits ~100 updates instead of 10k while
        still converging on the final count.
        """
        previous = self._job.view.progress
        progress = JobProgress(current=current, total=total)
        self._job.update(progress=progress)
        if (
            current >= total
            or previous is None
            or _percent(previous) != _percent(progress)
        ):
            self._notify(self._job)


type JobWork = Callable[[JobContext], Awaitable[None]]


@dataclass(slots=True, frozen=True, eq=False)
class Reservation:
    """The room of a job that has not been submitted yet, held until :meth:`JobManager.release`."""

    owner: str
    spooled: int


_JOB: ContextVar[tuple[_Job, Lease] | None] = ContextVar("_JOB", default=None)
"""The job the current task runs and the lease of its owner, which each of its document slots checks."""


@dataclass(slots=True)
class _DocumentSlot:
    """Copied task contexts share the count of active document scopes."""

    semaphore: anyio.Semaphore
    users: int = 0


_SLOT: ContextVar[_DocumentSlot | None] = ContextVar("_SLOT", default=None)


@dataclass(slots=True)
class JobManager:
    """In-memory registry that runs, tracks, and broadcasts jobs.

    Instantiable so tests get an isolated manager; the process shares the
    module-level :data:`manager` singleton.
    Jobs start at once, while ``max_concurrency`` bounds the documents they and
    every source sync process at a time (:meth:`document`), so a job of one file
    and a collection of many share the same slots.  A job reads and writes the
    workspaces only inside a slot, each of which checks its lease.
    """

    max_concurrency: int = field(default_factory=lambda: settings.jobs.max_concurrency)
    retain_seconds: float = field(default_factory=lambda: settings.jobs.retain_seconds)
    queue_maxsize: int = field(default_factory=lambda: settings.jobs.queue_maxsize)
    max_owner_jobs: int = field(default_factory=lambda: settings.jobs.max_owner_jobs)
    max_owner_spool_bytes: int = field(
        default_factory=lambda: settings.jobs.max_owner_spool_bytes
    )
    # Per owner, its jobs by id in the order they came, so a lookup by id
    # never reaches another owner's job.
    _jobs: dict[str, dict[str, _Job]] = field(default_factory=dict, init=False)
    _subscribers: list[_Subscription] = field(default_factory=list, init=False)
    _reservations: list[Reservation] = field(default_factory=list, init=False)
    _slots: anyio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        self._slots = anyio.Semaphore(self.max_concurrency)

    def submit(
        self,
        *,
        kind: str,
        title: str,
        owner: User,
        work: JobWork,
        on_settled: Callable[[], None] | None = None,
        spooled: int = 0,
    ) -> JobView:
        """Register *work* as a job and start it; return its initial snapshot.

        The job runs as a detached task bounded by the concurrency limit,
        independent of any request, so a client disconnect never aborts it.
        *on_settled* runs once the job reaches a terminal state through any
        path (success, failure, or a cancel even before it started), so a
        feature can release resources tied to the job (e.g. a spooled payload
        of *spooled* bytes, which :meth:`admits` counts until then).
        It holds a lease of *owner*'s grants until it settled, which every
        request of *owner* renews (:class:`~hivegent.auth.Lease`), so one
        whose lease lapsed fails at its next document instead of acting on
        grants no token vouches for.
        """
        owner.require_person()
        self._prune()
        now = monotonic()
        job = _Job(
            JobView(
                id=new_id(),
                kind=kind,
                title=title,
                status="queued",
                created_at=now,
                updated_at=now,
            ),
            owner.id,
            spooled,
        )
        self._jobs.setdefault(owner.id, {})[job.view.id] = job
        job.task = background.start(self._run(job, work, owner, on_settled))
        self._publish(job)
        return job.view

    def publish(self, owner: str, event: FeedEvent) -> None:
        """Send *event* to every subscription following *owner*'s jobs.

        Transient like :meth:`notify`.
        """
        for subscription in self._subscribers:
            if owner in subscription.owners:
                subscription.enqueue(event)

    def notify(self, event_for: Callable[[frozenset[str]], FeedEvent | None]) -> None:
        """Offer every subscription what *event_for* derives from the workspaces it follows.

        Transient: a reconnecting client re-reads the scopes it holds, so
        nothing missed while disconnected is lost.
        """
        for subscription in self._subscribers:
            if (event := event_for(subscription.follows)) is not None:
                subscription.enqueue(event)

    @contextlib.asynccontextmanager
    async def document(self) -> AsyncGenerator[None]:
        """Hold one of the ``max_concurrency`` slots of a document, from reading it through embedding its chunks.

        Re-entrant: inside a slot, and in the tasks started there, which work on
        the same document, it holds no other.  Each slot of a job checks the
        lease of its owner, so a job whose grants lapsed fails before its next
        document rather than acting on them, and the first one starts it.
        """
        slot = _SLOT.get()

        if slot is None or slot.semaphore is not self._slots or not slot.users:
            await self._slots.acquire()
            slot = _DocumentSlot(self._slots)

        slot.users += 1

        try:
            if slot.users == 1 and (current := _JOB.get()) is not None:
                job, lease = current
                starts = job.view.status == "queued"

                if lease.expired or starts:
                    audit(
                        "authorization",
                        "deny" if lease.expired else "allow",
                        surface="job",
                        principal=lease.principal.kind,
                        operation="lease",
                    )

                if lease.expired:
                    raise PermissionError(_AUTHORIZATION_EXPIRED.current)

                if starts:
                    job.update(status="running")
                    self._publish(job)

            with _SLOT.set(slot):
                yield
        finally:
            slot.users -= 1

            if not slot.users:
                self._slots.release()

    async def _run(
        self,
        job: _Job,
        work: JobWork,
        owner: User,
        on_settled: Callable[[], None] | None,
    ) -> None:
        """Run *work* as *job*, recording its terminal state however it ends, a cancel before it started included."""
        try:
            with leases.hold(owner) as lease:
                # The task's own context, which the tasks of its documents copy.
                _JOB.set((job, lease))
                _SLOT.set(None)
                await work(JobContext(job, self._publish))
        except anyio.get_cancelled_exc_class():
            job.update(status="cancelled")

            raise
        except Exception as exc:
            logger.exception("Job %s (%s) failed", job.view.id, job.view.kind)
            job.update(status="failed", error=_error_message(exc))
        else:
            job.update(status="succeeded")
        finally:
            self._settle(job, on_settled)

    def _settle(self, job: _Job, on_settled: Callable[[], None] | None) -> None:
        """Finalize *job* once it reached its terminal state."""
        if on_settled is not None:
            try:
                on_settled()
            except Exception:
                logger.exception(
                    "Job %s (%s) finalizer failed", job.view.id, job.view.kind
                )

        self._publish(job)
        self._prune()

    def cancel(self, user: User, job_id: str) -> bool:
        """Request cancellation of a job visible to *user*, returning whether it was live."""
        job = next(
            (
                job
                for owner in _owners(user)
                if (job := self._jobs.get(owner, {}).get(job_id))
            ),
            None,
        )
        if job is None or job.task is None:
            return False
        if job.view.status in _TERMINAL:
            return False
        job.task.cancel()
        return True

    def admits(self, owner: str, spooled: int) -> bool:
        """Whether *owner* may submit one more job spooling *spooled* bytes.

        Only unfinished jobs and reservations count, against ``max_owner_jobs``
        and, by the bytes they hold spooled, against ``max_owner_spool_bytes``.
        """
        held = [
            *(job.spooled for job in self._unfinished(owner)),
            *(r.spooled for r in self._reservations if r.owner == owner),
        ]

        return (
            len(held) < self.max_owner_jobs
            and sum(held) + spooled <= self.max_owner_spool_bytes
        )

    def reserve(self, owner: str, spooled: int) -> Reservation | None:
        """Hold the room :meth:`admits` found for a job spooling *spooled* bytes, ``None`` without any.

        Admitting and holding take one synchronous step, so concurrent requests
        cannot all pass before the first one submitted.  The holder submits its
        job and then calls :meth:`release`, with no await between, or on any error.
        """
        if not self.admits(owner, spooled):
            return None

        reservation = Reservation(owner, spooled)
        self._reservations.append(reservation)

        return reservation

    def release(self, reservation: Reservation) -> None:
        """Give back what *reservation* held."""
        self._reservations.remove(reservation)

    async def cancel_owner(self, owner: User) -> None:
        """Cancel every unfinished job of *owner* and wait until each settled."""
        owner.require_person()
        tasks = [job.task for job in self._unfinished(owner.id) if job.task is not None]

        for task in tasks:
            task.cancel()

        for task in tasks:
            await task.wait()

    def list_jobs(self, user: User) -> list[JobView]:
        """Return every known job visible to *user*, oldest first."""
        return self._snapshots(_owners(user))

    async def subscribe(self, user: User) -> AsyncGenerator[FeedEvent]:
        """Yield snapshots of the jobs visible to *user*, a :class:`FeedReady`
        marker, then each change and the events for their workspaces.

        Both active and recently-settled jobs are replayed on connect: a client
        that dropped while a job finished would otherwise never receive the
        terminal transition, leaving its tray or an awaiting caller stuck on the
        last in-flight snapshot. Terminal jobs are retained (see :meth:`_prune`),
        so re-sending them lets a (re)connecting client converge on the true
        state; the client treats a terminal snapshot it already handled as a
        no-op, firing its settle handlers only on the first transition.

        The :class:`FeedReady` sentinel terminates the seed so the client can
        tell the replay of current state apart from later live transitions,
        e.g. to show already-running jobs without re-announcing them and to
        ignore jobs that finished before it connected.

        The subscriber is registered and seeded synchronously before the first
        suspension; the ``finally`` unsubscribes when the consumer closes the
        generator (e.g. via :func:`contextlib.aclosing`).
        """
        owners = _owners(user)
        follows = frozenset(store.store_key for store in user.workspaces())
        send, receive = anyio.create_memory_object_stream[FeedEvent](self.queue_maxsize)
        subscription = _Subscription(owners, follows, send)
        self._subscribers.append(subscription)

        try:
            with send, receive:
                for snapshot in self._snapshots(owners):
                    yield snapshot

                yield FeedReady()

                async for event in receive:
                    yield event
        finally:
            self._subscribers.remove(subscription)

    def _unfinished(self, owner: str) -> list[_Job]:
        """The jobs of *owner* that are still queued or running."""
        return [
            job
            for job in self._jobs.get(owner, {}).values()
            if job.view.status not in _TERMINAL
        ]

    def _snapshots(self, owners: Collection[str]) -> list[JobView]:
        views = (
            job.view for owner in owners for job in self._jobs.get(owner, {}).values()
        )

        return sorted(views, key=lambda view: view.created_at)

    def _publish(self, job: _Job) -> None:
        self.publish(job.owner, job.view)

    def _prune(self) -> None:
        cutoff = monotonic() - self.retain_seconds

        for owner, jobs in list(self._jobs.items()):
            for job_id, job in list(jobs.items()):
                if job.view.status in _TERMINAL and job.view.updated_at < cutoff:
                    del jobs[job_id]

            if not jobs:
                del self._jobs[owner]


manager = JobManager()
