# ADR 1 · Local control-plane foundation

Accepted for phases 0 and 1. Use Go 1.26.11 with net/http, pgx v5.13.0 and PostgreSQL 16.16. Standard-library method-aware routing covers this small surface. PostgreSQL commits and conditional updates provide durable ordering without a second coordinator. A single Go module builds the API and its local operator commands. Keeping the migration runner in this binary ties an executable to its expected schema. Compose grants database administration only to the migration and operator processes. Runtime consumers and Redis Streams enter the design when the first durable jobs exist.

Define registration and heartbeat as versioned Protobuf RPCs now. Binding them to a running service requires mTLS, enrollment and durable fencing. Introducing those operations before the runtime phase would create an unaudited execution boundary. Add database tables with each owning feature so a table's constraints and its writer can be tested together.
