# ADR 0002: Offsite storage

- **Status:** Accepted
- **Date:** 2026-12-26
- **Requirements:** [PRD](../PRD/observability.md)
- **Depends on:** [ADR 0001](00001-location.md), which keeps a year of telemetry offsite

## Context

A year of logs, metrics and traces must be kept offsite for at most 1 USD a month of
cloud spend. It must survive the loss of any machine or the site. This record chooses
the service. Querying what is only offsite is a later decision.

## Options

| Service | A year within 1 USD a month | Why | Assessment |
| --- | --- | --- | --- |
| Amazon S3 | Possibly, depending on volume | Pays mainly for storage | Chosen |
| CloudWatch | Only at very low volume | 0.50 USD per GB to ingest logs or OpenTelemetry data; classic custom metrics 0.30 USD each a month | Rejected on cost |
| New Relic | No | 100 GB a month free, but short retention | Rejected on retention |
| Datadog | No | Charges to ingest, then to keep data searchable | Rejected on cost |
| Splunk Cloud | No | No public price found near this budget | Rejected on cost |

CloudWatch prices are from the AWS price list. The New Relic allowance is from its
[free tier page](https://newrelic.com/info/blog/solution-recommendation/what-is-included-in-the-new-relic-free-tier).
The Datadog and Splunk assessments rest on third-party pricing articles that disagree
with each other, so treat them as rough.

New Relic's free tier could later give recent search while worker 02 sleeps. It is not
adopted, since it sends data to a third party and adds a second place to query.

At S3 Standard list prices 1 USD a month stores about 43 GB, and in Glacier Instant
Retrieval about 250 GB, before request and retrieval charges.

## Onsite against offsite

The figures in this section and the next are for logs only.

| | Onsite (worker 02) | Offsite (S3) | Offsite (CloudWatch Logs) |
| --- | --- | --- | --- |
| Cloud cost | None | Storage and requests | Ingest, storage and scans |
| Query cost | Uses local CPU, memory and disk | Depends on the later query design | 0.005 USD per GB scanned |
| Queries without internet | Yes | No | No |
| Survives loss of the machine or site | No | Yes | Yes |
| Capacity | 30 GB | Grows with spend | Grows with spend |

### CloudWatch cost

At us-east-1 list prices on 2026-12-26, before the free tier: ingest 0.50 USD per GB,
storage 0.03 USD per GB a month after compression, and Logs Insights 0.005 USD per GB
scanned. Storage assumes logs compress to 15%.

| Logs per day | One 30-day search | Ingest per month | Storage per month, full year |
| --- | --- | --- | --- |
| 0.1 GB | 0.015 USD | 1.50 USD | 0.16 USD |
| 1 GB | 0.15 USD | 15 USD | 1.60 USD |
| 5 GB | 0.75 USD | 75 USD | 8 USD |

Ingest dominates, so CloudWatch fits the 1 USD budget only at very low volume.

## Decision

Use **Amazon S3**. Every node's collector uploads to it directly, and objects are
removed after one year.

## Layout and batching

- Compressed, under `<signal>/date=YYYY-MM-DD/host=<name>/`.
- File format depends on the collector. Alloy and OpenTelemetry default to OTLP JSON.
- Batch about every 5 minutes. At 0.005 USD per 1,000 uploads, each signal from each
  machine that stays on costs about 0.04 USD a month, so three signals from six machines
  would be about 0.78 USD before storage. Combine signals or batch less often.
- A machine that fails can lose up to one batch from S3.

## Consequences

- Stored data cannot be searched in place without a further tool.
- Upload credentials may only add objects.

## Open questions

- How much does each signal produce a day, and does a year fit the budget?
- Which storage class for older data?
