"""Write deploy.env, ready to paste into the environment settings of a hosting provider.

The service account key file is embedded as base64, because a host has no access to local files.
deploy.env is ignored by Git. Delete it after use.

Usage: python -m scripts.export_env
"""

import base64
import json
import sys
from pathlib import Path

from app.config import get_settings
from app.integrations.google_sheets import parse_credentials


def main() -> int:
    settings = get_settings()
    key = json.dumps(parse_credentials(settings.google_service_account_json)).encode()
    values = {
        "DATABASE_URL": settings.database_url,
        "GOOGLE_SERVICE_ACCOUNT_JSON": base64.b64encode(key).decode(),
        "GOOGLE_SHEET_ID": settings.google_sheet_id,
        "GEMINI_API_KEY": settings.gemini_api_key,
        "RUN_API_TOKEN": settings.run_api_token,
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        print("Missing values: " + ", ".join(missing))
        return 1
    Path("deploy.env").write_text("".join(f"{k}={v}\n" for k, v in values.items()), "utf-8")
    print("Wrote deploy.env")
    return 0


if __name__ == "__main__":
    sys.exit(main())
