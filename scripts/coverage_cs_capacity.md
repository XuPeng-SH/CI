# Coverage runner placement

## Selector runner capacity

Each Coverage group holds a selector runner while it reserves a worker and
waits for its result. By default, selectors run on `ubuntu-latest` and share
the standard GitHub-hosted runner concurrency limit with other CI jobs.

Only `COVERAGE_SELECTOR_RUNNER_LABEL=cs-coverage-selector` on MatrixOne opts
in. The first attempt then requires both the matching organization runner
group and label. Unset or unrecognized values and all retries use
`ubuntu-latest`. Removing the variable affects new jobs only.

Before enabling, restrict the group to MatrixOne and the reviewed full SHA
of the workflow that defines the job,
`matrixorigin/CI/.github/workflows/coverage-queue-handoff.yaml`. Keep the
workflow permission in sync with CI pins. A label or repository restriction
alone cannot isolate workflows in a public repository. Leave the variable
unset if workflow isolation is unavailable. Validate ephemeral Linux runners,
network access, cold starts, capacity and cancellation first. Selectors use
an Actions write token and read-only capacity credentials.

On an opted-in first attempt, each group also starts a short hosted check.
It only reads that attempt's Jobs API and exits once the selector has started
or finished. After four minutes, the check fails its group only if both the
attempt's job list and a lookup by job ID still show an unassigned, queued
selector with no steps. GitHub then cancels that group's selector via
matrix fail-fast. Assignment can race with cancellation. The budget excludes
the hosted check's own queue, checkout and final lookup. If checkout or the
status read fails, the check warns and leaves the selector alone. In that
case there is no four-minute bound on queue time.

Use **Re-run failed jobs** to retry on hosted capacity. The selector keeps
its matrix identity across attempts so the other group's successful child
can be reused. The check never dispatches or authorizes a worker.

## Worker placement

For an eligible PR to `main` or `4.2-dev`, the entry workflow checks that the
four S3 test files used with site credentials match the PR's common ancestor
with the protected target branch. A PR that inherits those files stays eligible
as the target advances. Changes to the fixture in the PR, missing files, or
incomplete GitHub metadata send that PR to Shanghai's legacy Coverage job.
The preflight logs the reason. Workers require the S3 tests to pass before
publishing coverage.

The protected PR workflow authorizes the exact head before choosing a
runner. Its control runner reads ARC state for both
groups under one 15-second budget. When it sees two spare online runners,
both groups request the shared CS label. At the first dispatch, the selector
refreshes any preflight decision older than three minutes. This includes time
spent reading the worker revision and checking the parent.
Each group has its own reservation, so it can move independently if another
run takes the observed capacity. This costs one selector runner and one initial
child dispatch per group. A failed-job rerun rechecks the live PR and confirms the group's
previously granted workers have finished. It takes a fresh capacity snapshot
before dispatching its first reservation.

Preflight and selectors prepare `kubectl` only on the first capacity read
that needs a kubeconfig. A fresh preflight decision can avoid setup on the
selector entirely. If the client is missing, the reader allows up to 20
seconds to extract a pinned, checksum-verified client in runner temp.
Setup failure skips kubeconfig sites, keeps direct API reads available and
uses the existing incomplete-inventory placement rules.

For fewer than two spare runners, preflight checks CPU, memory, the node's
allocatable Pod count and space for a complete DirectPV work volume. Pending ARC replicas consume slots.
The two ARC set lists can be read concurrently. The online read gets a
250-millisecond head start over the cold scan. Node and Pod reads overlap
the single storage inventory for each site. Once two sites have
cold offers, other sites can still report idle runners during the first
six seconds of the snapshot. The collector keeps
completed node offers when another node times out. When a successful node list
shows a pool's host has been removed, that host has no cold slots. ARC must
also confirm its remaining registered runners before the pool can count as
exhausted. An incomplete inventory
can route work to verified CS pools. Unmatched groups use the shared CS label.
When complete inventory shows one CS slot for two waiting groups, group 0
takes CS and group 1 can use Shanghai. The last waiting group prefers any
verified CS slot and can use Shanghai when all CS pools are exhausted.
Only when these two outcomes differ does the selector read its sibling's
control steps in the same parent attempt. An active reservation means the
sibling is still selecting; a completed reservation or started wait means it
has finished selecting. Missing peer metadata favors CS.

While a job waits for a runner, its selector checks capacity after three
minutes for an exact pool or five minutes for the shared label. Initial placement
and recovery divide eligible slots between the two groups, preferring
separate sites at the same readiness. The plan includes each group's current
pool during its first five minutes. Groups already queued at their selected
sites keep their reservations. After that window a group with no startup
progress can take a different CS offer even while its sibling is waiting.
If an exact reservation stalls after keeping its place, the selector can try
the remaining CS slot while the pool last selected for the other group shows
startup progress. Startup at an unrelated pool leaves the overflow rule intact.
With one idle runner and one cold slot, two waiting groups can use both and a
group running alone takes the idle runner.

An exact reservation gets up to five minutes from dispatch if its unbound
demand fits or a healthy bound runner is registering. Cordoning a healthy
node or adding a `NoSchedule` taint leaves its bound runner time to register.
An unhealthy node or an untolerated `NoExecute` taint ends that protection.
Further requests for the remaining disk cannot revoke that bound runner's
startup window. After moving from an exact CS pool, a replacement with
startup demand that still fits gets up to 30 minutes from its own dispatch
before another verified cold pool can take over.
A pod in container or init-container backoff still occupies CPU, memory
and a runner slot. It cannot justify waiting for registration. A ready
alternative can take over at any check. When the current pool is full or
its runner is in backoff, a previously tried cold pool with fresh capacity
can take over. A renewed CS shortage also allows a return to Shanghai.
Capacity is rechecked every five minutes while the group can still move.
After 30 minutes on one reservation, GitHub assignment polls slow to once
a minute, with a final read just before expiry. When a worker ends before
admission, other CS pools get first choice. Fresh capacity on the released
pool can serve any remaining group. Each group can try up to four placements,
including its first. After the fourth, it waits for assignment without further
capacity reads. A live reservation with no verified alternative keeps its
queue position for the remainder of the 84-minute selection budget. Selection
and waiting for the UT result share the selector job's six-hour limit.

The selector checks assignment immediately before withdrawal. If GitHub rejects
cancellation with a rate limit or a metadata read outlasts the 15-second offer,
the selector rechecks capacity before giving up the queue position. Repeated
definite rejections leave the reservation live. A handoff waits up to five
minutes for GitHub to confirm termination. If the offer expires, the selector
considers all eligible pools again, including the pool it just released.
When GitHub confirms it rejected a dispatch, the selector waits through the
cooldown and selects from current capacity. It checks the parent immediately
before submission and refreshes the placement if that check outlasted the
offer. If both offers expire during parent checks, it enters the shared CS
queue. A rejected dispatch keeps the same group, revision and grant key. Only
accepted placements count toward the four-placement limit.
Queue checkpoints count from dispatch acknowledgement, including time spent
waiting for GitHub to allow the first metadata read. An ambiguous dispatch
response stops selection. Cleanup observes
any outstanding cooldown. Exactly one grant authorizes a worker to check out
PR code. The parent collects that worker's profile and merges both groups.

GitHub can report the parent run as queued while a group selector is running,
and its job metadata may lag behind execution. The running selector validates
the parent attempt and uses its own execution as evidence of liveness. A worker
can wait for its exact grant while selector metadata is incomplete. Before
loading PR code, it still requires the grant, current PR authorization and a
live selector with its wait step indexed. The live PR and parent are checked
again after any metadata wait or API cooldown. When a successful selector
read lacks the required evidence, each backed-off retry also checks the PR so
an obsolete worker can exit; retries remain within the existing 19-minute
worker admission budget.
Persistent non-throttling read failures have a 90-second retry window after
the first failure, subject to the existing in-flight HTTP deadlines. A completed,
skipped grant or wait step stops the worker immediately. Admission fails
closed if the evidence remains unavailable.

## Capacity credentials and diagnostics

Set each `CS_COVERAGE_CAPACITY_KUBECONFIG_<SITE>` in the `ci` environment
to the approved read-only kubeconfig for JED, MTY, MNL2 or RUH. The
active context requires HTTPS and a static token or an inline client
certificate and key. Kubectl parses the config offline. Auth plugins,
file references, proxies and disabled TLS checks are rejected.
`CS_COVERAGE_CAPACITY_READ` also supports JSON entries with `server`,
`token` and an optional `ca_pem` for sites without a kubeconfig.

The credential needs list access to nodes, pods, storage classes,
DirectPV drives and ARC autoscaling runner sets, ephemeral runner sets
and ephemeral runners in `cicd`. Use the exact read-only identity to
verify these grants and confirm that Secret access and mutating verbs
are denied. The placement output carries group labels and a snapshot timestamp.
Only authorized preflight and recovery steps receive these credentials.

Run `python3 -m scripts.coverage_cs_capacity` to inspect the same
capacity data. It writes aggregate JSON to stdout and reports
unavailable sites on stderr.

## Coverage test deadlines

Both Coverage routes bound the entire test phase to 60 minutes. The supervisor
also stops the group when one running Go package has no test lifecycle event
for 20 minutes. Starting, finishing, pausing, or resuming a test counts as an
event; log output alone does not. The timeout report identifies the package
and its last observed event before the process group is stopped.

The inactivity deadline is per package, not per test: progress by another
test in the same package can postpone it. The overall deadline remains the
final bound. The Go package timeout uses that same overall budget as a
backstop. These deadlines do not reduce cluster admission waits or change
the test and coverage scope.
