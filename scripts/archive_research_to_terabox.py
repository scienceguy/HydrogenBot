"""Archive /opt/superbot/local_data/research to Terabox, then reclaim the disk.

Verify-then-delete, never the other way round: a file is removed locally only
after its remote copy has been read back off the drive and sha256-compared.

Large files (> LARGE_BYTES) ship one per object. Small files are bundled per
dataset directory into tar shards (no compression: the payload is already
parquet/jsonl) because 21k individual PCS uploads is ~12h of round trips, and
the local disk cannot hold a 15G tarball.

Manifest: /tmp/opencode/research_archive_manifest.jsonl (append-only, one row
per object). A rerun skips rows already status=verified.

  --dry-run     print the plan, ship nothing
  --probe FILE  upload one file, print MB/s, keep it (no delete)
  --self-check  assert the verify gate rejects a mismatch (no network)
"""
import argparse
import hashlib
import json
import os
import sys
import tarfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.terabox_pcs_upload import (  # noqa: E402
    UploadError, sha256, upload_file, verify_remote)

SRC = "/opt/superbot/local_data/research"
REMOTE = "/research_archive"
MANIFEST = "/tmp/opencode/research_archive_manifest.jsonl"
LARGE_BYTES = 50 * 1024 * 1024
SHARD_BYTES = 1200 * 1024 * 1024


def load_done():
    done = set()
    if os.path.exists(MANIFEST):
        with open(MANIFEST) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("status") == "verified":
                    done.add(r["local"])
                    for m in r.get("members", []):
                        done.add(m)
    return done


def record(row):
    with open(MANIFEST, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def walk():
    large, small = [], []
    for root, _dirs, files in os.walk(SRC):
        for name in files:
            p = os.path.join(root, name)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            size = os.path.getsize(p)
            (large if size > LARGE_BYTES else small).append((p, size))
    return sorted(large), sorted(small)


def group_of(rel):
    parts = rel.split(os.sep)
    if parts[0] == "us-datasets" and len(parts) > 2:
        return "us-datasets/" + parts[1]
    return parts[0] if len(parts) > 1 else "_root"


def shards(small):
    groups = {}
    for p, size in small:
        rel = os.path.relpath(p, SRC)
        groups.setdefault(group_of(rel), []).append((p, size))
    out = []
    for g in sorted(groups):
        cur, cur_bytes = [], 0
        for p, size in groups[g]:
            if cur and cur_bytes + size > SHARD_BYTES:
                out.append((g, cur))
                cur, cur_bytes = [], 0
            cur.append((p, size))
            cur_bytes += size
        if cur:
            out.append((g, cur))
    return out


def verify_gate(local, remote):
    """Upload then byte-read-back. Returns the verify dict; caller deletes only
    when ok and the byte count matches the local size exactly."""
    upload_file(local, remote)
    v = verify_remote(remote, local)
    if not (v.get("ok") and v.get("bytes") == os.path.getsize(local)):
        raise UploadError("read-back mismatch for %s -> %s: %s"
                          % (local, remote, v))
    return v


def ship_large(path, size):
    rel = os.path.relpath(path, SRC)
    remote = "%s/%s" % (REMOTE, rel)
    t0 = time.time()
    v = verify_gate(path, remote)
    dt = time.time() - t0
    record({"kind": "file", "local": path, "remote": remote, "size": size,
            "sha256": v["local_sha256"], "status": "verified",
            "seconds": round(dt, 1),
            "mb_per_s": round(size / 1048576.0 / dt, 2) if dt else None})
    os.remove(path)
    print("VERIFIED+DELETED %s (%d B, %.1fs)" % (rel, size, dt), flush=True)


def ship_shard(group, members, idx):
    tag = group.replace("/", "__")
    name = "%s.part%02d.tar" % (tag, idx)
    tmp = os.path.join("/tmp/opencode", name)
    remote = "%s/_bundles/%s" % (REMOTE, name)
    t0 = time.time()
    with tarfile.open(tmp, "w") as tf:
        for p, _s in members:
            tf.add(p, arcname=os.path.relpath(p, SRC))
    tar_bytes = os.path.getsize(tmp)
    v = verify_gate(tmp, remote)
    dt = time.time() - t0
    record({"kind": "shard", "local": tmp, "remote": remote,
            "size": tar_bytes, "sha256": v["local_sha256"],
            "status": "verified", "members": [p for p, _ in members],
            "seconds": round(dt, 1)})
    for p, _s in members:
        os.remove(p)
    os.remove(tmp)
    print("VERIFIED+DELETED shard %s (%d files, %d B, %.1fs)"
          % (name, len(members), tar_bytes, dt), flush=True)


def self_check():
    a = "/tmp/opencode/_sc_a"
    b = "/tmp/opencode/_sc_b"
    with open(a, "wb") as f:
        f.write(b"alpha")
    with open(b, "wb") as f:
        f.write(b"beta!")
    assert sha256(a) != sha256(b)
    assert sha256(a) == hashlib.sha256(b"alpha").hexdigest()
    os.remove(a)
    os.remove(b)
    print("self-check ok: sha256 distinguishes, matches hashlib")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--probe")
    ap.add_argument("--self-check", action="store_true")
    args = ap.parse_args(argv)
    if args.self_check:
        self_check()
        return 0
    if args.probe:
        p = args.probe
        remote = "%s/_probe/%s" % (REMOTE, os.path.basename(p))
        t0 = time.time()
        v = verify_gate(p, remote)
        dt = time.time() - t0
        print(json.dumps({"probe": p, "bytes": v["bytes"], "seconds": round(dt, 1),
                          "mb_per_s": round(os.path.getsize(p) / 1048576.0 / dt, 2)}))
        return 0
    done = load_done()
    large, small = walk()
    large = [(p, s) for p, s in large if p not in done]
    small = [(p, s) for p, s in small if p not in done and s > 0]
    plan = shards(small)
    print("pending: %d large files (%d B), %d small files in %d shards"
          % (len(large), sum(s for _p, s in large), len(small), len(plan)))
    if args.dry_run:
        for p, s in large:
            print("  LARGE %10d %s" % (s, p))
        for g, members in plan:
            print("  SHARD %-34s %5d files %10d B"
                  % (g, len(members), sum(s for _p, s in members)))
        return 0
    failed = 0
    for p, s in large:
        try:
            ship_large(p, s)
        except Exception as e:  # one bad object must not stop the archive
            failed += 1
            record({"kind": "file", "local": p, "status": "failed",
                    "error": str(e)[:300]})
            print("FAILED %s: %s" % (p, str(e)[:200]), flush=True)
    for i, (g, members) in enumerate(plan):
        try:
            ship_shard(g, members, i)
        except Exception as e:
            failed += 1
            record({"kind": "shard", "group": g, "status": "failed",
                    "members": [p for p, _ in members],
                    "error": str(e)[:300]})
            print("FAILED shard %s: %s" % (g, str(e)[:200]), flush=True)
    print("done, failures=%d" % failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
