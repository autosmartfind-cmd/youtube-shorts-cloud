"""Conservative repository Actions compute estimate; not account billing."""
import calendar
import json
import math
import os
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# Keep 400 of the 2,000 standard Linux-minute-equivalent Free allowance
# outside this repository's estimated budget. The account's billing hard
# stop is still required; other repositories/compute/storage are not visible.
REPO_MONTHLY_MINUTES = 1600
DAILY_CEILING = 45

def allowance(used, today):
    days = calendar.monthrange(today.year, today.month)[1] - today.day + 1
    return max(0, min(DAILY_CEILING, (REPO_MONTHLY_MINUTES - used) // days))

def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

def pages(path, key, params=None):
    params = dict(params or {})
    root = os.environ["GITHUB_API_URL"].rstrip("/")
    for page in range(1, 51):
        query = urlencode(dict(params, per_page=100, page=page))
        req = Request(root + path + "?" + query, headers={
            "Authorization": "Bearer " + os.environ["GH_TOKEN"],
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        with urlopen(req, timeout=15) as response:
            data = json.load(response)
        entries = data[key]
        yield from entries
        if len(entries) < 100:
            return
    raise RuntimeError("Cannot enumerate repository usage safely")

def multiplier(job):
    labels = set(job.get("labels") or [])
    # The known standard Ubuntu labels correspond to ordinary Linux runners.
    return 1 if labels & {"ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04"} and len(labels) == 1 else 10

def estimate(now):
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    root = "/repos/" + os.environ["GITHUB_REPOSITORY"] + "/actions/runs"
    current = int(os.environ["GITHUB_RUN_ID"])
    used = 0
    for run in pages(root, "workflow_runs", {"created": ">=" + start.date().isoformat()}):
        rid = run["id"]
        if rid == current:
            # Include any earlier attempt of this same run; current attempt
            # is bounded by the calling workflow.
            attempts = int(run["run_attempt"]) - 1
        else:
            if run["status"] != "completed":
                raise RuntimeError("Other repository workflow is active; postpone publishing")
            attempts = int(run["run_attempt"])
        for attempt in range(1, attempts + 1):
            for job in pages(f"{root}/{rid}/attempts/{attempt}/jobs", "jobs"):
                if job.get("conclusion") == "skipped":
                    continue
                if not job.get("started_at") or not job.get("completed_at"):
                    if job.get("conclusion") == "cancelled" and not job.get("started_at"):
                        continue
                    raise RuntimeError("Incomplete job timing; cannot estimate safely")
                seconds = (parse_time(job["completed_at"]) - max(start, parse_time(job["started_at"]))).total_seconds()
                used += max(0, math.ceil(seconds / 60)) * multiplier(job)
    return used

if __name__ == "__main__":
    import sys
    from datetime import date
    if "--self-test" in sys.argv:
        assert allowance(0, date(2026, 12, 1)) == 45
        assert allowance(1550, date(2026, 12, 20)) == 4
        assert allowance(1600, date(2026, 12, 31)) == 0
        assert allowance(0, date(2026, 12, 31)) == 45
        assert multiplier({"labels": ["ubuntu-24.04"]}) == 1
        assert multiplier({"labels": ["unknown"]}) == 10
        print("Budget self-test passed.")
    else:
        now = datetime.now(timezone.utc)
        used = estimate(now)
        minutes = allowance(used, now.date())
        print(f"Estimated repository compute: {used} Linux-minute equivalents this month.")
        print(f"Daily ceiling from estimate: {minutes} minutes. Actual account billing may differ.")
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"minutes={minutes}\n")
