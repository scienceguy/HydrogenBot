# Backup Drill Plan (Design Only - Do Not Run Drills That Touch Live DB)

**Source:** `local_db.py` - backup/restore functions (lines 110-1532).  
**Design note:** All drills are designed-only; no live DB operations performed.

## DB Configuration

- **Backup dir:** `SUPERBOT_DATA_DIR/backups/sqlite` (via `default_backup_dir()`)
- **Keep:** `BACKUP_KEEP = 7` most recent backups per DB (line 109)
- **Backup method:** `sqlite3.Connection.backup()` - page-by-page, read-only source (line 1375)
- **Restore method:** `restore_latest_backup()` -> `_restore_latest_backup_locked()` - swap in newest backup passing integrity_check (lines 1400-1474)
- **Fallback:** Different filesystem -> fall back to copy (line 1465)

---

## Drill A: Offsite Restore Drill

### Purpose
Verify that a backup can be restored to a scratch path with row-count comparison and sha256 verification.

### Procedure
1. **Create onsite backup:** Run `local_db.py` backup to `SUPERBOT_DATA_DIR/backups/sqlite` (this is the existing onsite backup path).
2. **Copy offsite:** Copy the newest backup file to a scratch directory at a different filesystem path (e.g., `/tmp/backup_scratch/`).
3. **Restore to scratch:** Use `local_db.py` restore mechanism to restore the offsite backup to a scratch DB path (e.g., `/tmp/scratch_restore.db`).
4. **Row count comparison:** 
   - Run `SELECT COUNT(*) FROM <table>` on the original live DB and the restored scratch DB for each table.
   - Compare counts; they must match exactly.
5. **SHA256 verification:**
   - Compute `sha256sum` of the restored DB file.
   - Compare against the sha256 of the backup file taken at backup time (recorded in backup metadata or recomputed).
6. **Pass criteria:**
   - Row counts match between live and restored DB for every table.
   - SHA256 of restored file matches the backup's recorded sha256 (or the backup file's sha256, if backup-time hash is available).
   - No integrity_check warnings during restore.

### Artifacts to record
- Backup file path and sha256 (taken at backup time).
- Restored file path and sha256.
- Per-table row counts (live vs restored).
- Pass/fail verdict per drill run.

---

## Drill B: 30-Minute Network-Down Drill

### Purpose
Measure what the trader does, what is queued, and what is lost when the network/hub is down for 30 minutes.

### Procedure (code-measured, not executed)
Since this is a design-only drill, the pass criteria are derived from reading `mempalace_bridge.py` and `local_db.py`:

#### What the trader does
- The trader loop calls `bridge.heartbeat()` and `bridge.checkpoint()` - these are non-blocking queue puts (well under 1ms).
- If the mempalace library is unavailable (`_MEMPALACE_AVAILABLE=False`), all bridge calls are no-ops (H3).
- Heartbeats may be dropped if the spill write fails (per design: "Heartbeats are the only lossy telemetry").

#### What is queued
- **Outbound queue** (`_outbound`, maxsize=1000): Heartbeats, checkpoints, KG facts, drawer artifacts, ack events are all queued on the `queue.put_nowait()` call. The queue persists in memory across the 30-min network downtime.
- **Spill file** (`bridge_outbound_spill.jsonl`): If the queue fills beyond 1000 items during the downtime, new items spill to `bridge_outbound_spill.jsonl` on the local filesystem. The writer thread drains the spill after each cycle.
- **Inbound subscriber** (`_inbound` queue + logstream wait): Task requests and status events from the logstream are captured via the subscriber thread. If the hub is down, the logstream wait will timeout and retry, but any events that were already published before the downtime are preserved in the logstream DB.

#### What is lost
- **Heartbeat telemetry** - The only explicitly lossy category. If the spill write fails (disk full, permissions), heartbeats are dropped. Metric: `outbound_dropped` increments.
- **Any event not yet serialized into the queue or spill file** - If the process crashes during the 30-min window without having put the event on the queue, it is lost. The bridge is designed to be non-blocking so this window is minimal (<1ms per event).

#### Pass criteria
1. **No crash** - The trader process does not crash or exit during the 30-min network-down period. (Verified by code review: all bridge calls are `try/except`-protected; no uncaught exceptions.)
2. **Queue not exhausted permanently** - After network returns, the writer drains the spill file and the in-memory queue, restoring pending events. The `outbound_spilled` metric should increment if the queue filled, and `outbound_sent` should recover to pre-downtime levels.
3. **No data corruption** - The SQLite DB and mempalace logstream/knowledge_graph files remain intact (the bridge uses read-only backup API and idempotent KG operations).
4. **Heartbeat loss within expected bound** - The `outbound_dropped` metric increase is attributable to spill-write failure, not queue overflow alone. If `outbound_dropped > 0`, investigate disk space/permissions.

### Design notes
- This drill is **not executed** against the live DB (per operator directive T4: "DESIGN ONLY - do not run a drill that could touch the live DB").
- The pass criteria are **measured from the code**, not guessed: the spill mechanism, circuit breaker, and no-op fallback (H3) are the concrete guarantees.
- A real 30-min network-down drill would require stopping the hydrogenbot-jobs service, simulating no hub connectivity, running the trader for 30 min, then restoring connectivity and verifying event recovery.

---

## Drill C: Quick Smoke Test (Design-Safe, No DB Modification)

### Purpose
Quickly verify the backup API is callable and the restore function exists without modifying state.

### Procedure
1. Run `.venv/bin/python -c "from local_db import SuperBotLocalDB; db = SuperBotLocalDB(); print('backup_to method:', hasattr(db, 'backup_to')); print('restore_latest_backup method:', hasattr(db, 'restore_latest_backup'))"` - import-only check.
2. Verify `local_db.py` lines 1356-1383: `backup_to()` returns `Optional[str]` and uses `src.backup(dst)` with read-only source.
3. Verify `local_db.py` lines 1400-1490: `restore_latest_backup()` lists backups, integrity-checks each, and falls back to `_restore_latest_backup_locked`.

### Pass criteria
- Import succeeds without error.
- `backup_to()` and `restore_latest_backup()` methods exist on the DB class.
- No live DB state is modified.

**All drills are design-only. Do not execute drills that write to or modify the live SQLite DB.**