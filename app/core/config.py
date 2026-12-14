from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):

    APP_NAME: str = "Marketing Agent Evaluation"

    APP_ENV: str = "development"

    DEBUG: bool = True

    DATABASE_URL: str

    # 可选鉴权：配置后业务接口要求 X-API-Key，/health 等探针接口始终放行
    API_KEY: str | None = None

    # 结构化日志级别
    LOG_LEVEL: str = "INFO"

    # 进程内 Worker 数量；置 0 表示只由独立进程（python -m app.worker）消费队列
    QUEUE_INPROCESS_WORKERS: int = 2

    # 单次向数据库领取的 Case Run 数量
    QUEUE_BATCH_SIZE: int = 2

    # 租约时长与轮询间隔（秒）
    QUEUE_LEASE_SECONDS: int = 120
    QUEUE_POLL_INTERVAL: float = 0.5

    # 同一 Case Run 的最大重试次数，超过后置为 FAILED
    QUEUE_MAX_RETRY: int = 3

    # LLM Judge：OpenAI 兼容接口，未配置 API Key 时 LLM 指标记为 ERROR
    LLM_API_BASE_URL: str = "https://api.deepseek.com/v1"
    LLM_API_KEY: str | None = None
    LLM_MODEL: str = "deepseek-chat"
    LLM_TIMEOUT_SECONDS: float = 60.0

    # 被测 Agent：static 用内置占位实现，loan_marketing 调真实营销文案服务
    AGENT_RUNNER: str = "static"
    AGENT_BASE_URL: str = "http://127.0.0.1:8000"
    AGENT_GENERATE_PATH: str = "/api/v1/generate"
    AGENT_TIMEOUT_SECONDS: float = 120.0

    # 线上评测调度：按间隔抽样评测尚未评测的 PRODUCTION 运行
    ONLINE_EVAL_ENABLED: bool = False
    ONLINE_EVAL_INTERVAL_SECONDS: float = 300.0
    ONLINE_EVAL_BATCH_LIMIT: int = 20
    ONLINE_EVAL_INCLUDE_LLM: bool = True
    ONLINE_EVAL_SAMPLE_STRATEGY: str = "recent"
    ONLINE_EVAL_PER_GROUP: int = 5

    # 线上质量告警：时间窗内通过率低于阈值时推送 Webhook（飞书自定义机器人格式）
    ALERT_WEBHOOK_URL: str | None = None
    ALERT_FAIL_RATE_THRESHOLD: float = 0.2
    ALERT_MIN_RESULTS: int = 10
    ALERT_WINDOW_MINUTES: int = 60

    # 线上实时质量闸门：同步规则检查（禁用词 + 渠道长度），不调用 LLM
    GUARD_ENABLED: bool = True
    GUARD_BLOCK_RISK_LEVEL: str = "HIGH"
    GUARD_REVIEW_CHANNEL_MAX_CHARS: int = 70
    GUARD_FORBIDDEN_WORDS: str | None = None  # 逗号分隔，空则用 DEFAULT_FORBIDDEN_WORDS

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
