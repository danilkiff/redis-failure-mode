#!/usr/bin/env python3
"""Replay a dm-log-writes log device onto a target device.

This reconstructs the *block-device state as of a chosen point* — a named mark, or the last
flush/FUA before it. It is the honest power-loss primitive: writes that were never written
back / flushed to the block layer (e.g. Redis's un-fsynced AOF tail still sitting in the OS
page cache) are simply not in the log and therefore never appear in the replayed image. A
naive `kill -9` cannot show this, because the kernel would flush those pages anyway.

Log format is the kernel dm-log-writes on-disk layout:
  sector 0:                     superblock slot (written lazily by the kernel — often still
                                zeros while the device is live, so we DO NOT rely on it)
  from sector 1, per logged bio: 1 metadata sector {sector, nr_sectors, flags, data_len}
                                followed (for data writes) by nr_sectors data sectors.
Marks carry their name inline in the metadata sector (data_len bytes). We stop at the chosen
mark, or at the first all-zero metadata sector (end of the written log).

Pure stdlib; run as root (reads/writes block devices):
    sudo python3 harness/replay_log.py --log <logdev> --replay <dev> --end-mark CRASH
    sudo python3 harness/replay_log.py --log <logdev> --info
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import sys

MAGIC = 0x6A736677736872
F_FLUSH = 1 << 0
F_FUA = 1 << 1
F_DISCARD = 1 << 2
F_MARK = 1 << 3
F_METADATA = 1 << 4

SUPER = struct.Struct("<QQQI")  # magic, version, nr_entries, sectorsize (often unwritten)
ENTRY = struct.Struct("<QQQQ")  # sector, nr_sectors, flags, data_len


def _pread_full(fd, n, off):
    out = b""
    while len(out) < n:
        chunk = os.pread(fd, n - len(out), off + len(out))
        if not chunk:
            break
        out += chunk
    return out


def first_entry_offset(fd, sectorsize, dev_size, scan_bytes=128 << 20):
    """The kernel writes a zeroed superblock region of run-dependent size before the first
    entry, so we locate the entry stream as the first non-zero sector."""
    off = 0
    limit = min(dev_size, scan_bytes)
    chunk = 4 << 20
    while off < limit:
        buf = _pread_full(fd, min(chunk, limit - off), off)
        if not buf:
            break
        k = next((i for i, b in enumerate(buf) if b), None)
        if k is not None:
            return ((off + k) // sectorsize) * sectorsize
        off += len(buf)
    return None


def iter_entries(fd, sectorsize, dev_size, start=None):
    """Yield log entries from the first entry until the end-mark/EOF (all-zero metadata)."""
    pos = first_entry_offset(fd, sectorsize, dev_size) if start is None else start
    if pos is None:
        return
    n = 0
    while pos + sectorsize <= dev_size:
        meta = _pread_full(fd, sectorsize, pos)
        if len(meta) < ENTRY.size:
            break
        sector, nr_sectors, flags, data_len = ENTRY.unpack(meta[: ENTRY.size])
        if sector == 0 and nr_sectors == 0 and flags == 0 and data_len == 0:
            break  # zero entry => end of the written log
        inline = meta[ENTRY.size: ENTRY.size + data_len] if data_len else b""
        pos += sectorsize
        data_off, dbytes = None, 0
        if not (flags & (F_MARK | F_DISCARD)):
            dbytes = nr_sectors * sectorsize
            data_off = pos
            pos += dbytes
        yield dict(i=n, sector=sector, nr_sectors=nr_sectors, flags=flags,
                   data_len=data_len, inline=inline, data_off=data_off, dbytes=dbytes)
        n += 1


def _scan(fd, sectorsize, dev_size, end_mark):
    writes, marks, last_flush_idx, stopped = [], [], -1, False
    for e in iter_entries(fd, sectorsize, dev_size):
        if e["flags"] & F_MARK:
            name = e["inline"].split(b"\x00")[0].decode("utf-8", "replace")
            marks.append((e["i"], name))
            if end_mark is not None and name == end_mark:
                stopped = True
                break
            continue
        if e["data_off"] is not None and e["nr_sectors"]:
            writes.append(e)
            if e["flags"] & (F_FLUSH | F_FUA):
                last_flush_idx = len(writes) - 1
    return writes, marks, last_flush_idx, stopped


def replay(logdev, replaydev, end_mark="CRASH", upto="mark", sectorsize=512):
    lf = os.open(logdev, os.O_RDONLY)
    try:
        dev_size = os.lseek(lf, 0, os.SEEK_END)
        writes, marks, last_flush_idx, stopped = _scan(lf, sectorsize, dev_size, end_mark)
        if end_mark is not None and not stopped:
            print(f"WARNING: end-mark '{end_mark}' not found; replaying all {len(writes)} writes",
                  file=sys.stderr)
        cutoff = last_flush_idx if upto == "last-flush" else len(writes) - 1
        rf = os.open(replaydev, os.O_WRONLY)
        try:
            applied = wbytes = 0
            for e in writes[: cutoff + 1]:
                data = _pread_full(lf, e["dbytes"], e["data_off"])
                os.pwrite(rf, data, e["sector"] * sectorsize)
                applied += 1
                wbytes += len(data)
            os.fsync(rf)
        finally:
            os.close(rf)
    finally:
        os.close(lf)
    return dict(sectorsize=sectorsize, writes_seen=len(writes), writes_applied=applied,
                bytes_written=wbytes, cutoff_index=cutoff, last_flush_index=last_flush_idx,
                marks=[m[1] for m in marks], upto=upto, end_mark=end_mark, mark_found=stopped)


def info(logdev, sectorsize=512):
    lf = os.open(logdev, os.O_RDONLY)
    try:
        dev_size = os.lseek(lf, 0, os.SEEK_END)
        n_writes = n_flush = n_mark = n_discard = 0
        marks = []
        for e in iter_entries(lf, sectorsize, dev_size):
            f = e["flags"]
            if f & F_MARK:
                n_mark += 1
                marks.append(e["inline"].split(b"\x00")[0].decode("utf-8", "replace"))
            elif f & F_DISCARD:
                n_discard += 1
            else:
                n_writes += 1
                if f & (F_FLUSH | F_FUA):
                    n_flush += 1
        return dict(sectorsize=sectorsize, writes=n_writes, flush_or_fua=n_flush,
                    discards=n_discard, marks=marks)
    finally:
        os.close(lf)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True)
    ap.add_argument("--replay")
    ap.add_argument("--end-mark", default="CRASH")
    ap.add_argument("--upto", choices=["mark", "last-flush"], default="mark")
    ap.add_argument("--sectorsize", type=int, default=512)
    ap.add_argument("--info", action="store_true")
    a = ap.parse_args()
    if a.info:
        print(json.dumps(info(a.log, a.sectorsize), indent=2))
        return
    if not a.replay:
        ap.error("--replay is required unless --info")
    print(json.dumps(replay(a.log, a.replay, end_mark=a.end_mark, upto=a.upto,
                            sectorsize=a.sectorsize), indent=2))


if __name__ == "__main__":
    main()
