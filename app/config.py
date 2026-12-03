from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ADFLOW_", env_file=".env", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./adflow.db"
    # "kafka": docker compose (API, consumer, Celery worker, sandbox are separate services)
    # "memory": one process, no broker, the platform sandbox runs in-process (local dev, tests)
    event_bus: str = "memory"
    # "http": platforms are a separate HTTP service (sandbox), "inprocess": sandbox runs inside this process
    platform: str = "inprocess"
    kafka_bootstrap: str = "localhost:9092"
    redis_url: str = "redis://localhost:6379/0"
    sandbox_url: str = "http://localhost:9000"     # platform APIs (sandbox service)
    platform_token: str = "sandbox-token"
    sim_scale: float = 30.0                         # memory mode: simulated seconds per real second
    pull_interval_seconds: float = 10.0             # real seconds between platform pulls
    seed_demo_data: bool = True
    autopilot: bool = False                         # apply budget recommendations automatically (daily)


@lru_cache
def get_settings() -> Settings:
    return Settings()
