"""Single-owner Ubuntu reconciler. Rollout starts read-only and fails closed."""

import argparse
import json
import os
import socket
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from . import chat, placement, studio
from .capacity import verify, verify_storage
from .config import INVENTORY, load
from .effective import effective
from .errors import RetryObservation, UncertainShutdown
from .interlock import Interlock, PowerBlocked
from .journal import Journal
from .kube import Kube
from .kueue import (
    CHECK,
    CONTROLLER,
    admission_patch,
    assigned_hosts,
    interactive_headroom,
    pending_hosts,
    unreserved_demand,
)
from .lifecycle import (
    Observation,
    State,
    complete,
    decide,
    observe_off,
    recovery_expired,
)
from .mains import Mains
from .mains import mode as mains_mode
from .management import Management
from .platform import Platform
from .policy import DAEMONSETS, classify, done, housekeeping_jobs, owner
from .roles import SERVICE_HOST


def condition(obj, name):
    return any(
        c.get("type") == name and c.get("status") == "True"
        for c in obj.get("status", {}).get("conditions", [])
    )


class Coordinator:
    def __init__(self, config, *, kube=None, management=None, journal=None):
        self.config = config
        self.kube = kube or Kube(config)
        self.management = management or Management(config)
        self.journal = journal or Journal(config["journal"])
        self.imm_addresses = {}
        lock_dir = self.journal.directory
        if config.get("power_config"):
            power_config = json.loads(
                Path(config["power_config"]).expanduser().read_text()
            )
            lock_dir = power_config["lock_dir"]
            self.imm_addresses = {
                h: v["address"] for h, v in power_config["hosts"].items()
            }
        self.interlocks = {h: Interlock(lock_dir, h) for h in INVENTORY}
        self.mains = {
            h: Mains(entry, self.journal, h, self.interlocks[h])
            for h, entry in config.get("mains", {}).items()
            if entry.get("outlets") and entry.get("credentials_file")
        }
        for host, lock in self.interlocks.items():
            record = self.journal.read(host + "-mains.json", {})
            pending = lock.read()["pending"]
            if host not in self.mains and (
                record.get("phase") in {"cutting", "off", "energizing"}
                or (pending and pending["action"] in {"mains-on", "mains-off"})
            ):
                raise PowerBlocked("Keep mains configuration until recovery completes")
        self.platform = Platform(self.kube, self.management, self.journal)
        self.platform.interlocks = self.interlocks
        self.states = {
            h: State(**self.journal.read(h + ".json", {})) for h in INVENTORY
        }
        for state in self.states.values():
            state.restart()

    def milestone(self, host, phase, *, reset=False, at=None):
        name = host + "-startup.json"
        record = {} if reset else self.journal.read(name, {})
        record.setdefault(phase, time.time() if at is None else at)
        self.journal.write(name, record)

    def poll_interval(self):
        return (
            5
            if any(
                s.phase in {"waking", "restoring"} or s.wake_requested
                for s in self.states.values()
            )
            else 15
        )

    def persist(self, host):
        self.journal.write(host + ".json", self.states[host].to_dict())

    def reconfigure(self, config):
        mutable = {"modes", "idle_seconds"}
        if {k: v for k, v in config.items() if k not in mutable} != {
            k: v for k, v in self.config.items() if k not in mutable
        }:
            raise RuntimeError(
                "Credential, inventory or budget changes require a service restart"
            )
        if (
            config.get("idle_seconds") != self.config.get("idle_seconds")
            or config["modes"] != self.config["modes"]
        ):
            for host, state in self.states.items():
                state.idle_since = None
                self.persist(host)
        self.config = config

    def command(self, host):
        request = self.journal.read(host + "-command.json")
        if not request:
            return
        seen = self.journal.read(host + "-command-result.json", {})
        if seen.get("id") == request["id"]:
            return
        state = self.states[host]
        action = request["action"]
        if action == "pause":
            state.paused = True
        elif action == "resume":
            if self.interlocks[host].read()["pending"]:
                state.reason = "Resume cannot clear an unresolved external command"
                self.persist(host)
                self.journal.write(
                    host + "-command-result.json",
                    {"id": request["id"], "action": action, "rejected": state.reason},
                )
                return
            state.paused = False
            if state.phase == "blocked":
                # Resume is explicit recovery; never assume an uncertain effect succeeded.
                record = self.journal.read(host + "-platform.json", {})
                state.phase = (
                    "restoring"
                    if record and record.get("phase") != "complete"
                    else "unknown"
                )
                state.pending = None
                state.deadline = None
                state.operation_started_at = None
            state.idle_since = None
        elif action == "wake":
            state.wake_requested = True
            state.shutdown_requested = False
        elif action == "shutdown":
            state.shutdown_requested = True
        elif action == "commission-mains":
            try:
                if host not in self.mains:
                    raise PowerBlocked("Configure mains before commissioning")
                self.mains[host].start_commission()
                state.mains_commissioning = True
                state.wake_requested = True
            except (RuntimeError, ValueError) as exc:
                self.journal.write(
                    host + "-command-result.json",
                    {"id": request["id"], "action": action, "rejected": str(exc)},
                )
                return
        else:
            raise ValueError("Unknown operator command")
        self.persist(host)
        self.journal.write(
            host + "-command-result.json", {"id": request["id"], "action": action}
        )

    def application_route(self, gateway, objects):
        if studio.enabled(gateway):
            if not studio.deployments(objects):
                raise RetryObservation(
                    "Portable Studio gateway requires portable Deployments"
                )
            return studio.owner(objects)
        return placement.route(gateway, objects)

    def observation(self, host, objects):
        registration = INVENTORY[host]
        node = next(
            n for n in objects["nodes"] if n["metadata"]["name"] == registration["node"]
        )
        identity = (
            node["metadata"]["uid"] == registration["node_uid"]
            and node["status"]["nodeInfo"]["systemUUID"] == registration["system_uuid"]
        )
        mains = self.mains.get(host)
        mains_state, cloud_healthy, mains_reason = "on", True, ""
        mains_record = mains.read() if mains else {}
        imm_available = None
        if mains and host in self.imm_addresses:
            try:
                with socket.create_connection((self.imm_addresses[host], 443), 2):
                    pass
            except OSError:
                imm_available = False
        power = "unknown"
        if imm_available is not False:
            try:
                power = self.management.power(host).get_power().power
                imm_available = True
            except (RuntimeError, OSError):
                if not mains:
                    raise
        if mains:
            try:
                mains_state = mains.observe(imm_available=imm_available)
            except PowerBlocked:
                raise
            except (RuntimeError, OSError, ValueError, KeyError):
                cloud_healthy = False
                mains_reason = "SmartThings unavailable; mains changes inhibited"
                mains_state = "on" if imm_available is True else "unknown"
            mains_record = mains.read()
            if (
                cloud_healthy
                and imm_available is False
                and (
                    (mains_state == "off" and mains_record["phase"] == "off")
                    or mains_record["phase"] == "energizing"
                )
            ):
                power = "off"
        cut_allowed = False
        if mains and cloud_healthy:
            try:
                mains.may_cut()
                cut_allowed = True
            except (RuntimeError, OSError, ValueError):
                mains_reason = (
                    "Mains removal not commissioned or authorization unhealthy"
                )
        lock = self.interlocks[host]
        if power == "on":
            lock.settle("imm-on")
            pending = lock.read()["pending"]
            if (
                mains
                and mains_record.get("shutdown")
                and self.states[host].phase != "stopping"
                and not pending
            ):
                mains.invalidate_shutdown()
        elif power == "off" and mains_state == "on":
            lock.settle("stop-host")
        ai_pods = [
            p
            for p in objects["pods"]
            if p["metadata"]["namespace"] == "homelab-models"
            and p["metadata"].get("labels", {}).get("app") == "ai-runtime"
            and not done(p)
        ]
        ai_idle = False
        runtime = next(
            (
                d
                for d in objects["deployments"]
                if d["metadata"]["namespace"] == "homelab-models"
                and d["metadata"]["name"] == "ai-runtime"
            ),
            None,
        )
        if runtime:
            activity = json.loads(
                runtime["metadata"]
                .get("annotations", {})
                .get("homelab/lifecycle-state", "{}")
            )
            if not ai_pods:
                ai_idle = activity.get("desired") == "off"
            elif activity.get("desired") == "on" and not activity.get("tickets"):
                # Trust only the existing authenticated lifecycle observations tied
                # to current ready Pod UIDs. A stale/unknown source resets host idle.
                ids = {p["metadata"]["uid"] for p in ai_pods if condition(p, "Ready")}
                sources = activity.get("sources", {})
                ai_idle = all(
                    name in sources
                    and sources[name].get("known") is True
                    and sources[name].get("instance", "").split("|")[0] in ids
                    and 0 <= time.time() - sources[name].get("at", 0) <= 15
                    for name in ["ollama", "odysseus"]
                )
        record = self.journal.read(host + "-platform.json", {})
        demand, blockers = classify(
            host,
            objects,
            verified_ai_idle=ai_idle,
            portable_studio_off=power == "off",
            retiring_chat=frozenset(record.get("chat_pods", []))
            if record.get("phase") in {"captured", "quiesced"}
            else frozenset(),
        )

        chat_activity = None
        applications = {}
        registered = {
            g["name"]
            for g in self.config.get("gateways", [])
            if chat.enabled(g) or studio.enabled(g)
        }
        if host == SERVICE_HOST:
            for name, workloads in chat.REGISTRY.items():
                if name not in registered and any(
                    d["metadata"]["namespace"] == chat.NAMESPACE
                    and d["metadata"]["name"] in workloads
                    for d in objects.get("deployments", [])
                ):
                    blockers.append("Application activity policy is missing: " + name)
        for gateway in self.config.get("gateways", []):
            if self.application_route(gateway, objects) != host:
                continue
            lease = next(
                (
                    o
                    for o in objects["leases"]
                    if o["metadata"]["namespace"] == gateway["namespace"]
                    and o["metadata"]["name"] == gateway["name"]
                ),
                None,
            )
            try:
                age = (
                    time.time()
                    - datetime.fromisoformat(lease["spec"]["renewTime"]).timestamp()
                )
                annotations = lease["metadata"]["annotations"]
                if not 0 <= age <= 30:
                    raise ValueError("Stale gateway")
                if not any(
                    p["metadata"]["namespace"] == gateway["namespace"]
                    and p["metadata"].get("labels", {}).get("app") == gateway["name"]
                    and p["metadata"]["uid"] == lease["spec"]["holderIdentity"]
                    and condition(p, "Ready")
                    and not p["metadata"].get("deletionTimestamp")
                    for p in objects["pods"]
                ):
                    raise ValueError(
                        "Gateway lease is not owned by its current ready Pod"
                    )
                active = int(annotations["homelab.tfdraw.dev/active"])
                if active < 0:
                    raise ValueError("Invalid activity")
                # Portable wake selection must run before asking the old owner to boot.
                if studio.enabled(gateway) and power == "off":
                    continue  # Studio placement owns cold wake and fenced failover.
                if gateway["name"] == chat.GATEWAY and placement.deployments(objects):
                    if power == "on" and self.journal.read(placement.INTENT, {}):
                        blockers.append("Chat handoff pending")
                    if power == "off":
                        continue
                demand |= active > 0
                if chat.enabled(gateway) or studio.enabled(gateway):
                    sample = chat.observe(objects, annotations, active, gateway["name"])
                    if studio.enabled(gateway) and chat.expecting_telemetry(
                        objects, gateway["name"]
                    ):
                        token = self.journal.read(studio.JOURNAL, {}).get("generation")
                        if (
                            not token
                            or chat.read_status(annotations).get("generation") != token
                        ):
                            raise ValueError("Studio telemetry has stale ownership")
                    applications[gateway["namespace"] + "/" + gateway["name"]] = sample
                    if gateway["name"] == chat.GATEWAY:
                        chat_activity = sample
                    demand |= bool(sample["runs"] or sample["pending"])
            except (ValueError, KeyError, TypeError):
                blockers.append("Gateway activity unavailable: " + gateway["name"])
        holds = self.journal.read(host + "-holds.json", {})
        if holds:
            demand = True
            blockers.append("Operator/CI hold")
        for lease in objects["leases"]:
            meta = lease["metadata"]
            if (
                meta["namespace"] == "homelab-platform"
                and meta.get("labels", {}).get("homelab.tfdraw.dev/power-hold")
                == "true"
                and host
                in meta.get("annotations", {})
                .get("homelab.tfdraw.dev/hosts", "")
                .split(",")
            ):
                # Explicit release is required. A killed CI runner cannot silently
                # expire protection while its external infrastructure apply runs.
                demand = True
                blockers.append("Durable CI hold: " + meta["name"])
        quiesced = record.get("phase") == "quiesced"
        obs = Observation(
            power=power,
            chat=chat_activity,
            applications=applications,
            identity_ok=identity,
            demand=demand,
            blockers=blockers,
            complete=True,
            quiesced=quiesced,
            maintenance=bool(lock.read()["holds"]),
            mains=mains_state,
            mains_retire=(mains.eligible(power, time.monotonic()) and cut_allowed)
            if mains
            else False,
            mains_reason=mains_reason,
            cloud_healthy=cloud_healthy,
            mains_transition=bool(
                mains
                and (mains_state != "on" or mains_record.get("phase") == "energizing")
            ),
            retirement_ready=not (
                host == SERVICE_HOST and (ai_pods or housekeeping_jobs(objects))
            ),
        )
        if power == "on":
            try:
                pve = self.management.pve(host)
            except (RuntimeError, TimeoutError, OSError):
                obs.complete = False
                obs.restore_ready = False
                obs.blockers.append("Proxmox not observable")
                if mains:
                    obs.restore_mains = mains.commission_tick(self.states[host], obs)
                return obs
            self.milestone(host, "proxmox_available")
            obs.vm_stopped = pve["status"] == "stopped"
            obs.host_empty = not pve["other_running"] and not pve["users"]
            if pve.get("active_tasks") != []:
                obs.host_empty = False
                obs.blockers.append("Proxmox tasks active or unobservable")
            if obs.vm_stopped:
                lock.settle("stop-worker")
            elif pve["status"] == "running":
                lock.settle("start-worker")
            obs.ready = condition(node, "Ready") and not node["spec"].get(
                "unschedulable", False
            )
            if obs.ready:
                self.milestone(host, "talos_ready")
            # Node readiness is only one restoration step. Keep invoking restore
            # until applications and schedules have also reached their saved state.
            obs.ready = obs.ready and (not record or record.get("phase") == "complete")
            if obs.ready:
                self.milestone(host, "platform_restored")
                self.management.storage(host)
                budgets = self.config.get("capacity")
                if budgets:
                    if budgets["pool"].get("dynamic", False):
                        sample = effective(
                            node,
                            objects,
                            self.kube.stats(host),
                            record,
                            storage_headroom=budgets["pool"].get(
                                "storageHeadroom", "0"
                            ),
                        )
                        self.journal.write(host + "-capacity.json", sample)
                    else:
                        verify(
                            node,
                            objects["pods"],
                            budgets["pool"]["platformReserve"],
                            budgets["pool"],
                            expected_node=registration["node"],
                        )
                        verify_storage(
                            node,
                            objects["pods"],
                            self.kube.stats(host),
                            budgets["pool"],
                            budgets["catalog"],
                        )
                elif self.config.get("modes", {}).get(host, "observe") != "observe":
                    raise RuntimeError(
                        "Reviewed capacity budgets are required before admission"
                    )
                # Networking agents must actually be running on the selected node.
                for name in ["cilium", "kube-proxy"]:
                    if not any(
                        p["spec"].get("nodeName") == registration["node"]
                        and owner(p)
                        and owner(p)["name"] == name
                        and condition(p, "Ready")
                        for p in objects["pods"]
                    ):
                        obs.ready = False
            if quiesced:
                obs.quiesced = all(
                    done(p)
                    or (
                        owner(p)
                        and owner(p)["kind"] == "DaemonSet"
                        and (p["metadata"]["namespace"], owner(p)["name"]) in DAEMONSETS
                    )
                    for p in objects["pods"]
                    if p["spec"].get("nodeName") == registration["node"]
                )
        if mains:
            obs.restore_mains = mains.commission_tick(self.states[host], obs)
            obs.restore_mains |= mains_mode(
                mains.entry
            ) == "disabled" and mains_record.get("phase") in {"off", "energizing"}
        return obs

    def queue_blocks_retirement(self, host, objects):
        # Prefer the worker under retirement preflight so a newly submitted
        # workload that fits here can cancel the pending power transition.
        unavailable = {
            h
            for h, state in self.states.items()
            if state.paused or state.phase == "blocked" or state.shutdown_requested
        }
        potential = {
            h: self.journal.read(h + "-capacity.json", {}).get("quotas", {})
            for h in INVENTORY.keys() - unavailable
        }
        pool = self.config.get("capacity", {}).get("pool", {})
        return host in unreserved_demand(
            objects,
            potential,
            unavailable=unavailable,
            awake={host},
            profiles=pool.get("feasibilityProfiles"),
            headroom=interactive_headroom(pool),
            sleep_records={host: self.journal.read(host + "-platform.json", {})},
        )

    def effect(self, host, action, objects):
        # Quiesce acquires protection separately for each application stage.
        if action == "quiesce":
            self.require_acceptance(host)
            gateways = [
                g
                for g in self.config.get("gateways", [])
                if (chat.enabled(g) or studio.enabled(g))
                and self.application_route(g, objects) == host
            ]
            if gateways:
                seen = self.journal.read(placement.ACTIVITY_JOURNAL, {})
                # Close every admission gate in this reconciliation, even if one is busy.
                acknowledgements = [
                    studio.drained(
                        self, objects, seen.get(g["namespace"] + "/" + g["name"], 0)
                    )
                    if studio.enabled(g)
                    else chat.drained(
                        self.kube,
                        objects,
                        seen.get(g["namespace"] + "/" + g["name"], 0),
                        g["name"],
                    )
                    for g in gateways
                ]
                if not all(acknowledgements):
                    self.states[
                        host
                    ].reason = "Waiting for application gateways to drain"
                    return
            return self.platform.quiesce(host, objects)
        with self.interlocks[host].guard():
            return self._effect(host, action, objects)

    def _effect(self, host, action, objects):
        if action in {"mains-on", "mains-off"}:
            if action == "mains-off":
                self.require_mains_acceptance(host)
                latest = self.kube.inventory()
                fresh = self.observation(host, latest)
                if (
                    fresh.power != "off"
                    or not fresh.mains_retire
                    or fresh.demand
                    or self.states[host].wake_requested
                    or fresh.blockers
                    or not fresh.complete
                    or fresh.maintenance
                    or self.queue_blocks_retirement(host, latest)
                ):
                    return "cancel"
            self.mains[host].advance("on" if action == "mains-on" else "off")
        elif action == "wake":
            if host in self.mains:
                self.mains[host].invalidate_shutdown()
            self.milestone(host, "demand_detected", reset=True)
            self.milestone(host, "power_on_request")
            self.management.power(host).ensure_on()
        elif action in {"restore", "cancel"}:
            pve = self.management.pve(host)
            if pve["status"] == "stopped":
                self.interlocks[host].begin("start-worker")
                self.management.pve(host, "start-worker")
                return
            node = next(
                n
                for n in objects["nodes"]
                if n["metadata"]["name"] == INVENTORY[host]["node"]
            )
            if condition(node, "Ready"):
                self.platform.restore(host, objects)
        elif action == "quiesce":
            self.require_acceptance(host)
            self.platform.quiesce(host, objects)
        elif action == "stop-worker":
            self.require_acceptance(host)
            # A fresh observation after quiescing closes the submission race.
            latest = self.kube.inventory()
            fresh = self.observation(host, latest)
            seen = (
                self.journal.read(placement.ACTIVITY_JOURNAL, {})
                if fresh.applications
                else {}
            )
            if any(
                sample["last_activity"] > seen.get(key, 0) or sample.get("background")
                for key, sample in fresh.applications.items()
            ):
                return "cancel"
            if (
                fresh.demand
                or fresh.blockers
                or not fresh.complete
                or not fresh.retirement_ready
                or not fresh.quiesced
                or self.queue_blocks_retirement(host, latest)
            ):
                return "cancel"
            self.interlocks[host].begin("stop-worker")
            self.management.talos(host, "shutdown", "--wait=false")
        elif action == "stop-host":
            self.require_acceptance(host)
            fresh = self.observation(host, self.kube.inventory())
            if (
                not (fresh.vm_stopped and fresh.host_empty and fresh.complete)
                or fresh.blockers
            ):
                raise PowerBlocked("Host shutdown preflight is blocked")
            self.interlocks[host].begin("stop-host")
            if host in self.mains:
                self.mains[host].shutdown_started(
                    self.interlocks[host].read()["pending"]["id"]
                )
            self.management.pve(host, "poweroff")
            if host in self.mains:
                self.mains[host].shutdown_acknowledged()
        else:
            raise ValueError("Unsupported lifecycle effect")

    def require_mains_acceptance(self, host):
        self.require_acceptance(host)
        self.mains[host].may_cut()

    def reconcile_protection(self, host, objects, obs):
        lock = self.interlocks[host]
        pending = lock.read()["pending"]
        if (
            pending
            and pending["action"] == "platform-stage"
            and self.platform.stage_settled(host, objects, pending)
        ):
            lock.settle("platform-stage")
        # Do not acknowledge while a Kubernetes mutation or guest transition is unresolved.
        state = self.states[host]
        pods = [
            p
            for p in objects["pods"]
            if p.get("spec", {}).get("nodeName") == INVENTORY[host]["node"]
        ]
        settled = (
            (obs.ready or (obs.power == "off" and obs.mains == "on"))
            and state.pending is None
            and not any(p["metadata"].get("deletionTimestamp") for p in pods)
        )
        if state.phase in {"restoring", "waking"}:
            settled = settled and all(done(p) or condition(p, "Ready") for p in pods)
        lock.acknowledge(settled=settled)
        for lease in objects.get("leases", []):
            meta = lease["metadata"]
            token = "ci-freeze-" + meta["uid"]
            held = lock.read()["holds"].get(token)
            if held and held["acknowledged"]:
                key = "homelab.tfdraw.dev/frozen-" + host
                if meta.get("annotations", {}).get(key) != meta["uid"]:
                    self.kube.guarded(
                        "leases",
                        lease,
                        [
                            {
                                "op": "add",
                                "path": "/metadata/annotations/"
                                + key.replace("/", "~1"),
                                "value": meta["uid"],
                            }
                        ],
                    )

    def require_acceptance(self, host):
        receipt = self.journal.read("acceptance.json", {})
        required = ["always_on", "dns", "capacity", "storage", "wake", "independence"]
        if not all(receipt.get(k) is True for k in required) or host not in receipt.get(
            "shutdown_hosts", []
        ):
            raise RuntimeError("Automatic shutdown acceptance is incomplete")

    def observation_failed(self, host, error):
        state = self.states[host]
        state.idle_since = None
        if host in self.mains:
            self.mains[host].off_since = self.mains[host].last_off_sample = None
        state.reason = "Observation failed: " + type(error).__name__
        self.persist(host)

    def tick(self):
        pool = self.config.get("capacity", {}).get("pool", {})
        headroom = interactive_headroom(pool)
        for host, state in self.states.items():
            recovery_expired(state, time.monotonic())
            self.persist(host)
        try:
            objects = self.kube.inventory()
        except Exception:
            if pool.get("dynamic") and any(
                mode != "observe" for mode in self.config["modes"].values()
            ):
                from .kueue import reconcile_quotas

                if pool.get("batchAging", {}).get("sharedCohort"):
                    from .aging_quota import reconcile_shared_quotas

                    reconcile_shared_quotas(self.kube, {}, interactive_headroom(pool))
                else:
                    reconcile_quotas(self.kube, {})
                for workload in self.kube.get("workloads.kueue.x-k8s.io")["items"]:
                    patch = admission_patch(workload, set())
                    if patch:
                        self.kube.patch(
                            "workloads.kueue.x-k8s.io", workload, patch, status=True
                        )
            raise
        for lease in objects.get("leases", []):
            meta = lease["metadata"]
            if (
                meta.get("namespace") != "homelab-platform"
                or meta.get("annotations", {}).get("homelab.tfdraw.dev/hold-mode")
                != "freeze"
            ):
                continue
            token = "ci-freeze-" + meta["uid"]
            for host in (
                meta["annotations"].get("homelab.tfdraw.dev/hosts", "").split(",")
            ):
                if host not in self.interlocks:
                    continue
                lock = self.interlocks[host]
                if (
                    meta.get("labels", {}).get("homelab.tfdraw.dev/power-hold")
                    == "true"
                ):
                    lock.acquire(token, "Critical CI operation: " + meta["name"])
                elif (
                    meta.get("labels", {}).get("homelab.tfdraw.dev/power-hold")
                    == "false"
                    and token in lock.read()["holds"]
                ):
                    lock.release(token)
        seen = self.journal.read(placement.ACTIVITY_JOURNAL, {})
        portable = placement.deployments(objects)
        if portable and not any(
            chat.enabled(g) and g["name"] == chat.GATEWAY
            for g in self.config.get("gateways", [])
        ):
            raise RetryObservation("Missing portable gateway activity policy")

        observations, starting = {}, set()
        for host in INVENTORY:
            self.command(host)
            try:
                obs = self.observation(host, objects)
                observe_off(self.states[host], obs)
                self.reconcile_protection(host, objects, obs)
                protected = self.interlocks[host].read()
                obs.maintenance = bool(protected["holds"] or protected["pending"])
                pending_action = (protected["pending"] or {}).get("action")
                if (
                    self.states[host].phase in {"waking", "restoring"}
                    and not protected["holds"]
                    and pending_action
                    in {None, "imm-on", "mains-on", "start-worker", "platform-stage"}
                ):
                    starting.add(host)
                observations[host] = obs
            except Exception as exc:  # noqa: BLE001 - fail closed per host
                self.observation_failed(host, exc)

        placement_wait = False
        if portable:
            try:
                placement.reconcile(self, objects, seen, observations)
            except (PowerBlocked, RetryObservation) as exc:
                placement_wait = True
                # Keep observing host power even when no worker is eligible.
                print(
                    json.dumps(
                        {"event": "chat-placement-wait", "reason": str(exc)}
                    ),
                    flush=True,
                )
        for gateway in self.config.get("gateways", []):
            if studio.enabled(gateway):
                continue  # Studio verifies activity and owns its separate request cursor.
            portable_chat = portable and gateway["name"] == chat.GATEWAY
            target = placement.route(gateway, objects)
            if target is None or (placement_wait and gateway["name"] == chat.GATEWAY):
                continue
            key = gateway["namespace"] + "/" + gateway["name"]
            lease = next(
                (
                    o
                    for o in objects["leases"]
                    if o["metadata"]["namespace"] == gateway["namespace"]
                    and o["metadata"]["name"] == gateway["name"]
                ),
                None,
            )
            if lease:
                # Reopen admission on cancellation, recovery and normal operation.
                # The gateway stays online and records wake events throughout.
                if (
                    chat.enabled(gateway)
                    and lease["metadata"].get("annotations", {}).get(chat.DRAIN)
                    and self.states[target].phase not in {"draining", "stopping"}
                    and not chat.parked(lease)
                    and not (
                        gateway["name"] == chat.GATEWAY and placement.startup_fenced(self)
                    )
                ):
                    chat.set_drain(self.kube, lease, "")
                activity = float(
                    lease["metadata"]
                    .get("annotations", {})
                    .get("homelab.tfdraw.dev/last-activity", 0)
                )
                if (
                    activity > seen.get(key, 0)
                    and (key in seen or 0 <= time.time() - activity <= 30)
                    and not portable_chat
                ):
                    self.states[target].wake_requested = True
                    self.persist(target)
                seen[key] = max(seen.get(key, 0), activity) if portable_chat else activity
        self.journal.write(placement.ACTIVITY_JOURNAL, seen)

        if studio.deployments(objects):
            if not any(studio.enabled(g) for g in self.config.get("gateways", [])):
                raise RetryObservation("Portable Studio requires a registered gateway")
            try:
                studio.reconcile(self, objects, observations)
            except (PowerBlocked, RetryObservation) as exc:
                print(
                    json.dumps({"event": "studio-placement-wait", "reason": str(exc)}),
                    flush=True,
                )

        # Compare both freshly observed workers before issuing any generic wake.
        awake, sleeping, recovering = set(), set(), set()
        for host, obs in observations.items():
            state = self.states[host]
            if (
                state.paused
                or state.shutdown_requested
                or state.phase in {"blocked", "stopping"}
                or not obs.identity_ok
            ):
                continue
            if host in starting and obs.power in {"on", "off"}:
                # Count an already committed, bounded start while its interlock
                # inhibits new effects so another worker need not wake for it.
                recovering.add(host)
            elif obs.maintenance or not obs.complete:
                continue
            elif obs.power == "on" and obs.ready:
                awake.add(host)
            elif self.config["modes"][host] != "observe":
                if obs.power == "on" and state.phase in {
                    "waking",
                    "restoring",
                    "draining",
                }:
                    recovering.add(host)
                elif obs.power == "off" and (
                    not obs.mains_transition or obs.cloud_healthy
                ):
                    sleeping.add(host)
        potential = {
            h: self.journal.read(h + "-capacity.json", {}).get("quotas", {})
            for h in awake | recovering | sleeping
        }
        queue_demand = unreserved_demand(
            objects,
            potential,
            unavailable=INVENTORY.keys() - awake - recovering - sleeping,
            awake=awake,
            recovering=recovering,
            profiles=pool.get("feasibilityProfiles"),
            headroom=headroom,
            sleep_records={
                h: self.journal.read(h + "-platform.json", {})
                for h in sleeping | recovering
            },
        )
        for obs in observations.values():
            key = chat.NAMESPACE + "/" + studio.GATEWAY
            if key in obs.applications:
                seen[key] = obs.applications[key]["last_activity"]
        self.journal.write(placement.ACTIVITY_JOURNAL, seen)
        observed, ready = {}, set()
        for host, obs in observations.items():
            state = self.states[host]
            try:
                obs.demand |= host in queue_demand
                observed[host] = asdict(obs)
                action = decide(
                    state,
                    obs,
                    time.monotonic(),
                    mode=self.config["modes"][host],
                    idle_seconds=self.config.get("idle_seconds", 1800),
                )
                if obs.chat is not None:
                    observed[host]["chat"]["idle_remaining_seconds"] = (
                        None
                        if state.idle_since is None
                        else max(
                            0,
                            self.config.get("idle_seconds", 1800)
                            - int(time.monotonic() - state.idle_since),
                        )
                    )
                self.persist(host)  # write-ahead of every external effect
                if action:
                    try:
                        outcome = self.effect(host, action, objects)
                    except PowerBlocked as exc:
                        state.pending = None
                        state.reason = str(exc)
                        outcome = None
                    except RetryObservation as exc:
                        complete(state, action, retry=str(exc))
                    except UncertainShutdown as exc:
                        # Once a shutdown write may have reached the host, only
                        # observations may advance it. Never turn this into retry.
                        complete(state, action)
                        state.reason = str(exc)
                    except Exception as exc:  # noqa: BLE001 - fail closed at external-effect boundaries
                        complete(
                            state, action, error=type(exc).__name__ + ": " + str(exc)
                        )
                    else:
                        complete(state, action, outcome=outcome)
                    self.persist(host)
                    event = {
                        "event": "power-transition",
                        "host": host,
                        "operation": state.operation,
                        "action": action,
                        "phase": state.phase,
                        "pending": state.pending,
                        "reason": state.reason,
                        "at": time.time(),
                    }
                    self.journal.write(host + "-transition.json", event)
                    print(json.dumps(event), flush=True)
                if (
                    obs.ready
                    and state.phase in {"ready", "idle"}
                    and not state.paused
                    and not obs.maintenance
                ):
                    ready.add(host)
                if state.phase == "blocked" and self.config["modes"][host] != "observe":
                    node = self.kube.get("nodes", INVENTORY[host]["node"])
                    annotations = node["metadata"].get("annotations", {}).copy()
                    if annotations.get("homelab.tfdraw.dev/power-intent") == "sleep":
                        annotations["homelab.tfdraw.dev/power-intent"] = "blocked"
                        self.kube.guarded(
                            "nodes",
                            node,
                            [
                                {
                                    "op": "add",
                                    "path": "/metadata/annotations",
                                    "value": annotations,
                                }
                            ],
                        )
            except Exception as exc:  # noqa: BLE001 - fail closed at external-effect boundaries
                ready.discard(host)
                self.observation_failed(host, exc)
        if pool.get("dynamic") and any(
            mode != "observe" for mode in self.config["modes"].values()
        ):
            from .kueue import reconcile_quotas

            reserved = set()
            for workload in objects["workloads"]:
                try:
                    reserved.update(assigned_hosts(workload))
                except ValueError:
                    # Malformed reservations already block retirement and admission.
                    continue
            budgets = {}
            for host in INVENTORY:
                sample = self.journal.read(host + "-capacity.json", {})
                fresh = (
                    host in ready
                    and 0 <= time.time() - sample.get("observed_at", 0) <= 30
                )
                if not fresh:
                    ready.discard(host)
                retained_reservation = (
                    host in sleeping
                    and host in reserved
                    and not self.states[host].paused
                    and self.states[host].phase != "blocked"
                    and not self.states[host].shutdown_requested
                )
                budgets[host] = (
                    sample.get("quotas", {}) if fresh or retained_reservation else {}
                )
            if not pool.get("batchAging", {}).get("sharedCohort"):
                reconcile_quotas(self.kube, budgets, headroom=headroom)
        # Nexus must be healthy before the service host counts as a CI dependency.
        nexus = next(
            (
                o
                for o in objects["deployments"]
                if o["metadata"]["namespace"] == "homelab-cache"
                and o["metadata"]["name"] == "nexus"
            ),
            None,
        )
        registry_ready = bool(
            nexus and nexus.get("status", {}).get("availableReplicas", 0) >= 1
        )
        if registry_ready and SERVICE_HOST in ready:
            self.milestone(SERVICE_HOST, "nexus_ready")
        for workload in objects["workloads"]:
            if any(
                c["type"] == "Admitted" and c["status"] == "True"
                for c in workload.get("status", {}).get("conditions", [])
            ):
                for host in assigned_hosts(workload):
                    self.milestone(host, "kueue_admitted")
        for pod in objects["pods"]:
            if pod["metadata"].get("namespace") == "arc-runners" and condition(
                pod, "Ready"
            ):
                for host, entry in INVENTORY.items():
                    if pod["spec"].get("nodeName") == entry["node"]:
                        self.milestone(host, "runner_pod_ready")
                        parent = owner(pod)
                        if parent and any(
                            r["metadata"]["uid"] == parent.get("uid")
                            and r.get("status", {}).get("ready") is True
                            for r in objects.get("runners", [])
                        ):
                            self.milestone(host, "runner_registered")
                        statuses = pod.get("status", {}).get("containerStatuses", [])
                        for status in statuses:
                            if status["name"] == "runner" and status.get(
                                "state", {}
                            ).get("running", {}).get("startedAt"):
                                self.milestone(
                                    host,
                                    "runner_container_started",
                                    at=datetime.fromisoformat(
                                        status["state"]["running"]["startedAt"]
                                    ).timestamp(),
                                )
        allowed = None
        first_eligible = None
        aging_alert_seconds = 1800
        if pool.get("dynamic"):
            from .kueue import admission_budget

            samples = {
                h: self.journal.read(h + "-capacity.json", {}).get("quotas", {})
                for h in ready
            }
            allowed = admission_budget(
                objects["workloads"], samples, ready, registry_ready=registry_ready
            )
            pool = self.config["capacity"]["pool"]
            aging = pool.get("batchAging", {})
            complete_observations = observations.keys() == INVENTORY.keys() and all(
                obs.complete for obs in observations.values()
            )
            shared_aging = aging.get("sharedCohort") and any(
                mode != "observe" for mode in self.config["modes"].values()
            )
            protection = None
            if (aging.get("observe") or shared_aging) and complete_observations:
                from .aging import JOURNAL, Thresholds, observe_batch_protection

                partition = pool.get("interactiveHeadroom", {})
                try:
                    previous = self.journal.read(JOURNAL, {}).get("lastMissedTarget")
                    thresholds = Thresholds(**aging.get("thresholdsSeconds", {}))
                    protection = observe_batch_protection(
                        self.journal,
                        objects,
                        samples,
                        registry_ready=registry_ready,
                        headroom=partition.get("byWorker", {})
                        if partition.get("flavorsEnabled")
                        else {},
                        now=time.time(),
                        profiles=pool.get("feasibilityProfiles"),
                        native_only=shared_aging,
                        deployments=aging.get("deployments", ()),
                        thresholds=thresholds,
                    )
                    aging_state = self.journal.read(JOURNAL, {})
                    first_eligible = aging_state.get("firstEligible", {})
                    aging_alert_seconds = thresholds.alert
                    missed = aging_state.get("lastMissedTarget")
                    if missed and missed != previous:
                        print(
                            json.dumps(
                                {
                                    "event": "kueue-aging-target-missed",
                                    "worker": missed["worker"],
                                    "blockingResources": missed["blockingResources"],
                                }
                            ),
                            flush=True,
                        )
                except (KeyError, OSError, TypeError, ValueError):
                    # Shadow policy errors cannot block the current release.
                    print(
                        json.dumps({"event": "kueue-aging-observation-skipped"}),
                        flush=True,
                    )
            if shared_aging:
                from .aging_quota import reconcile_native_aging, reconcile_shared_quotas

                if complete_observations:
                    reconcile_native_aging(
                        self.kube,
                        objects,
                        budgets,
                        headroom,
                        protection,
                        ready,
                        profiles=pool.get("feasibilityProfiles"),
                        registry_ready=registry_ready,
                        deployments=aging.get("deployments", ()),
                    )
                else:
                    reconcile_shared_quotas(self.kube, {}, headroom)
        if any(mode != "observe" for mode in self.config["modes"].values()):
            check = self.kube.get("admissionchecks.kueue.x-k8s.io", CHECK)
            if check["spec"]["controllerName"] != CONTROLLER:
                raise RuntimeError("AdmissionCheck belongs to another controller")
            if not condition(check, "Active"):
                conditions = [
                    c
                    for c in check.get("status", {}).get("conditions", [])
                    if c["type"] != "Active"
                ]
                conditions.append(
                    {
                        "type": "Active",
                        "status": "True",
                        "reason": "Ready",
                        "message": "Retained-host coordinator is observing demand",
                        "lastTransitionTime": datetime.now(UTC).isoformat(),
                        "observedGeneration": check["metadata"]["generation"],
                    }
                )
                operations = (
                    [
                        {
                            "op": "add",
                            "path": "/status",
                            "value": {"conditions": conditions},
                        }
                    ]
                    if "status" not in check
                    else [
                        {"op": "add", "path": "/status/conditions", "value": conditions}
                    ]
                )
                self.kube.guarded(
                    "admissionchecks.kueue.x-k8s.io", check, operations, status=True
                )
            for workload in objects["workloads"]:
                patch = admission_patch(
                    workload,
                    ready
                    if allowed is None or workload["metadata"]["uid"] in allowed
                    else set(),
                    registry_ready=registry_ready,
                )
                if patch:
                    self.kube.patch(
                        "workloads.kueue.x-k8s.io", workload, patch, status=True
                    )
        queue_wait = not queue_demand and any(
            pending_hosts(w) for w in objects["workloads"]
        )
        self.journal.write(
            "observations.json",
            {
                "observed_at": time.time(),
                "hosts": observed,
                "admission_ready": sorted(ready),
                "queue_wake": {
                    "targets": sorted(queue_demand),
                    "reason": "No eligible worker with verified free capacity"
                    if queue_wait
                    else "",
                },
            },
        )

        metrics = getattr(self, "queue_metrics", None)
        if metrics is not None:
            try:
                metrics.publish(
                    objects,
                    now=time.time(),
                    first_eligible=first_eligible,
                    aging_alert_seconds=aging_alert_seconds,
                )
            except (KeyError, TypeError, ValueError) as exc:
                print(
                    json.dumps(
                        {
                            "event": "queue-metrics-observation-skipped",
                            "type": type(exc).__name__,
                        }
                    ),
                    flush=True,
                )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    coordinator = Coordinator(load(args.config))
    with coordinator.journal.locked():
        if os.environ.get("HOMELAB_QUEUE_METRICS") == "true":
            from .queue_metrics import QueueMetrics

            metrics = QueueMetrics()
            try:
                metrics.start(9095)
                coordinator.queue_metrics = metrics
            except OSError:
                print(json.dumps({"event": "queue-metrics-bind-failed"}), flush=True)
        while True:
            started = time.monotonic()
            try:
                coordinator.reconfigure(load(args.config))
                coordinator.tick()
            except Exception as exc:  # noqa: BLE001 - fail closed at external-effect boundaries
                for host, state in coordinator.states.items():
                    state.idle_since = None
                    state.reason = "Reconciliation unavailable: " + type(exc).__name__
                    coordinator.persist(host)
                print(
                    json.dumps(
                        {"event": "reconcile-error", "type": type(exc).__name__}
                    ),
                    flush=True,
                )
            if args.once:
                break
            elapsed = time.monotonic() - started
            time.sleep(max(1.0, coordinator.poll_interval() - elapsed))


if __name__ == "__main__":
    main()
