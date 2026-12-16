from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.cases import router as case_router
from app.api.cases import version_router as case_version_router
from app.api.changes import router as change_router
from app.api.dashboard import router as dashboard_router
from app.api.datasets import router as dataset_router
from app.api.execution import router as execution_router
from app.api.execution import system_router as execution_system_router
from app.api.health import router as health_router
from app.api.issues import router as issue_router
from app.api.online import router as online_router
from app.api.replays import router as replay_router
from app.api.reports import router as report_router
from app.api.run_cases import router as run_case_router
from app.api.tasks import router as task_router
from app.api.trends import router as trend_router
from app.api.ui import router as ui_router
from app.core.config import settings
from app.core.database import engine
from app.core.logging import RequestLoggingMiddleware, setup_logging
from app.core.online_scheduler import online_eval_scheduler
from app.core.security import ApiKeyMiddleware
from app.core.worker_pool import execution_worker_pool


setup_logging(settings.LOG_LEVEL)


@asynccontextmanager
async def lifespan(app: FastAPI):

    print("Marketing Agent Evaluation starting...")

    await execution_worker_pool.ensure_started(settings.QUEUE_INPROCESS_WORKERS)

    if settings.ONLINE_EVAL_ENABLED:
        await online_eval_scheduler.start()

    yield

    await online_eval_scheduler.stop()
    await execution_worker_pool.stop()
    await engine.dispose()

    print("Marketing Agent Evaluation stopped.")


app = FastAPI(
    title=settings.APP_NAME,
    debug=settings.DEBUG,
    lifespan=lifespan,
)

app.add_middleware(ApiKeyMiddleware)
app.add_middleware(RequestLoggingMiddleware)


app.include_router(health_router, tags=["Health"])
app.include_router(dataset_router)
app.include_router(case_router)
app.include_router(case_version_router)
app.include_router(run_case_router)
app.include_router(task_router)
app.include_router(execution_router)
app.include_router(execution_system_router)
app.include_router(issue_router)
app.include_router(change_router)
app.include_router(trend_router)
app.include_router(report_router)
app.include_router(dashboard_router)
app.include_router(online_router)
app.include_router(replay_router)
app.include_router(ui_router)


@app.get("/")
async def root():

    return {"message": "Welcome to Marketing Agent Evaluation"}
