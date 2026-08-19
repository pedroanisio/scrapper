---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Codex"
  date: "2026-08-07"
---

# ADR 0001: Retain RabbitMQ behind the transactional outbox

Status: accepted

Date: 2026-08-07

## Context

Scrapper persists workflow state in PostgreSQL. A capture request changes
durable workflow state and emits work for a later process. Those effects must not split:
a queued capture without a dispatch event is stranded, while an event without
its capture row is invalid. The database adapter therefore commits the state
change and an `outbox_events` row in one transaction. A separate
dispatcher publishes committed rows to RabbitMQ with at-least-once delivery.

PostgreSQL could instead wake consumers through `LISTEN/NOTIFY`, or use a
database-backed queue extension. `LISTEN/NOTIFY` is a transient notification channel rather than durable
work storage, so it would still need a table and polling/recovery logic. A
queue extension would add an operational dependency without removing the need
for explicit routing, consumer back-pressure, and recovery contracts already
implemented through RabbitMQ.

## Decision

Retain RabbitMQ as the cross-process delivery mechanism. The transactional
outbox remains the sole atomicity boundary for business writes and message
creation:

- request handlers and application services write business state plus an
  outbox row, and never publish to RabbitMQ directly;
- the outbox dispatcher is the only component that publishes stored events;
- consumers remain idempotent because publication and acknowledgement provide
  at-least-once, not exactly-once, delivery;
- PostgreSQL `LISTEN/NOTIFY` may later be used only as a wake-up optimization
  for polling the durable outbox, not as a replacement for stored events.

RabbitMQ earns its operational cost through durable routing, consumer
back-pressure, reconnect behavior, and queue ownership. PostgreSQL owns atomic
work creation; RabbitMQ owns delivery.

## Consequences

The deployment continues to operate PostgreSQL, RabbitMQ, and an outbox worker.
A broker outage does not roll back accepted captures: pending
outbox rows remain available for retry. Duplicate deliveries remain possible
and consumers must keep their existing terminal-state/idempotency checks.

The architecture test forbids direct broker publication from database,
application, and API write paths and requires the PostgreSQL boundary to create
outbox rows. Replacing RabbitMQ later requires a new ADR and must preserve the
same atomic state-plus-event property.

## Rejected alternatives

- Replace RabbitMQ with `LISTEN/NOTIFY`: rejected because notifications are not
  durable work records and provide no consumer back-pressure.
- Adopt a PostgreSQL queue extension now: rejected because it adds a production
  dependency without a demonstrated benefit over the existing outbox and broker.
- Publish from request handlers after committing: rejected because a crash
  between commit and publish strands accepted work.
