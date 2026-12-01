from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TS_",
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
        allow_inf_nan=False,
    )

    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_backup_api_key: SecretStr = SecretStr("")
    admin_api_key: SecretStr = SecretStr("")
    operations_path: Path | None = None
    alert_email_to: str = Field(default="", pattern=r"^(?:[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+)?$")
    alert_mail_cli: str = "agently-cli"
    alert_mail_timeout: float = Field(30, gt=0, le=120)
    alert_mail_retry_interval: float = Field(300, ge=60)
    alert_cache_write_delay: float = Field(300, ge=0)
    alert_cache_write_cooldown: float = Field(86400, ge=0)
    stale_if_error: float = Field(86400, ge=0)
    circuit_threshold: int = Field(5, ge=1)
    circuit_cooldown: float = Field(30, gt=0)
    service_api_key: SecretStr = SecretStr("")
    upstream_url: str = "https://api.deepseek.com/v1/tools/search"
    balance_url: str = "https://api.deepseek.com/user/balance"
    balance_check_interval: float = Field(60, ge=5)
    balance_check_timeout: float = Field(10, gt=0, le=60)
    balance_low_cny: float = Field(10, ge=0)
    balance_low_usd: float = Field(2, ge=0)
    trust_env: bool = True
    host: str = "127.0.0.1"
    port: int = Field(8080, ge=1, le=65535)
    cache_path: Path = Path("data/search.sqlite3")
    leakage_corpus: Path | None = None
    upstream_qps: float = Field(20, gt=0)
    max_concurrency: int = Field(64, ge=1)
    max_pending: int = Field(256, ge=1)
    request_timeout: float = Field(120, gt=0)
    upstream_timeout: float = Field(30, gt=0)
    max_retries: int = Field(3, ge=0, le=10)
    retry_base: float = Field(0.5, gt=0)
    retry_max: float = Field(30, gt=0)
    cache_write_timeout: float = Field(0.2, gt=0)
    cache_ttl: float = Field(604800, ge=0)  # 0 means no expiration
    result_count: int = Field(5, ge=1, le=50)
    max_batch: int = Field(32, ge=1, le=256)
