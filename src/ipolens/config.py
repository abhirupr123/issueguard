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
    job_max_attempts: int = 5
    job_backoff_seconds: float = 2.0
    job_backoff_cap_seconds: float = 300.0
    job_poll_interval_seconds: float = 1.0
    job_visibility_timeout_seconds: int = 300
    job_heartbeat_seconds: float = 30.0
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
