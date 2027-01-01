# ADR 00002: Offsite storage

Status: Accepted

## Context

[ADR 00001](00001-location.md) keeps a year of logs, metrics and traces offsite. It must
cost at most 1 USD a month of cloud spend and survive the loss of any machine or the site
([PRD](../PRD/observability.md)). Querying what is only offsite is a later decision.

## Decision

**Service.** Amazon S3, which charges mainly for storage. Every node's collector uploads
to it directly. Because storage is the main charge, a year may fit the budget.

**Retention.** Objects are removed after one year.

**Access.** Upload credentials may only add objects.

**Layout.** Objects are compressed, under `<signal>/date=YYYY-MM-DD/host=<name>/`. The
file format depends on the collector.

**Batching.** Collectors upload a batch about every 5 minutes. To save on request costs,
combine signals or batch less often.

## Alternatives

| Option | For | Why not |
| --- | --- | --- |
| Only on worker 02 | No cloud cost, and queries work without the internet | Lost with the machine or the site, and capped at 30 GB |
| CloudWatch | Survives losing the machine or the site, with search built in | Cost: 0.50 USD per GB to ingest logs or OpenTelemetry data, and 0.30 USD a month per classic custom metric, so it fits only at very low volume |
| New Relic | 100 GB a month free | Retention is short |
| Datadog | | Cost: charges to ingest, then to keep data searchable (rough assessment) |
| Splunk Cloud | | Cost: no public price found near this budget (rough assessment) |

New Relic's free tier could later give recent search while worker 02 sleeps. It is not
adopted, because it sends data to a third party and adds a second place to query.

## Consequences

- A year fits the budget only if volume is low enough. Before request and retrieval
  charges, 1 USD a month stores about 43 GB in S3 Standard, or about 250 GB in Glacier
  Instant Retrieval.
- Requests cost money too. At 5-minute batches, each signal from each always-on machine
  costs about 0.04 USD a month: about 0.78 USD for three signals from six machines,
  before storage.
- A machine that fails can lose up to one batch from S3.
- Stored data cannot be searched in place without a further tool, and querying it needs
  the internet.

## Open questions

- Which storage class holds older data?
