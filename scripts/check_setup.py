"""Check every external service with the current configuration. Prints no secret values.

Usage: python -m scripts.check_setup
"""

import sys

from app.ai.qualification import GeminiClient
from app.config import get_settings
from app.database.connection import Database
from app.integrations.google_sheets import GoogleSheet


def main() -> int:
    settings = get_settings()

    def database() -> str:
        db = Database(settings.database_url)
        db.ping()
        return db.engine.dialect.name

    def sheet() -> str:
        rows = GoogleSheet(settings.google_service_account_json, settings.google_sheet_id,
                           settings.google_sheet_tab).read_rows()
        return f"{len(rows)} rows"

    def token() -> str:
        if len(settings.run_api_token) < 20:
            raise ValueError("RUN_API_TOKEN is missing or shorter than 20 characters")
        return "set"

    checks = {"Database": database, "Google Sheet": sheet, "Run token": token}
    for model in settings.model_list:
        checks[f"Gemini {model}"] = lambda m=model: GeminiClient(
            settings.gemini_api_key, [m], attempts=1).generate(
                "You test a connection.", "Fill every field with a short placeholder.")[1] + " answered"
    failed = 0
    for name, check in checks.items():
        try:
            print(f"{name}: ok, {check()}", flush=True)
        except Exception as exc:
            failed += 1
            print(f"{name}: FAILED, {type(exc).__name__}: {str(exc)[:300]}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
