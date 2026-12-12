"""Read bounded, non-secret CS placement offers using a dedicated read-only identity."""

import base64
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, wait as wait_for_reads
from contextlib import ExitStack, suppress
import hashlib
import http.client
import json
import multiprocessing
from multiprocessing.connection import wait
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
from threading import Thread
import time
import urllib.request
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from urllib.parse import urlencode, urlsplit

SITES = ("mty", "jed", "mnl2", "ruh")
POOLS = frozenset(f"cs-{site}-nc-n{node}-pr-v1" for site in SITES
                  for node in range(3) if (site, node) != ("mty", 2))
LABEL = "cs-node-cache-7c14g"
SHANGHAI = "amd64-mo-shanghai-ut-safe"
WORK_CLASS = "directpv-min-io-ephemeral"
GIB = 1024 ** 3
MAX_BUCKET = 128
MAX_PAGE_BYTES = 8 * 1024 * 1024
SNAPSHOT_SECONDS = 15
KUBE_READ_SECONDS = 6
IDLE_HEAD_START_SECONDS = 0.25
OFFER_RETURN_SECONDS = 0.25  # Leave time for the site to publish partial results.
MAX_KUBECONFIG_BYTES = 64 * 1024
KUBECONFIG_PARSE_SECONDS = 5
ARC_API = "actions.github.com/v1alpha1"
ARC_NAMESPACE = "cicd"
ARC_PATH = f"/apis/{ARC_API}/namespaces/{ARC_NAMESPACE}"
ARS_PATH = f"{ARC_PATH}/autoscalingrunnersets"
ERS_PATH = f"{ARC_PATH}/ephemeralrunnersets"
RUNNERS_PATH = f"{ARC_PATH}/ephemeralrunners"
DRIVES_PATH = "/apis/directpv.min.io/v1beta1/directpvdrives"
CLASSES_PATH = "/apis/storage.k8s.io/v1/storageclasses"
NODES_PATH = "/api/v1/nodes"
PODS_PATH = "/api/v1/pods"
QUANTITIES = {"": 1, "n": Decimal("1e-9"), "u": Decimal("1e-6"), "m": Decimal("1e-3")}
QUANTITIES.update({s: 1000 ** i for i, s in enumerate("kMGTPE", 1)})
QUANTITIES.update({s + "i": 1024 ** i for i, s in enumerate("KMGTPE", 1)})
READ_ERRORS = (ValueError, TypeError, KeyError, AttributeError, ArithmeticError,
               OSError, http.client.HTTPException)


def amount(raw):
    """Supported Kubernetes resource quantities; unknown formats make the offer unavailable."""
    match = re.fullmatch(r"([0-9]{1,20}(?:\.[0-9]{1,12})?)(n|u|m|k|[MGTPE]|[KMGTPE]i)?", raw)
    if not match:
        raise ValueError("unrecognized resource quantity")
    return Decimal(match[1]) * QUANTITIES[match[2] or ""]


def pod_request(spec, resource):
    """Account for regular containers, restartable inits, init peaks and overhead."""
    def request(container):
        return amount(container.get("resources", {}).get("requests", {}).get(resource, "0"))

    sidecars = init_peak = Decimal(0)
    for container in spec.get("initContainers", []):
        req = request(container)
        init_peak = max(init_peak, sidecars + req)
        if container.get("restartPolicy") == "Always":
            sidecars += req
    workload = sum(request(c) for c in spec["containers"]) + sidecars
    pod_level = amount(spec.get("resources", {}).get("requests", {}).get(resource, "0"))
    overhead = amount(spec.get("overhead", {}).get(resource, "0"))
    factor = 1000 if resource == "cpu" else 1
    return int(((max(workload, init_peak, pod_level) + overhead) * factor).to_integral_value(
        rounding=ROUND_CEILING))


def tolerates(taint, toleration):
    if toleration.get("effect", "") not in ("", taint["effect"]):
        return False
    operator = toleration.get("operator", "Equal")
    if operator == "Exists":
        return toleration.get("key", "") in ("", taint["key"])
    return (operator == "Equal" and toleration.get("key") == taint["key"]
            and toleration.get("value", "") == taint.get("value", ""))


def node_availability(node, template):
    """Return eligibility for a new pod and for registration of an already bound pod."""
    conditions = {c["type"]: c["status"] for c in node["status"]["conditions"]}
    labels = node["metadata"]["labels"]
    pressures = ("MemoryPressure", "DiskPressure", "PIDPressure")
    untolerated = {taint["effect"] for taint in node["spec"].get("taints", [])
                   if taint["effect"] in ("NoSchedule", "NoExecute")
                   and not any(tolerates(taint, t) for t in template.get("tolerations", []))}
    if (node["metadata"].get("deletionTimestamp") or conditions.get("Ready") == "False" or "NoExecute" in untolerated
            or any(conditions.get(k) == "True" for k in (*pressures, "NetworkUnavailable"))):
        return False, False
    healthy = (conditions.get("Ready") == "True" and all(conditions.get(k) == "False" for k in pressures)
               and conditions.get("NetworkUnavailable", "False") == "False")
    if (node["spec"].get("unschedulable", False) or "NoSchedule" in untolerated
            or any(labels.get(k) != v for k, v in template["nodeSelector"].items())):
        return False, healthy
    # These constraints need the Kubernetes scheduler to evaluate a new pod.
    if (not healthy or any(affinity.get("requiredDuringSchedulingIgnoredDuringExecution")
                           for affinity in template.get("affinity", {}).values())
            or any(r.get("whenUnsatisfiable") == "DoNotSchedule" for r in template.get("topologySpreadConstraints", []))):
        return None, healthy
    return True, True


def runner_set(ars, ephemeral_sets):
    """Use the listener's desired replicas from the current, owned runner set."""
    owner = ars["metadata"]
    owned = [r for r in ephemeral_sets if any(
        ref.get("controller") is True and ref["kind"] == "AutoscalingRunnerSet"
        and ref["apiVersion"] == ARC_API and ref["uid"] == owner["uid"] and ref["name"] == owner["name"]
        for ref in r["metadata"].get("ownerReferences", []))]
    if len(owned) == 1 and not owned[0]["metadata"].get("deletionTimestamp"):
        return owned[0]
    return None


def active_coverage_set(ars, ephemeral_sets):
    metadata, spec, status = ars["metadata"], ars["spec"], ars["status"]
    pool = metadata["name"]
    if (spec.get("runnerScaleSetName") != pool or LABEL not in spec.get("runnerScaleSetLabels", [])
            or metadata.get("deletionTimestamp") or not metadata.get("annotations", {}).get("runner-scale-set-id")
            or status.get("observedGeneration", metadata.get("generation")) != metadata.get("generation")
            or status.get("phase") != "Running"):
        return None
    return runner_set(ars, ephemeral_sets)


def has_job(state):
    return bool(state.get("jobId") or state.get("jobRequestId"))


def online(state):
    # ARC 0.15 uses Pending for registered runners until a job is assigned.
    return state.get("ready") is True and state.get("phase") in ("Pending", "Running")


def spare_online_runners(ars, active_set, registered, busy):
    # The desired count includes warm replicas and jobs already assigned
    # by ARC. Newly registered runners for those jobs do not fill our gap.
    desired = active_set["spec"].get("replicas", 0)
    minimum, maximum = ars["spec"].get("minRunners", 0), ars["spec"].get("maxRunners")
    if (type(desired) is not int or desired < 0 or type(minimum) is not int or minimum < 0
            or (maximum is not None and (type(maximum) is not int or maximum < 0))):
        return None
    spare = max(0, registered - max(desired - minimum, busy))
    # A capped desired count can conceal more assignments. A zero even at
    # the lower bound of demand is still a verified zero.
    if spare and maximum is not None and desired >= maximum:
        return None
    return spare


def read_online_runners(pools, get_items):
    try:
        runners = get_items(RUNNERS_PATH, {})
        registered, busy = Counter(), Counter()
        for runner in runners:
            state = runner.get("status", {})
            if runner["metadata"].get("deletionTimestamp") or not online(state):
                continue
            for ref in runner["metadata"].get("ownerReferences", []):
                if (ref.get("controller") is True and ref.get("kind") == "EphemeralRunnerSet"
                        and ref.get("apiVersion") == ARC_API and ref.get("uid")):
                    uid = ref["uid"]
                    registered[uid] += 1
                    busy[uid] += has_job(state)
                    break
    except READ_ERRORS:
        return {}
    return {
        ars["metadata"]["name"]: (spare_online_runners(ars, active_set, registered[uid], busy[uid]), registered[uid])
        for ars, active_set in pools if (uid := active_set["metadata"].get("uid"))
    }


def startup_blocked(pod):
    """A bound pod can occupy a slot after its runner has stopped making progress."""
    status = pod["status"]
    for key in ("initContainerStatuses", "containerStatuses"):
        for container in status.get(key, ()):
            state = container.get("state", {})
            reason = state.get("waiting", {}).get("reason")
            if reason and reason not in ("ContainerCreating", "PodInitializing"):
                return True
            ended = state.get("terminated")
            if ended is not None and (container.get("name") == "runner" or ended.get("exitCode", 0) != 0):
                return True
    return status["phase"] == "Unknown"


def pool_offer(ars, node, drives, active_pods, active_set):
    pool, spec = ars["metadata"]["name"], ars["spec"]
    host = node["metadata"]["name"]
    template = spec["template"]["spec"]
    schedulable, healthy = node_availability(node, template)
    replicas = active_set["spec"].get("replicas", 0)  # Zero is omitted by ARC.
    limit = spec.get("maxRunners")
    if type(replicas) is not int or replicas < 0 or (limit is not None and (type(limit) is not int or limit < 0)):
        return None
    work, = [v["ephemeral"]["volumeClaimTemplate"]["spec"] for v in template["volumes"]
             if v["name"] == "work"]
    if work.get("storageClassName") != WORK_CLASS:
        return None
    work_size = amount(work["resources"]["requests"]["storage"])
    cpu, mem = (pod_request(template, key) for key in ("cpu", "memory"))
    if work_size < 80 * GIB or cpu < 7000 or mem < 12 * GIB:
        return None
    # Bound pods already consume resources. Only unbound desired replicas
    # claim new slots, and their demand cannot be reused as online slots.
    prefix = active_set["metadata"]["name"] + "-runner-"
    bound = blocked = 0
    for pod in active_pods:
        meta = pod["metadata"]
        if (meta["namespace"] == ARC_NAMESPACE and meta["name"].startswith(prefix) and not meta.get("deletionTimestamp")
                and meta.get("labels", {}).get("actions-ephemeral-runner") == "True"):
            bound += 1
            blocked += startup_blocked(pod)
    row = {"pool": pool, "slots": 0, "pending": min(MAX_BUCKET, max(0, replicas - bound))}
    if blocked and replicas > bound - blocked:
        row["startup_blocked"] = True
    possible_idle = spare_online_runners(ars, active_set, bound, 0)
    registering = min(replicas, bound - blocked) if healthy else 0
    if schedulable is None:
        row["unverified"] = True
    if not schedulable:
        return row, possible_idle, registering
    alloc = node["status"]["allocatable"]
    free_cpu = int(amount(alloc["cpu"]) * 1000) - sum(pod_request(p["spec"], "cpu") for p in active_pods)
    free_mem = int(amount(alloc["memory"])) - sum(pod_request(p["spec"], "memory") for p in active_pods)
    free_pods = int(alloc["pods"]) - len(active_pods)
    # Never add fractions across drives: the whole PVC must fit one eligible drive.
    disk_slots = 0
    for drive in drives:
        metadata, capacity = drive["metadata"], drive["status"]
        labels = metadata["labels"]
        if (labels.get("directpv.min.io/node") != host or labels.get("directpv.min.io/tier") != "ephemeral"
                or capacity.get("status") != "Ready" or metadata.get("deletionTimestamp")
                or drive.get("spec", {}).get("unschedulable")):
            continue
        free = capacity["freeCapacity"]
        if type(free) is not int or free < 0:
            raise ValueError("invalid work-disk capacity")
        disk_slots += int(free // work_size)
    slots = max(0, min(free_cpu // cpu, free_mem // mem, free_pods, disk_slots, MAX_BUCKET))
    if limit is not None:
        slots = min(slots, max(0, limit - bound))
    row["slots"] = slots
    if not blocked and 0 < row["pending"] <= slots:
        row["provisioning"] = True
    return row, possible_idle, registering


def eligible_work_drives(get_items):
    storage_class, = [c for c in get_items(CLASSES_PATH, {"fieldSelector": f"metadata.name={WORK_CLASS}"})
                      if c["metadata"]["name"] == WORK_CLASS]
    if (storage_class["provisioner"] != "directpv-min-io"
            or storage_class["parameters"].get("directpv.min.io/tier") != "ephemeral"
            or storage_class["volumeBindingMode"] != "WaitForFirstConsumer"):
        raise ValueError("unsupported Coverage work storage class")
    drives = get_items(DRIVES_PATH, {"labelSelector": "directpv.min.io/tier=ephemeral"})
    if terms := storage_class.get("allowedTopologies"):
        drives = [d for d in drives if any(
            all(d["status"].get("topology", {}).get(req["key"]) in req["values"]
                for req in term["matchLabelExpressions"])
            for term in terms)]
    return drives


def cold_offer(ars, active_set, node, drive_read, get_items):
    host = node["metadata"]["name"]
    pods = get_items(PODS_PATH, {"fieldSelector": f"spec.nodeName={host},status.phase!=Succeeded,status.phase!=Failed"})
    active = [p for p in pods if p["spec"].get("nodeName") == host
              and p["status"]["phase"] not in ("Succeeded", "Failed")]
    return pool_offer(ars, node, drive_read.result(), active, active_set)


def cold_capacity(pools, get_items, deadline):
    # All nodes share the same storage inventory. Read it alongside nodes and bound pods.
    drive_read = start_read(eligible_work_drives, get_items)
    nodes = get_items(NODES_PATH, {})
    offers, rows = [], []
    for ars, active_set in pools:
        pool = ars["metadata"]["name"]
        host = f"mo-standard-{pool.split('-')[3][1:]}"
        template = ars["spec"]["template"]["spec"]
        node_name = template.get("nodeName")
        pinned = (template.get("nodeSelector", {}).get("kubernetes.io/hostname") == host
                  and (not node_name or node_name == host))
        # The scheduler uses the hostname label, but the worker checks the actual cache node name.
        matches = [n for n in nodes
                   if host in (n["metadata"]["name"], n["metadata"].get("labels", {}).get("kubernetes.io/hostname"))
                   and (not node_name or n["metadata"]["name"] == node_name)]
        if pinned and len(matches) == 1 and matches[0]["metadata"]["name"] == host:
            offers.append(start_read(cold_offer, ars, active_set, matches[0], drive_read, get_items))
        else:
            row = {"pool": pool, "slots": 0, "pending": 0}
            if not pinned or matches:
                row["unverified"] = True
            rows.append((row, None, 0))  # ARC may still have registered runners.

    # A failed or streaming node must not discard offers from its peers.
    done, _ = wait_for_reads(offers, timeout=max(0, deadline - time.monotonic()))
    for offer in offers:
        if offer in done:
            with suppress(*READ_ERRORS):
                if row := offer.result():
                    rows.append(row)
    return rows


def start_read(read, *args):
    result = Future()

    def run():
        try:
            result.set_result(read(*args))
        except Exception as error:
            result.set_exception(error)

    # The site subprocess owns these reads. Parent cancellation can stop
    # a blocked read even when the HTTP connection keeps streaming.
    Thread(target=run, daemon=True).start()
    return result


def two_idle_runners(idle, exclude=()):
    return sum(slots for pool, slots in idle.items() if pool not in exclude) >= 2


def collect_site(site, get_items, report_idle=None, *, deadline=None, exclude=()):
    """Return aggregate slots only; do not carry Kubernetes objects into Actions outputs."""
    sets_read = start_read(get_items, ERS_PATH, {})
    scales = [ars for ars in get_items(ARS_PATH, {})
              if ars["metadata"]["name"] in POOLS and ars["metadata"]["name"].startswith(f"cs-{site}-")]
    ephemeral_sets = sets_read.result()
    pools = [(ars, active_set) for ars in scales if (active_set := active_coverage_set(ars, ephemeral_sets))]
    if not pools:
        return []

    if deadline is None:
        deadline = time.monotonic() + SNAPSHOT_SECONDS - OFFER_RETURN_SECONDS
    idle_read = cold_read = None
    if any(pool["spec"].get("replicas") for _, pool in pools):
        idle_deadline = min(deadline, time.monotonic() + KUBE_READ_SECONDS)
        idle_read = start_read(read_online_runners, pools, get_items)
        if report_idle is not None:
            wait_for_reads([idle_read], timeout=IDLE_HEAD_START_SECONDS)
        if not idle_read.done():
            cold_read = start_read(cold_capacity, pools, get_items, deadline)
            wait_for_reads([idle_read, cold_read], return_when=FIRST_COMPLETED)
            if not idle_read.done():
                rows = [] if cold_read.exception() else cold_read.result()
                wait_until = deadline
                if (any(net_slots(row) for row, _, _ in rows if row["pool"] not in exclude)
                        and not any(registering for row, _, registering in rows if row["pool"] in exclude)):
                    # Cold offers can be used once ARC has had one request window.
                    wait_until = idle_deadline
                wait_for_reads([idle_read], timeout=max(0, wait_until - time.monotonic()))
        if report_idle is not None and idle_read.done():
            idle = {pool: slots for pool, (slots, _) in idle_read.result().items() if slots}
            if idle:
                report_idle(idle)
                if two_idle_runners(idle, exclude):
                    return []

    rows = cold_read.result() if cold_read is not None else cold_capacity(pools, get_items, deadline)
    if idle_read is None and any(possible_idle is None for _, possible_idle, _ in rows):
        idle_read = start_read(read_online_runners, pools, get_items)
        wait_for_reads([idle_read], timeout=max(0, min(KUBE_READ_SECONDS, deadline - time.monotonic())))
    online_runners = idle_read.result() if idle_read is not None and idle_read.done() else {}
    for row, possible_idle, registering in rows:
        spare, registered = online_runners.get(row["pool"], (0 if possible_idle == 0 else None, None))
        if spare:
            row["idle"] = spare
        elif spare is None:
            row["unverified"] = True
        # A healthy bound pod already has its resources, even when another replica cannot fit.
        if registered is not None and registered < registering:
            row["provisioning"] = True
    return [row for row, _, _ in rows]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # Do not send bearer credentials to a redirected host.


def https_origin(base):
    origin = urlsplit(base)
    if (origin.scheme != "https" or not origin.hostname or origin.username or origin.password
            or origin.path not in ("", "/") or origin.query or origin.fragment or re.search(r"\s", base)):
        raise ValueError("invalid read-only capacity connection")
    return base.rstrip("/")


def bearer_token(token):
    if not isinstance(token, str) or not token or re.search(r"\s", token):
        raise ValueError("invalid capacity bearer token")
    return token


def kubeconfig_connection(raw, directory):
    if not isinstance(raw, str) or not raw or len(raw.encode()) > MAX_KUBECONFIG_BYTES:
        raise ValueError("invalid capacity kubeconfig")
    try:
        normalized = subprocess.run(
            ["kubectl", "config", "view", "--kubeconfig", "/dev/stdin", "--raw", "--minify", "-o", "json"],
            input=raw.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
            cwd=directory, env={"PATH": os.environ.get("PATH", os.defpath), "KUBERC": "off"},
            timeout=KUBECONFIG_PARSE_SECONDS,
        ).stdout
    except subprocess.SubprocessError:
        raise ValueError("capacity kubeconfig parsing failed") from None
    config = json.loads(normalized)
    cluster, = config["clusters"]
    context, = config["contexts"]
    user, = config["users"]
    if (config.get("apiVersion") != "v1" or config.get("kind") != "Config"
            or config["current-context"] != context["name"]
            or context["context"]["cluster"] != cluster["name"]
            or context["context"]["user"] != user["name"]):
        raise ValueError("invalid capacity kubeconfig context")
    tls, identity = cluster["cluster"], user["user"]
    if set(tls) - {"server", "certificate-authority-data"}:
        raise ValueError("unsupported capacity transport options")
    base = https_origin(tls["server"])
    ca = tls.get("certificate-authority-data")
    ctx = ssl.create_default_context(cadata=base64.b64decode(ca, validate=True).decode("ascii") if ca else None)
    if set(identity) == {"token"}:
        return base, ctx, bearer_token(identity["token"])
    if set(identity) != {"client-certificate-data", "client-key-data"}:
        raise ValueError("unsupported capacity authentication")
    with tempfile.NamedTemporaryFile(dir=directory) as cert, tempfile.NamedTemporaryFile(dir=directory) as key:
        for target, name in ((cert, "client-certificate-data"), (key, "client-key-data")):
            target.write(base64.b64decode(identity[name], validate=True))
            target.flush()
        ctx.load_cert_chain(cert.name, key.name)
    return base, ctx, None


def kube_reader(config):
    deadline = time.monotonic() + SNAPSHOT_SECONDS
    if "kubeconfig" in config:
        base, ctx, token = kubeconfig_connection(config["kubeconfig"], config["directory"])
    else:
        base, token = https_origin(config["server"]), bearer_token(config["token"])
        ctx = ssl.create_default_context(cadata=config.get("ca_pem"))
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    def get_items(path, filters):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                             urllib.request.HTTPSHandler(context=ctx), NoRedirect())
        items, cursor = [], None
        for _ in range(8):
            query = dict(filters, limit=250)
            if cursor:
                query["continue"] = cursor
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("capacity read budget exhausted")
            req = urllib.request.Request(base + path + "?" + urlencode(query), headers=headers)
            with opener.open(req, timeout=min(KUBE_READ_SECONDS, remaining)) as response:
                raw = response.read(MAX_PAGE_BYTES + 1)
            if len(raw) > MAX_PAGE_BYTES:
                raise ValueError("capacity response exceeds page limit")
            page = json.loads(raw)
            items.extend(page["items"])
            cursor = page["metadata"].get("continue")
            if not cursor:
                return items
        raise ValueError("incomplete capacity inventory")

    return get_items


def send_site_offer(site, config, reader, directory, placement, exclude, deadline, result):
    os.setsid()
    if "kubeconfig" in config:
        config = {**config, "directory": directory}
    with result:
        try:
            rows = collect_site(site, reader(config), result.send if placement else None,
                                deadline=deadline, exclude=exclude)
        except READ_ERRORS:
            # Connection errors can include endpoints and headers. Return no details.
            rows = None
        result.send(rows)


def stop_site(process):
    if process.is_alive():
        # The parser inherits the worker's session. If the worker has barely
        # started, kill it directly and check once more for a new session.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
    process.join()
    process.close()


def net_slots(row):
    return max(0, row["slots"] - row["pending"]) + row.get("idle", 0)


def snapshot(configs, reader=kube_reader, *, placement=False, exclude=()):
    receipt = {"captured_at": int(time.time()), "pools": []}
    sites = [site for site in SITES if site in configs]
    if not sites:
        return receipt
    started = time.monotonic()
    deadline = started + SNAPSHOT_SECONDS
    wait_until = deadline
    ctx = multiprocessing.get_context("spawn")
    completed = {}
    held_sites = {label.split("-")[1] for label in exclude if label in POOLS}
    with tempfile.TemporaryDirectory(prefix="cs-capacity-") as directory, ExitStack() as cleanup:
        pending = {}
        for site in sites:
            receiver, sender = ctx.Pipe(duplex=False)
            cleanup.enter_context(receiver)
            with sender:
                process = ctx.Process(target=send_site_offer,
                                      args=(site, configs[site], reader, directory, placement, exclude,
                                            deadline - OFFER_RETURN_SECONDS, sender))
                process.start()
            cleanup.callback(stop_site, process)
            pending[receiver] = site
        while pending:
            ready = wait(pending, timeout=max(0, wait_until - time.monotonic()))
            if not ready:
                break
            for receiver in ready:
                try:
                    message = receiver.recv()
                except EOFError:
                    pending.pop(receiver)
                    continue
                if isinstance(message, dict):
                    idle = receipt.setdefault("idle_pools", {})
                    idle.update(message)
                    if two_idle_runners(idle, exclude):
                        return receipt
                else:
                    site = pending.pop(receiver)
                    if message is not None:
                        completed[site] = message
            # Two cold sites suffice for placement. Give slower online reads
            # one request window from snapshot start before using those offers.
            if (placement and held_sites.isdisjoint(pending.values())
                    and sum(any(net_slots(row) for row in rows if row["pool"] not in exclude)
                            for rows in completed.values()) >= 2):
                wait_until = min(deadline, started + KUBE_READ_SECONDS)
    for site in sites:
        if site in completed:
            receipt["pools"].extend(completed[site])
        elif site not in pending.values():
            print(f"Capacity unavailable for {site.upper()}.", file=sys.stderr, flush=True)
    if pending and time.monotonic() >= deadline:
        print("Capacity collection reached its shared budget.", file=sys.stderr, flush=True)
    return receipt


def ranked_pools(receipt, run_id, attempted=(), *, ended=False, keep_current=False):
    idle = receipt.get("idle_pools", {})
    rows = {row["pool"]: row for row in receipt["pools"]}
    available = {pool: net_slots(row) for pool, row in rows.items() if pool in POOLS}
    for pool, slots in idle.items():
        available[pool] = max(slots, available.get(pool, 0))
    ready = {p: max(idle.get(p, 0), rows.get(p, {}).get("idle", 0)) for p in available}
    current = attempted[-1] if attempted else None
    held = rows.get(current, {})
    if not ended and held.get("startup_blocked") and not held.get("provisioning") and not ready.get(current):
        # Room for another pod cannot restart the runner ARC already created for this queue.
        available[current] = 0

    def priority(pool):
        return (not ready[pool], pool != current and pool in attempted, -available[pool],
                hashlib.sha256(f"{run_id}:{pool}".encode()).digest())

    candidates = {p for p, count in available.items() if count and (p != current or keep_current)}
    if not ended and (not held or held.get("unverified") or (keep_current and available.get(current))):
        candidates.difference_update(p for p in attempted[:-1] if p != current and not ready.get(p))
    return sorted(candidates, key=priority), available, ready


def complete_cs_capacity(receipt):
    rows = receipt["pools"]
    return {row["pool"] for row in rows} == POOLS and not any(row.get("unverified") for row in rows)


def pool_pair(ranked, available, ready):
    """Spend one slot per group. Both selectors use the same ordering for common offers."""
    if not ranked:
        return None, None
    first = ranked[0]
    remaining = (pool for pool in ranked if pool != first or available[first] >= 2)

    def second_priority(pool):
        idle_left = ready[pool] - (pool == first)
        return (idle_left <= 0, pool.split("-")[1] == first.split("-")[1], pool == first)

    return first, min(remaining, key=second_priority, default=None)


def placement_options(receipt, run_id, attempted=(), *, ended=False, starting=False, keep_current=False, peer_pool=None):
    """For each group, return its target when both groups need a runner and when it is alone."""
    if not attempted and two_idle_runners(receipt.get("idle_pools", {})):
        return [(LABEL, LABEL)] * 2
    ranked, available, ready = ranked_pools(receipt, run_id, attempted, ended=ended, keep_current=keep_current)
    if starting:
        # Only an idle runner can take over during a protected startup.
        ranked = [p for p in ranked if ready[p]]
    first, second = pool_pair(ranked, ready if starting else available, ready)
    current = attempted[-1] if attempted else None
    if ended and second is None and available.get(current):
        # Use a released pool only for demand that other pools cannot serve.
        first, second = pool_pair([*ranked, current], available, ready)
    fallback = None
    if current is None:
        fallback = SHANGHAI if complete_cs_capacity(receipt) else LABEL
        together = (first or LABEL, second or fallback)
    else:
        # Only observed startup can reserve a lone alternative for the sibling.
        together = (first, second if starting else second or first)
        slots = sum(available.values())
        # A fresh offer can serve a stalled group while the peer's last planned
        # pool starts. Startup at an unrelated pool does not change overflow.
        try_spare = (first and not (ended or keep_current) and peer_pool in POOLS
                     and peer_pool not in (current, first)
                     and any(r["pool"] == peer_pool and r.get("provisioning") for r in receipt["pools"]))
        if not starting and not try_spare and slots < 2 and complete_cs_capacity(receipt):
            together = (first, SHANGHAI)
            if not slots:
                fallback = SHANGHAI

    def alone(target):
        # Any spare online runner can serve a lone group. On a tie keep the joint target.
        return min(ranked, key=lambda p: (not ready[p], p != target), default=first or fallback)

    def move(target):
        return None if target == current and not ended else target

    return [(move(target), move(alone(target))) for target in together]


def placement_labels(receipt, run_id):
    return [target for target, _ in placement_options(receipt, run_id)]


def capacity_configs(environment):
    raw = environment.get("CS_COVERAGE_CAPACITY_READ")
    try:
        configs = json.loads(raw) if raw else {}
        if not isinstance(configs, dict) or not configs.keys() <= set(SITES):
            raise ValueError("invalid capacity configuration")
    except ValueError:
        configs = {}
    for site in SITES:
        if raw_config := environment.get(f"CS_COVERAGE_CAPACITY_KUBECONFIG_{site.upper()}"):
            configs[site] = {"kubeconfig": raw_config}
    return {site: config for site, config in configs.items() if isinstance(config, dict)}


def placement_configs():
    """Prepare the optional capacity reader once, only when placement needs it."""
    configs = capacity_configs(os.environ)
    if not any("kubeconfig" in c for c in configs.values()) or shutil.which("kubectl"):
        return configs
    # Only the two trusted placement entrypoints can install a client. The
    # installer needs neither the Actions token nor any capacity credentials.
    path = os.environ.get("PATH", os.defpath)
    try:
        installed = subprocess.run(
            ["/bin/bash", Path(__file__).with_name("coverage_prepare_kubectl.sh")],
            env={"PATH": path, "RUNNER_TEMP": os.environ.get("RUNNER_TEMP", "")},
            check=True, stdout=subprocess.PIPE, text=True, timeout=20,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        print("::warning::Could not prepare kubectl. Skipping kubeconfig capacity reads.", file=sys.stderr)
        return {site: c for site, c in configs.items() if "kubeconfig" not in c}
    os.environ["PATH"] = installed + os.pathsep + path
    return configs


def main():
    choose = sys.argv[1:] == ["--placement"]
    configs = placement_configs() if choose else capacity_configs(os.environ)
    data = snapshot(configs, placement=choose)
    if choose:
        labels = placement_labels(data, os.environ["GITHUB_RUN_ID"])
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("runner_labels=" + json.dumps(labels, separators=(",", ":")), file=output)
            print(f"captured_at={data.get('captured_at', 0)}", file=output)
        if two_idle_runners(data.get("idle_pools", {})):
            print("Two online CS runners are idle. Using the shared queue.")
        else:
            print(f"Observed {len(data['pools'])} of {len(POOLS)} approved CS pools.")
        print("Coverage runner labels: " + ", ".join(labels))
    else:
        print(json.dumps(data, separators=(",", ":")))


def terminate(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    main()
