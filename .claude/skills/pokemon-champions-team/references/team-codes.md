# Public team-code lookup

> **Operational status**: Since game 1.3.0+ blocks fresh guest `/auth/login` (`11200`), live official network lookups on the public Web service are currently unconfigured (`503 not_configured`) pending the saved-session recovery plan below. `--cache-only` local cache reads and the `team-code.v1` contract remain active.

`team.py code <ten-character-code> --format json` resolves one explicitly supplied public code.
`--cache-only` forbids network access. `team.py code-status` is an operator diagnostic, not a Web DTO.
The Python interface is `team_codes.lookup(code, network=True, scenario="interactive")`.

Only one explicit code is accepted per command or Web import. No batch lookup command or public
batch transport is provided. Source enrichment remains an operator-controlled internal workflow.

Success: `{schema:"team-code.v1",code,team,cache:{hit,fetched_at}}`. `team` uses canonical
English entity names, six complete members and Champions SP. Its `format`, `season`, `rule` and
`provenance` remain null: the official query does not establish competitive context or ownership.
Consumers supply format from their existing selector and validate against their chosen context.

Failures follow the common `ok:false/query/error` contract. Domain codes are `bad_input`,
`not_configured`, `dependency_unavailable`, `cache_miss`, `busy`, `rate_limited`, `circuit_open`,
`not_found`, `maintenance`, `authentication_failed`, `tutorial_required`, `version_changed`,
`upstream_rejected`, `network_error`, `invalid_response`, `state_unavailable`.
`error.details.schema` is `team-code.v1`; retryable refusals may include `retry_after_seconds`.
No exception includes the guest identity, token, cookie, session ID or raw official response.

## Host setup

Install `requests>=2.31` and `cryptography>=43` for network lookup. Other team commands remain
usable without these optional packages. Store private guest credentials such as
`PCUI_TEAMCODE_GUEST_UUID` in `~/.pokemon-champions/secrets.enc` and non-secret host settings in
`~/.pokemon-champions/config.env` (legacy `pc.env` remains readable for backward compatibility;
never write credentials back to plaintext files). Environment variables override
the same namespace. No built-in or upstream-account fallback exists.

`PCUI_TEAMCODE_STATE_DIR` defaults to `~/.pokemon-champions/team-code`, outside checkout and release
payloads. On a service host set it to a persistent directory writable by the service user.

One identity must have one official-query host. Other workstations can set
`PCUI_TEAMCODE_GATEWAY_URL=https://<your-service>/api/team/code` and optionally
`PCUI_TEAMCODE_GATEWAY_KEY` to that service's operational smoke key. Remove their local guest UUID.
The gateway accepts only a single code over HTTPS, refuses redirects, keeps the original cache
timestamp and never guesses format/season/rule. Single-code callers use that same endpoint;
the central host remains the authority for the identity's total budget and circuit breaker.
Local cache-only queries never contact the gateway. These settings are private operator configuration.

The official-query host's state is outside checkout and release
payloads. Every caller using one identity on a host must share this directory. Multiple hosts must
use distinct identities or route through one query host; copying one identity to independent hosts
does not produce a distributed limit. Do not sync the state DB or secret into Git/public assets.

All scenarios share an SQLite reservation/lease, rolling hour/day budgets, cache and circuit breaker.
Only cache misses consume network budget; each lookup creates a new short-lived session and makes
at most the fixed token/login/search sequence, with no automatic retry or registration call.
Concurrent different-code misses return busy. A successful canonical result is cached for one day;
missing codes are cached for one hour. Stale entries are never returned as fresh. Mapping changes
invalidate cache entries. Rejected authentication/tutorial/version blocks new requests for one day;
maintenance/unknown rejection for fifteen minutes, HTTP 429 for one hour, network errors for a minute.
Fresh cached results remain usable while the circuit is open.

Operator-only settings (positive integers): `PCUI_TEAMCODE_INTERVAL_SECONDS` (10),
`PCUI_TEAMCODE_HOURLY_LIMIT` (60), `PCUI_TEAMCODE_DAILY_LIMIT` (300),
`PCUI_TEAMCODE_CACHE_SECONDS` (86400), `PCUI_TEAMCODE_BATCH_LIMIT` (20).
These are conservative local policy choices, not known official quotas. No caller, including an
owner or AI tool, bypasses the shared official-service controls. UI copy does not expose limits.
Online operators can set `PCUI_TEAMCODE_VISITOR_DAILY_LIMIT` (10) for explicit lookups per
visitor/device and IP, including cache hits and QA/diagnosis imports. A separate minute bound
limits bursts. Clearing cookies does not reset the IP count; IPv6 addresses share their /64 count.
Owner/tester access bypasses visitor accounting only, never upstream policy or worker capacity.
An HTTP 429 returned by the gateway is not promoted to a new hour-long circuit on
the forwarding workstation: the gateway owns official backoff, while the local
interval, budget and in-flight lease still apply. Operators can run the native
Python lookup on that query host without traversing the public HTTP boundary;
reuse its private identity configuration and state directory.
`PCUI_TEAMCODE_BATCH_LIMIT` bounds internal source enrichment; it does not enable a public batch API.
`PCUI_TEAMCODE_CLIENT_VERSION` pins the client version (floor verified as 1.3.1, the current
US App Store release; since game 1.3.1 the resolver rejects 1.2.3 and 1.3.0 with 9901 at
get-token); changing it does not repair an incompatible protocol, mapping or the login-side
11200 refusal. Version rejections are not an invitation to enumerate versions.

## Consumer boundaries

Web import transport accepts `{code,format}`. Arrays, batch options, state overrides
and force-refresh flags are rejected. The same single-code resolver is used by explicit text
submissions for imports, diagnosis and actual-set matchups; typing never performs an official lookup.
The QA tool accepts only one code literally supplied in the current question and has no discovery
or enumeration tool. All imports preserve the current team until the complete result is accepted.

Source enrichment binds all six exact species and every already known configuration field. It fills
configuration only; source authorship, performance, season and rule remain independent evidence.
Conflicts preserve the source row. Pipeline network lookups are opt-in and bounded; normal refresh
uses fresh shared cache only. POCH's code evidence has its own digest-bound staging lane; it does not
claim an image/model review. See the development source README for staging operations.

## Saved-session recovery plan (pending iOS capture verification)

Since game 1.3.0+ enforces strict integrity checks at `/auth/login` (`11200`), third-party PC/mobile clients can no longer bootstrap fresh guest sessions independently. Upstream `v1.1.16–v1.1.19` demonstrated an alternative central-gateway path that avoids `/auth/get-token` and `/auth/login`:

- **Session continuation & raw-AES `sid` rotation**: seed the central query host with one legitimately logged-in dedicated-account snapshot `{token, sid, udVer, cookies, body, headers, sexp}` stored exclusively in `0600` private host state (never in Git, public packs, desktop installers, or APKs). Each `/api/trainingcode/search` call holds a strict serial lock, sends only `search`, decrypts the outer rotated `sid` (60-byte UTF-8) via **raw AES-256-CBC (no gzip)** using the request's old `sid`/`token`, response `X-PKB-DMY-VAL`, and decrypted `udVer`, then atomically persists the rotated `{sid, udVer, cookies, sexp}` even if downstream entity mapping rejects the payload.
- **Mapping alignment**: upgrade `data/team-code/entity-map` from v18 to **Master Data v20** (428 forms, 536 move IDs, 228 abilities, 178 items, 25 natures) and keep canonical resolution anchored to the sibling dex.
- **Capture prerequisite & open verification gates**:
  1. Android (`targetSdk 36`) ignores user-installed CAs (requiring root / Conscrypt APEX mount to capture HTTPS); because the official host uses no client-side SSL pinning, test **non-jailbroken iOS** (`pla=2`, manually trusted root CA profile) with a dedicated account to extract the initial session snapshot.
  2. Measure actual `sexp` semantics and real idle/active session TTL (undocumented upstream) before deciding whether to re-enable production `/api/team/code` and whether manual re-seeding cadence is acceptable.

## Attribution

Wire protocol and v18 numeric entity mapping are adapted from
[Pokemon-Champions-dmg_cal](https://github.com/crazylei12/Pokemon-Champions-dmg_cal), MIT,
revision `2d1a2cdb11701ccc2afe0fb1169d9976aa665ea2`. License: `team-code-upstream-LICENSE`.
The mapping is an ID translation table; battle facts and canonical names still come from the sibling dex.
