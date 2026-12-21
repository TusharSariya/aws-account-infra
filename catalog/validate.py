"""Validate local Backstage references and deployment associations offline."""

import json
import re
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent


def validate(root=ROOT):
    units = {
        u["id"]
        for u in json.loads((root.parent / "deploy-units.json").read_text())["units"]
    }
    entities = {}
    references = []
    for path in sorted(root.rglob("*.yaml")):
        for e in yaml.safe_load_all(path.read_text()):
            kind = e["kind"].lower()
            m = e["metadata"]
            name = m["name"]
            key = f"{kind}:{name}"
            if (
                key in entities
                or e["apiVersion"] != "backstage.io/v1alpha1"
                or not re.fullmatch(r"[a-z0-9-]{1,63}", name)
            ):
                raise ValueError(f"Invalid or duplicate entity {key}")
            if kind == "user" and (
                name != "tusharsariya"
                or m["annotations"]["github.com/user-id"] != "MDQ6VXNlcjQwNzIyMTcz"
            ):
                raise ValueError("Unapproved portal identity")
            entities[key] = e
            spec = e["spec"]
            if kind not in {"group", "user"}:
                references.append(spec["owner"])
            for field in ("domain", "system"):
                if field in spec:
                    references.append(field + ":" + spec[field])
            for field in ("dependsOn", "memberOf", "members"):
                references.extend(spec.get(field, []))
            if path.parent.name != "shared":
                app = path.parent.name
                if (
                    m["labels"]["homelab.tfdraw.dev/application"] != app
                    or (name if kind == "system" else spec["system"]) != app
                ):
                    raise ValueError(f"Application mismatch for {key}")
                if kind != "system":
                    a = m["annotations"]
                    if (
                        a["homelab.tfdraw.dev/deploy-unit"] not in units
                        and a.get("homelab.tfdraw.dev/status") != "planned"
                    ):
                        raise ValueError(f"Unknown deployment unit for {key}")
                    if kind == "component" and not (
                        spec["lifecycle"]
                        and a["backstage.io/kubernetes-label-selector"]
                    ):
                        raise ValueError(key)
    required = {
        "system:backstage",
        "system:llm-chat",
        "component:litellm",
        "component:open-webui",
        "component:llm-chat-gateway",
        "component:backstage-portal",
        "resource:roles-anywhere",
        "resource:pgvector",
        "resource:llm-chat-s3",
        "resource:llm-chat-postgres",
        "resource:backstage-postgres",
    }
    missing = (
        required.union(ref.replace(":default/", ":") for ref in references)
        - entities.keys()
    )
    if missing:
        raise ValueError(f"Unresolved entities: {sorted(missing)}")
    print(f"Validated {len(entities)} catalog entities")


if __name__ == "__main__":
    validate()
