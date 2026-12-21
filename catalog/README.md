# Homelab catalog

Register the three catalog-info.yaml files as local, read-only Backstage
locations. A System represents one application. Its name matches the
homelab.tfdraw.dev/application label. Components represent workloads and
Resources represent infrastructure. Use qualified references in dependsOn.
Shared services belong to infrastructure. The gateway is managed separately
from the two deployments reconciled by homelab-llm-chat.

The planned status on cloud resources describes intended dependencies until
acceptance. A catalog entry grants no cloud or cluster access. Keep links on
the control plane or GitHub. Never crawl an application gateway to check
availability. Validate with
`uv run --with PyYAML==6.0.3 python catalog/validate.py`.

The GitHub resolver matches the opaque node_id returned by the GitHub users
API. Keep github.com/user-id pinned to that value in both YAML and validation.
