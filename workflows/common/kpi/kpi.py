#!/usr/bin/env python3
"""
GitHub Actions CI Duration & Inventory Reporter (Single Sheet, Multithreaded)
Fetches workflow run and multi-attempt job metrics across a list of org repositories
and exports a single consolidated Excel sheet.
"""

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


GITHUB_API = "https://api.github.com"

BRANCH_FILTER_HELP = (
    "Branch filter: 'all' for any branch, or comma-separated exact names / prefixes "
    "(e.g. 'main,develop,hotfix,bugfix,release' matches exact names or 'hotfix/*', 'bugfix/*', 'release/*')."
)


def parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def fmt_dt(dt: Optional[datetime]) -> str:
    if not dt:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def branch_matches(branch_name: str, branch_filter: str) -> bool:
    """
    Matches 'all' or comma-separated branch rules.
    Each rule matches either exact branch name (e.g. 'main', 'develop')
    or prefix with '/' (e.g. 'hotfix' matches 'hotfix' and 'hotfix/login-fix').
    """
    if not branch_filter or branch_filter.strip().lower() == "all":
        return True

    rules = [r.strip() for r in branch_filter.split(",") if r.strip()]
    for rule in rules:
        clean_rule = rule.rstrip("/*")
        if branch_name == clean_rule or branch_name.startswith(f"{clean_rule}/"):
            return True
    return False


class GitHubClient:
    def __init__(self, token: str, max_workers: int = 8, max_retries: int = 4):
        self.token = token
        self.max_retries = max_retries
        self.pool_size = max(max_workers * 2, 10)
        self._local = threading.local()
        self._rate_limit_lock = threading.Lock()
        self._pause_until = 0.0
        self._print_lock = threading.Lock()

    def log(self, msg: str):
        with self._print_lock:
            print(msg, file=sys.stderr, flush=True)

    def _get_session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=self.pool_size, pool_maxsize=self.pool_size)
            session.mount("https://", adapter)
            session.headers.update({
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            })
            self._local.session = session
        return session

    def _wait_if_paused(self):
        with self._rate_limit_lock:
            now = time.time()
            sleep_for = self._pause_until - now
        if sleep_for > 0:
            time.sleep(sleep_for)

    def _trigger_global_pause(self, wait_s: float, reason: str):
        with self._rate_limit_lock:
            target = time.time() + wait_s
            if target > self._pause_until:
                self._pause_until = target
                self.log(f"[rate-limit] Pausing all worker threads for {int(wait_s)}s ({reason})...")

    def request(self, method: str, url: str, params: Optional[Dict[str, Any]] = None) -> requests.Response:
        attempt = 0
        session = self._get_session()

        while True:
            self._wait_if_paused()
            attempt += 1
            try:
                resp = session.request(method, url, params=params, timeout=30)
            except requests.RequestException as exc:
                if attempt <= self.max_retries:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(f"Network error after retries: {exc}") from exc

            if resp.status_code in (403, 429):
                remaining = resp.headers.get("X-RateLimit-Remaining")
                retry_after = resp.headers.get("Retry-After")
                if remaining == "0" or retry_after or "rate limit" in resp.text.lower():
                    if retry_after:
                        wait_s = int(retry_after) + 2
                    else:
                        reset_ts = int(resp.headers.get("X-RateLimit-Reset", time.time() + 60))
                        wait_s = max(reset_ts - int(time.time()) + 2, 5)
                    self._trigger_global_pause(wait_s, url)
                    continue

            if resp.status_code >= 500 and attempt <= self.max_retries:
                wait_s = 2 ** attempt
                self.log(f"[server-error {resp.status_code}] Retrying in {wait_s}s ({url})...")
                time.sleep(wait_s)
                continue

            return resp

    def get_paginated(self, url: str, item_key: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        query = dict(params or {})
        query.setdefault("per_page", 100)
        next_url: Optional[str] = url

        while next_url:
            resp = self.request("GET", next_url, params=query if next_url == url else None)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code} on {next_url}: {resp.text[:200]}")
            payload = resp.json()
            results.extend(payload.get(item_key, []))
            next_url = self._parse_next_link(resp.headers.get("Link"))
        return results

    @staticmethod
    def _parse_next_link(link_header: Optional[str]) -> Optional[str]:
        if not link_header:
            return None
        for part in link_header.split(","):
            sections = [s.strip() for s in part.split(";")]
            if len(sections) == 2 and sections[1] == 'rel="next"':
                return sections[0].strip("<>")
        return None


def load_repo_list(json_path: str) -> List[str]:
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        raise ValueError(f"Expected a JSON array of repository name strings in {json_path}")
    seen = set()
    repos = []
    for r in data:
        name = r.strip()
        if name and name not in seen:
            seen.add(name)
            repos.append(name)
    return repos


def classify_rerun_types(attempt_types: List[str]) -> str:
    if not attempt_types:
        return "N/A (Single Attempt)"
    unique = set(attempt_types)
    if unique == {"full"}:
        return "full"
    if unique == {"partial"}:
        return "partial"
    return "mixed"


def _fetch_single_attempt(
    client: GitHubClient,
    org: str,
    repo: str,
    run: Dict[str, Any],
    attempt_num: int,
    total_attempts: int,
) -> Tuple[int, Optional[float], Optional[str], List[Dict[str, Any]]]:
    run_id = run["id"]
    if total_attempts == 1:
        attempt_meta = run
        jobs_url = f"{GITHUB_API}/repos/{org}/{repo}/actions/runs/{run_id}/jobs"
    else:
        attempt_url = f"{GITHUB_API}/repos/{org}/{repo}/actions/runs/{run_id}/attempts/{attempt_num}"
        att_resp = client.request("GET", attempt_url)
        if att_resp.status_code != 200:
            raise RuntimeError(f"Failed fetching attempt {attempt_num}: HTTP {att_resp.status_code}")
        attempt_meta = att_resp.json()
        jobs_url = f"{GITHUB_API}/repos/{org}/{repo}/actions/runs/{run_id}/attempts/{attempt_num}/jobs"

    attempt_start = parse_iso(attempt_meta.get("run_started_at") or attempt_meta.get("created_at"))
    raw_jobs = client.get_paginated(jobs_url, "jobs")

    counted_jobs: List[Dict[str, Any]] = []
    carried_over_count = 0

    for job in raw_jobs:
        conclusion = (job.get("conclusion") or "").lower()
        status = (job.get("status") or "").lower()
        started_at = parse_iso(job.get("started_at"))
        completed_at = parse_iso(job.get("completed_at"))
        created_at = parse_iso(job.get("created_at"))

        if attempt_num > 1 and attempt_start and started_at and started_at < attempt_start:
            carried_over_count += 1
            continue

        if conclusion == "skipped" or status == "skipped":
            continue

        if not started_at or not completed_at or completed_at < started_at:
            duration_sec = None
        else:
            duration_sec = round((completed_at - started_at).total_seconds(), 2)

        if created_at and started_at and started_at >= created_at:
            queue_sec = round((started_at - created_at).total_seconds(), 2)
        else:
            queue_sec = None

        counted_jobs.append({
            "attempt": attempt_num,
            "job_name": job.get("name") or "",
            "result": job.get("conclusion") or job.get("status") or "",
            "runner": job.get("runner_name") or "",
            "started_at": fmt_dt(started_at),
            "completed_at": fmt_dt(completed_at),
            "queue_time_sec": queue_sec,
            "duration_sec": duration_sec,
            "_completed_dt": completed_at,
        })

    rerun_label = None
    if attempt_num > 1:
        rerun_label = "partial" if carried_over_count > 0 else "full"

    valid_ends = [j["_completed_dt"] for j in counted_jobs if j["_completed_dt"] is not None]
    if attempt_start and valid_ends:
        att_dur = round(max((max(valid_ends) - attempt_start).total_seconds(), 0.0), 2)
    else:
        att_dur = None

    return attempt_num, att_dur, rerun_label, counted_jobs


def analyze_run_attempts(
    client: GitHubClient,
    org: str,
    repo: str,
    run: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    run_id = run["id"]
    run_attempt = int(run.get("run_attempt") or 1)

    attempt_results = []
    if run_attempt == 1:
        attempt_results.append(_fetch_single_attempt(client, org, repo, run, 1, 1))
    else:
        with ThreadPoolExecutor(max_workers=min(run_attempt, 4)) as att_pool:
            futures = [
                att_pool.submit(_fetch_single_attempt, client, org, repo, run, att_num, run_attempt)
                for att_num in range(1, run_attempt + 1)
            ]
            for fut in as_completed(futures):
                attempt_results.append(fut.result())

    attempt_results.sort(key=lambda x: x[0])

    job_rows: List[Dict[str, Any]] = []
    attempt_durations: List[float] = []
    attempt_rerun_labels: List[str] = []
    final_attempt_duration: Optional[float] = None

    for att_num, att_dur, rerun_label, counted_jobs in attempt_results:
        if rerun_label:
            attempt_rerun_labels.append(rerun_label)
        if att_dur is not None:
            attempt_durations.append(att_dur)
        if att_num == run_attempt:
            final_attempt_duration = att_dur
        job_rows.extend(counted_jobs)

    valid_job_durs = [j["duration_sec"] for j in job_rows if j["duration_sec"] is not None]
    total_job_time_sec = round(sum(valid_job_durs), 2) if valid_job_durs else None
    longest_job_name = ""
    if valid_job_durs:
        longest_job = max(
            (j for j in job_rows if j["duration_sec"] is not None),
            key=lambda x: x["duration_sec"],
        )
        longest_job_name = f"{longest_job['job_name']} ({longest_job['duration_sec']}s)"

    total_exec_time_sec = round(sum(attempt_durations), 2) if attempt_durations else None

    failed_jobs = [
        f"{j['job_name']} (att {j['attempt']}: {j['result']})"
        for j in job_rows
        if j["result"] not in ("success", "neutral")
    ]

    summary = {
        "run_id": run_id,
        "run_number": run.get("run_number"),
        "branch": run.get("head_branch") or "",
        "run_conclusion": run.get("conclusion") or run.get("status") or "",
        "run_started_at": fmt_dt(parse_iso(run.get("run_started_at") or run.get("created_at"))),
        "attempt_count": run_attempt,
        "is_rerun": "Yes" if run_attempt > 1 else "No",
        "rerun_type": classify_rerun_types(attempt_rerun_labels),
        "final_attempt_duration_sec": final_attempt_duration,
        "total_execution_time_sec": total_exec_time_sec,
        "counted_job_count": len(job_rows),
        "total_job_time_sec": total_job_time_sec,
        "longest_job": longest_job_name,
        "failed_jobs": ", ".join(failed_jobs) if failed_jobs else "",
        "html_url": run.get("html_url") or "",
    }
    return summary, job_rows


def find_matching_run(
    client: GitHubClient,
    org: str,
    repo: str,
    workflow_id: int,
    run_status: str,
    branch_filter: str,
) -> Optional[Dict[str, Any]]:
    """
    Finds the latest workflow run matching both run_status and branch_filter.
    - If run_status == 'all', fetches latest completed/any runs without status filter.
    - Pages through recent runs until a branch matching branch_filter is found.
    """
    runs_url = f"{GITHUB_API}/repos/{org}/{repo}/actions/workflows/{workflow_id}/runs"
    params: Dict[str, Any] = {"per_page": 100}
    if run_status and run_status.lower() != "all":
        params["status"] = run_status

    next_url: Optional[str] = runs_url
    pages_checked = 0
    max_pages = 5  # Inspect up to 500 recent runs per repo

    while next_url and pages_checked < max_pages:
        pages_checked += 1
        resp = client.request("GET", next_url, params=params if next_url == runs_url else None)
        if resp.status_code != 200:
            raise RuntimeError(f"Error fetching runs (HTTP {resp.status_code})")

        payload = resp.json()
        for run in payload.get("workflow_runs", []):
            head_branch = run.get("head_branch") or ""
            if branch_matches(head_branch, branch_filter):
                return run

        next_url = client._parse_next_link(resp.headers.get("Link"))

    return None


def _process_single_repo(
    client: GitHubClient,
    org: str,
    repo: str,
    idx: int,
    total: int,
    workflow_file: str,
    run_status: str,
    branch_filter: str,
) -> Tuple[int, List[Dict[str, Any]]]:
    client.log(f"[{idx}/{total}] Processing {org}/{repo}...")
    target_suffix = f"/{workflow_file.lstrip('/')}"

    base_row = {
        "repository": repo,
        "visibility": "",
        "default_branch": "",
        "language": "",
        "archived": "",
        "fork": "",
        "workflows": "",
        "last_push": "",
        "report_status": "",
        "workflow_file": workflow_file,
        "run_id": "",
        "run_number": "",
        "branch": "",
        "run_conclusion": "",
        "run_started_at": "",
        "attempts": "",
        "is_rerun": "",
        "rerun_type": "",
        "final_attempt_duration_sec": None,
        "total_execution_time_sec": None,
        "counted_jobs": "",
        "total_job_time_sec": None,
        "longest_job": "",
        "failed_jobs": "",
        "job_attempt": "",
        "job_name": "",
        "job_result": "",
        "runner": "",
        "job_started_at": "",
        "job_completed_at": "",
        "queue_time_sec": None,
        "job_duration_sec": None,
        "run_url": "",
    }

    try:
        repo_resp = client.request("GET", f"{GITHUB_API}/repos/{org}/{repo}")
        if repo_resp.status_code == 404:
            base_row["report_status"] = "Repository not found"
            return idx, [base_row]
        if repo_resp.status_code != 200:
            base_row["report_status"] = f"Error HTTP {repo_resp.status_code}"
            return idx, [base_row]

        repo_data = repo_resp.json()
        base_row["visibility"] = repo_data.get("visibility") or ("private" if repo_data.get("private") else "public")
        base_row["default_branch"] = repo_data.get("default_branch") or ""
        base_row["language"] = repo_data.get("language") or ""
        base_row["archived"] = "Yes" if repo_data.get("archived") else "No"
        base_row["fork"] = "Yes" if repo_data.get("fork") else "No"
        base_row["last_push"] = fmt_dt(parse_iso(repo_data.get("pushed_at")))

        workflows = client.get_paginated(f"{GITHUB_API}/repos/{org}/{repo}/actions/workflows", "workflows")
        if not workflows:
            base_row["workflows"] = "No workflows"
            base_row["report_status"] = "No workflows"
            return idx, [base_row]

        base_row["workflows"] = ", ".join(w.get("path", "") for w in workflows)

        matched_wf = next(
            (w for w in workflows if w.get("path", "").endswith(target_suffix)),
            None,
        )
        if not matched_wf:
            base_row["report_status"] = f"{workflow_file} not found"
            return idx, [base_row]

        latest_run = find_matching_run(
            client=client,
            org=org,
            repo=repo,
            workflow_id=matched_wf["id"],
            run_status=run_status,
            branch_filter=branch_filter,
        )
        if not latest_run:
            base_row["report_status"] = f"No {run_status} runs matching branch filter '{branch_filter}'"
            return idx, [base_row]

        wf_summary, job_rows = analyze_run_attempts(client, org, repo, latest_run)
        if not job_rows:
            base_row["report_status"] = f"Run #{latest_run.get('run_number')} had no countable jobs"
            base_row["run_id"] = latest_run["id"]
            base_row["run_number"] = latest_run.get("run_number")
            base_row["branch"] = latest_run.get("head_branch") or ""
            base_row["run_conclusion"] = latest_run.get("conclusion") or latest_run.get("status") or ""
            base_row["run_url"] = latest_run.get("html_url") or ""
            return idx, [base_row]

        rows_out: List[Dict[str, Any]] = []
        for j in job_rows:
            row = dict(base_row)
            row.update({
                "report_status": f"OK (Run #{wf_summary['run_number']}, Attempts: {wf_summary['attempt_count']})",
                "run_id": wf_summary["run_id"],
                "run_number": wf_summary["run_number"],
                "branch": wf_summary["branch"],
                "run_conclusion": wf_summary["run_conclusion"],
                "run_started_at": wf_summary["run_started_at"],
                "attempts": wf_summary["attempt_count"],
                "is_rerun": wf_summary["is_rerun"],
                "rerun_type": wf_summary["rerun_type"],
                "final_attempt_duration_sec": wf_summary["final_attempt_duration_sec"],
                "total_execution_time_sec": wf_summary["total_execution_time_sec"],
                "counted_jobs": wf_summary["counted_job_count"],
                "total_job_time_sec": wf_summary["total_job_time_sec"],
                "longest_job": wf_summary["longest_job"],
                "failed_jobs": wf_summary["failed_jobs"],
                "job_attempt": j["attempt"],
                "job_name": j["job_name"],
                "job_result": j["result"],
                "runner": j["runner"],
                "job_started_at": j["started_at"],
                "job_completed_at": j["completed_at"],
                "queue_time_sec": j["queue_time_sec"],
                "job_duration_sec": j["duration_sec"],
                "run_url": wf_summary["html_url"],
            })
            rows_out.append(row)

        return idx, rows_out

    except Exception as exc:
        base_row["report_status"] = f"Error: {exc}"
        return idx, [base_row]


def process_repositories(
    client: GitHubClient,
    org: str,
    repos: List[str],
    workflow_file: str = "ci.yml",
    run_status: str = "success",
    branch_filter: str = "all",
    max_workers: int = 8,
) -> List[Dict[str, Any]]:
    total = len(repos)
    ordered_results: List[Tuple[int, List[Dict[str, Any]]]] = []

    with ThreadPoolExecutor(max_workers=min(max_workers, max(total, 1))) as executor:
        futures = [
            executor.submit(
                _process_single_repo, client, org, repo, idx, total, workflow_file, run_status, branch_filter
            )
            for idx, repo in enumerate(repos, start=1)
        ]
        for fut in as_completed(futures):
            ordered_results.append(fut.result())

    ordered_results.sort(key=lambda item: item[0])

    all_rows: List[Dict[str, Any]] = []
    for _, repo_rows in ordered_results:
        all_rows.extend(repo_rows)
    return all_rows


def write_single_sheet_excel(output_path: str, rows: List[Dict[str, Any]]):
    wb = Workbook()
    ws = wb.active
    ws.title = "CI Report"

    headers = [
        "Repository", "Visibility", "Default Branch", "Language", "Archived", "Fork",
        "Workflows", "Last Push", "Report Status", "Workflow File", "Run ID",
        "Run Number", "Branch", "Run Conclusion", "Run Started (UTC)",
        "Attempts", "Re-run?", "Re-run Type", "Final Attempt Duration (s)",
        "Total Execution Time (s)", "Counted Jobs", "Total Job Time (s)",
        "Longest Job", "Failed Jobs", "Job Attempt", "Job Name", "Job Result",
        "Runner", "Job Started (UTC)", "Job Completed (UTC)",
        "Queue Time (s)", "Job Duration (s)", "Run URL"
    ]

    header_fill = PatternFill(start_color="1F3864", end_color="1F3864", fill_type="solid")
    zebra_fill = PatternFill(start_color="F4F7FA", end_color="F4F7FA", fill_type="solid")
    rerun_fill = PatternFill(start_color="FFF4E5", end_color="FFF4E5", fill_type="solid")
    fail_fill = PatternFill(start_color="FDECEA", end_color="FDECEA", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    body_font = Font(size=10)

    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 24

    numeric_cols = {19, 20, 22, 31, 32}

    for r_idx, r in enumerate(rows, start=2):
        row_vals = [
            r["repository"], r["visibility"], r["default_branch"], r["language"],
            r["archived"], r["fork"], r["workflows"], r["last_push"],
            r["report_status"], r["workflow_file"], r["run_id"], r["run_number"],
            r["branch"], r["run_conclusion"], r["run_started_at"], r["attempts"],
            r["is_rerun"], r["rerun_type"], r["final_attempt_duration_sec"],
            r["total_execution_time_sec"], r["counted_jobs"], r["total_job_time_sec"],
            r["longest_job"], r["failed_jobs"], r["job_attempt"], r["job_name"],
            r["job_result"], r["runner"], r["job_started_at"], r["job_completed_at"],
            r["queue_time_sec"], r["job_duration_sec"], r["run_url"]
        ]
        ws.append(row_vals)

        is_failed = r["run_conclusion"] in ("failure", "timed_out", "cancelled") or r["job_result"] in ("failure", "timed_out")
        is_rerun = r["is_rerun"] == "Yes"

        for c_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.font = body_font
            if is_failed:
                cell.fill = fail_fill
            elif is_rerun:
                cell.fill = rerun_fill
            elif r_idx % 2 == 0:
                cell.fill = zebra_fill

            if c_idx in numeric_cols and isinstance(cell.value, (int, float)):
                cell.number_format = "0.00"

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(len(rows) + 1, 1)}"

    for col_idx, header in enumerate(headers, start=1):
        max_len = len(str(header))
        for r_idx in range(2, len(rows) + 2):
            val = ws.cell(row=r_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, min(len(str(val)), 50))
        ws.column_dimensions[get_column_letter(col_idx)].width = max_len + 4

    wb.save(output_path)


def main():
    parser = argparse.ArgumentParser(description="Generate single-sheet GitHub Actions CI Duration Excel report.")
    parser.add_argument("--org", required=True, help="GitHub organization name")
    parser.add_argument("--repos-file", required=True, help="Path to JSON array of repository names")
    parser.add_argument("--workflow", default="ci.yml", help="Workflow file name (default: ci.yml)")
    parser.add_argument(
        "--status",
        default="success",
        help="Run status filter: success, failure, completed, or all (default: success)",
    )
    parser.add_argument("--branch-type", default="all", help=BRANCH_FILTER_HELP)
    parser.add_argument("--workers", type=int, default=8, help="Concurrent worker threads (default: 8)")
    parser.add_argument("--output", default="ci_duration_report.xlsx", help="Output Excel file path")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        print("Error: GITHUB_TOKEN (or GH_TOKEN) environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    repos = load_repo_list(args.repos_file)
    if not repos:
        print("Error: Repository list in JSON file is empty.", file=sys.stderr)
        sys.exit(1)

    client = GitHubClient(token=token, max_workers=args.workers)
    rows = process_repositories(
        client=client,
        org=args.org,
        repos=repos,
        workflow_file=args.workflow,
        run_status=args.status,
        branch_filter=args.branch_type,
        max_workers=args.workers,
    )
    write_single_sheet_excel(args.output, rows)
    print(f"Report written to {args.output} ({len(rows)} total rows across {len(repos)} repos).")


if __name__ == "__main__":
    main()