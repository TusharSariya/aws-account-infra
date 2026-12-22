"""Private laptop operator commands; never require sleeping Kubernetes services."""

import argparse
import json
import subprocess
import time
import uuid
from pathlib import Path

from .config import INVENTORY, load
from .interlock import Interlock
from .journal import Journal
from .mains import adapter_for
from .roles import SERVICE_HOST


def forward(args, config, journal):
    if (
        args.host != SERVICE_HOST
        or not args.service
        or not args.admin_kubeconfig
        or not 1024 <= args.local_port <= 65535
    ):
        raise ValueError(
            "Forward requires the service host, an administrative service, --admin-kubeconfig and a local port >=1024"
        )
    direct = {
        "argocd": ("argocd", "argocd-server", 443),
        "grafana": ("monitoring", "grafana", 3000),
        "prometheus": ("monitoring", "prometheus", 9090),
        "alertmanager": ("monitoring", "alertmanager", 9093),
    }
    if args.service in direct:
        namespace, service, port = direct[args.service]
        subprocess.run(
            [
                str(Path(config["kubectl"]).expanduser()),
                "--kubeconfig",
                str(Path(args.admin_kubeconfig).expanduser()),
                "-n",
                namespace,
                "port-forward",
                "--address=127.0.0.1",
                "service/" + service,
                f"{args.local_port}:{port}",
            ],
            check=True,
        )
        return
    token = "forward-" + str(uuid.uuid4())
    with journal.locked("operator.lock"):
        holds = journal.read(SERVICE_HOST + "-holds.json", {})
        holds[token] = "administrative port forward: " + args.service
        journal.write(SERVICE_HOST + "-holds.json", holds)
    try:
        deadline = time.monotonic() + 1200
        while time.monotonic() < deadline:
            state = journal.read(SERVICE_HOST + ".json", {})
            if state.get("paused") or state.get("phase") == "blocked":
                raise RuntimeError("Host is paused or blocked; inspect powerctl status")
            observed = journal.read("observations.json", {})
            if time.time() - observed.get(
                "observed_at", 0
            ) < 60 and SERVICE_HOST in observed.get("admission_ready", []):
                break
            time.sleep(2)
        else:
            raise RuntimeError("Host did not become ready within 20 minutes")
        subprocess.run(
            [
                str(Path(config["kubectl"]).expanduser()),
                "--kubeconfig",
                str(Path(args.admin_kubeconfig).expanduser()),
                "-n",
                "monitoring",
                "port-forward",
                "--address=127.0.0.1",
                "service/" + args.service,
                f"{args.local_port}:3100",
            ],
            check=True,
        )
    finally:
        with journal.locked("operator.lock"):
            holds = journal.read(SERVICE_HOST + "-holds.json", {})
            holds.pop(token, None)
            journal.write(SERVICE_HOST + "-holds.json", holds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument(
        "action",
        choices=[
            "status",
            "wake",
            "shutdown",
            "pause",
            "resume",
            "hold",
            "release",
            "forward",
            "maintenance-acquire",
            "maintenance-release",
            "discover-plugs",
            "commission-mains",
            "auth-status",
            "auth-refresh",
        ],
    )
    parser.add_argument("host", choices=sorted(INVENTORY))
    parser.add_argument("--token", help="Durable hold identifier; required for release")
    parser.add_argument(
        "--service", choices=["grafana", "prometheus", "loki", "alertmanager", "argocd"]
    )
    parser.add_argument("--local-port", type=int, default=3000)
    parser.add_argument(
        "--admin-kubeconfig",
        help="Separate operator credential for administrative port forwarding",
    )
    parser.add_argument("--reason", default="operator maintenance")
    args = parser.parse_args()
    config = load(args.config)
    journal = Journal(config["journal"])
    power_config = json.loads(Path(config["power_config"]).expanduser().read_text())
    interlock = Interlock(power_config["lock_dir"], args.host)
    if args.action in {"auth-status", "auth-refresh"}:
        entry = config["mains"][args.host]
        api = adapter_for(entry, journal)
        if args.action == "auth-refresh":
            api.token(force_refresh=True)
        print(json.dumps(api.health(), indent=2))
        return
    if args.action == "discover-plugs":
        entry = config.get("mains", {}).get(args.host, {})
        if not entry.get("credentials_file"):
            raise ValueError("Configure mains credentials_file for read-only discovery")
        print(json.dumps(adapter_for(entry, journal).discover(), indent=2))
        return
    if args.action in {"maintenance-acquire", "maintenance-release"}:
        if not args.token:
            raise ValueError("Explicit maintenance token required")
        if args.action == "maintenance-acquire":
            result = interlock.acquire(args.token, args.reason)
            print(
                json.dumps(
                    {
                        "token": args.token,
                        **result,
                        "instruction": "Do not start maintenance until status shows acknowledged=true",
                    }
                )
            )
        else:
            interlock.release(args.token)
            print(json.dumps({"released": args.token}))
        return
    if args.action == "forward":
        return forward(args, config, journal)
    if args.action == "status":
        print(
            json.dumps(
                {
                    "state": journal.read(args.host + ".json", {}),
                    "observation": journal.read("observations.json", {}),
                    "holds": journal.read(args.host + "-holds.json", {}),
                    "protection": interlock.read(),
                    "mains": journal.read(args.host + "-mains.json", {}),
                    "commissioning": journal.read(args.host + "-commission.json", {}),
                },
                indent=2,
            )
        )
        return
    with journal.locked("operator.lock"):
        if args.action in {"hold", "release"}:
            holds = journal.read(args.host + "-holds.json", {})
            token = args.token or str(uuid.uuid4())
            if args.action == "hold":
                if token in holds and holds[token] != args.reason:
                    raise ValueError("Hold token already owned by another purpose")
                holds[token] = args.reason
            else:
                if not args.token or token not in holds:
                    raise ValueError("Existing hold token required")
                del holds[token]
            journal.write(args.host + "-holds.json", holds)
            print(token)
        else:
            request = journal.read(args.host + "-command.json", {})
            result = journal.read(args.host + "-command-result.json", {})
            if request and result.get("id") != request["id"]:
                raise RuntimeError("Previous operator command is still pending")
            ident = str(uuid.uuid4())
            journal.write(
                args.host + "-command.json", {"id": ident, "action": args.action}
            )
            print(
                json.dumps({"request": ident, "action": args.action, "host": args.host})
            )


if __name__ == "__main__":
    main()
