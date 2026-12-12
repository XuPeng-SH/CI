"""Exclusive admission for one Coverage group. Only trusted selectors can dispatch workers."""
import hashlib
import io
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from . import coverage_cs_capacity as capacity
from .coverage_failure import status_details

REPO = "matrixorigin/matrixone"
API = "https://api.github.com/repos/" + REPO
WORKER = "coverage-standby-worker.yaml"
WORKER_REF = "main"
ENTRY = ".github/workflows/entrypoint.yaml"
# 4.2-dev must come from a fresh exact-base receipt from the opted-in caller.
# Schema 1 receipts still default to main and are not valid for 4.2-dev.
RECEIPT_BASE_REFS = frozenset({"main", "4.2-dev"})
POOLS = {"cs": capacity.LABEL, "idc": capacity.SHANGHAI}
CS_SITES = capacity.SITES
FIRST_CS_POOLS = capacity.POOLS
FIRST_POOL_MAX_AGE = 180
# Include cold runner provisioning. A protected-branch canary took 154 seconds.
POOL_WAIT_SECONDS = 180
CAPACITY_RECHECK_SECONDS = 5 * 60
MAX_RESERVATIONS = 4
# A replacement may take longer than one capacity check to start. Its
# unchanged ARC state must eventually yield to another verified cold offer.
LONG_QUEUE_SECONDS = 30 * 60
SELECTOR_RESERVATION_SECONDS = 84 * 60
SELECTOR_STARTUP_SECONDS = 4 * 60
HTTP_TIMEOUT_SECONDS = 30
WORKER_READ_RECOVERY_SECONDS = 90
# A running or completed worker can outlast one GitHub quota window.
RESULT_RATE_LIMIT_RECOVERY_SECONDS = 60 * 60
PROGRESS_INTERVAL = 300
FAILURE_DIAGNOSTIC_SECONDS = 10
FAILURE_PROBE_DENIED = 75
CANCEL_CONFIRM_SECONDS = 5 * 60
DISPATCH_METADATA_POLLS = 24
WORKER_METADATA_POLL_SECONDS = 5
DISPATCH_DISCOVERY_PAGE_SIZE = 100
# Never evict an unexpired server cooldown. Bound retained candidates by the
# number of entries in the normal, bounded discovery polls instead.
MAX_DISCOVERY_RECORDS = DISPATCH_METADATA_POLLS * DISPATCH_DISCOVERY_PAGE_SIZE
WORKER_JOBS_PER_PAGE = 100
# One deadline for both identity and grant, inside the workflow's 20-minute step.
WORKER_ADMISSION_SECONDS = 19 * 60
ADMISSION_ARTIFACT_POLLS = 4
ADMISSION_ARTIFACT_WINDOW_SECONDS = 30
GRANT_POLL_SECONDS = 10
GRANT_SELECTOR_POLL_SECONDS = 30
RATE_LIMIT_FALLBACK_SECONDS = 60
# Explicit server waits are a minimum, not the seed for an unbounded backoff.
RATE_LIMIT_INITIAL_BACKOFF_SECONDS = 30
# Bound our own backoff so admission can still observe recovery. A longer
# server-provided cooldown always takes precedence.
RATE_LIMIT_MAX_BACKOFF_SECONDS = 120
ADMISSION_WINDOW = ContextVar("coverage_worker_admission", default=None)


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


class AdmissionDeadlineExceeded(RuntimeError):
    pass


class AdmissionWindow:
    def __init__(self, deadline, ticket=None):
        self.deadline = deadline
        self.backoff = 0
        self.ticket = ticket
        self.next_liveness_check = 0
        self.probe_parent_first = False

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise AdmissionDeadlineExceeded("admission deadline exceeded; no PR code executed")
        return remaining

    def rate_backoff(self, hint):
        delay, self.backoff = rate_limit_pause(hint, self.backoff, remaining=self.remaining())
        return delay


@contextmanager
def admission_window(deadline=None, *, ticket=None):
    # Worker reads share one deadline through checkout authorization. The
    # selector supplies its own deadline for parent liveness checks.
    window = ADMISSION_WINDOW.get()
    if window is not None:
        check(ticket is None or ticket == window.ticket, "admission ticket changed")
        previous_deadline = window.deadline
        if deadline is not None:
            window.deadline = min(previous_deadline, deadline)
        try:
            yield window
        finally:
            window.deadline = previous_deadline
        return
    if deadline is None:
        deadline = time.monotonic() + WORKER_ADMISSION_SECONDS
    window = AdmissionWindow(deadline, ticket)
    token = ADMISSION_WINDOW.set(window)
    try:
        yield window
    finally:
        ADMISSION_WINDOW.reset(token)


def admission_remaining():
    window = ADMISSION_WINDOW.get()
    return window.remaining() if window is not None else float("inf")


@contextmanager
def http_deadline():
    """Bound the whole synchronous HTTP operation, including a streaming body."""
    remaining = admission_remaining()
    timeout = min(HTTP_TIMEOUT_SECONDS, remaining)
    # These helpers run in single-threaded Linux CLI steps. A socket timeout
    # only bounds idle reads, so use one scoped process timer for the full I/O.
    if any(signal.getitimer(signal.ITIMER_REAL)):
        raise RuntimeError("cannot use the HTTP deadline while another SIGALRM timer is active")

    def expired(_signum, _frame):
        if remaining <= HTTP_TIMEOUT_SECONDS:
            raise AdmissionDeadlineExceeded("admission deadline exceeded; no PR code executed")
        raise TimeoutError("GitHub HTTP request timed out")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, timeout)
        yield timeout
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(path, data=None, *, cache=None):
    check(path.startswith("/") and ".." not in path, "invalid API path")
    check(cache is None or data is None, "conditional requests are read-only")
    headers = {
        "Authorization": "Bearer " + os.environ["ACTIONS_TOKEN"],
        "Accept": "application/vnd.github+json", "Content-Type": "application/json"}
    cached = cache.get(path) if cache is not None else None
    if cached is not None:
        headers["If-None-Match"] = cached[0]
    req = urllib.request.Request(API + path, headers=headers,
        data=None if data is None else json.dumps(data).encode())
    with http_deadline() as timeout:
        try:
            response = urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout)
        except urllib.error.HTTPError as error:
            if error.code != 304 or cached is None:
                raise
            with error:
                admission_remaining()
                return cached[1], parsedate_to_datetime(error.headers["Date"]).timestamp()
        with response as res:
            admission_remaining()
            raw = res.read()
            admission_remaining()
            payload = json.loads(raw) if raw else {}
            if cache is not None:
                etag = res.headers.get("ETag")
                if etag:
                    cache[path] = (etag, payload)
                else:
                    cache.pop(path, None)
            return payload, parsedate_to_datetime(res.headers["Date"]).timestamp()


def one(path):
    return api(path)[0]


def run(r):
    return one(f"/actions/runs/{int(r)}")


def digest(nonce):
    return hashlib.sha256(nonce.encode("ascii")).hexdigest()


def title(t, pool):
    return "Coverage standby / {parent}/{attempt}/{group}/{head}/".format(**t) + pool + "/" + t["key"]


def short_title(t):
    return f"GROUP{t['group']}"


IDENTITY_SUFFIX = " / Run identity"


class WorkerIdentityPending(ValueError):
    pass


class WorkerReadThrottled(TimeoutError):
    pass


def worker_jobs(data):
    """Require one complete page before using any worker job as evidence."""
    jobs, count = data["jobs"], data["total_count"]
    check(isinstance(jobs, list) and type(count) is int and 0 <= count <= WORKER_JOBS_PER_PAGE
          and len(jobs) <= WORKER_JOBS_PER_PAGE, "invalid or oversized worker jobs response")
    if len(jobs) != count:
        raise WorkerIdentityPending(f"incomplete worker jobs response ({len(jobs)}/{count})")
    return jobs


def metadata_poll_delay(minimum, attempts, remaining, *, fast_polls=3):
    """Poll briefly at first, then spread persistent metadata retries across time."""
    if attempts <= fast_polls:
        return minimum
    backoff = min(30, WORKER_METADATA_POLL_SECONDS * 2 ** min(attempts - fast_polls, 3))
    delay = max(minimum, backoff + secrets.randbelow(3))
    # Preserve time for a final read without shortening a server-provided delay.
    return max(minimum, min(delay, remaining - WORKER_METADATA_POLL_SECONDS))


def identity_title(r, m, *, jobs=None):
    display = m["display_title"]
    if not re.fullmatch(r"GROUP[01]", display):
        return display
    data = (one(f"/actions/runs/{r}/attempts/1/jobs?per_page={WORKER_JOBS_PER_PAGE}")
            if jobs is None else jobs())
    marked = [j for j in worker_jobs(data) if j["name"].endswith(IDENTITY_SUFFIX)]
    if not marked:
        raise WorkerIdentityPending("worker identity is not indexed")
    check(len(marked) == 1, "ambiguous worker identity")
    marker = marked[0]
    check(marker["run_id"] == r and marker["run_attempt"] == 1, "invalid worker identity marker")
    canonical = marker["name"][:-len(IDENTITY_SUFFIX)]
    check(canonical.split("/")[3:4] == [display[-1]], "worker identity group differs from title")
    if marker["status"] in ("queued", "requested", "pending", "waiting", "in_progress") and marker["conclusion"] is None:
        raise WorkerIdentityPending("worker identity marker has not completed")
    check(marker["status"] == "completed" and marker["conclusion"] == "skipped",
          "invalid worker identity marker")
    return canonical


PARENT_POLLS = 13
PARENT_POLL_SECONDS = 5
# Job step names are part of the GitHub API's selector metadata.
RESERVE_STEP = "Reserve a runner with bounded reassignment"
GRANT_STEP = "Release exactly one worker"
WAIT_STEP = "Wait for selected group, including its UT result"
REVOKE_STEP = "Cancel the selected worker if the selector stops"


def parent_identity(t, p):
    expected = {
        "id": t["parent"], "run_attempt": t["attempt"], "repository.full_name": REPO,
        "path": ENTRY, "event": "pull_request_target",
        "head_repository.full_name": t["source"], "head_sha": t["head"],
    }
    for field, value in expected.items():
        actual = p
        for key in field.split("."):
            actual = actual.get(key) if isinstance(actual, dict) else None
        # Do not dump the API response, credentials, or the admission ticket.
        check(actual == value, f"parent {t['parent']} identity mismatch: {field}")


def selector_job(t, *, include_unstarted=False):
    """Only the startup check can use a job before its control steps are indexed."""
    page = 1
    matches = []
    route = [f"Route Coverage group {t['group']}", short_title(t)]
    while True:
        admission_remaining()
        data = one(f"/actions/runs/{t['parent']}/attempts/{t['attempt']}/jobs?"
                   + urlencode(dict(per_page=100, page=page)))
        admission_remaining()
        jobs = data["jobs"]
        for job in jobs:
            # Both matrix roles may list the same steps, including skipped ones.
            if job["name"].split(" / ")[-2:] != route:
                continue
            if include_unstarted or any(step["name"] in (RESERVE_STEP, GRANT_STEP, WAIT_STEP, REVOKE_STEP)
                                        for step in (job.get("steps") or [])):
                check(job["run_id"] == t["parent"] and job["run_attempt"] == t["attempt"],
                      "selector identity mismatch")
                matches.append(job)
        if len(jobs) < 100:
            break
        page += 1
    check(len(matches) <= 1, "ambiguous parent selector")
    return matches[0] if matches else None


def startup():
    """Only positive queue evidence at the deadline can stop the selector."""
    t = dict(parent=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
             group=int(os.environ["GROUP"]))
    deadline = time.monotonic() + SELECTOR_STARTUP_SECONDS
    polls = 0
    # Allow one extra HTTP budget for a fresh read at the deadline. A stale
    # list, a missing job or a failed read must never revoke a running worker.
    with admission_window(deadline + HTTP_TIMEOUT_SECONDS):
        while True:
            final = time.monotonic() >= deadline
            try:
                job = selector_job(t, include_unstarted=True)
            except OSError as error:
                delay, _ = metadata_read_retry(error)
                delay = delay or RATE_LIMIT_FALLBACK_SECONDS
                if final or delay > deadline - time.monotonic():
                    print("::warning::Selector status unavailable. Skipping startup check.")
                    return
            else:
                if job and job["status"] in ("in_progress", "completed"):
                    return
                if final:
                    break
                delay = PARENT_POLL_SECONDS
            polls += 1
            remaining = max(0, deadline - time.monotonic())
            time.sleep(min(remaining, metadata_poll_delay(delay, polls, remaining, fast_polls=1)))

        if not unassigned(job) or job.get("steps"):
            print("::warning::Could not confirm the selector is queued. Skipping cancellation.")
            return
        current = one(f"/actions/jobs/{int(job['id'])}")
        if (current["id"] == job["id"] and current["run_id"] == t["parent"]
                and current["run_attempt"] == t["attempt"] and unassigned(current) and not current.get("steps")):
            output(queued="true")


def selector_stop_reason(selector):
    """Return only definite termination evidence from the selector."""
    if not selector:
        return
    if selector.get("status") == "completed":
        conclusion = selector.get("conclusion")
        if conclusion in ("success", "failure", "neutral", "cancelled", "timed_out", "skipped",
                          "action_required", "startup_failure", "stale"):
            return f"completed ({conclusion})"
    for step in selector.get("steps") or []:
        if not isinstance(step, dict):
            continue
        if ((step.get("name") == REVOKE_STEP and
             (step.get("status") == "in_progress" or (step.get("status") == "completed"
              and step.get("conclusion") not in (None, "skipped"))))
                or (step.get("status") == "completed" and step.get("conclusion") in
                    ("failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"))
                or (step.get("name") in (GRANT_STEP, WAIT_STEP) and step.get("status") == "completed"
                    and step.get("conclusion") == "skipped")):
            return "is stopping"


def reject_stopped_selector(t, selector):
    """Reject only definite termination of this exact group's selector."""
    if reason := selector_stop_reason(selector):
        raise ValueError(f"parent {t['parent']} attempt {t['attempt']} group {t['group']} "
                         f"selector {reason} before worker admission; no PR code executed")


def selector_active(t, *, reject_stopped=False):
    """Confirm this group's selector is still running in the parent attempt."""
    selector = selector_job(t)
    if reject_stopped:
        reject_stopped_selector(t, selector)
    if selector is None:
        return False
    steps = selector["steps"]
    grants = [step for step in steps if step["name"] == GRANT_STEP]
    waits = [step for step in steps if step["name"] == WAIT_STEP]
    return (selector["status"] == "in_progress"
            and selector["conclusion"] is None
            and len(waits) == len(grants) == 1
            and waits[0].get("conclusion") != "skipped"
            and grants[0].get("conclusion") in (None, "success")
            and all("conclusion" in step
                    and step["conclusion"] in (None, "success", "skipped", "neutral")
                    for step in steps)
            and not any(
                step["name"] == REVOKE_STEP
                and step.get("status") in ("in_progress", "completed")
                and step["conclusion"] != "skipped"
                for step in steps))


def sibling_needs_runner(t, deadline):
    """Once the sibling starts uploading its grant it cannot reserve another worker in this attempt."""
    try:
        peer = dict(t, group=1 - t["group"])
        with admission_window(deadline):
            job = required_admission_read(selector_job, peer)
        if job:
            if selector_stop_reason(job):
                return False
            grants = [step for step in job["steps"] if step["name"] == GRANT_STEP]
            reserves = [step for step in job["steps"] if step["name"] == RESERVE_STEP]
            waits = [step for step in job["steps"] if step["name"] == WAIT_STEP]
            if len(grants) > 1 or len(reserves) > 1 or len(waits) > 1:
                return None
            if (job["status"] == "completed" or (waits and waits[0].get("status") in ("in_progress", "completed"))
                    or (grants and
                    (grants[0].get("status") in ("in_progress", "completed")
                     or grants[0].get("conclusion") == "success"))):
                return False
            if reserves:
                reserve = reserves[0]
                if reserve.get("status") == "completed":
                    return False if reserve.get("conclusion") is not None else None
                if not grants and (reserve.get("status"), reserve.get("conclusion")) != ("in_progress", None):
                    return None
            if not grants and not reserves:
                return None
            if job["status"] in ("queued", "in_progress") and job.get("conclusion") is None:
                return True
    except urllib.error.HTTPError as error:
        error.close()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def retry_hint(error, headers, *, rate_limited):
    retry_after = headers.get("Retry-After")
    primary_exhausted = rate_limited and headers.get("X-RateLimit-Remaining") == "0"
    reset = headers.get("X-RateLimit-Reset") if primary_exhausted else None
    delays = []
    invalid = False
    if retry_after is not None:
        try:
            delays.append(int(retry_after))
        except (TypeError, ValueError):
            try:
                delays.append(parsedate_to_datetime(retry_after).timestamp() - time.time())
            except (AttributeError, OSError, TypeError, ValueError, OverflowError):
                invalid = True
    if reset is not None:
        try:
            delays.append(int(reset) - time.time())
        except (TypeError, ValueError, OverflowError):
            invalid = True
    if not delays:
        if invalid or primary_exhausted:
            raise error
        return None
    if invalid:
        delays.append(RATE_LIMIT_FALLBACK_SECONDS)
    return max(PARENT_POLL_SECONDS, *delays)


def throttle_headers(error, headers):
    retryable = error.code in (403, 404, 408) or 500 <= error.code <= 599
    return (error.code == 429 or (retryable and headers.get("X-RateLimit-Remaining") == "0")
            or (error.code == 403 and headers.get("Retry-After") is not None))


def parent_retry_delay(error):
    """Return a safe delay for a transient parent metadata read."""
    if not isinstance(error, urllib.error.HTTPError):
        return PARENT_POLL_SECONDS
    headers = error.headers or {}
    rate_limited = throttle_headers(error, headers)
    if not rate_limited and error.code != 408 and not 500 <= error.code <= 599:
        raise error
    hint = retry_hint(error, headers, rate_limited=rate_limited)
    return hint or (RATE_LIMIT_FALLBACK_SECONDS if rate_limited else PARENT_POLL_SECONDS)


def confirmed_rate_limit_hint(error):
    """Return seconds from GitHub, zero for a throttle without a hint, or None."""
    headers = error.headers or {}
    if throttle_headers(error, headers):
        try:
            return retry_hint(error, headers, rate_limited=True) or 0
        except urllib.error.HTTPError:
            return 0
    if error.code == 403 and error.fp is not None:
        # The primary quota may still be positive during a secondary limit.
        # Only use the documented error message, never log the response body.
        admission_remaining()
        try:
            with http_deadline():
                raw = error.read(4097)
            payload = json.loads(raw) if len(raw) <= 4096 else None
        except TimeoutError:
            raise
        except (OSError, ValueError):
            return None
        admission_remaining()
        message = payload.get("message") if isinstance(payload, dict) else None
        if isinstance(message, str):
            reason = message.casefold()
            if reason.startswith("api rate limit exceeded") or "secondary rate limit" in reason:
                return 0
    return None


def preserve_api_cooldown(minimum):
    # Cleanup runs in another Actions step on this same worker reservation.
    if env := os.environ.get("GITHUB_ENV"):
        retry_at = max(time.time() + minimum, float(os.environ.get("COVERAGE_API_RETRY_AT", 0)))
        with open(env, "a") as output:
            print(f"COVERAGE_API_RETRY_AT={retry_at}", file=output)
        # Later reads in this step must not shorten an earlier server deadline.
        os.environ["COVERAGE_API_RETRY_AT"] = str(retry_at)


def rate_limit_pause(hint, previous, *, remaining):
    initial = min(hint, RATE_LIMIT_INITIAL_BACKOFF_SECONDS) if hint else RATE_LIMIT_FALLBACK_SECONDS
    backoff = min(RATE_LIMIT_MAX_BACKOFF_SECONDS, max(initial, previous * 2))
    minimum = hint or RATE_LIMIT_FALLBACK_SECONDS
    delay = max(minimum, backoff)
    # Preserve a bounded recovery opportunity near the deadline, without
    # shortening GitHub's cooldown (or the no-hint fallback).
    if minimum < remaining <= delay:
        delay = max(minimum, remaining / 2)
    # Preserve the server's minimum cooldown, not this reader's longer backoff.
    preserve_api_cooldown(minimum)
    # A server-directed wait longer than our cap already spans a full cooldown.
    return delay, 0 if hint and hint > RATE_LIMIT_MAX_BACKOFF_SECONDS else backoff


def admission_cooldown(window, hint):
    delay = window.rate_backoff(hint)
    if delay >= window.remaining():
        raise AdmissionDeadlineExceeded(
            "GitHub cooldown exceeds the remaining admission budget; no PR code executed")
    print(f"GitHub admission metadata is cooling down for {delay:.0f}s", flush=True)
    time.sleep(delay)


def wait_for_worker_cooldown(t, delay, deadline):
    """Honor this worker's cooldown while checking the independent parent."""
    ready_at = time.monotonic() + delay
    while True:
        remaining = ready_at - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, GRANT_SELECTOR_POLL_SECONDS))
        if time.monotonic() < ready_at:
            parent_meta(t, deadline=deadline)


def required_admission_read(read, *args, **kwargs):
    """Retry a confirmed throttle on a required read, never a permission error."""
    window = ADMISSION_WINDOW.get()
    if window is None:
        return read(*args, **kwargs)
    probe_allowed = True
    while True:
        window.remaining()
        try:
            result = read(*args, **kwargs)
        except urllib.error.HTTPError as error:
            try:
                hint = confirmed_rate_limit_hint(error)
            except BaseException:
                error.close()
                raise
            if hint is None:
                raise
            error.close()
            try:
                admission_cooldown(window, hint)
                # Rotate the first probe so both can use a narrow quota.
                if (window.ticket is not None and probe_allowed
                        and time.monotonic() >= window.next_liveness_check):
                    probes = ((check_parent_stopped, check_grant_selector) if window.probe_parent_first
                              else (check_grant_selector, check_parent_stopped))
                    for probe in probes:
                        delay, throttled = probe(window.ticket)
                        if throttled:
                            window.probe_parent_first = not window.probe_parent_first
                            admission_cooldown(window, delay)
                            break
                    window.next_liveness_check = time.monotonic() + GRANT_SELECTOR_POLL_SECONDS
                    # A throttled probe already gave the required read a fresh
                    # window. Otherwise reserve its next window if it fails.
                    probe_allowed = throttled
                elif not probe_allowed:
                    probe_allowed = True
            except AdmissionDeadlineExceeded as deadline:
                raise deadline from error
        else:
            window.remaining()
            # A successful read ends the throttle streak across admission calls.
            window.backoff = 0
            return result


def parent_meta(t, require_selector=False, *, deadline=None, verify_pr=None):
    """Validate the identity and liveness of the parent attempt."""
    check(verify_pr is None or require_selector, "PR verification requires a selector check")
    if deadline is None:
        return _parent_meta(t, require_selector, verify_pr)
    with admission_window(deadline):
        return _parent_meta(t, require_selector, verify_pr)


def active_selector_parent(t, *, verify_pr=None):
    """Recheck the selector, optional PR authorization, and parent together."""
    window = ADMISSION_WINDOW.get()
    active = selector_active(t, reject_stopped=window is not None and window.ticket == t)
    if verify_pr is not None:
        verify_pr()
    if not active:
        return None
    p = run(t["parent"])
    parent_identity(t, p)
    check("conclusion" in p and p["conclusion"] is None
          and p.get("status") in ("in_progress", "queued", "pending", "requested", "waiting"),
          f"parent {t['parent']} not active after selector check")
    return p


def _parent_meta(t, require_selector, verify_pr):
    window = ADMISSION_WINDOW.get()
    worker = window is not None and window.ticket == t
    final_admission = worker and require_selector
    # Missing selector evidence can lag the grant, so final admission uses
    # its existing deadline. Ordinary read failures still have a shorter bound.
    deadline = (window.deadline if final_admission else
                time.monotonic() + min(PARENT_POLLS * PARENT_POLL_SECONDS, admission_remaining()))
    status = recovery_deadline = None
    poll = 0
    while True:
        error = None
        delay = PARENT_POLL_SECONDS
        try:
            p = required_admission_read(run, t["parent"])
            parent_identity(t, p)
            status, conclusion = p.get("status"), p.get("conclusion")
            check("conclusion" in p and conclusion is None,
                  f"parent {t['parent']} not active: conclusion={conclusion!r}")
            check(status in ("in_progress", "queued", "pending", "requested", "waiting"),
                  f"parent {t['parent']} not active: status={status!r}")
            # The running selector proves its own liveness without depending on
            # GitHub indexing this step. A worker must still verify the selector.
            own_selector = (os.environ.get("GITHUB_RUN_ID") == str(t["parent"])
                            and os.environ.get("GITHUB_RUN_ATTEMPT") == str(t["attempt"])
                            and os.environ.get("GROUP") == str(t["group"]))
            if not require_selector and (status == "in_progress" or own_selector):
                return p
            # GitHub can report a queued run while one of its jobs is executing.
            # The selector stays active until its worker finishes, so it proves
            # that this group is still live without trusting another group's job.
            active = required_admission_read(active_selector_parent, t, verify_pr=verify_pr)
            if active is not None:
                return active
            if worker and not require_selector:
                # Waiting for a grant is safe with an identity-checked parent;
                # checkout still requires positive selector evidence below.
                return p
        except OSError as exc:
            if (ADMISSION_WINDOW.get() is not None and isinstance(exc, urllib.error.HTTPError)
                    and (exc.code == 403 or throttle_headers(exc, exc.headers or {}))):
                raise  # The admission window owns throttle recovery.
            error = exc
            delay = parent_retry_delay(exc)
        if poll == 0:
            reason = "metadata temporarily unavailable" if error is not None else f"status={status}"
            print(f"parent {t['parent']} {reason}; waiting for its selector", flush=True)
        poll += 1
        if not final_admission and poll == PARENT_POLLS:
            break
        now = time.monotonic()
        if final_admission:
            if error is not None and recovery_deadline is None:
                recovery_deadline = now + WORKER_READ_RECOVERY_SECONDS
            if error is None:
                recovery_deadline = None
            retry_until = min(deadline, recovery_deadline or deadline)
            delay = metadata_poll_delay(delay, poll, retry_until - now)
        else:
            retry_until = deadline
        if now + delay > retry_until or (final_admission and now + delay == retry_until):
            break
        if isinstance(error, urllib.error.HTTPError):
            error.close()
        time.sleep(delay)
    if error is not None:
        raise error
    raise ValueError(f"parent {t['parent']} still not active after {poll} reads: status={status}")


class DispatchRevisionChanged(ValueError):
    def __init__(self, child, actual, pool):
        super().__init__("dispatch resolved a different workflow revision")
        self.child, self.actual, self.pool = child, actual, pool


class WorkerDisplayTitleMismatch(ValueError):
    pass


def is_worker_run(r, m):
    return (m["id"] == r and m["repository"]["full_name"] == REPO and m["run_attempt"] == 1
            and m["path"] == ".github/workflows/" + WORKER and m["event"] == "workflow_dispatch"
            and m["head_branch"] == WORKER_REF)


def child_meta(r, t, pool, revision, *, jobs=None):
    """Read the exact worker and require its workflow revision when supplied."""
    m = run(r)
    check(is_worker_run(r, m), "dedicated worker identity mismatch")
    display = m.get("display_title")
    if display is None:
        raise WorkerDisplayTitleMismatch("dedicated worker identity mismatch: display title is missing")
    check(isinstance(display, str), "invalid worker display title")
    canonical = identity_title(r, m, jobs=jobs)
    expected = title(t, pool)
    if canonical == display and canonical != expected:
        raise WorkerDisplayTitleMismatch("dedicated worker identity mismatch: display title differs from ticket")
    check(canonical == expected and (display == canonical
          or (t.get("title_version") == 2 and display == short_title(t))),
          "dedicated worker identity mismatch")
    actual = m["head_sha"]
    check(re.fullmatch("[a-f0-9]{40}", actual), "invalid worker revision")
    if revision is not None and actual != revision:
        raise DispatchRevisionChanged(r, actual, pool)
    return m


def reconcile_child_meta(r, t, pool, revision, *, wait_for_display_title, jobs=None):
    """Classify only retryable read failures, without accepting partial identity."""
    try:
        return child_meta(r, t, pool, revision, jobs=jobs)
    except urllib.error.HTTPError as error:
        headers = error.headers or {}
        if error.code != 404 or headers.get("Retry-After") is not None or throttle_headers(error, headers):
            raise
        # Either the run record or its attempt-jobs metadata can index late.
        resource = ("attempt jobs" if urlsplit(error.geturl() or "").path.endswith("/attempts/1/jobs")
                    else "run record")
        error.close()
        raise WorkerIdentityPending(f"worker {resource} lookup returned HTTP 404") from error
    except WorkerDisplayTitleMismatch as error:
        if not wait_for_display_title:
            raise
        raise WorkerIdentityPending(str(error)) from error


def runner_matches_pool(name, pool):
    regex = (r"cs-(?:mty|mnl2|jed|ruh)-nc-n[012]-pr-v1-[a-z0-9]+-runner-[a-z0-9]+"
             if pool == "cs" else r"amd64-mo-shanghai-ut-safe-[a-z0-9]+-runner-[a-z0-9]+")
    return bool(re.fullmatch(regex, name) and not name.startswith("cs-mty-nc-n2-"))


def assigned(job, pool):
    runner_id = job.get("runner_id")
    return (type(runner_id) is int and runner_id > 0
            and runner_matches_pool(job.get("runner_name") or "", pool))


def ready_to_grant(job, pool):
    return job is not None and job["status"] == "in_progress" and assigned(job, pool)


def worker_labels(pool, site=None, scale_set=None):
    if scale_set is not None:
        check(pool == "cs" and site is None and isinstance(scale_set, str)
              and scale_set in FIRST_CS_POOLS, "invalid exact CS pool")
        return [scale_set]
    labels = [POOLS[pool]]
    if site is not None:
        check(pool == "cs" and site in CS_SITES, "invalid CS site")
        labels.append(f"cs-{site}-node-cache-all")
    return labels


def unassigned(job):
    return (job is not None and job["status"] == "queued"
            and "runner_id" in job and job["runner_id"] in (None, 0)
            and "runner_name" in job and job["runner_name"] in (None, ""))


def observe(r, t, pool, *, cache=None, jobs=None):
    site, scale_set = t.get("site"), t.get("scale_set")
    get = api if cache is None else partial(api, cache=cache)
    try:
        if jobs is None:
            data, _ = get(f"/actions/runs/{r}/attempts/1/jobs?per_page={WORKER_JOBS_PER_PAGE}")
        else:
            data = jobs()
    except urllib.error.HTTPError as error:
        if throttle_headers(error, error.headers or {}):
            raise
        # A missing observation cannot establish that the runner is unassigned.
        if (scale_set is not None and (error.code in (404, 408) or 500 <= error.code <= 599)
                and not (error.headers or {}).get("Retry-After")):
            error.close()
            return None
        if error.code != 404 or (error.headers or {}).get("Retry-After") is not None:
            raise
        error.close()
        raise WorkerIdentityPending("worker attempt jobs lookup returned HTTP 404") from error
    except OSError:
        if scale_set is not None:
            return None
        raise
    target = []
    for j in worker_jobs(data):
        check(j["run_id"] == r and j["run_attempt"] == 1, "wrong job identity")
        if j["name"].split(" / ")[-1] == f"Coverage reservation {pool.upper()} group {t['group']}":
            if not j.get("labels"):
                target.append(None)  # Job labels are not indexed yet.
            else:
                check(sorted(j["labels"]) == sorted(worker_labels(pool, site, scale_set)), "wrong worker label")
                target.append(j)
        else:
            # The dispatcher has two mutually exclusive reusable calls. GitHub can
            # surface the non-selected call as a skipped placeholder.
            check(j["conclusion"] == "skipped", "not an exclusive single-group run")
    check(len(target) <= 1, "ambiguous reservation")
    job = target[0] if target else None
    if job is not None and (job["status"] == "in_progress" or scale_set is not None):
        name = job.get("runner_name")
        if name and site is not None:
            check(name.startswith(f"cs-{site}-"), "runner is outside requested CS site")
        if scale_set is not None:
            check(not name or (name.startswith(f"{scale_set}-") and runner_matches_pool(name, pool)),
                  "runner is outside requested CS pool")
            runner_id = job.get("runner_id")
            check(runner_id is None or (type(runner_id) is int and runner_id >= 0), "invalid CS runner ID")
        elif name:
            check(runner_matches_pool(name, pool), "unverified runner assignment")
    return job


def find_dispatched_worker(t, pool, recent, scan):
    """Return the worker, earliest candidate retry, and probe-pacing delay."""
    # Only a full ticket identifies a run when GitHub returns 204.
    if scan["candidates"] is None:
        page = one(f"/actions/workflows/{WORKER}/runs?" + urlencode(
            dict(event="workflow_dispatch", branch=WORKER_REF, created=f">={recent}",
                 per_page=DISPATCH_DISCOVERY_PAGE_SIZE)))
        candidates = page["workflow_runs"]
        check(isinstance(candidates, list) and len(candidates) <= DISPATCH_DISCOVERY_PAGE_SIZE,
              "invalid dispatch discovery page")
        scan["candidates"] = candidates
    admission_remaining()
    ids = []
    now = time.monotonic()
    candidates = scan["candidates"]
    candidate_retry_until, identities = scan["retry_until"], scan["identities"]
    deferred = scan["deferred"]
    for candidate_id, retry_at in tuple(candidate_retry_until.items()):
        if retry_at <= now:
            del candidate_retry_until[candidate_id]
    # A temporarily absent run may reappear before its cooldown expires.
    next_candidate = min(candidate_retry_until.values(), default=None)
    for candidate in candidates:
        admission_remaining()
        display = candidate.get("display_title")
        if display == title(t, pool):
            ids.append(candidate["id"])
        elif t.get("title_version") == 2 and display == short_title(t):
            candidate_id = candidate["id"]
            retry_at = candidate_retry_until.get(candidate_id, 0)
            if time.monotonic() < retry_at:
                next_candidate = retry_at if next_candidate is None else min(next_candidate, retry_at)
                continue
            if candidate_id in deferred:
                continue
            candidate_retry_until.pop(candidate_id, None)
            try:
                canonical = identities.get(candidate_id)
                if canonical is None:
                    canonical = identity_title(candidate_id, candidate)
                    # A completed skipped identity marker is immutable for
                    # this attempt, even if the run disappears from a page.
                    check(len(identities) < MAX_DISCOVERY_RECORDS,
                          "too many verified candidate identities; no worker granted")
                    identities[candidate_id] = canonical
                    scan["consecutive_5xx"] = 0
                if canonical == title(t, pool):
                    ids.append(candidate_id)
            except urllib.error.HTTPError as error:
                if throttle_headers(error, error.headers or {}):
                    raise
                if error.code not in (404, 408) and not 500 <= error.code <= 599:
                    raise
                # This candidate may be another parent's worker. Only
                # an exact ticket match can move discovery forward. Honor an
                # endpoint cooldown without blocking the other candidates.
                try:
                    delay = retry_hint(error, error.headers or {}, rate_limited=False)
                except urllib.error.HTTPError:
                    delay = RATE_LIMIT_FALLBACK_SECONDS
                finally:
                    error.close()
                deferred.add(candidate_id)
                if delay is not None:
                    check(candidate_id in candidate_retry_until or
                          len(candidate_retry_until) < MAX_DISCOVERY_RECORDS,
                          "too many active candidate cooldowns; no worker granted")
                    retry_at = time.monotonic() + delay
                    candidate_retry_until[candidate_id] = retry_at
                    next_candidate = retry_at if next_candidate is None else min(next_candidate, retry_at)
                if 500 <= error.code <= 599:
                    # Pace repeated failures without treating two distinct
                    # resources' Retry-After values as a global rate limit.
                    scan["consecutive_5xx"] += 1
                    if scan["consecutive_5xx"] % 2 == 0:
                        delay = metadata_poll_delay(WORKER_METADATA_POLL_SECONDS,
                                                    scan["consecutive_5xx"] // 2,
                                                    admission_remaining(), fast_polls=1)
                        return None, None, delay
                else:
                    scan["consecutive_5xx"] = 0
            except WorkerIdentityPending:
                # A display name cannot identify a worker. Ignore an
                # unindexed run on this scan; it cannot block an exact
                # ticket match or receive a grant by itself.
                deferred.add(candidate_id)
                scan["consecutive_5xx"] = 0
                continue
    admission_remaining()
    check(len(ids) <= 1, "duplicate dispatch; refusing to select")
    # An incomplete scan survives throttling; a completed scan must refresh
    # its page on the next poll so newly indexed workers can appear.
    scan["candidates"] = None
    deferred.clear()
    if ids:
        return ids[0], None, None
    return None, next_candidate, None


def dispatch(t, pick_label, revision, deadline, *, remember):
    """Retry only a rejected submission and reconcile the accepted placement."""
    backoff = None
    while True:
        for _ in range(2):
            label, valid_until = pick_label(backoff is not None)
            parent_meta(t, deadline=deadline)
            now = time.monotonic()
            check(now < deadline, "selection deadline exceeded before dispatch")
            if now <= valid_until:
                break
        else:
            # Repeated slow parent reads leave no fresh offer. The shared queue
            # needs no capacity claim and can still get an assignment.
            label = capacity.LABEL
        pool = "idc" if label == capacity.SHANGHAI else "cs"
        if label in FIRST_CS_POOLS:
            t["scale_set"] = label
        else:
            t.pop("scale_set", None)
        payload = {"ref": WORKER_REF, "return_run_details": True,
                   "inputs": {"ticket": json.dumps(t, separators=(",", ":")), "pool": pool}}
        try:
            with admission_window(deadline):
                body, dispatched_at = api(f"/actions/workflows/{WORKER}/dispatches", payload)
            queued_at = time.monotonic()
            break
        except urllib.error.HTTPError as error:
            # Only a confirmed throttle proves the POST was rejected.
            with error, admission_window(deadline):
                hint = confirmed_rate_limit_hint(error)
                if hint is None:
                    raise
            delay, backoff = rate_limit_pause(hint, backoff or 0, remaining=deadline - time.monotonic())
            if time.monotonic() + delay >= deadline:
                raise WorkerReadThrottled("dispatch cooldown exceeds the remaining selection budget") from error
            print(f"GitHub throttled worker dispatch; retrying in {delay:.0f}s", flush=True)
            time.sleep(delay)
    returned_id = r = body.get("workflow_run_id")
    check(r is None or (type(r) is int and r > 0), "invalid dispatch run ID")
    if r is not None:
        remember(r, pool)
    # A plain GROUP0/GROUP1 is shared across PRs. The dispatch time bound is
    # just a discovery filter; always compare the full identity below.
    recent = datetime.fromtimestamp(dispatched_at - 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    indexing_deadline = min(deadline, queued_at + DISPATCH_METADATA_POLLS * WORKER_METADATA_POLL_SECONDS)
    check(time.monotonic() < indexing_deadline, "dispatch metadata window elapsed; no worker granted")
    pending = None
    reported = set()
    scan = {"candidates": None, "retry_until": {}, "identities": {}, "deferred": set(), "consecutive_5xx": 0}
    polls = rate_backoff = cooldown_credit = 0
    checked_parent_after_throttle = False
    # The indexing deadline bounds retries; polls only determines backoff.
    while True:
        delay = WORKER_METADATA_POLL_SECONDS
        throttled = False
        next_candidate = None
        latest_retry_at = None
        probe_delay = None
        worker_cooldown = False
        previously_known, previously_deferred = len(scan["identities"]), len(scan["deferred"])
        undiscovered = r is None
        try:
            with admission_window(indexing_deadline):
                if r is None:
                    r, next_candidate, probe_delay = find_dispatched_worker(t, pool, recent, scan)
                    if r is not None:
                        remember(r, pool)
                        scan["retry_until"].clear()
                        scan["identities"].clear()
                        polls = 0  # Identity revalidation has its own retry attempts.
                        cooldown_credit = 0
                    elif next_candidate is not None:
                        pending = "worker candidate identity is not indexed"
                        # Credit the longest outstanding server cooldown once.
                        # Repeated short hints cannot indefinitely move the deadline.
                        latest_retry_at = max((at for at in scan["retry_until"].values() if at < deadline),
                                               default=None)
                        if latest_retry_at is not None:
                            # The ID is unknown: no single unrelated candidate
                            # can add more than one indexing window of waiting.
                            credit = min(max(0, latest_retry_at - time.monotonic()),
                                         DISPATCH_METADATA_POLLS * WORKER_METADATA_POLL_SECONDS)
                            if credit > cooldown_credit:
                                indexing_deadline = min(deadline, indexing_deadline + credit - cooldown_credit)
                                cooldown_credit = credit
                    elif probe_delay is not None:
                        pending = "worker candidate metadata temporarily unavailable"
                        delay = max(delay, probe_delay)
                        # This incomplete page made progress. Client-side
                        # pacing must not consume the worker-indexing budget.
                        indexing_deadline = min(deadline, indexing_deadline + delay)
                        if pending not in reported:
                            reported.add(pending)
                            print(f"{pending}; pacing discovery for {delay:.0f}s", flush=True)
                if r is not None:
                    snapshot = None

                    def jobs():
                        nonlocal snapshot
                        if snapshot is None:
                            snapshot = one(f"/actions/runs/{r}/attempts/1/jobs?per_page={WORKER_JOBS_PER_PAGE}")
                        return snapshot

                    reconcile_child_meta(r, t, pool, revision, wait_for_display_title=(r == returned_id), jobs=jobs)
                    first_observation = observe(r, t, pool, jobs=jobs)
                    check(time.monotonic() < indexing_deadline, "dispatch metadata window elapsed; no worker granted")
                    print(f"{pool} group {t['group']}: https://github.com/{REPO}/actions/runs/{r}", flush=True)
                    return r, pool, first_observation, queued_at
        except (OSError, WorkerIdentityPending) as error:
            delay, throttled = metadata_read_retry(error)
            if throttled:
                if (len(scan["identities"]) > previously_known or len(scan["deferred"]) > previously_deferred
                        or (undiscovered and r is not None)):
                    rate_backoff = 0  # The current discovery page made progress.
                delay, rate_backoff = rate_limit_pause(delay, rate_backoff, remaining=deadline - time.monotonic())
                if time.monotonic() + delay >= deadline:
                    raise WorkerReadThrottled("worker metadata cooldown exceeds the remaining selection budget") from error
                # GitHub has accepted the dispatch. Resume the same lookup after its cooldown.
                indexing_deadline = min(deadline, indexing_deadline + delay)
                print(f"GitHub throttled dispatch metadata; retrying in {delay:.0f}s", flush=True)
            else:
                if (r is not None and isinstance(error, urllib.error.HTTPError)
                        and (error.headers or {}).get("Retry-After") is not None):
                    # This is a cooldown for the known worker, not a global
                    # throttle. The next cleanup step must still respect it.
                    preserve_api_cooldown(delay)
                    worker_cooldown = True
                    credit = min(delay, WORKER_ADMISSION_SECONDS -
                                 DISPATCH_METADATA_POLLS * WORKER_METADATA_POLL_SECONDS)
                    if credit > cooldown_credit:
                        indexing_deadline = min(deadline, indexing_deadline + credit - cooldown_credit)
                        cooldown_credit = credit
                if isinstance(error, WorkerIdentityPending):
                    pending = str(error)
                elif isinstance(error, urllib.error.HTTPError):
                    pending = f"worker metadata returned HTTP {error.code}"
                else:
                    pending = "worker metadata transport unavailable"
                if pending not in reported:
                    reported.add(pending)
                    print(f"worker {r} metadata not ready: {pending}; no grant yet", flush=True)
        if not throttled:
            rate_backoff = 0
            if probe_delay is None:
                polls += 1
                delay = metadata_poll_delay(delay, polls, indexing_deadline - time.monotonic())
                if latest_retry_at is not None:
                    delay = min(delay, max(WORKER_METADATA_POLL_SECONDS, latest_retry_at - time.monotonic()))
        if time.monotonic() + delay >= indexing_deadline:
            break
        if worker_cooldown:
            ready_at = time.monotonic() + delay
            wait_for_worker_cooldown(t, delay, deadline)
            indexing_deadline = min(deadline, indexing_deadline + max(0, time.monotonic() - ready_at))
        else:
            time.sleep(delay)
        if time.monotonic() >= indexing_deadline:
            break
        before_parent = time.monotonic()
        # Alternate liveness checks with reconciliation after consecutive
        # throttles so a narrow quota can make progress on both.
        if throttled and checked_parent_after_throttle:
            checked_parent_after_throttle = False
        else:
            parent_meta(t, deadline=deadline)
            checked_parent_after_throttle = throttled
        indexing_deadline = min(deadline, indexing_deadline + time.monotonic() - before_parent)
        if time.monotonic() >= indexing_deadline:
            break
    if pending is not None:
        raise ValueError(f"worker {r} metadata not verified after {polls} reads: "
                         f"{pending}; no worker granted")
    raise ValueError("dispatch not reconciled; inspect Actions before retrying")


def output(**fields):
    with open(os.environ["GITHUB_OUTPUT"], "a") as f:
        for k, v in fields.items():
            print(f"{k}={v}", file=f)


def reserve(t, pick_label, deadline):
    # Retry ONLY a positively identified, ungranted child resolved at the
    # wrong revision. Never retry an ambiguous dispatch or a lost response.
    for attempt in range(3):
        check(time.monotonic() < deadline, "selection deadline exceeded before reservation")
        branch = read_worker("Coverage worker ref", one, "/git/ref/heads/" + WORKER_REF, deadline=deadline)
        rev = t["revision"] = branch["object"]["sha"]
        check(re.fullmatch("[a-f0-9]{40}", rev), "invalid branch revision")
        nonce = secrets.token_hex(32)
        t["key"] = digest(nonce)

        def remember(child, pool):
            # Keep local cleanup ownership even if selector verification times out.
            # Only grant.json can be published to authorize a worker.
            receipt = Path(os.environ["RUNNER_TEMP"], "reservation.json")
            staged = receipt.with_suffix(".tmp")
            try:
                staged.write_text(json.dumps(dict(ticket=t, child=child, pool=pool, nonce=nonce)))
                staged.replace(receipt)
            except OSError as error:
                raise RuntimeError("failed to persist worker reservation; no worker granted") from error

        try:
            r, pool, job, queued_at = dispatch(t, pick_label, rev, deadline, remember=remember)
            return r, nonce, pool, job, queued_at
        except DispatchRevisionChanged as changed:
            r, pool = changed.child, changed.pool
            parent_meta(t, deadline=deadline)
            meta = child_meta(r, t, pool, changed.actual)
            if meta["status"] != "completed":
                withdraw(r, t, pool, changed.actual, deadline)
            print(f"{pool} child {r} ended without a grant after branch movement", flush=True)
    raise ValueError("workflow revision kept changing; no worker granted")


def read_worker(phase, read, *args, deadline):
    """Honor GitHub cooldowns up to the caller's deadline and limit ordinary retries."""
    try:
        with admission_window(deadline) as window:
            return _read_worker(phase, read, *args, deadline=window.deadline)
    except AdmissionDeadlineExceeded:
        raise TimeoutError(f"{phase}: phase deadline exceeded") from None


def _read_worker(phase, read, *args, deadline):
    ordinary_deadline = None
    backoff = 0
    rate_backoff = 0
    attempts = 0
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{phase}: phase deadline exceeded")
        try:
            with admission_window(ordinary_deadline):
                admission_remaining()
                result = read(*args)
                admission_remaining()
        except (OSError, WorkerIdentityPending) as error:
            with admission_window(ordinary_deadline):
                delay, rate_limited = metadata_read_retry(error)
            now = time.monotonic()
            retry_until = deadline
            if rate_limited:
                ordinary_deadline = None
                delay, rate_backoff = rate_limit_pause(delay, rate_backoff, remaining=deadline - now)
            else:
                if ordinary_deadline is None:
                    print(f"{phase}: metadata temporarily unavailable; retrying read", flush=True)
                    ordinary_deadline = now + WORKER_READ_RECOVERY_SECONDS
                retry_until = min(retry_until, ordinary_deadline)
                attempts += 1
                if isinstance(error, WorkerIdentityPending) or (
                        isinstance(error, urllib.error.HTTPError) and error.code == 404):
                    delay = metadata_poll_delay(delay, attempts, retry_until - now)
                    backoff = 0
                else:
                    delay = max(backoff, delay)
                    backoff = min(30, delay * 2)
            if now + delay < retry_until:
                if rate_limited:
                    print(f"{phase}: GitHub API throttled; retrying in {delay:.0f}s", flush=True)
                time.sleep(delay)
                if time.monotonic() < retry_until:
                    continue
            if rate_limited:
                raise WorkerReadThrottled(f"{phase}: GitHub cooldown ({delay:.0f}s) exceeds the remaining "
                                          f"read budget ({max(0, retry_until - now):.0f}s)") from error
            raise TimeoutError(f"{phase}: worker metadata did not recover within the retry budget") from error
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{phase}: phase deadline exceeded")
        return result


def request_cancellation(r, verify, deadline, *, confirming=False, may_cancel=None):
    """Return False if the caller can still keep its live reservation."""
    rate_backoff = 0
    if may_cancel is not None and read_worker(f"checking worker {r}", verify, deadline=deadline)["status"] == "completed":
        return True
    for attempt in range(3):
        if may_cancel is not None and not read_worker(
                f"checking worker {r} handoff", may_cancel, attempt > 0, deadline=deadline):
            return False
        try:
            with admission_window(deadline):
                api(f"/actions/runs/{r}/cancel", {})
            return True
        except OSError as error:
            delay = 2
            hint = None
            if isinstance(error, urllib.error.HTTPError):
                try:
                    # The caller will verify completion after a conflict.
                    if error.code == 409 and confirming:
                        return True
                    hint = confirmed_rate_limit_hint(error)
                    if hint is not None:
                        delay, rate_backoff = rate_limit_pause(hint, rate_backoff, remaining=deadline - time.monotonic())
                    elif error.code not in (408, 409) and error.code < 500:
                        raise
                finally:
                    error.close()
            if hint is None:
                # A lost POST response may mask an accepted cancellation.
                # Finish withdrawing this child before considering any grant.
                may_cancel = None
            if time.monotonic() + delay >= deadline:
                raise
            time.sleep(delay)
            if attempt == 2 and may_cancel is not None:
                return False  # Three definite rejections leave the original reservation live.
            meta = read_worker(f"rechecking worker {r} after cancellation request", verify, deadline=deadline)
            if meta["status"] == "completed":
                return True
            check(meta["status"] in ("queued", "pending", "requested", "waiting", "in_progress"),
                  "worker has an unexpected status")
            if attempt == 2:
                raise


def withdraw(r, t, pool, rev, deadline, *, may_cancel=None):
    # Only used before publishing any grant. If GitHub assigns the runner
    # between the final read and cancellation, that runner cannot run PR code.
    verify = partial(child_meta, r, t, pool, rev)
    if not request_cancellation(r, verify, deadline, confirming=True, may_cancel=may_cancel):
        return False
    # GitHub allows five minutes for cancellation. Poll promptly at first,
    # then back off while the same ungranted run is stopping.
    confirm_by = min(deadline, time.monotonic() + CANCEL_CONFIRM_SECONDS)
    interval = WORKER_METADATA_POLL_SECONDS
    while time.monotonic() < deadline:
        meta = read_worker(f"confirming worker {r} cancellation", verify, deadline=deadline)
        if meta["status"] == "completed":
            return True
        remaining = confirm_by - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
        interval = min(30, interval * 2)
    raise ValueError("worker termination not confirmed; replacement not dispatched")


def wait_for_assignment(r, t, pool, job, cache, interval, checkpoint, deadline):
    while not ready_to_grant(job, pool) and (job is None or job["status"] != "completed"):
        remaining = checkpoint - time.monotonic()
        if remaining <= 0:
            break
        if checkpoint == deadline and remaining > WORKER_METADATA_POLL_SECONDS:
            # Leave time for a final assignment read and grant before the hard deadline.
            remaining -= WORKER_METADATA_POLL_SECONDS
        time.sleep(min(interval, remaining))
        if time.monotonic() >= deadline:
            break
        # A queue checkpoint does not end the GitHub cooldown budget. A runner
        # may take the job while our metadata reads are throttled.
        try:
            job = read_worker(f"{pool} reservation {r}", partial(observe, cache=cache), r, t, pool, deadline=deadline)
        except WorkerReadThrottled:
            raise
        except TimeoutError:
            return None  # A stale observation cannot justify withdrawal.
    return job


def select_worker(t, deadline):
    """Hold one reservation at a time and bound the number of handoffs."""
    attempted = []
    configs = None
    sibling_done_selecting = False
    peer_pool = None
    label = None
    offer_valid_until = 0

    def offers(ended, queued_at):
        nonlocal peer_pool, offer_valid_until, configs
        if configs is None and deadline - time.monotonic() > capacity.SNAPSHOT_SECONDS:
            configs = capacity.placement_configs()
        if deadline - time.monotonic() <= capacity.SNAPSHOT_SECONDS:
            offer_valid_until = deadline
            return None, None, False
        history = attempted if queued_at is not None else ()
        held = tuple(history[-1:]) if not ended else ()
        receipt = capacity.snapshot(configs, placement=True, exclude=held)
        now = time.monotonic()
        offer_valid_until = now + capacity.SNAPSHOT_SECONDS
        age = now - queued_at if queued_at is not None else float("inf")
        in_grace = age < CAPACITY_RECHECK_SECONDS
        moved_from_cs_pool = any(p in FIRST_CS_POOLS for p in history[:-1])
        protect_replacement = moved_from_cs_pool and age < LONG_QUEUE_SECONDS
        starting = not ended and any(
            row["pool"] in held and row.get("provisioning")
            and (in_grace or (protect_replacement and row["pending"] <= row["slots"]))
            for row in receipt["pools"])
        options = capacity.placement_options(receipt, t["parent"], history, ended=ended, starting=starting,
                                             keep_current=in_grace and not ended, peer_pool=peer_pool)
        together, alone = options[t["group"]]
        if in_grace and not ended and held and held[0] in FIRST_CS_POOLS and together is None:
            peer_pool = options[1 - t["group"]][0]
        return together, alone, starting

    def placement(ended=False, queued_at=None):
        nonlocal sibling_done_selecting
        together, alone, starting = offers(ended, queued_at)
        if together == alone or sibling_done_selecting:
            return alone, starting
        waiting = sibling_needs_runner(t, deadline)
        sibling_done_selecting = waiting is False
        if time.monotonic() >= offer_valid_until:
            # A metadata cooldown can outlive the capacity it was meant to route.
            together, alone, starting = offers(ended, queued_at)
        # Missing peer metadata favors CS for either group.
        use_alone = sibling_done_selecting or (waiting is None and t["group"] == 1)
        return (alone if use_alone else together), starting

    def pick_label(rejected):
        nonlocal label
        # No child owns this placement yet. A rejected POST or an expired offer
        # can use any eligible pool, including one whose old reservation ended.
        valid_until = offer_valid_until
        if label is None and t["attempt"] == 1:
            label = os.environ.get("COVERAGE_INITIAL_LABEL") or capacity.LABEL
            check(label in FIRST_CS_POOLS or label == capacity.LABEL or (label == capacity.SHANGHAI and t["group"] == 1),
                  "invalid initial Coverage placement")
            age = time.time() - int(os.environ.get("COVERAGE_PLACEMENT_CAPTURED_AT", "0"))
            if 0 <= age <= FIRST_POOL_MAX_AGE:
                valid_until = time.monotonic() + (FIRST_POOL_MAX_AGE - age)
            else:
                label = None
        elif rejected or time.monotonic() >= offer_valid_until:
            label = None
        if label is None:
            label = placement()[0] or capacity.LABEL
            valid_until = offer_valid_until
        return label, valid_until

    while time.monotonic() < deadline:
        r, nonce, pool, job, queued_at = reserve(t, pick_label, deadline)
        label = t.get("scale_set", POOLS[pool])
        attempted.append(label)
        rev = t["revision"]
        shared = label == capacity.LABEL
        startup_until = queued_at + CAPACITY_RECHECK_SECONDS
        checkpoint = startup_until if shared else queued_at + POOL_WAIT_SECONDS
        interval = 30 if shared else 15
        cache = {}

        def may_handoff(retrying):
            nonlocal job, replacement, starting
            job = observe(r, t, pool)
            if not unassigned(job):
                return False
            if not retrying and time.monotonic() < offer_valid_until:
                return True
            # A slow metadata read or rejected cancellation can outlive the offer.
            replacement, starting = placement(queued_at=queued_at)
            if replacement is None:
                return False
            job = observe(r, t, pool)
            return unassigned(job) and time.monotonic() < offer_valid_until

        while time.monotonic() < deadline:
            job = wait_for_assignment(r, t, pool, job, cache, interval, min(checkpoint, deadline), deadline)
            if time.monotonic() >= deadline:
                break
            if ready_to_grant(job, pool):
                return r, nonce, pool
            ended = False
            if job is None or job["status"] == "completed":
                meta = read_worker(f"checking worker {r}", child_meta, r, t, pool, rev, deadline=deadline)
                ended = meta["status"] == "completed"
                job = None  # A finished job can precede the terminal run record.
            replacement = None
            starting = False
            if ((ended or unassigned(job)) and len(attempted) < MAX_RESERVATIONS
                    and deadline - time.monotonic() > capacity.SNAPSHOT_SECONDS):
                replacement, starting = placement(ended, queued_at)
                if ended and replacement is None and capacity.LABEL not in attempted:
                    replacement = capacity.LABEL
            if replacement is not None:
                parent_meta(t, deadline=deadline)
                if ended or withdraw(r, t, pool, rev, deadline, may_cancel=may_handoff):
                    print(f"Group {t['group']}: {label} ended without admission", flush=True)
                    label = replacement
                    peer_pool = None
                    break
                if replacement is not None and unassigned(job):
                    # The original worker may have started during the last rejected cancellation's cooldown.
                    job = read_worker(f"checking retained worker {r}", observe, r, t, pool, deadline=deadline)
            if ended:
                raise ValueError(f"Coverage worker {r} ended before admission with no eligible replacement")
            if not ready_to_grant(job, pool):
                print(f"Group {t['group']}: keeping its reservation on {label}", flush=True)
            now = time.monotonic()
            # Keep the last live reservation even when no more moves are allowed.
            long_queue = now >= queued_at + LONG_QUEUE_SECONDS
            interval = 60 if long_queue or len(attempted) >= MAX_RESERVATIONS else 30
            if len(attempted) >= MAX_RESERVATIONS:
                checkpoint = deadline
            elif starting and now < startup_until:
                checkpoint = startup_until
            else:
                checkpoint = now + CAPACITY_RECHECK_SECONDS
                if not long_queue:
                    checkpoint = min(checkpoint, queued_at + LONG_QUEUE_SECONDS)
    raise TimeoutError(f"Coverage group {t['group']} could not acquire a runner within its queue budget")


def choose():
    deadline = time.monotonic() + SELECTOR_RESERVATION_SECONDS
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    check(0 < attempt < 1_000_000, "invalid parent attempt")
    t = dict(parent=int(os.environ["GITHUB_RUN_ID"]), attempt=attempt, group=int(os.environ["GROUP"]),
             head=os.environ["HEAD"], source=os.environ["SOURCE"], pr=int(os.environ["PR"]), title_version=2)
    check(t["group"] in (0, 1) and re.fullmatch("[a-f0-9]{40}", t["head"]), "invalid input")
    parent_meta(t, deadline=deadline)
    if attempt > 1:
        require_previous_grants_terminal(t)
    r, nonce, pool = select_worker(t, deadline)
    # Grant is immutable and costs no extra control token on the worker. Until
    # this point neither pool has been authorized to check out or run PR code.
    parent_meta(t, deadline=deadline)
    check(time.monotonic() < deadline, "selection deadline exceeded before publishing a grant")
    Path(os.environ["RUNNER_TEMP"], "grant.json").write_text(json.dumps(
        dict(ticket=t, child=r, pool=pool, nonce=nonce)))
    output(child=r, pool=pool, scale_set=t.get("scale_set", ""))


def artifact(parent, name, filename):
    data = one(f"/actions/runs/{parent}/artifacts?" + urlencode(dict(name=name, per_page=2)))
    items = data["artifacts"]
    if not items:
        return None
    check(len(items) == 1 and items[0]["name"] == name and not items[0]["expired"]
          and items[0]["size_in_bytes"] < 65536, "ambiguous or invalid control artifact")
    try:
        api(f"/actions/artifacts/{int(items[0]['id'])}/zip")
    except urllib.error.HTTPError as e:
        if e.code != 302:
            raise
        url = e.headers["Location"]
        e.close()
    else:
        raise ValueError("unexpected artifact response")
    check(urlsplit(url).scheme == "https", "unsafe download")
    # Fresh request with NO authorization header; do not print the signed URL.
    with http_deadline() as timeout:
        with urllib.request.urlopen(url, timeout=timeout) as res:
            admission_remaining()
            raw = res.read(65537)
            admission_remaining()
    check(len(raw) <= 65536, "control artifact too large")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        check(z.namelist() == [filename] and z.getinfo(filename).file_size <= 32768,
              "invalid control artifact payload")
        try:
            payload = z.read(filename)
        except zlib.error as error:
            raise zipfile.BadZipFile("invalid compressed control artifact member") from error
        return json.loads(payload)


def metadata_read_retry(error):
    if isinstance(error, WorkerIdentityPending):
        return PARENT_POLL_SECONDS, False
    if isinstance(error, urllib.error.HTTPError):
        try:
            hint = confirmed_rate_limit_hint(error)
            if hint is not None:
                return hint, True
            if error.code == 404:
                return retry_hint(error, error.headers or {}, rate_limited=False) or PARENT_POLL_SECONDS, False
            return parent_retry_delay(error), False
        finally:
            error.close()
    return parent_retry_delay(error), False


def admission_artifact(t, name, filename):
    """Allow briefly lagging artifact metadata without accepting a partial grant."""
    deadline = time.monotonic() + min(ADMISSION_ARTIFACT_WINDOW_SECONDS, admission_remaining())
    for poll in range(ADMISSION_ARTIFACT_POLLS):
        try:
            return required_admission_read(artifact, t["parent"], name, filename)
        except OSError as error:
            delay, _ = metadata_read_retry(error)
            delay = delay or RATE_LIMIT_FALLBACK_SECONDS
            if poll + 1 == ADMISSION_ARTIFACT_POLLS or time.monotonic() + delay > deadline:
                raise ValueError("parent admission artifact read unavailable; no PR code executed") from None
            time.sleep(delay)
            admission_remaining()
            parent_meta(t)


def liveness_read_error(error):
    # An optional 403 can be a secondary limit without identifying headers.
    # Honor explicit Retry-After on other responses as well, since the next
    # required read may use the same endpoint.
    cooldown = (isinstance(error, urllib.error.HTTPError)
                and (error.code == 403 or throttle_headers(error, error.headers or {})
                     or (error.headers or {}).get("Retry-After") is not None))
    try:
        delay, _ = metadata_read_retry(error)
    except urllib.error.HTTPError:
        error.close()
        delay = 0 if cooldown else GRANT_SELECTOR_POLL_SECONDS
    return delay, cooldown


def check_parent_stopped(t):
    """Stop for a definitively completed, identity-verified parent attempt."""
    try:
        parent = run(t["parent"])
        attempt = parent.get("run_attempt")
        if type(attempt) is not int or attempt <= 0:
            return GRANT_SELECTOR_POLL_SECONDS, False
        parent_identity(dict(t, attempt=attempt), parent)
    except OSError as error:
        return liveness_read_error(error)
    except (AttributeError, KeyError, TypeError, ValueError):
        # This is only a negative-evidence probe, not the required validation.
        return GRANT_SELECTOR_POLL_SECONDS, False
    if attempt > t["attempt"]:
        raise ValueError(f"parent {t['parent']} attempt {t['attempt']} was superseded before worker admission; "
                         "no PR code executed")
    if attempt < t["attempt"]:
        return GRANT_SELECTOR_POLL_SECONDS, False  # A stale response proves nothing.
    if parent.get("status") == "completed" or parent.get("conclusion") is not None:
        raise ValueError(f"parent {t['parent']} attempt {t['attempt']} completed before worker admission; "
                         "no PR code executed")
    return GRANT_SELECTOR_POLL_SECONDS, False


def check_grant_selector(t):
    """Stop only for a definitively stopped selector of the exact parent attempt and group."""
    try:
        selector = selector_job(t)
    except OSError as error:
        return liveness_read_error(error)
    except (AttributeError, KeyError, TypeError, ValueError):
        # Malformed or ambiguous metadata from a diagnostic probe is not
        # evidence that this group failed. Required checks still reject it.
        return GRANT_SELECTOR_POLL_SECONDS, False
    reject_stopped_selector(t, selector)
    return GRANT_SELECTOR_POLL_SECONDS, False


def worker_attempt(r, cache=None):
    path = f"/actions/runs/{r}/attempts/1"
    return one(path) if cache is None else api(path, cache=cache)[0]


def read_previous_grant(r):
    """Read and verify the worker's first attempt, which owns the grant."""
    m = worker_attempt(r)
    check(is_worker_run(r, m), "unrecognized previous grant; no redispatch")
    return m, identity_title(r, m)


def require_previous_grants_terminal(t):
    deadline = time.monotonic() + PARENT_POLLS * PARENT_POLL_SECONDS
    page = 1
    while True:
        path = f"/actions/runs/{t['parent']}/artifacts?per_page=100&page={page}"
        batch = read_worker("previous grant artifacts", one, path, deadline=deadline)["artifacts"]
        for item in batch:
            found = re.fullmatch(r"coverage-admit-([1-9][0-9]*)", item["name"])
            if not found:
                continue
            r = int(found[1])
            m, canonical = read_worker(f"previous grant worker {r}", read_previous_grant, r, deadline=deadline)
            fields = re.fullmatch(r"Coverage standby / ([1-9][0-9]*)/([1-9][0-9]*)/([01])/"
                                  r"([0-9a-f]{40})/(cs|idc)/[0-9a-f]{64}", canonical)
            check(fields and fields[1] == str(t["parent"]) and fields[4] == t["head"],
                  "unrecognized previous grant; no redispatch")
            if fields[3] == str(t["group"]):
                check(m["status"] == "completed", "previously granted group still active; no redispatch")
        if len(batch) < 100:
            return
        page += 1


def proof_name(t):
    if t["attempt"] == 1:
        return f"real-pr-snapshot-{t['parent']}-attempt-1"
    return f"real-pr-retry-{t['parent']}-attempt-{t['attempt']}-group-{t['group']}"


def wait_for_grant(t, r, pool):
    """Keep the exact worker alive through reconciliation, without reading a grant early."""
    with admission_window(ticket=t) as window:
        _wait_for_grant(t, r, pool, window)


def _wait_for_grant(t, r, pool, window):
    # The worker can start before the selector sees the dispatch response.
    # Spending time on identity reconciliation reduces the remaining grant wait.
    deadline = window.deadline
    identify = partial(reconcile_child_meta, r, t, pool, t["revision"], wait_for_display_title=True)
    verified = False
    identity_attempts = 0
    selector_backoff = 0
    # Identity retry hints and selector liveness have independent schedules.
    identity_not_before = 0
    identity_error_until = None
    identity_cooldown_credit = 0
    while time.monotonic() < deadline:
        # The grant may arrive between liveness checks. Final admission
        # revalidates the parent and selector before any PR checkout.
        check_liveness = time.monotonic() >= window.next_liveness_check
        if check_liveness:
            parent_meta(t)
        if time.monotonic() >= deadline:
            break
        if not verified and time.monotonic() >= identity_not_before:
            try:
                # Keep ordinary metadata retries in this loop so selector
                # liveness can still be checked while the identity is pending.
                required_admission_read(identify)
            except (OSError, WorkerIdentityPending) as error:
                delay, _ = metadata_read_retry(error)
                now = time.monotonic()
                identity_attempts += 1
                if identity_attempts == 1:
                    print(f"worker {r} identity not ready; retrying while checking selector", flush=True)
                if isinstance(error, WorkerIdentityPending):
                    identity_error_until = None
                    identity_cooldown_credit = 0
                    identity_not_before = 0
                elif isinstance(error, urllib.error.HTTPError) and error.code == 404:
                    identity_error_until = None
                    identity_cooldown_credit = 0
                    identity_not_before = now + delay
                else:
                    if identity_error_until is None:
                        identity_error_until = now + WORKER_READ_RECOVERY_SECONDS
                    if (isinstance(error, urllib.error.HTTPError)
                            and (error.headers or {}).get("Retry-After") is not None):
                        # Allow one server-directed cooldown without allowing
                        # repeated transient failures to extend the budget forever.
                        credit = min(delay, WORKER_ADMISSION_SECONDS)
                        if credit > identity_cooldown_credit:
                            identity_error_until += credit - identity_cooldown_credit
                            identity_cooldown_credit = credit
                    retry_until = min(deadline, identity_error_until)
                    delay = metadata_poll_delay(delay, identity_attempts, retry_until - now, fast_polls=1)
                    if delay >= retry_until - now:
                        raise TimeoutError(f"worker {r} identity: worker metadata did not recover "
                                           "within the retry budget") from error
                    identity_not_before = now + delay
            else:
                verified = True
                parent_meta(t)
        if verified and time.monotonic() < deadline:
            g = admission_artifact(t, f"coverage-admit-{r}", "grant.json")
            if g is not None and time.monotonic() < deadline:
                check(g["child"] == r and g["ticket"] == t and g["pool"] == pool
                      and digest(g["nonce"]) == t["key"], "grant mismatch")
                return
        now = time.monotonic()
        if now >= deadline:
            break
        interval = (GRANT_POLL_SECONDS if verified else metadata_poll_delay(
            WORKER_METADATA_POLL_SECONDS, identity_attempts, deadline - now))
        if not verified:
            interval = max(interval, identity_not_before - now)
        cooldown_delay = 0
        if check_liveness and time.monotonic() >= window.next_liveness_check:
            delay, cooldown = check_grant_selector(t)
            if cooldown:
                window.probe_parent_first = True
                delay, selector_backoff = rate_limit_pause(delay, selector_backoff, remaining=window.remaining())
                cooldown_delay = delay
                print(f"worker {r}: selector lookup requested a cooldown; pausing admission reads", flush=True)
            else:
                selector_backoff = 0
            now = time.monotonic()
            window.next_liveness_check = now + min(max(delay, GRANT_SELECTOR_POLL_SECONDS), deadline - now)
        interval = max(cooldown_delay, min(interval, max(0, window.next_liveness_check - time.monotonic())))
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(interval, remaining))
    reason = "no grant" if verified else "worker identity is unavailable"
    raise ValueError(f"{reason}; no PR code executed")


def admit():
    t = json.loads(os.environ["TICKET"])
    group, source, head, pool = int(os.environ["GROUP"]), os.environ["SOURCE"], os.environ["HEAD"], os.environ["POOL"]
    r = int(os.environ["GITHUB_RUN_ID"])
    check(os.environ["GITHUB_RUN_ATTEMPT"] == "1" and group == t["group"] and group in (0, 1)
          and head == t["head"] and source == t["source"] and pool in POOLS
          and type(t["attempt"]) is int and 0 < t["attempt"] < 1_000_000
          and type(t["parent"]) is int and type(t["pr"]) is int and re.fullmatch("[a-f0-9]{64}", t["key"]),
          "invalid worker ticket")
    site, scale_set = t.get("site"), t.get("scale_set")
    if scale_set is not None:
        worker_labels(pool, site, scale_set)
        check((os.environ.get("RUNNER_NAME") or "").startswith(f"{scale_set}-"),
              "runner is outside requested CS pool")
    if site is not None:
        worker_labels(pool, site)
        check((os.environ.get("RUNNER_NAME") or "").startswith(f"cs-{site}-"), "runner is outside requested CS site")
    check(re.fullmatch("[a-f0-9]{40}", t["revision"]), "invalid dispatch revision")
    with admission_window(ticket=t):
        wait_for_grant(t, r, pool)
        _finish_admission(t, source, head)


def _finish_admission(t, source, head):
    proof = admission_artifact(t, proof_name(t), "real-pr-authorization.json")
    # In-flight receipts from the old entrypoint retain their original
    # eligibility. New receipts bind the exact base and allow Draft PRs
    # independently of type labels.
    schema = proof.get("schema", 1) if proof else None
    base = proof.get("base_ref", "main" if schema == 1 else None) if proof else None

    def verify_pr():
        pr = one(f"/pulls/{int(t['pr'])}")
        check(proof and schema in (1, 2) and proof["allowed"] == "true"
              and proof["verified_membership_http_status"] == 204
              and int(proof["pr_number"]) == pr["number"] and proof["author"] == pr["user"]["login"]
              and proof["head_repository"] == source == pr["head"]["repo"]["full_name"]
              and proof["head_sha"] == head == pr["head"]["sha"] and pr["state"] == "open"
              and not pr["head"]["repo"]["archived"] and pr["base"]["repo"]["full_name"] == REPO
              and pr["base"]["ref"] == base and base in RECEIPT_BASE_REFS and (base == "main" or schema == 2)
              and (schema == 2 or (not pr["draft"] and "kind/test-ci" in {v["name"] for v in pr["labels"]})),
              "PR no longer matches authorization")

    # Fail promptly for an invalid PR, then recheck it within the final
    # selector/parent read so a long wait cannot authorize an out-of-date head.
    required_admission_read(verify_pr)
    parent_meta(t, require_selector=True, verify_pr=verify_pr)
    admission_remaining()


def revoke():
    """Stop this selector's worker when selection, grant, or wait fails."""
    temp = Path(os.environ["RUNNER_TEMP"])
    path = temp / "grant.json"
    granted = path.exists()
    verify = child_meta
    if not granted:
        path = temp / "reservation.json"
        if not path.exists():
            return
        verify = partial(reconcile_child_meta, wait_for_display_title=True)
    receipt = json.loads(path.read_text())
    t, child, pool = receipt["ticket"], receipt["child"], receipt["pool"]
    selected = os.environ.get("CHILD")
    expected = dict(parent=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
                    group=int(os.environ["GROUP"]), pr=int(os.environ["PR"]),
                    head=os.environ["HEAD"], source=os.environ["SOURCE"])
    check(all(t.get(key) == value for key, value in expected.items())
          and type(child) is int and child > 0 and (not selected or selected == str(child))
          and isinstance(t.get("revision"), str) and re.fullmatch("[a-f0-9]{40}", t["revision"])
          and pool in POOLS and digest(receipt["nonce"]) == t["key"], "invalid selector receipt")
    # The exact dispatch ticket owns an ungranted reservation even if main moved.
    revision = t["revision"] if granted else None
    deadline = time.monotonic() + WORKER_READ_RECOVERY_SECONDS
    cooldown = float(os.environ.get("COVERAGE_API_RETRY_AT", 0)) - time.time()
    if cooldown > 0:
        if time.monotonic() + cooldown >= deadline:
            raise WorkerReadThrottled(f"revoking worker {child}: GitHub cooldown exceeds the cleanup budget")
        time.sleep(cooldown)
    verify = partial(verify, child, t, pool, revision)
    meta = read_worker(f"revoking worker {child}", verify, deadline=deadline)
    if meta["status"] == "completed":
        print(f"coverage worker {child} is already complete", flush=True)
        return
    check(meta["status"] in ("queued", "pending", "requested", "waiting", "in_progress"),
          "worker has an unexpected status")
    request_cancellation(child, verify, deadline)
    print(f"cancellation requested for coverage worker {child}", flush=True)


def run_url(r):
    return f"https://github.com/{REPO}/actions/runs/{r}"


def worker_progress(r, group, pool, *, cache=None):
    t = {"group": group}
    if scale_set := os.environ.get("COVERAGE_CS_SCALE_SET"):
        t["scale_set"] = scale_set
    target = observe(r, t, pool, cache=cache)
    if not target:
        return "waiting for the worker job", run_url(r)
    # Print only known phase text and canonical numeric URLs. Never relay output
    # from PR code into the trusted hosted dispatcher.
    url = f"{run_url(r)}/job/{int(target['id'])}"
    runner = target.get("runner_name") or ""
    site = None
    if assigned(target, "cs"):
        site = runner.split("-")[1].upper()
    elif assigned(target, "idc"):
        site = "Shanghai IDC"
    ut = next((step.get("status") for step in target.get("steps") or []
               if step.get("name") == "Run coverage unit tests"), None)
    if target.get("status") == "completed":
        phase = "worker job finished"
    elif ut == "completed":
        phase = "UT step finished; collecting results"
    elif ut == "in_progress":
        phase = "Coverage UT running (setup and tests)"
    elif site:
        phase = "runner assigned; preparing Coverage UT"
    else:
        phase = "waiting for a runner"
    return (f"{site}: {phase}" if site else phase), url


def failure_probe(r, group, pool, part):
    """Read one optional diagnostic in a disposable process."""
    scale_set = os.environ.get("COVERAGE_CS_SCALE_SET") or None
    with admission_window(time.monotonic() + FAILURE_DIAGNOSTIC_SECONDS):
        if part == "location":
            target = observe(r, {"group": group, "scale_set": scale_set}, pool)
            if target:
                return {"id": target.get("id"), "runner_name": target.get("runner_name")}
            return None
        check(part == "status", "invalid failure diagnostic")
        status = artifact(r, f"ut-coverage-status-group-{group}-attempt-1", "ut-coverage-status.json")
        return status_details(status)


def run_failure_probe(r, group, pool, part, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("failure diagnostic deadline exceeded")
    result = subprocess.run(
        [sys.executable, "-m", "scripts.coverage_standby", "failure_probe", str(r), str(group), pool, part],
        cwd=Path(__file__).resolve().parent.parent,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, check=True, timeout=remaining,
    )
    return json.loads(result.stdout)


def report_worker_failure(r, group, pool):
    scale_set = os.environ.get("COVERAGE_CS_SCALE_SET") or None
    target, detail = None, None
    try_status = True
    deadline = time.monotonic() + FAILURE_DIAGNOSTIC_SECONDS
    # These reads are optional. A child process lets the parent enforce one
    # deadline even when a socket or DNS call keeps making slow progress.
    try:
        location = run_failure_probe(r, group, pool, "location", deadline)
        if location is not None and not isinstance(location, dict):
            raise ValueError("invalid failure location")
        target = location
    except subprocess.CalledProcessError as error:
        # Do not add another request when GitHub denies or throttles access.
        try_status = error.returncode != FAILURE_PROBE_DENIED
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    if try_status:
        try:
            status = run_failure_probe(r, group, pool, "status", deadline)
            if status is not None and not isinstance(status, str):
                raise ValueError("invalid failure status")
            detail = status
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            pass
    runner = (target or {}).get("runner_name") or ""
    location = runner if isinstance(runner, str) and runner_matches_pool(runner, "cs") else scale_set
    site = "Shanghai IDC" if pool == "idc" else "CS"
    if pool == "cs" and location and (location == runner or location in FIRST_CS_POOLS):
        _, region, _, node, *_ = location.split("-")
        site = f"{region.upper()} {node}"
    url = run_url(r)
    if target and type(target.get("id")) is int:
        url += f"/job/{target['id']}"
    title = f"Coverage Group {group} · {site}"
    message = detail or "worker did not pass; see the worker for details"
    print(f"::error title={title}::{message} — {url}", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with suppress(OSError), open(summary, "a", encoding="utf-8") as report:
            report.write(f"### {title}\n\n{message} · [Worker]({url})\n")


def wait():
    r = int(os.environ["CHILD"])
    pool = os.environ["POOL"]
    group = int(os.environ["GROUP"])
    print(f"Group {group}: open worker for live UT logs — {run_url(r)}", flush=True)
    next_progress_at = None
    # Poll cheaply. Dispatch, authorization and handoff use separate reads.
    cache = {}
    while True:
        m = read_worker(f"{pool} worker {r} result", worker_attempt, r, cache,
                        deadline=time.monotonic() + RESULT_RATE_LIMIT_RECOVERY_SECONDS)
        check(m["id"] == r and m["run_attempt"] == 1, "selected worker attempt identity mismatch")
        if m["status"] == "completed":
            if m["conclusion"] != "success":
                report_worker_failure(r, group, pool)
                raise SystemExit(1)
            print(f"Group {group}: Coverage UT passed — {run_url(r)}", flush=True)
            return
        now = time.monotonic()
        if next_progress_at is None or now >= next_progress_at:
            next_progress_at = now + PROGRESS_INTERVAL
            try:
                phase, url = worker_progress(r, group, pool, cache=cache)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                phase, url = "worker details temporarily unavailable; still waiting", run_url(r)
            print(f"Group {group}: {phase} — {url}", flush=True)
        time.sleep(30)


if __name__ == "__main__":
    check(os.environ["GITHUB_REPOSITORY"] == REPO, "unexpected caller repository")
    if sys.argv[1] == "failure_probe":
        try:
            value = failure_probe(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4], sys.argv[5])
        except urllib.error.HTTPError as error:
            if error.code in (401, 403, 429) or (error.headers or {}).get("Retry-After") is not None:
                error.close()
                raise SystemExit(FAILURE_PROBE_DENIED) from None
            raise
        print(json.dumps(value))
    else:
        {"startup": startup, "choose": choose, "admit": admit, "wait": wait, "revoke": revoke}[sys.argv[1]]()
