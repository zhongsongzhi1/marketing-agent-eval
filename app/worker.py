"""独立 Worker 进程入口：python -m app.worker

API 进程可以设置 QUEUE_INPROCESS_WORKERS=0，只由本进程消费数据库队列。
"""

import asyncio
import signal

from app.core.config import settings
from app.core.database import engine
from app.core.logging import setup_logging
from app.core.online_scheduler import online_eval_scheduler
from app.core.worker_pool import execution_worker_pool


async def run() -> None:
    setup_logging(settings.LOG_LEVEL)
    workers = settings.QUEUE_INPROCESS_WORKERS or 2
    await execution_worker_pool.start(workers)
    if settings.ONLINE_EVAL_ENABLED:
        await online_eval_scheduler.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Windows 不支持 loop.add_signal_handler
            signal.signal(sig, lambda *_: stop_event.set())

    print(f"evaluation worker started with {workers} workers, waiting for jobs...")
    await stop_event.wait()

    await execution_worker_pool.stop()
    await online_eval_scheduler.stop()
    await engine.dispose()
    print("evaluation worker stopped.")


if __name__ == "__main__":
    asyncio.run(run())
