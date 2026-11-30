import io
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

from scripts import coverage_cs_capacity as cap


PROFILE = "matrixone.cloud/profile"


def site_reader(site, free, *, replicas=0, limit=None, minimum=0, runner_states=(),
                runner_bound=0, pod_statuses=(), pod_cpu="0", pod_mem="0", ready=True, cordoned=False, taints=(), node_id=1):
    name = f"cs-{site}-nc-n{node_id}-pr-v1"
    host = f"mo-standard-{node_id}"
    node = {"metadata": {"name": host, "labels": {"kubernetes.io/hostname": host, PROFILE: "cn.cloudsigma"}},
            "spec": {"taints": list(taints), "unschedulable": cordoned},
            "status": {"conditions": [{"type": k, "status": v} for k, v in
                                      {"Ready": "Unknown" if ready is None else str(ready), "DiskPressure": "False",
                                       "MemoryPressure": "False", "PIDPressure": "False"}.items()],
                       "allocatable": {"cpu": "16", "memory": "28Gi", "pods": "110"}}}
    template = {"nodeSelector": {"kubernetes.io/hostname": host, PROFILE: "cn.cloudsigma"},
                "containers": [{"name": "runner", "resources": {"requests": {"cpu": "7", "memory": "12Gi"}}}],
                "volumes": [{"name": "work", "ephemeral": {"volumeClaimTemplate": {
                    "spec": {"storageClassName": cap.WORK_CLASS, "resources": {"requests": {"storage": "80Gi"}}}}}}]}
    scale = {"metadata": {"name": name, "uid": "scale-uid", "generation": 1, "annotations": {"runner-scale-set-id": "1"}},
             "spec": {"runnerScaleSetName": name, "runnerScaleSetLabels": [cap.LABEL], "minRunners": minimum,
                      "template": {"spec": template}},
             "status": {"phase": "Running", "observedGeneration": 1}}
    if limit is not None:
        scale["spec"]["maxRunners"] = limit
    runner_set = {"metadata": {"name": name, "uid": f"{name}-set", "ownerReferences": [
                      {"apiVersion": cap.ARC_API, "kind": "AutoscalingRunnerSet", "name": name,
                       "uid": "scale-uid", "controller": True}]},
                  "spec": {"replicas": replicas} if replicas else {}}
    runners = [
        {"metadata": {"uid": f"{name}-{i}", "ownerReferences": [
            {"apiVersion": cap.ARC_API, "kind": "EphemeralRunnerSet", "name": name,
             "uid": runner_set["metadata"]["uid"], "controller": True}]},
         "status": state} for i, state in enumerate(runner_states)
    ]
    drives = [{"metadata": {"labels": {"directpv.min.io/node": host, "directpv.min.io/tier": "ephemeral"}},
               "status": {"status": "Ready", "freeCapacity": value * cap.GIB,
                          "topology": {"directpv.min.io/identity": "allowed"}}} for value in free]
    storage_class = {"metadata": {"name": cap.WORK_CLASS}, "provisioner": "directpv-min-io",
                     "volumeBindingMode": "WaitForFirstConsumer", "parameters": {"directpv.min.io/tier": "ephemeral"},
                     "allowedTopologies": [{"matchLabelExpressions": [
                         {"key": "directpv.min.io/identity", "values": ["allowed"]}]}]}
    pods = [{"metadata": {"name": "unrelated", "namespace": "other"},
           "spec": {"nodeName": host, "containers": [{"resources": {"requests": {"cpu": pod_cpu, "memory": pod_mem}}}]},
           "status": {"phase": "Running"}}]
    if runner_bound or pod_statuses:
        pods = [{"metadata": {"name": f"{name}-runner-{i}", "namespace": "cicd",
                              "labels": {"actions-ephemeral-runner": "True"}},
                 "spec": {"nodeName": host, "containers": template["containers"]},
                 "status": status} for i, status in enumerate(pod_statuses or [{"phase": "Running"}] * runner_bound)]

    def get(path, filters):
        if path == cap.PODS_PATH:
            if filters.get("fieldSelector") != f"spec.nodeName={host},status.phase!=Succeeded,status.phase!=Failed":
                raise AssertionError("capacity read must be limited to a candidate node")
            return pods
        return {cap.NODES_PATH: [node], cap.ARS_PATH: [scale], cap.CLASSES_PATH: [storage_class],
                cap.DRIVES_PATH: drives, cap.ERS_PATH: [runner_set], cap.RUNNERS_PATH: runners}[path]

    return get


def fixture_reader(config):
    if config.get("stall"):
        time.sleep(60)
    if error := config.get("error"):
        raise OSError(error)
    if "nodes" in config:
        nodes = {f"spec.nodeName=mo-standard-{node['node_id']}": site_reader(**node) for node in config["nodes"]}

        def get(path, filters):
            if path == cap.PODS_PATH:
                return nodes[filters["fieldSelector"].split(",")[0]](path, filters)
            if path == cap.CLASSES_PATH:
                return next(iter(nodes.values()))(path, filters)
            return [row for read in nodes.values() for row in read(path, filters)]
        return get
    reader = site_reader(**{k: v for k, v in config.items() if k not in ("cold_error", "release_idle")})
    cold_failed = Event()

    def get(path, filters):
        if path == cap.RUNNERS_PATH and "release_idle" in config:
            if not config["release_idle"].wait(cap.SNAPSHOT_SECONDS):
                raise TimeoutError("cold offers never reached the collector")
        if config.get("cold_error"):
            if path == cap.NODES_PATH:
                cold_failed.set()
                raise OSError("cold capacity unavailable")
            if path == cap.RUNNERS_PATH and not cold_failed.wait(2):
                raise TimeoutError("cold scan did not proceed while reading runner state")
        return reader(path, filters)

    return get


class Capacity(unittest.TestCase):
    def test_online_capacity_can_skip_cold_inventory(self):
        ready = {"ready": True, "phase": "Running"}
        for name, minimum, states, available in (
                ("two idle with ARC 0.14", 2, [ready, ready], 2),
                ("two idle with ARC 0.15", 2, [{**ready, "phase": "Pending"}] * 2, 2),
                ("not registered", 2, [{"ready": False, "phase": "Pending"}] * 2, 0),
                ("reserved for existing jobs", 0, [ready, ready], 0),
                ("job request without workflow job ID", 2, [ready, {**ready, "jobRequestId": 3}], 1)):
            with self.subTest(name=name):
                reader = site_reader("jed", [0], minimum=minimum, replicas=2, runner_states=states, runner_bound=2)
                paths = []
                idle = []

                def get(path, filters):
                    paths.append(path)
                    return reader(path, filters)

                rows = cap.collect_site("jed", get, idle.append)
                self.assertEqual(idle, [{"cs-jed-nc-n1-pr-v1": available}] if available else [])
                if available == 2:
                    self.assertCountEqual(paths, [cap.ARS_PATH, cap.ERS_PATH, cap.RUNNERS_PATH])
                else:
                    self.assertIn(cap.DRIVES_PATH, paths)
                    self.assertEqual(paths.count(cap.RUNNERS_PATH), 1)
                    row, = rows
                    self.assertEqual(cap.net_slots(row), available)
                    if not available:
                        mty, = cap.collect_site("mty", site_reader("mty", [160]))
                        self.assertEqual(cap.placement_labels({"pools": [row, mty]}, 42), [mty["pool"]] * 2)

    def test_idle_observations_survive_cold_inventory_failure(self):
        ready = {"ready": True, "phase": "Running"}
        warm = {site: dict(site=site, free=[0], minimum=1, replicas=1,
                           runner_states=[ready], cold_error=True) for site in ("jed", "mty")}
        self.assertEqual(cap.placement_labels(cap.snapshot(warm, reader=fixture_reader, placement=True), 42),
                         [cap.LABEL, cap.LABEL])
        mixed = {"jed": warm["jed"], "mty": {"site": "mty", "free": [160]}}
        self.assertEqual(cap.placement_labels(cap.snapshot(mixed, reader=fixture_reader, placement=True), 42),
                         ["cs-jed-nc-n1-pr-v1", "cs-mty-nc-n1-pr-v1"])

    def test_idle_runners_in_an_excluded_pool_do_not_hide_its_cold_peer(self):
        warm, cold = "cs-jed-nc-n1-pr-v1", "cs-jed-nc-n2-pr-v1"
        inventory = {"jed": {"nodes": [
            dict(site="jed", node_id=1, free=[0], minimum=2, replicas=2, runner_bound=2,
                 runner_states=[{"ready": True, "phase": "Pending"}] * 2),
            dict(site="jed", node_id=2, free=[160]),
        ]}}
        attempted = [cap.LABEL, warm]
        receipt = cap.snapshot(inventory, reader=fixture_reader, placement=True, exclude=attempted)
        self.assertEqual(receipt["idle_pools"], {warm: 2})
        self.assertEqual(cap.placement_options(receipt, 42, attempted)[0][0], cold)

    def test_two_cold_sites_allow_an_outstanding_online_read_to_finish(self):
        release = multiprocessing.get_context("spawn").Event()
        inventory = {site: dict(site=site, free=[80]) for site in ("jed", "mty")}
        inventory["ruh"] = dict(site="ruh", free=[0], minimum=1, replicas=1, runner_bound=1,
                                runner_states=[{"phase": "Pending", "ready": True}], release_idle=release)
        wait = cap.wait

        def after_cold_offers(pending, timeout):
            if list(pending.values()) == ["ruh"]:
                self.assertLessEqual(timeout, cap.KUBE_READ_SECONDS)
                release.set()
            return wait(pending, timeout)

        with patch.object(cap, "wait", after_cold_offers):
            receipt = cap.snapshot(inventory, reader=fixture_reader, placement=True)
        self.assertEqual(cap.placement_options(receipt, 42, [cap.LABEL])[1][1], "cs-ruh-nc-n1-pr-v1")

    def test_disk_must_fit_whole_claim_and_not_block_other_sites(self):
        inventory = {site: dict(site=site, free=space)
                     for site, space in (("jed", [34]), ("mnl2", [159]), ("ruh", [80, 79]))}
        receipt = cap.snapshot(inventory, reader=fixture_reader)
        self.assertEqual(receipt["pools"], [
            {"pool": "cs-jed-nc-n1-pr-v1", "slots": 0, "pending": 0},
            {"pool": "cs-mnl2-nc-n1-pr-v1", "slots": 1, "pending": 0},
            {"pool": "cs-ruh-nc-n1-pr-v1", "slots": 1, "pending": 0},
        ])
        self.assertCountEqual(cap.placement_labels(receipt, 42),
                              ["cs-mnl2-nc-n1-pr-v1", "cs-ruh-nc-n1-pr-v1"])
        row, = cap.collect_site("jed", site_reader("jed", [63, 73]))
        self.assertEqual(row["slots"], 0)

    def test_allocatable_pending_and_node_readiness(self):
        for kwargs, expected in [
            ({"replicas": 2}, (2, 2)),
            ({"pod_cpu": "1600m", "pod_mem": "5Gi"}, (1, 0)),
            ({"pod_cpu": "9100m"}, (0, 0)),
            ({"ready": False}, (0, 0)),
            ({"taints": [{"key": "reserved", "effect": "NoSchedule"}]}, (0, 0)),
        ]:
            with self.subTest(kwargs=kwargs):
                rows = cap.collect_site("mnl2", site_reader("mnl2", [160], **kwargs))
                self.assertEqual([(r["slots"], r["pending"]) for r in rows], [expected])

    def test_node_pod_limit_bounds_cold_starts(self):
        inventory = site_reader("mty", [160], replicas=1)
        for limit, expected, starting in (("2", 1, True), ("1", 0, False), (None, None, False)):
            with self.subTest(limit=limit):
                def get(path, filters):
                    items = inventory(path, filters)
                    if path == cap.NODES_PATH:
                        alloc = items[0]["status"]["allocatable"]
                        if limit is None:
                            alloc.pop("pods")
                        else:
                            alloc["pods"] = limit
                    return items
                rows = cap.collect_site("mty", get)
                self.assertEqual([(r["slots"], bool(r.get("provisioning"))) for r in rows],
                                 [] if expected is None else [(expected, starting)])

    def test_listener_replicas_and_capped_slots_use_same_fields_across_arc_versions(self):
        for version, status in (
            ("0.14", {"phase": "Running", "currentRunners": 1, "pendingEphemeralRunners": 1}),
            ("0.15", {"phase": "Running", "observedGeneration": 1}),
        ):
            for replicas, limit, bound, available in ((0, 2, False, 2), (1, 1, False, 0),
                                                       (1, 2, True, 1), (1, 1, True, 0), (0, 1, True, 0)):
                with self.subTest(version=version, replicas=replicas, limit=limit, bound=bound):
                    inventory = site_reader("jed", [160], replicas=replicas, limit=limit, runner_bound=bound)

                    def get(path, filters):
                        rows = inventory(path, filters)
                        if path == cap.ARS_PATH:
                            rows[0]["status"] = status
                        return rows

                    row, = cap.collect_site("jed", get)
                    self.assertEqual(row["slots"] - row["pending"], available)

    def test_stale_or_ambiguous_runner_sets_do_not_offer_capacity(self):
        for case in ("wrong owner", "deleting", "overlapping", "old generation"):
            with self.subTest(case=case):
                inventory = site_reader("jed", [160], limit=2)

                def get(path, filters):
                    rows = inventory(path, filters)
                    if path == cap.ERS_PATH:
                        if case == "wrong owner":
                            rows[0]["metadata"]["ownerReferences"][0]["uid"] = "old-uid"
                        if case == "deleting":
                            rows[0]["metadata"]["deletionTimestamp"] = "2026-11-20T00:00:00Z"
                        if case == "overlapping":
                            return rows * 2
                    if path == cap.ARS_PATH and case == "old generation":
                        rows[0]["metadata"]["generation"] = 2
                    return rows

                self.assertEqual(cap.collect_site("jed", get), [])

    def test_init_container_resources_and_overhead(self):
        spec = {"containers": [{"resources": {"requests": {"cpu": "2"}}}],
                "initContainers": [
                    {"restartPolicy": "Always", "resources": {"requests": {"cpu": "700m"}}},
                    {"resources": {"requests": {"cpu": "2500m"}}},
                ], "overhead": {"cpu": "45m"}}
        self.assertEqual(cap.pod_request(spec, "cpu"), 3245)

    def test_only_provisionable_drives_offer_slots(self):
        healthy = cap.collect_site("mnl2", site_reader("mnl2", [80]))
        for name, section, fields in (
            ("outside topology", "status", {"topology": {"directpv.min.io/identity": "wrong"}}),
            ("cordoned", "spec", {"unschedulable": True}),
            ("terminating", "metadata", {"deletionTimestamp": "2026-11-20T00:00:00Z"}),
        ):
            with self.subTest(drive=name):
                inventory = site_reader("jed", [160])

                def get(path, filters):
                    items = inventory(path, filters)
                    if path == cap.DRIVES_PATH:
                        items[0].setdefault(section, {}).update(fields)
                    return items

                pools = cap.collect_site("jed", get) + healthy
                self.assertEqual(pools, [
                    {"pool": "cs-jed-nc-n1-pr-v1", "slots": 0, "pending": 0},
                    {"pool": "cs-mnl2-nc-n1-pr-v1", "slots": 1, "pending": 0},
                ])

    def test_missing_or_unreachable_sites_do_not_emit_credentials(self):
        with patch("builtins.print") as out:
            receipt = cap.snapshot({"mty": {"error": "test-sensitive connection information"}}, reader=fixture_reader)
        self.assertEqual(receipt["pools"], [])
        out.assert_called_once()
        self.assertNotIn("test-sensitive", str(out.call_args_list))

    def test_stalled_site_keeps_healthy_offer_at_snapshot_deadline(self):
        inventory = {"mty": {"stall": True}, "jed": {"site": "jed", "free": [80]}}
        start = time.monotonic()
        with patch.object(cap, "SNAPSHOT_SECONDS", 3):
            receipt = cap.snapshot(inventory, reader=fixture_reader)
        self.assertLess(time.monotonic() - start, 12)
        self.assertEqual(receipt["pools"], [{"pool": "cs-jed-nc-n1-pr-v1", "slots": 1, "pending": 0}])
        self.assertEqual(cap.placement_labels(receipt, 42), ["cs-jed-nc-n1-pr-v1", cap.LABEL])

    def test_overflow_requires_capacity_evidence_for_each_pool(self):
        ruh = "cs-ruh-nc-n2-pr-v1"
        empty = {p: {"pool": p, "slots": 0, "pending": 0} for p in cap.POOLS}
        for name, pool, fields, other, expected in (
                ("all exhausted", ruh, {}, None, [cap.LABEL, cap.SHANGHAI]),
                ("one CS slot", ruh, {"slots": 1}, None, [ruh, cap.SHANGHAI]),
                ("one CS pool can cover both", ruh, {"slots": 2}, None, [ruh, ruh]),
                ("pending job consumes slot", ruh, {"slots": 1, "pending": 1}, None,
                 [cap.LABEL, cap.SHANGHAI]),
                ("missing pool", ruh, {"slots": 1}, "cs-jed-nc-n0-pr-v1", [ruh, cap.LABEL]),
                ("unknown runner status", ruh, {"unverified": True}, None, [cap.LABEL, cap.LABEL])):
            with self.subTest(name=name):
                rows = list(({**row, **fields} if p == pool else row) for p, row in empty.items() if p != other)
                self.assertEqual(cap.placement_labels({"pools": rows}, 42), expected)

    def test_verified_zero_and_unknown_nodes_have_different_fallbacks(self):
        jed = "cs-jed-nc-n1-pr-v1"
        mty = "cs-mty-nc-n1-pr-v1"
        other_pools = [{"pool": pool, "slots": int(pool == mty), "pending": 0} for pool in cap.POOLS if pool != jed]
        for setup, fallback in (({"cordoned": True}, cap.SHANGHAI), ({"ready": None}, cap.LABEL)):
            with self.subTest(setup=setup):
                row, = cap.collect_site("jed", site_reader("jed", [160], **setup))
                self.assertEqual(cap.placement_labels({"pools": [row, *other_pools]}, 42), [mty, fallback])

        for states, expected in (([], [mty, cap.SHANGHAI]), (None, [mty, cap.LABEL]),
                                 ([{"phase": "Running", "ready": True}], [jed, mty])):
            with self.subTest(removed_node=True, registered=states):
                reader = site_reader("jed", [160], runner_states=states or [])

                def removed_node(path, filters):
                    if path == cap.NODES_PATH:
                        return []
                    if path == cap.RUNNERS_PATH and states is None:
                        raise OSError("ARC unavailable")
                    return reader(path, filters)

                row, = cap.collect_site("jed", removed_node)
                self.assertEqual(row["slots"], 0)
                self.assertEqual(cap.placement_labels({"pools": [row, *other_pools]}, 42), expected)

    def test_ambiguous_cache_node_cannot_authorize_cold_placement_or_overflow(self):
        for layout in ("renamed", "duplicate hostname", "unpinned"):
            with self.subTest(layout=layout):
                read = site_reader("jed", [160])

                def inventory(path, filters):
                    if path == cap.PODS_PATH:
                        self.fail("the worker requires the expected physical cache node")
                    items = read(path, filters)
                    if path == cap.NODES_PATH:
                        node, = items
                        renamed = {**node, "metadata": {**node["metadata"], "name": "replacement"}}
                        return [node, renamed] if layout == "duplicate hostname" else [renamed]
                    if path == cap.ARS_PATH and layout == "unpinned":
                        del items[0]["spec"]["template"]["spec"]["nodeSelector"]["kubernetes.io/hostname"]
                    return items

                row, = cap.collect_site("jed", inventory)
                self.assertEqual(row["slots"], 0)
                self.assertTrue(row["unverified"])

    def test_bound_runner_slot_is_available_only_with_idle_arc_status(self):
        ready = {"ready": True, "phase": "Running"}
        for name, state, limit, expected, uncertain in (
                ("registered idle", ready, 2, 1, False),
                ("running a job", {**ready, "jobId": "assigned"}, 2, 0, False),
                ("not registered", {"ready": False, "phase": "Pending"}, 2, 0, False),
                ("capped demand", ready, 1, 0, True),
                ("missing runner read", None, 2, 0, True)):
            with self.subTest(name=name):
                reader = site_reader("jed", [0], minimum=1, replicas=1, limit=limit, runner_bound=1,
                                     runner_states=[state] if state is not None else [])

                def get(path, filters):
                    if path == cap.RUNNERS_PATH and state is None:
                        raise OSError("unavailable")
                    return reader(path, filters)

                row, = cap.collect_site("jed", get, lambda _: None)
                self.assertEqual(cap.net_slots(row), expected)
                self.assertEqual(row.get("unverified", False), uncertain)

    def test_failed_pods_still_consume_capacity_but_only_healthy_starts_get_time(self):
        failed = {"phase": "Pending", "initContainerStatuses": [{"state": {"waiting": {"reason": "ImagePullBackOff"}}}]}
        starting = {"phase": "Pending", "initContainerStatuses": [{"state": {"terminated": {"exitCode": 0}}}],
                    "containerStatuses": [{"state": {"waiting": {"reason": "ContainerCreating"}}}]}
        stopped = {"phase": "Running", "containerStatuses": [{"name": "runner", "state": {"terminated": {"exitCode": 0}}}]}
        for pods, desired, registered, slots, provisioning in (
                ([failed], 2, 0, 1, False), ([failed, starting], 2, 0, 0, True),
                ([failed, starting], 2, 1, 0, False), ([starting], 2, 0, 1, True), ([starting], 3, 0, 1, True),
                ([stopped], 2, 0, 1, False), ([{"phase": "Unknown"}], 2, 0, 1, False)):
            with self.subTest(pods=pods, desired=desired, registered=registered):
                reader = site_reader("mty", [160], replicas=desired, pod_statuses=pods,
                                     runner_states=[{"phase": "Running", "ready": True}] * registered)
                row, = cap.collect_site("mty", reader)
                self.assertEqual(row["slots"], slots)
                self.assertEqual(bool(row.get("provisioning")), provisioning)
        # A failed surplus pod during scale-down cannot invalidate the one desired healthy runner.
        row, = cap.collect_site("mty", site_reader("mty", [160], replicas=1, pod_statuses=[failed, starting]))
        self.assertNotIn("startup_blocked", row)
        self.assertTrue(row["provisioning"])

    def test_stalled_idle_read_cannot_hide_cold_capacity(self):
        reader = site_reader("mty", [160], replicas=1, limit=4)
        idle_started, release_idle, idle_finished = Event(), Event(), Event()

        def get(path, filters):
            if path == cap.RUNNERS_PATH:
                idle_started.set()
                release_idle.wait(3)
                idle_finished.set()
            elif path == cap.NODES_PATH:
                self.assertTrue(idle_started.wait(1))
            return reader(path, filters)

        try:
            with patch.object(cap, "KUBE_READ_SECONDS", 0.3):
                row, = cap.collect_site("mty", get, lambda _: None)
            self.assertFalse(idle_finished.is_set())
            self.assertEqual(cap.placement_labels({"pools": [row]}, 42), [row["pool"], cap.LABEL])
        finally:
            release_idle.set()
            idle_finished.wait(1)

    def test_online_offer_can_arrive_after_its_own_cold_inventory(self):
        ready = {"ready": True, "phase": "Pending"}
        pool = "cs-ruh-nc-n1-pr-v1"
        for count, free, placement in ((2, 0, [cap.LABEL, cap.LABEL]), (1, 160, [pool, pool])):
            with self.subTest(count=count):
                cold_finished = Event()
                reader = site_reader("ruh", [free], replicas=count, minimum=count, runner_bound=count,
                                     runner_states=[ready] * count)

                def get(path, filters):
                    if path == cap.RUNNERS_PATH:
                        self.assertTrue(cold_finished.wait(2))
                        time.sleep(0.05)
                    elif path == cap.PODS_PATH:
                        cold_finished.set()
                    return reader(path, filters)

                idle = []
                with patch.object(cap, "IDLE_HEAD_START_SECONDS", 0):
                    rows = cap.collect_site("ruh", get, idle.append)
                self.assertEqual(idle, [{pool: count}])
                receipt = {"idle_pools": idle[0], "pools": rows}
                self.assertEqual(cap.placement_labels(receipt, 42), placement)
                self.assertEqual(cap.placement_options(receipt, 42, ["cs-jed-nc-n1-pr-v1"])[0][0], pool)

    def test_failed_node_does_not_discard_a_peer_offer(self):
        first = site_reader("jed", [160], node_id=1)
        second = site_reader("jed", [0], node_id=2)
        pod_reads = {node: Event() for node in (1, 2)}

        def get(path, filters):
            if path == cap.PODS_PATH:
                node = 1 if "mo-standard-1" in filters["fieldSelector"] else 2
                pod_reads[node].set()
                if node == 2:
                    raise OSError("pod inventory unavailable")
                self.assertTrue(pod_reads[2].wait(1))
                return first(path, filters)
            if path == cap.DRIVES_PATH:
                self.assertTrue(pod_reads[1].wait(1), "node reads must fit the same budget as storage")
            rows = first(path, filters)
            if path in (cap.NODES_PATH, cap.ARS_PATH, cap.ERS_PATH, cap.DRIVES_PATH):
                return rows + second(path, filters)
            return rows

        row, = cap.collect_site("jed", get)
        self.assertTrue(all(read.is_set() for read in pod_reads.values()))
        self.assertEqual(cap.placement_labels({"pools": [row]}, 42), [row["pool"]] * 2)

    def test_recovery_prefers_a_different_site_and_limits_shanghai(self):
        unavailable = "cs-mty-nc-n1-pr-v1"
        same_site = "cs-mty-nc-n0-pr-v1"
        other_site = "cs-ruh-nc-n1-pr-v1"
        rows = [{"pool": pool, "slots": 0, "pending": 0} for pool in cap.POOLS]
        receipt = {"pools": rows}
        self.assertEqual(cap.placement_options(receipt, 42, [unavailable])[0], (None, cap.SHANGHAI))
        self.assertEqual(cap.placement_options(receipt, 42, [unavailable])[1][0], cap.SHANGHAI)
        self.assertEqual(cap.placement_options(receipt, 42, [cap.SHANGHAI, cap.LABEL])[1], (cap.SHANGHAI,) * 2)
        self.assertEqual(cap.placement_options({"pools": rows[:-1]}, 42, [cap.LABEL])[1], (None, None))
        for row in rows:
            row["slots"] = {unavailable: 3, same_site: 2, other_site: 1}.get(row["pool"], 0)
        self.assertEqual(cap.placement_options(receipt, 42, [unavailable])[1][0], other_site)
        self.assertEqual(cap.placement_options(receipt, 42, [unavailable, other_site, cap.LABEL])[1][0], same_site)
        self.assertEqual([joint for joint, _ in cap.placement_options(receipt, 42, [cap.LABEL])],
                         [unavailable, other_site])
        self.assertEqual(cap.placement_options(receipt, 42, [unavailable, other_site])[0][0], same_site)
        receipt["idle_pools"] = {unavailable: 1}
        self.assertEqual(cap.placement_options(receipt, 42, [unavailable, other_site])[0][0], unavailable)
        both_cold = {"pools": [r for r in rows if r["pool"] in (unavailable, other_site)]}
        self.assertEqual(cap.placement_options(both_cold, 42, [unavailable, other_site], ended=True)[0][0], unavailable)

    def test_cli_reports_capacity_without_credentials(self):
        receipt = {"captured_at": 123, "pools": [{"pool": "cs-jed-nc-n1-pr-v1", "slots": 1, "pending": 0}]}
        with patch.dict(os.environ, CS_COVERAGE_CAPACITY_READ='{"jed":{"token":"fixture-only"}}'), \
             patch.object(cap, "snapshot", return_value=receipt), patch("builtins.print") as out:
            cap.main()
        out.assert_called_once()
        self.assertEqual(json.loads(out.call_args.args[0]), receipt)

    def test_cli_emits_labels_and_observation_time(self):
        label = "cs-ruh-nc-n1-pr-v1"
        for offers, labels in (
            ({"pools": []}, [cap.LABEL, cap.LABEL]),
            ({"pools": [{"pool": label, "slots": 1, "pending": 0}]}, [label, cap.LABEL]),
            ({"pools": [], "idle_pools": {label: 2}}, [cap.LABEL, cap.LABEL]),
        ):
            with self.subTest(offers=offers), tempfile.TemporaryDirectory() as root:
                path = Path(root, "output")
                with patch.dict(os.environ, GITHUB_OUTPUT=str(path), GITHUB_RUN_ID="42"), \
                     patch.object(sys, "argv", ["capacity", "--placement"]), \
                     patch.object(cap, "snapshot", return_value={"captured_at": 123, **offers}):
                    cap.main()
                output = dict(line.split("=", 1) for line in path.read_text().splitlines())
                self.assertEqual(json.loads(output["runner_labels"]), labels)
                self.assertEqual(output["captured_at"], "123")

    def test_https_read_follows_pagination_but_not_redirects(self):
        config = {"server": "https://capacity.invalid", "token": "test-only"}
        opener = Mock()
        opener.open.side_effect = [
            io.BytesIO(b'{"metadata":{"continue":"next/+?"},"items":[1]}'),
            io.BytesIO(b'{"metadata":{},"items":[2]}'),
        ]
        with patch.object(cap.urllib.request, "build_opener", return_value=opener):
            get = cap.kube_reader(config)
            self.assertEqual(get(cap.DRIVES_PATH, {"labelSelector": "test=only"}), [1, 2])
        self.assertIn("continue=next%2F%2B%3F", opener.open.call_args.args[0].full_url)
        self.assertEqual(opener.open.call_args.args[0].get_method(), "GET")
        self.assertIsNone(cap.NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere.invalid"))
        for bad in ["http://capacity.invalid", "https://user@c.invalid", "https://c.invalid/other", "https://c.invalid/?x=1"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cap.kube_reader(dict(config, server=bad))

if __name__ == "__main__":
    unittest.main()
