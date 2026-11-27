"""Persistent database worker for queued jobs.

The worker claims runs of every registered job kind (``ifind_research`` plus
the snapshot collectors, ``screen_run``, ``rule_draft`` and ``ifind_verify``), keeps each
claim's heartbeat fresh, fences all lifecycle updates with the claim's lease,
and settles failures through the shared retry policy. Kind-specific behaviour lives in
:class:`~investment_agent.jobs.base.JobHandler` implementations.

Runtime settings (settings-plan §4.4): before each claim the worker compares
the settings store revision (one indexed single-row read); when it moved, it
reloads its settings and rebuilds the default handlers (token bucket
included), so a change saved in the UI applies from the next job on.
Injected ``handlers`` are never rebuilt.

Job time limit: a job may hold the worker for at most ``max_job_seconds``.
One that outlives it is cancelled, settled as a transient failure (retried
while attempts remain) and the worker asks to exit, because only a new
process clears a thread the job may have left stuck.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import structlog
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from investment_agent.candidates.lifecycle import CandidatePolicy
from investment_agent.config import Settings
from investment_agent.domain.pipeline_status import TERMINAL_RUN_STATUSES
from investment_agent.industry_peers.contracts import PeerContextBinding
from investment_agent.jobs.base import (
    BaseJobHandler,
    ClaimedJob,
    JobContext,
    JobHandler,
    JobOutcome,
)
from investment_agent.materials.handlers import MaterialCollectionHandler
from investment_agent.notifiers.file_notifier import FileNotifier
from investment_agent.research.change_notification import render_change_notification
from investment_agent.research.ifind_chain import (
    ResearchChainResult,
    ResearchPartialError,
    run_ifind_research_chain,
)
from investment_agent.research.retry_policy import ResearchRetryableError, is_transient_error
from investment_agent.rules.drafting import RuleDraftHandler
from investment_agent.rules.screen_job import ScreenRunHandler
from investment_agent.settings.loader import import_and_load, load_settings, store_for
from investment_agent.snapshots.handlers import snapshot_job_handlers
from investment_agent.storage.database import session_scope
from investment_agent.storage.models.analysis import PipelineRun
from investment_agent.storage.repositories.pipeline_run import (
    LeaseLostError,
    PipelineRunRepository,
    RunLease,
    lease_scope,
)
from investment_agent.storage.repositories.research_change import ResearchChangeRepository
from investment_agent.storage.repositories.research_snapshot import (
    ResearchSnapshotRepository,
)
from investment_agent.storage.repositories.watchlist import WatchlistRepository
from investment_agent.verification.job import IfindVerifyHandler

log = structlog.get_logger(__name__)

ResearchRunner = Callable[..., Awaitable[ResearchChainResult]]

IFIND_RESEARCH_KIND = "ifind_research"
MAX_LOOP_BACKOFF_SECONDS = 60.0
# A job's own heartbeat keeps its claim fresh, and the worker runs one job at
# a time, so a job that never returns holds everything queued behind it
# (2026-11-14: nothing was claimed for 8 days while the container stayed
# healthy). The longest collection seen in production took 88 minutes; the
# default leaves four times that.
DEFAULT_MAX_JOB_SECONDS = 6 * 60 * 60.0
# Time for a cancelled job's ``finally`` blocks before it is abandoned.
CANCEL_GRACE_SECONDS = 30.0
# Agent jobs enqueue collectors, reviews and discovery. Those followers are
# the reason the next poll runs maintenance immediately. Snapshot and other
# collection kinds do not: resetting the timer on every backfill shard made
# the agent maintenance block run between chunks.
_MAINTENANCE_RESET_KINDS = frozenset(
    ("agent_turn", "agent_research", "agent_review", "agent_discovery")
)
# Review seats run on the agent worker (they are LLM calls with an interactive
# cost profile) but enqueue no follower jobs, so they do not reset maintenance.
_AGENT_WORKER_EXTRA_KINDS = frozenset({"review_seat", "simulation_decide", "simulation_review"})


class JobWallClockExceededError(TimeoutError):
    """A job ran past the worker's time limit and was cancelled.

    A ``TimeoutError`` so the shared retry policy treats the attempt as
    transient.
    """

    def __init__(self, *, seconds: float) -> None:
        super().__init__(f"job exceeded the {seconds:g}s limit and was cancelled")
        self.seconds = seconds


class WorkerRestartError(RuntimeError):
    """A job passed the time limit; the worker should exit for a clean process."""

    def __init__(self, run_id: int) -> None:
        super().__init__(f"job {run_id} exceeded the time limit")
        self.run_id = run_id


async def wake_supplemental_updates(session: AsyncSession, *, settings: Settings) -> bool:
    """Route scheduler wakeups through the existing research-worker seam."""
    from investment_agent.supplemental_rules.disclosure_updates import maintain_disclosure_polls
    from investment_agent.supplemental_rules.update_jobs import request_update_maintenance

    local = await request_update_maintenance(session, settings=settings)
    source = await maintain_disclosure_polls(session, settings=settings)
    return bool(local or source)


class ResearchJobPayload(BaseModel):
    """Credential-free input persisted for a queued research run.

    ``provider`` is the research source mode (P1-B5): ``snapshot`` reads the
    free-source snapshot store, ``ifind`` calls ifind-proxy. Payloads queued
    before the field existed were iFinD runs. iFinD runs need ``industry``
    and ``report_year``; snapshot runs may omit both.
    """

    ticker: str = Field(pattern=r"^\d{6}\.(SH|SZ|BJ)$")
    industry: str | None = Field(None, min_length=1, max_length=128)
    report_year: int | None = Field(None, ge=1990, le=2100)
    as_of: date
    provider: Literal["ifind", "snapshot"] = "ifind"
    industry_peer_context: dict[str, Any] | None = None
    """Trusted peer-context binding frozen at enqueue time (WP9): target,
    cohort_ref, batch_run_id, report_period, cutoff and the three actual
    metric calculation references - stored verbatim in the snapshot's
    ``industry_peer_context`` column. The old HTTP submit path cannot set it;
    the trusted application builds it from a read result, and any payload
    carrying a non-binding shape fails validation instead of running."""

    @model_validator(mode="after")
    def _ifind_inputs(self) -> ResearchJobPayload:
        if self.provider == "ifind" and (self.industry is None or self.report_year is None):
            raise ValueError("iFinD research needs industry and report_year")
        return self

    @model_validator(mode="after")
    def _peer_context_binding(self) -> ResearchJobPayload:
        if self.industry_peer_context is not None:
            try:
                PeerContextBinding.model_validate(self.industry_peer_context)
            except ValueError as exc:
                raise ValueError(
                    f"industry_peer_context is not a valid peer-context binding: {exc}"
                ) from exc
        return self


class IfindResearchHandler(BaseJobHandler):
    """``ifind_research``: one single-stock research chain run.

    The chain persists the run's terminal status itself (it is passed the
    claimed run id); this handler keeps the watchlist row in step with the
    run and writes the meaningful-change notification afterwards.
    """

    kind = IFIND_RESEARCH_KIND

    def __init__(self, *, settings: Settings, runner: ResearchRunner) -> None:
        self.settings = settings
        self.runner = runner

    async def on_claimed(self, session: AsyncSession, job: ClaimedJob) -> None:
        if job.listing_id is not None:
            await WatchlistRepository(session).mark_refresh_queued(
                job.listing_id,
                run_id=job.run_id,
                status="running",
            )

    async def execute(self, job: ClaimedJob, ctx: JobContext) -> JobOutcome:
        payload = ResearchJobPayload.model_validate(job.request_json)

        async def invoke_runner() -> ResearchChainResult:
            return await self.runner(
                settings=self.settings,
                proxy_url=self.settings.ifind_proxy_url,
                proxy_api_key=self.settings.ifind_proxy_api_key,
                ticker=payload.ticker,
                industry=payload.industry,
                report_year=payload.report_year,
                as_of=payload.as_of,
                output_root=self.settings.data_dir / "research-runs",
                triggered_by="worker",
                claimed_run_id=job.run_id,
                source_mode=payload.provider,
                industry_peer_context=payload.industry_peer_context,
            )

        try:
            await ctx.run_with_heartbeat(job.lease, invoke_runner)
        except ResearchPartialError as exc:
            log.warning(
                "research.worker.partial",
                run_id=job.run_id,
                worker_id=ctx.worker_id,
                reason=exc.reason,
            )
            return "partial"
        return "completed"

    async def on_retry_scheduled(
        self, session: AsyncSession, job: ClaimedJob, error: str
    ) -> None:
        if job.listing_id is not None:
            await WatchlistRepository(session).mark_refresh_retrying(
                job.listing_id,
                run_id=job.run_id,
                error=error,
            )

    async def on_recovered(
        self,
        session: AsyncSession,
        run: PipelineRun,
        *,
        requeued: bool,
        now: datetime,
    ) -> None:
        if run.listing_id is None:
            return
        watchlist_repository = WatchlistRepository(session)
        if requeued:
            await watchlist_repository.mark_refresh_queued(run.listing_id, run_id=run.id)
        else:
            await watchlist_repository.mark_refresh_finished(
                run.listing_id,
                run_id=run.id,
                status="failed",
                refreshed_at=run.finished_at or now,
                error=run.error_summary,
            )

    async def finalize(self, job: ClaimedJob) -> None:
        if job.listing_id is None:
            return
        try:
            await _sync_watchlist_refresh(run_id=job.run_id, listing_id=job.listing_id)
        except Exception:
            log.exception(
                "research.worker.watchlist_sync_failed",
                run_id=job.run_id,
                worker_id=job.lease.worker_id,
            )
        try:
            await _notify_meaningful_change(settings=self.settings, run_id=job.run_id)
        except Exception:
            log.exception(
                "research.worker.notification_failed",
                run_id=job.run_id,
                worker_id=job.lease.worker_id,
            )
        try:
            await _trigger_change_review(
                settings=self.settings,
                run_id=job.run_id,
                listing_id=job.listing_id,
            )
        except Exception:
            # A review is an add-on: never fail or retry the research run for it.
            log.exception(
                "research.worker.review_trigger_failed",
                run_id=job.run_id,
                worker_id=job.lease.worker_id,
            )


def default_job_handlers(
    settings: Settings, *, runner: ResearchRunner = run_ifind_research_chain
) -> list[JobHandler]:
    """Ordinary work; the event maintenance kind requires an isolated worker."""

    from investment_agent.agent.job import agent_job_handlers
    from investment_agent.candidates.ranking_jobs import CandidateRankingHandler
    from investment_agent.industry_peers.jobs import PeerCollectHandler
    from investment_agent.portfolio.suitability_jobs import AccountFitHandler
    from investment_agent.portfolio.valuation_jobs import PortfolioValuationHandler
    from investment_agent.review_panel.job import ReviewSeatHandler
    from investment_agent.rules.zone_jobs import ZoneDetectionHandler
    from investment_agent.simulation.jobs import simulation_job_handlers
    from investment_agent.supplemental_rules.disclosure_updates import DisclosurePollingHandler
    from investment_agent.supplemental_rules.jobs import SupplementalRuleHandler
    from investment_agent.supplemental_rules.update_jobs import SupplementalUpdateHandler

    return [
        *agent_job_handlers(settings),
        *simulation_job_handlers(settings),
        AccountFitHandler(settings=settings),
        CandidateRankingHandler(settings=settings),
        SupplementalRuleHandler(settings=settings),
        SupplementalUpdateHandler(settings=settings),
        DisclosurePollingHandler(settings=settings),
        IfindResearchHandler(settings=settings, runner=runner),
        *snapshot_job_handlers(settings),
        MaterialCollectionHandler(settings=settings),
        ScreenRunHandler(candidate_policy=CandidatePolicy.from_settings(settings)),
        RuleDraftHandler(settings=settings),
        ReviewSeatHandler(settings=settings),
        IfindVerifyHandler(settings),
        PortfolioValuationHandler(
            settings=settings,
            calendar_path=_calendar_path(),
        ),
        ZoneDetectionHandler(settings=settings, calendar_path=_calendar_path()),
        PeerCollectHandler(settings=settings),
    ]


def _configured_job_handlers(
    settings: Settings, *, runner: ResearchRunner, kinds: Collection[str] | None,
) -> list[JobHandler]:
    kind = "research_events_maintenance"
    if kinds is not None and kind in kinds:
        if set(kinds) != {kind}:
            raise ValueError("event maintenance kind must run alone in a dedicated worker")
        from investment_agent.research_events.maintenance import (
            ResearchEventMaintenanceHandler,
            get_maintenance_bindings,
        )

        return [ResearchEventMaintenanceHandler(
            session_factory=session_scope, bindings_factory=get_maintenance_bindings,
        )]
    return default_job_handlers(settings, runner=runner)


def partition_worker_kinds(settings: Settings) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split every registered kind into the agent worker and the collection worker.

    The two tuples are disjoint and cover ``default_job_handlers``. Singleton
    duties (agent maintenance and external notification delivery) stay with
    the agent tuple so a second worker does not repeat them.
    """

    registered = tuple(handler.kind for handler in default_job_handlers(settings))
    agent = tuple(
        kind
        for kind in registered
        if kind in _MAINTENANCE_RESET_KINDS or kind in _AGENT_WORKER_EXTRA_KINDS
    )
    collection = tuple(
        kind
        for kind in registered
        if kind not in _MAINTENANCE_RESET_KINDS
        and kind not in _AGENT_WORKER_EXTRA_KINDS
    )
    return agent, collection


def _calendar_path() -> str | None:
    """The trading calendar in effect (data-dir copy first; plan 2.10 / WP10)."""

    try:
        from investment_agent.settings.loader import calendar_path

        return calendar_path()
    except Exception:
        return None


def _safe_error_summary(exc: BaseException) -> str:
    """Type name plus our own safe boundary codes, for persisted run summaries.

    Raw exception text can carry provider payloads and URLs and flows into
    watchlist display; full details belong to the worker log only.
    """
    from investment_agent.agent.tasks import TaskBoundaryError

    if isinstance(exc, ResearchRetryableError):
        return f"{type(exc).__name__}: {exc.reason}"
    if isinstance(exc, TaskBoundaryError):
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


class ResearchWorker:
    """Claim and execute one queued job at a time, dispatching by ``kind``."""

    def __init__(
        self,
        *,
        settings: Settings,
        worker_id: str,
        runner: ResearchRunner = run_ifind_research_chain,
        retry_base_delay_seconds: float = 5.0,
        heartbeat_interval_seconds: float = 30.0,
        maintenance_interval_seconds: float = 30.0,
        max_job_seconds: float = DEFAULT_MAX_JOB_SECONDS,
        handlers: Sequence[JobHandler] | None = None,
        kinds: Collection[str] | None = None,
        settings_revision: int | None = None,
    ) -> None:
        """``settings_revision`` is the store revision ``settings`` was loaded at;
        when omitted, the first claim records the current one (no reload)."""

        self.settings = settings
        self.worker_id = worker_id
        self.runner = runner
        self.retry_base_delay_seconds = retry_base_delay_seconds
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self.maintenance_interval_seconds = maintenance_interval_seconds
        self.max_job_seconds = max_job_seconds
        # The run that passed the time limit; :func:`run_worker` exits on it.
        self.overdue_run_id: int | None = None
        # A reload overlays the stored runtime layer onto these settings
        # (every runtime field is replaced, so they may be loaded ones).
        self._base_settings = settings
        self._kinds = kinds
        self._reloads_settings = handlers is None
        self._settings_revision = settings_revision
        self._maintenance_at = 0.0  # monotonic due time; 0.0 = immediately due
        self.handlers: dict[str, JobHandler] = self._registry(
            handlers if handlers is not None else _configured_job_handlers(settings, runner=runner, kinds=kinds)
        )

    def _registry(self, handlers: Sequence[JobHandler]) -> dict[str, JobHandler]:
        registry = {handler.kind: handler for handler in handlers}
        if self._kinds is not None:
            unknown = sorted(set(self._kinds) - registry.keys())
            if unknown:
                raise ValueError(f"no handler registered for job kinds: {unknown}")
            registry = {
                kind: handler for kind, handler in registry.items() if kind in self._kinds
            }
        if not registry:
            raise ValueError("a worker needs at least one job handler")
        return registry

    @property
    def kinds(self) -> list[str]:
        return list(self.handlers)

    def owns_singleton_duties(self) -> bool:
        """Agent maintenance and outbound notification delivery run on one worker.

        That worker is the one serving agent kinds. A collection-only worker
        skips both, so two compose processes do not each write the outbox or
        scan the agent tables on every poll.
        """

        return any(kind in _MAINTENANCE_RESET_KINDS for kind in self.kinds)

    async def refresh_settings(self, session: AsyncSession) -> bool:
        """Reload settings and rebuild the default handlers if the store changed.

        Returns whether a reload happened. Costs one ``revision`` read when
        nothing changed; a no-op for a worker with injected handlers.
        """

        if not self._reloads_settings:
            return False
        revision = await store_for(session, self._base_settings).revision()
        if self._settings_revision is None or revision == self._settings_revision:
            self._settings_revision = revision
            return False
        settings = await load_settings(session, base=self._base_settings)
        self.handlers = self._registry(_configured_job_handlers(settings, runner=self.runner, kinds=self._kinds))
        self.settings = settings
        # Config documents bump the same revision (CD4): reload any whose own
        # revision moved so the sync config readers see the next job's values.
        from investment_agent.config_docs import loader as config_docs

        await config_docs.refresh_if_changed(session)
        log.info(
            "worker.settings_reloaded",
            worker_id=self.worker_id,
            revision=revision,
            previous_revision=self._settings_revision,
        )
        self._settings_revision = revision
        return True

    async def recover_stale(self, *, stale_after_seconds: float) -> tuple[list[int], list[int]]:
        now = datetime.now(UTC)
        async with session_scope() as session:
            repository = PipelineRunRepository(session)
            requeued, failed = await repository.recover_stale(
                kinds=self.kinds,
                stale_before=now - timedelta(seconds=stale_after_seconds),
                now=now,
            )
            outcomes = [(run_id, True) for run_id in requeued] + [
                (run_id, False) for run_id in failed
            ]
            for run_id, was_requeued in outcomes:
                run = await repository.get(run_id)
                if run is None:
                    continue
                handler = self.handlers.get(run.kind)
                if handler is not None:
                    await handler.on_recovered(session, run, requeued=was_requeued, now=now)
            return requeued, failed

    def _maintenance_due(self) -> bool:
        """Whether the poll should run the maintenance block now.

        Idle polls skip the full scans until ``maintenance_interval_seconds``
        elapsed, so an empty queue no longer pays a group of maintenance
        transactions every second. Only an agent kind resets the interval:
        those jobs enqueue collectors, reviews or discovery. A snapshot or
        backfill shard does not.
        """
        now = time.monotonic()
        if now < self._maintenance_at:
            return False
        self._maintenance_at = now + self.maintenance_interval_seconds
        return True

    async def run_once(self, *, run_id: int | None = None) -> int | None:
        """Claim and run one job; ``run_id`` claims that specific queued run."""

        if self._reloads_settings and self.owns_singleton_duties():
            from investment_agent.investor.notifications import deliver_one
            await deliver_one(self.settings)
        async with session_scope() as session:
            await self.refresh_settings(session)
            if self._reloads_settings and self.owns_singleton_duties() and self._maintenance_due():
                from investment_agent.agent.tasks import TaskService

                await TaskService(session).expire_due(now=datetime.now(UTC), limit=100)
                await TaskService(session).retain_events(now=datetime.now(UTC), limit=500)
                from investment_agent.agent.conversations import ConversationService
                await ConversationService(session, self.settings).purge_archived(now=datetime.now(UTC), limit=50)
                from investment_agent.agent.observation import resume_collectors
                await resume_collectors(session)
                from investment_agent.investor.monitoring import MonitoringService
                await MonitoringService(session, self.settings).maintain(limit=50)
                from investment_agent.investor.discovery import DiscoveryService
                await DiscoveryService(session, self.settings).maintain()
                await wake_supplemental_updates(session, settings=self.settings)
            run = await PipelineRunRepository(session).claim_next(
                worker_id=self.worker_id,
                kinds=self.kinds,
                run_id=run_id,
            )
            if run is None:
                return None
            job = ClaimedJob(
                run_id=run.id,
                kind=run.kind,
                lease=RunLease(
                    run_id=run.id,
                    worker_id=self.worker_id,
                    attempt=run.attempt_count,
                ),
                listing_id=run.listing_id,
                universe_code=run.universe_code,
                request_json=dict(run.request_json or {}),
            )
            handler = self.handlers[job.kind]
            await handler.on_claimed(session, job)

        if job.kind in _MAINTENANCE_RESET_KINDS:
            # This kind can enqueue collectors, reviews or discovery. Run
            # maintenance on the next poll instead of waiting out the interval.
            self._maintenance_at = 0.0
        try:
            # Every lifecycle update made for this run is fenced by the lease,
            # so a worker that lost its claim cannot clobber a newer attempt.
            with lease_scope(job.lease):
                outcome = await handler.execute(job, self)
            if outcome == "completed":
                log.info(
                    "research.worker.completed",
                    run_id=job.run_id,
                    worker_id=self.worker_id,
                    kind=job.kind,
                )
        except LeaseLostError as exc:
            log.warning(
                "research.worker.lease_lost",
                run_id=job.run_id,
                worker_id=self.worker_id,
                attempt=job.lease.attempt,
                detail=exc.detail,
            )
        except Exception as exc:
            await self._settle_failure(exc, job=job, handler=handler)
        finally:
            await handler.finalize(job)
        return job.run_id

    async def run_with_heartbeat[T](
        self, lease: RunLease, work: Callable[[], Awaitable[T]]
    ) -> T:
        """Run ``work`` while a background task keeps the claim's heartbeat fresh.

        If the heartbeat discovers the lease was lost (stale recovery handed the
        run to another worker), ``work`` is cancelled and LeaseLostError is
        raised so this worker stops without touching the run. Work still
        running after :attr:`max_job_seconds` is cancelled too and
        :class:`JobWallClockExceededError` is raised for the caller to settle.
        """

        work_task: asyncio.Task[T] = asyncio.create_task(_as_coroutine(work))
        heartbeat_task = asyncio.create_task(self._heartbeat_loop(lease, work_task))
        try:
            await asyncio.wait({work_task}, timeout=self.max_job_seconds)
            if not work_task.done():
                await self._give_up_on(work_task, lease)
            return work_task.result()
        except asyncio.CancelledError:
            # Awaiting a task passes this coroutine's own cancellation on to
            # it (worker shutdown); ``asyncio.wait`` does not, so do it here.
            work_task.cancel()
            lost = heartbeat_task.done() and not heartbeat_task.cancelled()
            lost_error = heartbeat_task.result() if lost else None
            if lost_error is not None and work_task.cancelled():
                current = asyncio.current_task()
                if current is None or not current.cancelling():
                    raise lost_error from None
            raise
        finally:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task

    async def _give_up_on(self, work_task: asyncio.Task[Any], lease: RunLease) -> None:
        """Cancel a job that passed the time limit and wait for its cleanup."""

        log.warning(
            "research.worker.job_over_limit",
            run_id=lease.run_id,
            worker_id=self.worker_id,
            attempt=lease.attempt,
            limit_seconds=self.max_job_seconds,
        )
        self.overdue_run_id = lease.run_id
        work_task.cancel()
        # ``finally`` blocks get CANCEL_GRACE_SECONDS; a job that ignores its
        # cancellation is left running on its own, never awaited again.
        await asyncio.wait({work_task}, timeout=CANCEL_GRACE_SECONDS)
        if work_task.done() and not work_task.cancelled():
            self.overdue_run_id = None  # it finished by itself as the limit ran out
            return
        raise JobWallClockExceededError(seconds=self.max_job_seconds)

    async def _heartbeat_loop(
        self, lease: RunLease, work_task: asyncio.Task[Any]
    ) -> LeaseLostError | None:
        while not work_task.done():
            await asyncio.sleep(self.heartbeat_interval_seconds)
            if work_task.done():
                return None
            try:
                async with session_scope() as session:
                    await PipelineRunRepository(session).heartbeat(lease.run_id, lease=lease)
            except LeaseLostError as exc:
                if work_task.done():
                    return None
                log.warning(
                    "research.worker.heartbeat_lease_lost",
                    run_id=lease.run_id,
                    worker_id=lease.worker_id,
                    attempt=lease.attempt,
                    detail=exc.detail,
                )
                work_task.cancel()
                return exc
            except Exception:
                # A transient DB error must not kill the run; the next beat
                # retries well before the stale threshold.
                log.exception(
                    "research.worker.heartbeat_failed",
                    run_id=lease.run_id,
                    worker_id=lease.worker_id,
                )
        return None

    async def _settle_failure(
        self,
        exc: Exception,
        *,
        job: ClaimedJob,
        handler: JobHandler,
    ) -> None:
        """Decide retry-or-terminal for a failed attempt in one transaction."""

        lease = job.lease
        run_id = lease.run_id
        retry_scheduled = False
        try:
            async with session_scope() as session:
                repository = PipelineRunRepository(session)
                if is_transient_error(exc):
                    error = f"retry scheduled: {_safe_error_summary(exc)}"
                    retry_at = datetime.now(UTC) + timedelta(
                        seconds=self.retry_base_delay_seconds
                        * (2 ** max(lease.attempt - 1, 0))
                    )
                    retry_scheduled = await repository.schedule_retry(
                        run_id,
                        error_summary=error,
                        available_at=retry_at,
                        lease=lease,
                    )
                    if retry_scheduled:
                        await handler.on_retry_scheduled(session, job, error)
                if not retry_scheduled:
                    await repository.mark_failed(run_id, _safe_error_summary(exc), lease=lease)
        except LeaseLostError as lost:
            log.warning(
                "research.worker.lease_lost",
                run_id=run_id,
                worker_id=self.worker_id,
                attempt=lease.attempt,
                detail=lost.detail,
                error=str(exc),
            )
            return
        if retry_scheduled:
            log.warning(
                "research.worker.retry_scheduled",
                run_id=run_id,
                worker_id=self.worker_id,
                error=str(exc),
            )
        else:
            log.error(
                "research.worker.failed",
                run_id=run_id,
                worker_id=self.worker_id,
                exc_info=exc,
            )


async def _as_coroutine[T](work: Callable[[], Awaitable[T]]) -> T:
    return await work()


async def _sync_watchlist_refresh(*, run_id: int, listing_id: int) -> None:
    async with session_scope() as session:
        run = await PipelineRunRepository(session).get(run_id)
        if run is None or run.status not in TERMINAL_RUN_STATUSES:
            return
        await WatchlistRepository(session).mark_refresh_finished(
            listing_id,
            run_id=run_id,
            status=run.status,
            refreshed_at=run.finished_at or datetime.now(UTC),
            error=run.error_summary,
        )


async def _trigger_change_review(
    *, settings: Settings, run_id: int, listing_id: int | None
) -> None:
    """Fire the change-triggered review, if any (design §8).

    ``trigger_change_review`` swallows ``RoundRejected`` itself; this wrapper
    only supplies a session and the effective trading calendar. The caller
    keeps its own error boundary so a review never fails the research run.
    """

    if listing_id is None:
        return
    from investment_agent.review_panel.triggering import (
        load_effective_calendar,
        trigger_change_review,
    )

    calendar = load_effective_calendar()
    async with session_scope() as session:
        await trigger_change_review(
            session,
            settings,
            listing_id=listing_id,
            run_id=run_id,
            calendar=calendar,
        )


async def _notify_meaningful_change(*, settings: Settings, run_id: int) -> str | None:
    """Write the change notification for one run at most once (meaningful
    changes, or the first run after a data-source switch).

    The target path is deterministic per run, the write is atomic, and an
    already-written file is reused, so a crash between writing the file and
    recording it never produces a second notification.
    """

    async with session_scope() as session:
        change_set = await ResearchChangeRepository(session).by_run(run_id)
        snapshot = await ResearchSnapshotRepository(session).by_run(run_id)
        # A data-source switch (P1-B5) is announced even though its deltas are
        # suppressed, so the user learns why the score may have jumped.
        if (
            change_set is None
            or snapshot is None
            or not (
                change_set.has_meaningful_changes
                or change_set.diff_json.get("source_changed") is True
            )
        ):
            return None
        if change_set.notification_path is not None:
            existing = _existing_notification(change_set.notification_path)
            if existing is not None:
                return str(existing)
        diff = change_set.diff_json
        previous_run_id = diff.get("previous_run_id")
        previous_id = previous_run_id if isinstance(previous_run_id, int) else None
        ticker = f"{snapshot.symbol}.{snapshot.market}"
        company_name = snapshot.company_name
        notification_date = snapshot.as_of.isoformat()

    notifier = FileNotifier(settings.data_dir / "notifications")
    channel_metadata: dict[str, object] = {
        "kind": "research_change",
        "run_id": run_id,
        "date": notification_date,
    }
    content = render_change_notification(
        ticker=ticker,
        company_name=company_name,
        current_run_id=run_id,
        previous_run_id=previous_id,
        diff=diff,
    )
    target = notifier.target_path(content.format, channel_metadata)
    if not target.is_file():
        result = await notifier.send(content, channel_metadata=channel_metadata)
        if not result.success or result.target is None:
            raise RuntimeError(result.error or "research change notification failed")
        target = Path(result.target)
    async with session_scope() as session:
        await ResearchChangeRepository(session).mark_notified(
            run_id,
            path=str(target),
        )
    return str(target)


def _existing_notification(raw_path: str) -> Path | None:
    path = Path(raw_path)
    return path if path.is_file() else None


async def run_worker(
    *,
    settings: Settings,
    worker_id: str,
    poll_interval_seconds: float = 1.0,
    stale_after_seconds: float = 300.0,
    max_job_seconds: float = DEFAULT_MAX_JOB_SECONDS,
    once: bool = False,
    recovery_interval_seconds: float | None = None,
    heartbeat_interval_seconds: float | None = None,
    maintenance_interval_seconds: float = 30.0,
    worker: ResearchWorker | None = None,
    kinds: Collection[str] | None = None,
) -> None:
    """Poll for work until cancelled (or one iteration with ``once``).

    Stale claims are recovered at startup and then every
    ``recovery_interval_seconds`` (default ``stale_after / 2``), so runs
    orphaned by a crashed peer are picked up without restarting a worker.
    Any error in an iteration is logged and retried with exponential backoff;
    a database hiccup never terminates the worker loop. A job that passes the
    time limit is the one way out: :class:`WorkerRestartError` is raised
    so the process ends and its supervisor (compose: ``restart: unless-stopped``)
    starts a clean one.
    """

    if worker is None:
        settings, revision = await import_and_load(settings)
        worker = ResearchWorker(
            settings=settings,
            settings_revision=revision,
            worker_id=worker_id,
            heartbeat_interval_seconds=(
                heartbeat_interval_seconds
                if heartbeat_interval_seconds is not None
                else max(stale_after_seconds / 4, 1.0)
            ),
            maintenance_interval_seconds=maintenance_interval_seconds,
            max_job_seconds=max_job_seconds,
            kinds=kinds,
        )
    recovery_interval = (
        recovery_interval_seconds
        if recovery_interval_seconds is not None
        else max(stale_after_seconds / 2, poll_interval_seconds)
    )
    last_recovery: float | None = None
    consecutive_errors = 0
    log.info(
        "research.worker.started",
        worker_id=worker_id,
        kinds=getattr(worker, "kinds", None),
    )
    while True:
        try:
            now = time.monotonic()
            if last_recovery is None or now - last_recovery >= recovery_interval:
                requeued, failed = await worker.recover_stale(
                    stale_after_seconds=stale_after_seconds
                )
                last_recovery = now
                if requeued or failed:
                    log.info(
                        "research.worker.recovered_stale",
                        worker_id=worker_id,
                        requeued_run_ids=requeued,
                        failed_run_ids=failed,
                    )
            run_id = await worker.run_once()
            consecutive_errors = 0
        except Exception:
            if once:
                raise
            consecutive_errors += 1
            backoff = min(
                poll_interval_seconds * (2 ** (consecutive_errors - 1)),
                MAX_LOOP_BACKOFF_SECONDS,
            )
            log.exception(
                "research.worker.loop_error",
                worker_id=worker_id,
                consecutive_errors=consecutive_errors,
                backoff_seconds=backoff,
            )
            await asyncio.sleep(backoff)
            continue
        if once:
            return
        if worker.overdue_run_id is not None:
            raise WorkerRestartError(worker.overdue_run_id)
        if run_id is None:
            await asyncio.sleep(poll_interval_seconds)
