"""Trigger the deployed pipeline and wait for the run to finish. Used by the scheduler workflow.

Waiting matters on hosts that sleep without inbound traffic: the status requests keep the service
awake until the research is done. Only the standard library is used, so nothing has to be installed.

Environment: APP_URL and RUN_API_TOKEN.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

START_ATTEMPTS = 6
POLL_SECONDS = 20
MAX_WAIT_SECONDS = 40 * 60


def request(url: str, method: str = "GET", token: str = "") -> dict:
    if not url.startswith("https://") and not url.startswith("http://localhost"):
        raise ValueError("APP_URL must start with https://")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with urllib.request.urlopen(urllib.request.Request(url, method=method, headers=headers), timeout=120) as reply:  # noqa: S310
        return json.load(reply)


def start(base: str, token: str, sleep=time.sleep) -> dict:
    for attempt in range(1, START_ATTEMPTS + 1):
        try:
            return request(f"{base}/run?source=github", "POST", token)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 404, 422):
                raise SystemExit(f"The backend refused the request: HTTP {exc.code}") from exc
            reason = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            reason = str(exc)
        print(f"Attempt {attempt} of {START_ATTEMPTS} failed: {reason}", flush=True)
        if attempt < START_ATTEMPTS:
            sleep(15 * attempt)
    raise SystemExit("The backend could not be reached")


def wait(base: str, run_id: int, sleep=time.sleep) -> dict:
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    stage = ""
    while time.monotonic() < deadline:
        try:
            run = request(f"{base}/runs/{run_id}")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            print(f"Status check failed, trying again: {exc}", flush=True)
        else:
            if run["status"] != "Running":
                return run
            if run["stage"] != stage:
                stage = run["stage"]
                print(stage, flush=True)
        sleep(POLL_SECONDS)
    raise SystemExit(f"Run {run_id} did not finish in time")


def main() -> int:
    base, token = os.environ.get("APP_URL", "").rstrip("/"), os.environ.get("RUN_API_TOKEN", "")
    if not base or not token:
        raise SystemExit("APP_URL and RUN_API_TOKEN must be set as repository secrets")
    started = start(base, token)
    print(f"Run {started['run_id']}: {started['status']}", flush=True)
    run = wait(base, started["run_id"])
    print(f"{run['status']}: {run['succeeded']} succeeded, {run['reused']} reused, {run['failed']} failed")
    if run["status"] in ("Failed", "Interrupted"):
        print(run["error"])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
