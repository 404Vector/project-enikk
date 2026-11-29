"""Test support: in-memory adapters, builders and a port conformance suite.

The conformance checks run against every ``UnitOfWork`` implementation
(in-memory here, SQL in persistence-sql), so all of them behave alike.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Self

from enikk_contracts.agents import AgentDefinition, Execution, PromptRef
from enikk_contracts.approvals import ChecksFailed, PullRequestCard
from enikk_contracts.common import ConnectorKind, ConversationRef, Engine
from enikk_contracts.digests import DigestStatus
from enikk_contracts.memory import NoteChangeAction, NoteChangeStatus
from enikk_contracts.outbox import OutboundKind
from enikk_contracts.prompts import PromotionStatus
from enikk_contracts.schedules import (
    InputKind,
    OutputKind,
    RunStatus,
    ScheduleInput,
    ScheduleOutput,
    ScheduleSpec,
    ScheduleState,
    Timing,
)
from enikk_contracts.tasks import HELD_EVENT_PREFIX, TaskStatus
from enikk_contracts.transcripts import TranscriptKey
from enikk_core_domain.asks import AskedWork
from enikk_core_domain.deployments import AppBaseline, DeploymentWatch
from enikk_core_domain.digests import ConversationDigest
from enikk_core_domain.errors import AuthenticationError, ConcurrentUpdateError
from enikk_core_domain.memory import NoteChange, VaultNote
from enikk_core_domain.model import (
    Approval,
    ApprovalState,
    Attachment,
    Dispatch,
    Notice,
    NoticeStatus,
    OutboxFile,
    OutboxMessage,
    OutboxStatus,
    ReviewMessageRef,
    Session,
    Task,
)
from enikk_core_domain.prompts import PromptPromotion
from enikk_core_domain.schedules import Schedule, ScheduleRun
from enikk_core_domain.transcripts import MAIN_SUBPATH, entry_uuid, new_entries

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
    from types import TracebackType

    from pydantic import SecretStr

    from enikk_contracts.credentials import CredentialName
    from enikk_contracts.transcripts import TranscriptEntry
    from enikk_core_domain.auth import ServiceIdentity
    from enikk_core_domain.ports import UnitOfWork, UnitOfWorkFactory

T0 = datetime(2026, 1, 1, tzinfo=UTC)

# ---------------------------------------------------------------- builders


def agent(
    name: str = "assistant",
    engine: Engine = Engine.CLAUDE,
    execution: Execution = Execution.SHARED,
) -> AgentDefinition:
    return AgentDefinition(
        name=name,
        description=f"{name} for tests",
        engine=engine,
        execution=execution,
        prompt=PromptRef(name=name, label="production"),
    )


def conversation(thread: str = "1.0", channel: str = "C1") -> ConversationRef:
    return ConversationRef(connector=ConnectorKind.SLACK, channel=channel, thread=thread)


def session(*, thread: str = "1.0", engine: Engine = Engine.CLAUDE, now: datetime = T0) -> Session:
    return Session.start(
        session_id=uuid.uuid4(),
        conversation=conversation(thread),
        agent=agent(engine=engine),
        now=now,
    )


def task(
    owner: Session,
    *,
    event: str | None = None,
    now: datetime = T0,
    execution: Execution = Execution.SHARED,
) -> Task:
    return Task.enqueue(
        task_id=uuid.uuid4(),
        session=owner,
        source_event_id=event or f"ev-{uuid.uuid4()}",
        text="hello",
        max_attempts=3,
        now=now,
        execution=execution,
    )


def outbox_message(owner: Session, related: Task, *, now: datetime = T0) -> OutboxMessage:
    return OutboxMessage(
        id=uuid.uuid4(),
        task_id=related.id,
        source_event_id=related.source_event_id,
        conversation=owner.conversation,
        kind=OutboundKind.REPLY,
        text="hi there",
        created_at=now,
    )


# ---------------------------------------------------------------- in-memory adapters


class InMemoryDatabase:
    """Committed state shared by every ``InMemoryUnitOfWork`` created from it."""

    def __init__(self) -> None:
        self.sessions: dict[uuid.UUID, Session] = {}
        self.tasks: dict[uuid.UUID, Task] = {}
        self.outbox: dict[uuid.UUID, OutboxMessage] = {}
        self.outbox_files: dict[uuid.UUID, OutboxFile] = {}
        self.attachments: dict[tuple[uuid.UUID, int], Attachment] = {}
        self.transcripts: dict[_Slot, tuple[TranscriptEntry, ...]] = {}
        self.dispatches: dict[uuid.UUID, Dispatch] = {}
        self.approvals: dict[uuid.UUID, Approval] = {}
        self.notices: dict[uuid.UUID, Notice] = {}
        self.deployment_watch: DeploymentWatch | None = None
        self.vault: dict[str, VaultNote] = {}
        self.review_messages: dict[tuple[str, int], ReviewMessageRef] = {}
        self.status_cards: dict[tuple[str, int], ReviewMessageRef] = {}
        self.prompt_promotions: dict[uuid.UUID, PromptPromotion] = {}
        self.note_changes: dict[uuid.UUID, NoteChange] = {}
        self.asks: dict[uuid.UUID, AskedWork] = {}
        self.digests: dict[date, ConversationDigest] = {}
        self.schedules: dict[uuid.UUID, Schedule] = {}
        self.schedule_runs: dict[tuple[uuid.UUID, datetime], ScheduleRun] = {}
        self.locks: dict[uuid.UUID, object] = {}

    def unit_of_work(self) -> InMemoryUnitOfWork:
        return InMemoryUnitOfWork(self)


class _Staged:
    def __init__(self, db: InMemoryDatabase) -> None:
        self.sessions = dict(db.sessions)
        self.tasks = dict(db.tasks)
        self.outbox = dict(db.outbox)
        self.outbox_files = dict(db.outbox_files)
        self.attachments = dict(db.attachments)
        self.transcripts = dict(db.transcripts)
        self.dispatches = dict(db.dispatches)
        self.approvals = dict(db.approvals)
        self.notices = dict(db.notices)
        self.deployment_watch = db.deployment_watch
        self.vault = dict(db.vault)
        self.review_messages = dict(db.review_messages)
        self.status_cards = dict(db.status_cards)
        self.prompt_promotions = dict(db.prompt_promotions)
        self.note_changes = dict(db.note_changes)
        self.asks = dict(db.asks)
        self.digests = dict(db.digests)
        self.schedules = dict(db.schedules)
        self.schedule_runs = dict(db.schedule_runs)


class _Digests:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def get_for_update(self, day: date) -> ConversationDigest | None:
        return self._s.digests.get(day)

    async def add(self, digest: ConversationDigest) -> None:
        if digest.day in self._s.digests:
            raise ConcurrentUpdateError(f"the summary of {digest.day} already exists")
        self._s.digests[digest.day] = digest

    async def update(self, digest: ConversationDigest) -> None:
        self._s.digests[digest.day] = digest

    async def in_status(self, status: DigestStatus) -> Sequence[ConversationDigest]:
        return sorted((d for d in self._s.digests.values() if d.status is status), key=_by_day)


def _by_day(digest: ConversationDigest) -> date:
    return digest.day


class _Schedules:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def get_for_update(self, name: str) -> Schedule | None:
        return next((s for s in self._s.schedules.values() if s.name == name), None)

    async def all(self, limit: int) -> Sequence[Schedule]:
        return sorted(self._s.schedules.values(), key=lambda s: s.name)[:limit]

    async def add(self, schedule: Schedule) -> None:
        if any(s.name == schedule.name for s in self._s.schedules.values()):
            raise ConcurrentUpdateError(f"schedule {schedule.name} already exists")
        self._s.schedules[schedule.id] = schedule

    async def update(self, schedule: Schedule) -> None:
        self._s.schedules[schedule.id] = schedule

    async def delete(self, schedule_id: uuid.UUID) -> None:
        self._s.schedules.pop(schedule_id, None)
        for key in [k for k in self._s.schedule_runs if k[0] == schedule_id]:
            del self._s.schedule_runs[key]


class _ScheduleRuns:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def get_for_update(self, schedule_id: uuid.UUID, slot: datetime) -> ScheduleRun | None:
        return self._s.schedule_runs.get((schedule_id, slot))

    async def add(self, run: ScheduleRun) -> None:
        if (run.schedule_id, run.slot) in self._s.schedule_runs:
            raise ConcurrentUpdateError(f"the run at {run.slot} already exists")
        self._s.schedule_runs[(run.schedule_id, run.slot)] = run

    async def update(self, run: ScheduleRun) -> None:
        self._s.schedule_runs[(run.schedule_id, run.slot)] = run

    async def latest(self, schedule_id: uuid.UUID, limit: int) -> Sequence[ScheduleRun]:
        runs = [r for r in self._s.schedule_runs.values() if r.schedule_id == schedule_id]
        return sorted(runs, key=lambda r: r.slot, reverse=True)[:limit]

    async def running(self, limit: int) -> Sequence[ScheduleRun]:
        runs = [r for r in self._s.schedule_runs.values() if r.status is RunStatus.RUNNING]
        return sorted(runs, key=lambda r: r.slot)[:limit]


class _ReviewMessages:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def get(self, repository: str, number: int) -> ReviewMessageRef | None:
        return self._s.review_messages.get((repository, number))

    async def put(self, ref: ReviewMessageRef) -> None:
        self._s.review_messages[(ref.repository, ref.number)] = ref


class _StatusCards:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def get(self, repository: str, number: int) -> ReviewMessageRef | None:
        return self._s.status_cards.get((repository, number))

    async def put(self, ref: ReviewMessageRef) -> None:
        self._s.status_cards[(ref.repository, ref.number)] = ref


class _PromptPromotions:
    def __init__(self, staged: _Staged) -> None:
        self._staged = staged

    async def add(self, promotion: PromptPromotion) -> None:
        self._staged.prompt_promotions[promotion.id] = promotion

    async def update(self, promotion: PromptPromotion) -> None:
        self._staged.prompt_promotions[promotion.id] = promotion

    async def get_for_update(self, promotion_id: uuid.UUID) -> PromptPromotion | None:
        return self._staged.prompt_promotions.get(promotion_id)


class _NoteChanges:
    def __init__(self, staged: _Staged) -> None:
        self._staged = staged

    async def add(self, change: NoteChange) -> None:
        self._staged.note_changes[change.id] = change

    async def update(self, change: NoteChange) -> None:
        self._staged.note_changes[change.id] = change

    async def get_for_update(self, change_id: uuid.UUID) -> NoteChange | None:
        return self._staged.note_changes.get(change_id)


class _Asks:
    def __init__(self, staged: _Staged) -> None:
        self._staged = staged

    async def add(self, asked: AskedWork) -> None:
        self._staged.asks[asked.id] = asked

    async def update(self, asked: AskedWork) -> None:
        self._staged.asks[asked.id] = asked

    async def get_for_update(self, request_id: uuid.UUID) -> AskedWork | None:
        return self._staged.asks.get(request_id)

    async def due(self, now: datetime, limit: int) -> list[AskedWork]:
        due = [a for a in self._staged.asks.values() if a.expired(now)]
        return sorted(due, key=lambda a: a.created_at)[:limit]


class _Vault:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def shas(self) -> dict[str, str]:
        return {path: note.blob_sha for path, note in self._s.vault.items()}

    async def upsert(self, note: VaultNote) -> None:
        self._s.vault[note.path] = note

    async def remove(self, paths: Sequence[str]) -> None:
        for path in paths:
            self._s.vault.pop(path, None)

    async def under(self, prefix: str) -> Sequence[VaultNote]:
        return sorted(
            (n for n in self._s.vault.values() if n.path.startswith(prefix)), key=lambda n: n.path
        )

    async def search(self, words: Sequence[str], limit: int) -> Sequence[VaultNote]:
        lowered = [w.lower() for w in words]
        found = [
            n
            for n in self._s.vault.values()
            if all(w in n.title.lower() or w in n.body.lower() for w in lowered)
        ]
        return sorted(found, key=lambda n: n.path)[:limit]


class _DeploymentWatch:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def load_for_update(self) -> DeploymentWatch | None:
        return self._s.deployment_watch

    async def save(self, watch: DeploymentWatch) -> None:
        self._s.deployment_watch = watch


class _Approvals:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def add(self, approval: Approval) -> None:
        self._s.approvals[approval.id] = approval

    async def update(self, approval: Approval) -> None:
        self._s.approvals[approval.id] = approval

    async def get_for_update(self, approval_id: uuid.UUID) -> Approval | None:
        return self._s.approvals.get(approval_id)

    async def find(self, repository: str, number: int, head_sha: str) -> Approval | None:
        return next(
            (
                a
                for a in self._s.approvals.values()
                if (a.repository, a.number, a.head_sha) == (repository, number, head_sha)
            ),
            None,
        )

    async def in_state(self, state: ApprovalState) -> Sequence[Approval]:
        found = [a for a in self._s.approvals.values() if a.state is state]
        return sorted(found, key=lambda a: (a.created_at, a.id))


class _Notices:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def add(self, notice: Notice) -> None:
        self._s.notices[notice.id] = notice

    async def pending(self, limit: int) -> Sequence[Notice]:
        found = [n for n in self._s.notices.values() if n.status is NoticeStatus.PENDING]
        return sorted(found, key=lambda n: (n.created_at, n.id))[:limit]

    async def get_many(self, notice_ids: Sequence[uuid.UUID]) -> Sequence[Notice]:
        wanted = set(notice_ids)
        return [n for n in self._s.notices.values() if n.id in wanted]

    async def recent_of_kinds(self, kinds: Sequence[str], limit: int) -> Sequence[Notice]:
        found = [n for n in self._s.notices.values() if n.body.kind in kinds]
        return sorted(found, key=lambda n: (n.created_at, n.id), reverse=True)[:limit]

    async def update(self, notice: Notice) -> None:
        self._s.notices[notice.id] = notice


class _Dispatches:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def add(self, dispatch: Dispatch) -> None:
        self._s.dispatches[dispatch.id] = dispatch

    async def count_since(self, since: datetime) -> int:
        return sum(1 for d in self._s.dispatches.values() if d.created_at >= since)

    async def count_for(self, task_id: uuid.UUID) -> int:
        return sum(1 for d in self._s.dispatches.values() if d.task_id == task_id)


class _Sessions:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def get(self, session_id: uuid.UUID) -> Session | None:
        return self._s.sessions.get(session_id)

    async def find_by_conversation(self, conversation: ConversationRef) -> Session | None:
        return next((s for s in self._s.sessions.values() if s.conversation == conversation), None)

    async def add(self, session: Session) -> None:
        self._s.sessions[session.id] = session

    async def update(self, session: Session) -> None:
        self._s.sessions[session.id] = session


class _Tasks:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def get_for_update(self, task_id: uuid.UUID) -> Task | None:
        return self._s.tasks.get(task_id)

    async def find_by_source_event(self, event_id: str) -> Task | None:
        return next((t for t in self._s.tasks.values() if t.source_event_id == event_id), None)

    async def add_attachment(self, attachment: Attachment) -> None:
        self._s.attachments[(attachment.task_id, attachment.index)] = attachment

    async def attachment(self, task_id: uuid.UUID, index: int) -> Attachment | None:
        return self._s.attachments.get((task_id, index))

    async def attachments(self, task_id: uuid.UUID) -> Sequence[Attachment]:
        found = [a for (owner, _), a in self._s.attachments.items() if owner == task_id]
        return sorted(found, key=lambda a: a.index)

    async def update_attachment(self, attachment: Attachment) -> None:
        self._s.attachments[(attachment.task_id, attachment.index)] = attachment

    async def drop_attachments(self, task_id: uuid.UUID) -> None:
        for key in [k for k in self._s.attachments if k[0] == task_id]:
            del self._s.attachments[key]

    async def drop_attachments_before(self, cutoff: datetime) -> int:
        old = [k for k, a in self._s.attachments.items() if a.created_at < cutoff]
        for key in old:
            del self._s.attachments[key]
        return len(old)

    async def recent(
        self,
        since: datetime,
        limit: int,
        status: TaskStatus | None = None,
        agent: str | None = None,
    ) -> Sequence[Task]:
        found = [
            t
            for t in self._s.tasks.values()
            if t.created_at >= since
            and (status is None or t.status is status)
            and (agent is None or t.agent == agent)
        ]
        return sorted(found, key=lambda t: (t.created_at, t.id), reverse=True)[:limit]

    async def latest_in_session(self, session_id: uuid.UUID) -> Task | None:
        found = [t for t in self._s.tasks.values() if t.session_id == session_id]
        return max(found, key=lambda t: (t.created_at, t.id), default=None)

    async def created_between(self, start: datetime, end: datetime, limit: int) -> Sequence[Task]:
        found = [t for t in self._s.tasks.values() if start <= t.created_at < end]
        return sorted(found, key=lambda t: (t.created_at, t.id))[:limit]

    async def active_in_session(self, session_id: uuid.UUID) -> Sequence[Task]:
        found = [t for t in self._s.tasks.values() if t.session_id == session_id and not t.terminal]
        return sorted(found, key=lambda t: (t.created_at, t.id))

    async def add(self, task: Task) -> None:
        self._s.tasks[task.id] = task

    async def update(self, task: Task) -> None:
        self._s.tasks[task.id] = task


class _Outbox:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def add(self, message: OutboxMessage) -> None:
        self._s.outbox[message.id] = message

    async def posted_by_others(
        self, conversation: ConversationRef, session_id: uuid.UUID, since: datetime, limit: int
    ) -> Sequence[OutboxMessage]:
        found = [
            m
            for m in self._s.outbox.values()
            if m.conversation == conversation
            and m.created_at > since
            and (task := self._s.tasks.get(m.task_id)) is not None
            and task.session_id != session_id
            and m.kind is not OutboundKind.STARTED
        ]
        return sorted(found, key=lambda m: (m.created_at, m.id))[-limit:]

    async def pending(
        self, connector: ConnectorKind, limit: int, now: datetime | None = None
    ) -> Sequence[OutboxMessage]:
        found = [
            m
            for m in self._s.outbox.values()
            if m.status is OutboxStatus.PENDING
            and m.conversation.connector is connector
            and (m.not_before is None or (now is not None and m.not_before <= now))
        ]
        return sorted(found, key=lambda m: (m.created_at, m.id))[:limit]

    async def waiting(self, limit: int) -> Sequence[OutboxMessage]:
        found = [
            m
            for m in self._s.outbox.values()
            if m.status is OutboxStatus.PENDING and m.not_before is not None
        ]
        return sorted(found, key=lambda m: (m.not_before, m.id))[:limit]

    async def delete_pending(self, message_id: uuid.UUID) -> bool:
        message = self._s.outbox.get(message_id)
        if message is None or message.status is not OutboxStatus.PENDING:
            return False
        del self._s.outbox[message_id]
        self._s.outbox_files.pop(message_id, None)
        return True

    async def created_between(
        self, start: datetime, end: datetime, limit: int
    ) -> Sequence[OutboxMessage]:
        found = [m for m in self._s.outbox.values() if start <= m.created_at < end]
        return sorted(found, key=lambda m: (m.created_at, m.id))[:limit]

    async def get_many(
        self, connector: ConnectorKind, message_ids: Sequence[uuid.UUID]
    ) -> Sequence[OutboxMessage]:
        wanted = set(message_ids)
        return [
            m
            for m in self._s.outbox.values()
            if m.id in wanted and m.conversation.connector is connector
        ]

    async def update(self, message: OutboxMessage) -> None:
        self._s.outbox[message.id] = message

    async def add_file(self, file: OutboxFile) -> None:
        self._s.outbox_files[file.message_id] = file

    async def file(self, message_id: uuid.UUID) -> OutboxFile | None:
        return self._s.outbox_files.get(message_id)

    async def drop_file(self, message_id: uuid.UUID) -> None:
        self._s.outbox_files.pop(message_id, None)

    async def count_of_task(self, task_id: uuid.UUID, kind: OutboundKind) -> int:
        return sum(1 for m in self._s.outbox.values() if m.task_id == task_id and m.kind is kind)


type _Slot = tuple[uuid.UUID, str, str, str]


def _slot(session_id: uuid.UUID, key: TranscriptKey) -> _Slot:
    return (session_id, key.project_key, key.engine_session_id, key.subpath or MAIN_SUBPATH)


class _Transcripts:
    def __init__(self, staged: _Staged) -> None:
        self._s = staged

    async def append(
        self, session_id: uuid.UUID, key: TranscriptKey, entries: Sequence[TranscriptEntry]
    ) -> int:
        slot = _slot(session_id, key)
        stored = self._s.transcripts.get(slot, ())
        markers = (m for e in stored if (m := entry_uuid(e)) is not None)
        added = new_entries(entries, markers)
        self._s.transcripts[slot] = (*stored, *added)
        return len(added)

    async def stream(
        self, session_id: uuid.UUID, key: TranscriptKey
    ) -> AsyncIterator[TranscriptEntry]:
        for entry in self._s.transcripts.get(_slot(session_id, key), ()):
            yield entry

    async def subpaths(
        self, session_id: uuid.UUID, project_key: str, engine_session_id: str
    ) -> Sequence[str]:
        owner = (session_id, project_key, engine_session_id)
        return sorted({s[3] for s in self._s.transcripts if s[:3] == owner and s[3]})


class _Queue:
    def __init__(self, db: InMemoryDatabase, staged: _Staged, owner: object) -> None:
        self._db = db
        self._s = staged
        self._owner = owner

    def _locked_by_other(self, key: uuid.UUID) -> bool:
        holder = self._db.locks.get(key)
        return holder is not None and holder is not self._owner

    def _lock(self, *keys: uuid.UUID) -> None:
        for key in keys:
            self._db.locks[key] = self._owner

    def _eligible(self, candidate: Task, tasks: list[Task]) -> bool:
        if candidate.status is not TaskStatus.QUEUED:
            return False
        if self._locked_by_other(candidate.id) or self._locked_by_other(candidate.session_id):
            return False
        siblings = [t for t in tasks if t.session_id == candidate.session_id]
        if any(t.status is TaskStatus.LEASED for t in siblings):
            return False
        return not any(
            t.status is TaskStatus.QUEUED
            and (t.created_at, t.id) < (candidate.created_at, candidate.id)
            for t in siblings
        )

    def _ordered(self) -> list[Task]:
        return sorted(self._s.tasks.values(), key=lambda t: (t.created_at, t.id))

    async def claim_next(self, engine: Engine, held: uuid.UUID | None = None) -> Task | None:
        tasks = self._ordered()
        for candidate in tasks:
            if candidate.engine is not engine or candidate.execution is not Execution.SHARED:
                continue
            is_held = candidate.source_event_id.startswith(HELD_EVENT_PREFIX)
            if is_held != (held is not None) or (held is not None and candidate.id != held):
                continue
            if self._eligible(candidate, tasks):
                self._lock(candidate.id, candidate.session_id)
                return candidate
        return None

    async def next_isolated(self) -> Task | None:
        tasks = self._ordered()
        return next(
            (t for t in tasks if t.execution is Execution.ISOLATED and self._eligible(t, tasks)),
            None,
        )

    async def claim_isolated(self, task_id: uuid.UUID) -> Task | None:
        tasks = self._ordered()
        candidate = self._s.tasks.get(task_id)
        if candidate is None or candidate.execution is not Execution.ISOLATED:
            return None
        if not self._eligible(candidate, tasks):
            return None
        self._lock(candidate.id, candidate.session_id)
        return candidate

    async def claim_expired(self, now: datetime, limit: int) -> Sequence[Task]:
        found = [
            t
            for t in self._s.tasks.values()
            if t.status is TaskStatus.LEASED
            and t.lease is not None
            and t.lease.expired(now)
            and not self._locked_by_other(t.id)
        ]
        found.sort(key=lambda t: (t.lease.expires_at if t.lease else now, t.id))
        claimed = found[:limit]
        self._lock(*(t.id for t in claimed))
        return claimed


class InMemoryUnitOfWork:
    def __init__(self, db: InMemoryDatabase) -> None:
        self._db = db
        self._owner = object()
        self._staged = _Staged(db)
        self.sessions = _Sessions(self._staged)
        self.tasks = _Tasks(self._staged)
        self.outbox = _Outbox(self._staged)
        self.transcripts = _Transcripts(self._staged)
        self.dispatches = _Dispatches(self._staged)
        self.approvals = _Approvals(self._staged)
        self.notices = _Notices(self._staged)
        self.deployment_watch = _DeploymentWatch(self._staged)
        self.vault = _Vault(self._staged)
        self.review_messages = _ReviewMessages(self._staged)
        self.status_cards = _StatusCards(self._staged)
        self.prompt_promotions = _PromptPromotions(self._staged)
        self.note_changes = _NoteChanges(self._staged)
        self.asks = _Asks(self._staged)
        self.digests = _Digests(self._staged)
        self.schedules = _Schedules(self._staged)
        self.schedule_runs = _ScheduleRuns(self._staged)
        self.queue = _Queue(db, self._staged, self._owner)
        self.commits = 0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        for key in [k for k, holder in self._db.locks.items() if holder is self._owner]:
            del self._db.locks[key]

    async def commit(self) -> None:
        self._check_unique()
        self._db.sessions = dict(self._staged.sessions)
        self._db.tasks = dict(self._staged.tasks)
        self._db.outbox = dict(self._staged.outbox)
        self._db.outbox_files = dict(self._staged.outbox_files)
        self._db.attachments = dict(self._staged.attachments)
        self._db.transcripts = dict(self._staged.transcripts)
        self._db.dispatches = dict(self._staged.dispatches)
        self._db.approvals = dict(self._staged.approvals)
        self._db.notices = dict(self._staged.notices)
        self._db.deployment_watch = self._staged.deployment_watch
        self._db.vault = dict(self._staged.vault)
        self._db.review_messages = dict(self._staged.review_messages)
        self._db.status_cards = dict(self._staged.status_cards)
        self._db.prompt_promotions = dict(self._staged.prompt_promotions)
        self._db.note_changes = dict(self._staged.note_changes)
        self._db.asks = dict(self._staged.asks)
        self._db.digests = dict(self._staged.digests)
        self._db.schedules = dict(self._staged.schedules)
        self._db.schedule_runs = dict(self._staged.schedule_runs)
        self.commits += 1

    def _check_unique(self) -> None:
        sessions = {**self._db.sessions, **self._staged.sessions}.values()
        tasks = {**self._db.tasks, **self._staged.tasks}.values()
        if _has_duplicates([s.conversation for s in sessions]):
            raise ConcurrentUpdateError("a session for this conversation already exists")
        if _has_duplicates([t.source_event_id for t in tasks]):
            raise ConcurrentUpdateError("a task for this event already exists")
        approvals = {**self._db.approvals, **self._staged.approvals}.values()
        if _has_duplicates([(a.repository, a.number, a.head_sha) for a in approvals]):
            raise ConcurrentUpdateError("an approval for this commit already exists")


def _has_duplicates(values: Sequence[object]) -> bool:
    return len(set(values)) != len(values)


class StaticAgentCatalog:
    def __init__(self, *definitions: AgentDefinition) -> None:
        self._by_name = {d.name: d for d in definitions}

    def get(self, name: str) -> AgentDefinition | None:
        found = self._by_name.get(name)
        if found is not None:
            return found
        return next((d for d in self._by_name.values() if name in d.aliases), None)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_name))

    def remove(self, name: str) -> None:
        del self._by_name[name]

    def put(self, definition: AgentDefinition) -> None:
        self._by_name[definition.name] = definition


class StaticCredentialStore:
    def __init__(self, values: dict[CredentialName, SecretStr]) -> None:
        self.values = values

    def get(self, name: CredentialName) -> SecretStr | None:
        return self.values.get(name)


class StaticAuthenticator:
    """Accepts exactly the tokens it was given."""

    def __init__(self, tokens: dict[str, ServiceIdentity]) -> None:
        self._tokens = tokens

    async def authenticate(self, token: str) -> ServiceIdentity:
        identity = self._tokens.get(token)
        if identity is None:
            raise AuthenticationError("token rejected")
        return identity


# ---------------------------------------------------------------- conformance suite


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


async def check_round_trip(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    work = task(owner, event="ev-1")
    message = outbox_message(owner, work)
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(work)
        await uow.outbox.add(message)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.sessions.get(owner.id) == owner, "session by id")
        found = await uow.sessions.find_by_conversation(owner.conversation)
        _expect(found == owner, "session by conversation")
        _expect(await uow.tasks.get_for_update(work.id) == work, "task by id")
        _expect(await uow.tasks.find_by_source_event("ev-1") == work, "task by event")
        _expect(list(await uow.outbox.pending(ConnectorKind.SLACK, 10)) == [message], "pending")
        many = await uow.outbox.get_many(ConnectorKind.SLACK, [message.id, uuid.uuid4()])
        _expect(list(many) == [message], "get_many")


async def check_outbox_not_before(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    work = task(owner)
    now = datetime(2026, 11, 25, 12, tzinfo=UTC)
    later = outbox_message(owner, work).model_copy(
        update={"kind": OutboundKind.SCHEDULED, "not_before": now + timedelta(hours=1)}
    )
    sooner = outbox_message(owner, work).model_copy(
        update={"kind": OutboundKind.SCHEDULED, "not_before": now + timedelta(minutes=5)}
    )
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(work)
        await uow.outbox.add(later)
        await uow.outbox.add(sooner)
        await uow.commit()
    async with new_uow() as uow:
        _expect(not await uow.outbox.pending(ConnectorKind.SLACK, 10), "scheduled not due")
        _expect(not await uow.outbox.pending(ConnectorKind.SLACK, 10, now), "not yet due")
        due = await uow.outbox.pending(ConnectorKind.SLACK, 10, now + timedelta(minutes=10))
        _expect(list(due) == [sooner], "due when now reaches not_before")
        _expect(list(await uow.outbox.waiting(10)) == [sooner, later], "waiting, soonest first")
        _expect(await uow.outbox.delete_pending(later.id), "delete pending")
        _expect(not await uow.outbox.delete_pending(later.id), "deleted once")
        await uow.commit()
    async with new_uow() as uow:
        _expect(list(await uow.outbox.waiting(10)) == [sooner], "deleted one gone")


async def check_outbox_files(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    work = task(owner)
    message = outbox_message(owner, work).model_copy(update={"kind": OutboundKind.FILE})
    file = OutboxFile(message_id=message.id, filename="a.png", content=b"\x89PNG")
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(work)
        await uow.outbox.add(message)
        await uow.outbox.add_file(file)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.outbox.file(message.id) == file, "file by message")
        _expect(await uow.outbox.count_of_task(work.id, OutboundKind.FILE) == 1, "file count")
        _expect(await uow.outbox.count_of_task(work.id, OutboundKind.REPLY) == 0, "reply count")
        await uow.outbox.drop_file(message.id)
        await uow.outbox.drop_file(message.id)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.outbox.file(message.id) is None, "file dropped")


async def check_attachments(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    work = task(owner)
    first = Attachment(task_id=work.id, index=0, name="a.png", size=4, created_at=T0)
    second = Attachment(task_id=work.id, index=1, name="b.txt", size=2, created_at=T0)
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(work)
        await uow.tasks.add_attachment(second)
        await uow.tasks.add_attachment(first)
        await uow.commit()
    async with new_uow() as uow:
        _expect(list(await uow.tasks.attachments(work.id)) == [first, second], "by index")
        await uow.tasks.update_attachment(first.ready(b"\x89PNG"))
        await uow.tasks.update_attachment(second.failed("too large"))
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.tasks.attachment(work.id, 0) == first.ready(b"\x89PNG"), "ready")
        _expect(await uow.tasks.attachment(work.id, 1) == second.failed("too large"), "failed")
        _expect(await uow.tasks.attachment(work.id, 2) is None, "no third")
        _expect(await uow.tasks.drop_attachments_before(T0) == 0, "none older")
        await uow.tasks.drop_attachments(work.id)
        await uow.commit()
    async with new_uow() as uow:
        _expect(list(await uow.tasks.attachments(work.id)) == [], "dropped")
        await uow.tasks.add_attachment(first)
        await uow.commit()
    async with new_uow() as uow:
        _expect(
            await uow.tasks.drop_attachments_before(T0 + timedelta(seconds=1)) == 1, "old swept"
        )
        await uow.commit()


async def check_updates_persist(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    work = task(owner)
    message = outbox_message(owner, work)
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(work)
        await uow.outbox.add(message)
        await uow.commit()
    leased = work.grant_lease(lease_id=uuid.uuid4(), now=T0, duration=timedelta(minutes=1))
    bound = owner.bind_engine_session("engine-1", T0)
    delivered = message.mark_delivered(T0)
    async with new_uow() as uow:
        await uow.tasks.update(leased)
        await uow.sessions.update(bound)
        await uow.outbox.update(delivered)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.tasks.get_for_update(work.id) == leased, "task update")
        _expect(await uow.sessions.get(owner.id) == bound, "session update")
        _expect(not await uow.outbox.pending(ConnectorKind.SLACK, 10), "delivered not pending")


async def check_rollback_without_commit(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    async with new_uow() as uow:
        await uow.sessions.add(owner)
    async with new_uow() as uow:
        _expect(await uow.sessions.get(owner.id) is None, "uncommitted session must vanish")


async def check_duplicate_event_rejected(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(task(owner, event="ev-dup"))
        await uow.commit()
    try:
        async with new_uow() as uow:
            await uow.tasks.add(task(owner, event="ev-dup"))
            await uow.commit()
    except ConcurrentUpdateError:
        return
    raise AssertionError("a second task for the same event must be rejected")


async def check_claim_order_and_engine(new_uow: UnitOfWorkFactory) -> None:
    first, second = session(thread="1"), session(thread="2")
    gemini = session(thread="3", engine=Engine.GEMINI)
    older = task(first, now=T0)
    newer = task(second, now=T0 + timedelta(seconds=1))
    other = task(gemini, now=T0 - timedelta(seconds=1))
    async with new_uow() as uow:
        for s in (first, second, gemini):
            await uow.sessions.add(s)
        for t in (older, newer, other):
            await uow.tasks.add(t)
        await uow.commit()
    async with new_uow() as uow:
        claimed = await uow.queue.claim_next(Engine.CLAUDE)
        _expect(claimed is not None and claimed.id == older.id, "oldest claude task first")


async def check_one_running_task_per_session(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    first = task(owner, now=T0)
    second = task(owner, now=T0 + timedelta(seconds=1))
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(first)
        await uow.tasks.add(second)
        await uow.commit()
    async with new_uow() as uow:
        claimed = await uow.queue.claim_next(Engine.CLAUDE)
        if claimed is None or claimed.id != first.id:
            raise AssertionError("first task of the session")
        lease_id = uuid.uuid4()
        await uow.tasks.update(
            claimed.grant_lease(lease_id=lease_id, now=T0, duration=timedelta(minutes=1))
        )
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.queue.claim_next(Engine.CLAUDE) is None, "session busy (I-29)")
    async with new_uow() as uow:
        running = await uow.tasks.get_for_update(first.id)
        _expect(running is not None, "running task exists")
        if running is not None:
            done = running.succeed(lease_id=lease_id, text="ok", now=T0)
            await uow.tasks.update(done)
        await uow.commit()
    async with new_uow() as uow:
        claimed = await uow.queue.claim_next(Engine.CLAUDE)
        _expect(claimed is not None and claimed.id == second.id, "next task after completion")


async def check_claim_skips_locked(new_uow: UnitOfWorkFactory) -> None:
    first, second = session(thread="1"), session(thread="2")
    a = task(first, now=T0)
    b = task(second, now=T0 + timedelta(seconds=1))
    async with new_uow() as uow:
        await uow.sessions.add(first)
        await uow.sessions.add(second)
        await uow.tasks.add(a)
        await uow.tasks.add(b)
        await uow.commit()
    async with new_uow() as one, new_uow() as two:
        got_one = await one.queue.claim_next(Engine.CLAUDE)
        got_two = await two.queue.claim_next(Engine.CLAUDE)
        _expect(got_one is not None and got_one.id == a.id, "first worker gets oldest")
        _expect(got_two is not None and got_two.id == b.id, "second worker skips locked task")


async def check_claim_skips_locked_session(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    a = task(owner, now=T0)
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(a)
        await uow.commit()
    async with new_uow() as one, new_uow() as two:
        _expect(await one.queue.claim_next(Engine.CLAUDE) is not None, "first worker claims")
        _expect(await two.queue.claim_next(Engine.CLAUDE) is None, "session locked elsewhere")


async def check_claim_expired(new_uow: UnitOfWorkFactory) -> None:
    first, second = session(thread="1"), session(thread="2")
    short = task(first).grant_lease(lease_id=uuid.uuid4(), now=T0, duration=timedelta(seconds=10))
    long = task(second).grant_lease(lease_id=uuid.uuid4(), now=T0, duration=timedelta(hours=1))
    async with new_uow() as uow:
        await uow.sessions.add(first)
        await uow.sessions.add(second)
        await uow.tasks.add(short)
        await uow.tasks.add(long)
        await uow.commit()
    async with new_uow() as uow:
        expired = await uow.queue.claim_expired(T0 + timedelta(seconds=30), 10)
        _expect([t.id for t in expired] == [short.id], "only the expired lease")


async def check_transcripts(new_uow: UnitOfWorkFactory) -> None:
    owner, other = session(thread="1"), session(thread="2")
    main = TranscriptKey(project_key="p", engine_session_id="s1")
    sub = TranscriptKey(project_key="p", engine_session_id="s1", subpath="subagents/agent-1")
    first: tuple[TranscriptEntry, ...] = (
        {"uuid": "a", "type": "user"},
        {"type": "meta"},
        {"uuid": "b", "nested": {"values": [1, 2.5, None, True, "x"]}},
    )
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.sessions.add(other)
        _expect(await uow.transcripts.append(owner.id, main, first) == 3, "first batch stored")
        await uow.commit()
    async with new_uow() as uow:
        again: tuple[TranscriptEntry, ...] = ({"uuid": "b"}, {"uuid": "c"}, {"uuid": "c"})
        _expect(await uow.transcripts.append(owner.id, main, again) == 1, "duplicates skipped")
        await uow.transcripts.append(owner.id, sub, ({"uuid": "a"},))
        await uow.transcripts.append(other.id, main, ({"uuid": "z"},))
        await uow.commit()
    async with new_uow() as uow:
        await uow.transcripts.append(owner.id, main, ({"uuid": "rolled-back"},))
    async with new_uow() as uow:
        loaded = await _streamed(uow, owner.id, main)
        _expect(loaded == [*first, {"uuid": "c"}], "append order without duplicates")
        _expect(await _streamed(uow, owner.id, sub) == [{"uuid": "a"}], "subpath")
        _expect(await _streamed(uow, other.id, main) == [{"uuid": "z"}], "per session")
        subpaths = list(await uow.transcripts.subpaths(owner.id, "p", "s1"))
        _expect(subpaths == ["subagents/agent-1"], "subpaths")
        missing = TranscriptKey(project_key="p", engine_session_id="missing")
        _expect(not await _streamed(uow, owner.id, missing), "unknown transcript is empty")


async def check_transcript_streams_in_order_across_batches(new_uow: UnitOfWorkFactory) -> None:
    owner = session(thread="1")
    main = TranscriptKey(project_key="p", engine_session_id="s1")
    many: tuple[TranscriptEntry, ...] = tuple({"uuid": f"e{n}", "n": n} for n in range(100))
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.transcripts.append(owner.id, main, many[:60])
        await uow.commit()
    async with new_uow() as uow:
        await uow.transcripts.append(owner.id, main, many[60:])
        await uow.commit()
    async with new_uow() as uow:
        _expect(await _streamed(uow, owner.id, main) == list(many), "every entry in order")


async def _streamed(
    uow: UnitOfWork, session_id: uuid.UUID, key: TranscriptKey
) -> list[TranscriptEntry]:
    return [entry async for entry in uow.transcripts.stream(session_id, key)]


async def check_isolated_tasks_stay_out_of_shared_queue(new_uow: UnitOfWorkFactory) -> None:
    shared_owner, isolated_owner = session(thread="1"), session(thread="2")
    isolated = task(isolated_owner, now=T0 - timedelta(seconds=5), execution=Execution.ISOLATED)
    shared = task(shared_owner, now=T0)
    async with new_uow() as uow:
        await uow.sessions.add(shared_owner)
        await uow.sessions.add(isolated_owner)
        await uow.tasks.add(isolated)
        await uow.tasks.add(shared)
        await uow.commit()
    async with new_uow() as uow:
        claimed = await uow.queue.claim_next(Engine.CLAUDE)
        _expect(claimed is not None and claimed.id == shared.id, "shared queue skips isolated")
    async with new_uow() as uow:
        _expect(await uow.queue.claim_next(Engine.CLAUDE) is not None, "shared task again")
        found = await uow.queue.next_isolated()
        _expect(found is not None and found.id == isolated.id, "oldest isolated task")
        _expect(await uow.queue.claim_isolated(shared.id) is None, "shared task not claimable")
    async with new_uow() as uow:
        claimed = await uow.queue.claim_isolated(isolated.id)
        _expect(claimed is not None and claimed.id == isolated.id, "isolated task claimed")


async def check_delegated_session_round_trip(new_uow: UnitOfWorkFactory) -> None:
    origin = conversation("1.0")
    delegated = Session.start(
        session_id=uuid.uuid4(),
        conversation=conversation("1.0:developer"),
        agent=agent("developer", execution=Execution.ISOLATED),
        now=T0,
        reply_to=origin,
    )
    async with new_uow() as uow:
        await uow.sessions.add(delegated)
        await uow.commit()
    async with new_uow() as uow:
        found = await uow.sessions.get(delegated.id)
        _expect(found == delegated, "delegated session round trip")
        _expect(found is not None and found.outbox_conversation == origin, "replies upstream")
    first = task(delegated, now=T0)
    second = task(delegated, now=T0 + timedelta(minutes=5))
    async with new_uow() as uow:
        _expect(await uow.tasks.latest_in_session(delegated.id) is None, "no task yet")
        await uow.tasks.add(second)
        await uow.tasks.add(first)
        await uow.commit()
    async with new_uow() as uow:
        latest = await uow.tasks.latest_in_session(delegated.id)
        _expect(latest is not None and latest.id == second.id, "latest task of a session")
        latest_tasks = await uow.tasks.recent(T0 - timedelta(hours=1), 1)
        _expect([t.id for t in latest_tasks] == [second.id], "recent tasks, newest first")
        none = await uow.tasks.recent(T0, 5, status=TaskStatus.FAILED)
        _expect(list(none) == [], "recent tasks by status")
    owner = session(thread="1.0")
    own = task(owner, now=T0)
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(own)
        for at, related in (
            (T0, second),
            (T0 + timedelta(minutes=1), own),
            (T0 + timedelta(minutes=2), second),
        ):
            await uow.outbox.add(
                outbox_message(delegated, related, now=at).model_copy(
                    update={"conversation": origin}
                )
            )
        await uow.commit()
    async with new_uow() as uow:
        others = await uow.outbox.posted_by_others(origin, owner.id, T0 - timedelta(1), 10)
        _expect([m.created_at for m in others] == [T0, T0 + timedelta(minutes=2)], "others")
        newest = await uow.outbox.posted_by_others(origin, owner.id, T0, 10)
        _expect(len(newest) == 1, "only after since")
        capped = await uow.outbox.posted_by_others(origin, owner.id, T0 - timedelta(1), 1)
        _expect([m.created_at for m in capped] == [T0 + timedelta(minutes=2)], "newest kept")


async def check_dispatches(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    work = task(owner, execution=Execution.ISOLATED)
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(work)
        for offset in (0, 2, 30):
            await uow.dispatches.add(
                Dispatch(
                    id=uuid.uuid4(),
                    task_id=work.id,
                    job_name=f"enikk-dev-{offset}",
                    created_at=T0 - timedelta(hours=offset),
                )
            )
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.dispatches.count_since(T0 - timedelta(hours=24)) == 2, "last 24h")
        _expect(await uow.dispatches.count_for(work.id) == 3, "per task")
        _expect(await uow.dispatches.count_for(uuid.uuid4()) == 0, "other task")


def approval(number: int = 1, sha: str = "a" * 40, *, now: datetime = T0) -> Approval:
    return Approval(
        id=uuid.uuid4(),
        repository="404Vector/project-enikk",
        number=number,
        head_sha=sha,
        branch=f"agent/{number}",
        title=f"PR {number}",
        url=f"https://github.com/404Vector/project-enikk/pull/{number}",
        state=ApprovalState.REQUESTED,
        created_at=now,
    )


async def check_approvals_and_notices(new_uow: UnitOfWorkFactory) -> None:
    first = approval(1)
    second = approval(2, "b" * 40, now=T0 + timedelta(seconds=1))
    notice = Notice(
        id=uuid.uuid4(),
        body=ChecksFailed(
            pull=PullRequestCard(
                repository="404Vector/project-enikk",
                number=1,
                url=first.url,
                title=first.title,
                author="enikk-deployer[bot]",
                branch=first.branch,
                head_sha=first.head_sha,
            )
        ),
        created_at=T0,
    )
    async with new_uow() as uow:
        await uow.approvals.add(first)
        await uow.approvals.add(second)
        await uow.notices.add(notice)
        await uow.commit()
    async with new_uow() as uow:
        found = await uow.approvals.find("404Vector/project-enikk", 1, "a" * 40)
        _expect(found == first, "approval by commit")
        locked = await uow.approvals.get_for_update(second.id)
        _expect(locked == second, "approval by id")
        requested = list(await uow.approvals.in_state(ApprovalState.REQUESTED))
        _expect(requested == [first, second], "approvals in state, oldest first")
        merged = first.resolve(ApprovalState.MERGED, T0, by="U1")
        await uow.approvals.update(merged)
        _expect(list(await uow.notices.pending(10)) == [notice], "pending notice")
        await uow.notices.update(notice.mark_delivered())
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.approvals.get_for_update(first.id) == merged, "approval update")
        _expect(not await uow.notices.pending(10), "delivered notice not pending")
        _expect(len(await uow.notices.get_many([notice.id])) == 1, "notice by id")
    try:
        async with new_uow() as uow:
            await uow.approvals.add(approval(1))
            await uow.commit()
    except ConcurrentUpdateError:
        return
    raise AssertionError("a second approval for the same commit must be rejected")


async def check_deployment_watch(new_uow: UnitOfWorkFactory) -> None:
    async with new_uow() as uow:
        _expect(await uow.deployment_watch.load_for_update() is None, "no watch before save")
    first = DeploymentWatch(
        baselines=(
            AppBaseline(app="enikk-core", image_tag="sha-" + "a" * 40, operation_started_at=T0),
        ),
        seen_build_runs=(1, 2),
        builds_since=T0,
    )
    async with new_uow() as uow:
        await uow.deployment_watch.save(first)
        await uow.commit()
    second = first.saw_build_runs([3])
    async with new_uow() as uow:
        _expect(await uow.deployment_watch.load_for_update() == first, "watch round trip")
        await uow.deployment_watch.save(second)
        await uow.commit()
    async with new_uow() as uow:
        await uow.deployment_watch.save(DeploymentWatch())
    async with new_uow() as uow:
        _expect(await uow.deployment_watch.load_for_update() == second, "watch update")


def vault_note(path: str, body: str = "body", sha: str = "s1") -> VaultNote:
    from enikk_contracts.memory import NoteKind

    return VaultNote(
        path=path,
        blob_sha=sha,
        title=path.rsplit("/", 1)[-1],
        kind=NoteKind.NOTE,
        body=body,
        synced_at=T0,
    )


async def check_vault_index(new_uow: UnitOfWorkFactory) -> None:
    first = vault_note("vault/Private/enikk/선호/알림.md", "배포 알림은 #release 로")
    second = vault_note("vault/Garden/Kubernetes.md", "Argo CD 와 Release 흐름")
    async with new_uow() as uow:
        await uow.vault.upsert(first)
        await uow.vault.upsert(second)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.vault.shas() == {first.path: "s1", second.path: "s1"}, "shas")
        await uow.vault.upsert(first.model_copy(update={"blob_sha": "s2"}))
        under = await uow.vault.under("vault/Private/enikk/")
        _expect([n.path for n in under] == [first.path], "under a prefix")
        found = await uow.vault.search(["RELEASE"], 10)
        _expect({n.path for n in found} == {first.path, second.path}, "search ignores case")
        _expect(
            [n.path for n in await uow.vault.search(["argo", "release"], 10)] == [second.path],
            "every word must match",
        )
        await uow.vault.remove([second.path])
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.vault.shas() == {first.path: "s2"}, "update and remove")


async def check_review_messages(new_uow: UnitOfWorkFactory) -> None:
    first = ReviewMessageRef(repository="404Vector/project-enikk", number=7, channel="D1", ts="1.0")
    async with new_uow() as uow:
        _expect(await uow.review_messages.get(first.repository, 7) is None, "none yet")
        await uow.review_messages.put(first)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.review_messages.get(first.repository, 7) == first, "round trip")
        await uow.review_messages.put(first.model_copy(update={"ts": "2.0"}))
        await uow.commit()
    async with new_uow() as uow:
        found = await uow.review_messages.get(first.repository, 7)
        _expect(found is not None and found.ts == "2.0", "replaced")


async def check_status_cards(new_uow: UnitOfWorkFactory) -> None:
    first = ReviewMessageRef(repository="404Vector/project-enikk", number=7, channel="C1", ts="1.5")
    async with new_uow() as uow:
        _expect(await uow.status_cards.get(first.repository, 7) is None, "no card yet")
        await uow.status_cards.put(first)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.status_cards.get(first.repository, 7) == first, "card round trip")
        _expect(await uow.review_messages.get(first.repository, 7) is None, "kept apart")
        await uow.status_cards.put(first.model_copy(update={"ts": "2.5"}))
        await uow.commit()
    async with new_uow() as uow:
        found = await uow.status_cards.get(first.repository, 7)
        _expect(found is not None and found.ts == "2.5", "card replaced")


async def check_held_tasks(new_uow: UnitOfWorkFactory) -> None:
    held_session = session(thread="held")
    normal_session = session(thread="normal")
    held = task(held_session, event=f"{HELD_EVENT_PREFIX}smoke-1")
    normal = task(normal_session, event="ev-normal", now=T0 + timedelta(seconds=1))
    async with new_uow() as uow:
        for s in (held_session, normal_session):
            await uow.sessions.add(s)
        await uow.tasks.add(held)
        await uow.tasks.add(normal)
        await uow.commit()
    async with new_uow() as uow:
        claimed = await uow.queue.claim_next(Engine.CLAUDE)
        _expect(claimed is not None and claimed.id == normal.id, "the queue skips held tasks")
        _expect(
            await uow.queue.claim_next(Engine.CLAUDE, normal.id) is None,
            "a targeted lease takes only held tasks",
        )
    async with new_uow() as uow:
        claimed = await uow.queue.claim_next(Engine.CLAUDE, held.id)
        _expect(claimed is not None and claimed.id == held.id, "a targeted lease takes it")
        _expect(await uow.queue.claim_next(Engine.GEMINI, held.id) is None, "same engine only")


async def check_prompt_promotions(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    work = task(owner)
    asked = PromptPromotion(
        id=uuid.uuid4(),
        prompt="assistant",
        production_version=3,
        candidate_version=5,
        reason="shorter answers",
        task_id=work.id,
        created_at=T0,
    )
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(work)
        await uow.prompt_promotions.add(asked)
        await uow.commit()
    promoted = asked.decide(PromotionStatus.PROMOTED, T0 + timedelta(minutes=1), "U1")
    async with new_uow() as uow:
        _expect(await uow.prompt_promotions.get_for_update(asked.id) == asked, "round trip")
        await uow.prompt_promotions.update(promoted)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.prompt_promotions.get_for_update(asked.id) == promoted, "updated")
        _expect(await uow.prompt_promotions.get_for_update(uuid.uuid4()) is None, "missing")


async def check_asks(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    work = task(owner)
    later = T0 + timedelta(hours=24)
    asked = AskedWork(
        id=uuid.uuid4(),
        task_id=work.id,
        requester="rita",
        agent="enikk",
        request="add a tool",
        reason="I lack it",
        created_at=T0,
        expires_at=later,
    )
    other = asked.model_copy(update={"id": uuid.uuid4(), "created_at": T0 + timedelta(minutes=1)})
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(work)
        await uow.asks.add(asked)
        await uow.asks.add(other)
        await uow.commit()
    allowed = asked.approve(T0 + timedelta(minutes=2), "U1", work.id)
    async with new_uow() as uow:
        _expect(await uow.asks.get_for_update(asked.id) == asked, "round trip")
        _expect(list(await uow.asks.due(T0, 10)) == [], "nothing due yet")
        await uow.asks.update(allowed)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.asks.get_for_update(asked.id) == allowed, "updated")
        _expect(await uow.asks.get_for_update(uuid.uuid4()) is None, "missing")
        _expect([a.id for a in await uow.asks.due(later, 10)] == [other.id], "only open ones")


async def check_note_changes(new_uow: UnitOfWorkFactory) -> None:
    owner = session()
    work = task(owner)
    asked = NoteChange(
        id=uuid.uuid4(),
        action=NoteChangeAction.MOVE,
        path="vault/Garden/a.md",
        to="vault/Garden/b.md",
        reason="rename",
        blob_sha="abc123",
        task_id=work.id,
        created_at=T0,
    )
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        await uow.tasks.add(work)
        await uow.note_changes.add(asked)
        await uow.commit()
    done = asked.decide(NoteChangeStatus.DONE, T0 + timedelta(minutes=1), "U1")
    async with new_uow() as uow:
        _expect(await uow.note_changes.get_for_update(asked.id) == asked, "round trip")
        await uow.note_changes.update(done)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.note_changes.get_for_update(asked.id) == done, "updated")
        _expect(await uow.note_changes.get_for_update(uuid.uuid4()) is None, "missing")


async def check_digests_and_day_ranges(new_uow: UnitOfWorkFactory) -> None:
    owner = session(thread="digest")
    before = task(owner, event="ev-before", now=T0 - timedelta(seconds=1))
    inside = task(owner, event="ev-inside", now=T0)
    after = task(owner, event="ev-after", now=T0 + timedelta(days=1))
    posted = outbox_message(owner, inside, now=T0 + timedelta(hours=1))
    late = outbox_message(owner, inside, now=T0 + timedelta(days=1))
    day = date(2026, 1, 1)
    first = ConversationDigest.first(day, task_id=inside.id, now=T0, manual=False)
    empty = ConversationDigest.first(date(2025, 12, 31), task_id=None, now=T0, manual=False)
    async with new_uow() as uow:
        await uow.sessions.add(owner)
        for t in (before, inside, after):
            await uow.tasks.add(t)
        await uow.outbox.add(posted)
        await uow.outbox.add(late)
        await uow.digests.add(first)
        await uow.digests.add(empty)
        await uow.commit()
    end = T0 + timedelta(days=1)
    async with new_uow() as uow:
        found = await uow.tasks.created_between(T0, end, 10)
        _expect([t.id for t in found] == [inside.id], "tasks in [start, end)")
        messages = await uow.outbox.created_between(T0, end, 10)
        _expect([m.id for m in messages] == [posted.id], "messages in [start, end)")
        _expect(await uow.digests.get_for_update(day) == first, "digest round trip")
        running = await uow.digests.in_status(DigestStatus.RUNNING)
        _expect(list(running) == [first], "digests by status")
        await uow.digests.update(first.written(T0 + timedelta(hours=1)))
        await uow.commit()
    async with new_uow() as uow:
        stored = await uow.digests.get_for_update(day)
        _expect(stored is not None and stored.status is DigestStatus.WRITTEN, "digest update")
        _expect(not await uow.digests.in_status(DigestStatus.RUNNING), "none running")
        _expect(await uow.digests.get_for_update(date(2020, 1, 1)) is None, "missing day")


def schedule_spec(*, cron: str = "0 7 * * *", agent: str = "enikk") -> ScheduleSpec:
    return ScheduleSpec(
        description="morning news",
        timing=Timing(cron=cron),
        agent=agent,
        skill="skill-news",
        input=ScheduleInput(kind=InputKind.TEXT, text="summarize the news"),
        output=ScheduleOutput(kind=OutputKind.VAULT_NOTE, folder="뉴스"),
    )


async def check_schedules(new_uow: UnitOfWorkFactory) -> None:
    owner = session(thread="schedules")
    news = Schedule.create(
        schedule_id=uuid.uuid4(),
        name="news",
        spec=schedule_spec(),
        owner_agent="enikk",
        origin=owner.conversation,
        approval=False,
        now=T0,
    )
    other = news.model_copy(update={"id": uuid.uuid4(), "name": "another"})
    first = ScheduleRun(
        schedule_id=news.id, slot=T0, status=RunStatus.RUNNING, started_at=T0, updated_at=T0
    )
    second = first.model_copy(update={"slot": T0 + timedelta(days=1)})
    async with new_uow() as uow:
        await uow.schedules.add(news)
        await uow.schedules.add(other)
        await uow.schedule_runs.add(first)
        await uow.schedule_runs.add(second)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.schedules.get_for_update("news") == news, "schedule round trip")
        _expect([s.name for s in await uow.schedules.all(10)] == ["another", "news"], "by name")
        _expect(list(await uow.schedule_runs.latest(news.id, 10)) == [second, first], "newest")
        _expect(await uow.schedule_runs.get_for_update(news.id, T0) == first, "run round trip")
        await uow.schedules.update(news.pause(T0 + timedelta(minutes=1)))
        await uow.schedule_runs.update(first.model_copy(update={"status": RunStatus.SUCCEEDED}))
        await uow.commit()
    async with new_uow() as uow:
        stored = await uow.schedules.get_for_update("news")
        _expect(stored is not None and stored.state is ScheduleState.PAUSED, "schedule update")
        run = await uow.schedule_runs.get_for_update(news.id, T0)
        _expect(run is not None and run.status is RunStatus.SUCCEEDED, "run update")
        _expect(list(await uow.schedule_runs.running(10)) == [second], "running runs only")
        await uow.schedules.delete(news.id)
        await uow.commit()
    async with new_uow() as uow:
        _expect(await uow.schedules.get_for_update("news") is None, "deleted")
        _expect(not await uow.schedule_runs.latest(news.id, 10), "runs deleted with it")
        _expect(await uow.schedules.get_for_update("another") is not None, "others kept")
    duplicate = news.model_copy(update={"id": uuid.uuid4(), "name": "another"})
    try:
        async with new_uow() as uow:
            await uow.schedules.add(duplicate)
            await uow.commit()
    except ConcurrentUpdateError:
        return
    raise AssertionError("schedule names are unique")


async def check_active_in_session(new_uow: UnitOfWorkFactory) -> None:
    owner, other = session(), session(thread="2.0")
    running = task(owner, now=T0)
    waiting = task(owner, now=T0 + timedelta(seconds=1))
    finished = task(owner, now=T0 + timedelta(seconds=2)).cancel(T0)
    elsewhere = task(other, now=T0)
    async with new_uow() as uow:
        for s in (owner, other):
            await uow.sessions.add(s)
        for t in (running, waiting, finished, elsewhere):
            await uow.tasks.add(t)
        await uow.commit()
    async with new_uow() as uow:
        await uow.tasks.update(
            running.grant_lease(lease_id=uuid.uuid4(), now=T0, duration=timedelta(minutes=1))
        )
        await uow.commit()
    async with new_uow() as uow:
        active = await uow.tasks.active_in_session(owner.id)
        _expect(
            [t.id for t in active] == [running.id, waiting.id], "queued and leased, oldest first"
        )


CONFORMANCE_CHECKS: tuple[Callable[[UnitOfWorkFactory], Awaitable[None]], ...] = (
    check_round_trip,
    check_outbox_files,
    check_attachments,
    check_outbox_not_before,
    check_updates_persist,
    check_rollback_without_commit,
    check_duplicate_event_rejected,
    check_claim_order_and_engine,
    check_one_running_task_per_session,
    check_active_in_session,
    check_claim_skips_locked,
    check_claim_skips_locked_session,
    check_claim_expired,
    check_transcripts,
    check_transcript_streams_in_order_across_batches,
    check_isolated_tasks_stay_out_of_shared_queue,
    check_dispatches,
    check_delegated_session_round_trip,
    check_approvals_and_notices,
    check_deployment_watch,
    check_vault_index,
    check_review_messages,
    check_status_cards,
    check_prompt_promotions,
    check_note_changes,
    check_asks,
    check_held_tasks,
    check_digests_and_day_ranges,
    check_schedules,
)
