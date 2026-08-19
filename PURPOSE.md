---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "OpenAI Codex (GPT-5)"
  date: "2026-08-19"
---

# Purpose

## Why

Scrapper exists to produce durable, inspectable evidence from rendered web
pages in authorized environments. It lets an operator assess acquisition
alternatives and validate network-policy, anti-bot classification, deadline,
persistence, and delivery behavior without treating a browser result as
implicitly safe or successful.

## How

- Treat third-party pages as untrusted input from navigation through MCP output.
- Keep PostgreSQL as the workflow source of truth and RabbitMQ as an
  at-least-once delivery mechanism behind a transactional outbox.
- Run browsers in credential-free, hardened containers and enforce public-only
  destinations before, during, and after navigation.
- Detect challenges and retain sanitized evidence; allow only a bounded,
  human-authorized noVNC handoff. The system does not solve or bypass CAPTCHAs.
- Apply ordered owner-only migrations before runtime and give services a
  data-only role that cannot change schema.
- Prefer explicit state transitions, idempotent consumers, generated contracts,
  and real PostgreSQL/browser acceptance evidence over inferred correctness.

## What

Scrapper provides a FastAPI capture and search API, a Flask operator console,
an MCP server, queue-backed capture and extraction workers, scheduled and
depth-bounded crawls, HXL structured extraction, retained screenshot evidence,
markdown conversion, collections, Firecrawl ingestion, and local semantic
retrieval over pgvector.

## Who

It serves operators and automation agents working on systems they own or are
explicitly authorized to test. Operators control deployment, credentials,
extractor changes, and human interaction sessions; clients consume the REST or
MCP contracts.

## Non-goals

- CAPTCHA solving, anti-bot bypass, stealth automation, or unauthorized access.
- A general browser-as-a-service or arbitrary private-network fetcher.
- Automated answer generation from retrieved passages.
- Multi-database portability or a SQLite runtime.
- A public hosted service. No language SDK is shipped; REST/OpenAPI and MCP are
  the supported programmatic surfaces.
