"""PostgreSQL 执行队列：SKIP LOCKED 领取、租约心跳、跨实例安全的聚合。

Case Run 行本身就是队列：PENDING 可被领取，领取后写 locked_by + 租约时间；
租约过期视为实例失联，其他实例可以重新领取。
"""

import asyncio
import contextlib
import logging
import os
import socket
import uuid
from collections.abc import Callable

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runner import AgentRunner, get_agent_runner
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models import AgentRun, EvalCaseRun, EvalResult
from app.services.execution_service import InvalidRunStateError, execute_case_run
from app.services.task_service import TaskServiceError, complete_task

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = ("PENDING", "RUNNING")

RUN_MODE_REPLAY = "REPLAY"


def _exclude_replay_results():
    # 回放结果复用源 case_run，不能用来判定用例已评测；离线结果 agent_run_id 为 NULL 需保留
    return or_(
        EvalResult.agent_run_id.is_(None),
        EvalResult.agent_run_id.not_in(
            select(AgentRun.id).where(AgentRun.run_mode == RUN_MODE_REPLAY)
        ),
    )

CLAIM_SQL = text(
    """
    WITH claimed AS (
        SELECT id
        FROM eval_case_run
        WHERE run_status = 'PENDING'
           OR (run_status = 'RUNNING' AND lease_expires_at < now())
        ORDER BY id
        FOR UPDATE SKIP LOCKED
        LIMIT :batch_size
    )
    UPDATE eval_case_run AS r
    SET run_status = 'RUNNING',
        locked_by = :worker_id,
        lease_expires_at = now() + make_interval(secs => :lease_seconds),
        heartbeat_at = now(),
        started_at = COALESCE(r.started_at, now()),
        retry_count = CASE
            WHEN r.run_status = 'RUNNING' THEN r.retry_count + 1
            ELSE r.retry_count
        END
    FROM claimed
    WHERE r.id = claimed.id
    RETURNING r.id AS case_run_id, r.task_id, r.retry_count
    """
)

RENEW_SQL = text(
    """
    UPDATE eval_case_run
    SET lease_expires_at = now() + make_interval(secs => :lease_seconds),
        heartbeat_at = now()
    WHERE id = :case_run_id AND locked_by = :worker_id AND run_status = 'RUNNING'
    """
)

RELEASE_SQL = text(
    """
    UPDATE eval_case_run
    SET run_status = 'PENDING', locked_by = NULL, lease_expires_at = NULL
    WHERE id = :case_run_id AND locked_by = :worker_id AND run_status = 'RUNNING'
    """
)

FAIL_SQL = text(
    """
    UPDATE eval_case_run
    SET run_status = 'FAILED',
        error_code = 'QUEUE_MAX_RETRY',
        error_message = :error_message,
        completed_at = now(),
        locked_by = NULL,
        lease_expires_at = NULL
    WHERE id = :case_run_id
    """
)

METRICS_SQL = text(
    """
    SELECT
        count(*) FILTER (WHERE run_status = 'PENDING') AS pending,
        count(*) FILTER (WHERE run_status = 'RUNNING' AND lease_expires_at < now())
            AS expired_leases,
        extract(
            epoch FROM now() - min(created_at) FILTER (WHERE run_status = 'PENDING')
        ) AS oldest_pending_seconds
    FROM eval_case_run
    """
)


class ExecutionWorkerPool:
    """进程内 Worker 池，消费数据库队列；可多实例并行部署。"""

    def __init__(
        self, runner_factory: Callable[[], AgentRunner] = get_agent_runner
    ) -> None:
        self._runner_factory = runner_factory
        self._runners: dict[int, AgentRunner] = {}
        self._workers: list[asyncio.Task] = []
        self._stop = False
        self._running = 0
        self._processed = 0
        self._recovered = 0
        self._failed = 0

    def register_runner(self, task_id: int, runner: AgentRunner) -> None:
        """允许某次投递指定 Runner（测试注入或临时灰度）。"""

        self._runners[task_id] = runner

    def _runner_for(self, task_id: int) -> AgentRunner:
        return self._runners.get(task_id) or self._runner_factory()

    async def ensure_started(self, worker_count: int) -> bool:
        if worker_count <= 0:
            return False
        await self.start(worker_count)
        return True

    async def start(self, worker_count: int = 2) -> None:
        if self._workers:
            return
        self._stop = False
        for index in range(max(1, worker_count)):
            self._workers.append(
                asyncio.create_task(
                    self._worker_loop(index), name=f"pg-queue-worker-{index}"
                )
            )

    async def stop(self) -> None:
        self._stop = True
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    def stats(self) -> dict:
        return {
            "workers": len(self._workers),
            "running": self._running,
            "processed": self._processed,
            "recovered": self._recovered,
            "failed": self._failed,
        }

    # ------------------------------------------------------------ 内部实现

    async def _worker_loop(self, index: int) -> None:
        worker_id = (
            f"{socket.gethostname()}-{os.getpid()}-{index}-{uuid.uuid4().hex[:6]}"
        )
        claimed: list = []
        try:
            while not self._stop:
                try:
                    claimed = await self._claim(worker_id)
                except Exception:  # noqa: BLE001  领取失败只影响本轮
                    logger.exception("worker %s failed to claim jobs", worker_id)
                    await asyncio.sleep(settings.QUEUE_POLL_INTERVAL)
                    continue

                if not claimed:
                    await asyncio.sleep(settings.QUEUE_POLL_INTERVAL)
                    continue

                task_ids = {row.task_id for row in claimed}
                for row in claimed:
                    if self._stop:
                        break
                    await self._run_claimed(worker_id, row)
                claimed = []

                for task_id in task_ids:
                    await self._aggregate_if_finished(task_id)
        except asyncio.CancelledError:
            raise
        finally:
            for row in claimed:
                await self._release_safely(worker_id, row.case_run_id)

    async def _claim(self, worker_id: str) -> list:
        async with AsyncSessionLocal() as session:
            rows = (
                await session.execute(
                    CLAIM_SQL,
                    {
                        "batch_size": settings.QUEUE_BATCH_SIZE,
                        "worker_id": worker_id,
                        "lease_seconds": settings.QUEUE_LEASE_SECONDS,
                    },
                )
            ).all()
            await session.commit()
        self._recovered += sum(1 for row in rows if row.retry_count > 0)
        return list(rows)

    async def _run_claimed(self, worker_id: str, row) -> None:
        self._running += 1
        heartbeat = asyncio.create_task(
            self._heartbeat(worker_id, row.case_run_id)
        )
        try:
            await self._execute(row)
        except Exception:  # noqa: BLE001  单条异常不能拖垮 Worker
            logger.exception("worker %s failed on case run %s", worker_id, row.case_run_id)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            self._running -= 1
            self._processed += 1

    async def _execute(self, row) -> None:
        async with AsyncSessionLocal() as session:
            try:
                existing = await session.scalar(
                    select(func.count())
                    .select_from(EvalResult)
                    .where(
                        EvalResult.case_run_id == row.case_run_id,
                        _exclude_replay_results(),
                    )
                )
                if existing:
                    # 上次已写完评测结果但没落终态：直接收敛，避免重复评测
                    await self._finalize_from_results(session, row.case_run_id)
                    await session.commit()
                    return

                await execute_case_run(
                    session,
                    task_id=row.task_id,
                    case_run_id=row.case_run_id,
                    runner=self._runner_for(row.task_id),
                )
                await session.commit()
            except InvalidRunStateError:
                await session.rollback()
            except Exception as exc:  # noqa: BLE001
                await session.rollback()
                self._failed += 1
                logger.exception("case run %s failed", row.case_run_id)
                await self._handle_failure(row, str(exc))

    async def _finalize_from_results(
        self, session: AsyncSession, case_run_id: int
    ) -> None:
        await session.execute(
            text(
                """
                UPDATE eval_case_run
                SET run_status = 'SUCCESS',
                    completed_at = COALESCE(completed_at, now()),
                    locked_by = NULL,
                    lease_expires_at = NULL
                WHERE id = :case_run_id
                  AND EXISTS (
                      SELECT 1 FROM eval_result r
                      WHERE r.case_run_id = :case_run_id
                        AND (
                            r.agent_run_id IS NULL
                            OR r.agent_run_id NOT IN (
                                SELECT id FROM agent_run WHERE run_mode = 'REPLAY'
                            )
                        )
                  )
                """
            ),
            {"case_run_id": case_run_id},
        )

    async def _handle_failure(self, row, error_message: str) -> None:
        async with AsyncSessionLocal() as session:
            if row.retry_count >= settings.QUEUE_MAX_RETRY:
                await session.execute(
                    FAIL_SQL,
                    {"case_run_id": row.case_run_id, "error_message": error_message[:2000]},
                )
            else:
                await session.execute(
                    RELEASE_SQL,
                    {"case_run_id": row.case_run_id},
                )
            await session.commit()

    async def _release_safely(self, worker_id: str, case_run_id: int) -> None:
        try:
            async with AsyncSessionLocal() as session:
                await session.execute(
                    RELEASE_SQL,
                    {"case_run_id": case_run_id, "worker_id": worker_id},
                )
                await session.commit()
        except Exception:  # noqa: BLE001  停机路径不影响主流程
            logger.exception("failed to release case run %s", case_run_id)

    async def _heartbeat(self, worker_id: str, case_run_id: int) -> None:
        interval = max(1.0, settings.QUEUE_LEASE_SECONDS / 3)
        while True:
            await asyncio.sleep(interval)
            try:
                async with AsyncSessionLocal() as session:
                    await session.execute(
                        RENEW_SQL,
                        {
                            "case_run_id": case_run_id,
                            "worker_id": worker_id,
                            "lease_seconds": settings.QUEUE_LEASE_SECONDS,
                        },
                    )
                    await session.commit()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001  续租失败由租约超时兜底
                logger.exception("failed to renew lease for case run %s", case_run_id)

    async def _aggregate_if_finished(self, task_id: int) -> None:
        async with AsyncSessionLocal() as session:
            remaining = await session.scalar(
                select(func.count())
                .select_from(EvalCaseRun)
                .where(
                    EvalCaseRun.task_id == task_id,
                    EvalCaseRun.run_status.in_(ACTIVE_STATUSES),
                )
            )
            if remaining:
                return
            try:
                await complete_task(session, task_id)
                await session.commit()
            except TaskServiceError:
                await session.rollback()


async def queue_metrics(session: AsyncSession) -> dict:
    """队列深度与最旧积压时间，供运观测。"""

    row = (await session.execute(METRICS_SQL)).one()
    return {
        "pending": int(row.pending or 0),
        "expired_leases": int(row.expired_leases or 0),
        "oldest_pending_seconds": (
            round(float(row.oldest_pending_seconds), 2)
            if row.oldest_pending_seconds is not None
            else None
        ),
    }


execution_worker_pool = ExecutionWorkerPool()
