#!/usr/bin/env python3
"""Periodic bit-rot detector for the Terabox L2 archive (Delta, 2026-12-05).

The archive's claim is the digest the exporter recorded in the local manifest
(/tmp/opencode/collected/terabox_stage/manifest.jsonl, keyed (path, size)). The
only check that can falsify it is to download the bytes the drive hands back and
hash them LOCALLY: a backend that reports a stored hash it never had cannot
pass a byte compare. This script does exactly that, reusing
scripts/terabox_pcs_upload.py's own download/verify path - no second
implementation of the drive protocol, and nothing else is trusted.

BOUNDED SAMPLE. One run verifies at most --sample rows (default 20; 0 = every
row). The draw is WEIGHTED BY SIZE AND AGE, deliberately, because that is where
bit rot lives: more bytes at rest are more chances for a flipped sector, and an
object that has sat longer has had more time to be hit. Weight per row:

    w = (zst bytes on the drive / 1 MiB) * max(1, days since the ship)

So a 27 MB segment shipped 3 days ago is 3x more likely to be drawn than a 9 MB
one shipped yesterday, and today's small fresh rows are drawn rarely. The seed
is derived from the UTC date, the sample size and the manifest's own digest, so
the same day always draws the same sample and successive days rotate through the
archive by weight - over N days the probability a row is checked at least once
rises with its weight rather than being uniform. Weights and the drawn set are
printed with every run so the arithmetic is re-checkable.

ORPHANS (read-only): the same listing that serves verification also reports
remote objects that match no manifest row - a "<stem>_<yyyymmdd_hhmmss>.zst"
newcopy duplicate or a stale ".uploading-*" temp left by an interrupted ship.
Reported with its size, never deleted and never re-uploaded: a stray object is
the evidence of a failed swap, and this script's job is to make it visible.

SUPERSEDED, NOT ROT: the remote path is date-named, so when a recorder rolls a
segment the new generation lands on the SAME path and replaces the old one.
A row whose bytes are gone but whose digest another manifest row for the same
path still records is a superseded generation - the archive kept the newer one
by design - and is reported as such instead of crying bit rot. Only a digest
that matches NO row for that path is rot. (The generation history itself is the
operator-layout question recorded in the round report; this script measures it,
it does not decide it.)

NEVER deletes, re-uploads or rewrites anything. Exit 0 = every checked row
matches; exit 2 = a digest or byte-count mismatch (bit rot, an alert); exit 1 =
the archive could not be read (drive unreachable, unverified - also an alert).
"""
import argparse
import hashlib
import json
import os
import sys
import time

MANIFEST = "/tmp/opencode/collected/terabox_stage/manifest.jsonl"
STAGE_ROOT = "/tmp/opencode/collected/terabox_stage"
DEFAULT_SAMPLE = 20
# Every family contributes at least this many rows to the draw. Delta,
# 2026-12-05: the perps carry evidence is ~3 MB against a 1.3 GB kalshi_depth
# tree, so a pure size*age draw picked kalshi rows almost every day and the
# newest archive family was the one never checked.
FAMILY_MIN = 1


def family_of(remote):
    """The family (venue) component of a manifest row's archive path:
    kalshi, polymarket_us or kalshi_perps."""
    parts = remote.split("/")
    return parts[1] if len(parts) > 1 else remote


def read_manifest(manifest=MANIFEST):
    """Every manifest row, or [] when there is nothing archived yet."""
    rows = []
    if not os.path.exists(manifest):
        return rows
    with open(manifest) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if isinstance(row, dict) and row.get("remote"):
                rows.append(row)
    return rows


def weight(row, now):
    """Size-and-age weight (see the module docstring): bytes at rest times the
    days they have been exposed. A row missing either field still gets one
    draw's worth of weight rather than being silently immune."""
    try:
        mb = float(row.get("bytes") or 0) / 1048576.0
    except (TypeError, ValueError):
        mb = 0.0
    ts = row.get("ts")
    try:
        days = max(1.0, (float(now) - float(ts)) / 86400.0) if ts else 1.0
    except (TypeError, ValueError):
        days = 1.0
    return max(mb, 0.001) * days


def draw(rows, sample, now, seed_text=""):
    """Efraimidis-Spirakis weighted sample without replacement: deterministic
    for a given seed, so the same day checks the same rows. sample <= 0 or a
    sample >= len(rows) checks everything.

    FAMILY FLOOR: the heaviest row of each family is always drawn, and those
    extra draws displace the lightest rows of the weighted sample, so the
    total never exceeds `sample`. Without it a small family is starved by the
    weighted draw (see FAMILY_MIN)."""
    if not rows:
        return []
    if not sample or sample >= len(rows):
        return list(rows)
    seed = hashlib.sha256(
        ("%s|%d|%s" % (time.strftime("%Y-%m-%d", time.gmtime(now)),
                       sample, seed_text)).encode()).hexdigest()[:16]
    import random
    rng = random.Random(int(seed, 16))
    keyed = [(rng.random() ** (1.0 / weight(row, now)), row)
             for row in rows]
    keyed.sort(key=lambda kv: kv[0], reverse=True)
    heaviest = {}
    for row in rows:
        fam = family_of(row["remote"])
        if fam not in heaviest or weight(row, now) > weight(heaviest[fam], now):
            heaviest[fam] = row
    floors = []
    for fam in sorted(heaviest):
        r = heaviest[fam]
        if not any(chosen is r for _, chosen in keyed[:sample]):
            floors.append(r)
    keep = sample - len(floors)
    chosen = [row for _, row in keyed[:keep]] if keep > 0 else []
    for r in floors:
        chosen.append(r)
    return chosen[:sample]


class Drive:
    """Adapter over scripts/terabox_pcs_upload.py.

    The module's own verify_remote/download_bytes each re-extract the JsToken
    (one HTML fetch per call), so the adapter resolves the cookie and token ONCE
    and passes them through; the private _list_parent is the lister. Everything
    the detector needs is one small surface, which is also what the test double
    implements - no second drive protocol exists anywhere in this script.
    """

    def __init__(self, module):
        self.module = module
        self._cookie = self._token = None

    def _auth(self):
        if self._token is None:
            self._cookie = self.module.load_cookie()
            self._token = self.module.extract_js_token(self._cookie)
        return self._cookie, self._token

    def verify_remote(self, remote, local, **_):
        cookie, token = self._auth()
        return self.module.verify_remote(remote, local, cookie=cookie,
                                        js_token=token)

    def download_bytes(self, remote, **_):
        cookie, token = self._auth()
        return self.module.download_bytes(remote, cookie=cookie,
                                         js_token=token)

    def list_parent(self, parent):
        cookie, token = self._auth()
        # The list API answers ONLY the absolute path: a relative one returns
        # zero entries, which would make the orphan report silently empty.
        return self.module._list_parent("/" + parent.lstrip("/"), cookie,
                                        token)


def load_drive():
    """The real drive adapter, imported lazily so the tests never touch it."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import terabox_pcs_upload as module
    return Drive(module)


def verify_row(row, pcs, now=None):
    """Byte-verify one manifest row against the drive.

    Preferred path: the stage still holds the shipped .zst, so
    pcs.verify_remote() byte-compares the download against that local file.
    Fallback (the stage was pruned): hash the downloaded stream and compare it
    with the digest the exporter recorded. Both return the SAME fields so a
    caller cannot tell them apart except by "source".
    """
    now = time.time() if now is None else now
    remote = row["remote"]
    local = os.path.join(STAGE_ROOT, os.path.basename(remote))
    expected_sha = row.get("zst_sha256")
    expected_bytes = row.get("bytes")
    out = {"remote": remote, "local": row.get("local"),
           "expected_sha256": expected_sha, "expected_bytes": expected_bytes,
           "age_days": round(max(0.0, (now - float(row.get("ts") or now)))
                             / 86400.0, 3),
           "weight": round(weight(row, now), 3)}
    try:
        if os.path.exists(local):
            got = pcs.verify_remote(remote, local)
            out["source"] = "stage-bytes"
            out["local_sha256"] = got.get("local_sha256")
            # The stage file is only a proxy: the archive's claim is the
            # manifest digest, so both sides must equal it.
            out["ok"] = bool(got.get("ok")) and (
                got.get("remote_sha256") == expected_sha
                and got.get("bytes") == expected_bytes)
            out["sha256"] = got.get("remote_sha256")
            out["bytes"] = got.get("bytes")
        else:
            h = hashlib.sha256()
            n = 0
            for chunk in pcs.download_bytes(remote):
                h.update(chunk)
                n += len(chunk)
            out["source"] = "manifest-digest"
            out["sha256"] = h.hexdigest()
            out["bytes"] = n
            out["ok"] = (h.hexdigest() == expected_sha
                         and n == expected_bytes)
    except Exception as exc:
        out["ok"] = False
        out["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:200])
    return out


def index_remote(rows, pcs):
    """List every parent directory the manifest claims and index the objects by
    name. Returns (by_name, orphans).

    Orphans are objects matching no manifest row - a "<stem>_<yyyymmdd_hhmmss>
    .zst" newcopy duplicate or a stale ".uploading-*" temp from an interrupted
    ship. Reported with their size, never touched. An empty listing where rows
    claim objects is reported as a blind spot, because the drive's list API
    answers only the absolute path and a silent zero would read as clean.
    """
    parents = {}
    for row in rows:
        parents.setdefault(row["remote"].rsplit("/", 1)[0] or "/", True)
    known = set()
    for row in rows:
        known.add(os.path.basename(row["remote"]))
        known.add(os.path.basename(row["remote"]) + ".sha256")
    by_name, orphans = {}, []
    for parent in sorted(parents):
        try:
            entries = pcs.list_parent(parent)
        except Exception as exc:
            orphans.append({"dir": parent, "error": str(exc)[:200]})
            continue
        if not entries:
            orphans.append({"dir": parent, "empty_listing": True})
            continue
        for entry in entries:
            name = entry.get("path", "").rsplit("/", 1)[-1]
            by_name[name] = entry
            if name not in known:
                orphans.append({"dir": parent, "name": name,
                                "bytes": entry.get("size")})
    return by_name, orphans


def run(sample=DEFAULT_SAMPLE, manifest=MANIFEST, now=None, pcs=None,
        report_path=None):
    """Verify the bounded sample and return the result dict (never deletes)."""
    now = time.time() if now is None else now
    if pcs is None:
        pcs = load_drive()
    rows = read_manifest(manifest)
    digests = {}
    for r in rows:
        digests.setdefault(r["remote"], set()).add(r.get("zst_sha256"))
    with open(manifest, "rb") as f:
        manifest_sha = hashlib.sha256(f.read()).hexdigest()[:16] \
            if os.path.exists(manifest) else "absent"
    listing, orphans = index_remote(rows, pcs)
    try:
        manifest_mtime = os.path.getmtime(manifest)
    except OSError:
        manifest_mtime = 0.0
    chosen = draw(rows, sample, now, seed_text=manifest_sha)
    results = [verify_row(row, pcs, now) for row in chosen]
    errors = [r for r in results if r.get("error")]
    for res in results:
        if res.get("ok") or res.get("error"):
            continue
        # One uniform shape for every checked row, so the report can be read
        # without guessing which keys exist.
        superseded = res.get("sha256") in digests.get(res["remote"], ())
        # The path is date-named and a rolled segment lands on the SAME path:
        # the drive holds a LATER generation this manifest also records.
        res["superseded"] = superseded
        entry = listing.get(os.path.basename(res["remote"])) or {}
        mtime = entry.get("server_mtime")
        # An object written after the manifest's last append is a generation
        # the exporter has not recorded yet: a detector that called that rot
        # would alert on its own shadow.
        res["in_flight"] = bool(not superseded and mtime
                                and mtime > manifest_mtime)
    rot = [r for r in results
           if not r.get("ok") and not r.get("error")
           and not r.get("superseded") and not r.get("in_flight")]
    superseded = [r for r in results if r.get("superseded")]
    in_flight = [r for r in results if r.get("in_flight")]
    doc = {
        "job": "l2-archive-bitrot",
        "ts": int(now),
        "manifest": manifest,
        "manifest_sha256_16": manifest_sha,
        "total_rows": len(rows),
        "sample": sample if sample else len(rows),
        "checked": len(results),
        "sampling": ("all" if not sample or sample >= len(rows) else
                     "weighted size*age_days, seed=utc-date+sample+manifest"),
        "ok": not rot and not errors,
        "mismatch": len(rot),
        "superseded": len(superseded),
        "in_flight": len(in_flight),
        "unreadable": len(errors),
        "rows": results,
        "orphans": orphans,
    }
    if rot:
        doc["alert"] = True
        doc["error"] = ("BITROT %d row(s) differ from every recorded digest"
                        % len(rot))
    elif errors:
        doc["alert"] = True
        doc["error"] = "ARCHIVE UNREADABLE %d row(s)" % len(errors)
    if report_path:
        os.makedirs(os.path.dirname(report_path), exist_ok=True)
        with open(report_path, "a") as f:
            for r in results:
                f.write(json.dumps({"kind": "row", **r}, sort_keys=True) + "\n")
            for o in doc["orphans"]:
                f.write(json.dumps({"kind": "orphan", **o}, sort_keys=True) + "\n")
            f.write(json.dumps({"kind": "summary", "checked": len(results),
                                "mismatch": len(rot),
                                "superseded": len(superseded),
                                "in_flight": len(in_flight),
                                "unreadable": len(errors),
                                "ts": doc["ts"]}, sort_keys=True) + "\n")
    return doc


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sample", type=int, default=DEFAULT_SAMPLE,
                    help="max rows to byte-verify this run (0 = every row)")
    ap.add_argument("--manifest", default=MANIFEST)
    ap.add_argument("--report", default=None,
                    help="append the per-row evidence here (default: none)")
    args = ap.parse_args(argv)
    report = args.report
    if report == "-":
        report = None                       # explicit: keep no run report
    elif report is None:
        # Durable per-row evidence for the ledger, one file per UTC day; the
        # scheduled job needs no flag.
        report = "/tmp/opencode/analysis/l2_bitrot/%s.jsonl" % time.strftime(
            "%Y-%m-%d", time.gmtime())
    doc = run(sample=args.sample, manifest=args.manifest,
              report_path=report)
    for r in doc["rows"]:
        if r.get("ok"):
            tag = "OK  "
        elif r.get("superseded"):
            tag = "SUPER"            # superseded by a later manifest row
        elif r.get("in_flight"):
            tag = "INFLT"            # exporter mid-run, row not recorded yet
        else:
            tag = "FAIL"
        sys.stderr.write("%s %s sha=%s bytes=%s%s\n" % (
            tag, r["remote"], r.get("sha256"), r.get("bytes"),
            " err=" + r["error"] if r.get("error") else ""))
    for o in doc["orphans"]:
        sys.stderr.write("ORPHAN %s/%s bytes=%s%s\n" % (
            o.get("dir"), o.get("name"), o.get("bytes"),
            " err=" + o["error"] if o.get("error") else ""))
    sys.stderr.flush()
    print(json.dumps(doc, sort_keys=True))
    if doc["mismatch"]:
        return 2
    if doc["unreadable"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())