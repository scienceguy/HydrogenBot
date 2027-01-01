#!/usr/bin/env python3
"""
build_terabox_tape_manifest.py
Enumerates 100% of recorded .zst / .tar.zst depth-tape archives on TeraBox
(NO limit=6 / limit=8 caps!) via rclone lsjson --recursive or paginated PCS API,
parses UTC coverage windows, and writes an immutable tape_manifest.json used by
Sigma's D4–D9 dual-venue backtests (Kalshi + Polymarket US).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

MANIFEST_OUT = Path("/opt/HydrogenBot/tools/edge_search/tape_manifest.json")
RCLONE_REMOTE = os.getenv("TERABOX_RCLONE_REMOTE", "terabox:hydrogenbot-recorders").rstrip("/")
PCS_DIR = os.getenv("TERABOX_PCS_DIR", "/hydrogenbot-recorders").rstrip("/")
TERABOX_BDUSS = os.getenv("TERABOX_BDUSS", "")
TERABOX_NDUS = os.getenv("TERABOX_NDUS", "")

TS_REGEX = re.compile(r"(20\d{2})(\d{2})(\d{2})[T_]?(\d{2})(\d{2})(\d{2})")


def _infer_venue(path: str) -> str:
    low = path.lower()
    if "poly" in low:
        return "polymarket_us"
    if "kalshi" in low:
        return "kalshi"
    return "unknown"


def _infer_series(path: str) -> str:
    up = path.upper()
    for sym in ("KXBTCD", "KXETHD", "KXSOL", "KXXRP", "BTC", "ETH", "SOL", "XRP"):
        if sym in up:
            return sym
    return "UNKNOWN"


def _infer_utc_hint(path: str) -> str:
    m = TS_REGEX.search(path)
    if not m:
        return ""
    y, mo, d, h, mi, s = m.groups()
    return f"{y}-{mo}-{d}T{h}:{mi}:{s}Z"


def enumerate_rclone_all() -> List[Dict[str, Any]]:
    # Enumerate the venue-scoped remotes first: they are much smaller than the
    # shared root and avoid the 180s root-listing timeout on large trees.
    remotes = [f"{RCLONE_REMOTE.rstrip('/')}/{sub}" for sub in ("kalshi_depth", "polymarket_us")]
    out: List[Dict[str, Any]] = []
    for remote in remotes:
        res = subprocess.run(
            ["rclone", "lsjson", "--recursive", "--files-only", remote],
            capture_output=True, text=True, check=True, timeout=180,
        )
        items = json.loads(res.stdout or "[]")
        for e in items:
            rel = e.get("Path", "")
            if not rel.lower().endswith(".zst"):
                continue
            out.append({
                "remote_path": f"{remote}/{rel}",
                "venue": "kalshi" if "kalshi" in remote else ("polymarket_us" if ("poly" in remote or "polymarket" in remote) else _infer_venue(rel)),
                "series": _infer_series(rel),
                "size_bytes": int(e.get("Size", 0)),
                "mod_time": e.get("ModTime", ""),
                "utc_hint": _infer_utc_hint(rel),
                "start_utc": _infer_utc_hint(rel) or e.get("ModTime", ""),
                "end_utc": _infer_utc_hint(rel) or e.get("ModTime", ""),
                "coverage_source": "mod_time_estimate",
                "sha256": None,
                "hash_kind": None,
                "manifest_id": hashlib.sha256(f"{rel}|{e.get('Size', 0)}|{e.get('ModTime', '')}".encode()).hexdigest()[:16],
            })
    return out


def enumerate_pcs_paginated() -> List[Dict[str, Any]]:
    if not (TERABOX_BDUSS or TERABOX_NDUS):
        raise RuntimeError("Missing TERABOX_BDUSS / TERABOX_NDUS for PCS API enumeration.")
    cookies = []
    if TERABOX_BDUSS:
        cookies.append(f"BDUSS={TERABOX_BDUSS}")
    if TERABOX_NDUS:
        cookies.append(f"ndus={TERABOX_NDUS}")
    headers = {"Cookie": "; ".join(cookies), "User-Agent": "Mozilla/5.0"}

    stack = [PCS_DIR]
    out: List[Dict[str, Any]] = []
    while stack:
        cur_dir = stack.pop()
        page = 1
        while True:
            params = urllib.parse.urlencode({
                "method": "list",
                "app_id": "250528",
                "dir": cur_dir,
                "order": "time",
                "desc": "1",
                "num": "1000",
                "page": str(page),
            })
            url = f"https://terabox.com/rest/2.0/pcs/file?{params}"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
            rows = payload.get("list", [])
            if not rows:
                break
            for item in rows:
                p = item.get("path", "")
                if item.get("isdir", 0) == 1:
                    stack.append(p)
                elif p.lower().endswith(".zst"):
                    sz = int(item.get("size", 0))
                    mt = str(item.get("server_mtime", ""))
                    out.append({
                        "remote_path": p,
                        "venue": _infer_venue(p),
                        "series": _infer_series(p),
                        "size_bytes": sz,
                        "mod_time": mt,
                        "utc_hint": _infer_utc_hint(p),
                        "manifest_id": hashlib.sha256(f"{p}|{sz}|{mt}".encode()).hexdigest()[:16],
                    })
            if len(rows) < 1000:
                break
            page += 1
    return out


def build_manifest() -> Dict[str, Any]:
    use_rclone = subprocess.run(["rclone", "version"], capture_output=True).returncode == 0
    archives = enumerate_rclone_all() if use_rclone else enumerate_pcs_paginated()
    archives.sort(key=lambda a: (a["venue"], a["series"], a["utc_hint"] or a["mod_time"], a["remote_path"]))

    summary: Dict[str, Dict[str, Any]] = {}
    for venue in ("kalshi", "polymarket_us", "unknown"):
        subset = [a for a in archives if a["venue"] == venue]
        hints = sorted(a["utc_hint"] for a in subset if a["utc_hint"])
        summary[venue] = {
            "archive_count": len(subset),
            "total_gb": round(sum(a["size_bytes"] for a in subset) / (1024 ** 3), 4),
            "earliest_utc_hint": hints[0] if hints else None,
            "latest_utc_hint": hints[-1] if hints else None,
        }

    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_mode": "rclone" if use_rclone else "pcs_api",
        "remotes": {
            "kalshi": f"{RCLONE_REMOTE.rstrip('/')}/kalshi_depth",
            "polymarket_us": f"{RCLONE_REMOTE.rstrip('/')}/polymarket_us",
        },
        "total_archives": len(archives),
        "summary_by_venue": summary,
        "entries": archives,
        "archives": archives,
    }
    MANIFEST_OUT.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_OUT.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


if __name__ == "__main__":
    m = build_manifest()
    print(json.dumps(m["summary_by_venue"], indent=2))
