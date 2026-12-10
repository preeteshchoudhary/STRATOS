# Phase 1 verification · 6 December 2026

**Result: passed on the project owner’s Mac using Docker Desktop and Docker Compose v5.8.1.** The owner ran the live suite against a disposable PostgreSQL database and Go API. The successful terminal output was supplied in the project conversation.

| Live acceptance group | Observed result |
| --- | --- |
| Startup, migration replay and database privilege boundary | Passed |
| Authentication, membership, input validation and tenant isolation | Passed |
| Approved source, request idempotency, event replay, durable delivery and stale-worker fencing | Passed |
| Concurrent writes, audit, restart persistence and token revocation | Passed |
| Migration drift rejection | Passed |

The first host verification recorded successful offline, Compose, Docker Engine and Go checks before timing out during a restart probe. The acceptance harness was corrected to rediscover the published port after restarts. The updated offline suite passed 29 tests. The owner then ran `make acceptance` successfully. These results came from separate runs.

## Scope of the deployment evidence

The queue test uses real PostgreSQL transactions and the real HTTP API. It deliberately simulates a worker lease expiring and checks that an obsolete worker cannot publish a state change. The suite does not contact an external Git repository, build or sign an image, or start a tenant container.

Phase 2 remains open until an approved commit passes the real build, scan, signing, runtime verification and application readiness steps. The current workers require a configured private registry, signing and verification keys, a dedicated rootless BuildKit service and an enrolled rootless Linux Docker node with cgroup v2 enforcement.
