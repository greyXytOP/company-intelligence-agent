"""Research one company and print the evidence. Needs no credentials.

Usage: python -m scripts.research_once "Company Name" company.com
"""

import json
import sys

from app.config import get_settings
from app.pipeline.orchestrator import research_company
from app.utils.logger import configure_logging
from app.utils.urls import normalize_website


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    configure_logging("WARNING")
    result = research_company(sys.argv[1], normalize_website(sys.argv[2]), get_settings(),
                              lambda text: print(text, file=sys.stderr, flush=True))
    for signal in result.signals:
        print(json.dumps({"signal": signal.content, "source": signal.source_url,
                          "source_type": signal.source_type, "collected_via": signal.collected_via,
                          "collected_at": signal.collected_at.date().isoformat()}, ensure_ascii=False))
    for issue in result.issues:
        print(f"Issue: {issue.error_type} {issue.message} ({issue.context})", file=sys.stderr)
    return 0 if result.website_reached else 1


if __name__ == "__main__":
    sys.exit(main())
