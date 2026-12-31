# ADR-0016: WAL Mode and One Write Path

- Status: Accepted (issue #197)
- Date: 2026-12-31

## Context

On 2026-12-31 every display request failed for 4.7 hours, until a restart. Two connections in
one process write to the database: the server's shared connection (requests, admin actions,
local scans) and the reference sync worker's own.

1. A scan's write failed with `database is locked` while a request's read was in progress on
   the shared connection. Python had already sent `BEGIN`, so the connection kept an open
   transaction and its read lock.
2. In rollback-journal mode a commit waits for readers. The worker's commit timed out on that
   lock, and nothing rolled it back, so it kept a lock that blocks everyone.
3. Neither side could finish, and no code path rolled either back.

`/health` never touched the database, so Docker reported the container healthy.

## Decision

- **One write path.** Every write outside startup and migrations runs in
  `write_transaction(connection)` (`storage/transactions.py`). It commits, or rolls back on any
  failure, including a failed `BEGIN` or `COMMIT`. A test fails if other code commits.
- **One writer at a time on the shared connection.** Every write there holds `write_lock`,
  including each write of a local scan (one write at a time, never the whole scan).
- **Loops and request handlers roll back too.** The worker, the scan and photo rotation release
  their connection after any failure, in case a future write misses the first rule.
- **WAL mode.** `initialize_database` sets `journal_mode=WAL`. It is a property of the file,
  not the schema, so there is no schema version. If it cannot be set, FrameFlow logs a warning
  and continues. `synchronous` stays FULL and the busy timeout stays 5 seconds.
- **Backups are single files.** Copies FrameFlow writes are switched to `journal_mode=DELETE`.
- **`/health` tests a write.** It takes and releases the write lock on a fresh connection
  (1 second timeout, cached for 5 seconds) and returns 503 with no detail when it cannot.
- **`/health` also watches the shared connection.** In WAL mode it can be stuck alone, while a
  fresh connection writes. `write_transaction` records each outcome on the server's connection.
  `/health` is 503 once every write there has failed for at least 60 seconds, first failure to
  latest, with no success between, and the latest is at most 300 seconds old. One success
  clears it. The age limit stops two stray failures in a quiet night, when nothing else writes,
  from reporting an outage until morning. The worker's connection does not count.

WAL alone does not fix this: the reproduction test also fails in WAL mode without the rollback,
because the shared connection keeps a stale read snapshot and can never write again.

## Consequences

- A failed write costs one request, scan or poll, not the service.
- Reads never block a commit. Writers still wait for each other.
- `-wal` and `-shm` files sit next to the running database. A restore must move them aside, and
  only processes on one kernel may share the file: no host `sqlite3` on a container's database.
- An image from before this ADR opens a WAL database as it is, so rolling back needs no
  conversion.
- An unhealthy container is reported, not restarted: Docker Compose does not do that, and an
  automatic restart was declined.
- One connection shared across threads stays. Replacing it is a separate decision.
