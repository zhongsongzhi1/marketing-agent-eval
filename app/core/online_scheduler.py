"""线上评测调度：定时抽样评测未处理的线上运行，并在质量跌破阈值时告警。"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.services import alert_service, online_eval_service
from app.services.online_eval_service import SAMPLE_STRATEGIES, rule_only_specs

logger = logging.getLogger(__name__)


class OnlineEvalScheduler:
    def __init__(
        self,
        *,
        interval_seconds: float | None = None,
        batch_limit: int | None = None,
        include_llm: bool | None = None,
        sample_strategy: str | None = None,
        per_group: int | None = None,
        alert_url: str | None = None,
        fail_rate_threshold: float | None = None,
        min_results: int | None = None,
        alert_window_minutes: int | None = None,
    ) -> None:
        self.interval_seconds = (
            interval_seconds
            if interval_seconds is not None
            else settings.ONLINE_EVAL_INTERVAL_SECONDS
        )
        self.batch_limit = (
            batch_limit if batch_limit is not None else settings.ONLINE_EVAL_BATCH_LIMIT
        )
        self.include_llm = (
            include_llm if include_llm is not None else settings.ONLINE_EVAL_INCLUDE_LLM
        )
        self.sample_strategy = (
            sample_strategy
            if sample_strategy is not None
            else settings.ONLINE_EVAL_SAMPLE_STRATEGY
        )
        if self.sample_strategy not in SAMPLE_STRATEGIES:
            logger.warning(
                "invalid ONLINE_EVAL_SAMPLE_STRATEGY %r, fallback to 'recent'",
                self.sample_strategy,
            )
            self.sample_strategy = "recent"
        self.per_group = (
            per_group if per_group is not None else settings.ONLINE_EVAL_PER_GROUP
        )
        if self.per_group < 1:
            logger.warning(
                "invalid ONLINE_EVAL_PER_GROUP %r, fallback to 5", self.per_group
            )
            self.per_group = 5
        self.alert_url = alert_url if alert_url is not None else settings.ALERT_WEBHOOK_URL
        self.fail_rate_threshold = (
            fail_rate_threshold
            if fail_rate_threshold is not None
            else settings.ALERT_FAIL_RATE_THRESHOLD
        )
        self.min_results = (
            min_results if min_results is not None else settings.ALERT_MIN_RESULTS
        )
        self.alert_window_minutes = (
            alert_window_minutes
            if alert_window_minutes is not None
            else settings.ALERT_WINDOW_MINUTES
        )
        self._task: asyncio.Task | None = None
        self._stop: asyncio.Event | None = None
        self.last_run: dict | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="online-eval-scheduler")
        logger.info(
            "online evaluation scheduler started, interval=%ss", self.interval_seconds
        )

    async def stop(self) -> None:
        if self._stop is None:
            return
        self._stop.set()
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._stop = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 单次调度失败不能终止整个轮询
                logger.exception("online evaluation tick failed")

            stop = self._stop
            if stop is None or stop.is_set():
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue
        logger.info("online evaluation scheduler stopped")

    async def run_once(self) -> dict:
        specs = None if self.include_llm else rule_only_specs()
        window_start = datetime.now(timezone.utc) - timedelta(
            minutes=self.alert_window_minutes
        )

        async with AsyncSessionLocal() as session:
            runs = await online_eval_service.evaluate_pending_runs(
                session,
                limit=self.batch_limit,
                specs=specs,
                strategy=self.sample_strategy,
                per_group=self.per_group,
            )
            summary = await online_eval_service.summarize_online(
                session, since=window_start
            )

        evaluated = sum(1 for item in runs if item["status"] == "EVALUATED")
        alerted = False
        alert_error = None
        if self.alert_url and alert_service.should_alert(
            summary,
            threshold=self.fail_rate_threshold,
            min_results=self.min_results,
        ):
            payload = alert_service.build_payload(
                summary, threshold=self.fail_rate_threshold
            )
            try:
                await alert_service.send_alert(self.alert_url, payload)
                alerted = True
            except alert_service.AlertError as exc:
                alert_error = str(exc)
                logger.warning("alert webhook failed: %s", exc)

        result = {
            "evaluated": evaluated,
            "skipped_runs": len(runs) - evaluated,
            "alerted": alerted,
            "alert_error": alert_error,
            "summary": summary,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
        self.last_run = result
        if evaluated or alerted:
            logger.info(
                "online evaluation tick evaluated=%s alerted=%s pass_rate=%s",
                evaluated,
                alerted,
                summary.get("pass_rate"),
            )
        return result


online_eval_scheduler = OnlineEvalScheduler()
