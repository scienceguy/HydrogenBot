"""
SQLite WAL Pragmas for Durable Ledger (T17-XX)

Research finding: Setting WAL mode and pragmas improves durability of
local SQLite databases under crash conditions and network partitions.

Key pragmas:
- journal_mode=WAL: Write-Ahead Logging for crash resilience
- synchronous=full: Full sync for maximum durability (slower but safe)
- cache_size=-64KB: Reasonable cache size
- temp_store=MEMORY: Temp tables in memory for performance

Usage:
    import sqlite3
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=full")
    conn.execute("PRAGMA cache_size=-65536")
    conn.execute("PRAGMA temp_store=MEMORY")

Best practices:
1. Always WAL mode for concurrent read/write
2. synchronous=full for critical data (settlement records)
3. synchronous=NORMAL for non-critical data (price history)
4. WAL auto-checkpoint every 1000 frames
5. Use context managers for connection lifetime
"""

