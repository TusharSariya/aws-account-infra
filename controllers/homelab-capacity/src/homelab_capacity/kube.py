"""Bounded kubectl adapter. Never print captured Kubernetes object bodies."""

import base64
import http.client
import json
import re
import ssl
import subprocess
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import INVENTORY
from .errors import RetryObservation


class InvalidPatch(RuntimeError):
    """An ambiguous JSON patch rejection needs fresh identity/version evidence."""


def operation_error(result, operation):
    diagnostic = (result.stdout + result.stderr).lower()
    message = f"Kubernetes {operation}: rejected (exit {result.returncode})"
    # kubectl's generic 422 hides JSON Patch test failures. Only guarded()
    # may promote this to a retry, after checking the live identity and version.
    if operation == "patch" and (
        "the server rejected our request due to an error in our request" in diagnostic
    ):
        return InvalidPatch(message)
    reason = re.search(r"error from server \(([^)]+)\)", diagnostic)
    retryable = {
        "conflict",
        "timeout",
        "servertimeout",
        "toomanyrequests",
        "internalerror",
        "serviceunavailable",
        "expired",
        "gone",
    }
    if reason:
        # An explicit permanent API reason wins over words in its message,
        # e.g. a Forbidden response mentioning a policy named "timeout".
        transient = reason.group(1) in retryable
    else:
        transient = any(
            marker in diagnostic
            for marker in (
                "object has been modified",
                "test failed",
                "timed out",
                "timeout",
                "connection refused",
                "connection reset",
                "unexpected eof",
                "too many requests",
                "serviceunavailable",
                "network is unreachable",
                "no route to host",
                "temporary failure in name resolution",
                "temporary failure",
                "server misbehaving",
                "client connection lost",
                "connection closed",
                "broken pipe",
                "tls handshake timeout",
            )
        ) or bool(re.search(r"\beof\s*$", diagnostic))
        if "x509:" in diagnostic:
            transient = False
    if transient:
        return RetryObservation(
            f"Kubernetes {operation}: transient conflict/transport (exit {result.returncode})"
        )
    return RuntimeError(message)


RESOURCES = {
    "pods": "pods",
    "replicasets": "replicasets",
    "jobs": "jobs",
    "workloads": "workloads.kueue.x-k8s.io",
    "backups": "backups.postgresql.cnpg.io",
    "applications": "applications.argoproj.io",
    "nodes": "nodes",
    "deployments": "deployments",
    "statefulsets": "statefulsets",
    "daemonsets": "daemonsets",
    "cronjobs": "cronjobs",
    "clusters": "clusters.postgresql.cnpg.io",
    "pv": "pv",
    "pvc": "pvc",
    "leases": "leases.coordination.k8s.io",
    "runners": "ephemeralrunners.actions.github.com",
}

REST_ENDPOINTS = {
    "pods": ("/api/v1", "pods"),
    "nodes": ("/api/v1", "nodes"),
    "pv": ("/api/v1", "persistentvolumes"),
    "pvc": ("/api/v1", "persistentvolumeclaims"),
    "replicasets": ("/apis/apps/v1", "replicasets"),
    "deployments": ("/apis/apps/v1", "deployments"),
    "statefulsets": ("/apis/apps/v1", "statefulsets"),
    "daemonsets": ("/apis/apps/v1", "daemonsets"),
    "jobs": ("/apis/batch/v1", "jobs"),
    "cronjobs": ("/apis/batch/v1", "cronjobs"),
    "workloads.kueue.x-k8s.io": ("/apis/kueue.x-k8s.io/v1beta2", "workloads"),
    "admissionchecks.kueue.x-k8s.io": (
        "/apis/kueue.x-k8s.io/v1beta2",
        "admissionchecks",
    ),
    "clusterqueues.kueue.x-k8s.io": ("/apis/kueue.x-k8s.io/v1beta2", "clusterqueues"),
    "backups.postgresql.cnpg.io": ("/apis/postgresql.cnpg.io/v1", "backups"),
    "clusters.postgresql.cnpg.io": ("/apis/postgresql.cnpg.io/v1", "clusters"),
    "applications.argoproj.io": ("/apis/argoproj.io/v1alpha1", "applications"),
    "leases.coordination.k8s.io": ("/apis/coordination.k8s.io/v1", "leases"),
    "ephemeralrunners.actions.github.com": (
        "/apis/actions.github.com/v1alpha1",
        "ephemeralrunners",
    ),
}


class Kube:
    def __init__(self, config):
        self.config = config
        self.command = [
            str(Path(config["kubectl"]).expanduser()),
            "--kubeconfig",
            str(Path(config["kubeconfig"]).expanduser()),
            "--request-timeout=20s",
        ]

    def run(self, *args, data=None):
        try:
            result = subprocess.run(
                self.command + list(args),
                input=data,
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            raise RetryObservation(
                f"Kubernetes {args[0]}: client deadline exceeded"
            ) from None
        if result.returncode:
            raise operation_error(result, args[0])
        return result.stdout

    def stats(self, host):
        """Read the fixed kubelet summary using nodes/stats, never nodes/proxy."""
        node = INVENTORY[host]
        if self.config.get("in_cluster"):
            _, _, context, token = self._rest_credentials()
        else:
            credential = json.loads(
                self.run("config", "view", "--raw", "--minify", "-o", "json")
            )
            cluster = credential["clusters"][0]["cluster"]
            if "certificate-authority-data" in cluster:
                ca_pem = base64.b64decode(
                    cluster["certificate-authority-data"]
                ).decode()
            elif "certificate-authority" in cluster:
                ca_pem = Path(cluster["certificate-authority"]).read_text()
            else:
                raise ValueError("Cluster CA configuration missing")
            context = ssl.create_default_context(cadata=ca_pem)
            user = credential["users"][0]["user"]
            if "token" in user and user["token"]:
                token = user["token"]
            elif "tokenFile" in user and user["tokenFile"]:
                token = Path(user["tokenFile"]).read_text().strip()
            else:
                raise ValueError("Kubernetes bearer token configuration missing")
        request = urllib.request.Request(
            "https://" + node["talos"] + ":10250/stats/summary",
            headers={"Authorization": "Bearer " + token},
        )
        with urllib.request.urlopen(request, context=context, timeout=10) as response:
            body = response.read(8 * 1024 * 1024 + 1)
        if len(body) > 8 * 1024 * 1024:
            raise ValueError("Node statistics response exceeds limit")
        summary = json.loads(body)
        if summary["node"]["nodeName"] != node["node"]:
            raise ValueError("Node statistics identity mismatch")
        return summary

    def wait(self, *args):
        try:
            result = subprocess.run(
                self.command + list(args),
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            raise RetryObservation(
                "Kubernetes readiness: client deadline exceeded"
            ) from None
        if result.returncode == 0:
            return True
        diagnostic = (result.stdout + result.stderr).lower()
        if "timed out waiting" in diagnostic or "timeout" in diagnostic:
            return False
        raise operation_error(result, "readiness")

    def _rest_credentials(self):
        kc = json.loads(Path(self.config["kubeconfig"]).expanduser().read_text())
        cluster = kc["clusters"][0]["cluster"]
        parsed = urllib.parse.urlparse(cluster["server"])
        if "certificate-authority-data" in cluster:
            ca_pem = base64.b64decode(cluster["certificate-authority-data"]).decode()
        else:
            ca_pem = Path(cluster["certificate-authority"]).read_text()
        user = kc["users"][0]["user"]
        if user.get("token"):
            token = user["token"]
        else:
            token = Path(user["tokenFile"]).read_text().strip()
        return parsed.hostname, parsed.port or 443, ssl.create_default_context(cadata=ca_pem), token

    @staticmethod
    def _rest_path(resource, name=None, namespace=None):
        prefix, plural = REST_ENDPOINTS[resource]
        path = f"{prefix}/namespaces/{urllib.parse.quote(namespace, safe='')}/{plural}" if namespace else f"{prefix}/{plural}"
        if name:
            path += "/" + urllib.parse.quote(name, safe="")
        return path

    def _rest_get_many(self, items):
        host, port, ctx, token = self._rest_credentials()
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        conn = http.client.HTTPSConnection(host, port, context=ctx, timeout=15)
        try:
            results = {}
            for key, path in items:
                try:
                    conn.request("GET", path, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                except (TimeoutError, OSError, http.client.HTTPException) as exc:
                    raise RetryObservation("Kubernetes get: transport failure") from exc
                if resp.status in {429, 500, 502, 503, 504}:
                    raise RetryObservation(f"Kubernetes get: transient HTTP {resp.status}")
                if resp.status != 200:
                    raise RuntimeError(f"Kubernetes get: rejected (HTTP {resp.status})")
                results[key] = json.loads(raw)
            return results
        finally:
            conn.close()

    def get(self, resource, name=None, namespace=None):
        if self.config.get("in_cluster") and resource in REST_ENDPOINTS:
            path = self._rest_path(resource, name=name, namespace=namespace)
            return self._rest_get_many([("single", path)])["single"]
        args = ["get", resource]
        if name:
            args.append(name)
        args += ["-n", namespace] if namespace else ["-A"]
        return json.loads(self.run(*args, "-o", "json"))

    def inventory(self):
        started = time.monotonic()
        if self.config.get("in_cluster"):
            responses = self._rest_get_many(
                [(key, self._rest_path(resource)) for key, resource in RESOURCES.items()]
            )
            result = {}
            for key, response in responses.items():
                if not isinstance(response.get("items"), list) or response.get(
                    "metadata", {}
                ).get("continue"):
                    raise ValueError("Incomplete Kubernetes inventory: " + key)
                result[key] = response["items"]
            if time.monotonic() - started > 30:
                raise ValueError("Kubernetes inventory exceeded freshness deadline")
            return result
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {
                key: executor.submit(self.get, resource)
                for key, resource in RESOURCES.items()
            }
            result = {}
            for key, future in futures.items():
                response = future.result()
                if not isinstance(response.get("items"), list) or response.get(
                    "metadata", {}
                ).get("continue"):
                    raise ValueError("Incomplete Kubernetes inventory: " + key)
                result[key] = response["items"]
        if time.monotonic() - started > 30:
            raise ValueError("Kubernetes inventory exceeded freshness deadline")
        return result

    def patch(self, resource, obj, operations, status=False):
        args = [
            "patch",
            resource,
            obj["metadata"]["name"],
            "--type=json",
            "-p",
            json.dumps(operations),
        ]
        if obj["metadata"].get("namespace"):
            args += ["-n", obj["metadata"]["namespace"]]
        if status:
            args += ["--subresource=status"]
        return self.run(*args)

    def guarded(self, resource, obj, operations, status=False, unchanged=None):
        """Patch only the observed version of an object.

        A periodic heartbeat can outrun a reconciliation. When unchanged(observed,
        current) confirms that only heartbeat fields moved, retry on the current
        version. Any other difference still needs a new observation.
        """
        observed = obj
        for attempt in range(4):
            meta = obj["metadata"]
            try:
                return self.patch(
                    resource,
                    obj,
                    [
                        {"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
                        {
                            "op": "test",
                            "path": "/metadata/resourceVersion",
                            "value": meta["resourceVersion"],
                        },
                        *operations,
                    ],
                    status,
                )
            except InvalidPatch:
                current = self.get(resource, meta["name"], meta.get("namespace"))
                if current["metadata"]["uid"] != meta["uid"]:
                    raise RuntimeError(
                        "Kubernetes patch: resource identity changed"
                    ) from None
                if current["metadata"]["resourceVersion"] == meta["resourceVersion"]:
                    raise
                if attempt == 3 or not unchanged or not unchanged(observed, current):
                    raise RetryObservation(
                        "Kubernetes patch: resource version changed"
                    ) from None
                obj = current
