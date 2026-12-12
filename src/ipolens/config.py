"""Process configuration from the environment.

Nothing here reads a secret from disk. Production refuses the dev pepper and
refuses to seed the well-known local API keys.
"""

from functools import lru_cache
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_PEPPER = "dev-pepper-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "development"
    log_level: str = "INFO"
    database_url: str
    storage_backend: Literal["local", "s3"] = "local"
    storage_local_path: str = "./data/blobs"
    s3_endpoint_url: str | None = None
    s3_bucket: str | None = None
    s3_region: str = "auto"
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None
    api_key_pepper: str = DEFAULT_PEPPER
    seed_dev_keys: bool = False
    dev_api_keys: str = (
        "admin:dev-admin-key,analyst:dev-analyst-key,reviewer:dev-reviewer-key,approver:dev-approver-key"
    )
    max_upload_bytes: int = 100 * 1024 * 1024
    # Comma-separated document types. The first type is the preferred source.
    source_hierarchy: str = (
        "rhp,exchange_snapshot,issuer_filing,anchor,policy,exposure_summary,"
        "public_snapshot,prior_note,template,other"
    )
    # Exchange and public snapshots older than this are a stale_market exception.
    market_data_max_age_hours: int = 168
    # A cited value below this confidence is manual review, never a pass.
    low_confidence_below: str = "0.60"
    job_max_attempts: int = 5
    job_backoff_seconds: float = 2.0
    job_backoff_cap_seconds: float = 300.0
    job_poll_interval_seconds: float = 1.0
    job_visibility_timeout_seconds: int = 300
    job_heartbeat_seconds: float = 30.0
    # Queued plus running. Client ingest and enqueue stop at this depth.
    max_pending_jobs: int = 100
    # Loops inside one worker process. Each loop holds one job.
    worker_concurrency: int = 2
    # Seconds in the Retry-After header when the queue is full.
    queue_retry_after_seconds: int = 5
    # 0 stores one file per sha256. A positive value also writes a chunk-hash
    # manifest so a large PDF can be verified and rebuilt from those chunks.
    # The local backend implements the chunks. S3 checks the object body.
    storage_chunk_bytes: int = 0
    # Outbox relay. The default sink is a structured log. webhook posts JSON.
    outbox_batch_size: int = 50
    outbox_max_attempts: int = 5
    outbox_backoff_seconds: float = 2.0
    outbox_backoff_cap_seconds: float = 300.0
    outbox_sink: Literal["log", "webhook"] = "log"
    outbox_webhook_url: str = ""
    outbox_webhook_timeout_seconds: float = 10.0
    ocr_min_text_chars: int = 20
    ocr_enabled: bool = True
    llm_provider: Literal["bedrock", "gemini", "fake", "none"] = "none"
    # Tokens of model input per call. Long prospectuses are windowed, not rejected.
    llm_prompt_token_budget: int = 8000
    bedrock_region: str = "us-east-1"
    bedrock_model_id: str = ""
    gemini_model: str = "gemini-2.0-flash"
    gemini_api_key: str = ""
    port: int = 8000

    @field_validator(
        "max_pending_jobs",
        "worker_concurrency",
        "queue_retry_after_seconds",
        "outbox_batch_size",
        "outbox_max_attempts",
    )
    @classmethod
    def _at_least_one(cls, value: int) -> int:
        if value < 1:
            raise ValueError("must be at least 1")
        return value

    @field_validator("storage_chunk_bytes")
    @classmethod
    def _chunk_bytes(cls, value: int) -> int:
        if value < 0:
            raise ValueError("must be zero or positive")
        return value

    @field_validator("database_url")
    @classmethod
    def _driver(cls, value: str) -> str:
        if value.startswith("postgres://"):
            return "postgresql+psycopg://" + value.removeprefix("postgres://")
        if value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value.removeprefix("postgresql://")
        return value

    def assert_runtime_safe(self) -> None:
        if self.env.lower() != "production":
            return
        if self.seed_dev_keys:
            raise RuntimeError("SEED_DEV_KEYS must be false when ENV=production")
        if self.api_key_pepper == DEFAULT_PEPPER:
            raise RuntimeError("API_KEY_PEPPER must be changed when ENV=production")


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.assert_runtime_safe()
    return settings
