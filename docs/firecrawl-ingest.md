---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5 (Claude Code)"
  date: "2026-08-09"
---

# Firecrawl ingestion

Scrapper can accept pages rendered by [Firecrawl](https://firecrawl.dev) and store
them as durable, extractable documents. Firecrawl crawls broadly and quickly;
Scrapper keeps an auditable corpus and runs [HXL extractors](./extractors.md)
over it. This endpoint is the seam between the two.

## What an ingested capture is, and is not

A native capture asserts something specific: this service rendered the page in
its own credential-free browser, enforced [public-only network policy](./network-policy.md)
on the initial request, on every subresource, and on the final URL, and
classified the result against anti-bot challenges before storing a byte.

A Firecrawl-sourced page asserts none of that. A different engine fetched it,
possibly through a stealth proxy, with no subresource policy enforcement. Storing
it as an ordinary capture would silently void the guarantee every other capture
carries.

So an ingested page is stored through the *same* durable boundary — one
transaction writing the HTML, the capture row, its transition, and the extraction
outbox event — and is simultaneously recorded in `capture_provenance` as
externally sourced. Extraction and extractors run unchanged, because they read
stored HTML and do not care who fetched it. Absence of a `capture_provenance` row
is what still means "this service captured and validated this page".

This mirrors the [noVNC handoff](./novnc.md), which imports an operator-reviewed
page on that operator's authority. Same move, different authority.

## Enabling the endpoint

Set a shared secret in `.env`:

```bash
FIRECRAWL_INGEST_SECRET=a-long-random-string
```

An empty secret — the default — disables the endpoint entirely, returning `404`.
A deployment that never ingests therefore exposes no unauthenticated write path.

| Variable | Default | Meaning |
| --- | --- | --- |
| `FIRECRAWL_INGEST_SECRET` | (empty) | Shared HMAC secret; empty disables ingestion |
| `FIRECRAWL_INGEST_MAX_BYTES` | `10485760` | Largest accepted webhook body |

## Pointing a crawl at it

Give Firecrawl the same secret and request `rawHtml`:

```bash
curl -X POST http://localhost:3002/v2/crawl \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://example.com",
    "limit": 50,
    "scrapeOptions": { "formats": ["rawHtml"] },
    "webhook": {
      "url": "http://scrapper:5006/api/ingest/firecrawl",
      "events": ["page"]
    }
  }'
```

`rawHtml` is load-bearing. Scrapper stores HTML and derives text from it, so a
markdown-only delivery has nothing to store: those pages are skipped and counted
in `skipped`, not stored as empty captures. Firecrawl signs the body with the
secret configured on its side; both sides must match.

## What the endpoint does

`POST /api/ingest/firecrawl`

1. Rejects a body over `FIRECRAWL_INGEST_MAX_BYTES` with `413`.
2. Verifies the `X-Firecrawl-Signature` HMAC-SHA256 over the **raw** body in
   constant time. A missing or wrong signature is `401`.
3. Acknowledges non-page events (`crawl.completed`, and similar) without storing,
   so Firecrawl stops retrying them.
4. For each page: skips it unless it has both a source URL and HTML, and skips any
   URL that is not publicly routable — a signed webhook must not be able to write
   internal-network content into the corpus.
5. Stores the rest, returning each one's capture id and disposition.

Responses are `202` with per-page dispositions rather than a bare acknowledgement,
so an operator can tell an ignored delivery from a stored one without querying
afterwards:

| Disposition | Meaning |
| --- | --- |
| `ingested` | A new document was stored and queued for extraction |
| `duplicate` | The content store already held this exact `(url, hash)` |
| `replayed` | An earlier delivery of this `(job id, URL)` already created a capture |

## Idempotency

Firecrawl retries `crawl.page` on any non-2xx response, so redelivery is the
ordinary path rather than an edge case. Deliveries are idempotent per
`(source, source job id, URL)`: a repeat returns the capture the first delivery
created, reported as `replayed`.

A *later* crawl of an unchanged page is a different case — the job id differs, so
it reaches the content store and is rejected there by `(url, md5)`, recorded as a
failed capture with `duplicate_content`. That matches how a native re-capture of
unchanged content behaves.

## Limits worth knowing

- **Politeness is bypassed.** [Crawl politeness](./crawl-politeness.md) and
  `robots.txt` are enforced by Scrapper's own workers. Pages arriving here were
  fetched by Firecrawl under whatever pacing *it* used. If that matters for an
  engagement, configure it on the Firecrawl side.
- **No challenge classification.** An ingested page never enters
  `awaiting_human`; Firecrawl either got the page or it did not.
- **No screenshot evidence.** [Capture evidence](./capture-evidence.md) is
  produced by this service's own capture path.
