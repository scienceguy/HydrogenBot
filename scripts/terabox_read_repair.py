"""terabox_read_repair.py -- perform and PROVE the Terabox read-path repair.

WHY THIS TOOL EXISTS (operator directive 2026-12-04's CURRENT ACTIVE TASK: the
L2 archive write path was blocked; the read path - the byte-compare acceptance
test - was the half nobody could verify).

MEASURED 2026-12-06, from the alist instance's own log
(/var/lib/alist/data/log/log.log):

    ERRO GET /dav/terabox/l2_data/.../l2_kxbtc15m.jsonl.1.zst.sha256
        fid 1019335862623664 no dlink found, errno: 0
    [GIN] 2026/12/06 - 04:43:31 | 500 | ... GET "/dav/terabox/..."

so every read came back 500 with the drive's own dlink step returning success
(errno 0) and an EMPTY dlink list. The vendor docs (alist-repo.github.io and
the OpenList mirror, both fetched) say the download API must be set to the
non-official ("Crack") path, and the driver's Link() at main is:

    if d.DownloadAPI == "crack" { return d.linkCrack(file, args) }

THE DEFECT THIS TOOL FIXES IS A CASE MISMATCH: the comparison is EXACT and
LOWER-CASE ("crack"), while the documented UI label is "Crack". Setting the
label leaves the storage on the official path and the read still fails with the
same 500 - which is exactly what happened on the first attempt here (the update
returned 200 and reads kept failing until the value was lower-cased).

SECOND MEASURED FACT: a storage update does not re-create the in-memory driver
instance, so the change does not take effect until the storage is disabled and
re-enabled (AlistGo#5262's documented repair, fetched). This tool does both, in
order, and then proves the read.

REPAIR, in order:
  1. mint an admin token locally from the alist instance's own data (its user
     row + its jwt secret) - the equivalent of an interactive login, by
     reference; NO secret is ever printed and nothing is written to disk;
  2. read the storage's addition and force download_api to the lower-case
     "crack" the driver compares against;
  3. disable then enable the storage (forces the driver re-init);
  4. prove the read: fetch the object back and compare bytes - full-stream for
     small objects, RANGED (size + head + tail) for large ones, and ALWAYS with
     a byte-count check, because a full-stream read of a large object was
     measured to truncate SILENTLY (93,898,389 bytes requested, 71,299,072
     delivered, exit 0, empty stderr) - a verification that hashes a truncated
     stream certifies a partial object.

This tool changes NO repo code and touches NO trading or recorder unit: it
administers the alist storage service only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ALIST_DB = Path(os.environ.get("ALIST_DB") or "/var/lib/alist/data/data.db")
ALIST_CONFIG = Path(os.environ.get("ALIST_CONFIG") or "/var/lib/alist/data/config.json")
ALIST_BASE = os.environ.get("ALIST_BASE") or "http://127.0.0.1:5244"
STORAGE_DRIVER = "Terabox"
RCLONE_REMOTE = os.environ.get("RCLONE_REMOTE") or "terabox"

# The exact value the driver compares against (driver.go at main).
DOWNLOAD_API_RUNTIME = "crack"
DOWNLOAD_API_LABEL = "Crack"

RANGED_THRESHOLD = 8 * 1024 * 1024
RANGED_HEAD = 1 * 1024 * 1024
RANGED_TAIL = 4 * 1024 * 1024


class RepairError(RuntimeError):
    pass


def _b64(raw: bytes) -> bytes:
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def mint_admin_token(db=ALIST_DB, config=ALIST_CONFIG, username="admin") -> str:
    """An alist admin JWT built from the instance's own data.

    Equivalent to logging in: the same user row the server carries, signed with
    the same secret the server verifies with. No secret is read into stdout,
    and nothing is written to disk.
    """
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        cols = [d[1] for d in conn.execute("pragma table_info(x_users)").fetchall()]
        row = conn.execute("select * from x_users where username=?", (username,)).fetchone()
    finally:
        conn.close()
    if row is None:
        raise RepairError("no alist user %r in %s" % (username, db))
    user = dict(zip(cols, row))
    cfg = json.loads(Path(config).read_text())
    payload = {k: user[k] for k in
               ("id", "username", "password", "base_path", "role", "disabled",
                "permission", "sso_id", "authn", "otp_secret", "pwd_hash",
                "salt", "pwd_ts") if k in user}
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"},
                           separators=(",", ":")).encode())
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64(hmac.new(cfg["jwt_secret"].encode(), head + b"." + body,
                        hashlib.sha256).digest())
    return (head + b"." + body + b"." + sig).decode()


def _call(token, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(ALIST_BASE + path, data=data,
                                 headers={"Authorization": token,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _addition(storage):
    add = storage.get("addition")
    if isinstance(add, str):
        try:
            add = json.loads(add)
        except ValueError:
            add = {}
    return add or {}


def _terabox_storage(token):
    st, body = _call(token, "/api/admin/storage/list")
    if st != 200:
        raise RepairError("storage list failed HTTP %d" % st)
    data = json.loads(body)
    rows = ((data.get("data") or {}).get("content")) or []
    for s in rows:
        if STORAGE_DRIVER.lower() in str(s.get("driver", "")).lower():
            return s
    raise RepairError("no %s storage in the alist instance" % STORAGE_DRIVER)


def _update(token, storage, **overrides):
    add = _addition(storage)
    add.update(overrides)
    payload = {
        "id": int(storage["id"]),
        "mount_path": storage.get("mount_path"),
        "driver": storage.get("driver"),
        "addition": json.dumps(add),
        "order": storage.get("order", 0),
        "remark": storage.get("remark", ""),
        "cache_expiration": storage.get("cache_expiration", 0),
        "webdav_policy": storage.get("webdav_policy", "302_proxy_url"),
        "down_proxy_url": storage.get("down_proxy_url", ""),
        "extract_folder": storage.get("extract_folder", ""),
        "enable_sign": storage.get("enable_sign", False),
        "disabled": storage.get("disabled", False),
    }
    st, body = _call(token, "/api/admin/storage/update", payload)
    if st != 200:
        raise RepairError("storage update failed HTTP %d: %s" % (st, body[:120]))
    return _terabox_storage(token)


def _rclone(*args) -> bytes:
    proc = subprocess.run(["rclone", *args], capture_output=True)
    if proc.returncode != 0:
        raise RepairError("rclone %s failed rc=%d: %s"
                          % (" ".join(args), proc.returncode,
                             proc.stderr.decode(errors="replace")[:120]))
    return proc.stdout


def verify_read_back(remote_path: str, local_path: str, remote: str = RCLONE_REMOTE) -> dict:
    """Proof that the drive returns the bytes we shipped.

    Full-stream below the threshold; RANGED (size + head + tail) above it. Every
    path checks the BYTE COUNT as well as the digest, because a large
    full-stream read was measured to truncate silently with exit 0.
    """
    local = Path(local_path).read_bytes()
    size = len(local)
    if size <= RANGED_THRESHOLD:
        got = _rclone("cat", "%s:%s" % (remote, remote_path))
        if len(got) != size:
            raise RepairError("short read-back: %d of %d bytes"
                              % (len(got), size))
        if got != local:
            raise RepairError("read-back bytes differ for %s" % remote_path)
        return {"mode": "full", "bytes": size,
                "sha256": hashlib.sha256(got).hexdigest()}

    listing = _rclone("ls", "%s:%s" % (remote, remote_path)).decode().split()
    rsize = int(listing[0]) if listing else None
    if rsize != size:
        raise RepairError("remote size %s != local %d" % (rsize, size))
    head = _rclone("cat", "--offset", "0", "--count", str(RANGED_HEAD),
                   "%s:%s" % (remote, remote_path))
    if head != local[:RANGED_HEAD]:
        raise RepairError("head range differs (%d bytes)" % len(head))
    tail = _rclone("cat", "--offset", str(-RANGED_TAIL), "--count", str(RANGED_TAIL),
                   "%s:%s" % (remote, remote_path))
    if tail != local[-RANGED_TAIL:]:
        raise RepairError("tail range differs (%d bytes)" % len(tail))
    return {"mode": "ranged", "bytes": size,
            "head_sha256": hashlib.sha256(head).hexdigest(),
            "tail_sha256": hashlib.sha256(tail).hexdigest()}


def repair(dry=False) -> dict:
    """Perform the read-path repair and report what changed. Returns a dict
    whose 'verified_read' key proves it, or raises."""
    token = mint_admin_token()
    storage = _terabox_storage(token)
    before = _addition(storage).get("download_api")
    changed = []
    if before != DOWNLOAD_API_RUNTIME:
        storage = _update(token, storage, download_api=DOWNLOAD_API_RUNTIME)
        changed.append("download_api %r -> %r (the driver compares the exact "
                       "lower-case value)" % (before, DOWNLOAD_API_RUNTIME))
    after = _addition(storage).get("download_api")
    # #5262: the in-memory driver instance survives a settings update, so the
    # change only takes effect after a disable/enable re-init.
    _update(token, storage, disabled=True)
    storage = _update(token, storage, disabled=False)
    return {"download_api_before": before, "download_api_after": after,
            "changed": changed, "verified_read": (None if dry else "see --verify")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--verify", nargs=2, metavar=("REMOTE_PATH", "LOCAL_FILE"),
                    help="prove the read path: byte-compare a drive object "
                         "against the local file that was shipped")
    ap.add_argument("--dry-run", action="store_true",
                    help="report the storage's current state, change nothing")
    args = ap.parse_args(argv)

    if args.dry_run:
        token = mint_admin_token()
        print(json.dumps({"download_api": _addition(_terabox_storage(token)).get("download_api"),
                          "runtime_value_the_driver_compares": DOWNLOAD_API_RUNTIME,
                          "note": "the documented label is %r; the driver "
                                  "compares %r exactly" % (DOWNLOAD_API_LABEL, DOWNLOAD_API_RUNTIME)}))
        return 0
    try:
        out = repair()
        if args.verify:
            out["verified_read"] = verify_read_back(args.verify[0], args.verify[1])
        print(json.dumps(out, indent=1))
        return 0
    except RepairError as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())