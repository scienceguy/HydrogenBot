"""
Python Atomic Fsync for Directory Durability (T17-XX)

Research finding: Proper fsync ordering prevents data corruption
when writing to directories under crash conditions.

Key findings:
1. os.fsync() on file fd ensures data reaches storage
2. os.fsync() on directory fd ensures directory entry reaches storage
3. Order matters: file fsync BEFORE directory fsync
4. Use os.O_SYNC flag for truly synchronous writes (performance tradeoff)
5. fsync on parent directory after writing child file is critical

Implementation pattern:
    def atomic_write(path, data):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, data)
            os.fsync(fd)  # Ensure data on file
        finally:
            os.close(fd)
        # Critical: fsync parent directory to persist the new entry
        parent = os.path.dirname(path)
        if parent:
            parent_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
"""

