---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "OpenAI Codex (GPT-5)"
  date: "2026-08-19"
last_verified: "2026-08-19"
release: "2.3.0"
---

# Human interaction over noVNC

Scrapper can pause a capture at `awaiting_human` and let an authorized operator
work in a short-lived visible browser. The flow uses noVNC, Xvfb, x11vnc, and
websockify. It does not call an external solver and does not solve or bypass CAPTCHAs.
A challenge may remain after human action. Use this capability only
for targets you own or are explicitly authorized to test.

## Lifecycle and trust boundaries

1. The normal credential-free capture service classifies a full-page challenge,
   discards its HTML, and advances the durable capture to `awaiting_human`.
2. REST, MCP, or the admin UI creates one linked `interaction_sessions` row.
3. The separate credential-free interaction service starts one visible Chromium
   session and creates a random, session-scoped websockify token.
4. The caller receives the complete `viewer_url` once. The URL and token are
   return-once secrets: neither is written to SQLite or PostgreSQL, returned by
   the status endpoint, or replayed by MCP.
5. Resolve takes a fresh snapshot and runs the normal network-policy and page
   classifier. Accepted HTML, the `captured` transition, and the extraction
   outbox event commit atomically. If the challenge may remain, resolve returns
   a conflict, the interaction stays active, and no HTML is stored.
6. Resolve, cancellation, expiry, or service failure closes Chromium and revokes
   the viewer token. An in-process timer performs expiry even if no later API
   request arrives. The default lifetime is 600 seconds, configurable from 60
   to 3600 seconds.

The interaction service has no database or RabbitMQ credentials. Raw VNC is
listened for only inside its container. Compose publishes noVNC on
`127.0.0.1:6080`, so a remote operator needs an SSH tunnel or a trusted,
authenticated TLS reverse proxy.
For a local operator the viewer is therefore reached through `localhost:6080`.

## Configuration

Generate independent secrets and place them in `.env` without printing them in
application logs:

```bash
INTERACTION_SERVICE_TOKEN=$(openssl rand -hex 32)
INTERACTION_OPERATOR_TOKEN=$(openssl rand -hex 32)
```

| Variable | Used by | Purpose |
| --- | --- | --- |
| `INTERACTION_SERVICE_URL` | web API | Private controller URL; Compose sets `http://interaction:5020` |
| `INTERACTION_SERVICE_TOKEN` | web API, interaction service | Bearer credential for the private controller; never use it as the operator credential |
| `INTERACTION_OPERATOR_TOKEN` | REST clients, MCP/admin deployment | Required in `X-Interaction-Token` for public interaction endpoints |
| `INTERACTION_SERVICE_REQUEST_TIMEOUT` | web API | Timeout for private controller calls; default `30` seconds |
| `INTERACTION_SESSION_TTL_SECONDS` | web API, interaction service | Session lifetime, `60`–`3600`; default `600` |
| `NOVNC_PUBLIC_URL` | interaction service | Operator-reachable viewer base; default `http://127.0.0.1:6080/vnc.html` |
| `NOVNC_TOKEN_FILE` | interaction service | Ephemeral websockify token map in tmpfs; Compose fixes `/run/scrapper/novnc.tokens` |

`INTERACTION_SERVICE_TOKEN` and `INTERACTION_OPERATOR_TOKEN` must be different.
Compose refuses to start `web`, `interaction`, or `admin` when the required
tokens are absent. Keep the default localhost binding unless an authenticated
TLS ingress is deliberately configured.

## Start and use the flow

First submit and poll a capture normally. Continue only when its state is
`awaiting_human` and its outcome is `challenge_detected`.

### Admin

Open `/captures/{capture_id}` in the Flask admin, choose **Start visible browser**,
and open the returned URL. After acting in noVNC, choose **Resolve and import**.
Choose **Cancel interaction** if the attempt should stop. The viewer URL appears
only in the immediate start response; refreshing the page cannot recover it.

### REST

Every interaction request requires the operator header:

```bash
curl -fsS -X POST \
  http://localhost:5006/api/captures/18/interaction-sessions \
  -H "X-Interaction-Token: $INTERACTION_OPERATOR_TOKEN"
```

The `201` response contains non-secret metadata and a sensitive viewer URL:

```json
{
  "session_id": "6d10c7b8a17a45c394bd487c4e095dc8",
  "capture_id": 18,
  "state": "active",
  "expires_at": "2026-08-06T20:20:00Z",
  "viewer_url": "http://127.0.0.1:6080/vnc.html?autoconnect=true&resize=scale&path=websockify%3Ftoken%3D..."
}
```

Do not log, persist, paste into tickets, or send the `viewer_url` to an agent.
Open it only in the authorized operator's browser. Metadata can be read later
without replaying the viewer secret:

```bash
curl -fsS http://localhost:5006/api/interaction-sessions/SESSION_ID \
  -H "X-Interaction-Token: $INTERACTION_OPERATOR_TOKEN"
```

After human action, resolve and import:

```bash
curl -fsS -X POST \
  http://localhost:5006/api/interaction-sessions/SESSION_ID/resolve \
  -H "X-Interaction-Token: $INTERACTION_OPERATOR_TOKEN"
```

A successful response includes the resolved session, `captured` capture metadata,
and `content_id`. HTTP `409` means the challenge is still present or the
lifecycle conflicts; `410` means the session expired. Cancel an active session:

```bash
curl -fsS -X DELETE \
  http://localhost:5006/api/interaction-sessions/SESSION_ID \
  -H "X-Interaction-Token: $INTERACTION_OPERATOR_TOKEN"
```

### MCP

The stdio MCP server exposes the same use cases:

```text
→ start_capture_interaction {"capture_id": 18}
← {"session_id": "…", "state": "active", "viewer_url": "http://…",
   "viewer_url_sensitive": true}

→ get_interaction_session {"session_id": "…"}
← {"session_id": "…", "capture_id": 18, "state": "active", …}

→ resolve_capture_interaction {"session_id": "…"}
← {"session": {"state": "resolved", …},
   "capture": {"state": "captured", …}, "content_id": 42}

→ cancel_capture_interaction {"session_id": "…"}
← {"session_id": "…", "state": "cancelled", …}
```

An MCP client must deliver the sensitive start result to an authorized human;
the model must not attempt to operate the challenge or retain the URL.

## Remote access with an SSH tunnel

Keep Compose bound to localhost on the server and forward it locally:

```bash
ssh -N -L 6080:127.0.0.1:6080 operator@scrapper-host
```

Use the returned viewer URL in the same machine's browser. If
`NOVNC_PUBLIC_URL` names a different local port or trusted hostname, configure
it to match the operator-visible route before the session starts. For shared
deployments, terminate TLS and require authentication at the reverse proxy;
never expose raw VNC or unauthenticated noVNC publicly.

## Troubleshooting and recovery

- `401`: the `X-Interaction-Token` is absent or does not match
  `INTERACTION_OPERATOR_TOKEN`.
- `409` on start: the capture is not challenge-blocked, or it already has an
  open requested/active interaction.
- `409` on resolve: the challenge may remain. Continue manually only while
  authorized, or cancel; do not add an automated solver or retry loop.
- `410`: the TTL elapsed. The token is revoked; start a new interaction only if
  the capture and authorization still justify it.
- `502`/`503`: inspect `interaction` health and controller logs. Public errors
  are sanitized and never include controller exceptions or viewer secrets.
- noVNC disconnects: verify the exact return-once URL, the session TTL, the SSH
  tunnel, and `docker compose ps interaction`. A refreshed status response
  intentionally cannot regenerate the URL.
- Chromium descendants remain after a session closes: verify the resolved
  Compose configuration retains `init: true` for `interaction`. The init
  process must reap browser children between sessions; do not remove it while
  the container keeps a finite PID limit.
- Successful resolve but no text yet: poll the capture through `captured →
  extracting → ready`; interaction resolve commits an outbox event but does not
  perform extraction inside the operator request.

## Validation and rollback

Run `make check`, then build and inspect the deployment with
`docker compose config --quiet` and `docker compose up --build -d`. Validate an
authorized deterministic challenge fixture end to end, confirm the token file
becomes empty after close, confirm no zombie Chromium processes remain, and
remove only the test records created by the validation.

For rollback, stop `web` and `interaction` together so no manual snapshot is in
flight. The additive `interaction_sessions` table can remain; older releases
ignore it. Account for every active session and unpublished outbox row before
switching versions.
