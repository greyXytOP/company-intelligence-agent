"""Application settings. Every secret comes from the environment."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///local.db"

    google_service_account_json: str = ""
    google_sheet_id: str = ""
    google_sheet_tab: str = "Companies"

    gemini_api_key: str = ""
    # Tried in order. A later model is used when an earlier one stays rate limited or unavailable.
    gemini_models: str = "gemini-3.6-flash,gemini-3.5-flash-lite,gemini-3.8-flash"
    ai_timeout_seconds: float = 75
    ai_attempts_per_model: int = 2

    run_api_token: str = ""

    # A public page about this deployment. Sent only to Wikidata and Wikipedia, which ask bots for it.
    contact_url: str = ""

    scheduler_enabled: bool = True
    scheduler_interval_minutes: int = 3

    max_companies_per_run: int = 10
    max_pages_per_site: int = 7
    page_timeout_seconds: int = 45
    company_budget_seconds: int = 420
    research_ttl_days: int = 30
    max_attempts: int = 3
    retry_delay_minutes: int = 10
    stale_run_minutes: int = 3

    host: str = "0.0.0.0"  # noqa: S104  (a container has to listen on every interface)
    port: int = 8000
    log_level: str = "INFO"

    @property
    def run_token_required(self) -> bool:
        """Runs need the token unless the server only accepts connections from its own computer."""
        return self.host not in ("127.0.0.1", "localhost", "::1")

    @property
    def model_list(self) -> list[str]:
        return [m.strip() for m in self.gemini_models.split(",") if m.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
