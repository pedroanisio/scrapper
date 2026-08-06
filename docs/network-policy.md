---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Fable 5 via Claude Code"
  date: "2026-08-06"
---

# Network Policy (SSRF Guard)

Scrapper renders untrusted third-party pages in a real browser. Without a
guard, any page could steer the browser at internal infrastructure — cloud
metadata endpoints, private RFC 1918 ranges, loopback services. The network
policy exists to make that impossible.

[← back to root README](../README.md)

## What is enforced

`PublicNetworkPolicy.validate()` (`src/services/network_policy.py`) accepts a
request only when **all** of the following hold:

| Condition | Violation |
|---|---|
| Scheme is `http` or `https` | `scheme must be http or https` |
| A hostname is present | `hostname is required` |
| No embedded credentials (`user:pass@`) | `embedded credentials are not allowed` |
| The hostname resolves | `hostname could not be resolved` |
| **Every** DNS answer is globally routable | `hostname must resolve only to public addresses` |

The last rule is deliberately strict: if a name resolves to a mix of public
and private addresses, the whole request is refused. A DNS-rebinding attacker
cannot slip a private answer past the check by pairing it with a public one.

Two enforcement points apply the policy:

1. **The navigation target**, checked in `capture_page` before the browser
   starts, and again against the final URL after redirects.
2. **Every sub-resource**, checked by the Chrome DevTools request guard in
   `Browser._enable_request_guard` — each paused request is validated before
   it is allowed to continue.

### Guard lifecycle and teardown

The sub-resource guard is armed by `fetch.enable` with `http://*` and
`https://*` patterns, so **every** request Chrome makes is paused until the
callback answers it. That callback runs on Selenium's websocket-listener
thread, not the capture thread — which makes its shutdown ordering
load-bearing.

Chrome keeps delivering queued `RequestPaused` events while the connection is
closing, and a capture is often torn down mid-load: the dual-track engine
abandons a driver as soon as it detects a challenge, which is precisely when
the paused-request queue is deepest. A callback that answered a request after
teardown reached a websocket that no longer existed.

`Browser` therefore disarms the guard explicitly:

- `_guard_active` is set when `fetch.enable` succeeds and cleared as the
  **first** statement of `close()` — before the connection is closed, leaving
  no window in which the callback believes it is live.
- The callback also verifies `self._devtools_connection is connection`, so a
  stale callback belonging to a superseded driver cannot answer requests or
  write `blocked_url` into a *retry's* capture state.
- Answering a paused request tolerates a dead connection. A request that can
  no longer be answered died with its browser; failing to answer it must not
  raise, because an exception escaping the callback kills the listener thread
  and every still-paused request then goes unanswered.

A disarmed guard is inert, not permissive: it stops answering requests
entirely rather than continuing them unvalidated. No request is ever allowed
through without passing the policy.

## Resolution failure is not an SSRF signal

`UnresolvableDestination` is a subclass of `UnsafeDestination` raised when a
hostname has **no DNS answer at all**. The distinction matters because the
two conditions carry different risk:

- *Resolves to a private address* — a genuine SSRF attempt. Always blocks.
- *Does not resolve* — a reachability failure. A name that resolves to
  nothing cannot reach an internal network.

The two enforcement points treat the subtype differently:

| Where | Private/mixed answer | No answer at all |
|---|---|---|
| Navigation target | `blocked_by_policy` | `blocked_by_policy` (capture cannot proceed) |
| Sub-resource | `blocked_by_policy` — capture fails | Request fails alone; capture continues |

### Why sub-resources are treated leniently

News and media pages load dozens of third-party beacons, ad hosts, and
analytics endpoints. Any one of them may fail DNS — permanently (a dead
tracker), environmentally (upstream DNS filtering in the container), or
transiently. Before this distinction existed, a single unresolvable beacon
turned a perfectly good capture into `blocked_by_policy`.

A concrete case: `https://valor.globo.com/...` failed to capture because the
page requested `globo-ab.globo.com`, an A/B-testing host that does not
resolve from inside the capture container. The article itself rendered fine.
The capture now succeeds, and the unresolvable host is reported rather than
fatal.

The SSRF guarantee is unchanged. The failed sub-resource is still refused —
Chrome receives `NAME_NOT_RESOLVED` and fetches nothing. Only the *verdict on
the overall capture* changed.

## Observability

Successful captures report the third-party URLs that failed to resolve:

- `CaptureObservation.unresolved_resources` — a deduplicated tuple, capped at
  `MAX_RECORDED_UNRESOLVED` (20) entries per capture.
- `capture_jobs.unresolved_resources` — persisted JSON, empty for queued and
  fully resolved captures.
- **REST**: `GET /api/captures/{capture_id}` always returns the list after the
  asynchronous `202 Accepted` submission.
- **MCP**: `get_capture` returns the same persisted list; `scrape_url` returns
  an empty list with queued metadata because rendering has not started yet.

Blocked captures now name the offending destination and the specific rule it
violated, instead of a bare verdict:

```
Navigation attempted a non-public destination:
http://169.254.169.254/latest/meta-data (hostname must resolve only to public addresses).
```

This message reaches the admin UI banner through `_api_detail`, so an
operator can see *which* of a page's many requests tripped the guard.

## Examples

```bash
# Capture a page that loads a dead tracker — the capture now succeeds
curl -s -X POST localhost:5006/api/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://valor.globo.com/carreira/noticia/..."}' | jq .capture_id
# then poll for the terminal outcome
curl -s localhost:5006/api/captures/42 \
  | jq '{state, error_code, unresolved_resources}'
# {"state": "ready", "error_code": null,
#  "unresolved_resources": ["https://globo-ab.globo.com/..."]}

# The unresolvable host is visible over MCP:
#   scrape_url  -> {"status": "accepted", "capture_id": 42, ...}
#   get_capture -> {"state": "ready",
#                   "unresolved_resources": ["https://globo-ab.globo.com/..."]}

# Attempt an internal destination — submission is durable, then policy refuses it
curl -s -X POST localhost:5006/api/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "http://169.254.169.254/latest/meta-data"}' | jq .capture_id
curl -s localhost:5006/api/captures/43 | jq '{state, outcome, error_code, message}'
# {"state": "failed", "outcome": "blocked_by_policy",
#  "error_code": "unsafe_destination", "message": "..."}
```

## Configuration

There is none, by design. The policy is not tunable: no allowlist, no
"disable SSRF check" flag. Loosening it would be a security decision that a
configuration file should not be able to make silently.

## Testing

- `tests/test_network_policy.py` — the policy itself, including that private
  addresses, malformed URLs, and bad schemes never raise the lenient subtype.
- `tests/test_browser.py` — the request guard: unresolvable sub-resources do
  not set `blocked_url`; private ones still do; the unresolved list is
  deduplicated and bounded. Also the teardown race — events arriving after
  `close()` are dropped without raising, a stale callback cannot condemn a
  retry, and a concurrent drain during `close()` never kills the listener
  thread.
- `tests/test_capture.py` — blocked messages name host and reason;
  unresolved sub-resources ride along on a successful capture.
- `tests/test_api.py`, `tests/test_mcp_server.py` — both surfaces expose
  `unresolved_resources` consistently.
