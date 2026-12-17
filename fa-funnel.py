#!/usr/bin/env python3
"""fa-funnel: what your receiver decodes vs what PiAware reports to FlightAware, per UTC hour and day.

1090 MHz, two inputs side by side:

  decoder      the Beast output (port 30005) of readsb or dump1090-fa (or a fork of either,
               such as dump1090x): every Mode S message by type (DF),
               position messages, and the aircraft heard, split into ADS-B (DF17/DF18) and
               Mode S only. Addresses of address/parity frames (DF0/4/5/16/20/21) are
               recovered from their checksum; any address must be heard twice within a
               minute to count, and messages not tied to a confirmed aircraft are counted
               as unverified.

  FlightAware  a private copy of PiAware's own faup1090 helper, started with the exact
               command line PiAware uses. faup1090 builds the summary reports PiAware
               uploads, so its output is what FlightAware receives: reports, and aircraft
               split into ADS-B and Other. FlightAware's developers note that a second
               faup1090 copy does not interfere with PiAware.

978 MHz (UAT), when dump978-fa runs: its raw output (port 30978), aircraft messages and
ground-station uplinks, against a private copy of PiAware's faup978. These are kept in
separate uat_* files and shown on the page's 978 view.

Totals are kept per UTC hour and per UTC day (FlightAware's own boundaries), appended to
hourly.csv and daily.csv (uat_hourly.csv and uat_daily.csv for 978) in the state directory,
and shown on a built-in web page (default port 8091). Nothing in readsb, dump1090-fa,
dump978-fa, PiAware or graphs1090 is changed. The page names the decoder it finds running
(readsb or dump1090-fa); --decoder-name sets it by hand.

The page also shows MLAT sync counts read from PiAware's log (kept in mlat.csv), live
rates and the latest reports (/live.json), a status chip for the Airspy's lost USB buffers
(from airspy_adsb's own stats file, while airspy_adsb runs), an Airspy health card when the
receiver runs the custom Airspy R2 firmware with airspy_stats -j, a 7-day hour-by-hour heatmap, changes against
yesterday up to the same hour, and a larger static image of any chart to share.

Not counted: FlightAware's MLAT results, which are computed on its servers. Aircraft that
FlightAware later locates by MLAT are counted here as Other.

Notes you add with `fa-funnel --note "text" [--at 14:00]` (UTC) go in notes.csv; the
service records its own starts, stops, updates and outages, and PiAware's decoder
restarts, in events.csv. Both appear on the hourly charts. With --peer
http://otherbox:8091 the page also compares this site with another fa-funnel;
data.json and live.json allow that cross-site read. From 1.0.37 there can be several:
list them in /etc/fa-funnel/peers (or repeat --peer) and pick one from the page's
"Compare with" menu.

`fa-funnel --check 60` checks the 1090 inputs without touching the running service,
replays faup1090's and stream1090's acceptance rules on the messages the decoder passed on, and
compares the replies' altitudes and identity codes with each aircraft's own. `--capture` records
the decoder's output; `--compare` matches two receivers' captures frame by frame.
`fa-funnel --version` prints the version; the page shows it at the top and bottom, and
the service records "fa-funnel updated to <version>" as an event when a new version starts.

Standard library only; Python 3.8+. Not affiliated with or endorsed by FlightAware.
"""

import argparse
import bisect
import configparser
import csv
import datetime
import json
import math
import os
import re
import shlex
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
from array import array
from collections import Counter, OrderedDict, deque
from urllib.parse import urlsplit

VERSION = "1.0.40"                               # shown on the page, in the log and by --version
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MLAT_MAGIC = 0xFF004D4C4154                     # timestamp readsb puts on forwarded MLAT results
FRAME_PAYLOAD = {0x31: 2, 0x32: 7, 0x33: 14}    # Beast type -> message bytes
AP_SHORT = (0, 4, 5)                            # 56-bit address/parity formats
AP_LONG = (16, 20, 21)                          # 112-bit address/parity formats
FIELDS = ["start_utc", "start_epoch", "partial",
          "rs_positions", "rs_aircraft", "rs_adsb", "rs_modes",
          "fa_reports", "fa_reports_pos", "fa_reports_adsb", "fa_reports_other",
          "fa_aircraft", "fa_adsb", "fa_other", "rs_ap_unverified",
          "rs_track_min", "fa_track_min", "track_min_matched"]
# Messages per downlink format (DF), each with how many were not tied to a confirmed aircraft.
# Columns stay blank for hours recorded before version 1.0.3.
DF_TRACKED = (0, 4, 5, 11, 16, 17, 18, 19, 20, 21)
DF_FIELDS = [c for d in DF_TRACKED for c in (f"rs_df{d}", f"rs_df{d}_unv")] + ["rs_df_other", "rs_df_other_unv"]
FIELDS = FIELDS + DF_FIELDS
# From 1.0.15: aircraft with at least one report carrying a position (FlightAware's stats page
# counts nearly the same number as ADS-B), and the decoder(s) seen feeding readsb.
FIELDS = FIELDS + ["fa_aircraft_pos", "decoder"]
# From 1.0.19, to find out why FlightAware's Other figures differ from the reports and aircraft
# without a position: position reports that repeat the aircraft's previous position, and the
# aircraft without a position split by how many reports they had, non-ICAO addresses, and those
# whose reports never carried an identity, altitude, speed or squawk.
DIAG_FIELDS = ["fa_reports_pos_repeat", "fa_nopos_1report", "fa_nopos_2to4", "fa_nopos_nonicao", "fa_nopos_nodata"]
FIELDS = FIELDS + DIAG_FIELDS
# From 1.0.32, with the custom Airspy R2 firmware's RF level meter (patch 0012) and airspy_stats
# running: the period's average median slice level, floor (10th percentile; the page's noise
# level from 1.0.33, since aircraft lift the median on a busy antenna), busiest 1% (99th
# percentile) in dBFS and DC offset in ADC codes, and how many slices they rest on.
# Blank without the meter. From 1.0.35, rf_ref_dbfs is the Airspy's own noise level (measured once
# with a 50-ohm terminator, sudo fa-funnel --rf-reference measure) in effect for the period,
# blank when there is none or it was taken at other settings; the page shows the noise level's
# height above it. Averaged over the slices that had one.
RF_FIELDS = ["rf_median_dbfs", "rf_floor_dbfs", "rf_top_dbfs", "rf_dc_codes", "rf_slices", "rf_ref_dbfs"]
FIELDS = FIELDS + RF_FIELDS
TEXT_FIELDS = ("start_utc", "decoder")
MLAT_BYTES = MLAT_MAGIC.to_bytes(6, "big")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- Mode S CRC

def _crc_table():
    table = []
    for i in range(256):
        c = i << 16
        for _ in range(8):
            c = ((c << 1) ^ 0xFFF409) if c & 0x800000 else (c << 1)
        table.append(c & 0xFFFFFF)
    return table


CRC_TABLE = _crc_table()


def crc24(data):
    c = 0
    for b in data:
        c = ((c << 8) & 0xFFFFFF) ^ CRC_TABLE[((c >> 16) ^ b) & 0xFF]
    return c


# ---------------------------------------------------------------- decoder side (readsb or dump1090-fa)

# The program whose Beast output fa-funnel reads. Only its name changes with it: both serve the
# same Beast frames on port 30005, both put the same marker on forwarded MLAT results, and
# PiAware runs the same faup1090 against either. Labels, the log and --check use the name.
SOURCE = {"name": None, "override": None, "host": "127.0.0.1"}
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0", "")
SOURCE_JSON = (("readsb", "/run/readsb/aircraft.json"), ("dump1090-fa", "/run/dump1090-fa/aircraft.json"))


def source_name():
    """The decoder's name for labels: --decoder-name, else the one found running, else "decoder"."""
    return SOURCE["override"] or SOURCE["name"] or "decoder"


def _json_fresh(path, now=None, max_age=120):
    try:
        return (now or time.time()) - os.stat(path).st_mtime < max_age
    except OSError:
        return False


def detect_source(names=None, proc="/proc"):
    """Which program serves the Beast output: "readsb", or a dump1090 by its process name
    ("dump1090-fa"; a fork keeps its own, such as "dump1090-2400x"). From the running processes,
    or, where this system hides other users' processes or both run, from which decoder's
    aircraft.json is being written. None when it can't tell, or the decoder is on another computer."""
    if SOURCE["host"] not in LOCAL_HOSTS:
        return None
    if names is None:
        names = running_names(proc)
    found = set()
    if names is not None:
        found = {n for n in names if n == "readsb" or n.startswith("dump1090")}
    if len(found) == 1:
        return found.pop()
    fresh = [n for n, path in SOURCE_JSON if _json_fresh(path)]
    if len(fresh) != 1:
        return None
    if not found:
        return fresh[0]
    if fresh[0] == "readsb":
        return "readsb" if "readsb" in found else None
    dumps = sorted(n for n in found if n.startswith("dump1090"))
    return dumps[0] if dumps else None


def update_source(names=None, proc="/proc"):
    """Look again; keep the last name found while the decoder is between restarts.
    Returns (old, new) when a name found replaces a different one, else None."""
    name = detect_source(names, proc)
    if not name or name == SOURCE["name"]:
        return None
    old, SOURCE["name"] = SOURCE["name"], name
    return (old, name) if old else None


def default_aircraft_json():
    """The running decoder's aircraft.json, for --check."""
    name = source_name()
    paths = dict(SOURCE_JSON)
    if name.startswith("dump1090"):
        return paths["dump1090-fa"]
    if name == "readsb":
        return paths["readsb"]
    fresh = [p for _, p in SOURCE_JSON if _json_fresh(p)]
    if fresh:
        return fresh[0]
    return next((p for _, p in SOURCE_JSON if os.path.exists(p)), paths["readsb"])


class BeastReader:
    """Incremental Beast-protocol parser. Handles 0x1A escaping and resyncs on garbage."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        buf = self.buf
        buf += data
        n = len(buf)
        frames = []
        i = 0
        while True:
            start = buf.find(0x1A, i)
            if start < 0:
                i = n
                break
            if start + 1 >= n:
                i = start
                break
            ftype = buf[start + 1]
            plen = FRAME_PAYLOAD.get(ftype)
            if plen is None:
                i = start + 2 if ftype == 0x1A else start + 1
                continue
            need = 7 + plen
            frame = bytearray()
            j = start + 2
            resync = False
            while len(frame) < need and j < n:
                b = buf[j]
                if b == 0x1A:
                    if j + 1 >= n:
                        break
                    if buf[j + 1] == 0x1A:
                        frame.append(0x1A)
                        j += 2
                        continue
                    resync = True
                    break
                frame.append(b)
                j += 1
            if resync:
                i = j
                continue
            if len(frame) < need:
                i = start
                break
            frames.append((ftype, bytes(frame)))
            i = j
        del buf[:i]
        return frames


UNVERIFIED = "unverified"


class FaupRules:
    """A replay, for --check, of the rules faup1090 (dump1090-fa 11.1) uses to accept messages and
    to decide which aircraft are real enough to report. From its source: mode_s.c
    (scoreModesMessage and SR_ACCEPT_THRESHOLD), icao_filter.c and track.c.

    - An address is learned only from a clean ADS-B message (DF17) or a clean DF11 with
      interrogator code 0. Learned addresses are kept in two tables swapped every 60 s, so
      for 60 to 120 s after the last such message.
    - A DF11 with a radar's code, and an address/parity reply (DF0/4/5/16/20/21), is accepted
      only while its address is learned; otherwise faup1090 rejects it.
    - An aircraft is reliable, and only then reported, after 2 clean DF17s, 3 clean code-0
      DF11s, or 5 accepted messages of any kind. One that isn't reliable is forgotten 60 s
      after its last accepted message (300 s once reliable), and its counts start again.

    faup1090 also repairs some one-bit errors; that isn't replayed, so a damaged message counts
    as rejected here. readsb usually forwards messages already repaired, so this matters little.

    With zero_iid, every clean DF11 is treated as if its interrogator code were 0, as when a
    decoder passes radar-triggered DF11s on with the code zeroed: a what-if for --check."""
    FILTER_TTL, UNRELIABLE_TTL, TTL = 60, 60, 300
    REL_DF17, REL_DF11, REL_ANY = 2, 3, 5

    def __init__(self, zero_iid=False):
        self.zero_iid = zero_iid
        self.cur, self.old, self.flip = set(), set(), None
        self.rec = {}                   # address -> [last accepted, messages, clean code-0 DF11, clean DF17, reliable]
        self.learned, self.reliable = set(), set()
        self.accepted = Counter()       # address -> messages faup1090 would accept
        self.rejected = {}              # address -> Counter of rejected messages by reason

    def _known(self, a):
        return a in self.cur or a in self.old

    def _reject(self, a, why):
        self.rejected.setdefault(a, Counter())[why] += 1

    def _accept(self, a, now, df11_acq=False, df17=False):
        r = self.rec.get(a)
        if r and (now - r[0] > (self.TTL if r[4] else self.UNRELIABLE_TTL)):
            r = None                    # faup1090 forgot it
        if r is None:
            r = self.rec[a] = [now, 0, 0, 0, False]
        r[0] = now
        r[1] += 1
        r[2] += df11_acq
        r[3] += df17
        if not r[4] and (r[3] >= self.REL_DF17 or r[2] >= self.REL_DF11 or r[1] >= self.REL_ANY):
            r[4] = True
            self.reliable.add(a)
        self.accepted[a] += 1

    def feed(self, msg, now):
        if self.flip is None:
            self.flip = now + self.FILTER_TTL
        while now >= self.flip:
            self.old, self.cur = self.cur, set()
            self.flip += self.FILTER_TTL
        df, n = msg[0] >> 3, len(msg)
        if df in (17, 18) and n == 14:
            if crc24(msg[:11]) != int.from_bytes(msg[11:14], "big"):
                return
            a = "%02X%02X%02X" % (msg[1], msg[2], msg[3])
            if df == 18:
                if msg[0] & 7 in (1, 3, 5):
                    a = "~" + a
                self._accept(a, now)
            else:
                self.cur.add(a)
                self.learned.add(a)
                self._accept(a, now, df17=True)
        elif df == 11 and n == 7:
            syn = crc24(msg[:4]) ^ int.from_bytes(msg[4:7], "big")
            if syn & 0xFFFF80:
                return
            a = "%02X%02X%02X" % (msg[1], msg[2], msg[3])
            if syn == 0 or self.zero_iid:
                self.cur.add(a)
                self.learned.add(a)
                self._accept(a, now, df11_acq=True)
            elif self._known(a):
                self._accept(a, now)
            else:
                self._reject(a, "radar-triggered DF11")
        elif (df in (0, 4, 5) and n == 7) or (df in (16, 20, 21) and n == 14):
            k = 4 if n == 7 else 11
            a = "%06X" % (crc24(msg[:k]) ^ int.from_bytes(msg[k:k + 3], "big"))
            if self._known(a):
                self._accept(a, now)
            else:
                self._reject(a, "DF%d reply" % df)


class S1090Rules:
    """A replay, for --check, of the checks stream1090 applies before it passes a message on
    (github.com/mgrone/stream1090 at commit cba1556, include/DemodCore.hpp and ICAOCache.hpp).
    Fed the messages another decoder delivered, it shows what share of each kind stream1090
    would have passed on had it decoded exactly the same messages. On a receiver already
    running stream1090 it tells nothing, since those messages have passed the checks once.

    - Addresses live in a 65,536-slot table keyed by their low 16 bits; a new address in an
      occupied slot replaces the old one. An entry stays active for 10 s after it was last seen
      and trusted for 30 s after it last earned trust; a ticker visits each entry once a second.
    - A new address enters untrusted from a clean ADS-B message or DF11, and becomes trusted on
      a second sighting: within 30 s for ADS-B and code-0 DF11s, within 2 s for a DF11 with a
      radar's interrogator code (the frame that confirms it is held back too).
    - An address/parity reply (DF0/4/5/16/20/21) needs an active, trusted entry for its address.
      DF0/4/16/20 must then carry an altitude within 2,000 ft of the aircraft's last one, and
      DF5/21 the identity code of the aircraft's previous identity reply. A reply failing that
      still passes if the identical frame arrives again 100 us to 2 s later.

    Not replayed: stream1090's repairs of damaged frames and its 30 us duplicate window. Timing
    comes from the receiver's 12 MHz timestamps when they track the clock, else arrival time."""
    TTL_ACTIVE, TTL_TRUSTED = 10, 30            # ticker visits (seconds)
    TRUST_MAX, DF11_MAX, REJECT_MAX, MIN_GAP = 30_000_000, 2_000_000, 2_000_000, 100   # microseconds
    ALT_DELTA = 2000
    AP_SHORT, AP_LONG = (0, 4, 5), (16, 20, 21)
    PASS, REPEAT = "would pass", "would pass (exact repeat)"
    NOT_ACTIVE, NOT_TRUSTED = "address not active", "not trusted"
    ALT_FIRST, ALT_JUMP, ALT_BAD = "first altitude reply", "altitude more than 2,000 ft off", "altitude not decodable"
    SQ_NEW, SQ_DIFF, SQ_ZERO = "first or new identity code", "identity differs from confirmed", "identity code field 0"
    HELD_FIRST, HELD_CONFIRM, UNPAIRED = "held: first sighting", "held: confirming reply", "no second reply within 2 s"
    SCREEN, BAD_CRC = "address or type screened out", "bad checksum"
    VALUE_CHECK = (ALT_FIRST, ALT_JUMP, ALT_BAD, SQ_NEW, SQ_DIFF, SQ_ZERO)

    def __init__(self):
        self.tab = {}                   # slot -> [icao with CA, seen tick, trusted tick, squawk, squawk_cnt, alt25, alt_cnt]
        self.trust_c = [None] * 512     # direct-mapped candidate tables, as in ICAOCache
        self.df11_c = [None] * 256
        self.rej_c = [None] * 2048
        self.collisions = 0
        self.trusted_ever = set()       # 24-bit addresses that were trusted at some point
        self.df11 = {}                  # address -> [code-0 count, other-code count, last time, closest gap]
        self.base = None                # (timestamp seconds, arrival time) the timestamps are anchored to
        self.reanchors, self.ts_used, self.arrival_used = 0, 0, 0

    # ---- timing
    def clock(self, ts, now):
        """Seconds for this message: the receiver's 12 MHz timestamp, kept anchored to arrival time."""
        if ts and self.reanchors <= 20:
            t = ts / 12e6
            if self.base is None or abs(self.base[1] + t - self.base[0] - now) > 2.0:
                if self.base is not None:
                    self.reanchors += 1
                self.base = (t, now)
            self.ts_used += 1
            return self.base[1] + t - self.base[0]
        self.arrival_used += 1
        return now

    # ---- the address table
    def _slot(self, key, tick):
        e = self.tab.get(key)
        if e is not None and (e[1] is None or tick - e[1] > self.TTL_ACTIVE):
            del self.tab[key]           # the ticker found it expired and reset it
            return None
        return e

    def _find(self, addr, tick):
        e = self._slot(addr & 0xFFFF, tick)
        return e if e is not None and e[0] & 0xFFFFFF == addr else None

    def _find_ca(self, icao_ca, tick):
        e = self._slot(icao_ca & 0xFFFF, tick)
        return e if e is not None and e[0] == icao_ca else None

    def _insert(self, icao_ca, tick):
        key = icao_ca & 0xFFFF
        e = self._slot(key, tick)
        if e is not None and e[0] & 0xFFFFFF == icao_ca & 0xFFFFFF:
            e[0] = icao_ca              # only the capability changed; keep the aircraft's state
            return e
        if e is not None:
            self.collisions += 1
        e = self.tab[key] = [icao_ca, None, None, 0, 0, None, 0]
        return e

    def _alive(self, e, tick):
        return e[1] is not None and tick - e[1] < self.TTL_ACTIVE

    def _trusted(self, e, tick):
        return self._alive(e, tick) and e[2] is not None and tick - e[2] < self.TTL_TRUSTED

    def _seen(self, e, tick):
        e[1] = tick

    def _trust(self, e, tick):
        e[1] = e[2] = tick
        self.trusted_ever.add(e[0] & 0xFFFFFF)

    # ---- second-sighting tables
    @staticmethod
    def _hash32(v):
        return (v * 0x9E3779B1) & 0xFFFFFFFF

    def _confirm(self, table, idx, icao_ca, us, max_us):
        c = table[idx]
        if c is not None and c[0] == icao_ca:
            age = us - c[1]
            if self.MIN_GAP <= age <= max_us:
                table[idx] = None
                return True
            if age < self.MIN_GAP:
                return False
        table[idx] = (icao_ca, us)
        return False

    def _confirm_rejected(self, addr, msg, us):
        bits = 8 * len(msg)
        v = int.from_bytes(msg, "big")
        high, low = v >> 64, v & 0xFFFFFFFFFFFFFFFF
        mixed = low ^ ((high * 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF) ^ ((addr * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF)
        idx = mixed & 2047
        c = self.rej_c[idx]
        if c is not None and c[0] == bits and c[1] == addr and c[2] == v:
            age = us - c[3]
            if self.MIN_GAP <= age <= self.REJECT_MAX:
                self.rej_c[idx] = (bits, addr, v, us)
                return True
            if age < self.MIN_GAP:
                return False
        self.rej_c[idx] = (bits, addr, v, us)
        return False

    # ---- value checks
    @staticmethod
    def altitude(bits):
        """ModeS::decodeAltitude: feet from the 13-bit AC field, or None (metric, or invalid Gillham)."""
        if bits & 0x0040:
            return None
        if bits & 0x0010:
            return ((bits & 0xF) | (((bits >> 5) & 1) << 4) | (((bits >> 7) & 0x3F) << 5)) * 25 - 1000
        m = 0
        for bit, val in ((0x1000, 0x0010), (0x0800, 0x1000), (0x0400, 0x0020), (0x0200, 0x2000),
                         (0x0100, 0x0040), (0x0080, 0x4000), (0x0020, 0x0100), (0x0010, 0x0001),
                         (0x0008, 0x0200), (0x0004, 0x0002), (0x0002, 0x0400), (0x0001, 0x0004)):
            if bits & bit:
                m |= val
        if m & 0x8889 or not m & 0x00F0:
            return None
        one = 0
        for bit, x in ((0x0010, 7), (0x0020, 3), (0x0040, 1)):
            if m & bit:
                one ^= x
        if one & 5 == 5:
            one ^= 2
        if one > 5:
            return None
        five = 0
        for bit, x in ((0x0002, 0xFF), (0x0004, 0x7F), (0x1000, 0x3F), (0x2000, 0x1F),
                       (0x4000, 0x0F), (0x0100, 0x07), (0x0200, 0x03), (0x0400, 0x01)):
            if m & bit:
                five ^= x
        if five & 1:
            one = 6 - one
        hundreds = five * 5 + one - 13
        return None if hundreds < -12 else hundreds * 100

    def _check_alt(self, e, alt):
        """ICAOTable::checkAltitude; None when it passes, else the reason."""
        if e[5] is None:
            e[5] = int(alt / 25)
            return self.ALT_FIRST
        if abs(e[5] * 25 - alt) <= self.ALT_DELTA:
            e[5], e[6] = int(alt / 25), 1
            return None
        if e[6] == 0:
            e[5] = int(alt / 25)
        else:
            e[6] = 0
        return self.ALT_JUMP

    def _check_squawk(self, e, sq):
        """ICAOTable::checkSquawk; None when it passes, else the reason."""
        if sq == 0:
            return self.SQ_ZERO
        if e[3] == sq:
            e[4] = 1
            return None
        if e[4] == 0:
            e[3] = sq
            return self.SQ_NEW
        e[4] = 0
        return self.SQ_DIFF

    @staticmethod
    def check_icao(a):
        """Plausibility::checkICAO: coarse ranges of allocated addresses."""
        f = a >> 20
        if f in (0x1, 0x3, 0x7, 0xA):
            return True
        return {0x0: 0x004000 <= a <= 0x0DFFFF, 0x2: a <= 0x20FFFF, 0x4: a <= 0x4DFFFF, 0x5: a <= 0x51FFFF,
                0x6: a <= 0x60FFFF or 0x680000 <= a <= 0x68FFFF, 0x8: a <= 0x8AFFFF, 0x9: a <= 0x90FFFF,
                0xC: a <= 0xC3FFFF or 0xC80000 <= a <= 0xC9FFFF, 0xE: a <= 0xE9FFFF}.get(f, False)

    # ---- one message
    def feed(self, msg, ts, now):
        """Replay one message; returns what stream1090 would do with it (None if not applicable)."""
        t = self.last_t = self.clock(ts, now)
        tick, us = int(t), int(t * 1e6)
        df, n = msg[0] >> 3, len(msg)
        if df in (17, 18) and n == 14:
            if crc24(msg[:11]) != int.from_bytes(msg[11:14], "big"):
                return None
            addr = int.from_bytes(msg[1:4], "big")
            if addr == 0:
                return None
            icao_ca = ((msg[0] & 7) << 24) | addr
            e = self._find_ca(icao_ca, tick)
            if e is not None and self._trusted(e, tick):
                self._trust(e, tick)
                return self.PASS
            if e is None:
                if not self.check_icao(addr):
                    return self.SCREEN
                if df == 17 and (1 <= msg[0] & 7 <= 3 or 23 <= msg[4] >> 3 <= 27):
                    return self.SCREEN
            ok = self._confirm(self.trust_c, self._hash32(icao_ca) >> 23, icao_ca, us, self.TRUST_MAX)
            e = e if e is not None else self._insert(icao_ca, tick)
            if ok:
                self._trust(e, tick)
                return self.PASS
            self._seen(e, tick)
            return self.HELD_FIRST
        if df == 11 and n == 7:
            syn = crc24(msg[:4]) ^ int.from_bytes(msg[4:7], "big")
            addr = int.from_bytes(msg[1:4], "big")
            if addr == 0:
                return None
            icao_ca = ((msg[0] & 7) << 24) | addr
            if syn < 80:
                d = self.df11.get(addr)
                if d is None:
                    d = self.df11[addr] = [0, 0, None, None]
                d[syn != 0] += 1
                if d[2] is not None:
                    gap = t - d[2]
                    if d[3] is None or gap < d[3]:
                        d[3] = gap
                d[2] = t
            e = self._find_ca(icao_ca, tick)
            if syn == 0:
                if e is not None and self._trusted(e, tick):
                    self._trust(e, tick)
                    return self.PASS
                if self._confirm(self.trust_c, self._hash32(icao_ca) >> 23, icao_ca, us, self.TRUST_MAX):
                    if e is None and not self.check_icao(addr):
                        return self.SCREEN
                    e = e if e is not None else self._insert(icao_ca, tick)
                    self._trust(e, tick)
                    return self.PASS
                if e is not None:
                    self._seen(e, tick)
                elif self._find(addr, tick) is None:
                    if not self.check_icao(addr):
                        return self.SCREEN
                    self._seen(self._insert(icao_ca, tick), tick)
                return self.HELD_FIRST
            if syn < 80:
                if e is None or not self._trusted(e, tick):
                    if not self._confirm(self.df11_c, self._hash32(icao_ca) >> 24, icao_ca, us, self.DF11_MAX):
                        return self.UNPAIRED
                    if e is None and not self.check_icao(addr):
                        return self.SCREEN
                    e = e if e is not None else self._insert(icao_ca, tick)
                    self._trust(e, tick)
                    return self.HELD_CONFIRM
                self._trust(e, tick)
                return self.PASS
            if e is not None and self._trusted(e, tick):
                self._trust(e, tick)
                return self.PASS
            return self.BAD_CRC
        if (df in self.AP_SHORT and n == 7) or (df in self.AP_LONG and n == 14):
            k = n - 3
            addr = crc24(msg[:k]) ^ int.from_bytes(msg[k:], "big")
            if addr == 0:
                return None
            e = self._find(addr, tick)
            if e is None or not self._alive(e, tick):
                return self.NOT_ACTIVE
            if not self._trusted(e, tick):
                return self.NOT_TRUSTED
            field = ((msg[2] & 0x1F) << 8) | msg[3]
            if df in (5, 21):
                why = self._check_squawk(e, field)
            else:
                alt = self.altitude(field)
                why = self.ALT_BAD if alt is None else self._check_alt(e, alt)
            verdict = self.PASS
            if why is not None:
                if not self._confirm_rejected(addr, bytes(msg), us):
                    return why
                verdict = self.REPEAT
            self._trust(e, tick)
            return verdict
        return None


class AgreeCheck:
    """For --check: do the address/parity replies readsb counted carry the aircraft's own altitude
    and identity code? They are compared with values that no decoder's checks have touched:
    - DF0, DF4, DF16 and DF20 altitudes with the aircraft's ADS-B barometric altitude (DF17/DF18
      type codes 9-18) from the 5 s before;
    - DF5 and DF21 identity codes with the code the aircraft sends most often in DF5 replies over
      the run (aircraft with 3 or more), and with its ADS-B Mode A code (type code 28, subtype 1)
      where it sends one."""
    WINDOW, NEAR, FAR = 5.0, 200, 2000
    ALT_TYPES, ID_TYPES = (0, 4, 16, 20), (5, 21)
    MIN_REF = 3

    def __init__(self):
        self.adsb_alt = {}                                  # address -> (time, feet)
        self.adsb_code = {}                                 # address -> Counter of ADS-B Mode A codes
        self.alt = {df: Counter() for df in self.ALT_TYPES}
        self.codes = {df: {} for df in self.ID_TYPES}       # type -> address -> Counter of identity codes

    @staticmethod
    def adsb_altitude(a12):
        """Feet from the 12-bit altitude of an ADS-B airborne position, or None."""
        if a12 == 0:
            return None
        if a12 & 0x10:
            return ((((a12 & 0xFE0) >> 1) | (a12 & 0xF)) * 25) - 1000
        return S1090Rules.altitude(((a12 & 0xFC0) << 1) | (a12 & 0x3F))

    def feed(self, msg, t, counted):
        df, n = msg[0] >> 3, len(msg)
        if df in (17, 18) and n == 14:
            if (df == 18 and msg[0] & 7 != 0) or crc24(msg[:11]) != int.from_bytes(msg[11:14], "big"):
                return
            addr, tc = int.from_bytes(msg[1:4], "big"), msg[4] >> 3
            if 9 <= tc <= 18:
                ft = self.adsb_altitude((msg[5] << 4) | (msg[6] >> 4))
                if ft is not None:
                    self.adsb_alt[addr] = (t, ft)
            elif tc == 28 and msg[4] & 7 == 1:
                code = ((msg[5] & 0x1F) << 8) | msg[6]
                if code:
                    self.adsb_code.setdefault(addr, Counter())[code] += 1
            return
        if not counted or (df in (0, 4, 5) and n != 7) or (df in (16, 20, 21) and n != 14):
            return
        if df not in self.ALT_TYPES and df not in self.ID_TYPES:
            return
        k = n - 3
        addr = crc24(msg[:k]) ^ int.from_bytes(msg[k:], "big")
        field = ((msg[2] & 0x1F) << 8) | msg[3]
        if df in self.ID_TYPES:
            self.codes[df].setdefault(addr, Counter())[field] += 1
            return
        c = self.alt[df]
        ft = S1090Rules.altitude(field)
        if ft is None:
            c["all zeros" if field == 0 else "metric" if field & 0x40 else "invalid Gillham"] += 1
            return
        ref = self.adsb_alt.get(addr)
        if ref is None or t - ref[0] > self.WINDOW:
            c["no ADS-B altitude"] += 1
        else:
            d = abs(ft - ref[1])
            c["near" if d <= self.NEAR else "mid" if d <= self.FAR else "far"] += 1

    @staticmethod
    def _bins(codes, ref):
        """same / 1-2 bits / 3+ bits / no reference counts of identity codes against a reference per address."""
        b = Counter()
        for a, c in codes.items():
            m = ref.get(a)
            for code, k in c.items():
                if m is None:
                    b["none"] += k
                else:
                    d = bin(code ^ m).count("1")
                    b["same" if d == 0 else "1-2" if d <= 2 else "3+"] += k
        return b

    def identity(self):
        """Rows for the report: (label, type, Counter) against each reference, plus reference sizes."""
        mode = lambda d: {a: c.most_common(1)[0][0] for a, c in d.items() if sum(c.values()) >= self.MIN_REF}
        ref5, ref21 = mode(self.codes[5]), mode(self.codes[21])
        refa = {a: c.most_common(1)[0][0] for a, c in self.adsb_code.items()}
        rows = [("DF5 code", df, self._bins(self.codes[df], ref5)) for df in self.ID_TYPES]
        rows.append(("DF21 code", 21, self._bins(self.codes[21], ref21)))
        rows += [("ADS-B code", df, self._bins(self.codes[df], refa)) for df in self.ID_TYPES]
        heard = set(self.codes[5]) | set(self.codes[21])
        return rows, len(ref5), len(ref21), len(set(refa) & heard)


class RsDecoder:
    """Turns readsb's Beast frames into sightings: (hex, is_adsb, is_position_message).

    Address/parity replies (DF0/4/5/16/20/21) carry no readable address; it is recovered
    from the checksum, so a noise or corrupted frame still yields *some* address. Like
    readsb and PiAware, a reply only counts if its address was seen in an explicit-address
    message (DF11, DF17, DF18 CF0) within the last minute.

    All-call replies (DF11) must pass their checksum (interrogator code allowed). Any
    explicit address (DF11, DF17, DF18) counts once it has been heard twice within a
    minute, the same "more than one message" rule readsb and faup1090 apply before they
    list or report an aircraft. A real aircraft sends many messages a minute; a noise frame
    that error correction turned into a valid-looking message gives a random address once.

    Frames that fail these tests are returned as UNVERIFIED and tallied, but never counted
    as aircraft.
    """
    KNOWN_FOR = 60.0

    def __init__(self):
        self.known = {}                         # hex -> last time seen with an explicit address
        self.pending = {}                       # hex -> time of a first, unconfirmed message
        self.confirmed = {}                     # hex -> last time, once heard twice
        self.last_expire = 0.0

    def _confirm(self, hexid, now):
        """True once an explicit address has been heard twice within KNOWN_FOR seconds."""
        seen = self.confirmed.get(hexid)
        if seen is not None and now - seen <= self.KNOWN_FOR:
            self.confirmed[hexid] = now
            return True
        first = self.pending.get(hexid)
        if first is not None and now - first <= self.KNOWN_FOR:
            del self.pending[hexid]
            self.confirmed[hexid] = now
            return True
        self.pending[hexid] = now
        return False

    def decode(self, ftype, frame, now):
        if ftype == 0x31 or int.from_bytes(frame[0:6], "big") == MLAT_MAGIC:
            return None
        msg = frame[7:]
        df = msg[0] >> 3
        if df in (17, 18) and len(msg) == 14:
            cf = msg[0] & 7
            if df == 18 and cf == 4:
                return None                     # TIS-B management message, no aircraft
            hexid = "%02X%02X%02X" % (msg[1], msg[2], msg[3])
            if df == 18 and cf in (1, 3, 5):
                hexid = "~" + hexid             # non-ICAO address, written as PiAware writes it
            if not self._confirm(hexid, now):
                return UNVERIFIED               # wait for a second message from this address
            if not hexid.startswith("~") and (df == 17 or cf == 0):
                self.known[hexid] = now         # heard directly from the aircraft
            tc = msg[4] >> 3
            is_pos = cf != 3 if df == 18 else True
            return (hexid, True, is_pos and (5 <= tc <= 18 or 20 <= tc <= 22))
        if df == 11 and len(msg) == 7:
            if (crc24(msg[:4]) ^ int.from_bytes(msg[4:7], "big")) & 0xFFFF80:
                return UNVERIFIED               # fails its checksum
            hexid = "%02X%02X%02X" % (msg[1], msg[2], msg[3])
            if not self._confirm(hexid, now):
                return UNVERIFIED               # wait for a second reply
            self.known[hexid] = now
            return (hexid, False, False)
        if (df in AP_SHORT and len(msg) == 7) or (df in AP_LONG and len(msg) == 14):
            hexid = "%06X" % (crc24(msg[:-3]) ^ int.from_bytes(msg[-3:], "big"))
            seen = self.known.get(hexid)
            if seen is None or now - seen > self.KNOWN_FOR:
                return UNVERIFIED
            return (hexid, False, False)
        return None

    def expire(self, now):
        if now - self.last_expire >= self.KNOWN_FOR:
            self.known = {k: t for k, t in self.known.items() if now - t <= self.KNOWN_FOR}
            self.pending = {k: t for k, t in self.pending.items() if now - t <= self.KNOWN_FOR}
            self.confirmed = {k: t for k, t in self.confirmed.items() if now - t <= self.KNOWN_FOR}
            self.last_expire = now


# ---------------------------------------------------------------- FlightAware side

# faup978 sometimes drops the tab after a field's source letter ("-128 0 Aspeed\t77 0 A"),
# which would shift every later key and value; put it back.
TSV_GLITCH = re.compile(r"( \d+ [A-Z])([a-z][a-z_]*\t)")


def faup_fields(line):
    """One faup1090/faup978 TSV line as a dict, or None if it names no aircraft."""
    f = TSV_GLITCH.sub("\\1\t\\2", line).rstrip("\n").split("\t")
    if len(f) < 4:
        return None
    d = dict(zip(f[0::2], f[1::2]))
    return d if d.get("hexid") else None


def faup_info(d):
    """The values shown in the page's live feed. Data fields read "<value> <age> <source>"."""
    def value(key):
        v = d.get(key)
        if not v:
            return None
        parts = v.rsplit(" ", 2)
        return (parts[0] if len(parts) == 3 else v).strip("{} ") or None

    return {"ident": value("ident"), "alt": value("alt"), "gs": value("speed") or value("gs"),
            "squawk": value("squawk")}


def parse_faup(line):
    """Return (hex, is_adsb, has_position, info, position_time, data_time, position_text) for
    one faup1090 TSV line, or None."""
    d = faup_fields(line)
    if not d:
        return None
    hexid = d["hexid"]
    # es_op_status is the raw ADS-B operational status message and carries no source letter
    adsb = d.get("addrtype", "").startswith(("adsb", "adsr")) or "es_op_status" in d or any(
        v.endswith(" A") for k, v in d.items() if k not in ("_v", "clock", "hexid"))
    return (hexid.upper(), adsb, "position" in d, faup_info(d), position_time(d), data_time(d),
            d["position"].rsplit(" ", 2)[0] if "position" in d else None)


def data_time(d):
    """Epoch second of the newest data a report carries: its clock minus the smallest age
    among its fields ("<value> <age> <source>"). A report sent just after an hour ends
    often carries only data from before it."""
    try:
        clock = int(d["clock"])
    except (KeyError, ValueError):
        return None
    ages = []
    for k, v in d.items():
        if k in ("clock", "hexid", "_v", "addrtype"):
            continue
        parts = v.rsplit(" ", 2)
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isalpha():   # value, age, source letter
            ages.append(int(parts[1]))
    return clock - min(ages) if ages else None


def position_time(d):
    """Epoch second the reported position was decoded: the report's clock minus the
    position's age ("position {lat lon nic rc} <age> <source>")."""
    try:
        return int(d["clock"]) - int(d["position"].rsplit(" ", 2)[1])
    except (KeyError, ValueError, IndexError, AttributeError):
        return None


def faup978_parser():
    """Parser for faup978 lines: (hex, own_ads_b, has_position, info).

    faup978 gives an aircraft's addrtype only in its first report, so it is remembered.
    "Own" is an aircraft (or vehicle) sending its own UAT ADS-B; TIS-B and ADS-R targets
    are rebroadcasts sent by ground stations.
    """
    kinds = {}

    def parse(line):
        d = faup_fields(line)
        if not d:
            return None
        hexid = d["hexid"].upper()
        addrtype = d.get("addrtype")
        if addrtype:
            if len(kinds) > 20000:
                kinds.clear()
            kinds[hexid] = not addrtype.startswith(("tisb", "adsr"))
        return hexid, kinds.get(hexid, True), "position" in d, faup_info(d), position_time(d), data_time(d)

    return parse


# ---------------------------------------------------------------- 978 MHz (UAT) side

UAT_REBROADCAST = (2, 3, 6)                    # address qualifiers: TIS-B ICAO, TIS-B track file, ADS-R


def _uat_latlon(b, i):
    """23-bit latitude and 24-bit longitude starting at byte i, as used by UAT."""
    raw_lat = (b[i] << 15) | (b[i + 1] << 7) | (b[i + 2] >> 1)
    raw_lon = ((b[i + 2] & 1) << 23) | (b[i + 3] << 15) | (b[i + 4] << 7) | (b[i + 5] >> 1)
    lat, lon = raw_lat * 360.0 / 16777216, raw_lon * 360.0 / 16777216
    if lat > 90:
        lat -= 180
    if lon > 180:
        lon -= 360
    return raw_lat, raw_lon, lat, lon


def parse_uat_raw(line):
    """One line of dump978-fa's raw output (port 30978).

    "-<hex>;rs=..;rssi=..;t=..;" is a message from an aircraft (or a TIS-B/ADS-R rebroadcast)
    -> ("down", hex, own, has_position, errors_corrected, rssi)
    "+<hex>;..." is a ground station uplink (FIS-B)
    -> ("up", station, lat, lon, errors_corrected, rssi)
    """
    line = line.strip()
    if len(line) < 3 or line[0] not in "+-":
        return None
    hexpart, _, rest = line[1:].partition(";")
    try:
        b = bytes.fromhex(hexpart)
    except ValueError:
        return None
    errors, rssi = 0, None
    for kv in rest.split(";"):
        k, _, v = kv.partition("=")
        try:
            if k == "rs":
                errors = int(v)
            elif k == "rssi":
                rssi = float(v)
        except ValueError:
            pass
    if line[0] == "-":
        if len(b) not in (18, 34):
            return None
        qualifier = b[0] & 7
        addr = "%02X%02X%02X" % (b[1], b[2], b[3])
        hexid = addr if qualifier == 0 else "~" + addr
        has_pos = False
        if (b[0] >> 3) <= 10:                   # payload types with a state vector
            raw_lat, raw_lon, _, _ = _uat_latlon(b, 4)
            has_pos = raw_lat != 0 or raw_lon != 0
        return ("down", hexid, qualifier not in UAT_REBROADCAST, has_pos, errors, rssi)
    if len(b) < 8:
        return None
    raw_lat, raw_lon, lat, lon = _uat_latlon(b, 0)
    if raw_lat == 0 and raw_lon == 0:
        return ("up", "unknown", None, None, errors, rssi)
    return ("up", f"{lat:.3f},{lon:.3f}", lat, lon, errors, rssi)


def distance_km(a, b):
    (lat1, lon1), (lat2, lon2) = a, b
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


# ---------------------------------------------------------------- notes and events

NOTE_FIELDS = ["time_epoch", "time_utc", "kind", "text"]


def append_note(state_dir, filename, text, kind, when=None):
    """Append one note to notes.csv (yours) or events.csv (the service's)."""
    when = time.time() if when is None else when
    path = os.path.join(state_dir, filename)
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=NOTE_FIELDS)
        if new:
            w.writeheader()
        w.writerow({"time_epoch": int(when),
                    "time_utc": datetime.datetime.fromtimestamp(when, datetime.timezone.utc)
                                                 .strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "kind": kind, "text": " ".join(str(text).split())[:200]})
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def read_notes(state_dir, since):
    out = []
    for filename in ("notes.csv", "events.csv"):
        try:
            with open(os.path.join(state_dir, filename), newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        t = int(r["time_epoch"])
                    except (KeyError, ValueError, TypeError):
                        continue
                    if t >= since:
                        n = {"t": t, "kind": r.get("kind") or "note", "text": r.get("text") or ""}
                        n["band"] = note_band(n)
                        out.append(n)
        except OSError:
            pass
    out.sort(key=lambda n: n["t"])
    return out


def note_band(n):
    """Which view an entry belongs to: "1090", "978", or "all" (your notes, fa-funnel itself)."""
    if n["kind"] == "note":
        return "all"
    t = n["text"]
    if "978" in t:
        return "978"
    if "1090" in t or "readsb" in t or "decoder connection" in t:
        return "1090"
    return "all"


def _span_text(secs):
    m = max(1, round(secs / 60))
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60} min"


def condense_events(notes, together=120):
    """One row per happening. fa-funnel's stop and start become "restarted"; the inputs
    that drop together when PiAware restarts a decoder become one row, kept off the
    charts ("routine") unless something stayed down for over a minute."""
    items = sorted(notes, key=lambda n: n["t"])
    merged, used = [], set()
    for i, n in enumerate(items):
        if i in used:
            continue
        if n["kind"] == "event" and n["text"] == "fa-funnel stopped":
            j = next((j for j in range(i + 1, len(items))
                      if items[j]["kind"] == "event" and items[j]["text"].startswith("fa-funnel ")), None)
            nxt = items[j]["text"] if j is not None else ""
            if j is not None and (nxt.endswith(" started") or " updated to " in nxt):
                used.add(j)
                gap = items[j]["t"] - n["t"]
                upd = nxt.split(" updated to ", 1)[1] if " updated to " in nxt else None
                kind = n["kind"]
                if gap <= 300:
                    text = "fa-funnel updated to " + upd if upd else "fa-funnel restarted"
                    if not upd and gap <= Collector.BLIP:
                        kind = "routine"            # a quick restart loses next to nothing
                else:
                    text = "fa-funnel stopped for " + _span_text(gap) + ("; updated to " + upd if upd else "")
                n = dict(n, text=text, kind=kind)
        merged.append(n)

    def fold(c):
        if len(c) == 1:
            return c[0]
        texts = list(dict.fromkeys(x["text"] for x in c))
        long_outage = any("over a minute" in x for x in texts)
        restart = next((x for x in texts if x.startswith("PiAware restarted")), None)
        if restart:
            secs = [int(m.group(1)) for m in (re.search(r"dropped for (\d+) s", x) for x in texts) if m]
            others = [x for x in texts if "over a minute" in x]
            text = restart + (f"; back after {max(secs)} s" if secs and not others else "")
            text += "".join("; " + x for x in others)
            kind = "event" if long_outage else "routine"
        else:
            text = "; ".join(texts)
            kind = "event" if any(x["kind"] == "event" for x in c) else "routine"
        return {"t": c[0]["t"], "kind": kind, "text": text, "band": c[0]["band"]}

    rows, open_ = [], {}
    for n in merged:
        if n["kind"] == "note" or n["text"].startswith("fa-funnel "):
            rows.append(n)
            continue
        c = open_.get(n["band"])
        if c and n["t"] - c[0]["t"] <= together:
            c.append(n)
        else:
            if c:
                rows.append(fold(c))
            open_[n["band"]] = [n]
    rows.extend(fold(c) for c in open_.values())
    rows.sort(key=lambda n: n["t"])
    return rows


def parse_when(text):
    """'2026-12-04T14:00Z', '2026-12-04 14:00' or '14:00' (today, UTC) -> epoch seconds."""
    s = text.strip().upper().rstrip("Z").replace(" ", "T")
    now = datetime.datetime.now(datetime.timezone.utc)
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%H:%M"):
        try:
            dt = datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            dt = now.replace(hour=dt.hour, minute=dt.minute, second=0, microsecond=0)
        return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    raise ValueError(f"cannot read time {text!r}; use 2026-12-04T14:00Z or 14:00 (UTC)")


def find_faup_cmd():
    """Command line of PiAware's own faup1090 (not one of ours)."""
    return find_helper("faup1090", need_stdout=True)


def find_faup978_cmd():
    """Command line of PiAware's own faup978 (not one of ours)."""
    return find_helper("faup978")


def find_helper(name, need_stdout=False):
    me = os.getpid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = [a.decode() for a in f.read().split(b"\0") if a]
            if not argv or not argv[0].endswith(name) or (need_stdout and "--stdout" not in argv):
                continue
            with open(f"/proc/{pid}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
            if ppid == me:
                continue
            return argv
        except (OSError, ValueError, IndexError, UnicodeDecodeError):
            continue
    return None


# ---------------------------------------------------------------- accounting

class TrackMinutes:
    """Aircraft-minutes with a position, on each side: hex -> set of epoch minutes.

    A readsb minute counts when readsb decoded a position for that aircraft in that minute;
    a FlightAware minute counts when a report carried a position decoded in that minute.
    Matched minutes are in both, so matched / readsb is the share of track that reached
    FlightAware.
    """
    def _tm_init(self):
        self.rs_tm = {}
        self.fa_tm = {}

    def add_rs_minute(self, hexid, minute):
        self.rs_tm.setdefault(hexid, set()).add(minute)

    def add_fa_minute(self, hexid, minute):
        self.fa_tm.setdefault(hexid, set()).add(minute)

    def track_row(self):
        return {
            "rs_track_min": sum(len(v) for v in self.rs_tm.values()),
            "fa_track_min": sum(len(v) for v in self.fa_tm.values()),
            "track_min_matched": sum(len(v & self.rs_tm.get(h, set())) for h, v in self.fa_tm.items()),
        }

    def track_json(self):
        base = self.start // 60                 # store minutes relative to the bucket start
        return {"rs_tm": {h: sorted(m - base for m in v) for h, v in self.rs_tm.items()},
                "fa_tm": {h: sorted(m - base for m in v) for h, v in self.fa_tm.items()}}

    def track_from_json(self, d):
        base = self.start // 60
        self.rs_tm = {str(h): {base + int(m) for m in v} for h, v in (d.get("rs_tm") or {}).items()}
        self.fa_tm = {str(h): {base + int(m) for m in v} for h, v in (d.get("fa_tm") or {}).items()}


class Bucket(TrackMinutes):
    FIELDS = FIELDS

    def __init__(self, start, partial):
        self.start = start
        self.partial = partial
        self.rs_pos = 0
        self.rs = {}            # hex -> heard via ADS-B
        self.fa = {}            # hex -> [reports, ADS-B]
        self.fa_pos = 0
        self.rs_unv = 0         # address/parity replies from no known aircraft
        self.dfn = {}           # DF -> messages
        self.dfu = {}           # DF -> of which unverified
        self.df_partial = False # counting by type began partway through (update to 1.0.3)
        self.fa_posac = set()   # aircraft with at least one report carrying a position
        self.posac_partial = False  # that began partway through (update to 1.0.15)
        self.decoders = set()   # decoder(s) seen feeding readsb (airspy_adsb, stream1090)
        self.fa_data = set()    # aircraft with a report carrying an identity, altitude, speed or squawk
        self.fa_pos_rep = 0     # position reports repeating the aircraft's previous position
        self.diag_partial = False   # those two began partway through (update to 1.0.19)
        self.rf = [0, 0.0, 0.0, 0.0, 0.0]   # RF level: slices, then median, floor, top, DC x slices
        self.rf_ref = [0, 0.0]              # slices with a receiver reference, and reference x slices
        self._tm_init()

    def add_rf(self, slices, median, floor, top, dc, ref=None):
        self.rf[0] += slices
        self.rf[1] += median * slices
        self.rf[2] += floor * slices
        self.rf[3] += top * slices
        self.rf[4] += dc * slices
        if ref is not None:
            self.rf_ref[0] += slices
            self.rf_ref[1] += ref * slices

    def rf_row(self):
        n = self.rf[0]
        if n <= 0:
            return {k: None for k in RF_FIELDS}
        return {"rf_median_dbfs": round(self.rf[1] / n, 2), "rf_floor_dbfs": round(self.rf[2] / n, 2),
                "rf_top_dbfs": round(self.rf[3] / n, 2), "rf_dc_codes": round(self.rf[4] / n, 2),
                "rf_slices": n,
                "rf_ref_dbfs": round(self.rf_ref[1] / self.rf_ref[0], 2) if self.rf_ref[0] > 0 else None}

    def add_df(self, dfn, dfu):
        for d, n in dfn.items():
            self.dfn[d] = self.dfn.get(d, 0) + n
        for d, n in dfu.items():
            self.dfu[d] = self.dfu.get(d, 0) + n

    def df_row(self):
        out = {}
        for d in DF_TRACKED:
            out[f"rs_df{d}"] = self.dfn.get(d, 0)
            out[f"rs_df{d}_unv"] = self.dfu.get(d, 0)
        out["rs_df_other"] = sum(n for d, n in self.dfn.items() if d not in DF_TRACKED)
        out["rs_df_other_unv"] = sum(n for d, n in self.dfu.items() if d not in DF_TRACKED)
        return out

    def add_rs(self, hexid, adsb, is_pos, minute=None):
        if is_pos:
            self.rs_pos += 1
            if minute is not None:
                self.add_rs_minute(hexid, minute)
        if adsb:
            self.rs[hexid] = True
        else:
            self.rs.setdefault(hexid, False)

    def add_fa(self, hexid, adsb, has_pos, has_data=False, repeat=False):
        e = self.fa.get(hexid)
        if e is None:
            self.fa[hexid] = [1, adsb]
        else:
            e[0] += 1
            if adsb:
                e[1] = True
        if has_pos:
            self.fa_pos += 1
            self.fa_posac.add(hexid)
            if repeat:
                self.fa_pos_rep += 1
        if has_data:
            self.fa_data.add(hexid)

    def diag_row(self):
        """The 1.0.19 breakdown of reports and aircraft without a position."""
        if self.posac_partial:
            return {k: None for k in DIAG_FIELDS}
        nopos = [(h, v[0]) for h, v in self.fa.items() if h not in self.fa_posac]
        return {
            "fa_reports_pos_repeat": None if self.diag_partial else self.fa_pos_rep,
            "fa_nopos_1report": sum(1 for _, n in nopos if n == 1),
            "fa_nopos_2to4": sum(1 for _, n in nopos if 2 <= n <= 4),
            "fa_nopos_nonicao": sum(1 for h, _ in nopos if h.startswith("~")),
            "fa_nopos_nodata": None if self.diag_partial else sum(1 for h, _ in nopos if h not in self.fa_data),
        }

    def row(self):
        rs_adsb = sum(1 for v in self.rs.values() if v)
        fa_adsb = sum(1 for v in self.fa.values() if v[1])
        reports = sum(v[0] for v in self.fa.values())
        reports_adsb = sum(v[0] for v in self.fa.values() if v[1])
        return {
            "start_utc": datetime.datetime.fromtimestamp(self.start, datetime.timezone.utc)
                                          .strftime("%Y-%m-%dT%H:%M:%SZ"),
            "start_epoch": self.start,
            "partial": 1 if self.partial else 0,
            "rs_positions": self.rs_pos,
            "rs_aircraft": len(self.rs),
            "rs_adsb": rs_adsb,
            "rs_modes": len(self.rs) - rs_adsb,
            "fa_reports": reports,
            "fa_reports_pos": self.fa_pos,
            "fa_reports_adsb": reports_adsb,
            "fa_reports_other": reports - reports_adsb,
            "fa_aircraft": len(self.fa),
            "fa_adsb": fa_adsb,
            "fa_other": len(self.fa) - fa_adsb,
            "rs_ap_unverified": self.rs_unv,
            **self.track_row(),
            **self.df_row(),
            "fa_aircraft_pos": None if self.posac_partial else len(self.fa_posac),
            "decoder": ", ".join(sorted(self.decoders)),
            **self.diag_row(),
            **self.rf_row(),
        }

    def to_json(self):
        # copies: the file is written after the lock is released, while workers keep adding
        return dict({"start": self.start, "partial": self.partial, "rs_pos": self.rs_pos,
                     "rs": dict(self.rs), "fa": {k: list(v) for k, v in self.fa.items()},
                     "fa_pos": self.fa_pos, "rs_unv": self.rs_unv,
                     "dfn": {str(k): v for k, v in self.dfn.items()},
                     "dfu": {str(k): v for k, v in self.dfu.items()}, "df_partial": self.df_partial,
                     "fa_posac": sorted(self.fa_posac), "posac_partial": self.posac_partial,
                     "decoders": sorted(self.decoders), "fa_data": sorted(self.fa_data),
                     "fa_pos_rep": self.fa_pos_rep, "diag_partial": self.diag_partial,
                     "rf": list(self.rf), "rf_ref": list(self.rf_ref)},
                    **self.track_json())

    @classmethod
    def from_json(cls, d):
        try:
            b = cls(int(d["start"]), bool(d["partial"]))
            b.rs_pos = int(d["rs_pos"])
            b.rs = {str(k): bool(v) for k, v in d["rs"].items()}
            b.fa = {str(k): [int(v[0]), bool(v[1])] for k, v in d["fa"].items()}
            b.fa_pos = int(d["fa_pos"])
            b.rs_unv = int(d.get("rs_unv", 0))
            b.dfn = {int(k): int(v) for k, v in d.get("dfn", {}).items()}
            b.dfu = {int(k): int(v) for k, v in d.get("dfu", {}).items()}
            b.df_partial = bool(d.get("df_partial", "dfn" not in d))
            b.fa_posac = {str(h) for h in d.get("fa_posac", [])}
            b.posac_partial = bool(d.get("posac_partial", "fa_posac" not in d))
            b.decoders = {str(x) for x in d.get("decoders", [])}
            b.fa_data = {str(h) for h in d.get("fa_data", [])}
            b.fa_pos_rep = int(d.get("fa_pos_rep", 0))
            b.diag_partial = bool(d.get("diag_partial", "fa_data" not in d))
            rf = d.get("rf")
            if isinstance(rf, list) and len(rf) == 5:
                b.rf = [int(rf[0])] + [float(x) for x in rf[1:]]
            rr = d.get("rf_ref")
            if isinstance(rr, list) and len(rr) == 2:
                b.rf_ref = [int(rr[0]), float(rr[1])]
            b.track_from_json(d)
            return b
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            return None

    def empty(self):
        return not (self.rs or self.fa or self.rs_unv or self.dfn)


FIELDS_978 = ["start_utc", "start_epoch", "partial",
              "rs_messages", "rs_positions", "rs_aircraft", "rs_own", "rs_rebroadcast",
              "rs_fec", "rs_rssi_avg", "up_messages", "up_fec", "up_stations",
              "fa_reports", "fa_reports_pos", "fa_aircraft", "fa_own", "fa_rebroadcast",
              "rs_track_min", "fa_track_min", "track_min_matched"]


class Bucket978(TrackMinutes):
    """978 MHz totals for one period: dump978-fa's messages and uplinks, and faup978's reports."""
    FIELDS = FIELDS_978

    def __init__(self, start, partial):
        self.start = start
        self.partial = partial
        self.msgs = self.pos = self.fec = 0
        self.rssi_sum = 0.0
        self.rssi_n = 0
        self.ups = self.up_fec = 0
        self.stations = set()
        self.rs = {}            # hex -> sends its own ADS-B (not only rebroadcast)
        self.fa = {}            # hex -> [reports, own]
        self.fa_pos = 0
        # used by the add_fa shared with the 1090 bucket, not reported for 978 (from 1.0.19:
        # without them the first report carrying a position stopped faup978's reader, 1.0.15-1.0.18)
        self.fa_posac, self.fa_data, self.fa_pos_rep = set(), set(), 0
        self._tm_init()

    def add_down(self, hexid, own, has_pos, errors, rssi, minute=None):
        # PiAware forwards no TIS-B or ADS-R rebroadcasts, so only own-UAT track can reach FlightAware
        if own and has_pos and minute is not None:
            self.add_rs_minute(hexid, minute)
        self.msgs += 1
        self.pos += has_pos
        self.fec += errors > 0
        if rssi is not None:
            self.rssi_sum += rssi
            self.rssi_n += 1
        self.rs[hexid] = self.rs.get(hexid, False) or own

    def add_up(self, station, errors):
        self.ups += 1
        self.up_fec += errors > 0
        if station != "unknown":
            self.stations.add(station)

    add_fa = Bucket.add_fa

    def empty(self):
        return not (self.msgs or self.ups or self.fa)

    def row(self):
        own = sum(1 for v in self.rs.values() if v)
        fa_own = sum(1 for v in self.fa.values() if v[1])
        return {
            "start_utc": datetime.datetime.fromtimestamp(self.start, datetime.timezone.utc)
                                          .strftime("%Y-%m-%dT%H:%M:%SZ"),
            "start_epoch": self.start,
            "partial": 1 if self.partial else 0,
            "rs_messages": self.msgs,
            "rs_positions": self.pos,
            "rs_aircraft": len(self.rs),
            "rs_own": own,
            "rs_rebroadcast": len(self.rs) - own,
            "rs_fec": self.fec,
            "rs_rssi_avg": round(self.rssi_sum / self.rssi_n, 1) if self.rssi_n else None,
            "up_messages": self.ups,
            "up_fec": self.up_fec,
            "up_stations": len(self.stations),
            "fa_reports": sum(v[0] for v in self.fa.values()),
            "fa_reports_pos": self.fa_pos,
            "fa_aircraft": len(self.fa),
            "fa_own": fa_own,
            "fa_rebroadcast": len(self.fa) - fa_own,
            **self.track_row(),
        }

    def to_json(self):
        return dict({"start": self.start, "partial": self.partial, "msgs": self.msgs, "pos": self.pos,
                     "fec": self.fec, "rssi_sum": self.rssi_sum, "rssi_n": self.rssi_n, "ups": self.ups,
                     "up_fec": self.up_fec, "stations": sorted(self.stations), "rs": dict(self.rs),
                     "fa": {k: list(v) for k, v in self.fa.items()}, "fa_pos": self.fa_pos},
                    **self.track_json())

    @classmethod
    def from_json(cls, d):
        try:
            b = cls(int(d["start"]), bool(d["partial"]))
            for k in ("msgs", "pos", "fec", "rssi_n", "ups", "up_fec", "fa_pos"):
                setattr(b, k, int(d[k]))
            b.rssi_sum = float(d["rssi_sum"])
            b.stations = {str(x) for x in d["stations"]}
            b.rs = {str(k): bool(v) for k, v in d["rs"].items()}
            b.fa = {str(k): [int(v[0]), bool(v[1])] for k, v in d["fa"].items()}
            b.track_from_json(d)
            return b
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            return None


class Band:
    """What differs between the 1090 MHz and 978 MHz collectors."""
    def __init__(self, key, prefix, bucket, sources, lost_text, live_keys, per_minute, skip_empty, blip_text):
        self.key = key
        self.prefix = prefix                    # file name prefix in the state directory
        self.bucket = bucket
        self.sources = sources                  # the two inputs; both up = a complete period
        self.lost_text = lost_text              # event recorded when an input drops
        self.live_keys = live_keys              # per-second counters for the live strip
        self.per_minute = per_minute            # counters the page shows per minute
        self.skip_empty = skip_empty            # don't write rows for periods with no data at all
        self.blip_text = blip_text              # routine event when an input is back within a minute


BAND_1090 = Band("1090", "", Bucket, ("readsb", "faup"),
                 {"readsb": "{dec} connection lost for over a minute", "faup": "faup1090 copy down for over a minute"},
                 ("msgs", "pos", "unv", "reports"), ("reports",), False,
                 {"readsb": "{dec} connection dropped for {s} s", "faup": "faup1090 copy restarted ({s} s)"})
BAND_978 = Band("978", "uat_", Bucket978, ("dump978", "faup"),
                {"dump978": "dump978-fa connection lost for over a minute", "faup": "faup978 copy down for over a minute"},
                ("msgs", "pos", "up", "reports", "fec", "rssi", "rssin"),
                ("msgs", "pos", "reports", "fec", "rssi", "rssin"), True,
                {"dump978": "dump978-fa connection dropped for {s} s", "faup": "faup978 copy restarted ({s} s)"})


PEERS_FILE = "/etc/fa-funnel/peers"


class Peers:
    """The sites the page can compare with: each --peer, then the peers file, one site per line
    as a URL and an optional name ("http://skyspy:8091 skyspy"; # starts a comment). The file is
    read again whenever it changes, so sites can be added or removed without a restart. A line
    naming this computer is skipped, so one file can be copied to every site. The first site is
    the page's default; the page's "Compare with" menu picks among them."""

    def __init__(self, cli=None, path=PEERS_FILE, site=None):
        self.path = path
        me = (site or socket.gethostname()).split(".")[0].lower()
        self.me = {me, socket.gethostname().split(".")[0].lower()}
        self.cli = [p for p in (self.parse(u, "--peer") for u in (cli or [])) if p]
        self.file = []
        self.seen = None                  # (mtime, size) of the file when last read
        self.lock = threading.Lock()

    def parse(self, line, where):
        parts = line.split("#", 1)[0].split()
        if not parts:
            return None
        url = parts[0].rstrip("/")
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            log(f"{where}: not a comparison site URL, skipped: {parts[0]}")
            return None
        name = " ".join(parts[1:])
        if name:
            return {"url": url, "name": name[:40], "named": True}
        host = u.hostname
        if not re.fullmatch(r"[0-9.]+|.*:.*", host):    # a name, not an IP address: its first part
            host = host.split(".")[0]
        return {"url": url, "name": host, "named": False}

    def is_me(self, p):
        return (urlsplit(p["url"]).hostname or "").split(".")[0].lower() in self.me

    def _reread(self):
        if not self.path:
            return
        try:
            st = os.stat(self.path)
        except OSError:
            if self.seen is not None:
                log(f"{self.path} is gone; comparison sites are now the --peer ones only")
            self.seen, self.file = None, []
            return
        key = (st.st_mtime, st.st_size)
        if key == self.seen:
            return
        self.seen = key
        found = []
        try:
            with open(self.path, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    p = self.parse(line, f"{self.path} line {n}")
                    if not p or self.is_me(p):
                        continue
                    q = next((x for x in found if x["url"] == p["url"]), None)
                    if q is None:
                        found.append(p)
                    elif p["named"] and not q["named"]:     # listed twice: keep the name
                        q.update(name=p["name"], named=True)
        except OSError as e:
            log(f"cannot read {self.path}: {e}")
            return
        self.file = found
        log(f"comparison sites from {self.path}: " + (", ".join(p["name"] for p in found) or "none"))

    def list(self):
        """[{"url", "name"}], --peer ones first. A site in both keeps the name the file gives it;
        two sites that would show the same name get their port added."""
        with self.lock:
            self._reread()
            by_url = OrderedDict()
            for p in self.cli + self.file:
                q = by_url.get(p["url"])
                if q is None:
                    by_url[p["url"]] = dict(p)
                elif p["named"] and not q["named"]:
                    q.update(name=p["name"], named=True)
            out = list(by_url.values())
            names = Counter(p["name"] for p in out)
            for p in out:
                port = urlsplit(p["url"]).port
                if names[p["name"]] > 1 and not p["named"] and port:
                    p["name"] = f"{p['name']}:{port}"
            return [{"url": p["url"], "name": p["name"]} for p in out]


class Collector:
    LIVE_SECONDS = 660                          # per-second counters kept for the live strip

    def __init__(self, state_dir, period, day_len, keep_hourly=0, keep_daily=0, peer=None, site=None,
                 band=BAND_1090):
        self.band = band
        self.fields = band.bucket.FIELDS
        self.lock = threading.Lock()
        self.site = site or socket.gethostname()
        self.state_dir = state_dir
        self.period = period
        self.day_len = day_len
        self.keep = {"hourly": keep_hourly, "daily": keep_daily}   # days; 0 = keep everything
        self.peers = peer if isinstance(peer, Peers) else Peers([peer] if peer else [], path=None, site=site)
        self.up = {s: False for s in band.sources}
        self.down_since = {}                    # input -> when it dropped, while it is down
        self.down_name = {}                     # input -> the decoder's name when it dropped
        self.out = set(band.sources)            # inputs down for longer than BLIP (or not yet connected)
        self.faup_cmd = None
        self.faup_proc = None
        self.live = deque(maxlen=self.LIVE_SECONDS)    # [second] + one counter per band.live_keys
        self.live_index = {k: i + 1 for i, k in enumerate(band.live_keys)}
        self.stations = {}                      # 978: ground station -> position and recent uplinks
        self.started = time.time()
        self.feed = OrderedDict()               # hex -> latest report details, newest last
        self.last_pos_t = {}                    # hex -> (time, text) of the newest position reported
        self.progress = {}                      # day start -> {hour boundary: day totals so far}
        self.last_event = {}
        self.stopping = False                   # a clean stop is not an outage worth marking
        self.closing = []                       # closed periods still taking late FlightAware positions
        os.makedirs(state_dir, exist_ok=True)
        now = time.time()
        self.hour = band.bucket(self._floor(now, period), True)      # started mid-period
        self.day = band.bucket(self._floor(now, day_len), True)
        for kind in ("hourly", "daily"):
            self._migrate(kind)
        self._load_state(now)
        self._prune_all(now)

    def _migrate(self, kind):
        """Bring a CSV written by an older version up to the current columns."""
        path = self._csv(kind)
        if not os.path.exists(path):
            return
        try:
            with open(path, newline="") as f:
                reader = csv.DictReader(f)
                if reader.fieldnames == self.fields or reader.fieldnames is None:
                    return
                rows = list(reader)
            with open(path + ".tmp", "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=self.fields, extrasaction="ignore", restval="")
                w.writeheader()
                w.writerows(rows)
            os.replace(path + ".tmp", path)
            log(f"updated {os.path.basename(path)} to the current column layout")
        except OSError as e:
            log(f"could not check {path}: {e}")

    @staticmethod
    def _floor(t, length):
        return int(t // length) * length

    def _path(self, name):
        return os.path.join(self.state_dir, name)

    def _csv(self, kind):
        return self._path(f"{self.band.prefix}{kind}.csv")

    def _write_row(self, kind, bucket):
        if self.band.skip_empty and bucket.empty():
            return
        path = self._csv(kind)
        new = not os.path.exists(path)
        try:
            with open(path, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=self.fields)
                if new:
                    w.writeheader()
                w.writerow(bucket.row())
        except OSError as e:
            log(f"could not write {path}: {e}")

    def _roll(self, now):                       # caller holds the lock
        hs = self._floor(now, self.period)
        if hs != self.hour.start:
            self._close("hourly", self.hour, self.period, now)
            self.hour = self.band.bucket(hs, bool(self.out))
            # the day's totals as they stood at this boundary, for "vs yesterday"
            self.progress.setdefault(str(self.day.start), {})[str(hs)] = self.day.row()
            oldest = self._floor(now, self.day_len) - self.day_len
            self.progress = {k: v for k, v in self.progress.items() if int(k) >= oldest}
        ds = self._floor(now, self.day_len)
        if ds != self.day.start:
            self._close("daily", self.day, self.day_len, now)
            self.day = self.band.bucket(ds, bool(self.out))
            self._prune_all(now)                # once a day

    GRACE = 180                                 # seconds a closed period waits for late reports

    def _close(self, kind, bucket, length, now):  # caller holds the lock
        """A report can arrive a little after the position it carries was decoded, so a
        closed hour or day keeps taking FlightAware positions for a few minutes before
        its row is written."""
        self.closing.append({"kind": kind, "bucket": bucket, "length": length, "write_at": now + self.GRACE})

    def _flush_closing(self, now, force=False):  # caller holds the lock
        keep = []
        for c in self.closing:
            if force or now >= c["write_at"]:
                self._write_row(c["kind"], c["bucket"])
            else:
                keep.append(c)
        self.closing = keep

    def finish(self):
        with self.lock:
            self._flush_closing(time.time(), force=True)

    def _covering(self, t):                     # caller holds the lock
        spans = [(self.hour, self.period), (self.day, self.day_len)] + \
                [(c["bucket"], c["length"]) for c in self.closing]
        return [b for b, length in spans if b.start <= t < b.start + length]

    def _prune_all(self, now):
        for kind, days in self.keep.items():
            if days > 0:
                self._prune(kind, now - days * 86400)

    def _prune(self, kind, cutoff):
        """Rewrite <kind>.csv without rows that started before cutoff."""
        path = self._csv(kind)
        try:
            with open(path, newline="") as f:
                rows = list(csv.DictReader(f))
        except OSError:
            return

        def keep(r):
            try:
                return int(r["start_epoch"]) >= cutoff
            except (KeyError, ValueError, TypeError):
                return True                     # never drop a row we cannot date

        kept = [r for r in rows if keep(r)]
        if len(kept) == len(rows):
            return
        try:
            with open(path + ".tmp", "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=self.fields, extrasaction="ignore")
                w.writeheader()
                w.writerows(kept)
            os.replace(path + ".tmp", path)
            log(f"removed {len(rows) - len(kept)} rows older than "
                f"{self.keep[kind]} days from {os.path.basename(path)}")
        except OSError as e:
            log(f"could not prune {path}: {e}")

    def event(self, text, quiet_for=600, when=None, kind="event", key=None):
        """Record an automatic event, at most once per quiet_for seconds for the same key."""
        now = time.time()
        key = key or text
        if now - self.last_event.get(key, 0) < quiet_for:
            return
        self.last_event[key] = now
        try:
            append_note(self.state_dir, "events.csv", text, kind, now if when is None else when)
        except OSError as e:
            log(f"could not record event: {e}")

    BLIP = 60                                   # an input back within this many seconds is a blip

    def note_decoder(self, name):
        """Record a decoder seen feeding readsb in the current hour and day."""
        with self.lock:
            self._roll(time.time())
            for bk in (self.hour, self.day):
                if hasattr(bk, "decoders"):
                    bk.decoders.add(name)

    def _spans(self, a, b):                     # caller holds the lock
        spans = [(self.hour, self.period), (self.day, self.day_len)] + \
                [(c["bucket"], c["length"]) for c in self.closing]
        return [(bk, length) for bk, length in spans if bk.start < b and a < bk.start + length]

    def _spanning(self, a, b):                  # caller holds the lock
        return [bk for bk, _ in self._spans(a, b)]

    def _short_gap(self, a, b):                 # caller holds the lock
        """An input that dropped from a to b and came back within BLIP seconds. Short drops
        add up within each hour: over BLIP seconds in an hour makes that hour partial, and
        so the day that holds it. A day is not held to BLIP seconds in all, or PiAware's
        routine dump978-fa restarts (about one an hour) would make every 978 day partial."""
        spans = self._spans(a, b)
        for bk, length in spans:
            bk.down_secs = getattr(bk, "down_secs", 0.0) + (b - a)
        for bk, length in spans:
            if length <= self.period and bk.down_secs > self.BLIP:
                bk.partial = True
                for day, dl in self._spans(bk.start, bk.start + length):
                    if dl > self.period:
                        day.partial = True

    def set_up(self, source, state):
        """An input connected or dropped. A drop only makes periods partial once it has
        lasted BLIP seconds (see tick); PiAware restarting dump978-fa, for example, takes
        about ten seconds and loses next to nothing."""
        now = time.time()
        blip = None
        with self.lock:
            self._roll(now)
            was_up = self.up[source]
            self.up[source] = state
            if not state:
                if was_up and source not in self.down_since:
                    self.down_since[source] = now
                    self.down_name[source] = source_name()
            else:
                since = self.down_since.pop(source, None)
                if since is not None and source not in self.out:
                    blip = (since, now - since)
                    self._short_gap(since, now)     # many short drops in one hour still add up
                self.out.discard(source)
        if blip and not self.stopping:
            since, secs = blip
            dec = self.down_name.pop(source, None) or source_name()     # the one that dropped
            self.event(self.band.blip_text[source].format(s=max(1, round(secs)), dec=dec), quiet_for=300,
                       when=since, kind="routine", key="blip " + source)

    def _confirm_outages(self, now):            # caller holds the lock
        lost = []
        for source, since in self.down_since.items():
            if source not in self.out and now - since >= self.BLIP:
                self.out.add(source)
                for bk in self._spanning(since, now):
                    bk.partial = True
                lost.append((source, since))
        return lost

    def _live_add(self, now, **counts):        # caller holds the lock
        sec = int(now)
        if not self.live or self.live[-1][0] != sec:
            self.live.append([sec] + [0] * len(self.live_index))
        e = self.live[-1]
        for k, v in counts.items():
            e[self.live_index[k]] += v

    def add_rs(self, now, items, unverified=0, frames=0, dfn=None, dfu=None):
        with self.lock:
            self._roll(now)
            if dfn:
                self.hour.add_df(dfn, dfu or {})
                self.day.add_df(dfn, dfu or {})
            pos = 0
            minute = int(now // 60)
            for hexid, adsb, is_pos in items:
                self.hour.add_rs(hexid, adsb, is_pos, minute)
                self.day.add_rs(hexid, adsb, is_pos, minute)
                pos += is_pos
            self.hour.rs_unv += unverified
            self.day.rs_unv += unverified
            self._live_add(now, msgs=frames, pos=pos, unv=unverified)

    def add_uat(self, now, downs, ups):
        """978: aircraft messages and ground-station uplinks from dump978-fa."""
        with self.lock:
            self._roll(now)
            c = {"msgs": 0, "pos": 0, "up": 0, "fec": 0, "rssi": 0.0, "rssin": 0}
            minute = int(now // 60)
            for hexid, own, has_pos, errors, rssi in downs:
                self.hour.add_down(hexid, own, has_pos, errors, rssi, minute)
                self.day.add_down(hexid, own, has_pos, errors, rssi, minute)
                c["msgs"] += 1
                c["pos"] += has_pos
                c["fec"] += errors > 0
                if rssi is not None:
                    c["rssi"] += rssi
                    c["rssin"] += 1
            for station, lat, lon, errors, rssi in ups:
                self.hour.add_up(station, errors)
                self.day.add_up(station, errors)
                c["up"] += 1
                st = self.stations.get(station)
                if st is None:
                    st = self.stations[station] = {"lat": lat, "lon": lon, "seen": deque()}
                st["seen"].append((now, errors, rssi))
                while now - st["seen"][0][0] > 600:
                    st["seen"].popleft()
            self._live_add(now, **c)

    def stations_snapshot(self, origin):
        """978 ground stations heard in the last 10 minutes, numbered by distance (Station 1
        is the nearest). Their positions are left out and distances are rounded to the
        nearest 10 nm, so a screenshot can't place the receiver. Not shared with other sites."""
        now = time.time()
        with self.lock:
            items = [(k, v["lat"], v["lon"], list(v["seen"])) for k, v in self.stations.items()]
        out = []
        for station, lat, lon, seen in items:
            seen = [x for x in seen if now - x[0] <= 600]
            if not seen:
                continue
            rssi = [x[2] for x in seen if x[2] is not None]
            km = None if (origin is None or lat is None) else distance_km(origin, (lat, lon))
            out.append({
                "_km": km,
                "nm": None if km is None else int(round(km / 18.52)) * 10,
                "per_min": sum(1 for x in seen if now - x[0] <= 60),
                "per_min_10": round(len(seen) / max(1.0, min(600.0, now - self.started) / 60), 1),
                "rssi": round(sum(rssi) / len(rssi), 1) if rssi else None,
                "fec_pct": round(100 * sum(1 for x in seen if x[1] > 0) / len(seen), 1),
                "last": round(now - seen[-1][0], 1),
                "_key": station,
            })
        out.sort(key=lambda x: (x["_km"] is None, x["_km"] or 0, x["_key"]))
        for i, x in enumerate(out, 1):
            x["name"] = f"Station {i}" if x["_km"] is not None else f"Station {i} (position not sent)"
            del x["_km"], x["_key"]
        return {"generated": int(now), "stations": out}

    def add_fa(self, now, hexid, adsb, has_pos, info=None, pos_t=None, data_t=None, pos_v=None):
        with self.lock:
            self._roll(now)
            has_data = bool(info) and any(info.values())
            repeat = False
            if has_pos and pos_t is not None:
                repeat = self._repeat(hexid, pos_t, pos_v)
                if len(self.last_pos_t) > 20000:
                    self.last_pos_t = {h: v for h, v in self.last_pos_t.items() if v[0] > now - 3600}

            def where(t):
                """The hour and day buckets covering t, or the current ones if t is unknown,
                implausible, or older than the grace period."""
                if t is None or not now - 600 < t <= now + 5:
                    return [self.hour, self.day], now
                targets = self._covering(t)
                return (targets, t) if len(targets) == 2 else ([self.hour, self.day], now)

            # The report and its aircraft count where its newest data came from: one sent at
            # 00:00:02 carrying only data from 23:59:58 belongs to the day that just ended,
            # just as readsb heard that aircraft then.
            for b in where(data_t if data_t is not None else pos_t if has_pos else None)[0]:
                b.add_fa(hexid, adsb, has_pos, has_data, repeat)
            if has_pos:                         # track minutes: the minute the position was decoded
                targets, t = where(pos_t)
                for b in targets:
                    b.add_fa_minute(hexid, int(t // 60))
            self._live_add(now, reports=1)
            e = self.feed.pop(hexid, None) or {"hex": hexid, "ident": None, "alt": None,
                                                "gs": None, "squawk": None, "adsb": False}
            e["t"] = round(now, 1)
            e["adsb"] = e["adsb"] or adsb
            for k, v in (info or {}).items():
                if v:
                    e[k] = v
            self.feed[hexid] = e
            while len(self.feed) > 300:
                self.feed.popitem(last=False)

    def _repeat(self, hexid, pos_t, pos_v):
        """True if this position repeats the aircraft's previous one: the same position text,
        decoded no more than a second after it (faup's clock and ages are whole seconds)."""
        prev = self.last_pos_t.get(hexid)
        rep = prev is not None and pos_v is not None and pos_v == prev[1] and pos_t <= prev[0] + 1
        self.last_pos_t[hexid] = (max(prev[0], pos_t), prev[1]) if rep else (pos_t, pos_v)
        return rep

    def live_snapshot(self):
        now = time.time()
        with self.lock:
            up = dict(self.up)
            rows = list(self.live)
            feed = list(self.feed.values())[-12:]
        cur = int(now)
        per_sec = {r[0]: r for r in rows}

        keys = self.band.live_keys
        scale = {k: 60 if k in self.band.per_minute else 1 for k in keys}

        def window(lo, hi):                     # totals over whole seconds lo..hi-1
            t = [0] * len(keys)
            for s in range(lo, hi):
                r = per_sec.get(s)
                if r:
                    for i in range(len(keys)):
                        t[i] += r[i + 1]
            return t

        first = int(self.started) + 1            # first whole second with data
        # the cards show the latest complete 10 seconds, the same span as the trendline's last
        # point (the last 60 seconds before 1.0.21); less just after a start
        span = max(1, min(10, cur - first))
        last = window(cur - span, cur)
        history = []
        for k in range(60, 0, -1):              # 10-second bins over the last 10 minutes
            lo = cur - 10 * k
            if lo < first:
                history.append(dict({"t": lo}, **{key: None for key in keys}))
                continue
            t = window(lo, lo + 10)
            history.append(dict({"t": lo}, **{key: t[i] / 10 * scale[key] for i, key in enumerate(keys)}))
        return {
            "generated": int(now),
            "status": up,
            "rates": {key: last[i] / span * scale[key] for i, key in enumerate(keys)},
            "history": history,
            "feed": list(reversed(feed)),
        }

    def tick(self):
        with self.lock:
            now = time.time()
            self._roll(now)
            lost = self._confirm_outages(now)
            self._flush_closing(now)
        for source, since in lost:
            if not self.stopping:
                self.event(self.band.lost_text[source].format(dec=self.down_name.get(source) or source_name()), when=since)
        self._feed_rf()

    def _feed_rf(self):
        """Add each new airspy_stats interval's RF levels (custom firmware's meter) to the hour
        and the day, weighted by the slices measured. airspy_stats rewrites its file every
        interval, so the file's own time tells a new interval from one already counted. With
        more than one Airspy, the first with a reading counts. While --rf-reference measure
        runs, with a terminator in place of the antenna, intervals are skipped; the receiver
        reference in effect, if it holds at the current settings, goes in with each interval."""
        health = getattr(self, "health", None)
        hl = health.read() if health else None
        if not hl or hl.get("time") is None or hl["time"] == getattr(self, "rf_seen", None):
            return
        self.rf_seen = hl["time"]
        rr = getattr(self, "rf_ref", None)
        if rr and rr.measuring():
            return
        for dev in hl["devices"]:
            rf = (dev.get("interval") or {}).get("rf") if dev.get("online") else None
            try:
                if rf and rf.get("slices") and rf.get("median_dbfs") is not None:
                    vals = (int(rf["slices"]), float(rf["median_dbfs"]), float(rf["floor_dbfs"]),
                            float(rf["top_dbfs"]), float(rf["dc_codes"]))
                    st = rr.status(hl, getattr(getattr(self, "decoder_watch", None), "found", None)) if rr else None
                    ref = float(st["dbfs"]) if st and st.get("valid") else None
                    with self.lock:
                        self._roll(time.time())
                        self.hour.add_rf(*vals, ref=ref)
                        self.day.add_rf(*vals, ref=ref)
                    return
            except (TypeError, ValueError, KeyError):
                continue

    def save_state(self):
        with self.lock:
            state = {"hour": self.hour.to_json(), "day": self.day.to_json(),
                     "hour_down_secs": round(getattr(self.hour, "down_secs", 0.0), 1),
                     "day_down_secs": round(getattr(self.day, "down_secs", 0.0), 1),
                     "progress": {k: dict(v) for k, v in self.progress.items()},
                     "saved": round(time.time(), 1)}
        path = self._path(f"{self.band.prefix}state.json")
        try:
            with open(path + ".tmp", "w") as f:
                json.dump(state, f)
            os.replace(path + ".tmp", path)
        except OSError as e:
            log(f"could not save state: {e}")

    def _load_state(self, now):
        """Resume the hour and day a restart interrupted. Counting stopped when the state
        was last saved (at a clean stop, or up to a minute before a crash), so that is the
        gap. Like an input blip, a gap of up to BLIP seconds in all leaves the hour and
        day complete; a longer one makes them partial."""
        path = self._path(f"{self.band.prefix}state.json")
        try:
            with open(path) as f:
                state = json.load(f)
            saved = float(state.get("saved") or os.stat(path).st_mtime)   # older versions: the file's time
        except (OSError, ValueError, TypeError):
            return
        gap = max(0.0, now - saved)
        hour_marked = None                          # start of a resumed hour this gap made partial
        prog = state.get("progress")
        if isinstance(prog, dict):
            oldest = self._floor(now, self.day_len) - self.day_len
            self.progress = {k: v for k, v in prog.items()
                             if isinstance(v, dict) and k.isdigit() and int(k) >= oldest}
        for attr, length, kind in (("hour", self.period, "hourly"), ("day", self.day_len, "daily")):
            cur = getattr(self, attr)               # created for this period, as started mid-period
            if gap <= self.BLIP and saved < cur.start + length:
                cur.partial = False                 # it began during a short gap, so missed at most the gap
                cur.down_secs = max(0.0, now - max(cur.start, saved))
            b = self.band.bucket.from_json(state.get(attr) or {})
            if b is None:
                continue
            was_partial = bool(b.partial)
            try:
                b.down_secs = float(state.get(attr + "_down_secs") or 0) + max(0.0, min(now, b.start + length) - saved)
            except (TypeError, ValueError):
                b.down_secs = self.BLIP + 1
            if attr == "hour" and b.down_secs > self.BLIP:
                b.partial = True                    # over a minute lost in this hour, counting earlier drops
                hour_marked = b.start
            elif attr == "day" and (gap > self.BLIP or (hour_marked is not None and b.start <= hour_marked < b.start + length)):
                b.partial = True                    # a long gap, or one of its hours is now partial
            if b.start == self._floor(now, length):
                setattr(self, attr, b)
                log(f"resumed this {attr} from saved state after a {gap:.0f} s gap"
                    + ("" if not b.partial else "; already partial" if was_partial else "; marked partial"))
            elif b.start < self._floor(now, length):
                self._write_row(kind, b)

    def _read_rows(self, kind, limit):
        def num(v):
            return None if v == "" else int(v) if v.lstrip("-").isdigit() else float(v)

        rows = deque(maxlen=limit)
        try:
            with open(self._csv(kind), newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        rows.append({k: (r[k] if k in TEXT_FIELDS else num(r[k])) for k in self.fields})
                    except (KeyError, ValueError, TypeError):
                        continue
        except OSError:
            pass
        rows = list(rows)
        for r in rows:
            r["partial"] = bool(r["partial"])
        return rows

    def _peers_fields(self):
        if self.band.key != "1090":
            return {"peer": None, "peers": [], "peers_file": None}
        peers = self.peers.list()
        return {"peer": peers[0]["url"] if peers else None, "peers": peers,
                "peers_file": self.peers.path}      # for the page's hint on where to add sites

    def snapshot(self, with_notes=True):
        with self.lock:
            self._roll(time.time())
            hour = self.hour.row()
            day = self.day.row()
            up = dict(self.up)
            found = bool(self.faup_cmd)
            day_partial = bool(self.day.partial)
            has_data = not self.day.empty()
            h0, d0 = self.hour.start, self.day.start
            today_at = self.progress.get(str(d0), {}).get(str(h0))
            yday_at = self.progress.get(str(d0 - self.day_len), {}).get(str(h0 - self.day_len))
        for r in (hour, day):
            r["partial"] = True
        compare = None
        if today_at and yday_at and h0 != d0:
            compare = {"at": h0, "today": today_at, "yesterday": yday_at}
        hourly = self._read_rows("hourly", 24 * 32)
        snap = {
            "band": self.band.key,
            "site": self.site,
            "generated": int(time.time()),
            "version": VERSION,
            "period": self.period,
            "day_len": self.day_len,
            # comparison sites for the page's menu; "peer" is the default, as before 1.0.37
            **self._peers_fields(),
            "status": dict(up, faup_found=found),
            # 978 only shows on the page once there is a receiver or some history
            "active": self.band.key == "1090" or any(up.values()) or has_data or bool(hourly),
            "current_hour": hour,
            "today": day,
            "today_partial": day_partial,           # today's totals miss part of the day
            "today_df_partial": bool(getattr(self.day, "df_partial", False)),
            "decoder": getattr(getattr(self, "decoder_watch", None), "seen", None),
            # the program whose Beast output is read (readsb, dump1090-fa), for the page's labels
            "source_name": source_name() if self.band.key == "1090" else None,
            "decoder_settings": getattr(getattr(self, "decoder_watch", None), "settings", None),
            "vs_yesterday": compare,
            "hourly": hourly,
            "daily": self._read_rows("daily", 120),
        }
        if with_notes:
            snap["notes"] = condense_events(read_notes(self.state_dir, time.time() - 32 * 86400))
        return snap


# ---------------------------------------------------------------- MLAT sync (PiAware's log)

MLAT_FIELDS = ["time_epoch", "time_utc", "peers", "status", "positions_per_min",
               "modes_used", "modes_total", "adsb_used", "adsb_total"]
MLAT_SYNC = re.compile(r"Server status:\s+(?:synchronized with (\d+) nearby receivers?|(.+?))\s*$")
MLAT_RESULTS = re.compile(r"Results:\s+([\d.]+) positions/minute")
MLAT_AIRCRAFT = re.compile(r"Aircraft:\s+(\d+) of (\d+) Mode S, (\d+) of (\d+) ADS-B used")
# PiAware restarts a decoder after an hour without messages:
#   no new messages received in 3889 seconds, it might just be that there haven't been ...
#   attempting to restart dump978..
PIAWARE_QUIET = re.compile(r"no new messages received in (\d+) seconds")
PIAWARE_RESTART = re.compile(r"attempting to restart (dump978|dump1090|readsb)")


class MlatLog:
    """PiAware's mlat-client statistics, as logged every 15 minutes, kept in mlat.csv.

    "Server status: synchronized with N nearby receivers" starts a sample; the
    "Results" and "Aircraft" lines that follow within a few seconds are added to it.
    """
    def __init__(self, state_dir, keep_days=0):
        self.lock = threading.Lock()
        self.path = os.path.join(state_dir, "mlat.csv")
        self.keep_days = keep_days
        self.state_dir = state_dir
        self.pending = None
        self.error = None
        self.reading = False
        self.last_time = 0
        self.quiet = None                       # (time, seconds) from PiAware's latest "no new messages"
        self.restarts = {"978": [], "1090": []}
        for n in read_notes(state_dir, 0):
            if n["text"].startswith("PiAware restarted") and n["band"] in self.restarts:
                self.restarts[n["band"]].append(n["t"])
        for r in self._rows():
            self.last_time = max(self.last_time, r["time_epoch"])
        self._prune()

    def _rows(self):
        out = []
        try:
            with open(self.path, newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        row = {"time_epoch": int(r["time_epoch"]), "status": r.get("status") or ""}
                        for k in ("peers", "positions_per_min", "modes_used", "modes_total", "adsb_used", "adsb_total"):
                            v = r.get(k) or ""
                            row[k] = None if v == "" else float(v) if "." in v else int(v)
                        out.append(row)
                    except (KeyError, ValueError, TypeError):
                        continue
        except OSError:
            pass
        return out

    def _prune(self):
        if self.keep_days <= 0:
            return
        cutoff = time.time() - self.keep_days * 86400
        rows = self._rows()
        kept = [r for r in rows if r["time_epoch"] >= cutoff]
        if len(kept) == len(rows):
            return
        try:
            with open(self.path + ".tmp", "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=MLAT_FIELDS, extrasaction="ignore")
                w.writeheader()
                for r in kept:
                    w.writerow(dict(r, time_utc=datetime.datetime.fromtimestamp(
                        r["time_epoch"], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
            os.replace(self.path + ".tmp", self.path)
        except OSError as e:
            log(f"could not prune mlat.csv: {e}")

    def _write(self, sample):
        new = not os.path.exists(self.path)
        try:
            with open(self.path, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=MLAT_FIELDS)
                if new:
                    w.writeheader()
                w.writerow(dict(sample, time_utc=datetime.datetime.fromtimestamp(
                    sample["time_epoch"], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
            self.last_time = max(self.last_time, sample["time_epoch"])
        except OSError as e:
            log(f"could not write mlat.csv: {e}")

    def flush(self, now=None):
        """Write the pending sample once its follow-up lines have had time to arrive."""
        with self.lock:
            p = self.pending
            if p and (now is None or now - p["time_epoch"] > 15):
                self.pending = None
                if p["time_epoch"] > self.last_time:
                    self._write(p)

    def line(self, t, msg):
        with self.lock:
            p = self.pending
            if p and t - p["time_epoch"] > 15:
                self.pending = None
                if p["time_epoch"] > self.last_time:
                    self._write(p)
        m = MLAT_SYNC.search(msg)
        if m:
            self.flush()
            peers = int(m.group(1)) if m.group(1) else (0 if "not synchronized" in (m.group(2) or "") else None)
            status = "synchronized" if m.group(1) else (m.group(2) or "").strip()[:60]
            with self.lock:
                self.pending = {k: None for k in MLAT_FIELDS}
                self.pending.update(time_epoch=int(t), peers=peers, status=status)
            return
        with self.lock:
            p = self.pending
            if not p or t - p["time_epoch"] > 15:
                return
            m = MLAT_RESULTS.search(msg)
            if m:
                p["positions_per_min"] = float(m.group(1))
                return
            m = MLAT_AIRCRAFT.search(msg)
            if m:
                p["modes_used"], p["modes_total"], p["adsb_used"], p["adsb_total"] = (int(x) for x in m.groups())

    def restart_line(self, t, msg):
        """Record PiAware restarting a decoder as a routine event (once, however often the
        log is read)."""
        m = PIAWARE_QUIET.search(msg)
        if m:
            self.quiet = (t, int(m.group(1)))
            return
        m = PIAWARE_RESTART.search(msg)
        if not m:
            return
        band = "978" if m.group(1) == "dump978" else "1090"
        if any(abs(t - x) < 120 for x in self.restarts[band]):
            return
        self.restarts[band].append(t)
        secs = self.quiet[1] if self.quiet and 0 <= t - self.quiet[0] < 30 else None
        if band == "978":
            text = "PiAware restarted dump978-fa" + (f" after {_span_text(secs)} without UAT aircraft" if secs else "")
        else:
            text = "PiAware restarted the 1090 MHz decoder" + (f" after {_span_text(secs)} without messages" if secs else "")
        try:
            append_note(self.state_dir, "events.csv", text, "routine", t)
        except OSError as e:
            log(f"could not record event: {e}")

    def snapshot(self, period):
        rows = self._rows()
        cutoff = time.time() - 32 * 86400
        rows = [r for r in rows if r["time_epoch"] >= cutoff]
        hours = {}
        for r in rows:
            if r["peers"] is None:
                continue
            hours.setdefault(int(r["time_epoch"] // period) * period, []).append(r)
        hourly = []
        for start in sorted(hours):
            rs = hours[start]
            peers = [r["peers"] for r in rs]
            pos = [r["positions_per_min"] for r in rs if r["positions_per_min"] is not None]
            modes = [r["modes_used"] for r in rs if r.get("modes_used") is not None]
            hourly.append({"start_epoch": start, "avg": round(sum(peers) / len(peers), 1),
                           "min": min(peers), "max": max(peers), "n": len(peers),
                           "positions_per_min": round(sum(pos) / len(pos), 1) if pos else None,
                           "modes_used": round(sum(modes) / len(modes), 1) if modes else None})
        latest = None
        if rows:
            r = rows[-1]
            latest = {"t": r["time_epoch"], "peers": r["peers"], "status": r["status"],
                      "positions_per_min": r["positions_per_min"]}
        return {"reading": self.reading, "error": self.error, "latest": latest, "hourly": hourly}


def journal_lines(cmd, stop, timeout=120):
    """(time, message) pairs from a finished journalctl -o json command."""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, text=True)
    except OSError:
        return
    end = time.time() + timeout
    try:
        for line in proc.stdout:
            if stop.is_set() or time.time() > end:
                break
            try:
                e = json.loads(line)
                msg = e.get("MESSAGE")
                if isinstance(msg, list):
                    msg = bytes(msg).decode("utf-8", "replace")
                yield int(e.get("__REALTIME_TIMESTAMP", 0)) / 1e6, msg or ""
            except (ValueError, TypeError):
                continue
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def scan_piaware_restarts(mlog, cmd, stop):
    """Once: find PiAware's decoder restarts in the log's last 32 days, so routine
    restarts from before this version are labelled too."""
    flag = os.path.join(mlog.state_dir, "piaware-restarts.scanned")
    if os.path.exists(flag):
        return
    lines = 0
    for t, msg in journal_lines(cmd, stop):
        lines += 1
        if "restart" in msg or "no new messages" in msg:
            mlog.restart_line(t, msg)
    if lines and not stop.is_set():
        try:
            open(flag, "w").close()
        except OSError:
            pass


def mlat_worker(mlog, override, stop):
    """Follow PiAware's log with journalctl, starting where mlat.csv left off."""
    warned = [False]
    if not override:
        now = int(time.time())
        scan_piaware_restarts(mlog, ["journalctl", "-u", "piaware", "-o", "json", "--output-fields=MESSAGE",
                                     "--no-pager", "--since", f"@{now - 32 * 86400}", "--until", f"@{now}"], stop)
    while not stop.is_set():
        since = mlog.last_time + 1 if mlog.last_time else int(time.time() - 32 * 86400)
        if override:
            cmd = shlex.split(override)
        else:
            cmd = ["journalctl", "-u", "piaware", "-o", "json", "--output-fields=MESSAGE",
                   "--no-pager", "-f", "--since", f"@{since}"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    stdin=subprocess.DEVNULL, text=True)
        except OSError as e:
            mlog.error = f"cannot run journalctl ({e})"
            if not warned[0]:
                log(f"MLAT sync: {mlog.error}")
                warned[0] = True
            stop.wait(300)
            continue
        mlog.reading = True
        last_line = [time.time()]

        def watch_stderr():
            for err in proc.stderr:
                if "insufficient permissions" in err or "not seeing messages" in err:
                    mlog.error = ("fa-funnel cannot read PiAware's log; the service needs "
                                  "SupplementaryGroups=systemd-journal")
                    if not warned[0]:
                        log("MLAT sync: " + mlog.error)
                        warned[0] = True

        def flush_when_idle():                  # the last sample has no next line to push it out
            while proc.poll() is None and not stop.is_set():
                stop.wait(5)
                if time.time() - last_line[0] > 20:
                    mlog.flush(time.time())

        threading.Thread(target=watch_stderr, daemon=True).start()
        threading.Thread(target=flush_when_idle, daemon=True).start()
        try:
            for line in proc.stdout:
                last_line[0] = time.time()
                if stop.is_set():
                    break
                try:
                    e = json.loads(line)
                    msg = e.get("MESSAGE")
                    if isinstance(msg, list):
                        msg = bytes(msg).decode("utf-8", "replace")
                    t = int(e.get("__REALTIME_TIMESTAMP", 0)) / 1e6
                except (ValueError, TypeError):
                    continue
                if msg and "mlat" in msg:
                    mlog.line(t, msg)
                    if "Server status" in msg and mlog.error and "cannot read" in mlog.error:
                        mlog.error = None
                elif msg and ("restart" in msg or "no new messages" in msg):
                    mlog.restart_line(t, msg)
        finally:
            mlog.reading = False
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        mlog.flush()
        if not stop.is_set():
            stop.wait(30)


# ---------------------------------------------------------------- workers

def readsb_worker(col, host, port, stop):
    while not stop.is_set():
        try:
            sock = socket.create_connection((host, port), timeout=5)
        except OSError as e:
            log(f"cannot connect to {source_name()} at {host}:{port} ({e}); retrying in 10 s")
            stop.wait(10)
            continue
        log(f"connected to {source_name()} Beast output at {host}:{port}")
        sock.settimeout(2.0)
        col.set_up("readsb", True)
        reader = BeastReader()
        decoder = RsDecoder()
        try:
            while not stop.is_set():
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    log(f"{source_name()} closed the connection")
                    break
                now = time.time()
                items, unverified, frames, dfn, dfu = [], 0, 0, {}, {}
                for t, fr in reader.feed(data):
                    df = None
                    if t != 0x31:
                        frames += 1
                        if fr[:6] != MLAT_BYTES:
                            df = fr[7] >> 3
                            dfn[df] = dfn.get(df, 0) + 1
                    x = decoder.decode(t, fr, now)
                    if x is UNVERIFIED:
                        unverified += 1
                        if df is not None:
                            dfu[df] = dfu.get(df, 0) + 1
                    elif x:
                        items.append(x)
                if items or unverified or frames:
                    col.add_rs(now, items, unverified, frames, dfn, dfu)
                decoder.expire(now)
        except OSError as e:
            log(f"{source_name()} connection error: {e}")
        finally:
            sock.close()
            col.set_up("readsb", False)
        stop.wait(5)


def faup_worker(col, override, stop, name="faup1090", finder=find_faup_cmd, parser=parse_faup):
    warned = False
    while not stop.is_set():
        cmd = shlex.split(override) if override else finder()
        if not cmd:
            if not warned:
                log(f"PiAware's {name} is not running; checking again every minute")
                warned = True
            stop.wait(60)
            continue
        warned = False
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL, text=True, bufsize=1)
        except OSError as e:
            log(f"cannot start {name} copy ({e}); retrying in 60 s")
            stop.wait(60)
            continue
        log(f"started {name} copy: " + shown_cmd(cmd))
        col.faup_cmd = cmd
        col.faup_proc = proc
        col.set_up("faup", True)
        try:
            bad = 0
            for line in proc.stdout:
                try:
                    parsed = parser(line)
                    if parsed:
                        col.add_fa(time.time(), *parsed)
                except Exception as e:            # skip the report, keep reading
                    bad += 1
                    if bad <= 3:
                        log(f"skipped a {name} report that could not be counted: {type(e).__name__}: {e}")
                if stop.is_set():
                    break
        finally:
            col.set_up("faup", False)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if not stop.is_set():
            log(f"{name} copy exited; restarting in 10 s")
            stop.wait(10)


def uat_worker(col, host, port, stop):
    """Read dump978-fa's raw output: aircraft messages and ground station uplinks."""
    warned = False
    last_seen = 0.0                             # when a connection last ended
    while not stop.is_set():
        try:
            sock = socket.create_connection((host, port), timeout=5)
        except OSError as e:
            if time.time() - last_seen < 120:   # just restarted (PiAware does this hourly when quiet)
                stop.wait(3)
                continue
            if not warned:
                log(f"no dump978-fa raw output at {host}:{port} ({e}); 978 MHz stays off until it appears")
                warned = True
            stop.wait(30)
            continue
        warned = False
        log(f"connected to dump978-fa raw output at {host}:{port}")
        sock.settimeout(2.0)
        col.set_up("dump978", True)
        buf = b""
        try:
            while not stop.is_set():
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    log("dump978-fa closed the connection")
                    break
                *lines, buf = (buf + data).split(b"\n")
                if len(buf) > 65536:
                    buf = b""
                now = time.time()
                downs, ups = [], []
                for raw in lines:
                    x = parse_uat_raw(raw.decode("ascii", "replace"))
                    if x:
                        (downs if x[0] == "down" else ups).append(x[1:])
                if downs or ups:
                    col.add_uat(now, downs, ups)
        except OSError as e:
            log(f"dump978-fa connection error: {e}")
        finally:
            sock.close()
            col.set_up("dump978", False)
            last_seen = time.time()
        stop.wait(2)


def ticker(cols, stop, watch=None):
    """Closes periods, writes rows and saves state. An error here must never stop it,
    or finished hours and days would stop being written."""
    last_save = time.time()
    while not stop.wait(1):
        if watch:
            try:
                watch.check(time.time())
            except Exception:
                log("error while checking the decoder (carrying on):\n" + traceback.format_exc())
        for col in cols:
            try:
                col.tick()
            except Exception:
                log("error while closing periods (carrying on):\n" + traceback.format_exc())
        if time.time() - last_save >= 60:
            for col in cols:
                try:
                    col.save_state()
                except Exception:
                    log("error while saving state (carrying on):\n" + traceback.format_exc())
            last_save = time.time()


def resilient(fn, name, stop):
    """Run a worker; if it fails unexpectedly, log why and start it again."""
    def run(*args):
        while not stop.is_set():
            try:
                fn(*args)
                return
            except Exception:
                log(f"{name} failed (restarting in 10 s):\n" + traceback.format_exc())
                stop.wait(10)
    return run


def shown_cmd(cmd):
    """A helper's command line for the log, with the receiver's position left out, so a log
    pasted into a forum post doesn't give away where the receiver is."""
    out, hide = [], False
    for a in cmd:
        if hide:
            out.append("…"); hide = False
        elif a in ("--lat", "--lon"):
            out.append(a); hide = True
        elif a.startswith(("--lat=", "--lon=")):
            out.append(a.split("=", 1)[0] + "=…")
        else:
            out.append(a)
    return " ".join(out)


def receiver_location(col):
    """The receiver's position from PiAware's faup1090 command line, if it has one."""
    cmd = col.faup_cmd or []
    try:
        return float(cmd[cmd.index("--lat") + 1]), float(cmd[cmd.index("--lon") + 1])
    except (ValueError, IndexError):
        return None


# ---------------------------------------------------------------- web page

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<script>try{const t=localStorage.getItem("fa-funnel-theme");if(t==="light"||t==="dark")document.documentElement.dataset.theme=t;}catch(e){}</script>
<title>fa-funnel</title>
<style>
:root{color-scheme:light;--stripe:#f3f3f3;--surface:#ffffff;--page:#f9f9f9;--ink:#191919;--ink2:#666666;--grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,.10);
--s1:#257de0;--s2:#f47230;--s3:#00b894;--site:#6a4ce2;--peer:#f2a600;--mlat:#ee7fac;--good:#0aac23;--bad:#dc3c3d;
--r1:#cce3fd;--r2:#9dc8f7;--r3:#6aabf1;--r4:#338ced;--r5:#2370cd;--r6:#1757ac;--r7:#0e3d7e}
/* dark: with the device's dark setting unless the viewer picked light, or when they picked dark */
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){color-scheme:dark;--stripe:#222222;--surface:#191919;--page:#0b0b0b;--ink:#efefef;--ink2:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,.10);
--s1:#338ced;--s2:#e76624;--s3:#00a888;--site:#9887ef;--peer:#d28e05;--mlat:#e24d8b;
--r1:#0e3d7e;--r2:#1757ac;--r3:#2370cd;--r4:#338ced;--r5:#519ced;--r6:#84b9f3;--r7:#cce3fd}}
:root[data-theme=dark]{color-scheme:dark;--stripe:#222222;--surface:#191919;--page:#0b0b0b;--ink:#efefef;--ink2:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,.10);
--s1:#338ced;--s2:#e76624;--s3:#00a888;--site:#9887ef;--peer:#d28e05;--mlat:#e24d8b;
--r1:#0e3d7e;--r2:#1757ac;--r3:#2370cd;--r4:#338ced;--r5:#519ced;--r6:#84b9f3;--r7:#cce3fd}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--page);color:var(--ink);font:14px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1200px;margin:0 auto;padding:24px}
code{font:12.5px ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--grid);padding:1px 5px;border-radius:4px}
a{color:inherit}
.head{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap;position:relative;padding-right:64px}
.theme{position:absolute;top:4px;right:0;width:52px;height:28px;padding:0;border:1px solid var(--border);border-radius:14px;background:var(--stripe);cursor:pointer}
.theme:focus-visible{outline:2px solid var(--s1);outline-offset:2px}
.theme .knob{position:absolute;top:3px;left:3px;width:20px;height:20px;border-radius:50%;background:var(--ink);color:var(--surface);display:flex;align-items:center;justify-content:center;transition:transform .15s ease}
.theme[aria-checked=true] .knob{transform:translateX(24px)}
.theme svg{width:13px;height:13px;display:block}
@media (prefers-reduced-motion:reduce){.theme .knob{transition:none}}
.peerpick{display:inline-flex;align-items:center;gap:6px;margin-top:8px;font-size:12px;color:var(--ink2)}
.band:not([hidden])+.peerpick{margin-left:10px}
.peerhint code{font-size:11px}
.peerpick select{font:inherit;font-size:13px;color:var(--ink);background:var(--surface);border:1px solid var(--border);border-radius:6px;padding:3px 6px}
h1{font-size:22px;font-weight:600;margin:0 0 4px}
h2{font-size:17px;font-weight:600;margin:32px 0 4px}
h3{font-size:14px;font-weight:600;margin:0}
.h3gap{margin:20px 0 8px}
.sub,.note2{color:var(--ink2);margin:0 0 14px;font-size:13px}
.chips{display:flex;gap:8px;flex-wrap:wrap}
.decset{margin:10px 0 14px;font-size:13px;color:var(--ink2)}
.decset summary{cursor:pointer;padding:2px 0}
.decset summary b{color:var(--ink);font-weight:600;margin-right:8px}
.decset summary .nm{color:var(--ink)}
.decset summary .key{margin:0 5px 0 2px}
.decset .dif{color:var(--ink);font-weight:600;text-decoration:underline dotted;text-underline-offset:3px}
.dscards{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:8px;max-width:780px;align-items:start}
.dscard{background:var(--surface);border:1px solid var(--border);border-radius:8px;overflow:hidden}
.dscard .hd{display:flex;align-items:center;flex-wrap:wrap;gap:8px;padding:9px 14px;border-bottom:1px solid var(--grid)}
.dscard.own .hd{background:color-mix(in srgb,var(--site) 11%,var(--surface))}
.dscard.peer .hd{background:color-mix(in srgb,var(--peer) 14%,var(--surface))}
.dscard .hd b{color:var(--ink);font-size:14px}
.dscard .hd .key{margin:0}
.dscard .pill{font-size:12px;padding:1px 8px;border-radius:999px;border:1px solid var(--border);background:var(--surface);color:var(--ink)}
.dscard .up{margin-left:auto;font-size:12px;white-space:nowrap}
.dscard .kv{display:grid;grid-template-columns:auto 1fr;padding:0 14px 4px}
.dscard .kv div{padding:6px 0;border-top:1px solid var(--grid)}
.dscard .kv div:nth-child(1),.dscard .kv div:nth-child(2){border-top:none}
.dscard .kv .k{padding-right:18px}.dscard .kv .v{color:var(--ink);text-align:right}
.dslegend{font-size:12px;margin-top:6px}
@media (max-width:640px){.dscards{grid-template-columns:1fr}}
.chip{display:inline-flex;align-items:center;gap:6px;background:var(--surface);border:1px solid var(--border);border-radius:999px;padding:4px 12px;font-size:13px}
.chip .ic{font-weight:700}
.chip.ok .ic{color:var(--good)}
.chip.down .ic{color:var(--bad)}
.card,.tile,.tablewrap,.lcard{background:var(--surface);border:1px solid var(--border);border-radius:8px}
.card{padding:14px 16px;position:relative}
.card .desc{color:var(--ink2);font-size:12px;margin:2px 0 8px}
.card .empty{color:var(--ink2);font-size:13px;padding:40px 0;text-align:center}
.livegrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:12px}
.lcard{padding:12px 14px;border-top:3px solid var(--acc,var(--axis))}
.lcard .label,.tile .label{color:var(--ink2);font-size:13px}
.lcard .value{font-size:26px;font-weight:600;margin:2px 0 4px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:12px;margin-top:12px}
.tile{padding:12px 14px;border-top:3px solid var(--acc,var(--axis))}
.tile .value{font-size:24px;font-weight:600;margin-top:2px}
.tile .delta{font-size:12px;color:var(--ink);margin-top:2px}
.tile .delta .when{color:var(--ink2)}
.tile .note{color:var(--ink2);font-size:12px;margin-top:4px}
.spark{display:block;margin-top:6px}
.track{display:grid;grid-template-columns:90px 1fr;gap:12px;padding:10px 0;border-top:1px solid var(--grid)}
.desc+.track{border-top:none}
.tname{font-weight:600;padding-top:2px}
.stage .slabel{display:flex;justify-content:space-between;gap:12px;font-size:13px;margin-bottom:4px}
.stage .sval{font-weight:600;font-variant-numeric:tabular-nums}
.bar{height:18px;background:var(--grid);border-radius:4px;overflow:hidden}
.fill{height:100%;border-radius:0 4px 4px 0;min-width:3px}
.tlink{color:var(--ink2);font-size:12px;margin:6px 0}
.funnote{color:var(--ink2);font-size:12px;padding-top:8px;border-top:1px solid var(--grid)}
.filters,.seg{display:flex;gap:6px;margin:4px 0 12px;flex-wrap:wrap}
.filters button,.seg button{font:inherit;font-size:13px;padding:4px 12px;border-radius:6px;border:1px solid var(--border);background:var(--surface);color:var(--ink);cursor:pointer}
.filters button[aria-pressed=true],.seg button[aria-pressed=true]{font-weight:600;border-color:var(--ink2)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(440px,100%),1fr));gap:12px}
.grid .wide{grid-column:1/-1}
.seg.dfseg{display:flex;flex-wrap:wrap;gap:4px;margin:2px 0 8px}
.seg.dfseg button{padding:3px 9px;font-size:12px}
.legend{display:flex;gap:16px;color:var(--ink2);font-size:12px;margin-bottom:4px;flex-wrap:wrap}
.key{display:inline-block;width:14px;height:2px;border-radius:1px;vertical-align:middle;margin-right:6px}
svg{display:block;overflow:visible}
svg:focus{outline:2px solid var(--ink2);outline-offset:2px;border-radius:4px}
.tip{position:absolute;pointer-events:none;background:var(--surface);border:1px solid var(--border);border-radius:6px;padding:6px 8px;font-size:12px;box-shadow:0 2px 8px rgba(0,0,0,.12);display:none;white-space:nowrap;z-index:3}
.tip .t{color:var(--ink2);margin-bottom:2px}
.tip .r{display:flex;align-items:center;gap:6px}
.tip .r .key{margin-right:0}
.tip .v{font-weight:600}
.tip .n{color:var(--ink2)}
.tip .nt{color:var(--ink);margin-top:4px;max-width:320px;white-space:normal}
.hlegend{display:flex;align-items:center;gap:6px;color:var(--ink2);font-size:12px;margin-top:8px}
.hlegend .sw{width:22px;height:10px;border-radius:2px}
.tablewrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:13px;font-variant-numeric:tabular-nums}
th,td{padding:6px 7px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--grid)}
th:first-child,td:first-child,th.left,td.left{text-align:left}
th{color:var(--ink2);font-weight:600;white-space:normal;vertical-align:bottom;line-height:1.25}
th.t-rs{background:color-mix(in srgb,var(--s1) 11%,transparent)}
th.t-fa{background:color-mix(in srgb,var(--s2) 11%,transparent)}
th.t-ratio{background:color-mix(in srgb,var(--s3) 11%,transparent)}
th.t-site{background:color-mix(in srgb,var(--site) 11%,transparent)}
th.t-peer{background:color-mix(in srgb,var(--peer) 14%,transparent)}
tr.partial td,tr.muted td{color:var(--ink2)}
tr.total td{font-weight:600}
tr.alt td{background:var(--stripe)}
.cmpbar{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 10px}
.daychips{display:flex;gap:6px;flex-wrap:wrap}
#compare-pick{margin:8px 0 10px}
.daychip{font:inherit;font-size:13px;line-height:1.25;padding:5px 10px;border-radius:8px;border:1px solid var(--border);background:var(--surface);color:var(--ink);cursor:pointer;text-align:left}
.daychip small{display:block;font-size:11px;color:var(--ink2)}
.daychip .tag{font-size:11px;font-weight:600;margin-left:6px}
.daychip.base{border-color:var(--ink2);background:var(--stripe)}
.daychip.test{border-color:var(--site);background:color-mix(in srgb,var(--site) 14%,var(--surface))}
.daychip:hover{border-color:var(--ink2)}
#compare tr.grp td{font-weight:600;background:transparent;padding-top:10px}
#compare td.effect{font-weight:600}
.mdbar{display:flex;justify-content:flex-end;gap:8px;margin:6px 0 0}
.mdbar .btn{font-size:12px;padding:3px 10px}
.mdbar textarea{width:100%;min-height:160px;font:12px ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink);background:var(--surface);border:1px solid var(--border);border-radius:6px;padding:8px}
.mdbar.open{flex-direction:column;align-items:stretch}
td.left.nowrap{white-space:nowrap}
#notes-more button,.more button{margin-top:8px}
.tablewrap.scroll{max-height:70vh;overflow:auto}
.tablewrap.scroll thead th{position:sticky;top:0;background:var(--surface);z-index:1}
.btn,#notes-more button,.more button{font:inherit;font-size:13px;padding:5px 12px;border-radius:6px;border:1px solid var(--border);background:var(--surface);color:var(--ink);cursor:pointer;text-decoration:none;display:inline-block}
.btn:hover,#notes-more button:hover,.more button:hover{border-color:var(--ink2)}
.btn.primary{font-weight:600;border-color:var(--ink2)}
.card .enlarge{position:absolute;top:10px;right:10px;width:28px;height:28px;padding:0;border-radius:6px;border:1px solid transparent;background:none;color:var(--ink2);font-size:16px;line-height:26px;cursor:pointer}
.card .enlarge:hover,.card .enlarge:focus-visible{border-color:var(--border);color:var(--ink)}
.card:has(.enlarge) > h3{padding-right:34px}
@media (pointer:fine){.card svg.sharable{cursor:zoom-in}}
.share{position:fixed;inset:0;z-index:50;background:rgba(0,0,0,.62);display:flex;align-items:center;justify-content:center;padding:16px}
.share-box{background:var(--surface);border-radius:12px;padding:12px;max-width:min(1100px,100%);max-height:100%;display:flex;flex-direction:column;gap:10px;box-shadow:0 8px 30px rgba(0,0,0,.3)}
.share-box img{display:block;max-width:100%;max-height:calc(100vh - 130px);object-fit:contain;margin:0 auto;border:1px solid var(--border);border-radius:6px}
.share-box .wait{padding:60px 80px;color:var(--ink2)}
.share-bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.share-bar .hint{color:var(--ink2);font-size:12px;flex:1 1 220px}
th.grp{text-align:left;color:var(--ink);border-left:1px solid var(--grid)}
th .sorter{font:inherit;color:inherit;background:none;border:0;padding:0;margin:0;cursor:pointer;text-align:inherit;line-height:inherit}
th .sorter:hover .lbl{text-decoration:underline;text-underline-offset:2px}
th .sorter:focus-visible{outline:2px solid var(--ink2);outline-offset:2px;border-radius:3px}
th .sorter .arr{font-size:9px}
th[aria-sort=ascending],th[aria-sort=descending]{color:var(--ink)}
td.gstart,#peer-daily th.t-site{border-left:1px solid var(--grid)}
td.left{text-align:left;white-space:normal}
td.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
#feed td:nth-child(2),#feed th:nth-child(2),#feed td:nth-child(3),#feed th:nth-child(3){text-align:left}
tr.fresh td{animation:fresh 3s ease-out}
@keyframes fresh{from{background:color-mix(in srgb,var(--s2) 22%,transparent)}to{background:transparent}}
@media (prefers-reduced-motion:reduce){tr.fresh td{animation:none}}
.feedwrap{margin-top:0}
#health-wrap{margin-bottom:24px}
.feedhead{padding:10px 12px 4px}
.status{color:var(--ink2);font-size:12px;margin-top:24px}
.sub .ver{white-space:nowrap}
.seg.band{margin:10px 0 0}
</style>
</head>
<body>
<main>
<header class="head">
<div><h1 id="title">fa-funnel</h1><p class="sub" id="sub">Loading…</p>
<div class="seg band" id="band" role="group" aria-label="Frequency band" hidden><button type="button" data-b="1090">1090 MHz</button><button type="button" data-b="978">978 MHz UAT</button></div>
<span class="peerpick" id="peerpick" hidden><label id="peerpick-label">Compare with <select id="peer-select"></select></label><span class="peerhint" id="peer-hint"></span></span></div>
<div class="chips" id="chips" aria-live="polite"></div>
<button type="button" class="theme" id="theme" role="switch" aria-checked="false" aria-label="Dark mode"><span class="knob"><svg class="sun" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="3.2" fill="currentColor"/><g stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M8 1v1.8M8 13.2V15M1 8h1.8M13.2 8H15M3.05 3.05l1.27 1.27M11.68 11.68l1.27 1.27M3.05 12.95l1.27-1.27M11.68 4.32l1.27-1.27"/></g></svg><svg class="moon" viewBox="0 0 16 16" aria-hidden="true" hidden><path d="M13.6 10.4A6 6 0 0 1 5.6 2.4a6 6 0 1 0 8 8z" fill="currentColor"/></svg></span></button>
</header>
<details class="decset" id="decset" hidden><summary id="decset-sum"></summary><div class="dscards" id="decset-cards"></div><div class="dslegend" id="decset-legend" hidden><span class="dif">Underlined</span> = differs from the other site</div></details>

<h2>Right now</h2>
<p class="note2">Rates over the latest 10 seconds (numerical values); the trendlines show the last 10 minutes. Updates every 10 seconds.</p>
<div class="livegrid" id="live"></div>
<div id="health-wrap" hidden><h3 class="h3gap">Airspy health (firmware counters)</h3>
<p class="note2" id="health-note">Counted by the Airspy itself (custom Airspy R2 firmware, read by airspy_stats), in blocks of samples. Lost: never sent to the computer. Corrupted: sent after being overwritten. Late: sent while being overwritten. Hot: a sample within 3 dB of full scale (tuner overload). Clip: a sample at the ADC's limits. Stall restarts: the stream stopped and the firmware restarted it (should stay 0). Noise / busiest 1%: levels the firmware measures at the ADC: the noise level (the quietest 10% of the time, which leaves out aircraft) and the level reached in the busiest 1% of the time (aircraft). Busiest 1% above noise: the gap between the two, in dB. Noise above Airspy's own: how far the antenna side (sky, LNA, cable and any interference) lifts the noise level over the Airspy's own noise, measured once with a 50-ohm terminator in place of the antenna. Airspy's cost: the sensitivity the Airspy's own noise costs, which shrinks as that gap grows; a range, because the terminator adds room-temperature noise of its own: the low end assumes the Airspy's specified 3.5 dB noise figure, the high end counts all of the terminated noise as the Airspy's, the most it can cost. On a healthy Airspy every loss and error count stays at 0, starts and stops included; firmware before patches 0009 and 0010 also counted a few lost blocks and a clip around a decoder start or stop.</p>
<p class="note2" id="health-sites"></p>
<p class="note2" id="health-ref" hidden></p>
<div class="tablewrap"><table id="health"></table></div></div>
<div class="tablewrap feedwrap"><div class="feedhead"><h3>Latest dozen aircraft reported to FlightAware</h3></div><table id="feed"></table></div>
<div id="stations-wrap" hidden><h3 class="h3gap">Ground stations heard (last 10 minutes)</h3>
<p class="note2">FIS-B ground stations transmit all the time, so they are a steady check on the 978 MHz chain even when few aircraft are flying. Stations are numbered from the nearest rather than shown by position, and distances are rounded to the nearest 10 nm, so a screenshot can't place your receiver. This table is never shared with the comparison site.</p>
<div class="tablewrap"><table id="stations"></table></div></div>

<h2>Today so far (UTC)</h2>
<p class="note2" id="today-note">FlightAware's daily stats use UTC days, so these line up with its stats page.</p>
<div class="card" id="funnel"></div>
<div class="tiles" id="tiles"></div>

<h2>By day (UTC)</h2>
<p class="note2">Compare with FlightAware's daily table. Grey rows are partial (the service was not running all day).</p>
<div class="tablewrap"><table id="daily"></table></div>
<div id="df-wrap" hidden><h3 class="h3gap">Messages by type today (UTC, so far)</h3>
<p class="note2" id="df-note"></p>
<div class="tablewrap"><table id="dftable"></table></div></div>
<div id="peer-daily-wrap" hidden><h3 class="h3gap" id="peer-daily-title"></h3><p class="note2">Differences appear only for days both sites recorded in full; a partial day on either site would compare different spans of time.</p><div class="tablewrap"><table id="peer-daily"></table></div></div>
<div id="compare-wrap" hidden><h3 class="h3gap">Compare periods</h3><p class="note2" id="compare-note"></p>
<div id="compare-days"></div><p class="note2" id="compare-pick"></p>
<div class="tablewrap"><table id="compare"></table></div><p class="note2" id="compare-foot"></p></div>

<h2>Daily rhythm</h2>
<p class="note2">The last 7 UTC days, hour by hour, shaded from low to high (scale under the chart). Outlined cells have no complete data.</p>
<div class="card" id="heat"></div>

<h2>By hour (UTC)</h2>
<div class="filters" role="group" aria-label="Time range" id="filters">
<button type="button" data-h="24">24 hours</button>
<button type="button" data-h="48">48 hours</button>
<button type="button" data-h="168">7 days</button>
<button type="button" data-h="720">30 days</button>
</div>
<div class="grid">
<div class="card" id="c-aircraft"></div>
<div class="card" id="c-other"></div>
<div class="card" id="c-pos"></div>
<div class="card" id="c-reports"></div>
<div class="card" id="c-passed"></div>
<div class="card" id="c-yield"></div>
<div class="card wide" id="c-rf" hidden></div>
<div class="card wide" id="c-snr" hidden></div>
<div class="card wide" id="c-df" hidden></div>
</div>
<div id="mlat-section" hidden>
<h3 class="h3gap">MLAT synchronization</h3>
<p class="note2" id="mlat-note"></p>
<div class="grid"><div class="card" id="c-mlat"></div><div class="card" id="c-mlat-scatter"></div>
<div class="card" id="c-mlat-pos"></div><div class="card" id="c-mlat-modes"></div></div>
</div>
<div id="peer-section" hidden>
<h3 class="h3gap" id="peer-title"></h3>
<p class="note2" id="peer-note"></p>
<div class="grid">
<div class="card" id="c-p1"></div>
<div class="card" id="c-p2"></div>
<div class="card" id="c-p3"></div>
<div class="card" id="c-p7"></div>
<div class="card" id="c-p5"></div>
<div class="card" id="c-p8"></div>
<div class="card" id="c-p9"></div>
<div class="card" id="c-p4"></div>
<div class="card wide" id="c-p6"></div>
<div class="card wide" id="c-p10" hidden></div>
<div class="card" id="c-p11" hidden></div>
<div class="card" id="c-p12" hidden></div>
<div class="card wide" id="c-pdf" hidden></div>
</div>
</div>
<h3 class="h3gap">Hourly table</h3>
<div class="tablewrap" id="hourly-wrap"><table id="hourly"></table></div>
<div class="more" id="hourly-more"></div>
<h3 class="h3gap">Notes and Eventlog</h3>
<p class="note2">Add a note with <code>sudo fa-funnel --note "what you changed"</code> (add <code>--at 14:00</code> for an earlier UTC time). Numbered notes and grey event lines appear on the hourly charts. Routine restarts, such as PiAware restarting a decoder after a quiet hour, are listed here but not drawn.</p>
<div class="tablewrap"><table id="notes"></table></div>
<div id="notes-more"></div>
<p class="status" id="status"></p>
<div class="share" id="share" hidden role="dialog" aria-modal="true" aria-label="Chart image to share">
<div class="share-box"><div id="share-view"></div>
<div class="share-bar"><span class="hint" id="share-hint">Right-click or long-press the image to copy or save it.</span>
<button type="button" class="btn" id="share-copy" hidden>Copy image</button><a class="btn primary" id="share-dl" download>Download PNG</a><button type="button" class="btn" id="share-close">Close</button></div></div></div>
</main>
<script>
"use strict";
const NF=new Intl.NumberFormat("en-US");
const SVGNS="http://www.w3.org/2000/svg";
let DATA=null,LIVE=null,PEER=null,PEERERR=null,RANGE=48,HEAT="rs_aircraft",ALLNOTES=false,ALLHOURS=false,DFSEL="all",LASTBASE=null;
const seenFeed=new Set();

function s(tag,attrs,parent){const e=document.createElementNS(SVGNS,tag);for(const k in attrs)e.setAttribute(k,attrs[k]);if(parent)parent.appendChild(e);return e;}
function h(tag,cls,text,parent){const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;if(parent)parent.appendChild(e);return e;}
function $(id){return document.getElementById(id);}
function pct(a,b){return b>0?(100*a/b).toFixed(1)+"%":"–";}
function rate(v){return v>=100?NF.format(Math.round(v)):v>=10?v.toFixed(1):v.toFixed(2);}
function niceStep(max,n){const raw=max/n,p=Math.pow(10,Math.floor(Math.log10(raw)));for(const m of [1,2,2.5,5,10])if(raw<=m*p)return m*p;return 10*p;}
function axisFmt(top,unit){
  if(unit==="%")return v=>v+"%";
  if(top>=1e6)return v=>v===0?"0":(+(v/1e6).toFixed(2))+"M";
  if(top>=1e4)return v=>v===0?"0":(+(v/1e3).toFixed(1))+"K";
  return v=>NF.format(v);
}
function utc(ep){return new Date(ep*1000);}
function two(n){return String(n).padStart(2,"0");}
function hms(ep){const d=utc(ep);return two(d.getUTCHours())+":"+two(d.getUTCMinutes())+":"+two(d.getUTCSeconds());}
function dayLabel(ep){return utc(ep).toLocaleDateString("en-US",{weekday:"short",month:"short",day:"numeric",timeZone:"UTC"});}
function shortDay(ep){return utc(ep).toLocaleDateString("en-US",{month:"short",day:"numeric",timeZone:"UTC"});}
function hourLabel(ep){const d=utc(ep);return d.getUTCHours()===0?utc(ep).toLocaleDateString("en-US",{month:"short",day:"numeric",timeZone:"UTC"}):two(d.getUTCHours())+":00";}
function hourRange(ep,p){const a=utc(ep),b=utc(ep+p);return dayLabel(ep)+", "+two(a.getUTCHours())+":"+two(a.getUTCMinutes())+"–"+two(b.getUTCHours())+":"+two(b.getUTCMinutes())+" UTC";}
function passed(r){return r&&r.rs_aircraft>0?100*r.fa_aircraft/r.rs_aircraft:null;}

/* ---------- tooltip placement ---------- */
// Try each candidate spot and keep the one that covers the fewest plotted points,
// so the readout never sits on the line or dots it describes.
// Value labels at the line ends, top to bottom in the order of the dots. Labels that would
// overlap are moved apart (13 px) and kept inside the plot; equal values share one label.
// The right margin holds about nine characters; longer values are shortened to millions.
function endText(t,v){return t.length<=9||typeof v!=="number"||Math.abs(v)<1e6?t:(v/1e6).toFixed(Math.abs(v)>=1e8?0:1)+"M";}
function endLabels(svg,labs,top,bottom){
  const L=labs.slice().sort((a,b)=>a.y-b.y),out=[];
  for(const l of L){const p=out[out.length-1];if(p&&p.t===l.t&&l.y-p.y<13)continue;out.push(Object.assign({},l,{ly:l.y}));}
  const G=13;
  for(let k=0;k<out.length;k++)out[k].ly=Math.max(out[k].ly,k?out[k-1].ly+G:top);
  for(let k=out.length-1;k>=0;k--)out[k].ly=Math.min(out[k].ly,k<out.length-1?out[k+1].ly-G:bottom);
  for(const l of out){const t=s("text",{x:l.x,y:l.ly+4,"font-size":11,fill:"var(--ink)","font-variant-numeric":"tabular-nums"},svg);t.textContent=l.t;}
}
function placeTip(tip,card,svg,W,anchors,occupied){
  tip.style.display="block";
  const sb=svg.getBoundingClientRect(),cb=card.getBoundingClientRect(),sc=sb.width/W,ox=sb.left-cb.left,oy=sb.top-cb.top;
  const tw=tip.offsetWidth,th=tip.offsetHeight;
  let best=null;
  for(const a of anchors){
    let [L,T]=a(tw,th,ox,oy,sc);
    let cost=(L<4||L+tw>cb.width-4)?1e6:0;
    L=Math.max(4,Math.min(cb.width-tw-4,L));
    for(const [px,py] of occupied){const qx=ox+px*sc,qy=oy+py*sc;if(qx>=L-6&&qx<=L+tw+6&&qy>=T-6&&qy<=T+th+6)cost++;}
    if(!best||cost<best.cost)best={L:L,T:T,cost:cost};
  }
  tip.style.left=best.L+"px";tip.style.top=best.T+"px";
}

/* ---------- small charts ---------- */
function sparkline(parent,values,color,w){
  const W=Math.max(60,w),H=34,pad=4,n=values.length;
  const svg=s("svg",{class:"spark",width:W,height:H,viewBox:"0 0 "+W+" "+H,"aria-hidden":"true"},parent);
  const vals=values.filter(v=>v!=null);if(vals.length<2)return svg;
  let lo=Math.min(...vals),hi=Math.max(...vals);if(hi===lo){hi=lo+1;lo=Math.max(0,lo-1);}
  const X=i=>pad+i*(W-2*pad)/(n-1),Y=v=>H-pad-(v-lo)/(hi-lo)*(H-2*pad);
  let d="",pen=false;values.forEach((v,i)=>{if(v==null){pen=false;return;}d+=(pen?"L":"M")+X(i).toFixed(1)+" "+Y(v).toFixed(1)+" ";pen=true;});
  s("path",{d:d,fill:"none",stroke:"var("+color+")","stroke-width":1.75,"stroke-linejoin":"round","stroke-linecap":"round"},svg);
  let li=-1;for(let i=n-1;i>=0;i--)if(values[i]!=null){li=i;break;}
  if(li>=0)s("circle",{cx:X(li),cy:Y(values[li]),r:3,fill:"var("+color+")",stroke:"var(--surface)","stroke-width":1.5},svg);
  return svg;
}

function lineChart(card,cfg){
  card.textContent="";
  h("h3",null,cfg.title,card);
  if(cfg.controls&&!card.classList.contains("export"))cfg.controls(card);
  sharable(card,el=>lineChart(el,cfg),()=>{const P=cfg.period,xs=cfg.xs;return {when:rangeLabel()+" · one point per "+stepLabel(P)+" · "+spanText(xs,P),
    notes:(cfg.notes||[]).filter(nt=>nt.kind==="note"&&xs.length&&nt.t>=xs[0]&&nt.t<xs[xs.length-1]+P),
    events:(cfg.notes||[]).some(nt=>nt.kind==="event"&&xs.length&&nt.t>=xs[0]&&nt.t<xs[xs.length-1]+P)};});
  h("div","desc",cfg.desc,card);
  const n=cfg.xs.length,P=cfg.period;
  const any=cfg.series.some(sr=>sr.values.some(v=>v!=null));
  if(cfg.series.length>1){const lg=h("div","legend",null,card);for(const sr of cfg.series){const it=h("span",null,null,lg);const k=h("span","key",null,it);k.style.background="var("+sr.color+")";it.appendChild(document.createTextNode(sr.name));}}
  if(!any){h("div","empty",cfg.empty||"No complete hours in this range yet. The first one appears after the next full UTC hour.",card);return;}
  const allNotes=(cfg.notes||[]).filter(nt=>nt.t>=cfg.xs[0]&&nt.t<cfg.xs[n-1]+P),notes=allNotes.filter(nt=>nt.kind!=="routine");
  // difference panel: first series against the second, per hour
  const dm=cfg.diff&&cfg.series.length===2?cfg.diff.mode:null;
  const dv=dm?cfg.series[0].values.map((a,i)=>{const b=cfg.series[1].values[i];if(a==null||b==null)return null;return dm==="abs"||dm==="db"?a-b:b>0?100*(a-b)/b:null;}):null;
  const hasD=!!dv&&dv.some(v=>v!=null),fd=v=>v==null?"–":dm==="db"?(Math.abs(v)<0.05?"0.0 dB":(v>0?"+":"−")+Math.abs(v).toFixed(1)+" dB"):dm==="abs"?(Math.round(v)===0?"0":(v>0?"+":"−")+NF.format(Math.abs(Math.round(v)))):(Math.abs(v)<0.05?"0.0%":(v>0?"+":"−")+Math.abs(v).toFixed(Math.abs(v)<10?1:0)+"%");
  const W=Math.max(320,card.clientWidth-32),H0=notes.some(x=>x.kind==="note")?228:212,m={l:50,r:62,t:notes.some(x=>x.kind==="note")?28:12,b:26};
  const pw=W-m.l-m.r,ph=H0-m.t-m.b,dTop=m.t+ph+28,dh=48,H=hasD?dTop+dh+26:H0,plotBottom=hasD?dTop+dh:m.t+ph;
  let max=cfg.signed?-Infinity:0;for(const sr of cfg.series)for(const v of sr.values)if(v!=null&&v>max)max=v;
  if(cfg.minTop)max=Math.max(max,cfg.minTop);
  // zoom: start the axis just below the lowest value (lines don't need a zero baseline);
  // signed: values may be negative (dBFS), so the axis follows the data both ways
  const zm=cfg.zoom||cfg.signed;
  let lo=0,mn=Infinity;if(zm)for(const sr of cfg.series)for(const v of sr.values)if(v!=null&&v<mn)mn=v;
  const step=zm&&mn<Infinity?niceStep(Math.max(max-mn,1)*1.1,4):niceStep(max||1,4);
  if(zm&&mn<Infinity)lo=cfg.signed?Math.floor(mn/step)*step:Math.max(0,Math.floor(mn/step)*step);
  let top=cfg.signed?Math.ceil(max/step)*step:Math.ceil((max||1)/step)*step;
  if(top<=lo)top=lo+step;
  const X=i=>m.l+(n<=1?pw:i*pw/(n-1)),Y=v=>m.t+ph-(v-lo)/(top-lo)*ph,XT=t=>X((t-cfg.xs[0])/P);
  const svg=s("svg",{viewBox:"0 0 "+W+" "+H,width:W,height:H,tabindex:0,role:"img","aria-label":cfg.title+". Use the left and right arrow keys to read each hour."},card);
  clickToShare(card,svg);
  const fa=axisFmt(top,cfg.unit);
  for(let v=lo;v<=top+1e-9;v+=step){const y=Y(v);s("line",{x1:m.l,x2:m.l+pw,y1:y,y2:y,stroke:v===lo?"var(--axis)":"var(--grid)","stroke-width":1,"shape-rendering":"crispEdges"},svg);const t=s("text",{x:m.l-8,y:y+4,"text-anchor":"end","font-size":11,fill:"var(--ink2)","font-variant-numeric":"tabular-nums"},svg);t.textContent=fa(+v.toFixed(2));}
  const hstep=[1,2,3,6,12,24,48,72,96,168].find(st=>pw/(n/st)>=58)||168;
  for(let i=0;i<n;i++){const x=cfg.xs[i],hr=utc(x).getUTCHours();if(hstep<24?hr%hstep:(hr!==0||Math.floor(x/86400)%(hstep/24)))continue;const t=s("text",{x:X(i),y:H-6,"text-anchor":"middle","font-size":11,fill:"var(--ink2)"},svg);t.textContent=hourLabel(x);}
  if(hasD){
    let M=0;for(const v of dv)if(v!=null)M=Math.max(M,Math.abs(v));
    const ds=niceStep(Math.max(M,1),3),dt=Math.ceil(Math.max(M,1)/ds)*ds,YD=v=>dTop+dh/2-v/dt*(dh/2);
    const lab=s("text",{x:m.l,y:dTop-9,"font-size":11,fill:"var(--ink2)"},svg);lab.textContent=cfg.diff.label+(dm==="abs"||dm==="db"?", difference":", % difference");
    for(const v of [dt,0,-dt]){const y=YD(v);s("line",{x1:m.l,x2:m.l+pw,y1:y,y2:y,stroke:v===0?"var(--axis)":"var(--grid)","stroke-width":1,"shape-rendering":"crispEdges"},svg);
      const t=s("text",{x:m.l-8,y:y+4,"text-anchor":"end","font-size":11,fill:"var(--ink2)","font-variant-numeric":"tabular-nums"},svg);t.textContent=v===0?"0":fd(v);}
    let d="",pen=false;dv.forEach((v,i)=>{if(v==null){pen=false;return;}d+=(pen?"L":"M")+X(i).toFixed(1)+" "+YD(v).toFixed(1)+" ";pen=true;});
    s("path",{d:d,fill:"none",stroke:"var("+cfg.series[0].color+")","stroke-width":2,"stroke-linejoin":"round","stroke-linecap":"round"},svg);
    dv.forEach((v,i)=>{if(v==null)return;const a=i>0?dv[i-1]:null,b=i<n-1?dv[i+1]:null;if(a==null&&b==null)s("circle",{cx:X(i),cy:YD(v),r:3,fill:"var("+cfg.series[0].color+")"},svg);});
    let li=-1;for(let i=n-1;i>=0;i--)if(dv[i]!=null){li=i;break;}
    if(li>=0){s("circle",{cx:X(li),cy:YD(dv[li]),r:4,fill:"var("+cfg.series[0].color+")",stroke:"var(--surface)","stroke-width":2},svg);
      const t=s("text",{x:X(li)+9,y:YD(dv[li])+4,"font-size":11,fill:"var(--ink)"},svg);t.textContent=fd(dv[li]);}
    cfg._YD=YD;
  }
  for(const nt of notes){
    const x=XT(nt.t);
    if(nt.kind==="note"){
      s("line",{x1:x,x2:x,y1:m.t-10,y2:m.t+ph,stroke:"var(--ink2)","stroke-width":1},svg);
      s("circle",{cx:x,cy:m.t-17,r:8,fill:"var(--surface)",stroke:"var(--ink2)","stroke-width":1.25},svg);
      const t=s("text",{x:x,y:m.t-13.5,"text-anchor":"middle","font-size":10,"font-weight":600,fill:"var(--ink)"},svg);t.textContent=String(nt.n);
    }else s("line",{x1:x,x2:x,y1:m.t,y2:m.t+ph,stroke:"var(--axis)","stroke-width":1},svg);
  }
  const ends=[];
  for(const sr of cfg.series){
    let d="",pen=false;
    sr.values.forEach((v,i)=>{if(v==null){pen=false;return;}d+=(pen?"L":"M")+X(i).toFixed(1)+" "+Y(v).toFixed(1)+" ";pen=true;});
    s("path",{d:d,fill:"none",stroke:"var("+sr.color+")","stroke-width":2,"stroke-linejoin":"round","stroke-linecap":"round"},svg);
    sr.values.forEach((v,i)=>{if(v==null)return;const a=i>0?sr.values[i-1]:null,b=i<n-1?sr.values[i+1]:null;if(a==null&&b==null)s("circle",{cx:X(i),cy:Y(v),r:3,fill:"var("+sr.color+")"},svg);});
    let li=-1;for(let i=n-1;i>=0;i--)if(sr.values[i]!=null){li=i;break;}
    if(li>=0){s("circle",{cx:X(li),cy:Y(sr.values[li]),r:4,fill:"var("+sr.color+")",stroke:"var(--surface)","stroke-width":2},svg);ends.push({v:sr.values[li],i:li,y:Y(sr.values[li])});}
  }
  const occupied=[];
  for(const sr of cfg.series)for(let i=0;i<n;i++){const v=sr.values[i];if(v==null)continue;occupied.push([X(i),Y(v)]);
    const w=i+1<n?sr.values[i+1]:null;if(w!=null)for(let k=1;k<4;k++)occupied.push([X(i)+(X(i+1)-X(i))*k/4,Y(v)+(Y(w)-Y(v))*k/4]);}
  endLabels(svg,ends.map(e=>({x:X(e.i)+9,y:e.y,t:endText(cfg.fmt(e.v),e.v)})),m.t+6,m.t+ph);
  const cross=s("line",{y1:m.t,y2:plotBottom,stroke:"var(--ink2)","stroke-width":1,visibility:"hidden"},svg);
  const dots=cfg.series.map(sr=>s("circle",{r:4,fill:"var("+sr.color+")",stroke:"var(--surface)","stroke-width":2,visibility:"hidden"},svg));
  const ddot=hasD?s("circle",{r:4,fill:"var("+cfg.series[0].color+")",stroke:"var(--surface)","stroke-width":2,visibility:"hidden"},svg):null;
  s("rect",{x:m.l-6,y:m.t,width:pw+12,height:plotBottom-m.t,fill:"transparent","pointer-events":"all"},svg);
  const tip=h("div","tip",null,card);
  let cur=-1;
  function show(i){
    if(i<0||i>=n)return;cur=i;const x=X(i);
    cross.setAttribute("x1",x);cross.setAttribute("x2",x);cross.setAttribute("visibility","visible");
    tip.textContent="";h("div","t",hourRange(cfg.xs[i],P),tip);
    cfg.series.forEach((sr,k)=>{const v=sr.values[i];const r=h("div","r",null,tip);const key=h("span","key",null,r);key.style.background="var("+sr.color+")";h("span","v",v==null?"no data":cfg.fmt(v),r);h("span","n",sr.name,r);
      if(v==null)dots[k].setAttribute("visibility","hidden");else{dots[k].setAttribute("cx",x);dots[k].setAttribute("cy",Y(v));dots[k].setAttribute("visibility","visible");}});
    if(cfg.extra){const ex=cfg.extra(i);if(ex)h("div","n",ex,tip);}
    if(hasD){h("div","n",cfg.diff.label+": "+fd(dv[i]),tip);if(dv[i]==null)ddot.setAttribute("visibility","hidden");else{ddot.setAttribute("cx",x);ddot.setAttribute("cy",cfg._YD(dv[i]));ddot.setAttribute("visibility","visible");}}
    for(const nt of allNotes)if(nt.t>=cfg.xs[i]&&nt.t<cfg.xs[i]+P)h("div","nt",(nt.kind==="note"?"Note "+nt.n+": ":nt.kind==="routine"?"Routine: ":"Event: ")+nt.text+" ("+hms(nt.t).slice(0,5)+" UTC)",tip);
    // above the plot (and its note markers), beside the crosshair: never on top of the lines
    const above=(th,oy,sc)=>oy+(notes.some(z=>z.kind==="note")?m.t-27:m.t)*sc-th-4;
    placeTip(tip,card,svg,W,[(tw,th,ox,oy,sc)=>[ox+x*sc+14,above(th,oy,sc)],(tw,th,ox,oy,sc)=>[ox+x*sc-tw-14,above(th,oy,sc)]],occupied);
  }
  function hide(){cur=-1;cross.setAttribute("visibility","hidden");dots.forEach(d=>d.setAttribute("visibility","hidden"));if(ddot)ddot.setAttribute("visibility","hidden");tip.style.display="none";}
  svg.addEventListener("pointermove",e=>{const r=svg.getBoundingClientRect();const px=(e.clientX-r.left)*W/r.width;const i=n<=1?0:Math.round((px-m.l)/pw*(n-1));show(Math.max(0,Math.min(n-1,i)));});
  svg.addEventListener("pointerleave",hide);
  svg.addEventListener("focus",()=>show(cur>=0?cur:n-1));
  svg.addEventListener("blur",hide);
  svg.addEventListener("keydown",e=>{const c=cur<0?n-1:cur;if(e.key==="ArrowLeft"){show(Math.max(0,c-1));e.preventDefault();}else if(e.key==="ArrowRight"){show(Math.min(n-1,c+1));e.preventDefault();}else if(e.key==="Escape")hide();});
}

function scatterChart(card,cfg){
  card.textContent="";
  h("h3",null,cfg.title,card);h("div","desc",cfg.desc,card);
  sharable(card,el=>scatterChart(el,cfg),()=>({when:cfg.when||"",notes:[]}));
  const pts=cfg.points;
  if(pts.length<3){h("div","empty",cfg.empty,card);return;}
  const W=Math.max(320,card.clientWidth-32),H=232,m={l:50,r:20,t:12,b:42},pw=W-m.l-m.r,ph=H-m.t-m.b;
  const mx=Math.max(...pts.map(p=>p.x)),my=Math.max(...pts.map(p=>p.y));
  const sx=niceStep(mx||1,5),tx=Math.ceil((mx||1)/sx)*sx,sy=niceStep(my||1,4),ty=Math.ceil((my||1)/sy)*sy;
  const X=v=>m.l+v/tx*pw,Y=v=>m.t+ph-v/ty*ph;
  const svg=s("svg",{viewBox:"0 0 "+W+" "+H,width:W,height:H,tabindex:0,role:"img","aria-label":cfg.title+". Use the left and right arrow keys to read each point."},card);
  clickToShare(card,svg);
  const fy=axisFmt(ty),fx=axisFmt(tx);
  for(let v=0;v<=ty+1e-9;v+=sy){const y=Y(v);s("line",{x1:m.l,x2:m.l+pw,y1:y,y2:y,stroke:v===0?"var(--axis)":"var(--grid)","stroke-width":1,"shape-rendering":"crispEdges"},svg);const t=s("text",{x:m.l-8,y:y+4,"text-anchor":"end","font-size":11,fill:"var(--ink2)"},svg);t.textContent=fy(v);}
  for(let v=0;v<=tx+1e-9;v+=sx){const t=s("text",{x:X(v),y:m.t+ph+16,"text-anchor":"middle","font-size":11,fill:"var(--ink2)"},svg);t.textContent=fx(v);}
  const xt=s("text",{x:m.l+pw/2,y:H-4,"text-anchor":"middle","font-size":11,fill:"var(--ink2)"},svg);xt.textContent=cfg.xlab;
  const sorted=pts.slice().sort((a,b)=>a.x-b.x),occupied=sorted.map(p=>[X(p.x),Y(p.y)]);
  if(cfg.fit)s("polyline",{points:cfg.fit.map(q=>X(q[0]).toFixed(1)+","+Y(q[1]).toFixed(1)).join(" "),fill:"none",stroke:"var(--ink2)","stroke-width":1.5,"stroke-dasharray":"5 4"},svg);
  for(const p of sorted)s("circle",{cx:X(p.x),cy:Y(p.y),r:4,fill:"var("+cfg.color+")",stroke:"var(--surface)","stroke-width":1.5,"fill-opacity":0.85},svg);
  const ring=s("circle",{r:7,fill:"none",stroke:"var(--ink)","stroke-width":2,visibility:"hidden"},svg);
  s("rect",{x:m.l,y:m.t,width:pw,height:ph,fill:"transparent","pointer-events":"all"},svg);
  const tip=h("div","tip",null,card);let cur=-1;
  function show(i){if(i<0||i>=sorted.length)return;cur=i;const p=sorted[i];
    ring.setAttribute("cx",X(p.x));ring.setAttribute("cy",Y(p.y));ring.setAttribute("visibility","visible");
    tip.textContent="";h("div","t",p.label,tip);h("div","v",cfg.fmtX(p.x),tip);h("div","v",cfg.fmtY(p.y),tip);
    const px=X(p.x),py=Y(p.y);
    placeTip(tip,card,svg,W,[
      (tw,th,ox,oy,sc)=>[ox+px*sc+12,oy+py*sc-th-10],(tw,th,ox,oy,sc)=>[ox+px*sc+12,oy+py*sc+10],
      (tw,th,ox,oy,sc)=>[ox+px*sc-tw-12,oy+py*sc-th-10],(tw,th,ox,oy,sc)=>[ox+px*sc-tw-12,oy+py*sc+10],
      (tw,th,ox,oy,sc)=>[ox+px*sc+12,oy+m.t*sc-th-4],(tw,th,ox,oy,sc)=>[ox+px*sc-tw-12,oy+m.t*sc-th-4]],occupied);}
  function hide(){cur=-1;ring.setAttribute("visibility","hidden");tip.style.display="none";}
  svg.addEventListener("pointermove",e=>{const r=svg.getBoundingClientRect(),px=(e.clientX-r.left)*W/r.width,py=(e.clientY-r.top)*H/r.height;let best=-1,bd=400;
    sorted.forEach((p,i)=>{const d=(X(p.x)-px)**2+(Y(p.y)-py)**2;if(d<bd){bd=d;best=i;}});if(best<0)hide();else show(best);});
  svg.addEventListener("pointerleave",hide);svg.addEventListener("focus",()=>show(cur>=0?cur:sorted.length-1));svg.addEventListener("blur",hide);
  svg.addEventListener("keydown",e=>{const c=cur<0?sorted.length-1:cur;if(e.key==="ArrowLeft"){show(Math.max(0,c-1));e.preventDefault();}else if(e.key==="ArrowRight"){show(Math.min(sorted.length-1,c+1));e.preventDefault();}else if(e.key==="Escape")hide();});
}
// y = a + b*min(x, k): rises with x up to a knee k, then flat. Returns the best knee,
// or null when there are too few hours on either side or a straight line fits as well.
function hinge(pts){
  const n=pts.length;if(n<8)return null;
  const lin=fit(pts.map(p=>[p.x,p.y]));
  let best=null;
  for(const k of [...new Set(pts.map(p=>p.x))].sort((a,b)=>a-b)){
    const below=pts.filter(p=>p.x<k).length,above=n-below;if(below<3||above<3)continue;
    const f=fit(pts.map(p=>[Math.min(p.x,k),p.y]));if(!f||f.b<=0)continue;
    if(!best||f.sse<best.sse)best={k:k,a:f.a,b:f.b,sse:f.sse,above:above};
  }
  if(!best||!lin||best.sse>0.7*lin.sse)return null;
  return best;
}
function fit(xy){
  const n=xy.length;let sx=0,sy=0,sxx=0,sxy=0;for(const [x,y] of xy){sx+=x;sy+=y;sxx+=x*x;sxy+=x*y;}
  const den=n*sxx-sx*sx;if(den<=0)return null;
  const b=(n*sxy-sx*sy)/den,a=(sy-b*sx)/n;let sse=0;for(const [x,y] of xy)sse+=(y-a-b*x)**2;return {a:a,b:b,sse:sse};
}
function roundTo(v,st){return Math.round(v/st)*st;}
function pearson(pts){
  const n=pts.length;if(n<3)return null;
  const mx=pts.reduce((a,p)=>a+p.x,0)/n,my=pts.reduce((a,p)=>a+p.y,0)/n;
  let sxy=0,sxx=0,syy=0;for(const p of pts){sxy+=(p.x-mx)*(p.y-my);sxx+=(p.x-mx)**2;syy+=(p.y-my)**2;}
  return sxx>0&&syy>0?sxy/Math.sqrt(sxx*syy):null;
}

/* ---------- bands ---------- */
let BAND=location.hash==="#978"?"978":"1090",STATIONS=null,MLATBY=new Map();
function D(){return BAND==="978"&&DATA&&DATA.uat?DATA.uat:DATA;}
function L(){return LIVE?(BAND==="978"?LIVE.uat||null:LIVE):null;}
function PD(){if(!PEER)return null;if(BAND!=="978")return PEER;return PEER.uat&&PEER.uat.active?PEER.uat:null;}
function uatActive(){return !!(DATA&&DATA.uat&&DATA.uat.active);}
const nf=v=>NF.format(v);
function plural(n,one,many){return NF.format(n)+" "+(n===1?one:many);}
function track(parent,name,stages,link){
  const tr=h("div","track",null,parent);h("div","tname",name,tr);const body=h("div",null,null,tr);const max=stages[0][1]||1;
  stages.forEach((st,i)=>{if(i===1)h("div","tlink","↓ "+link,body);const row=h("div","stage",null,body);const lab=h("div","slabel",null,row);h("span",null,st[0],lab);h("span","sval",NF.format(st[1]),lab);
    const bar=h("div","bar",null,row);const fill=h("div","fill",null,bar);fill.style.width=Math.min(100,100*st[1]/max)+"%";fill.style.background="var("+st[2]+")";});
}
function passed978(r){return r&&r.rs_own>0?100*r.fa_own/r.rs_own:null;}
function tmPassed(r){return r&&r.rs_track_min>0?100*r.track_min_matched/r.rs_track_min:null;}
function trackRow(el,t,dec){
  track(el,"Track",[["Aircraft-minutes with a position from "+dec,t.rs_track_min||0,"--s1"],["Of those, minutes with a position sent to FlightAware",t.track_min_matched||0,"--s2"]],
    t.rs_track_min>0?pct(t.track_min_matched,t.rs_track_min)+" of those minutes reached FlightAware":"no positions yet");
}
function perThousand(t){return t.rs_positions>0?NF.format(Math.round(1000*t.fa_reports/t.rs_positions))+" reports for every 1,000 position messages; FlightAware's stats count these reports as positions reported":"no position messages yet";}
const FA="to FlightAware";
let DEC="readsb";   // the program whose Beast output fa-funnel reads, from data.json and live.json
// Both sites' decoder for comparison charts: its name when both run the same one, else "decoder".
// A comparison site before 1.0.37 doesn't say; it read readsb.
function bothDec(){const p=PEER?(PEER.source_name||"readsb"):DEC;return p===DEC?DEC:"decoder";}
function setDec(n){if(n&&n!==DEC){DEC=n;CFG["1090"]=make1090();CHIPKEY="";}}
// The 1090 view names the decoder fa-funnel reads (readsb or dump1090-fa), so it is built
// again when that name arrives from the server; see setDec().
const make1090=()=>({
  title:DEC+" → FlightAware",dec:DEC,src:"readsb",faup:"faup1090",csv:"",
  live:[
    {k:"msgs",label:"Messages per second",note:"every Mode S message "+DEC+" forwards",color:"--s1",fmt:rate},
    {k:"pos",label:"Position messages per second",note:"ADS-B positions decoded",color:"--s1",fmt:rate},
    {k:"reports",label:"Reports to FlightAware per minute",note:"PiAware's summary reports",color:"--s2",fmt:v=>NF.format(Math.round(v))},
    {k:"unv",label:"Unverified replies per second",note:"likely noise, not aircraft",color:"--ink2",fmt:rate}],
  feedKind:f=>f.adsb?"ADS-B":"Mode S",
  funnel(el,t){
    trackRow(el,t,DEC);
    track(el,"Aircraft",[["Aircraft heard by "+DEC,t.rs_aircraft,"--s1"],["Aircraft reported to FlightAware",t.fa_aircraft,"--s2"]],pct(t.fa_aircraft,t.rs_aircraft)+" of heard aircraft reported");
    track(el,"Messages",[["Position messages decoded by "+DEC,t.rs_positions,"--s1"],["Reports sent to FlightAware",t.fa_reports,"--s2"]],perThousand(t));
    h("div","funnote","Not counted as aircraft: "+nf(t.rs_ap_unverified)+" unverified replies, almost always noise.",el);},
  tiles:[
    {label:"Track minutes passed",color:"--s3",v:tmPassed,fmt:v=>v==null?"–":v.toFixed(1)+"%",pts:true,n:r=>r.rs_track_min,note:t=>nf(t.track_min_matched||0)+" of "+nf(t.rs_track_min||0)+" aircraft-minutes reached FlightAware"},
    {label:"Aircraft heard ("+DEC+")",color:"--s1",v:r=>r.rs_aircraft,fmt:nf,note:t=>nf(t.rs_adsb)+" ADS-B · "+nf(t.rs_modes)+" Mode S only"},
    {label:"Aircraft to FlightAware",color:"--s2",v:r=>r.fa_aircraft,fmt:nf,note:t=>nf(faAdsb(t))+" ADS-B · "+nf(faOther(t))+" no position"},
    {label:"Aircraft passed",color:"--s3",v:passed,fmt:v=>v==null?"–":v.toFixed(1)+"%",pts:true,n:r=>r.rs_aircraft,note:()=>"reported ÷ heard; falls when the decoder adds noise"},
    {label:"Reports to FlightAware",color:"--s2",v:r=>r.fa_reports,fmt:nf,note:t=>nf(t.fa_reports_pos)+" with a position · "+nf(faNoPos(t))+" without"},
    {label:"Unverified replies ("+DEC+")",color:"--ink2",v:r=>r.rs_ap_unverified,fmt:nf,note:()=>"messages not tied to a confirmed aircraft"}],
  cols:[
    ["Aircraft · "+DEC,"t-rs",r=>nf(r.rs_aircraft)],["Aircraft · to FA","t-fa",r=>nf(r.fa_aircraft)],["Passed","t-ratio",r=>pct(r.fa_aircraft,r.rs_aircraft)],["Track passed","t-ratio",r=>pct(r.track_min_matched,r.rs_track_min)],
    ["ADS-B · "+DEC,"t-rs",r=>nf(r.rs_adsb)],["ADS-B · to FA","t-fa",r=>nf(faAdsb(r))],["Mode S only · "+DEC,"t-rs",r=>nf(r.rs_modes)],
    ["No position · to FA","t-fa",r=>nf(faOther(r))],["Position msgs · "+DEC,"t-rs",r=>nf(r.rs_positions)],["Reports · to FA","t-fa",r=>nf(r.fa_reports)],
    ["With position · to FA","t-fa",r=>nf(r.fa_reports_pos)],["Decoder","left",r=>r.decoder||"–","left nowrap"]],
  heats:[
    {k:"rs_aircraft",label:"Aircraft heard",v:r=>r.rs_aircraft,fmt:v=>nf(Math.round(v))+" aircraft heard"},
    {k:"fa_aircraft",label:"Aircraft reported",v:r=>r.fa_aircraft,fmt:v=>nf(Math.round(v))+" aircraft reported to FlightAware"},
    {k:"track",label:"Track passed",pc:true,v:tmPassed,fmt:v=>v.toFixed(1)+"% of aircraft-minutes reached FlightAware"},
    {k:"passed",label:"Aircraft passed",pc:true,v:passed,fmt:v=>v.toFixed(1)+"% of aircraft heard were reported"},
    {k:"unv",label:"Unverified replies",v:r=>r.rs_ap_unverified,fmt:v=>nf(Math.round(v))+" unverified replies"},
    {k:"mlat",label:"MLAT sync",v:r=>{const x=MLATBY.get(r.start_epoch);return x?x.avg:null;},fmt:v=>nf(Math.round(v))+" receivers in MLAT sync (hourly average)"}],
  charts:val=>[
    ["c-aircraft",{title:"Aircraft per hour",desc:"Unique aircraft heard by "+DEC+", and unique aircraft in the reports sent to FlightAware",fmt:nf,
      series:[{name:DEC,color:"--s1",values:val(r=>r.rs_aircraft)},{name:FA,color:"--s2",values:val(r=>r.fa_aircraft)}]}],
    ["c-other",{title:"Mode S only and no-position aircraft per hour",desc:DEC+": aircraft heard without ADS-B · to FlightAware: aircraft reported without a position. FlightAware's stats page shows fewer as Other: it files some under MLAT or UAT and leaves some out",fmt:nf,
      series:[{name:DEC,color:"--s1",values:val(r=>r.rs_modes)},{name:FA,color:"--s2",values:val(faOther)}]}],
    ["c-pos",{title:"Position messages decoded per hour ("+DEC+")",desc:"ADS-B airborne and surface position messages",fmt:nf,series:[{name:DEC,color:"--s1",values:val(r=>r.rs_positions)}]}],
    ["c-reports",{title:"Reports sent to FlightAware per hour",desc:"PiAware's summary reports; FlightAware's stats count these as positions reported",fmt:nf,series:[{name:FA,color:"--s2",values:val(r=>r.fa_reports)}]}],
    ["c-passed",{title:"Track minutes reaching FlightAware",desc:"Share of aircraft-minutes with a "+DEC+" position that also had a position sent to FlightAware",unit:"%",minTop:100,zoom:true,fmt:v=>v.toFixed(1)+"%",
      series:[{name:"track passed",color:"--s3",values:val(tmPassed)}]}],
    ["c-yield",{title:"Aircraft passed to FlightAware",desc:"Aircraft reported ÷ aircraft heard, per hour; falls when the decoder adds noise",unit:"%",minTop:100,zoom:true,fmt:v=>v.toFixed(1)+"%",series:[{name:"passed",color:"--s3",values:val(passed)}]}],
    ["c-rf",(rr=>({title:"Noise level at the Airspy",desc:"Hourly average of the noise level the custom firmware measures at the ADC: the quietest 10% of the time, which leaves out aircraft, in dBFS. At the same gain, lower means less noise reaching the receiver; hover for the median and the busiest 1% of the hour (aircraft and any interference) and the DC offset",signed:true,fmt:v=>v.toFixed(1)+" dBFS",
      empty:"No complete hours with RF levels in this range yet.",
      extra:i=>{const r=rr[i];return r&&r.rf_top_dbfs!=null?"median "+r.rf_median_dbfs.toFixed(1)+" · busiest 1% "+r.rf_top_dbfs.toFixed(1)+" dBFS · DC "+(r.rf_dc_codes>=0?"+":"−")+Math.abs(r.rf_dc_codes).toFixed(1)+" codes":null;},
      series:[{name:"noise level",color:"--s1",values:val(r=>r.rf_floor_dbfs)}]}))(val(r=>r))],
    ["c-snr",(rr=>({title:"Signal and noise in dB",desc:"Busiest 1% above noise: how far the busiest 1% of the hour (mostly aircraft) rises above the noise level. Noise above the Airspy's own: how far the antenna side (sky, LNA, cable and any interference) lifts the noise level over the Airspy's own noise, from a reference measured once with a 50-ohm terminator (sudo fa-funnel --rf-reference measure). The bigger that gap, the less the Airspy itself costs in sensitivity; a rise in it with no change of gain means more noise arriving from the antenna side",fmt:v=>v.toFixed(1)+" dB",
      empty:"No complete hours with RF levels in this range yet.",
      extra:i=>{const r=rr[i];if(!r||r.rf_ref_dbfs==null||r.rf_floor_dbfs==null)return null;const c=costText(r.rf_floor_dbfs-r.rf_ref_dbfs);return c!=null?"the Airspy's own noise costs "+c+" of sensitivity":null;},
      series:[{name:"busiest 1% above noise",color:"--s1",values:val(r=>r.rf_top_dbfs!=null&&r.rf_floor_dbfs!=null?r.rf_top_dbfs-r.rf_floor_dbfs:null)}]
        .concat(rr.some(r=>r&&r.rf_ref_dbfs!=null)?[{name:"noise above the Airspy's own",color:"--s3",values:val(r=>r.rf_ref_dbfs!=null&&r.rf_floor_dbfs!=null?r.rf_floor_dbfs-r.rf_ref_dbfs:null)}]:[])}))(val(r=>r))]],
  compare:[
    ["FlightAware"],
    ["Track minutes sent to FlightAware",r=>r.rs_track_min>0?r.track_min_matched:null],
    ["Aircraft reported",r=>r.fa_aircraft],
    ["ADS-B aircraft reported",r=>r.fa_aircraft_pos],
    ["Aircraft reported without a position",r=>r.fa_aircraft_pos!=null?r.fa_aircraft-r.fa_aircraft_pos:null],
    ["Position reports",r=>r.fa_reports_pos],
    ["Reports without a position",faNoPos],
    ["All reports",r=>r.fa_reports],
    [DEC],
    ["Verified messages",r=>vmsg(r)],
    ...[17,11,0,4,16,5,20,21].map(d=>["Verified DF"+d,r=>vmsg(r,d)]),
    ["ADS-B aircraft heard",r=>r.rs_adsb],
    ["Mode S only aircraft heard",r=>r.rs_modes],
    ["Position messages decoded",r=>r.rs_positions],
    ["Unverified replies",r=>r.rs_ap_unverified],
    ["MLAT (hourly averages)"],
    ["MLAT positions per minute",null,"positions_per_min"],
    ["Mode S aircraft used for MLAT",null,"modes_used"],
    ["Nearby receivers in MLAT sync",null,"avg"]],
  peerGroups:pair=>[pair("Decoder",r=>r.decoder,false,true),pair("Aircraft to FA",r=>r.fa_aircraft,true),pair("Track min to FA",r=>r.track_min_matched||0,true),
    pair("Position reports",r=>r.fa_reports_pos,true),pair("Reports without a position",faNoPos,true),pair("No-position aircraft to FA",faOther,true),
    pair("Verified messages",r=>vmsg(r),true),pair("Mode S only heard",r=>r.rs_modes,true),pair("Unverified replies",r=>r.rs_ap_unverified,false)],
  peerCharts:pair=>[
    ["c-p1",{title:"Aircraft reported to FlightAware",desc:"Unique aircraft per hour in each site's reports",fmt:nf,diff:"pct",series:pair(r=>r.fa_aircraft)}],
    ["c-p2",{title:"Track minutes sent to FlightAware",desc:"Aircraft-minutes per hour with a position each site sent to FlightAware",fmt:nf,diff:"pct",series:pair(r=>r.rs_track_min>0?r.track_min_matched:null)}],
    ["c-p3",{title:"Position reports sent to FlightAware",desc:"Reports per hour that carried a position; FlightAware's ADS-B positions run about 1% lower",fmt:nf,diff:"pct",series:pair(r=>r.fa_reports_pos)}],
    ["c-p7",{title:"Reports without a position sent to FlightAware",desc:"Reports per hour without a position (altitude, identity, speed and the like); FlightAware's Other positions run a few percent higher",fmt:nf,diff:"pct",series:pair(faNoPos)}],
    ["c-p5",{title:"ADS-B aircraft heard ("+bothDec()+")",desc:"Unique ADS-B addresses per hour; compare with Aircraft reported above",fmt:nf,diff:"abs",series:pair(r=>r.rs_adsb)}],
    ["c-p8",{title:"Mode S only aircraft heard ("+bothDec()+")",desc:"Unique aircraft per hour heard without ADS-B: radar replies and all-call replies only",fmt:nf,diff:"abs",series:pair(r=>r.rs_modes)}],
    ["c-p9",{title:"Aircraft reported without a position",desc:"Aircraft per hour reported without a position; FlightAware's Other is lower: it files some under MLAT or UAT and leaves some out",fmt:nf,diff:"abs",series:pair(faOther)}],
    ["c-p4",{title:"Position messages decoded ("+bothDec()+")",desc:"ADS-B position messages per hour; the cleanest measure of what each decoder gets from the same antenna",fmt:nf,diff:"pct",series:pair(r=>r.rs_positions)}],
    ["c-p6",{title:"Unverified replies",desc:"Messages not tied to a confirmed aircraft, per hour",fmt:nf,diff:"pct",series:pair(r=>r.rs_ap_unverified)}],
    ["c-p10",{title:"Noise level at the Airspy",desc:"Hourly average of each site's noise level (the quietest 10% of the time) from the custom firmware's meter, in dBFS; at the same gain, lower means less noise reaching the ADC",signed:true,fmt:v=>v.toFixed(1)+" dBFS",diff:"db",
      empty:"No hours with RF levels from both sites in this range yet.",series:pair(r=>r.rf_floor_dbfs)}],
    ["c-p11",{title:"Busiest 1% above noise",desc:"How far each site's busiest 1% of the hour (mostly aircraft) rises above its noise level, from the custom firmware's meter",fmt:v=>v.toFixed(1)+" dB",diff:"db",
      empty:"No hours with RF levels from both sites in this range yet.",series:pair(r=>r.rf_top_dbfs!=null&&r.rf_floor_dbfs!=null?r.rf_top_dbfs-r.rf_floor_dbfs:null)}],
    ["c-p12",{title:"Noise above the Airspy's own",desc:"How far each site's noise level sits above its own Airspy's noise, from each site's 50-ohm terminator reference (sudo fa-funnel --rf-reference measure)",fmt:v=>v.toFixed(1)+" dB",diff:"db",
      empty:"No hours with a receiver reference on both sites in this range yet.",series:pair(r=>r.rf_ref_dbfs!=null&&r.rf_floor_dbfs!=null?r.rf_floor_dbfs-r.rf_ref_dbfs:null)}]],
});
const CFG={
 "1090":make1090(),
 "978":{
  title:"dump978 → FlightAware",dec:"dump978",src:"dump978",faup:"faup978",csv:"uat_",
  live:[
    {k:"msgs",label:"Aircraft messages per minute",note:"from aircraft and ground-station rebroadcasts",color:"--s1",fmt:v=>NF.format(Math.round(v))},
    {k:"up",label:"Ground station uplinks per second",note:"FIS-B broadcasts, steady whatever the traffic",color:"--s1",fmt:rate},
    {k:"reports",label:"Reports to FlightAware per minute",note:"faup978's summary reports",color:"--s2",fmt:v=>NF.format(Math.round(v))},
    {label:"Aircraft signal",note:"average over the latest 10 seconds",color:"--ink2",val:r=>r.rssin>0?r.rssi/r.rssin:null,fmt:v=>v==null?"–":v.toFixed(1)+" dBFS"}],
  feedKind:f=>f.adsb?"UAT ADS-B":"TIS-B / ADS-R",
  funnel(el,t){
    trackRow(el,t,"dump978");
    track(el,"Aircraft",[["UAT aircraft heard by dump978",t.rs_own,"--s1"],["UAT aircraft reported to FlightAware",t.fa_own,"--s2"]],pct(t.fa_own,t.rs_own)+" of heard UAT aircraft reported");
    track(el,"Messages",[["Position messages decoded by dump978",t.rs_positions,"--s1"],["Reports sent to FlightAware",t.fa_reports,"--s2"]],perThousand(t));
    h("div","funnote","Also heard: "+plural(t.rs_rebroadcast,"target","targets")+" rebroadcast by ground stations (TIS-B or ADS-R). PiAware doesn't forward rebroadcasts to FlightAware, so they're left out above. Ground stations heard today: "+nf(t.up_stations)+", sending "+plural(t.up_messages,"uplink","uplinks")+".",el);},
  tiles:[
    {label:"Track minutes passed",color:"--s3",v:tmPassed,fmt:v=>v==null?"–":v.toFixed(1)+"%",pts:true,n:r=>r.rs_track_min,note:t=>nf(t.track_min_matched||0)+" of "+nf(t.rs_track_min||0)+" aircraft-minutes reached FlightAware"},
    {label:"UAT aircraft heard (dump978)",color:"--s1",v:r=>r.rs_own,fmt:nf,note:t=>"plus "+plural(t.rs_rebroadcast,"rebroadcast target","rebroadcast targets")},
    {label:"UAT aircraft to FlightAware",color:"--s2",v:r=>r.fa_own,fmt:nf,note:()=>"rebroadcasts are not forwarded"},
    {label:"UAT aircraft passed",color:"--s3",v:passed978,fmt:v=>v==null?"–":v.toFixed(1)+"%",pts:true,n:r=>r.rs_own,note:()=>"reported ÷ heard"},
    {label:"Reports to FlightAware",color:"--s2",v:r=>r.fa_reports,fmt:nf,note:t=>nf(t.fa_reports_pos)+" with position"},
    {label:"Ground station uplinks",color:"--ink2",v:r=>r.up_messages,fmt:nf,note:t=>"from "+plural(t.up_stations,"station","stations")+" · "+pct(t.up_fec,t.up_messages)+" needed correction"}],
  cols:[
    // own-UAT aircraft first: Passed and Track passed are worked out on them, since rebroadcasts never reach FlightAware
    ["Own · dump978","t-rs",r=>nf(r.rs_own)],["Own · to FA","t-fa",r=>nf(r.fa_own)],["Passed","t-ratio",r=>pct(r.fa_own,r.rs_own)],["Track passed","t-ratio",r=>pct(r.track_min_matched,r.rs_track_min)],
    ["Rebroadcast · dump978","t-rs",r=>nf(r.rs_rebroadcast)],["Rebroadcast · to FA","t-fa",r=>nf(r.fa_rebroadcast)],
    ["All targets · dump978","t-rs",r=>nf(r.rs_aircraft)],["All targets · to FA","t-fa",r=>nf(r.fa_aircraft)],["Reports · to FA","t-fa",r=>nf(r.fa_reports)],["Uplinks","t-rs",r=>nf(r.up_messages)]],
  heats:[
    {k:"rs_aircraft",label:"UAT aircraft heard",v:r=>r.rs_own,fmt:v=>nf(Math.round(v))+" UAT aircraft heard"},
    {k:"fa_aircraft",label:"UAT aircraft reported",v:r=>r.fa_own,fmt:v=>nf(Math.round(v))+" UAT aircraft reported to FlightAware"},
    {k:"track",label:"Track passed",pc:true,v:tmPassed,fmt:v=>v.toFixed(1)+"% of aircraft-minutes reached FlightAware"},
    {k:"passed",label:"Aircraft passed",pc:true,v:passed978,fmt:v=>v.toFixed(1)+"% of UAT aircraft heard were reported"},
    {k:"uplinks",label:"Ground station uplinks",v:r=>r.up_messages,fmt:v=>nf(Math.round(v))+" uplinks from ground stations"}],
  charts:val=>[
    ["c-aircraft",{title:"UAT aircraft per hour",desc:"Aircraft sending their own UAT: heard by dump978, and in the reports sent to FlightAware",fmt:nf,
      series:[{name:"dump978",color:"--s1",values:val(r=>r.rs_own)},{name:FA,color:"--s2",values:val(r=>r.fa_own)}]}],
    ["c-other",{title:"Rebroadcast targets per hour (dump978)",desc:"TIS-B and ADS-R targets sent by ground stations; PiAware doesn't forward these",fmt:nf,
      series:[{name:"dump978",color:"--s1",values:val(r=>r.rs_rebroadcast)}]}],
    ["c-pos",{title:"Track minutes reaching FlightAware",desc:"Share of aircraft-minutes with a dump978 position that also had a position sent to FlightAware",unit:"%",minTop:100,zoom:true,fmt:v=>v.toFixed(1)+"%",
      series:[{name:"track passed",color:"--s3",values:val(tmPassed)}]}],
    ["c-reports",{title:"Reports sent to FlightAware per hour",desc:"faup978's summary reports; FlightAware's stats count these under ADS-B UAT",fmt:nf,series:[{name:FA,color:"--s2",values:val(r=>r.fa_reports)}]}],
    ["c-passed",{title:"Ground station uplinks per hour (dump978)",desc:"Ground stations transmit all the time, so a drop here points to reception, not traffic",fmt:nf,series:[{name:"dump978",color:"--s1",values:val(r=>r.up_messages)}]}],
    ["c-yield",{title:"Aircraft messages needing error correction",desc:"Share of aircraft messages dump978 had to repair; a rise means weaker or noisier reception",unit:"%",fmt:v=>v.toFixed(1)+"%",
      series:[{name:"needing correction",color:"--s3",values:val(r=>r.rs_messages>0?100*r.rs_fec/r.rs_messages:null)}]}]],
  compare:[
    ["FlightAware"],
    ["Track minutes sent to FlightAware",r=>r.rs_track_min>0?r.track_min_matched:null],
    ["Own-UAT aircraft reported",r=>r.fa_own],
    ["Reports",r=>r.fa_reports],
    ["Position reports",r=>r.fa_reports_pos],
    ["dump978"],
    ["Own-UAT aircraft heard",r=>r.rs_own],
    ["Aircraft messages",r=>r.rs_messages],
    ["Ground station uplinks",r=>r.up_messages]],
  peerGroups:pair=>[pair("Aircraft to FA",r=>r.fa_aircraft,true),pair("Track min to FA",r=>r.track_min_matched||0,true),pair("Reports to FA",r=>r.fa_reports,true),pair("Uplinks",r=>r.up_messages,true)],
  peerCharts:pair=>[
    ["c-p1",{title:"Aircraft reported to FlightAware",desc:"Unique aircraft per hour in each site's 978 reports",fmt:nf,diff:"abs",series:pair(r=>r.fa_aircraft)}],
    ["c-p2",{title:"Track minutes sent to FlightAware",desc:"Aircraft-minutes per hour with a position each site sent to FlightAware",fmt:nf,diff:"abs",series:pair(r=>r.rs_track_min>0?r.track_min_matched:null)}],
    ["c-p3",{title:"Reports sent to FlightAware",desc:"faup978's summary reports per hour",fmt:nf,diff:"abs",series:pair(r=>r.fa_reports)}],
    ["c-p4",{title:"Position messages decoded (dump978)",desc:"UAT position messages per hour, own and rebroadcast",fmt:nf,diff:"abs",series:pair(r=>r.rs_positions)}],
    ["c-p5",{title:"UAT aircraft heard (dump978)",desc:"Aircraft sending their own UAT, per hour",fmt:nf,diff:"abs",series:pair(r=>r.rs_own)}],
    ["c-p6",{title:"Ground station uplinks",desc:"Uplinks each site decoded per hour; the same towers, so these should track closely",fmt:nf,diff:"pct",series:pair(r=>r.up_messages)}]],
 },
};

/* ---------- decoder settings, this site and the comparison site ---------- */
// A card per site (violet this site, orange the comparison site, as in the charts), from 1.0.40.
// The server sends each setting as a short text ("gain 19", "DX mode"); the page turns it into a
// label and a value, so a comparison site on an older fa-funnel shows the same way.
let DSKEY="";
const DSORDER=["Gain","Sensitivity gain","Sample rate","IQ FIR filter","Preamble filter","Max preamble filter","Non-CRC preamble filter","CPU target","Error correction (FEC)","Whitelist threshold","DX mode","Verbatim output","Packed samples","IF bandwidth","RSSI","Ignored DFs","Bias tee","Frequency","Timeout"];
function dsItem(t){
  let m;
  const pre=[["sensitivity gain ","Sensitivity gain"],["gain ","Gain"],["non-CRC preamble filter ","Non-CRC preamble filter"],
    ["max preamble filter ","Max preamble filter"],["preamble filter ","Preamble filter"],["CPU target ","CPU target"],
    ["whitelist ","Whitelist threshold"],["FEC ","Error correction (FEC)"],["RSSI ","RSSI"],["ignores DF ","Ignored DFs"],
    ["IF bandwidth ","IF bandwidth"],["timeout ","Timeout"]];
  for(const [p,label] of pre)if(t.startsWith(p))return[label,t.slice(p.length)];
  if((m=t.match(/^(\S+) MSPS in, (\S+) MHz out$/)))return["Sample rate",m[1]+" MSPS in → "+m[2]+" MHz out"];
  if(/^\S+ MSPS$/.test(t))return["Sample rate",t];
  if(/^\S+ MHz$/.test(t))return["Frequency",t];
  const on={"DX mode":"DX mode","verbatim":"Verbatim output","packed":"Packed samples","bias tee":"Bias tee"};
  if(on[t])return[on[t],"On"];
  if(t==="IQ FIR filter")return["IQ FIR filter","Built-in taps"];
  if(t==="FIR filter from a file")return["IQ FIR filter","Taps from a file"];
  if((m=t.match(/^(-\S+) (.+)$/)))return["Option "+m[1],m[2]];
  if(/^-\S+$/.test(t))return["Option "+t,"Set"];
  return[t,"Set"];
}
function upText(sec){
  if(!(sec>=0))return"";
  const mi=Math.floor(sec/60),hr=Math.floor(mi/60),dy=Math.floor(hr/24);
  return dy?"up "+dy+" d "+(hr%24)+" h":hr?"up "+hr+" h "+(mi%60)+" m":"up "+mi+" m";
}
function decSettings(){
  const el=$("decset");
  const own=BAND==="1090"?((LIVE&&LIVE.decoder&&LIVE.decoder.settings)||(DATA&&DATA.decoder_settings)||null):null;
  const peer=BAND==="1090"&&peerUrl()&&PEER&&!PEERERR?(PEER.decoder_settings||null):null;
  const key=JSON.stringify([BAND,own,peer,DATA&&DATA.site,PEER&&PEER.site,Math.floor(Date.now()/60000)]);
  if(key===DSKEY)return;DSKEY=key;
  if(!(own&&own.length)&&!(peer&&peer.length)){el.hidden=true;return;}
  el.hidden=false;
  const sum=$("decset-sum"),cards=$("decset-cards");
  sum.textContent="";cards.textContent="";
  sum.title="Read from the running decoder's command line, and for stream1090 from its device file; addresses, files and serial numbers are left out. A change that holds for a minute is recorded as an event and marked on the charts.";
  h("b",null,"Decoder settings",sum);
  const sites=[];
  if(own&&own.length)sites.push({nm:D().site,l:own,cls:"own",col:"--site"});
  if(peer&&peer.length)sites.push({nm:PEER.site,l:peer,cls:"peer",col:"--peer"});
  const keyEl=(col,parent)=>{const k=h("span","key",null,parent);k.style.background="var("+col+")";return k;};
  sites.forEach((st,i)=>{
    if(i)sum.appendChild(document.createTextNode(" · "));
    keyEl(st.col,sum);h("span","nm",st.nm,sum);
    sum.appendChild(document.createTextNode(" "+st.l.map(d=>d.name).join(" + ")));
  });
  // label -> value for each site; a label two decoders of one site share shows both values
  const maps=sites.map(st=>{const mp=new Map();st.l.forEach(d=>d.items.forEach(t=>{const [k,v]=dsItem(t);mp.set(k,mp.has(k)?mp.get(k)+" / "+v:v);}));return mp;});
  // with the same decoder on both sites, a setting only one of them has is a difference too
  const sameDec=sites.length===2&&sites[0].l.map(d=>d.name).join()===sites[1].l.map(d=>d.name).join();
  const rank=k=>{const r=DSORDER.indexOf(k);return r<0?DSORDER.length:r;};
  let anyDif=false;
  sites.forEach((st,i)=>{
    const card=h("div","dscard "+st.cls,null,cards),hd=h("div","hd",null,card);
    keyEl(st.col,hd);h("b",null,st.nm,hd);
    st.l.forEach(d=>h("span","pill",d.name,hd));
    const t0=Math.min(...st.l.map(d=>d.started>0?d.started:Infinity));
    if(isFinite(t0)){
      const u=h("span","up",upText(Date.now()/1000-t0),hd);
      u.title="How long "+st.l.map(d=>d.name).join(" + ")+" has been running: since "+new Date(t0*1000).toLocaleString()+". A restart of the decoder starts it again.";
    }
    const grid=h("div","kv",null,card),mp=maps[i],other=sites.length===2?maps[1-i]:null;
    [...mp.keys()].map((k,j)=>[k,j]).sort((a,b)=>rank(a[0])-rank(b[0])||a[1]-b[1]).forEach(([k])=>{
      const v=mp.get(k);
      h("div","k",k,grid);
      const cell=h("div","v",null,grid);
      const dif=!!other&&(other.has(k)?other.get(k)!==v:sameDec);
      const sp=h("span",dif?"dif":null,v,cell);
      if(dif){sp.title="Differs from the other site";anyDif=true;}
    });
    if(!mp.size)h("div","k","No settings read",grid);
  });
  $("decset-legend").hidden=!anyDif;
}
(function(){
  const el=$("decset");
  try{if(localStorage.getItem("fa-funnel-decset")==="open")el.open=true;}catch(e){}
  el.addEventListener("toggle",()=>{try{localStorage.setItem("fa-funnel-decset",el.open?"open":"closed");}catch(e){}});
})();

/* ---------- status chips ---------- */
let CHIPKEY="";
function chips(){
  const el=$("chips"),cfg=CFG[BAND],lv=L(),d=D();
  const st=(lv&&lv.status)||(d&&d.status)||{};
  const ml=BAND==="1090"&&DATA&&DATA.mlat?DATA.mlat:null,mlast=ml&&ml.latest&&Date.now()/1000-ml.latest.t<2400?ml.latest:null;
  const ab=BAND==="1090"&&LIVE&&LIVE.airspy?LIVE.airspy:null,stale=ab&&ab.age>180;
  const dec=BAND==="1090"&&LIVE&&LIVE.decoder?LIVE.decoder:null,pdec=BAND==="1090"&&PEER?PEER.decoder:null;
  const hc=BAND==="1090"?healthChip(LIVE&&LIVE.health):null;
  const key=JSON.stringify([BAND,st[cfg.src],st.faup,peerUrl(),PEER&&PEER.site,!!PEERERR,mlast&&mlast.peers,ml&&ml.error,ab&&ab.lost_buffers,stale,dec,pdec,hc]);
  if(key===CHIPKEY)return;CHIPKEY=key;el.textContent="";
  const chip=(ok,text,tip)=>{const c=h("span","chip "+(ok?"ok":"down"),null,el);h("span","ic",ok?"✓":"✕",c);c.appendChild(document.createTextNode(text));if(tip)c.title=tip;return c;};
  // which demodulator feeds readsb or dump1090-fa: airspy_adsb or stream1090 (nothing shown for others)
  if(dec&&dec.name)chip(true,"Decoder: "+dec.name,"The program feeding "+DEC+", as seen by fa-funnel. It records a switch as an event once the new decoder has run for a minute.");
  else if(dec&&dec.ever)chip(false,"Decoder: none running");
  chip(!!st[cfg.src],cfg.dec+(st[cfg.src]?" connected":" not connected"));
  chip(!!st.faup,cfg.faup+(st.faup?" copy running":" copy not running"));
  if(ml&&ml.error)chip(false,"MLAT sync: PiAware's log not readable");
  else if(mlast)chip(mlast.peers>0,mlast.peers>0?"MLAT synced with "+nf(mlast.peers)+" receivers":"MLAT not synchronized");
  if(ab)chip(!stale&&ab.lost_buffers===0,stale?"airspy_adsb stats not updating":"Airspy lost buffers: "+nf(ab.lost_buffers),
    "From airspy_adsb's stats file, updated about once a minute. Lost buffers mean the USB link or the CPU fell behind the Airspy, and samples were dropped.");
  if(hc)chip(hc[0],hc[1],"From the Airspy's own firmware counters (custom Airspy R2 firmware, read by airspy_stats). Lost or corrupted blocks are samples that never reached the decoder intact; see Airspy health below.");
  if(peerUrl()){if(PEER&&!PEERERR)chip(true,PEER.site+" reachable"+(pdec?" · decoder "+pdec:"")+(PEER.version===DATA.version?"":PEER.version?" · runs fa-funnel "+PEER.version:" · runs an older fa-funnel"));else if(PEERERR)chip(false,"comparison site unreachable");}
}

/* ---------- right now ---------- */
/* ---------- Airspy health (airspy_stats -j, custom firmware) ---------- */
function healthDev(hl){if(!hl||!hl.devices||!hl.devices.length)return null;return hl.devices.find(d=>d.online)||hl.devices[0];}
function healthStale(hl){return hl.age>Math.max(60,3*(hl.interval_s||10));}
function healthChip(hl){
  const d=healthDev(hl);if(!d)return null;
  if(healthStale(hl))return [false,"Airspy health: airspy_stats not updating"];
  if(!d.online)return [false,"Airspy off USB"+(d.offline_s!=null?" for "+durText(d.offline_s):"")];
  const iv=d.interval&&d.interval.counts;
  if(!iv)return [true,"Airspy firmware: connected"];
  const lost=iv.skipped+iv.overrun,hw=iv.fifo+iv.dma_errors,secs=Math.round(d.interval.seconds);
  if(hw)return [false,"Airspy hardware errors: "+nf(hw)+" in "+secs+" s"];
  if(iv.stall_restarts)return [false,"Airspy stream stalled: restarted "+nf(iv.stall_restarts)+" time"+(iv.stall_restarts===1?"":"s")+" in "+secs+" s"];
  if(lost&&!iv.stream_starts)return [false,"Airspy lost "+nf(lost)+" block"+(lost===1?"":"s")+" in "+secs+" s"];
  if(iv.stream_starts)return [true,"Airspy stream restarted"];
  return [true,"Airspy firmware: no lost samples"];
}
function durText(s){s=Math.max(0,Math.round(s));return s>=86400?Math.floor(s/86400)+"d "+Math.floor(s%86400/3600)+"h":s>=3600?Math.floor(s/3600)+"h "+two(Math.floor(s%3600/60))+"m":s>=60?Math.floor(s/60)+"m "+two(s%60)+"s":s+" s";}
/* the sensitivity the Airspy's own noise costs, with the noise level `a` dB above it */
/* the sensitivity the Airspy's own noise costs with the noise level `a` dB above the terminated
   level, for noise figure nf in dB; without nf, the most it can cost (all terminated noise the
   Airspy's). The page shows the range from the Airspy's specified 3.5 dB noise figure up. */
const SPEC_NF=3.5;
function costDb(a,nf){if(a==null||!(a>0))return null;const g=Math.pow(10,a/10);if(nf==null)return -10*Math.log10(1-1/g);const F=Math.pow(10,nf/10);return 10*Math.log10(F*g/(F*(g-1)+1));}
function costNum(c){return c<1?c.toFixed(2):c.toFixed(1);}
function costText(a){const hi=costDb(a);return hi==null?null:costNum(costDb(a,SPEC_NF))+"–"+costNum(hi)+" dB";}
function refApplies(ref,d){return !!ref&&ref.valid&&ref.dbfs!=null&&!ref.measuring&&(!ref.serial||!d.serial||ref.serial===d.serial);}
function refText(site,ref,hasRf){
  if(!ref)return hasRf?site+": no receiver reference yet. With a 50-ohm terminator to hand, run sudo fa-funnel --rf-reference measure there.":"";
  if(ref.measuring)return site+": measuring the receiver reference now, with a terminator in place of the antenna; RF levels stay out of the hours meanwhile.";
  const when=ref.time_utc?" on "+ref.time_utc.slice(0,10):"",at=[ref.gain,ref.rate_hz?(ref.rate_hz/1e6)+" MSPS":null,ref.decoder].filter(Boolean).join(", ");
  const how=ref.how==="measured"?"measured with a 50-ohm terminator":"entered by hand";
  if(!ref.valid)return site+": receiver reference "+ref.dbfs.toFixed(1)+" dBFS not in use: "+ref.why+". Measure again at the current settings: sudo fa-funnel --rf-reference measure.";
  return site+": the Airspy's own noise level is "+ref.dbfs.toFixed(1)+" dBFS, "+how+when+(at?" ("+at+")":"")+".";
}
function renderHealth(){
  const wrap=$("health-wrap");if(!DATA){wrap.hidden=true;return;}
  const mine=LIVE?LIVE.health:null,theirs=PEER?PEER.health:null;
  const myRef=LIVE?LIVE.rf_reference:null,theirRef=PEER?PEER.rf_reference:null;
  if(BAND!=="1090"||(!healthDev(mine)&&!healthDev(theirs))){wrap.hidden=true;return;}
  wrap.hidden=false;
  const rows=[],notes=[],refs=[];
  const add=(site,hl,ref)=>{
    if(!hl)return;const many=hl.devices.length>1,stale=healthStale(hl);
    for(const d of hl.devices){
      const who=site+(many?" ("+d.serial.slice(-4)+")":"");
      const bits=[who+": "+(d.online?(d.streaming?"streaming":"not streaming"):"off USB")];
      if(d.rate_hz)bits.push((d.rate_hz/1e6).toFixed(d.rate_hz%1e6?3:0)+" MSPS"+(d.packed?" packed":""));
      if(d.uptime_s!=null)bits.push("up "+durText(d.uptime_s));
      if(d.watchdog)bits.push("watchdog "+(d.watchdog.enabled?"on":"off")+", "+nf(d.watchdog.resets)+" reset"+(d.watchdog.resets===1?"":"s")+(d.watchdog.faults?", "+nf(d.watchdog.faults)+" fault"+(d.watchdog.faults===1?"":"s"):"")+(d.watchdog.stall_reset?", last one for a stalled stream":""));
      if(d.interval&&d.interval.m4_load_pct!=null)bits.push("main core "+Math.round(d.interval.m4_load_pct)+"% busy");
      if(d.interval&&d.interval.rf&&d.interval.rf.dc_codes!=null)bits.push("DC "+(d.interval.rf.dc_codes>=0?"+":"−")+Math.abs(d.interval.rf.dc_codes).toFixed(1)+" codes");
      if(stale)bits.push("not updated for "+durText(hl.age));
      notes.push(bits.join(", "));
      const rr=refApplies(ref,d)?ref:null;
      if(d.interval)rows.push({who:who,win:"last "+Math.round(d.interval.seconds)+" s",c:d.interval.counts,rf:d.interval.rf,ref:rr});
      rows.push({who:who,win:d.uptime_s!=null?"since it started ("+durText(d.uptime_s)+")":"since it started",c:d.device,rf:d.rf,ref:rr});
    }
    const t=refText(site,ref,hl.devices.some(d=>d.rf&&d.rf.floor_dbfs!=null));if(t)refs.push(t);
  };
  add(DATA.site,mine,myRef);if(PEER)add(PEER.site,theirs,theirRef);
  $("health-sites").textContent=notes.join(" · ");
  $("health-ref").textContent=refs.join(" · ");$("health-ref").hidden=!refs.length;
  const z=v=>v==null?"–":nf(v);
  table($("health"),"Site · window",[
    ["Sent","",r=>z(r.c.sent)],
    ["Lost","",r=>z(r.c.skipped)],
    ["Corrupted","",r=>z(r.c.overrun)],
    ["Late","",r=>z(r.c.late)],
    ["Hot","",r=>r.c.hot==null?"–":nf(r.c.hot)+(r.c.dma_blocks?" ("+(100*r.c.hot/r.c.dma_blocks).toFixed(r.c.hot&&r.c.hot*1e4<r.c.dma_blocks?4:2)+"%)":"")],
    ["Clip hi / lo","",r=>z(r.c.clip_hi)+" / "+z(r.c.clip_lo)],
    ["FIFO / DMA errors","",r=>z(r.c.fifo)+" / "+z(r.c.dma_errors)],
    ["Stream starts","",r=>z(r.c.stream_starts)],
    ["Stall restarts","",r=>z(r.c.stall_restarts)],
    ["Noise / busiest 1%, dBFS","",r=>r.rf&&r.rf.floor_dbfs!=null?r.rf.floor_dbfs.toFixed(1)+" / "+r.rf.top_dbfs.toFixed(1):"–"],
    ["Busiest 1% above noise","",r=>r.rf&&r.rf.floor_dbfs!=null&&r.rf.top_dbfs!=null?(r.rf.top_dbfs-r.rf.floor_dbfs).toFixed(1)+" dB":"–"],
    ["Noise above Airspy's own","",r=>!r.ref||!r.rf||r.rf.floor_dbfs==null?"–":(r.rf.floor_dbfs-r.ref.dbfs).toFixed(1)+" dB"],
    ["Airspy's cost, dB","",r=>{if(!r.ref||!r.rf||r.rf.floor_dbfs==null)return "–";const c=costText(r.rf.floor_dbfs-r.ref.dbfs);return c==null?"–":c.replace(" dB","");}]],
    rows,r=>r.who+" · "+r.win,"No counters yet");
}
function renderLive(){
  renderHealth();
  const lv=L(),cfg=CFG[BAND],el=$("live"),tb=$("feed");
  el.textContent="";tb.textContent="";
  if(!lv)return;
  const later=[];
  for(const c of cfg.live){
    const card=h("div","lcard",null,el);card.style.setProperty("--acc","var("+c.color+")");
    h("div","label",c.label,card);h("div","value",c.fmt(c.val?c.val(lv.rates):lv.rates[c.k]),card);
    later.push([h("div",null,null,card),lv.history.map(b=>c.val?c.val(b):b[c.k]),c.color]);
    h("div","note2",c.note,card).style.margin="4px 0 0";
  }
  for(const [box,v,col] of later)sparkline(box,v,col,box.clientWidth);
  const hr=h("tr",null,null,h("thead",null,null,tb));
  for(const t of ["Time (UTC)","Hex","Callsign","Altitude","Speed","Data"])h("th",null,t,hr);
  const body=h("tbody",null,null,tb);
  if(!lv.feed.length){const tr=h("tr",null,null,body);const td=h("td",null,BAND==="978"?"Waiting for next report…":"Waiting for the first report…",tr);td.colSpan=6;return;}
  const fresh=seenFeed.size>0;
  for(const f of lv.feed){
    const key=f.hex+"@"+f.t,tr=h("tr",fresh&&!seenFeed.has(key)?"fresh":null,null,body);seenFeed.add(key);
    h("td",null,hms(f.t),tr).dataset.v=String(f.t);h("td","mono",f.hex,tr);h("td","mono",f.ident||"–",tr);
    const alt=f.alt==null?"–":(isFinite(+f.alt)?NF.format(+f.alt)+" ft":f.alt);
    h("td",null,alt,tr).dataset.v=f.alt!=null&&isFinite(+f.alt)?String(+f.alt):f.alt==="ground"?"0":"";
    h("td",null,f.gs==null||!isFinite(+f.gs)?"–":Math.round(+f.gs)+" kt",tr);
    h("td",null,cfg.feedKind(f),tr);
  }
  if(seenFeed.size>2000)seenFeed.clear();
  sortable(tb);
}
function renderStations(){
  const wrap=$("stations-wrap");
  if(BAND!=="978"){wrap.hidden=true;return;}
  wrap.hidden=false;
  const tb=$("stations");tb.textContent="";
  const hr=h("tr",null,null,h("thead",null,null,tb));
  for(const t of ["Ground station","Distance","Uplinks per minute","Signal","Needing correction","Last heard"])h("th",null,t,hr);
  const body=h("tbody",null,null,tb),list=(STATIONS&&STATIONS.stations)||[];
  if(!list.length){const td=h("td",null,STATIONS?"No ground station uplinks in the last 10 minutes.":"Loading…",h("tr",null,null,body));td.colSpan=6;return;}
  for(const st of list){
    const tr=h("tr",null,null,body);
    h("td",null,st.name||"–",tr).dataset.v=String(list.indexOf(st)+1);   // numbered by distance; no positions shown
    h("td",null,st.nm==null?"–":st.nm===0?"under 5 nm":"about "+st.nm+" nm",tr).dataset.v=st.nm==null?"":String(st.nm);
    h("td",null,st.per_min_10.toFixed(1),tr);
    h("td",null,st.rssi==null?"–":st.rssi.toFixed(1)+" dBFS",tr).dataset.v=st.rssi==null?"":String(st.rssi);
    h("td",null,st.fec_pct.toFixed(0)+"%",tr);
    h("td",null,st.last<2?"just now":Math.round(st.last)+" s ago",tr).dataset.v=String(-st.last);
  }
  sortable(tb);mdButton("stations",()=>"Ground stations heard (last 10 minutes) · "+D().site);
}

/* ---------- today ---------- */
function renderFunnel(t){
  const el=$("funnel");el.textContent="";
  h("h3",null,"Where today's traffic goes",el);
  h("div","desc","Each row compares like with like. Bars are sized against the first step in their row.",el);
  CFG[BAND].funnel(el,t);
}
function renderTiles(t,lastRows){
  const el=$("tiles");el.textContent="";const vs=D().vs_yesterday,later=[];
  for(const c of CFG[BAND].tiles){
    const tile=h("div","tile",null,el);tile.style.setProperty("--acc","var("+c.color+")");
    h("div","label",c.label,tile);h("div","value",c.fmt(c.v(t)),tile);
    const d=h("div","delta",null,tile);
    if(vs){const a=c.v(vs.today),b=c.v(vs.yesterday);
      // a restart or outage before this hour leaves one side short, so the change would mislead
      if(vs.yesterday.partial||vs.today.partial)h("span","when",vs.yesterday.partial?"yesterday was partial by this hour, so no comparison":"today is partial, so no comparison",d);
      else if(c.pts&&c.n&&Math.min(c.n(vs.today)||0,c.n(vs.yesterday)||0)<20)h("span","when","too few to compare yet",d);
      else if(a!=null&&b!=null&&!c.pts&&Math.max(a,b)<20){   // a few aircraft: a percentage would exaggerate
        if(a===b)h("span","when","= same as yesterday",d);
        else{d.appendChild(document.createTextNode((a>b?"▲ ":"▼ ")+nf(Math.abs(a-b))));h("span","when"," vs yesterday",d);}}
      else if(a!=null&&b!=null&&(c.pts||b>0)){const diff=c.pts?a-b:100*(a-b)/b;const arrow=Math.abs(diff)<0.05?"= ":diff>0?"▲ ":"▼ ";
        d.appendChild(document.createTextNode(arrow+Math.abs(diff).toFixed(1)+(c.pts?" pts":"%")));h("span","when"," vs yesterday",d);}
      else h("span","when","no comparison yet",d);}
    else h("span","when","vs yesterday: after a full day",d);
    later.push([h("div",null,null,tile),lastRows.map(r=>r?c.v(r):null),c.color]);
    h("div","note",c.note(t),tile);
  }
  for(const [box,v,col] of later)sparkline(box,v,col,box.clientWidth);
  $("today-note").textContent="FlightAware's daily stats use UTC days, so these line up with its stats page. "+
    (vs?"Changes compare with yesterday up to the same hour ("+two(utc(vs.at).getUTCHours())+":00 UTC)"+(vs.today.partial||vs.yesterday.partial?"; one of the two days is partial.":"."):"Changes against yesterday appear once fa-funnel has run for a full day.")+
    " The trendlines show the last 24 hours.";
}

/* ---------- tables ---------- */
function table(el,first,cols,rows,label,empty,rowCls,opts){
  el.textContent="";
  const hr=h("tr",null,null,h("thead",null,null,el));h("th",null,first,hr);for(const c of cols)h("th",c[1],c[0],hr);
  const tb=h("tbody",null,null,el);
  if(!rows.length){const tr=h("tr",null,null,tb);const td=h("td",null,empty||"No data yet",tr);td.colSpan=cols.length+1;return;}
  rows.forEach((r,idx)=>{const live=r.live===true,tr=h("tr",rowCls?rowCls(r):r.partial&&!live?"partial":null,null,tb);
    if(live||r.total)tr.classList.add("pin");
    const lc=h("td",null,label(r)+(r.partial&&!live?" (partial)":""),tr);lc.dataset.v=String(rows.length-idx);
    for(const c of cols)h("td",c[3]||null,c[2](r),tr);});
  sortable(el,opts);
}
/* ---------- sortable tables ----------
   Click a heading to sort by it (numbers high first, text A to Z), again to reverse,
   a third time for the normal order. The day, hour and notes tables start sorted most recent
   first, and a click on that column flips them. Rows marked "pin" (Today, All) stay put,
   and every other visible row is shaded.
   The choice is kept per table and band, so the minute-by-minute refresh keeps it. */
const SORTS={};
function sortVal(td){
  if(!td)return null;
  if(td.dataset.v!==undefined)return td.dataset.v===""?null:+td.dataset.v;
  const t=td.textContent.trim();
  if(t===""||t==="–")return null;
  const m=t.replace(/,/g,"").replace(/−/g,"-").match(/^([+-]?\d*\.?\d+)\s*(%|[a-zA-Z]{1,4})?$/);
  return m?+m[1]:t.toLowerCase();
}
function sortable(el,opts){
  opts=opts||{};
  const thead=el.tHead,body=el.tBodies[0];if(!thead||!body)return;
  const key=el.id+":"+BAND,ths=[...thead.rows[thead.rows.length-1].cells];
  const data=[...body.rows].filter(r=>r.cells.length===ths.length);
  if(data.length<2&&!opts.limit)return;
  const first=data.findIndex(r=>!r.classList.contains("pin"));
  const top=first<0?data:data.slice(0,first),rest=first<0?[]:data.slice(first);
  let last=rest.length;while(last>0&&rest[last-1].classList.contains("pin"))last--;
  const mid=rest.slice(0,last),bottom=rest.slice(last);
  // a table may start sorted (opts.def: {label, dir}); a third click comes back to that
  const di=opts.def?ths.findIndex(th=>th.textContent===opts.def.label):-1,def=di>=0?{col:di,dir:opts.def.dir||1}:null;
  function apply(){
    const st=SORTS[key]&&SORTS[key].col<ths.length?SORTS[key]:def;let rows=mid,asc=false;
    if(st){
      const vals=new Map(mid.map(r=>[r,sortVal(r.cells[st.col])]));
      const numeric=[...vals.values()].every(v=>v==null||typeof v==="number");
      asc=numeric?st.dir===2:st.dir===1;
      rows=mid.slice().sort((a,b)=>{const x=vals.get(a),y=vals.get(b);if(x==null||y==null)return x==null&&y==null?0:x==null?1:-1;
        const c=numeric?x-y:String(x).localeCompare(String(y),undefined,{numeric:true});return asc?c:-c;});
    }
    let n=0;
    for(const r of [...top,...rows,...bottom]){body.appendChild(r);if(opts.limit)r.hidden=!r.classList.contains("pin")&&n++>=opts.limit;}
    let k=0;for(const r of [...top,...rows,...bottom])if(!r.hidden)r.classList.toggle("alt",k++%2===1);   // every other row shaded
    ths.forEach((th,i)=>{const on=st&&st.col===i;th.setAttribute("aria-sort",on?(asc?"ascending":"descending"):"none");
      const a=th.querySelector(".arr");if(a)a.textContent=on?"\u00a0"+(asc?"▲":"▼"):"";});   // no-break space: the arrow wraps with the last word
  }
  if(data.length>=2)ths.forEach((th,i)=>{
    const label=th.textContent;th.textContent="";
    const b=h("button","sorter",null,th);b.type="button";h("span","lbl",label,b);h("span","arr","",b);
    b.title="Sort by "+label;
    b.addEventListener("click",()=>{const st=SORTS[key]||def;
      if(st&&st.col===i){if(st.dir===1)SORTS[key]={col:i,dir:2};else delete SORTS[key];}else SORTS[key]={col:i,dir:1};apply();});
  });
  apply();
}
function diffPct(a,b){if(!(b>0))return "–";const x=100*(a-b)/b;return Math.abs(x)<0.05?"0.0%":(x>=0?"+":"−")+Math.abs(x).toFixed(1)+"%";}
function renderPeerDaily(){
  const wrap=$("peer-daily-wrap"),d=D(),p=PD();
  if(!p){wrap.hidden=true;return;}
  wrap.hidden=false;
  const A=d.site,B=p.site;
  $("peer-daily-title").textContent=A+" compared with "+B+(BAND==="978"?" (978 MHz)":"");
  const cell=v=>v==null?"–":nf(v);
  const pair=(name,f,diff,text)=>({name:name,cols:[[A,"t-site",q=>text?(f(q.a)||"–"):cell(f(q.a))],[B,"t-peer",q=>text?(f(q.b)||"–"):cell(f(q.b))]].concat(diff?[["Diff","",q=>q.partial||f(q.a)==null||f(q.b)==null?"–":diffPct(f(q.a),f(q.b))]]:[])});
  const groups=CFG[BAND].peerGroups(pair);
  const pb=new Map(p.daily.map(r=>[r.start_epoch,r]));
  const rows=[{a:d.today,b:p.today,live:true,partial:!!(d.today_partial||p.today_partial)}];
  for(const r of d.daily.slice().reverse()){const q=pb.get(r.start_epoch);if(q)rows.push({a:r,b:q,partial:r.partial||q.partial,start:r.start_epoch});}
  const el=$("peer-daily");el.textContent="";
  const th=h("thead",null,null,el),g=h("tr",null,null,th),hr=h("tr",null,null,th);
  h("th",null,"",g);h("th",null,"Day (UTC)",hr);
  for(const gr of groups){const c=h("th","grp",gr.name,g);c.colSpan=gr.cols.length;for(const col of gr.cols)h("th",col[1],col[0],hr);}
  const tb=h("tbody",null,null,el);
  rows.forEach((q,idx)=>{const tr=h("tr",q.partial?"partial":null,null,tb);if(q.live)tr.classList.add("pin");
    const lc=h("td",null,q.live?(q.partial?"Today (so far, partial)":"Today (so far)"):dayLabel(q.start)+(q.partial?" (partial)":""),tr);lc.dataset.v=String(rows.length-idx);
    for(const gr of groups)gr.cols.forEach((col,i)=>{h("td",i===0?"gstart":null,col[2](q),tr);});});
  sortable(el,{def:{label:"Day (UTC)",dir:1}});
}

/* ---------- compare periods ---------- */
// Days are picked as Baseline or Test. With a comparison site, each measure's gap between the
// sites in the test days is set against the same gap in the baseline days, so traffic and the
// small standing differences between the boxes drop out. Without one it is a plain change per day.
let CMP={};
try{CMP=JSON.parse(localStorage.getItem("fa-funnel-compare")||"{}")||{};}catch(e){CMP={};}
function saveCmp(){try{localStorage.setItem("fa-funnel-compare",JSON.stringify(CMP));}catch(e){}}
function decShort(d){return d?d.split(", ").map(x=>x==="airspy_adsb"?"airspy":x).join("+"):"";}
function signedPct(x){return x==null||!isFinite(x)?"–":Math.abs(x)<0.05?"0.0%":(x>=0?"+":"−")+Math.abs(x).toFixed(1)+"%";}
function cmpDays(){
  const d=D(),p=PD(),pb=p?new Map(p.daily.map(r=>[r.start_epoch,r])):null;
  return d.daily.filter(r=>!r.partial&&(!pb||(pb.get(r.start_epoch)&&!pb.get(r.start_epoch).partial)))
    .map(r=>({t:r.start_epoch,a:r,b:pb?pb.get(r.start_epoch):null})).reverse().slice(0,31);
}
function cmpByDecoder(days,peer){
  const plain=x=>x&&x.indexOf(",")<0;               // a day that ran one decoder all day
  const ok=days.filter(x=>plain(x.a.decoder)&&(!peer||plain(x.b.decoder)));
  if(peer)return {base:ok.filter(x=>x.a.decoder===x.b.decoder).map(x=>x.t),test:ok.filter(x=>x.a.decoder!==x.b.decoder).map(x=>x.t)};
  const n={};for(const x of ok)n[x.a.decoder]=(n[x.a.decoder]||0)+1;
  const most=Object.keys(n).sort((u,v)=>n[v]-n[u])[0];
  return {base:ok.filter(x=>x.a.decoder===most).map(x=>x.t),test:ok.filter(x=>x.a.decoder!==most).map(x=>x.t)};
}
function cmpSummary(st){
  const list=ts=>ts.slice().sort((a,b)=>a-b).map(t=>shortDay(t)).join(", ");
  return "Baseline: "+(st.base.length?list(st.base):"none")+" · Test: "+(st.test.length?list(st.test):"none");
}
function renderCompare(){
  const wrap=$("compare-wrap"),d=D(),p=PD(),cfg=CFG[BAND];
  if(!cfg.compare||!d.daily){wrap.hidden=true;return;}
  wrap.hidden=false;
  const A=d.site,B=p?p.site:null,days=cmpDays(),byT=new Map(days.map(x=>[x.t,x]));
  const st=CMP[BAND]||(CMP[BAND]={base:[],test:[]});
  st.base=st.base.filter(t=>byT.has(t));st.test=st.test.filter(t=>byT.has(t)&&st.base.indexOf(t)<0);
  $("compare-note").textContent=(p?"Pick baseline days, when both sites ran as usual, and test days, when one site ran something different. For each measure, "+A+"'s gap to "+B+" in the test days is set against the same gap in the baseline days, so traffic and the small standing differences between the two boxes drop out of the Effect column."
    :"Pick baseline days and test days. Without a comparison site this is a plain before-and-after per day, so changes in traffic show up in it too.")
    +" Click a day once for Baseline, again for Test, and again to leave it out. Only complete days are offered.";
  const box=$("compare-days");box.textContent="";
  const bar=h("div","cmpbar",null,box);
  const auto=cmpByDecoder(days,!!p),canAuto=auto.base.length&&auto.test.length;
  const btn=(label,fn,dis,tip)=>{const b=h("button","btn",label,bar);b.type="button";b.disabled=!!dis;if(tip)b.title=tip;
    b.addEventListener("click",()=>{fn();saveCmp();renderCompare();});return b;};
  if(BAND==="1090")btn("Pick by decoder",()=>{st.base=auto.base.slice();st.test=auto.test.slice();},!canAuto,
    canAuto?(p?"Baseline: days both sites ran the same decoder · Test: days they differed":"Baseline: days on the usual decoder · Test: days on another")
    :(p?"Needs complete days when both sites ran the same decoder and days when they differed; the decoder is recorded from fa-funnel 1.0.15"
       :"Needs complete days on two different decoders; the decoder is recorded from fa-funnel 1.0.15"));
  btn("Clear",()=>{st.base=[];st.test=[];},!st.base.length&&!st.test.length);
  const chipsEl=h("div","daychips",null,box);
  if(!days.length)h("span","note2",p?"No day yet that both sites recorded in full.":"No complete day recorded yet.",chipsEl);
  for(const x of days){
    const role=st.base.indexOf(x.t)>=0?"base":st.test.indexOf(x.t)>=0?"test":"";
    const b=h("button","daychip"+(role?" "+role:""),null,chipsEl);b.type="button";
    b.appendChild(document.createTextNode(dayLabel(x.t)));
    if(role)h("span","tag",role==="base"?"Baseline":"Test",b);
    const dec=decShort(x.a.decoder)+(p&&(x.a.decoder||x.b.decoder)?" / "+decShort(x.b.decoder):"");
    if(x.a.decoder||(p&&x.b.decoder))h("small",null,dec,b);
    b.setAttribute("aria-label",dayLabel(x.t)+(role?", "+(role==="base"?"baseline":"test"):", not picked"));
    b.title=p?A+": "+(x.a.decoder||"decoder not recorded")+" · "+B+": "+(x.b.decoder||"decoder not recorded"):(x.a.decoder||"decoder not recorded");
    b.addEventListener("click",()=>{
      if(role==="")st.base.push(x.t);
      else if(role==="base"){st.base=st.base.filter(t=>t!==x.t);st.test.push(x.t);}
      else st.test=st.test.filter(t=>t!==x.t);
      saveCmp();renderCompare();});
  }
  $("compare-pick").textContent=cmpSummary(st);
  const el=$("compare");el.textContent="";$("compare-foot").textContent="";
  if(!st.base.length||!st.test.length){const tr=h("tr",null,null,h("tbody",null,null,el));const c=h("td","empty","Pick at least one baseline day and one test day.",tr);return;}
  // daily sums; null when a picked day lacks the measure on either side
  const sum=(ts,side,f)=>{let s=0;for(const t of ts){const r=byT.get(t)[side];const v=r?f(r):null;if(v==null)return null;s+=v;}return s;};
  // MLAT: average of the hourly figures over the picked days' hours (hours both sites have, with a comparison site)
  const own=new Map(((DATA.mlat&&DATA.mlat.hourly)||[]).map(x=>[x.start_epoch,x]));
  const peerM=p&&PEER.mlat&&PEER.mlat.hourly?new Map(PEER.mlat.hourly.map(x=>[x.start_epoch,x])):null;
  const mavg=(ts,key)=>{let a=0,b=0,n=0;for(const t of ts)for(let k=0;k<d.day_len;k+=d.period){const x=own.get(t+k),y=peerM?peerM.get(t+k):null;
      if(!x||x[key]==null||(p&&(!y||y[key]==null)))continue;a+=x[key];if(y)b+=y[key];n++;}return n?{a:a/n,b:p?b/n:null}:null;};
  const nb=st.base.length,nt=st.test.length,missing=[false];
  const thead=h("thead",null,null,el),hr=h("tr",null,null,thead);
  const cols=p?["Measure","Baseline: "+A+" vs "+B,"Test: "+A+" vs "+B,"Effect",A+" per test day",B+" per test day"]
    :["Measure","Baseline per day","Test per day","Change"];
  cols.forEach((c,i)=>h("th",i===0?"left":i===3?"t-ratio":null,c,hr));
  const tb=h("tbody",null,null,el);
  let group=null;                              // a heading row goes in only once its group has a row
  for(const m of cfg.compare){
    if(m.length===1){group=m[0];continue;}
    if(m[2]&&BAND!=="1090")continue;
    let ba,bb,ta,tbv,isAvg=false;
    if(m[2]){const x=mavg(st.base,m[2]),y=mavg(st.test,m[2]);if(!x||!y)continue;isAvg=true;
      ba=x.a;bb=x.b;ta=y.a;tbv=y.b;}
    else{ba=sum(st.base,"a",m[1]);ta=sum(st.test,"a",m[1]);if(p){bb=sum(st.base,"b",m[1]);tbv=sum(st.test,"b",m[1]);}}
    if(group){const g=h("tr","grp",null,tb);const c=h("td","left",group,g);c.colSpan=cols.length;group=null;}
    const tr=h("tr",null,null,tb);h("td","left",m[0],tr);
    const fmtv=v=>v==null?"–":isAvg?v.toFixed(1):nf(Math.round(v));
    if(p){
      const gb=ba!=null&&bb>0?100*(ba/bb-1):null,gt=ta!=null&&tbv>0?100*(ta/tbv-1):null;
      const eff=gb!=null&&gt!=null?100*((1+gt/100)/(1+gb/100)-1):null;
      if(eff==null)missing[0]=true;
      h("td",null,signedPct(gb),tr);h("td",null,signedPct(gt),tr);h("td","effect",signedPct(eff),tr);
      h("td",null,ta==null?"–":fmtv(isAvg?ta:ta/nt),tr);h("td",null,tbv==null?"–":fmtv(isAvg?tbv:tbv/nt),tr);
    }else{
      const pb_=ba==null?null:isAvg?ba:ba/nb,pt=ta==null?null:isAvg?ta:ta/nt;
      if(pb_==null||pt==null)missing[0]=true;
      h("td",null,fmtv(pb_),tr);h("td",null,fmtv(pt),tr);h("td","effect",pb_>0&&pt!=null?signedPct(100*(pt/pb_-1)):"–",tr);
    }
  }
  $("compare-foot").textContent=(p?"Effect = (1 + test gap) ÷ (1 + baseline gap) − 1: how much "+A+" moved against "+B+" between the two periods. ":"")
    +"Sums cover whole UTC days; MLAT rows average the hourly readings."+(missing[0]?" A dash means the figure wasn't recorded on every picked day: counts by type start with fa-funnel 1.0.3, and the ADS-B and no-position aircraft split with 1.0.15.":"");
}

/* ---------- copy a table as Markdown ---------- */
function tableMarkdown(el,title){
  const clean=t=>t.replace(/[\u00a0\s]+/g," ").replace(/\s*[▲▼]\s*$/,"").trim().replace(/\|/g,"\\|");
  const heads=[...el.querySelectorAll("thead tr")];
  let cols=[];
  if(heads.length){
    const leaf=[...heads[heads.length-1].cells].map(c=>clean(c.textContent));
    if(heads.length>1){const grp=[];for(const c of heads[0].cells)for(let k=0;k<(c.colSpan||1);k++)grp.push(clean(c.textContent));
      cols=leaf.map((l,i)=>grp[i]&&i>0?grp[i]+" · "+l:l);}
    else cols=leaf;
  }
  const rows=[...el.querySelectorAll("tbody tr")].filter(r=>!r.hidden).map(r=>{
    const cells=[...r.cells];
    if(cells.length===1&&cols.length>1)return ["**"+clean(cells[0].textContent)+"**"].concat(cols.slice(1).map(()=>""));
    return cells.map(c=>clean(c.textContent));});
  if(!cols.length&&rows.length)cols=rows[0].map(()=>"");
  const line=a=>"| "+a.join(" | ")+" |";
  const out=["**"+title+"**",""];
  out.push(line(cols),"|"+cols.map((c,i)=>i===0?" --- ":" ---: ").join("|")+"|");
  for(const r of rows)out.push(line(r));
  out.push("","_fa-funnel "+(DATA.version||"")+" · "+D().site+" · "+stamp(Date.now()/1000)+" UTC_");
  return out.join("\n");
}
async function copyText(text){
  if(navigator.clipboard&&window.isSecureContext){try{await navigator.clipboard.writeText(text);return true;}catch(e){}}
  const ta=document.createElement("textarea");ta.value=text;ta.setAttribute("readonly","");ta.style.position="fixed";ta.style.top="0";ta.style.opacity="0";
  document.body.appendChild(ta);ta.select();let ok=false;try{ok=document.execCommand("copy");}catch(e){}ta.remove();return ok;
}
function mdButton(id,titleFn){
  const el=$(id);if(!el)return;
  const wrap=el.closest(".tablewrap")||el;
  let bar=wrap.nextElementSibling;
  if(!bar||!bar.classList.contains("mdbar")||bar.dataset.for!==id){bar=document.createElement("div");bar.className="mdbar";bar.dataset.for=id;wrap.after(bar);}
  if(bar.classList.contains("open"))return;      // leave an open text box alone across refreshes
  bar.textContent="";
  const b=h("button","btn","Copy as Markdown",bar);b.type="button";b.title="Copies this table as a Markdown table, ready to paste into a forum post";
  b.addEventListener("click",async()=>{
    const text=tableMarkdown(el,titleFn());
    if(await copyText(text)){b.textContent="Copied";setTimeout(()=>{b.textContent="Copy as Markdown";},2000);return;}
    bar.textContent="";bar.classList.add("open");             // no clipboard here: show the text to copy by hand
    const ta=h("textarea",null,null,bar);ta.value=text;ta.readOnly=true;ta.setAttribute("aria-label","Markdown for this table");ta.focus();ta.select();
    const c=h("button","btn","Close",bar);c.type="button";c.addEventListener("click",()=>{bar.classList.remove("open");mdButton(id,titleFn);});
  });
}
function mdButtons(){
  const d=D(),site=d.site;
  mdButton("daily",()=>"By day (UTC) · "+site);
  mdButton("dftable",()=>"Messages by type today (UTC, so far) · "+site);
  mdButton("peer-daily",()=>$("peer-daily-title").textContent);
  mdButton("compare",()=>"Compare periods · "+cmpSummary(CMP[BAND]||{base:[],test:[]}));
  mdButton("hourly",()=>"Hourly table · "+site+" · "+rangeLabel());
  mdButton("notes",()=>"Notes and Eventlog · "+site);
  mdButton("stations",()=>"Ground stations heard (last 10 minutes) · "+site);
}

/* ---------- heatmap ---------- */
function renderHeat(into){
  const card=into||$("heat");card.textContent="";
  const heats=CFG[BAND].heats,metric=heats.find(x=>x.k===HEAT)||heats[0],DD=D();
  h("h3",null,metric.label+" by hour of day (UTC)",card);
  sharable(card,el=>renderHeat(el),()=>({when:"Last 7 days ("+dayLabel(DD.today.start_epoch-6*DD.day_len)+" – "+dayLabel(DD.today.start_epoch)+") · one cell per UTC hour, complete hours only",notes:[]}));
  const seg=h("div","seg",null,card);seg.setAttribute("role","group");seg.setAttribute("aria-label","Heatmap measure");
  for(const x of heats){const b=h("button",null,x.label,seg);b.type="button";b.setAttribute("aria-pressed",String(x===metric));b.addEventListener("click",()=>{HEAT=x.k;renderHeat();});}
  const P=DD.period,DL=DD.day_len;
  if(P!==3600){h("div","empty","The daily rhythm needs hourly periods.",card);return;}
  const today=DD.today.start_epoch,days=[];for(let k=6;k>=0;k--)days.push(today-k*DL);
  const by=new Map(DD.hourly.filter(r=>!r.partial).map(r=>[r.start_epoch,r]));
  const cells=[];let lo=Infinity,hi=-Infinity;
  days.forEach((d,ri)=>{for(let c=0;c<24;c++){const r=by.get(d+c*3600);const v=r?metric.v(r):null;cells.push({ri,c,t:d+c*3600,v});if(v!=null){lo=Math.min(lo,v);hi=Math.max(hi,v);}}});
  if(hi===-Infinity){h("div","empty","No complete hours yet.",card);return;}
  const bin=v=>hi===lo?4:1+Math.min(6,Math.floor(7*(v-lo)/(hi-lo+1e-9)));
  const W=Math.max(360,card.clientWidth-32),Lw=96,cw=(W-Lw)/24,chh=24,gap=2,Ht=20+7*chh;
  const svg=s("svg",{viewBox:"0 0 "+W+" "+Ht,width:W,height:Ht,tabindex:0,role:"img","aria-label":metric.label+" by hour for the last 7 days. Use the arrow keys to read each hour."},card);
  clickToShare(card,svg);
  for(let c=0;c<24;c+=3){const t=s("text",{x:Lw+c*cw+cw/2,y:12,"text-anchor":"middle","font-size":11,fill:"var(--ink2)"},svg);t.textContent=two(c);}
  days.forEach((d,ri)=>{const t=s("text",{x:0,y:20+ri*chh+chh/2+4,"font-size":12,fill:"var(--ink2)"},svg);t.textContent=dayLabel(d);});
  cells.forEach(cl=>s("rect",{x:Lw+cl.c*cw+gap/2,y:20+cl.ri*chh+gap/2,width:cw-gap,height:chh-gap,rx:3,fill:cl.v==null?"none":"var(--r"+bin(cl.v)+")",stroke:cl.v==null?"var(--grid)":"none","stroke-width":1},svg));
  const ring=s("rect",{width:cw-gap,height:chh-gap,rx:3,fill:"none",stroke:"var(--ink)","stroke-width":2,visibility:"hidden"},svg);
  s("rect",{x:Lw,y:20,width:24*cw,height:7*chh,fill:"transparent","pointer-events":"all"},svg);
  const tip=h("div","tip",null,card);let cur=-1;
  function show(i){if(i<0||i>=cells.length)return;cur=i;const cl=cells[i];
    ring.setAttribute("x",Lw+cl.c*cw+gap/2);ring.setAttribute("y",20+cl.ri*chh+gap/2);ring.setAttribute("visibility","visible");
    tip.textContent="";h("div","t",hourRange(cl.t,3600),tip);h("div","v",cl.v==null?"no complete data":metric.fmt(cl.v),tip);tip.style.display="block";
    const sb=svg.getBoundingClientRect(),cb=card.getBoundingClientRect(),sc=sb.width/W;let left=sb.left-cb.left+(Lw+(cl.c+1)*cw)*sc+8;const tw=tip.offsetWidth;if(left+tw>cb.width-4)left=sb.left-cb.left+(Lw+cl.c*cw)*sc-tw-8;
    tip.style.left=Math.max(4,left)+"px";tip.style.top=(sb.top-cb.top+(20+cl.ri*chh+chh)*sc+4)+"px";}
  function hide(){cur=-1;ring.setAttribute("visibility","hidden");tip.style.display="none";}
  svg.addEventListener("pointermove",e=>{const r=svg.getBoundingClientRect();const px=(e.clientX-r.left)*W/r.width,py=(e.clientY-r.top)*Ht/r.height;const c=Math.floor((px-Lw)/cw),ri=Math.floor((py-20)/chh);if(c<0||c>23||ri<0||ri>6){hide();return;}show(ri*24+c);});
  svg.addEventListener("pointerleave",hide);svg.addEventListener("focus",()=>show(cur>=0?cur:cells.length-1));svg.addEventListener("blur",hide);
  svg.addEventListener("keydown",e=>{const c=cur<0?cells.length-1:cur;const mv={ArrowLeft:-1,ArrowRight:1,ArrowUp:-24,ArrowDown:24}[e.key];if(mv){show(Math.max(0,Math.min(cells.length-1,c+mv)));e.preventDefault();}else if(e.key==="Escape")hide();});
  const lg=h("div","hlegend",null,card);h("span",null,metric.pc?lo.toFixed(1)+"%":nf(Math.round(lo)),lg);
  for(let b=1;b<=7;b++){const sw=h("span","sw",null,lg);sw.style.background="var(--r"+b+")";}
  h("span",null,metric.pc?hi.toFixed(1)+"%":nf(Math.round(hi)),lg);
}

/* ---------- messages by type (1090) ---------- */
const DFS=[["all","All types","every Mode S message"],[0,"DF0","short air-to-air (ACAS) reply"],[4,"DF4","altitude reply"],[5,"DF5","identity (squawk) reply"],
  [11,"DF11","all-call reply"],[16,"DF16","long air-to-air (ACAS) reply"],[17,"DF17","ADS-B"],[18,"DF18","ADSB w/o transponder, TIS-B & ADS-R"],
  [19,"DF19","military extended squitter"],[20,"DF20","Comm-B altitude reply"],[21,"DF21","Comm-B identity reply"],["other","Other","any other type"]];
const DFKEYS=DFS.filter(d=>d[0]!=="all").map(d=>d[0]);
function dfv(r,d,unv){
  if(!r||r.rs_df0==null)return null;             // hour recorded before fa-funnel 1.0.3
  if(d==="all"){let n=0;for(const k of DFKEYS)n+=r["rs_df"+(k==="other"?"_other":k)+(unv?"_unv":"")]||0;return n;}
  const v=r["rs_df"+(d==="other"?"_other":d)+(unv?"_unv":"")];return v==null?null:v;
}
// From 1.0.15: an aircraft is ADS-B once a report carried its position (FlightAware's stats page
// shows nearly the same count), and has no position if none did; FlightAware's Other is lower than
// that (1.0.19 records why). Rows recorded earlier only have the old split (any ADS-B data).
function faAdsb(r){return r.fa_aircraft_pos!=null?r.fa_aircraft_pos:r.fa_adsb;}
function faOther(r){return r.fa_aircraft_pos!=null?r.fa_aircraft-r.fa_aircraft_pos:r.fa_other;}
function faNoPos(r){return r.fa_reports==null||r.fa_reports_pos==null?null:r.fa_reports-r.fa_reports_pos;}
// verified: messages the decoder tied to a confirmed aircraft (all minus unverified); null before 1.0.3
function vmsg(r,d){if(d==null)d="all";const a=dfv(r,d,false),u=dfv(r,d,true);return a==null||u==null?null:a-u;}
function dfInfo(){return DFS.find(d=>d[0]===DFSEL)||DFS[0];}
function dfPicker(card){
  const seg=h("div","seg dfseg",null,card);seg.setAttribute("role","group");seg.setAttribute("aria-label","Message type");
  for(const d of DFS){const b=h("button",null,d[1],seg);b.type="button";b.title=d[2];b.setAttribute("aria-pressed",String(d[0]===DFSEL));
    b.addEventListener("click",()=>{DFSEL=d[0];renderDf();const again=card.querySelector(".dfseg button[aria-pressed=true]");if(again)again.focus();});}
}
function renderDfTable(){
  const wrap=$("df-wrap");
  if(BAND!=="1090"){wrap.hidden=true;return;}
  const t=D().today;wrap.hidden=false;
  const p=PD(),pt=p&&p.today&&p.today.rs_df0!=null?p.today:null,A=D().site;
  const note=$("df-note");note.textContent="Every Mode S message starts with its type, its downlink format (DF). Unverified messages couldn't be tied to a confirmed aircraft: replies from no aircraft heard recently, all-call replies that failed their checksum, or addresses heard only once. Nearly all are noise. Verified messages are the rest, and they are what to compare between sites or decoders: unverified counts swing with noise from day to day.";
  if(D().today_df_partial)note.textContent+=" Counting by type started partway through today, when fa-funnel 1.0.3 was installed, so these cover less of the day than the other numbers.";
  if(p&&!pt)note.textContent+=" "+p.site+" doesn't count messages by type yet (it needs fa-funnel 1.0.3).";
  if(t.rs_df0==null){table($("dftable"),"Type",[],[],null,"No messages counted by type yet");return;}
  const tot=dfv(t,"all",false),ptot=pt?dfv(pt,"all",false):null;
  const rows=DFS.filter(d=>d[0]!=="all").map(d=>({d:d,n:dfv(t,d[0],false),u:dfv(t,d[0],true),pn:pt?dfv(pt,d[0],false):null,pu:pt?dfv(pt,d[0],true):null}))
    .filter(r=>r.d[0]!=="other"||r.n>0||(r.pn||0)>0);
  rows.push({d:DFS[0],n:tot,u:dfv(t,"all",true),pn:ptot,pu:pt?dfv(pt,"all",true):null,total:true});
  const pc=(a,b)=>b>0?(100*a/b).toFixed(1)+"%":"–";
  const cols=[["What it is","left",r=>r.d[2],"left nowrap"],["Messages","",r=>nf(r.n)],["Share","",r=>pc(r.n,tot)],["Unverified","",r=>nf(r.u)],["Unverified share","",r=>pc(r.u,r.n)],["Verified","",r=>nf(r.n-r.u)]];
  // between sites, compare verified messages: unverified ones are mostly noise and swing on their own
  if(pt)cols.push([p.site+" verified","",r=>r.pn==null?"–":nf(r.pn-r.pu)],[p.site+" unverified share","",r=>r.pn==null?"–":pc(r.pu,r.pn)],["Verified, "+A+" vs "+p.site,"",r=>r.pn==null?"–":diffPct(r.n-r.u,r.pn-r.pu)]);
  table($("dftable"),"Type",cols,rows,r=>r.total?"All":r.d[1],null,r=>r.total?"total":null,{def:{label:"Share",dir:1}});
}
function renderDf(){
  const c1=$("c-df"),c2=$("c-pdf");
  if(BAND!=="1090"||!LASTBASE){c1.hidden=true;c2.hidden=true;return;}
  const {xs,rows,base}=LASTBASE,d=dfInfo(),name=d[0]==="all"?"All messages":d[1]+" messages";
  c1.hidden=false;
  lineChart(c1,Object.assign({},base,{title:name+" per hour",desc:(d[0]==="all"?"Every Mode S message "+DEC+" passed on":d[1]+": "+d[2])+", and how many were not tied to a confirmed aircraft",fmt:nf,controls:dfPicker,
    empty:"No complete hours with counts by type yet. They start with fa-funnel 1.0.3, after the next full UTC hour.",
    series:[{name:"all",color:"--s1",values:rows.map(r=>dfv(r,d[0],false))},{name:"unverified",color:"--ink2",values:rows.map(r=>dfv(r,d[0],true))}]}));
  const p=PD();
  if(!peerUrl()||!p){c2.hidden=true;return;}
  c2.hidden=false;
  const pby=new Map(p.hourly.map(r=>[r.start_epoch,r])),prow=xs.map(x=>{const r=pby.get(x);return r&&!r.partial?r:null;}),A=D().site,B=p.site;
  lineChart(c2,Object.assign({},base,{title:"Verified "+(d[0]==="all"?"messages":d[1]+" messages")+" per hour, both sites",desc:(d[0]==="all"?"Mode S messages":d[1]+": "+d[2]+", messages")+" each site's "+bothDec()+" tied to a confirmed aircraft; unverified noise left out",fmt:nf,controls:dfPicker,
    empty:"No complete hours with counts by type on both sites yet (both need fa-funnel 1.0.3).",diff:{mode:"pct",label:A+" vs "+B},
    series:[{name:A,color:"--site",values:rows.map(r=>vmsg(r,d[0]))},{name:B,color:"--peer",values:prow.map(r=>vmsg(r,d[0]))}]}));
}

/* ---------- larger image to share ---------- */
const SHARE_W=1000;                       // chart width in the image, CSS pixels; drawn at 2x
function stamp(ep){const a=utc(ep);return dayLabel(ep)+" "+two(a.getUTCHours())+":"+two(a.getUTCMinutes());}
function rangeLabel(){const b=document.querySelector("#filters button[aria-pressed=true]");return "Last "+(b?b.textContent:RANGE+" hours");}
function stepLabel(P){return P===3600?"UTC hour":P%60===0?(P/60)+" minutes":P+" seconds";}
function spanText(xs,P){return xs.length?stamp(xs[0])+" – "+stamp(xs[xs.length-1]+P)+" UTC":"";}
function sharable(card,redraw,info){
  card._share={redraw:redraw,info:info};
  if(card.classList.contains("export"))return;
  const b=h("button","enlarge","⤢",card);b.type="button";b.title="Larger image to share";
  b.setAttribute("aria-label","Open a larger image of this chart to share");b.addEventListener("click",()=>openShare(card,b));
}
function clickToShare(card,svg){
  if(card.classList.contains("export"))return;
  svg.classList.add("sharable");
  let kind="mouse";               // a tap on a phone keeps showing the readout; a mouse click opens the image
  svg.addEventListener("pointerdown",e=>{kind=e.pointerType;});
  svg.addEventListener("click",()=>{if(kind!=="touch")openShare(card,svg);});
  svg.addEventListener("keydown",e=>{if(e.key==="Enter"){openShare(card,svg);e.preventDefault();}});
}
let SHARE_RET=null,SHARE_URL=null;
function closeShare(){
  const dlg=$("share");if(dlg.hidden)return;dlg.hidden=true;document.body.style.overflow="";
  if(SHARE_URL){URL.revokeObjectURL(SHARE_URL);SHARE_URL=null;}
  if(SHARE_RET&&document.contains(SHARE_RET))SHARE_RET.focus();SHARE_RET=null;
}
async function openShare(card,from){
  const dlg=$("share"),view=$("share-view");SHARE_RET=from||null;
  view.textContent="";h("div","wait","Preparing the image…",view);
  $("share-dl").hidden=true;$("share-copy").hidden=true;dlg.hidden=false;document.body.style.overflow="hidden";$("share-close").focus();
  try{
    const blob=await shareImage(card),url=URL.createObjectURL(blob);
    if(SHARE_URL)URL.revokeObjectURL(SHARE_URL);SHARE_URL=url;
    view.textContent="";const img=h("img",null,null,view);img.src=url;
    const title=(card.querySelector("h3")||{}).textContent||"chart";img.alt=title+" (image to share)";
    const dd=D(),slug=v=>String(v).toLowerCase().replace(/[^a-z0-9]+/g,"-").replace(/^-|-$/g,"");
    const dl=$("share-dl");dl.href=url;dl.download=[slug(dd.site||"fa-funnel"),BAND,slug(title),new Date().toISOString().slice(0,10)].join("-")+".png";dl.hidden=false;
    const cp=$("share-copy");
    if(navigator.clipboard&&window.ClipboardItem&&window.isSecureContext){cp.hidden=false;cp.textContent="Copy image";
      cp.onclick=async()=>{try{await navigator.clipboard.write([new ClipboardItem({"image/png":blob})]);cp.textContent="Copied";}catch(e){cp.textContent="Copy failed";}};}
  }catch(e){view.textContent="";h("div","wait","This browser couldn't make the image ("+(e&&e.message||e)+").",view);}
}
// Draw the chart again at a fixed larger width, off screen, then paint title, legend,
// chart and a footer onto a canvas in the page's current colours.
async function shareImage(card){
  const cs=getComputedStyle(document.documentElement),col=v=>cs.getPropertyValue(v).trim(),font=getComputedStyle(document.body).fontFamily;
  const off=h("div","card export",null,document.body);
  off.style.cssText="position:absolute;left:-20000px;top:0;width:"+(SHARE_W+32)+"px;box-sizing:border-box";
  try{
    card._share.redraw(off);
    const info=card._share.info(),svg=off.querySelector("svg:not(.spark)");
    if(!svg)throw new Error("nothing to draw yet");
    const title=(off.querySelector("h3")||{}).textContent||"",desc=(off.querySelector(".desc")||{}).textContent||"";
    const legend=[...off.querySelectorAll(".legend > span")].map(it=>{const k=it.querySelector(".key");return {name:it.textContent,color:k?k.style.background:""};});
    const hl=off.querySelector(".hlegend"),heat=hl?{lo:hl.firstChild.textContent,hi:hl.lastChild.textContent,sw:[...hl.querySelectorAll(".sw")].map(x=>x.style.background)}:null;
    // the svg as a standalone image: colours from the page's variables, the page's font
    const cl=svg.cloneNode(true),res=v=>v.replace(/var\((--[\w-]+)\)/g,(m,n)=>col(n)||m);
    for(const el of [cl,...cl.querySelectorAll("*")]){
      for(const a of ["fill","stroke","stop-color","style"]){const v=el.getAttribute(a);if(v&&v.includes("var("))el.setAttribute(a,res(v));}
      if(el.getAttribute("visibility")==="hidden"||el.getAttribute("fill")==="transparent")el.remove();
    }
    cl.setAttribute("xmlns","http://www.w3.org/2000/svg");cl.setAttribute("font-family",font);
    const sw=+svg.getAttribute("width"),shh=+svg.getAttribute("height");
    const pic=new Image();pic.decoding="sync";
    await new Promise((ok,bad)=>{pic.onload=ok;pic.onerror=()=>bad(new Error("could not draw the chart"));pic.src="data:image/svg+xml;charset=utf-8,"+encodeURIComponent(new XMLSerializer().serializeToString(cl));});
    // layout, in CSS pixels
    const S=2,pad=28,W=sw+2*pad,cx=document.createElement("canvas").getContext("2d");
    const wrap=(text,f,maxW)=>{cx.font=f;const out=[];let line="";for(const w of String(text).split(/\s+/)){const t=line?line+" "+w:w;if(cx.measureText(t).width>maxW&&line){out.push(line);line=w;}else line=t;}if(line)out.push(line);return out;};
    const fHead="13px "+font,fTitle="600 20px "+font,fSmall="13px "+font,fFoot="12px "+font;
    const descL=desc?wrap(desc,fSmall,sw):[];
    const noteL=[];for(const nt of info.notes.slice(0,8))noteL.push(...wrap("Note "+nt.n+" · "+stamp(nt.t)+" UTC · "+nt.text,fFoot,sw));
    if(info.notes.length>8)noteL.push("…and "+(info.notes.length-8)+" more notes");
    const made="fa-funnel "+(DATA.version||"")+" · made "+new Date().toISOString().slice(0,16).replace("T"," ")+" UTC";
    const first=info.events?["Grey lines mark fa-funnel restarts and input outages"]:[];
    const fWhen="500 14px "+font,whenL=info.when?wrap(info.when,fWhen,sw):[];
    const foot=[made];
    let H=pad+18+28+whenL.length*21+descL.length*18+(legend.length?24:4)+shh+(heat?30:0)+16+1+12+(first.length+noteL.length+foot.length)*17+pad-6;
    const cv=document.createElement("canvas");cv.width=Math.round(W*S);cv.height=Math.round(H*S);
    const g=cv.getContext("2d");g.scale(S,S);g.fillStyle=col("--surface")||"#fff";g.fillRect(0,0,W,H);g.textBaseline="alphabetic";
    let y=pad+12;
    g.font=fHead;g.fillStyle=col("--ink2");g.fillText($("title").textContent,pad,y);y+=28;
    g.font=fTitle;g.fillStyle=col("--ink");g.fillText(title,pad,y);y+=6;
    g.font=fWhen;for(const l of whenL){y+=21;g.fillText(l,pad,y);}
    g.font=fSmall;g.fillStyle=col("--ink2");for(const l of descL){y+=18;g.fillText(l,pad,y);}
    if(legend.length){y+=22;let x=pad;g.font=fSmall;for(const it of legend){g.fillStyle=res(it.color);g.fillRect(x,y-5,14,2.5);x+=20;g.fillStyle=col("--ink2");g.fillText(it.name,x,y);x+=g.measureText(it.name).width+18;}y+=4;}
    else y+=4;
    y+=8;g.drawImage(pic,pad,y,sw,shh);y+=shh;
    if(heat){y+=22;let x=pad;g.font=fFoot;g.fillStyle=col("--ink2");g.fillText(heat.lo,x,y);x+=g.measureText(heat.lo).width+8;
      for(const c of heat.sw){g.fillStyle=res(c);g.fillRect(x,y-10,22,10);x+=26;}g.fillStyle=col("--ink2");g.fillText(heat.hi,x+2,y);y+=8;}
    y+=16;g.fillStyle=col("--grid");g.fillRect(pad,y,sw,1);y+=12;
    g.font=fFoot;g.fillStyle=col("--ink2");for(const l of [...first,...noteL,...foot]){y+=13;g.fillText(l,pad,y);y+=4;}
    return await new Promise((ok,bad)=>cv.toBlob(b=>b?ok(b):bad(new Error("could not save the image")),"image/png"));
  }finally{off.remove();}
}
$("share-close").addEventListener("click",closeShare);
$("share").addEventListener("click",e=>{if(e.target===$("share"))closeShare();});
document.addEventListener("keydown",e=>{if(e.key==="Escape"&&!$("share").hidden)closeShare();
  if(e.key==="Tab"&&!$("share").hidden){const f=[...$("share").querySelectorAll("button:not([hidden]),a[href]:not([hidden])")];if(!f.length)return;
    const i=f.indexOf(document.activeElement);if(e.shiftKey&&i<=0){f[f.length-1].focus();e.preventDefault();}else if(!e.shiftKey&&i===f.length-1){f[0].focus();e.preventDefault();}}});

/* ---------- main render ---------- */
function notesWithNumbers(){
  let n=0;return (DATA.notes||[]).map(x=>Object.assign({},x,x.kind==="note"?{n:++n}:{})).filter(x=>!x.band||x.band==="all"||x.band===BAND);
}
function renderBand(){
  const active=uatActive();
  if(!active&&BAND==="978")BAND="1090";
  $("band").hidden=!active;
  for(const b of document.querySelectorAll("#band button"))b.setAttribute("aria-pressed",String(b.dataset.b===BAND));
}
function render(){
  if(!DATA)return;
  renderBand();
  const cfg=CFG[BAND],DD=D(),P=DD.period,t=DD.today;t.live=true;
  const heading=DD.site+" · "+cfg.title;document.title=heading;$("title").textContent=heading;
  $("sub").textContent="What "+cfg.dec+" decodes, next to what PiAware reports to FlightAware. Hours and days are UTC. ";
  if(DATA.version)h("span","ver","fa-funnel "+DATA.version,$("sub"));
  chips();decSettings();
  const by=new Map(DD.hourly.map(r=>[r.start_epoch,r]));
  const end=DD.current_hour.start_epoch-P;
  const last24=[];for(let k=23;k>=0;k--){const r=by.get(end-k*P);last24.push(r&&!r.partial?r:null);}
  renderFunnel(t);renderTiles(t,last24);
  table($("daily"),"Day (UTC)",cfg.cols,[t].concat(DD.daily.slice().reverse()),r=>r===t?(DD.today_partial?"Today (so far, partial)":"Today (so far)"):dayLabel(r.start_epoch),null,null,{def:{label:"Day (UTC)",dir:1}});
  MLATBY=new Map(((DATA.mlat&&DATA.mlat.hourly)||[]).map(x=>[x.start_epoch,x]));
  renderPeerDaily();renderCompare();renderHeat();renderDfTable();

  const xs=[];for(let k=RANGE-1;k>=0;k--)xs.push(end-k*P);
  const rows=xs.map(x=>{const r=by.get(x);return r&&!r.partial?r:null;});
  const val=f=>rows.map(r=>r==null?null:f(r));
  const notes=notesWithNumbers();
  const base={xs:xs,period:P,notes:notes};
  for(const [id,c] of cfg.charts(val))lineChart($(id),Object.assign({},base,c));
  $("c-rf").hidden=BAND!=="1090"||!DD.hourly.some(r=>r.rf_floor_dbfs!=null);
  $("c-snr").hidden=$("c-rf").hidden;
  renderMlat(xs,rows,base);
  renderPeerCharts(xs,rows,base);
  LASTBASE={xs:xs,rows:rows,base:base};renderDf();

  const hall=xs.map(x=>by.get(x)).filter(Boolean).reverse();
  $("hourly-wrap").classList.toggle("scroll",ALLHOURS&&hall.length>24);
  const hm=$("hourly-more");hm.textContent="";
  if(hall.length>24){const b=h("button",null,ALLHOURS?"Show the latest 24 hours":"Show all "+nf(hall.length)+" hours in this range",hm);b.type="button";
    b.addEventListener("click",()=>{ALLHOURS=!ALLHOURS;render();if(!ALLHOURS)$("hourly-wrap").scrollIntoView({block:"nearest"});});}
  table($("hourly"),"Hour (UTC)",cfg.cols,hall,r=>shortDay(r.start_epoch)+", "+two(utc(r.start_epoch).getUTCHours())+":"+two(utc(r.start_epoch).getUTCMinutes()),null,null,{limit:ALLHOURS?0:24,def:{label:"Hour (UTC)",dir:1}});
  const inRange=notes.filter(x=>x.t>=xs[0]).reverse(),shown=ALLNOTES?inRange:inRange.slice(0,10);
  table($("notes"),"Time (UTC)",[["#","",x=>x.n?String(x.n):""],["Kind","left",x=>x.kind==="note"?"Note":x.kind==="routine"?"Routine":"Event","left"],["What happened","left",x=>x.text,"left"]],
    shown,x=>dayLabel(x.t)+" · "+hms(x.t).slice(0,5),"No notes or events in this range",x=>x.kind==="routine"?"muted":null,{def:{label:"Time (UTC)",dir:1}});
  const more=$("notes-more");more.textContent="";
  if(inRange.length>10){const b=h("button",null,ALLNOTES?"Show the latest 10":"Show all "+nf(inRange.length),more);b.type="button";b.addEventListener("click",()=>{ALLNOTES=!ALLNOTES;render();});}
  const st=$("status");st.textContent=(DATA.version?"fa-funnel "+DATA.version+" · ":"")+"Updated "+utc(DATA.generated).toISOString().slice(11,19)+" UTC · download ";
  const pre=(String(DATA.site||"").replace(/[^A-Za-z0-9._-]+/g,"-").replace(/^[-.]+|[-.]+$/g,"")||"fa-funnel")+"-";
  const l1=h("a",null,pre+cfg.csv+"hourly.csv",st);l1.href=cfg.csv+"hourly.csv";l1.download=pre+cfg.csv+"hourly.csv";st.appendChild(document.createTextNode(", "));
  const l2=h("a",null,pre+cfg.csv+"daily.csv",st);l2.href=cfg.csv+"daily.csv";l2.download=pre+cfg.csv+"daily.csv";
  mdButtons();
}
function renderMlat(xs,rows,base){
  const sec=$("mlat-section"),ml=DATA.mlat;
  if(BAND!=="1090"||!ml){sec.hidden=true;return;}
  sec.hidden=false;
  $("mlat-note").textContent="Every 15 minutes PiAware logs how many nearby receivers its MLAT client is synchronized with; fa-funnel reads that from PiAware's log and averages it per hour. "+
    "The count swings with traffic, because receivers can only synchronize on aircraft they hear in common, and with how FlightAware's servers group receivers. FlightAware describes it as a maximum, not a total.";
  const P=base.period,A=DATA.site;
  if(ml.error&&!ml.hourly.length){for(const id of ["c-mlat","c-mlat-scatter","c-mlat-pos","c-mlat-modes"]){const c=$(id);c.textContent="";h("h3",null,{"c-mlat":"Nearby receivers in MLAT sync","c-mlat-scatter":"MLAT sync against traffic","c-mlat-pos":"MLAT positions per minute","c-mlat-modes":"Mode S aircraft used for MLAT"}[id],c);h("div","empty",ml.error+".",c);}return;}
  const own=xs.map(x=>MLATBY.get(x)||null);
  const peerMl=PEER&&PEER.mlat&&PEER.mlat.hourly&&PEER.mlat.hourly.length?new Map(PEER.mlat.hourly.map(x=>[x.start_epoch,x])):null;
  const series=peerMl?[{name:A,color:"--site",values:own.map(x=>x?x.avg:null)},{name:PEER.site,color:"--peer",values:xs.map(x=>{const q=peerMl.get(x);return q?q.avg:null;})}]
    :[{name:"in sync",color:"--mlat",values:own.map(x=>x?x.avg:null)}];
  lineChart($("c-mlat"),Object.assign({},base,{title:"Nearby receivers in MLAT sync",
    desc:peerMl?"Hourly average from each site's PiAware log; "+A+" is violet, "+PEER.site+" is orange":"Hourly average of PiAware's 15-minute readings",fmt:v=>nf(Math.round(v)),series:series,
    empty:ml.reading?"No MLAT lines in PiAware's log for this range yet.":"Not reading PiAware's log yet.",
    extra:i=>{const x=own[i];if(!x)return null;return (peerMl?A+": ":"")+"range "+nf(x.min)+"–"+nf(x.max)+" over "+x.n+" readings"+(x.positions_per_min!=null?" · "+x.positions_per_min.toFixed(1)+" MLAT positions/min":"");}}));
  for(const [id,key,title,descr,fmt,diff] of [
      ["c-mlat-pos","positions_per_min","MLAT positions per minute","Hourly average of PiAware's MLAT positions per minute",v=>v.toFixed(1),"pct"],
      ["c-mlat-modes","modes_used","Mode S aircraft used for MLAT","Hourly average of the Mode S aircraft PiAware's MLAT client is using",v=>v.toFixed(1),"abs"]]){
    const mine=own.map(x=>x&&x[key]!=null?x[key]:null);
    const series=peerMl?[{name:A,color:"--site",values:mine},{name:PEER.site,color:"--peer",values:xs.map(x=>{const q=peerMl.get(x);return q&&q[key]!=null?q[key]:null;})}]
      :[{name:A,color:"--mlat",values:mine}];
    lineChart($(id),Object.assign({},base,{title:title,desc:descr+(peerMl?"; "+A+" is violet, "+PEER.site+" is orange":""),fmt:fmt,series:series},
      peerMl?{diff:{mode:diff,label:A+" vs "+PEER.site}}:{},{empty:"No readings with this figure in this range yet."}));}
  const pts=[];
  xs.forEach((x,i)=>{const r=rows[i],q=own[i];if(r&&q)pts.push({x:r.rs_aircraft,y:q.avg,label:hourRange(x,P)});});
  const r=pearson(pts),hg=hinge(pts);
  let desc="Each dot is one complete hour: aircraft heard by "+DEC+" against the average number of receivers in sync.",fitLine=null;
  if(hg){const lvl=hg.a+hg.b*hg.k,xmin=Math.min(...pts.map(p=>p.x)),xmax=Math.max(...pts.map(p=>p.x));
    desc+=" Over these "+pts.length+" hours, sync rises with traffic up to about "+nf(roundTo(hg.k,hg.k>=200?50:10))+" aircraft an hour, then levels off near "+nf(roundTo(lvl,10))+" receivers (dashed line), however busy it gets.";
    fitLine=[[xmin,hg.a+hg.b*xmin],[hg.k,lvl],[xmax,lvl]];}
  else if(r!=null)desc+=" Over these "+pts.length+" hours, "+(r>0.3?"sync rises with traffic":r<-0.3?"sync falls as traffic rises":"sync doesn't follow traffic")+" (r = "+r.toFixed(2)+").";
  scatterChart($("c-mlat-scatter"),{title:"MLAT sync against traffic",desc:desc,points:pts,fit:fitLine,when:rangeLabel()+" · one dot per complete UTC hour · "+spanText(xs,base.period),color:"--mlat",xlab:"Aircraft heard by "+DEC+" in the hour",
    fmtX:v=>nf(v)+" aircraft heard",fmtY:v=>nf(Math.round(v))+" receivers in sync (average)",empty:"Needs at least three complete hours with both readings."});
}
function renderPeerCharts(xs,rows,base){
  const sec=$("peer-section");
  if(!peerUrl()){sec.hidden=true;return;}
  sec.hidden=false;
  const p=PD(),ids=["c-p1","c-p2","c-p3","c-p4","c-p5","c-p6","c-p7","c-p8","c-p9","c-p10","c-p11","c-p12"];
  const used=new Set(CFG[BAND].peerCharts(()=>[]).map(c=>c[0]));     // 978 has fewer charts
  for(const id of ids)$(id).hidden=!used.has(id);
  if(!p){$("peer-title").textContent="Comparison site";
    $("peer-note").textContent=PEERERR?"Could not load "+peerUrl()+"/data.json ("+PEERERR+"). Check that fa-funnel runs there and is reachable from this browser"+(DATA.peers_file?", or correct the address in "+DATA.peers_file+".":".")
      :PEER?PEER.site+" has no 978 MHz data to compare.":"Loading "+peerUrl()+"…";
    for(const id of ids)$(id).textContent="";return;}
  const A=D().site,B=p.site;
  $("peer-title").textContent=A+" compared with "+B+(BAND==="978"?" (978 MHz)":"");
  $("peer-note").textContent="Same hours on both sites. "+A+" is violet, "+B+" is orange.";
  const pby=new Map(p.hourly.map(r=>[r.start_epoch,r]));
  const prow=xs.map(x=>{const r=pby.get(x);return r&&!r.partial?r:null;});
  const pair=f=>[{name:A,color:"--site",values:rows.map(r=>r==null?null:f(r))},{name:B,color:"--peer",values:prow.map(r=>r==null?null:f(r))}];
  for(const [id,c] of CFG[BAND].peerCharts(pair))lineChart($(id),Object.assign({},base,c,c.diff?{diff:{mode:c.diff,label:A+" vs "+B}}:{}));
  // RF levels need the custom Airspy firmware on at least one site
  if(used.has("c-p10"))$("c-p10").hidden=!(D().hourly.some(r=>r.rf_floor_dbfs!=null)||p.hourly.some(r=>r.rf_floor_dbfs!=null));
  if(used.has("c-p11"))$("c-p11").hidden=$("c-p10").hidden;
  if(used.has("c-p12"))$("c-p12").hidden=!(D().hourly.some(r=>r.rf_ref_dbfs!=null)||p.hourly.some(r=>r.rf_ref_dbfs!=null));
}

/* ---------- loading ---------- */
for(const b of document.querySelectorAll("#filters button")){
  b.setAttribute("aria-pressed",String(+b.dataset.h===RANGE));
  b.addEventListener("click",()=>{RANGE=+b.dataset.h;for(const o of document.querySelectorAll("#filters button"))o.setAttribute("aria-pressed",String(o===b));render();});
}
for(const b of document.querySelectorAll("#band button")){
  b.addEventListener("click",()=>{
    if(BAND===b.dataset.b)return;
    BAND=b.dataset.b;
    try{history.replaceState(null,"",BAND==="978"?"#978":location.pathname+location.search);}catch(e){}
    seenFeed.clear();CHIPKEY="";
    render();renderLive();renderStations();
    if(BAND==="978")loadStations();
  });
}
/* ---------- light or dark: the switch at the top right ---------- */
// The page follows the device's setting. The switch picks the other one for this browser; picking
// the device's own setting again forgets the pick, so the page follows the device once more.
function sysDark(){try{return matchMedia("(prefers-color-scheme: dark)").matches;}catch(e){return false;}}
function isDark(){const t=document.documentElement.dataset.theme;return t?t==="dark":sysDark();}
function showTheme(){
  const b=$("theme"),d=isDark(),picked=!!document.documentElement.dataset.theme;
  b.setAttribute("aria-checked",String(d));
  b.querySelector(".sun").hidden=d;b.querySelector(".moon").hidden=!d;
  b.title=(d?"Dark":"Light")+(picked?", chosen in this browser. Switch to match your device to follow its setting again."
    :", as your device is set. Switch for the other in this browser.");
}
$("theme").addEventListener("click",()=>{
  const want=isDark()?"light":"dark",root=document.documentElement;
  if((want==="dark")===sysDark()){delete root.dataset.theme;try{localStorage.removeItem("fa-funnel-theme");}catch(e){}}
  else{root.dataset.theme=want;try{localStorage.setItem("fa-funnel-theme",want);}catch(e){}}
  showTheme();
});
try{matchMedia("(prefers-color-scheme: dark)").addEventListener("change",showTheme);}catch(e){}
showTheme();

/* ---------- which comparison site: the "Compare with" menu ---------- */
// The sites come from the server (--peer and /etc/fa-funnel/peers). The pick is kept in this
// browser and in the address (?peer=name), so a link opens on the same comparison.
let PEERSEL=null;
try{PEERSEL=new URLSearchParams(location.search).get("peer")||localStorage.getItem("fa-funnel-peer");}catch(e){}
function peerList(){return (DATA&&DATA.peers)||(DATA&&DATA.peer?[{url:DATA.peer,name:DATA.peer}]:[]);}
function peerPick(){
  const ps=peerList();
  if(PEERSEL==="none")return null;
  return ps.find(p=>p.url===PEERSEL||p.name===PEERSEL)||ps[0]||null;
}
function peerUrl(){const p=peerPick();return p?p.url:null;}
function peerFileHint(){
  const f=DATA&&DATA.peers_file;
  return f?"Sites to compare with are listed in "+f+" on "+(DATA.site||"this computer")+": one per line, the page address and an optional name, such as http://otherbox:8091 otherbox. fa-funnel reads the file again when it changes; no restart is needed.":"";
}
function renderPeerPick(){
  const ps=peerList(),wrap=$("peerpick"),sel=$("peer-select"),hint=$("peer-hint"),f=DATA&&DATA.peers_file;
  // no site yet: just say where to list one; no file either (--peers-file none): nothing
  wrap.hidden=!ps.length&&!f;
  $("peerpick-label").hidden=!ps.length;
  hint.textContent="";
  if(f){
    if(!ps.length)hint.append("Compare with another fa-funnel site: list it in ");
    else hint.append("edit the list in ");
    const c=document.createElement("code");c.textContent=f;hint.append(c);
  }
  wrap.title=peerFileHint();
  if(!ps.length)return;
  const cur=peerPick(),want=JSON.stringify([ps,cur&&cur.url]);
  if(sel.dataset.k===want)return;
  sel.dataset.k=want;
  sel.textContent="";
  for(const p of ps){const o=document.createElement("option");o.value=p.url;o.textContent=p.name;sel.appendChild(o);}
  const o=document.createElement("option");o.value="none";o.textContent="no other site";sel.appendChild(o);
  sel.value=cur?cur.url:"none";
}
$("peer-select").addEventListener("change",e=>{
  const v=e.target.value,p=peerList().find(x=>x.url===v);
  PEERSEL=v;PEER=null;PEERERR=null;CHIPKEY="";
  try{localStorage.setItem("fa-funnel-peer",v);}catch(err){}
  try{const q=new URLSearchParams(location.search);
    if(v==="none")q.set("peer","none");else if(p)q.set("peer",p.name);
    history.replaceState(null,"",location.pathname+"?"+q.toString()+location.hash);}catch(err){}
  loadData();
});
async function getJSON(url){const r=await fetch(url,{cache:"no-store"});if(!r.ok)throw new Error("HTTP "+r.status);return r.json();}
async function loadData(){
  try{DATA=await getJSON("data.json");}
  catch(e){$("status").textContent="Update failed ("+e.message+"); showing the last data received.";return;}
  setDec(DATA.source_name);
  renderPeerPick();
  const pu=peerUrl();
  if(pu){try{const got=await getJSON(pu+"/data.json");if(pu===peerUrl()){PEER=got;PEERERR=null;}}
    catch(e){if(pu===peerUrl())PEERERR=e.message||"network error";}}
  else{PEER=null;PEERERR=null;}
  render();renderStations();
}
async function loadStations(){if(BAND!=="978")return;try{STATIONS=await getJSON("stations.json");}catch(e){}renderStations();}
async function loadLive(){try{LIVE=await getJSON("live.json");setDec(LIVE.source_name);renderLive();chips();decSettings();}catch(e){}loadStations();}
let rt=null;window.addEventListener("resize",()=>{clearTimeout(rt);rt=setTimeout(()=>{render();renderLive();},200);});
loadData().then(loadLive);setInterval(loadData,60000);setInterval(loadLive,10000);
</script>
</body>
</html>
"""


# ------------------------------------------------- decoder settings, for the page and the event log

def _short(v, n=24):
    """A setting's value as shown: printable, and cut short."""
    v = "".join(c for c in str(v) if c.isprintable()).strip()
    return v[:n]


def _flag_args(args, takes, booleans):
    """Single-letter options from a command line: {letter: value or True}, plus unknown letters.
    A letter in `takes` reads the next word (or the rest of its own word) as its value."""
    vals, unknown, i = {}, [], 0
    while i < len(args):
        a = args[i]
        if len(a) >= 2 and a[0] == "-" and a[1] != "-":
            fl = a[1]
            if fl in takes:
                if len(a) > 2:
                    vals[fl] = a[2:]
                elif i + 1 < len(args):
                    i += 1
                    vals[fl] = args[i]
                else:
                    vals[fl] = ""
            elif all(c in booleans for c in a[1:]):
                for c in a[1:]:
                    vals[c] = True
            else:
                unknown.append(a[:2])
                if len(a) == 2 and i + 1 < len(args) and not args[i + 1].startswith("-"):
                    i += 1                          # its value, whatever it is, stays off the page
        i += 1
    return vals, unknown


def airspy_adsb_settings(args):
    """airspy_adsb's settings from its command line, as (key, text) pairs in display order.
    Listen and push addresses, the stats file and the serial number are left out."""
    vals, unknown = _flag_args(args, takes="stgfeCEPwmRDclSo", booleans="xnrpbvh")
    v = {k: _short(x) for k, x in vals.items() if x is not True}
    out = []
    if "g" in v: out.append(("gain", "gain " + v["g"]))
    if "m" in v: out.append(("rate", v["m"] + " MSPS"))
    if vals.get("p") is True: out.append(("p", "packed"))
    if "e" in v: out.append(("e", "preamble filter " + v["e"]))
    if "C" in v: out.append(("C", "CPU target " + v["C"] + "%"))
    if "E" in v: out.append(("E", "max preamble filter " + v["E"]))
    if "P" in v: out.append(("P", "non-CRC preamble filter " + v["P"]))
    if "w" in v: out.append(("w", "whitelist " + v["w"]))
    if "f" in v: out.append(("f", "FEC " + v["f"] + (" bit" if v["f"] == "1" else " bits")))
    if vals.get("x") is True: out.append(("x", "DX mode"))
    if vals.get("n") is True: out.append(("n", "verbatim"))
    if vals.get("r") is True: out.append(("r", "IF bandwidth 4 MHz"))
    if "R" in v: out.append(("R", "RSSI " + v["R"]))
    if "D" in v: out.append(("D", "ignores DF " + v["D"]))
    if vals.get("b") is True: out.append(("b", "bias tee"))
    if "t" in v: out.append(("t", "timeout " + v["t"] + " s"))
    if "o" in v: out.append(("o", "-o " + v["o"]))
    for u in unknown:
        out.append(("?" + u, u))
    return out


def stream1090_settings(args):
    """stream1090's settings: -s and -u from its command line, and the gain and bias tee from
    the device file named by -d. The device's serial number is left out."""
    vals, unknown = _flag_args(args, takes="sudf", booleans="qvah")
    v = {k: _short(x) for k, x in vals.items() if x is not True}
    out = []
    ini = {}
    path = vals.get("d")
    if isinstance(path, str) and path:
        cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
        try:
            with open(path) as f:
                text = f.read()
            try:
                cp.read_string(text)
            except configparser.MissingSectionHeaderError:
                cp.read_string("[device]\n" + text)
            for sec in cp.sections():
                for k, x in cp.items(sec):
                    ini[k.lower()] = x
        except (OSError, configparser.Error, UnicodeDecodeError):
            out.append(("gain", "gain unknown (" + os.path.basename(path) + " not readable)"))
    for k in ("linearity_gain", "sensitivity_gain", "gain"):
        if k in ini:
            out.append(("gain", ("sensitivity gain " if k == "sensitivity_gain" else "gain ") + _short(ini[k])))
            break
    if "s" in v and "u" in v:
        out.append(("rate", v["s"] + " MSPS in, " + v["u"] + " MHz out"))
    elif "s" in v:
        out.append(("rate", v["s"] + " MSPS"))
    if vals.get("q") is True: out.append(("q", "IQ FIR filter"))
    if "f" in v: out.append(("f", "FIR filter from a file"))
    if str(ini.get("bias_tee", "")).strip().lower() in ("1", "true", "yes", "on"):
        out.append(("b", "bias tee"))
    freq = ini.get("frequency")
    try:
        if freq is not None and abs(float(freq) - 1090e6) > 1:
            out.append(("freq", f"{float(freq) / 1e6:g} MHz"))
    except ValueError:
        pass
    for u in unknown:
        out.append(("?" + u, u))
    return out


def process_started(pid, proc="/proc"):
    """When a process started, as a Unix time, from its stat line and the boot time; None if unknown."""
    try:
        with open(os.path.join(proc, str(pid), "stat")) as f:
            fields = f.read().rsplit(")", 1)[1].split()
        ticks = int(fields[19])                 # field 22, starttime, counted from after the name
        with open(os.path.join(proc, "stat")) as f:
            btime = next(int(line.split()[1]) for line in f if line.startswith("btime "))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def decoder_settings(proc="/proc", started=None):
    """{decoder: [(key, text), ...]} for each known decoder running: airspy_adsb, stream1090.
    With a dict for `started`, also fills in when each of them started (Unix time), from 1.0.40."""
    found = {}
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return found
    for pid in pids:
        try:
            with open(os.path.join(proc, pid, "comm")) as f:
                comm = f.read().strip()
            name = next((k for k in DecoderWatch.KNOWN if comm == k or comm.startswith(k)), None)
            if not name or name in found:
                continue
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
            if not argv or not os.path.basename(argv[0]).startswith(name):
                continue                        # a shell or wrapper that only names it
            found[name] = (airspy_adsb_settings if name == "airspy_adsb" else stream1090_settings)(argv[1:])
            if started is not None:
                started[name] = process_started(pid, proc)
        except (OSError, UnicodeDecodeError):
            continue                            # the process ended while we looked
    return found


def settings_change(old, new):
    """What changed between two {key: text} settings, in words: "gain 19 → 21", "DX mode on"."""
    def between(a, b):
        wa, wb = a.split(), b.split()
        i = 0
        while i < min(len(wa), len(wb)) and wa[i] == wb[i]:
            i += 1
        j = 0
        while j < min(len(wa), len(wb)) - i and wa[-1 - j] == wb[-1 - j]:
            j += 1
        head, tail = " ".join(wa[:i]), " ".join(wa[len(wa) - j:]) if j else ""
        mid = " ".join(wa[i:len(wa) - j]) + " → " + " ".join(wb[i:len(wb) - j])
        return " ".join(x for x in (head, mid, tail) if x)
    out = []
    for k, t in new.items():
        if k not in old:
            out.append(t + " on" if t in ("packed", "DX mode", "verbatim", "bias tee", "IQ FIR filter") else t + " (was not set)")
        elif old[k] != t:
            out.append(between(old[k], t))
    for k, t in old.items():
        if k not in new:
            out.append(t + " off" if t in ("packed", "DX mode", "verbatim", "bias tee", "IQ FIR filter") else t + " (no longer set)")
    return out


def running_names(proc="/proc"):
    """Names of the running processes, or None where this system hides other users'."""
    try:
        if not os.access(os.path.join(proc, "1", "comm"), os.R_OK):
            return None
        names = set()
        for pid in os.listdir(proc):
            if pid.isdigit():
                try:
                    with open(os.path.join(proc, pid, "comm")) as f:
                        names.add(f.read().strip())
                except OSError:
                    pass                        # the process ended while we looked
        return names
    except OSError:
        return None


class DecoderWatch:
    """Notices which demodulator feeds readsb or dump1090-fa, airspy_adsb or stream1090, and
    records an event when that changes for longer than a minute, so a switch is marked on the
    charts even without a note. A decoder that systemd restarts within the minute isn't a change.
    From 1.0.37 it also keeps the name of the program serving the Beast output up to date."""
    KNOWN = ("airspy_adsb", "stream1090")       # stream1090_airspy and the like count as stream1090

    def __init__(self, col, proc="/proc"):
        self.col, self.proc = col, proc
        self.current = None                     # "" = none running; None = not looked yet
        self.pending = None                     # (name, since) while a change waits out the minute
        self.next = 0.0
        self.seen = None                        # what the last look found, for the page
        self.ever = False                       # a known decoder has been seen since start
        self.settings = None                    # [{"name", "items"}] for the page, from 1.0.34
        self.found = None                       # decoder_settings() as last read
        self.saved = None                       # {decoder: {key: text}} as last recorded
        self.pend_set = {}                      # decoder -> (settings, since) while a change waits

    def which(self, names=None):
        if names is None:
            names = running_names(self.proc)
        if names is None:
            return None
        return "+".join(k for k in self.KNOWN if any(n == k or n.startswith(k) for n in names))

    def check(self, now):
        if now < self.next:
            return
        self.next = now + 10
        names = running_names(self.proc)
        changed = update_source(names, self.proc)
        if changed:
            text = f"1090 MHz Beast source changed: {changed[0]} → {changed[1]}"
            log(text)
            self.col.event(text, quiet_for=0)
        name = self.which(names)
        if name is None:
            return
        self.seen = name
        if name:
            self.ever = True
            self.col.note_decoder(name)
        try:
            self.check_settings(now)
        except Exception:
            log("error while reading the decoder's settings (carrying on):\n" + traceback.format_exc())
        if self.current is None:
            self.current = name
            return
        if name == self.current:
            self.pending = None
            return
        if self.pending is None or self.pending[0] != name:
            self.pending = (name, now)
            return
        if now - self.pending[1] >= Collector.BLIP:
            old, since = self.current, self.pending[1]
            if old and name:
                text = f"1090 MHz decoder changed: {old} → {name}"
            elif name:
                text = f"1090 MHz decoder started: {name}"
            else:
                text = f"1090 MHz decoder stopped: {old} not running"
            log(text)
            self.col.event(text, quiet_for=0, when=since)
            self.current, self.pending = name, None

    SETTINGS_FILE = "decoder_settings.json"

    def check_settings(self, now):
        """Shows the running decoder's settings, and records an event when they change and the
        new ones hold for a minute: each decoder is compared with its own last settings, so a
        switch back from stream1090 with a different gain is marked too."""
        started = {}
        found = decoder_settings(self.proc, started)
        self.found = found                      # for the receiver reference's gain check, from 1.0.35
        # "started" (Unix time) gives the page each decoder's uptime, from 1.0.40
        self.settings = [{"name": n, "items": [t for _, t in kv],
                          "started": int(started[n]) if started.get(n) else None}
                         for n, kv in sorted(found.items())]
        path = os.path.join(self.col.state_dir, self.SETTINGS_FILE)
        if self.saved is None:
            try:
                with open(path) as f:
                    self.saved = {n: dict(kv) for n, kv in json.load(f).items()}
            except (OSError, ValueError, AttributeError, TypeError):
                self.saved = {}
        changed = False
        for name, kv in found.items():
            cur = dict(kv)
            old = self.saved.get(name)
            if old is None:                     # first sight: on record, listed but not drawn
                self.saved[name], changed = cur, True
                self.col.event(f"{name} settings: " + ", ".join(t for _, t in kv),
                               quiet_for=0, kind="routine", key="settings " + name)
                continue
            if cur == old:
                self.pend_set.pop(name, None)
                continue
            p = self.pend_set.get(name)
            if p is None or p[0] != cur:
                self.pend_set[name] = (cur, now)
                continue
            if now - p[1] >= Collector.BLIP:
                text = f"{name} settings changed: " + "; ".join(settings_change(old, cur))
                log(text)
                self.col.event(text, quiet_for=0, when=p[1], key="settings " + name)
                self.saved[name], changed = cur, True
                self.pend_set.pop(name, None)
        if changed:
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({n: list(kv.items()) for n, kv in self.saved.items()}, f)
            os.replace(tmp, path)


class AirspyStats:
    """airspy_adsb's own stats file (written about once a minute): how many USB buffers it
    lost, which is the sign of a USB link or CPU that can't keep up with the Airspy.

    The chip only makes sense while airspy_adsb runs. A receiver switched to another
    demodulator (stream1090, say) can keep airspy_adsb's last file in /run until a reboot,
    so when no airspy_adsb process is running the chip is left off rather than reported
    as stale. If this system hides other users' processes, that check is skipped."""
    PROCESS = "airspy_adsb"

    def __init__(self, path, proc="/proc"):
        self.path = path
        self.proc = proc
        self.cache = (0.0, None)
        self.warned = False
        self.was_running = None

    def running(self):
        """True or False, or None when other users' processes can't be seen here."""
        names = running_names(self.proc)
        return None if names is None else self.PROCESS in names

    def read(self):
        now = time.time()
        if not self.path or now - self.cache[0] < 5:
            return self.cache[1]
        out = None
        try:
            mtime = os.stat(self.path).st_mtime
            with open(self.path) as f:
                d = json.load(f)
            lb = d.get("lost_buffers") if isinstance(d, dict) else None
            if isinstance(lb, (int, float)) and not isinstance(lb, bool):
                out = {"lost_buffers": int(lb), "age": max(0, int(now - mtime))}
        except FileNotFoundError:
            pass                                # not an Airspy receiver: no chip
        except (OSError, ValueError) as e:
            if not self.warned:
                log(f"cannot read {self.path} ({e}); no lost-buffers chip")
                self.warned = True
        if out is not None:
            run = self.running()
            if run is not None and run != self.was_running:
                if self.was_running is not None or not run:
                    log("airspy_adsb is running; lost-buffers chip shown" if run
                        else "airspy_adsb is not running; lost-buffers chip hidden")
                self.was_running = run
            if run is False:
                out = None
        self.cache = (now, out)
        return out


def csv_download_name(site, name):
    """The name a CSV download is saved under: the site name (the hostname unless --name
    sets one) as a prefix, so files from two receivers don't collide, e.g. skyspy-hourly.csv.
    The files on disk and their URLs keep their plain names."""
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "-", site or "").strip("-.") or "fa-funnel"
    return f"{prefix}-{name}"


class AirspyHealth:
    """airspy_stats's JSON file (airspy_stats -j), written from the counters of the custom
    Airspy R2 firmware (github.com/cnuwer/airspy-r2-firmware-patches): blocks of samples
    lost, corrupted or at risk inside the receiver, the tuner overload gauge, ADC and DMA
    errors, and the watchdog.

    Checked on every read, so the page follows changes within seconds: nothing is shown
    unless an airspy_stats process is running (where other users' processes can be seen)
    and the file lists at least one Airspy that answers the counters request. A receiver
    with stock firmware has no file, or one that marks its Airspy "custom_firmware": false
    (airspy_stats -j keeps running on stock firmware and picks the counters up once the
    custom firmware is flashed); either way the page shows nothing for it."""
    PROCESS = "airspy_stats"

    def __init__(self, path, proc="/proc"):
        self.path = path
        self.proc = proc
        self.cache = (0.0, None)
        self.warned = False
        self.state = None                       # last logged reason for showing or hiding

    def read(self):
        now = time.time()
        if not self.path or now - self.cache[0] < 5:
            return self.cache[1]
        out = None
        try:
            mtime = os.stat(self.path).st_mtime
            with open(self.path) as f:
                d = json.load(f)
            if (isinstance(d, dict) and d.get("format") == 1
                    and isinstance(d.get("devices"), list)):
                devs = [x for x in d["devices"]
                        if isinstance(x, dict) and x.get("custom_firmware", True) is not False]
                names = running_names(self.proc)
                if names is not None and self.PROCESS not in names:
                    self.note("airspy_stats is not running; Airspy health hidden")
                elif not devs:
                    self.note("no Airspy with the custom firmware; Airspy health hidden")
                else:
                    out = {"age": max(0, int(now - mtime)), "interval_s": d.get("interval_s"),
                           "time": d.get("time"), "devices": devs}
                    self.note(f"reading Airspy firmware counters from {self.path}")
            elif not self.warned:
                log(f"{self.path} is not an airspy_stats file of a known format; no health card")
                self.warned = True
        except FileNotFoundError:
            self.note(None)                     # no airspy_stats file: nothing to say or show
        except (OSError, ValueError) as e:
            if not self.warned:
                log(f"cannot read {self.path} ({e}); no health card")
                self.warned = True
        self.cache = (now, out)
        return out

    def note(self, text):
        """Log when the card starts or stops showing, once per change."""
        if text != self.state:
            if text:
                log(text)
            self.state = text


RF_REF_FILE = "rf_reference.json"
RF_MEASURING_FILE = "rf_reference.measuring"


# The Airspy R2's specified noise figure, which Airspy gives for 42 to 1002 MHz; at 1090 MHz it is
# likely higher. It sets the low end of the cost range.
AIRSPY_SPEC_NF_DB = 3.5


def receiver_cost_db(above, nf_db=None):
    """The sensitivity the receiver's own noise costs, in dB, when the noise level sits `above`
    dB over the terminated noise level. The terminated level is the receiver's added noise plus
    the terminator's own room-temperature noise, which a perfect receiver would see too, so the
    answer depends on the receiver's noise figure F: 10·log10(F·g / (F·(g − 1) + 1)), with g the
    gap as a ratio. Without nf_db, all of the terminated noise counts as the receiver's (F
    unbounded): 10·log10(g / (g − 1)), the most it can cost. A 10 dB gap costs 0.25 to 0.46 dB,
    6 dB costs 0.65 to 1.3 dB, 1 dB costs 2.5 to 6.9 dB (3.5 dB noise figure to unbounded)."""
    if above is None or above <= 0:
        return None
    g = 10 ** (above / 10)
    if nf_db is None:
        return -10 * math.log10(1 - 1 / g)
    f = 10 ** (nf_db / 10)
    return 10 * math.log10(f * g / (f * (g - 1) + 1))


def receiver_cost_text(above):
    """The cost as a range, "1.1 to 2.2 dB": from the Airspy's specified noise figure up to the
    most it can cost. None without a positive gap."""
    hi = receiver_cost_db(above)
    if hi is None:
        return None
    lo = receiver_cost_db(above, AIRSPY_SPEC_NF_DB)
    num = lambda c: f"{c:.2f}" if c < 1 else f"{c:.1f}"
    return f"{num(lo)} to {num(hi)} dB"


def gain_is_auto(decoder, gain):
    """True when the decoder runs automatic gain: "auto" in its gain setting, or airspy_adsb
    with no -g, whose default is auto. Automatic gain moves the tuner's gain as the input
    changes, so a terminator reading wouldn't be the Airspy's own noise at a fixed setting."""
    if gain and "auto" in str(gain).lower():
        return True
    return bool(decoder) and str(decoder).startswith("airspy_adsb") and not gain


def health_device(hl):
    """The Airspy whose RF levels count, as Collector._feed_rf picks it: the first online one
    with a reading, else the first online one, else the first listed."""
    devs = (hl or {}).get("devices") or []
    for d in devs:
        rf = (d.get("interval") or {}).get("rf") if d.get("online") else None
        if rf and rf.get("slices") and rf.get("median_dbfs") is not None:
            return d
    return next((d for d in devs if d.get("online")), devs[0] if devs else None)


def decoder_gain(found):
    """(decoder, gain text such as "gain 19") of the running decoder, from decoder_settings();
    (None, None) when none is running or processes can't be seen."""
    for name in sorted(found or {}):
        kv = dict(found[name])
        if "gain" in kv:
            return name, kv["gain"]
    return (sorted(found)[0], None) if found else (None, None)


def _msps(hz):
    return f"{float(hz) / 1e6:g} MSPS"


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except PermissionError:                    # someone else's process (root's): it exists
        return True
    except OSError:
        return False
    return True


class RfReference:
    """The Airspy's own noise level, the reference for the noise level on the page: measured
    once with a 50-ohm terminator in place of the antenna (sudo fa-funnel --rf-reference
    measure) or entered by hand, and kept in the state directory. The noise level's height
    above it is how far the antenna side (sky, LNA, cable, interference) lifts the noise over
    the receiver's own, and from that follows how much sensitivity the receiver itself costs.
    It holds only at the gain, sample rate and decoder it was taken at and, once measured, on
    that Airspy; otherwise the page says why and the hours get no reference."""

    def __init__(self, state_dir):
        self.path = os.path.join(state_dir, RF_REF_FILE)
        self.mark = os.path.join(state_dir, RF_MEASURING_FILE)
        self.cache = (None, None)

    def get(self):
        try:
            mtime = os.stat(self.path).st_mtime
        except OSError:
            self.cache = (None, None)
            return None
        if self.cache[0] != mtime:
            try:
                with open(self.path) as f:
                    d = json.load(f)
                if not (isinstance(d, dict) and isinstance(d.get("dbfs"), (int, float))):
                    d = None
            except (OSError, ValueError):
                d = None
            self.cache = (mtime, d)
        return self.cache[1]

    def measuring(self, now=None):
        """True while --rf-reference measure runs, so its terminated minutes stay out of the
        hours. A marker left by a measurement that died is ignored."""
        try:
            age = (time.time() if now is None else now) - os.stat(self.mark).st_mtime
            with open(self.mark) as f:
                pid = int(json.load(f).get("pid", 0))
        except (OSError, ValueError, AttributeError, TypeError):
            return False
        return age < 3600 and pid > 0 and _pid_alive(pid)

    def status(self, hl, found):
        """For the page and the hours: the reference's own fields, plus "valid" (it applies at
        the current settings), "why" when it doesn't and "measuring"; None without one."""
        ref, measuring = self.get(), self.measuring()
        if ref is None:
            return {"dbfs": None, "valid": False, "measuring": True} if measuring else None
        out = {k: ref.get(k) for k in ("dbfs", "how", "serial", "gain", "decoder", "rate_hz",
                                       "time_utc", "spread_db")}
        out["measuring"] = measuring
        why = []
        ref_auto = bool(ref.get("gain")) and gain_is_auto(ref.get("decoder"), ref.get("gain"))
        dev = health_device(hl)
        if dev is not None:
            ser = ref.get("serial")
            if ser and dev.get("serial") and dev["serial"] != ser:
                why.append("measured on Airspy …" + str(ser)[-4:])
            try:
                if ref.get("rate_hz") and dev.get("rate_hz") and int(dev["rate_hz"]) != int(ref["rate_hz"]):
                    why.append("taken at " + _msps(ref["rate_hz"]))
            except (TypeError, ValueError):
                pass
        if found is not None:
            name, gain = decoder_gain(found)
            if name and ref.get("decoder") and name != ref["decoder"]:
                why.append("taken with " + str(ref["decoder"]))
            elif gain_is_auto(name, gain):
                why.append("the decoder now runs automatic gain")
            elif gain and ref.get("gain") and gain != ref["gain"] and not ref_auto:
                why.append("taken at " + str(ref["gain"]))
        if ref_auto:
            why.append("taken at automatic gain")
        out["valid"] = not why
        out["why"] = "; ".join(why) or None
        return out


def rf_reference_status(col, hl):
    rr = getattr(col, "rf_ref", None)
    return rr.status(hl, getattr(getattr(col, "decoder_watch", None), "found", None)) if rr else None


def _utc(t, fmt="%Y-%m-%dT%H:%M:%SZ"):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime(fmt)


def _save_json(path, d):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _rf_interval(path):
    """airspy_stats's latest interval: (file time, device, rf) for the Airspy whose RF levels
    count, or None without a reading."""
    try:
        with open(path) as f:
            d = json.load(f)
        dev = health_device(d)
        rf = (dev.get("interval") or {}).get("rf") if dev else None
        if d.get("time") is None or not rf or not rf.get("slices") or rf.get("floor_dbfs") is None:
            return None
        return float(d["time"]), dev, rf
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def run_rf_reference(value, state_dir, health_path, proc="/proc", seconds=60,
                     ask=input, say=print, clock=time.time, nap=time.sleep):
    """sudo fa-funnel --rf-reference measure | <dBFS> | none. Returns the exit status."""
    path = os.path.join(state_dir, RF_REF_FILE)
    mark = os.path.join(state_dir, RF_MEASURING_FILE)
    v = str(value).strip().lower()
    found = decoder_settings(proc)
    name, gain = decoder_gain(found)
    try:
        os.makedirs(state_dir, exist_ok=True)
        if v == "none":
            try:
                os.remove(path)
            except FileNotFoundError:
                say("There was no receiver reference to remove.")
                return 0
            append_note(state_dir, "notes.csv", "Receiver reference removed", "note")
            say("Receiver reference removed.")
            return 0
        if gain_is_auto(name, gain):
            say(f"{name} runs automatic gain, which changes the tuner's gain as the input changes, so a "
                "reading with the terminator wouldn't be the Airspy's own noise at your operating gain. "
                + ("Set a fixed gain such as GAIN=19 in /etc/default/airspy_adsb, restart airspy_adsb and the "
                   "decoder it feeds, wait a minute, then measure again." if str(name).startswith("airspy_adsb")
                   else "Set a fixed gain, restart the decoder, wait a minute, then measure again.")
                + " Nothing saved.")
            return 1
        got = _rf_interval(health_path) if health_path and health_path.lower() != "none" else None
        if v != "measure":
            try:
                dbfs = float(value)
            except ValueError:
                say("--rf-reference takes measure, a level in dBFS such as -61.5, or none.")
                return 2
            if not -120 < dbfs < 0:
                say(f"{dbfs:g} dBFS is out of range: the Airspy's noise level reads between about -120 and 0 dBFS.")
                return 2
            rate = got[1].get("rate_hz") if got else None
            _save_json(path, {"dbfs": round(dbfs, 2), "how": "entered", "serial": None, "gain": gain,
                              "decoder": name, "rate_hz": rate, "time_utc": _utc(clock())})
            append_note(state_dir, "notes.csv", f"Receiver reference set by hand: {dbfs:.1f} dBFS", "note")
            at = ", ".join(x for x in (name, gain, _msps(rate) if rate else None) if x)
            say(f"Saved: {dbfs:.1f} dBFS, entered by hand" + (f", for {at}" if at else "") + ".")
            if got:
                above = got[2]["floor_dbfs"] - dbfs
                say(f"The noise level is {got[2]['floor_dbfs']:.1f} dBFS now, {above:.1f} dB above it.")
            return 0
    except PermissionError as e:
        say(f"Not allowed to write in {state_dir} ({e.strerror}): run it with sudo.")
        return 1

    # measure
    if not got:
        say(f"No RF levels in {health_path}. Measuring needs the custom Airspy R2 firmware (patch 0012 "
            "or later) with airspy_stats -j running, and the decoder streaming from the Airspy.")
        return 1
    t_live, dev, rf = got
    serial, rate = dev.get("serial"), dev.get("rate_hz")
    live_floor = float(rf["floor_dbfs"])
    step = float((dev.get("interval") or {}).get("seconds") or 10)
    at = ", ".join(x for x in (name, gain, _msps(rate) if rate else None) if x)
    say(f"Airspy …{str(serial)[-4:]}" + (f" ({at})" if at else "") + f": noise level {live_floor:.1f} dBFS now.")

    def collect(after, need):
        """airspy_stats's intervals that started after `after`, until they cover `need` seconds."""
        out, seen, deadline = [], t_live, clock() + need + 3 * step + 30
        while clock() < deadline:
            g = _rf_interval(health_path)
            if g and g[0] != seen:
                seen = g[0]
                secs = float((g[1].get("interval") or {}).get("seconds") or step)
                if g[1].get("serial") != serial:
                    raise RuntimeError("the Airspy changed partway through")
                if g[0] - secs >= after:
                    out.append((secs, g[2]))
                    say(f"  noise level {g[2]['floor_dbfs']:.1f} dBFS, busiest 1% {g[2]['top_dbfs']:.1f} dBFS")
                    if sum(x[0] for x in out) >= need:
                        return out
            nap(1)
        return out

    try:
        _save_json(mark, {"pid": os.getpid(), "started_utc": _utc(clock())})
    except PermissionError as e:
        say(f"Not allowed to write in {state_dir} ({e.strerror}): run it with sudo.")
        return 1
    saved = False
    try:
        say("fa-funnel leaves RF levels out of its hours until this finishes. Decoding stops while the antenna is off.")
        ask("Unscrew the antenna cable from the Airspy and fit the 50-ohm terminator, then press Enter: ")
        t0 = clock()
        say(f"Measuring for {seconds} s…")
        got = collect(t0, seconds)
        if len(got) < 2:
            say("Too few readings from airspy_stats. Nothing saved.")
            return 1
        n = sum(int(r["slices"]) for _, r in got)
        floor = sum(float(r["floor_dbfs"]) * int(r["slices"]) for _, r in got) / n
        top = sum(float(r["top_dbfs"]) * int(r["slices"]) for _, r in got) / n
        spread = max(float(r["floor_dbfs"]) for _, r in got) - min(float(r["floor_dbfs"]) for _, r in got)
        if top - floor > 3.0:
            say(f"Signals are still coming in: the busiest 1% sits {top - floor:.1f} dB above the noise level, "
                "so the antenna seems to be connected still. Nothing saved.")
            return 1
        _save_json(path, {"dbfs": round(floor, 2), "how": "measured", "serial": serial, "gain": gain,
                          "decoder": name, "rate_hz": rate, "time_utc": _utc(t0),
                          "seconds": round(sum(s for s, _ in got), 1), "spread_db": round(spread, 2)})
        saved = True
        append_note(state_dir, "notes.csv", f"Receiver reference measured with a 50-ohm terminator: "
                    f"{floor:.1f} dBFS (antenna off for it)", "note", when=t0)
        say(f"Saved: the Airspy's own noise level is {floor:.1f} dBFS.")
        if spread > 0.5:
            say(f"It moved {spread:.1f} dB between readings; measuring again would firm it up.")
        above = live_floor - floor
        cost = receiver_cost_text(above)
        say(f"Before the terminator, the noise level sat {above:.1f} dB above it"
            + (f": the Airspy's own noise costs {cost} of sensitivity (the low end at the Airspy's specified "
               f"{AIRSPY_SPEC_NF_DB:g} dB noise figure, the high end the most it can cost)." if cost else "."))
        while True:
            ask("Reconnect the antenna cable, then press Enter: ")
            back = collect(clock(), 0.1)
            if not back:
                say("No reading from airspy_stats yet.")
                continue
            f_back = float(back[-1][1]["floor_dbfs"])
            if f_back - floor < 1.0 and above >= 1.0:
                say(f"The noise level is still {f_back:.1f} dBFS, the terminator's level: check the antenna cable is on.")
                continue
            say(f"Antenna back: noise level {f_back:.1f} dBFS, {f_back - floor:.1f} dB above the Airspy's own.")
            return 0
    except KeyboardInterrupt:
        say("\nStopped. " + ("The reference was saved. " if saved else "Nothing saved. ")
            + "Reconnect the antenna cable if it's still off.")
        return 130
    except (RuntimeError, OSError) as e:
        say(f"Stopped: {e}. " + ("The reference was saved." if saved else "Nothing saved."))
        return 1
    finally:
        try:
            os.remove(mark)
        except OSError:
            pass


def make_handler(col, state_dir, col978=None, mlog=None, airspy=None, health=None):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, ctype, body, shared=False, filename=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if filename:                        # the name a browser saves the file under
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            if shared:                          # read-only data another fa-funnel page may compare against
                self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", PAGE.encode())
            elif path == "/data.json":
                snap = col.snapshot()
                if mlog:
                    snap["mlat"] = mlog.snapshot(col.period)
                if col978:
                    snap["uat"] = col978.snapshot(with_notes=False)
                hl = health.read() if health else None
                if hl:
                    snap["health"] = hl         # so a comparison site can show it too
                    snap["rf_reference"] = rf_reference_status(col, hl)
                self._send(200, "application/json", json.dumps(snap).encode(), shared=True)
            elif path == "/live.json":
                live = col.live_snapshot()
                live["source_name"] = source_name()
                if airspy:
                    live["airspy"] = airspy.read()
                w = getattr(col, "decoder_watch", None)
                if w and w.seen is not None:
                    live["decoder"] = {"name": w.seen, "ever": w.ever, "settings": w.settings}
                if col978:
                    live["uat"] = col978.live_snapshot()
                hl = health.read() if health else None
                if hl:
                    live["health"] = hl
                    live["rf_reference"] = rf_reference_status(col, hl)
                self._send(200, "application/json", json.dumps(live).encode(), shared=True)
            elif path == "/stations.json" and col978:
                # same-origin only: station distances would give away the receiver's location
                body = json.dumps(col978.stations_snapshot(receiver_location(col))).encode()
                self._send(200, "application/json", body)
            elif path in ("/hourly.csv", "/daily.csv", "/uat_hourly.csv", "/uat_daily.csv", "/mlat.csv"):
                try:
                    with open(os.path.join(state_dir, path[1:]), "rb") as f:
                        body = f.read()
                except OSError:
                    fields = (FIELDS_978 if path.startswith("/uat_") else
                              MLAT_FIELDS if path == "/mlat.csv" else FIELDS)
                    body = (",".join(fields) + "\n").encode()
                self._send(200, "text/csv; charset=utf-8", body,
                           filename=csv_download_name(col.site, path[1:]))
            else:
                self._send(404, "text/plain", b"not found\n")

        def log_message(self, *args):
            pass

    return Handler


# ---------------------------------------------------------------- --check

def read_aircraft_json(path):
    """The decoder's aircraft.json: (time, {hex: aircraft}), or None if it can't be read."""
    try:
        with open(path) as f:
            d = json.load(f)
        return float(d["now"]), {a["hex"]: a for a in d["aircraft"] if "messages" in a}
    except (OSError, ValueError, KeyError, TypeError):
        return None


CHECK_SNAP_EVERY = 30      # seconds between aircraft.json readings during --check


def per_plane_rates(snaps):
    """Messages per second for each aircraft, from aircraft.json snapshots taken during the
    run. Each aircraft's messages and time are added up over the intervals in which it was
    current at both ends, so aircraft that came and went during a long run count for the
    time they were there. An aircraft needs at least one full interval to be listed. readsb
    counts a message for an aircraft only once it has tied it to that aircraft, so these
    are verified messages. Returns (seconds covered, [(rate, is_adsb)]) or None."""
    snaps = [x for x in snaps if x]
    if len(snaps) < 2 or snaps[-1][0] <= snaps[0][0]:
        return None
    acc = {}
    for a, b in zip(snaps, snaps[1:]):
        span = b[0] - a[0]
        if span <= 0:
            continue
        for hx, x in b[1].items():
            y = a[1].get(hx)
            if (y is not None and x.get("seen", 99) < 10 and y.get("seen", 99) < 10
                    and x["messages"] >= y["messages"]):
                e = acc.setdefault(hx, [0, 0.0, False])
                e[0] += x["messages"] - y["messages"]
                e[1] += span
                # dump1090-fa leaves "type" out for the commonest kind, adsb_icao (readsb always gives it)
                e[2] = e[2] or str(x.get("type", "adsb_icao")).startswith(("adsb", "adsr"))
    return snaps[-1][0] - snaps[0][0], [(m / t, adsb) for m, t, adsb in acc.values() if t > 0]


def run_check(host, port, faup_override, secs, aircraft_json=None):
    """Watch the decoder (readsb or dump1090-fa) and a faup1090 copy side by side for secs
    seconds and print a summary."""
    dec = source_name()
    if not aircraft_json:
        aircraft_json = default_aircraft_json()
    from collections import Counter
    out = {}
    snap0 = read_aircraft_json(aircraft_json)

    def rs():
        try:
            sock = socket.create_connection((host, port), timeout=5)
        except OSError as e:
            out["rs_err"] = str(e)
            return
        sock.settimeout(1.0)
        frames, unv, df11, df11_addr, ac = Counter(), Counter(), Counter(), Counter(), {}
        es_addr = Counter()                     # DF17/DF18 addresses and how often each was heard
        df11_code = {}                          # address -> [interrogator 0, other interrogator]
        heard = {}                              # counted aircraft -> [first, last] time heard
        reader, dec, rules, zrules = BeastReader(), RsDecoder(), FaupRules(), FaupRules(zero_iid=True)
        s1090, s1090_tally = S1090Rules(), {}  # stream1090's checks replayed; type -> Counter of verdicts
        agree = AgreeCheck()                  # replies' altitudes and identity codes against the aircraft's own
        end = time.time() + secs
        while time.time() < end:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                continue
            if not data:
                break
            now = time.time()
            for t, fr in reader.feed(data):
                if t == 0x31:
                    frames["Mode A/C"] += 1
                    continue
                if int.from_bytes(fr[0:6], "big") == MLAT_MAGIC:
                    frames["MLAT results"] += 1
                    continue
                msg = fr[7:]
                df = msg[0] >> 3
                frames["DF%d" % df] += 1
                rules.feed(msg, now)
                zrules.feed(msg, now)
                verdict = s1090.feed(msg, int.from_bytes(fr[0:6], "big"), now)
                if df in (17, 18) and len(msg) == 14 and not (df == 18 and msg[0] & 7 == 4):
                    h = "%02X%02X%02X" % (msg[1], msg[2], msg[3])
                    es_addr[("~" + h) if df == 18 and msg[0] & 7 in (1, 3, 5) else h] += 1
                if df == 11 and len(msg) == 7:
                    r = crc24(msg[:4]) ^ int.from_bytes(msg[4:7], "big")
                    df11["bad checksum" if r & 0xFFFF80 else "interrogator 0" if r == 0 else "other interrogator"] += 1
                    df11_addr["%02X%02X%02X" % (msg[1], msg[2], msg[3])] += 1
                    if not r & 0xFFFF80:
                        df11_code.setdefault("%02X%02X%02X" % (msg[1], msg[2], msg[3]), [0, 0])[r != 0] += 1
                x = dec.decode(t, fr, now)
                if x is UNVERIFIED:
                    unv["DF%d" % df] += 1
                elif x:
                    if verdict:
                        s1090_tally.setdefault(df, Counter())[verdict] += 1
                    ac[x[0]] = ac.get(x[0], False) or x[1]
                    h = heard.get(x[0])
                    if h:
                        h[1] = now
                    else:
                        heard[x[0]] = [now, now]
                agree.feed(msg, s1090.last_t, bool(x) and x is not UNVERIFIED)
            dec.expire(now)
        sock.close()
        out["rs"] = (frames, unv, df11, df11_addr, ac, es_addr)
        out["rs_more"] = (df11_code, heard)
        out["rules"] = rules
        out["zrules"] = zrules
        out["s1090"] = (s1090, s1090_tally)
        out["agree"] = agree

    def fa():
        cmd = shlex.split(faup_override) if faup_override else find_faup_cmd()
        if not cmd:
            out["fa_err"] = "PiAware's faup1090 is not running, so its command line is unknown"
            return
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        except OSError as e:
            out["fa_err"] = str(e)
            return
        timer = threading.Timer(secs, p.terminate)
        timer.start()
        lines, addrtypes, sources, ac, maybe_other, with_pos, pos_lines = 0, Counter(), Counter(), {}, {}, set(), 0
        n_rep, with_data, last_pos, repeats = Counter(), set(), {}, 0
        for line in p.stdout:
            x = parse_faup(line)
            if not x:
                continue
            lines += 1
            f = line.rstrip("\n").split("\t")
            d = dict(zip(f[0::2], f[1::2]))
            addrtypes[d.get("addrtype", "(not given)")] += 1
            for k, v in d.items():
                parts = v.rsplit(" ", 2)
                if k not in ("_v", "clock", "hexid", "addrtype") and len(parts) == 3 and parts[1].isdigit():
                    sources[parts[2]] += 1
            hexid, adsb = x[0], x[1]
            ac[hexid] = ac.get(hexid, False) or adsb
            n_rep[hexid] += 1
            if x[3] and any(x[3].values()):
                with_data.add(hexid)
            if x[2]:
                with_pos.add(hexid)
                pos_lines += 1
                if x[4] is not None:            # the same test as the service's (Collector._repeat)
                    prev = last_pos.get(hexid)
                    if prev is not None and x[6] is not None and x[6] == prev[1] and x[4] <= prev[0] + 1:
                        repeats += 1
                        last_pos[hexid] = (max(prev[0], x[4]), prev[1])
                    else:
                        last_pos[hexid] = (x[4], x[6])
            kept = maybe_other.setdefault(hexid, [])
            if len(kept) < 2:
                kept.append(line.strip())
        timer.cancel()
        p.wait()
        samples = [ln for h, kept in maybe_other.items() if h not in with_pos for ln in kept][:6]
        out["fa"] = (lines, addrtypes, sources, ac, samples, with_pos, pos_lines)
        out["fa_more"] = (n_rep, with_data, repeats)

    print(f"fa-funnel {VERSION}: watching {dec} ({host}:{port}) and a faup1090 copy for {secs} seconds...", flush=True)
    threads = [threading.Thread(target=rs), threading.Thread(target=fa)]
    for t in threads:
        t.start()
    snaps, start = [snap0], time.time()
    while time.time() < start + secs:          # read aircraft.json every 30 s while the run lasts
        time.sleep(max(0.0, min(CHECK_SNAP_EVERY, start + secs - time.time())))
        snaps.append(read_aircraft_json(aircraft_json))
    for t in threads:
        t.join(secs + 30)

    def show(title, counter, total=None):
        print(f"  {title}")
        for k, v in sorted(counter.items(), key=lambda kv: -kv[1]):
            share = f"  ({100 * v / total:.1f}%)" if total else ""
            print(f"    {k:<22}{v:>10,}{share}")

    print(f"\n{dec}")
    if "rs_err" in out:
        print(f"  could not connect: {out['rs_err']}")
    elif "rs" in out:
        frames, unv, df11, df11_addr, ac, es_addr = out["rs"]
        total = sum(v for k, v in frames.items() if k.startswith("DF"))
        print(f"  Mode S frames: {total:,} ({total / secs:,.0f}/s), "
              f"{sum(unv.values()):,} not tied to a known aircraft")
        df11_code, heard = out.get("rs_more", ({}, {}))
        # aircraft present on average: each counted aircraft from first to last time it was heard
        present = sum(max(1.0, b - a) for a, b in heard.values()) / secs if heard else len(ac)
        n_ac = max(1.0, min(present, len(ac)) if heard else len(ac))
        print(f"    {'type':<14}{'frames':>10}{'share':>9}{'unverified':>13}{'of type':>9}{'verified/s':>12}{'per aircraft/s':>16}")
        for k, v in sorted(((k, v) for k, v in frames.items() if k.startswith("DF")), key=lambda kv: -kv[1]):
            u = unv.get(k, 0)
            vs = (v - u) / secs
            print(f"    {k:<14}{v:>10,}{100 * v / total:>8.1f}%{u:>13,}{100 * u / v:>8.1f}%{vs:>12,.1f}{vs / n_ac:>16.3f}")
        print(f"    verified = frames tied to a known aircraft; per aircraft = verified/s over the {n_ac:,.1f} aircraft"
              f" present on average ({len(ac):,} counted over the run, each from first to last heard)")
        other = {k: v for k, v in frames.items() if not k.startswith("DF")}
        if other:
            show("also:", Counter(other))
        if df11:
            once = sum(1 for v in df11_addr.values() if v == 1)
            show("DF11 checksum:", df11, sum(df11.values()))
            print(f"    {len(df11_addr):,} different DF11 addresses, {once:,} of them heard only once")
            groups = {"ADS-B": [0, 0, 0], "Mode S only": [0, 0, 0], "not counted": [0, 0, 0]}
            for h, (z, o) in df11_code.items():
                g = groups["not counted" if h not in ac else "ADS-B" if ac[h] else "Mode S only"]
                g[0] += 1; g[1] += o; g[2] += z
            print(f"  DF11 by kind of aircraft (checksum good):")
            print(f"    {'':<14}{'addresses':>10}{'other interrogator':>27}{'interrogator 0':>25}")
            for name, (n, o, z) in groups.items():
                t = max(1, o + z)
                print(f"    {name:<14}{n:>10,}{o:>17,} ({100 * o / t:5.1f}%){z:>15,} ({100 * z / t:5.1f}%)")
            print("    not counted = DF11 addresses never tied to an aircraft (noise, or heard too briefly)")
        adsb = sum(1 for v in ac.values() if v)
        print(f"  aircraft counted: {len(ac):,} ({adsb:,} ADS-B, {len(ac) - adsb:,} Mode S only)")
        once = sum(1 for v in es_addr.values() if v == 1)
        print(f"  ADS-B (DF17/DF18) addresses: {len(es_addr):,}, {once:,} of them heard only once (not counted)")
        pp = per_plane_rates(snaps)
        if pp and pp[1]:
            def stats(name, rs):
                v = sorted(rs)
                if not v:
                    return f"    {name:<14}   0 aircraft"
                return (f"    {name:<14}{len(v):4d} aircraft   median {statistics.median(v):5.1f}   mean {statistics.mean(v):5.1f}"
                        f"   90th pct {v[min(len(v) - 1, int(0.9 * len(v)))]:5.1f}   max {v[-1]:5.1f}")
            n_snaps = sum(1 for x in snaps if x)
            print(f"  messages per aircraft per second ({dec}'s {aircraft_json}, read {n_snaps} times over"
                  f" {pp[0]:.0f} s; each aircraft over the time it was current; verified only):")
            print(stats("all aircraft", [r for r, _ in pp[1]]))
            print(stats("ADS-B", [r for r, a in pp[1] if a]))
            print(stats("Mode S only", [r for r, a in pp[1] if not a]))
        else:
            print(f"  messages per aircraft per second: not available (could not read {aircraft_json} at least twice)")
    print("\nFlightAware side (faup1090 copy)")
    if "fa_err" in out:
        print(f"  {out['fa_err']}")
    elif "fa" in out:
        lines, addrtypes, sources, ac, samples, with_pos, pos_lines = out["fa"]
        npos = sum(1 for h in ac if h in with_pos)
        n_rep, with_data, repeats = out.get("fa_more", (Counter(), set(), 0))
        print(f"  reports: {lines:,} ({pos_lines:,} with a position, {lines - pos_lines:,} without)")
        if pos_lines:
            print(f"    with a position that repeats the aircraft's previous one: {repeats:,}"
                  f" ({100 * repeats / pos_lines:.1f}% of those with a position)")
        print(f"  aircraft: {len(ac):,} ({npos:,} with a position, {len(ac) - npos:,} without)")
        nopos = [h for h in ac if h not in with_pos]
        if nopos:
            print(f"    without a position: {sum(1 for h in nopos if n_rep[h] == 1):,} with 1 report,"
                  f" {sum(1 for h in nopos if 2 <= n_rep[h] <= 4):,} with 2-4,"
                  f" {sum(1 for h in nopos if h.startswith('~')):,} non-ICAO,"
                  f" {sum(1 for h in nopos if h not in with_data):,} with no identity, altitude, speed or squawk")
        print("    FlightAware's stats page shows nearly the same ADS-B aircraft as those with a position;"
              " its Other is lower than those without (see the guide)")
        show("addrtype field:", addrtypes, lines)
        show("source letters on data fields:", sources)
        if "rs" in out:
            es_addr = out["rs"][5]
            missing = {h: n for h, n in es_addr.items() if h not in ac}
            if missing:
                single = sum(1 for n in missing.values() if n == 1)
                print(f"  ADS-B addresses {dec} heard that faup1090 never reported: {len(missing):,} "
                      f"({single:,} heard only once, {len(missing) - single:,} more than once)")
                repeat = sorted(((n, h) for h, n in missing.items() if n > 1), reverse=True)[:8]
                if repeat:
                    print("    heard more than once but never reported: " +
                          ", ".join(f"{h} ({n} msgs)" for n, h in repeat))
        if samples:
            print("  sample reports from aircraft without a position (Other):")
            for line in samples:
                print("    " + line[:300])
        else:
            print("  every aircraft reported had a position")
    if "rs" in out and "fa" in out and out.get("rules"):
        report_unreported(out["rs"][4], out["fa"][3], out["rules"], out.get("zrules"))
    if "rs" in out and out.get("s1090"):
        report_s1090(out["rs"][4], *out["s1090"])
    if "rs" in out and out.get("agree"):
        report_agree(out["agree"])
    print()


def report_unreported(rs_ac, fa_ac, rules, zrules=None):
    """Sort the aircraft readsb counted by why faup1090 did or didn't report them, using the
    replay of faup1090's own rules (FaupRules)."""
    print()
    print(f"Why aircraft weren't reported (faup1090's own rules replayed on {source_name()}'s messages)")
    groups = [("ADS-B", [h for h in rs_ac if rs_ac[h]]), ("Mode S only", [h for h in rs_ac if not rs_ac[h]])]
    print(f"    {'':<34}{'ADS-B':>10}{'Mode S only':>14}")
    rows = [
        (f"aircraft {source_name()} counted", lambda h: True),
        ("  reported by faup1090", lambda h: h in fa_ac),
        ("  not reported:", lambda h: h not in fa_ac),
        ("    never learned", lambda h: h not in fa_ac and h not in rules.learned),
        ("    learned, never reliable", lambda h: h not in fa_ac and h in rules.learned and h not in rules.reliable),
        ("    reliable, still not reported", lambda h: h not in fa_ac and h in rules.reliable),
    ]
    if zrules:      # the same rules again, with every clean DF11 taken as code 0
        base = lambda h: h not in fa_ac and h not in rules.reliable    # never learned, or never reliable
        rows += [
            ("  with radar-triggered DF11s passed", None),
            ("  on as code 0, those never learned", None),
            ("  or never reliable would be:", None),
            ("    reliable, so reported", lambda h: base(h) and h in zrules.reliable),
            ("    learned, still not reliable", lambda h: base(h) and h in zrules.learned and h not in zrules.reliable),
            ("    still never learned", lambda h: base(h) and h not in zrules.learned),
        ]
    for name, test in rows:
        if test is None:
            print(f"    {name}")
            continue
        print(f"    {name:<34}" + "".join(f"{sum(1 for h in hs if test(h)):>{w},}" for (_, hs), w in zip(groups, (10, 14))))
    print("    never learned = no clean ADS-B message and no clean DF11 with interrogator code 0, the only")
    print("      messages faup1090 learns a new address from; its other replies were rejected")
    print("    learned, never reliable = fewer than 2 clean ADS-B, 3 clean code-0 DF11 or 5 accepted messages")
    print("      before faup1090 forgot it (60 s after its last accepted message)")
    print("    reliable, still not reported = not explained by these rules (the replay's limits; see the guide)")
    if zrules:
        print("    with radar-triggered DF11s passed on as code 0 = a what-if: the same rules replayed with every")
        print("      clean DF11 taken as code 0, as a decoder that zeroes the interrogator code passes them on")
    for label, test in (("never learned", lambda h: h not in rules.learned),
                        ("learned, never reliable", lambda h: h in rules.learned and h not in rules.reliable)):
        ex = sorted((h for h in rs_ac if h not in fa_ac and test(h)),
                    key=lambda h: -sum(rules.rejected.get(h, Counter()).values()) - rules.accepted[h])[:4]
        if ex:
            print(f"    examples, {label}:")
            for h in ex:
                rj = rules.rejected.get(h, Counter())
                parts = [f"{n} accepted"] if (n := rules.accepted[h]) else []
                parts += [f"{n} rejected {why}" for why, n in rj.most_common(6)]
                tail = " (reported if codes were zeroed)" if zrules and h in zrules.reliable else ""
                print(f"      {h}  " + ", ".join(parts or ["no messages faup1090 could use"]) + tail)
    extra = [h for h in fa_ac if h not in rs_ac]
    if extra:
        print(f"    reported by faup1090 but not counted by {source_name()}'s side here: {len(extra):,}")


def report_agree(agree):
    """Do the counted address/parity replies carry the aircraft's own altitude and identity code?"""
    print()
    print("Do the replies carry the aircraft's own altitude and identity code? (no decoder's checks involved)")
    pct = lambda n, d: f"{100 * n / d:.1f}%" if d else "-"
    A = AgreeCheck
    alt = [df for df in A.ALT_TYPES if agree.alt[df]]
    if alt:
        print("  altitude, against the aircraft's ADS-B barometric altitude in the 5 s before")
        print(f"    {'type':<7}{'counted':>11}{'within 200 ft':>15}{'200-2,000 ft':>14}{'over 2,000 ft':>15}"
              f"{'not decodable':>15}{'no ADS-B alt.':>15}")
        for df in alt:
            c = agree.alt[df]; n = sum(c.values())
            bad = c["all zeros"] + c["metric"] + c["invalid Gillham"]
            print(f"    {'DF%d' % df:<7}{n:>11,}{pct(c['near'], n):>15}{pct(c['mid'], n):>14}{pct(c['far'], n):>15}"
                  f"{pct(bad, n):>15}{pct(c['no ADS-B altitude'], n):>15}")
        parts = []
        for df in alt:
            c = agree.alt[df]; n = sum(c.values())
            if c["all zeros"] + c["metric"] + c["invalid Gillham"]:
                parts.append(f"DF{df} all zeros {pct(c['all zeros'], n)}, metric {pct(c['metric'], n)},"
                             f" invalid Gillham {pct(c['invalid Gillham'], n)}")
        if parts:
            print("  not decodable, by altitude field:")
            for x in parts:
                print("    " + x)
    rows, n5, n21, na = agree.identity()
    if any(sum(b.values()) for _, _, b in rows):
        print(f"  identity code, against the code the aircraft sends most often in DF5 ({n5:,} aircraft with 3 or more DF5 replies)")
        print(f"    {'type':<7}{'counted':>11}{'same code':>11}{'1-2 bits differ':>17}{'3+ bits differ':>16}{'no reference':>14}")
        for label, df, b in rows:
            if label != "DF5 code":
                continue
            n = sum(b.values())
            print(f"    {'DF%d' % df:<7}{n:>11,}{pct(b['same'], n):>11}{pct(b['1-2'], n):>17}{pct(b['3+'], n):>16}{pct(b['none'], n):>14}")
        for label, df, b in rows:
            n = sum(b.values()) - b["none"]
            if label == "DF21 code" and n:
                print(f"  DF21, against the code the aircraft sends most often in DF21 ({n21:,} aircraft with 3 or more):"
                      f" same {pct(b['same'], n)}, 1-2 bits differ {pct(b['1-2'], n)}, 3+ bits differ {pct(b['3+'], n)}")
        ads = [(df, b) for label, df, b in rows if label == "ADS-B code" and sum(b.values()) - b["none"]]
        if ads:
            txt = "; ".join(f"DF{df} {sum(b.values()) - b['none']:,} replies: same {pct(b['same'], sum(b.values()) - b['none'])},"
                            f" 1-2 bits differ {pct(b['1-2'], sum(b.values()) - b['none'])},"
                            f" 3+ bits differ {pct(b['3+'], sum(b.values()) - b['none'])}" for df, b in ads)
            print(f"  against the aircraft's ADS-B Mode A code (type code 28; {na:,} aircraft sent one): {txt}")
        else:
            print("  against the aircraft's ADS-B Mode A code: no aircraft heard sent one (type code 28, subtype 1)")
    print(f"    counted = tied to a known aircraft, as in the {source_name()} table above")
    print("    within 200 ft allows for climbs and descents over the 5 s and for 100 ft Gillham steps")
    print("    bits differ = how many of the identity code's 13 bits don't match the reference")


def report_s1090(rs_ac, rules, tally):
    """What stream1090's checks (S1090Rules) would keep of the messages readsb counted."""
    print()
    print("What stream1090 would pass on (its checks replayed on these messages; stream1090 commit cba1556)")
    if not tally:
        print("  no messages counted")
        return
    R = S1090Rules
    pct = lambda n, d: f"{100 * n / d:.1f}%" if d else "-"
    ap = [df for df in (0, 4, 5, 16, 20, 21) if df in tally]
    if ap:
        print(f"    {'type':<8}{'counted':>12}{'would pass':>12}{'not active':>12}{'not trusted':>13}{'altitude/identity check':>25}")
        for df in ap:
            c = tally[df]; n = sum(c.values())
            value = sum(c[k] for k in R.VALUE_CHECK)
            print(f"    {'DF%d' % df:<8}{n:>12,}{pct(c[R.PASS] + c[R.REPEAT], n):>12}{pct(c[R.NOT_ACTIVE], n):>12}"
                  f"{pct(c[R.NOT_TRUSTED], n):>13}{pct(value, n):>25}")
    ex = [df for df in (11, 17, 18) if df in tally]
    if ex:
        print(f"    {'type':<8}{'counted':>12}{'would pass':>12}{'held back':>12}{'no 2nd reply in 2 s':>21}{'screened out':>14}")
        for df in ex:
            c = tally[df]; n = sum(c.values())
            print(f"    {'DF%d' % df:<8}{n:>12,}{pct(c[R.PASS], n):>12}{pct(c[R.HELD_FIRST] + c[R.HELD_CONFIRM], n):>12}"
                  f"{pct(c[R.UNPAIRED], n):>21}{pct(c[R.SCREEN], n):>14}")
    lines = []
    for df in ap:
        c = tally[df]; n = sum(c.values())
        parts = [f"{k} {pct(c[k], n)}" for k in R.VALUE_CHECK if c[k]]
        if parts:
            lines.append(f"    DF{df:<4}" + ", ".join(parts))
    if lines:
        print("  altitude/identity check, by reason (share of the type's counted messages):")
        print("\n".join(lines))
    rep = [f"DF{df} {pct(tally[df][R.REPEAT], sum(tally[df].values()))}" for df in ap if tally[df][R.REPEAT]]
    if rep:
        print("  passed only because the identical frame came again within 2 s (included above): " + ", ".join(rep))
    modes = [h for h, adsb in rs_ac.items() if not adsb and not h.startswith("~")]
    if modes:
        addrs = {h: int(h, 16) for h in modes}
        trusted = [h for h, a in addrs.items() if a in rules.trusted_ever]
        never = [a for h, a in addrs.items() if a not in rules.trusted_ever]
        gaps = [rules.df11.get(a, [0, 0, None, None])[3] for a in never]
        within = sum(1 for g in gaps if g is not None and g <= 2)
        mid = sum(1 for g in gaps if g is not None and 2 < g <= 10)
        far = sum(1 for g in gaps if g is None or g > 10)
        no_code0 = sum(1 for a in never if rules.df11.get(a, [0])[0] == 0)
        print(f"  Mode S only aircraft {source_name()} counted: {len(modes):,}")
        print(f"    trusted by these rules at some point: {len(trusted):,}")
        print(f"    never trusted: {len(never):,} (closest two DF11s within 2 s: {within:,}, 2-10 s apart: {mid:,},"
              f" more than 10 s: {far:,}; {no_code0:,} sent no code-0 DF11)")
    timing = ("the receiver's 12 MHz timestamps" if rules.ts_used and not rules.arrival_used
              else "arrival times" if not rules.ts_used
              else "the receiver's timestamps, then arrival times (timestamps did not track the clock)")
    print(f"  timing from {timing}; address-table collisions: {rules.collisions:,}")
    print(f"    counted = tied to a known aircraft, as in the {source_name()} table above")
    print("    would pass = what stream1090 passes on had it decoded exactly these messages; it says nothing about")
    print("      what stream1090 decodes, and on a receiver already running stream1090 it tells nothing")
    print("    not active = address unseen for 10 s or never in the table; not trusted = trust (30 s) lapsed or never earned")
    print("    altitude/identity check = DF0/4/16/20 more than 2,000 ft from the last altitude, DF5/21 not the identity")
    print("      of the previous identity reply (the first one is held), with no identical frame again within 2 s")
    print("    held back = first sighting of an address, or the DF11 that confirms one; no 2nd reply in 2 s = a DF11")
    print("      with a radar's code, from an untrusted address, not followed by another within 2 s")


# ---------------------------------------------------------------- --capture and --compare

def run_capture(host, port, secs, path):
    """Record readsb's Beast output to a file for secs seconds, starting on the next whole minute,
    so captures started on two receivers within the same minute cover the same time."""
    start = (int(time.time()) // 60 + 1) * 60
    print(f"fa-funnel {VERSION}: recording {source_name()} ({host}:{port}) to {path} for {secs} s, starting "
          + time.strftime("%H:%M:%S UTC", time.gmtime(start)), flush=True)
    time.sleep(max(0.0, start - time.time()))
    try:
        sock = socket.create_connection((host, port), timeout=5)
    except OSError as e:
        print(f"  can't connect to {source_name()}: {e}")
        return 1
    sock.settimeout(1.0)
    total, end = 0, start + secs
    with open(path, "wb") as f:
        while time.time() < end:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                continue
            if not data:
                print(f"  {source_name()} closed the connection early")
                break
            f.write(data)
            total += len(data)
    sock.close()
    print(f"  wrote {total:,} bytes")
    return 0


def read_capture(path):
    """Mode S frames of a Beast capture, sorted by timestamp: (ticks, messages, counted).
    counted = tied to a known aircraft by the same rules as --check (RsDecoder)."""
    with open(path, "rb") as f:
        data = f.read()
    raw, i, n = [], 0, len(data)
    find = data.find
    while True:
        s = find(b"\x1a", i)
        if s < 0 or s + 1 >= n:
            break
        ftype = data[s + 1]
        plen = FRAME_PAYLOAD.get(ftype)
        if plen is None:
            i = s + (2 if ftype == 0x1A else 1)
            continue
        need, j = 7 + plen, s + 2
        chunk = data[j:j + need]
        if b"\x1a" not in chunk:                # the usual case: nothing escaped
            if len(chunk) < need:
                break
            if ftype != 0x31:
                raw.append(chunk)
            i = j + need
            continue
        frame, ok = bytearray(), True
        while len(frame) < need and j < n:
            b = data[j]
            if b == 0x1A:
                if j + 1 < n and data[j + 1] == 0x1A:
                    frame.append(0x1A)
                    j += 2
                    continue
                ok = False
                break
            frame.append(b)
            j += 1
        if ok and len(frame) == need and ftype != 0x31:
            raw.append(bytes(frame))
        i = j
    del data
    magic = MLAT_MAGIC.to_bytes(6, "big")
    raw = [fr for fr in raw if fr[:6] != magic]
    raw.sort()                                  # the 6-byte timestamp comes first, so this is time order
    dec, ts, msgs, counted = RsDecoder(), array("q"), [], bytearray()
    for k, fr in enumerate(raw):
        raw[k] = None                           # keep only one copy of each frame in memory
        tick = int.from_bytes(fr[0:6], "big")
        now = tick / 12e6
        x = dec.decode(0x32 if len(fr) == 14 else 0x33, fr, now)
        ts.append(tick)
        msgs.append(fr[7:])
        counted.append(1 if x and x is not UNVERIFIED else 0)
        if k % 4096 == 0:
            dec.expire(now)
    return ts, msgs, counted


def _median(v):
    v = sorted(v)
    return v[len(v) // 2] if v else 0


class CaptureClock:
    """Maps one capture's timestamps onto the other's, from ADS-B messages found exactly once in
    each (positions and velocities rarely repeat), smoothed over neighbouring anchors so slow
    drift and any step in either decoder's sample count are followed."""
    WINDOW = 15

    def __init__(self, ts_a, msgs_a, ts_b, msgs_b):
        def unique17(ts, msgs):
            seen, first = Counter(), {}
            for t, m in zip(ts, msgs):
                if m[0] >> 3 == 17 and len(m) == 14:
                    seen[m] += 1
                    first.setdefault(m, t)
            return {m: first[m] for m, c in seen.items() if c == 1}
        ua, ub = unique17(ts_a, msgs_a), unique17(ts_b, msgs_b)
        pairs = sorted((ub[m], ua[m] - ub[m]) for m in ua.keys() & ub.keys())
        pairs = pairs[::max(1, len(pairs) // 60000)]
        offs = [o for _, o in pairs]
        w = self.WINDOW
        smooth = [_median(offs[max(0, i - w):i + w + 1]) for i in range(len(offs))]
        keep = [i for i in range(len(offs)) if abs(offs[i] - smooth[i]) <= 240]
        self.tb = [pairs[i][0] for i in keep]
        self.off = [smooth[i] for i in keep]
        self.ta = [t + o for t, o in zip(self.tb, self.off)]
        resid = sorted(abs(offs[i] - smooth[i]) for i in keep)
        self.anchors = len(keep)
        self.spread_us = resid[int(len(resid) * 0.95)] / 12 if resid else 0.0
        self.steps = sum(1 for a, b in zip(self.off, self.off[1:]) if abs(a - b) > 120)

    def b_to_a(self, t):
        i = bisect.bisect_left(self.tb, t)
        if i >= len(self.tb) or (i > 0 and t - self.tb[i - 1] < self.tb[i] - t):
            i -= 1
        return t + self.off[i]

    def a_to_b(self, t):
        i = bisect.bisect_left(self.ta, t)
        if i >= len(self.ta) or (i > 0 and t - self.ta[i - 1] < self.ta[i] - t):
            i -= 1
        return t - self.off[i]


def _match_key(m):
    return m[:4] if m[0] >> 3 == 11 and len(m) == 7 else m       # a decoder may zero DF11's code


def run_compare(path_a, path_b, labels=None):
    """Compare two Beast captures of the same air, frame by frame (see --compare)."""
    TOL, NEAR, CHANCE = 3600, 180, 60000                 # 300 us, 15 us, 5 ms in 12 MHz ticks
    TYPES = (0, 4, 5, 11, 16, 17, 20, 21)
    la, lb = labels or (os.path.splitext(os.path.basename(path_a))[0], os.path.splitext(os.path.basename(path_b))[0])
    ts_a, ms_a, ct_a = read_capture(path_a)
    ts_b, ms_b, ct_b = read_capture(path_b)
    span = lambda ts: (ts[-1] - ts[0]) / 12e6 if ts else 0.0
    print(f"fa-funnel {VERSION} --compare")
    print(f"  A  {la:<14}{len(ts_a):>12,} Mode S frames over {span(ts_a):,.1f} s   ({path_a})")
    print(f"  B  {lb:<14}{len(ts_b):>12,} Mode S frames over {span(ts_b):,.1f} s   ({path_b})")
    clock = CaptureClock(ts_a, ms_a, ts_b, ms_b)
    if clock.anchors < 100:
        print("  can't line up the two clocks: the files share too few ADS-B messages"
              " (recorded at the same time, from the same antenna?)")
        return 1
    print(f"  clocks: lined up on {clock.anchors:,} ADS-B messages found once in each file;"
          f" 95% within {clock.spread_us:.1f} us, {clock.steps} step(s)")

    # exact copies: the same bits (DF11: the same address) within 300 us
    used_a, mate_b = bytearray(len(ts_a)), array("l", [-1]) * len(ts_b)
    resid = {7: [], 14: []}
    na = len(ts_a)
    for j, m in enumerate(ms_b):
        key = _match_key(m)
        p = clock.b_to_a(ts_b[j])
        best = None
        i = bisect.bisect_left(ts_a, p - TOL)
        while i < na and ts_a[i] <= p + TOL:
            o = ms_a[i]
            if not used_a[i] and len(o) == len(m) and (o == m or (len(key) == 4 and o[:4] == key and o[0] >> 3 == 11)):
                d = abs(ts_a[i] - p)
                if best is None or d < best[0]:
                    best = (d, i)
            i += 1
        if best:
            i = best[1]
            used_a[i], mate_b[j] = 1, i
            if len(resid[len(m)]) < 20000:
                resid[len(m)].append(ts_a[i] - p)
    corr = {L: _median(v) for L, v in resid.items()}
    print(f"    short frames sit {corr[7] / 12:+.1f} us and long frames {corr[14] / 12:+.1f} us from that alignment")

    # near copies: unmatched frames of the same type and length within 15 us, with different bits
    def near(ts_from, ms_from, j, ts_to, ms_to, taken, to_time, shift=0):
        m = ms_from[j]
        p = to_time(ts_from[j]) + shift
        lo = bisect.bisect_left(ts_to, p - NEAR)
        best = None
        for i in range(lo, len(ts_to)):
            if ts_to[i] > p + NEAR:
                break
            o = ms_to[i]
            if taken[i] or len(o) != len(m) or o[0] >> 3 != m[0] >> 3:
                continue
            d = bin(int.from_bytes(o, "big") ^ int.from_bytes(m, "big")).count("1")
            if best is None or d < best[0]:
                best = (d, i)
        return best
    pairs, near_a, near_b = [], bytearray(len(ts_a)), bytearray(len(ts_b))
    chance, tried = 0, 0
    taken_a = bytearray(used_a)
    to_a = lambda t, L: clock.b_to_a(t) + corr[L]
    to_b = lambda t, L: clock.a_to_b(t) - corr[L]
    for j in range(len(ts_b)):
        if mate_b[j] >= 0 or not ct_b[j] or ms_b[j][0] >> 3 not in TYPES:
            continue
        L = len(ms_b[j])
        hit = near(ts_b, ms_b, j, ts_a, ms_a, taken_a, lambda t: to_a(t, L))
        tried += 1
        if near(ts_b, ms_b, j, ts_a, ms_a, taken_a, lambda t: to_a(t, L), CHANCE):
            chance += 1
        if hit:
            i = hit[1]
            taken_a[i], near_a[i], near_b[j] = 1, 1, 1
            pairs.append((i, j, hit[0]))
    taken_b = bytearray(1 if (near_b[j] or mate_b[j] >= 0) else 0 for j in range(len(ts_b)))
    for i in range(len(ts_a)):
        if used_a[i] or near_a[i] or not ct_a[i] or ms_a[i][0] >> 3 not in TYPES:
            continue
        L = len(ms_a[i])
        hit = near(ts_a, ms_a, i, ts_b, ms_b, taken_b, lambda t: to_b(t, L))
        if hit:
            j = hit[1]
            taken_b[j], near_a[i], near_b[j] = 1, 1, 1
            pairs.append((i, j, hit[0]))

    # the aircraft's own values: ADS-B altitude (5 s before) and Mode A code, else its usual DF5 code
    alt_ref, code_adsb, code_df5 = {}, {}, {}
    for side, (ts, ms, ct) in enumerate(((ts_a, ms_a, ct_a), (ts_b, ms_b, ct_b))):
        for t, m, c in zip(ts, ms, ct):
            df = m[0] >> 3
            if df in (17, 18) and len(m) == 14 and not (df == 18 and m[0] & 7) \
                    and crc24(m[:11]) == int.from_bytes(m[11:], "big"):
                addr, tc = int.from_bytes(m[1:4], "big"), m[4] >> 3
                tb = clock.a_to_b(t) if side == 0 else t
                if 9 <= tc <= 18:
                    ft = AgreeCheck.adsb_altitude((m[5] << 4) | (m[6] >> 4))
                    lst = alt_ref.setdefault(addr, [])
                    if ft is not None and (not lst or abs(tb - lst[-1][0]) >= 6_000_000):
                        lst.append((tb, ft))            # one every half second is plenty
                elif tc == 28 and m[4] & 7 == 1:
                    code = ((m[5] & 0x1F) << 8) | m[6]
                    if code:
                        code_adsb.setdefault(addr, Counter())[code] += 1
            elif df == 5 and len(m) == 7 and c:
                addr = crc24(m[:4]) ^ int.from_bytes(m[4:], "big")
                code_df5.setdefault(addr, Counter())[((m[2] & 0x1F) << 8) | m[3]] += 1
    for v in alt_ref.values():
        v.sort()
    alt_t = {a: [x[0] for x in v] for a, v in alt_ref.items()}
    code_ref = {a: c.most_common(1)[0][0] for a, c in code_df5.items() if sum(c.values()) >= 3}
    code_ref.update({a: c.most_common(1)[0][0] for a, c in code_adsb.items()})

    def own(m, tb):
        """True / False: does this reply carry the aircraft's altitude or identity code; None: no reference."""
        df = m[0] >> 3
        if df not in (0, 4, 5, 16, 20, 21):
            return None
        k = len(m) - 3
        addr = crc24(m[:k]) ^ int.from_bytes(m[k:], "big")
        field = ((m[2] & 0x1F) << 8) | m[3]
        if df in (5, 21):
            ref = code_ref.get(addr)
            return None if ref is None else field == ref
        lst = alt_t.get(addr)
        if not lst:
            return None
        x = bisect.bisect_right(lst, tb) - 1
        if x < 0 or tb - lst[x] > 5 * 12e6:
            return None
        ft = S1090Rules.altitude(field)
        return ft is not None and abs(ft - alt_ref[addr][x][1]) <= 200

    rows = {df: Counter() for df in TYPES}
    agree = {df: {k: Counter() for k in ("both", "onlyA", "onlyB", "nearA", "nearB")} for df in TYPES}
    for i in range(len(ts_a)):
        df = ms_a[i][0] >> 3
        if df in TYPES and ct_a[i]:
            rows[df]["A"] += 1
            if not used_a[i] and not near_a[i]:
                rows[df]["onlyA"] += 1
                agree[df]["onlyA"][own(ms_a[i], clock.a_to_b(ts_a[i]))] += 1
    for j in range(len(ts_b)):
        df = ms_b[j][0] >> 3
        if df in TYPES and ct_b[j]:
            rows[df]["B"] += 1
            if mate_b[j] >= 0:
                rows[df]["both"] += 1
                agree[df]["both"][own(ms_b[j], ts_b[j])] += 1
            elif not near_b[j]:
                rows[df]["onlyB"] += 1
                agree[df]["onlyB"][own(ms_b[j], ts_b[j])] += 1
    dists = {df: [] for df in TYPES}
    same_addr = Counter()
    for i, j, d in pairs:
        df = ms_b[j][0] >> 3
        rows[df]["near"] += 1
        dists[df].append(d)
        agree[df]["nearA"][own(ms_a[i], clock.a_to_b(ts_a[i]))] += 1
        agree[df]["nearB"][own(ms_b[j], ts_b[j])] += 1
        if df in (0, 4, 5, 16, 20, 21):
            k = len(ms_a[i]) - 3
            if crc24(ms_a[i][:k]) ^ int.from_bytes(ms_a[i][k:], "big") == crc24(ms_b[j][:k]) ^ int.from_bytes(ms_b[j][k:], "big"):
                same_addr[df] += 1

    print()
    print("Counted frames (tied to a known aircraft in their own file), matched between the files")
    print(f"    {'type':<6}{'A counted':>11}{'B counted':>11}{'in both':>11}{'only A':>10}{'only B':>10}{'near copies':>13}")
    for df in TYPES:
        r = rows[df]
        if r["A"] or r["B"]:
            print(f"    {'DF%d' % df:<6}{r['A']:>11,}{r['B']:>11,}{r['both']:>11,}{r['onlyA']:>10,}{r['onlyB']:>10,}{r['near']:>13,}")
    pct_chance = 100 * chance / tried if tried else 0.0
    print("    in both = the same bits within 300 us (DF11: the same address, as a decoder may zero its code)")
    print("    near copy = an unmatched frame of the same type within 15 us in the other file, with different bits;")
    print(f"      {pct_chance:.1f}% of frames find one by chance (the same search 5 ms away)")
    print()
    print("Share carrying the aircraft's own altitude or identity code (of those with one to compare; count in brackets)")
    print(f"    {'type':<6}{'in both':>17}{'only A':>17}{'only B':>17}{'near, A version':>19}{'near, B version':>19}")
    def cell(c):
        n = c[True] + c[False]
        return f"{100 * c[True] / n:.1f}% ({n:,})" if n else "-"
    for df in (0, 4, 5, 16, 20, 21):
        a = agree[df]
        if any(sum(a[k].values()) for k in a):
            print(f"    {'DF%d' % df:<6}{cell(a['both']):>17}{cell(a['onlyA']):>17}{cell(a['onlyB']):>17}"
                  f"{cell(a['nearA']):>19}{cell(a['nearB']):>19}")
    print("    own altitude = within 200 ft of the aircraft's ADS-B altitude in the 5 s before; own identity code ="
          " its ADS-B Mode A code, or the code it sends most often in DF5")
    lines = []
    for df in TYPES:
        if dists[df]:
            ap = f", both versions give the same address {100 * same_addr[df] / len(dists[df]):.0f}%" if df in (0, 4, 5, 16, 20, 21) else ""
            lines.append(f"    DF{df:<4}{len(dists[df]):>8,} pairs, bits that differ: median {_median(dists[df])}{ap}")
    if lines:
        print()
        print("Near copies")
        print("\n".join(lines))
    print()
    print("  A frame in only one file can be a reply the other decoder didn't hear, or heard and didn't pass on.")
    return 0


# ---------------------------------------------------------------- main

def start_event(state_dir):
    """"fa-funnel <version> started", or "fa-funnel updated to <version>" when the state
    directory was last used by another version (or by one from before version numbers)."""
    path = os.path.join(state_dir, "version")
    try:
        with open(path) as f:
            prev = f.read().strip()
    except OSError:
        prev = "unversioned" if os.path.exists(os.path.join(state_dir, "hourly.csv")) else None
    try:
        with open(path, "w") as f:
            f.write(VERSION + "\n")
    except OSError:
        pass
    return f"fa-funnel updated to {VERSION}" if prev and prev != VERSION else f"fa-funnel {VERSION} started"


def main():
    ap = argparse.ArgumentParser(description="Compare what readsb or dump1090-fa (and dump978-fa, on 978 MHz) decodes with what PiAware reports to FlightAware.")
    ap.add_argument("--version", action="version", version=f"fa-funnel {VERSION}")
    ap.add_argument("--decoder-host", "--readsb-host", dest="readsb_host", default="127.0.0.1", metavar="HOST",
                    help="host of the decoder, readsb or dump1090-fa (default 127.0.0.1)")
    ap.add_argument("--decoder-port", "--readsb-port", dest="readsb_port", type=int, default=30005, metavar="PORT",
                    help="the decoder's Beast output port (default 30005)")
    ap.add_argument("--decoder-name", metavar="NAME",
                    help="the decoder's name on the page and in the log (default: the one found running, "
                         "readsb or dump1090-fa; \"decoder\" if none is found or it runs on another computer)")
    ap.add_argument("--faup-cmd", help="faup1090 command to run (default: copy PiAware's)")
    ap.add_argument("--uat-host", default="127.0.0.1", help="dump978-fa host, for 978 MHz (default 127.0.0.1)")
    ap.add_argument("--uat-port", type=int, default=30978, help="dump978-fa raw output port (default 30978)")
    ap.add_argument("--faup978-cmd", help="faup978 command to run (default: copy PiAware's)")
    ap.add_argument("--no-uat", action="store_true", help="leave 978 MHz out entirely")
    ap.add_argument("--no-mlat", action="store_true", help="don't read MLAT sync from PiAware's log")
    ap.add_argument("--airspy-stats", default="/run/airspy_adsb/stats.json", metavar="PATH",
                    help="airspy_adsb's stats file, for the lost-buffers chip, shown while airspy_adsb runs "
                         "(default: %(default)s; none to turn off)")
    ap.add_argument("--airspy-health", default="/run/airspy-stats/stats.json", metavar="PATH",
                    help="airspy_stats's JSON file (airspy_stats -j, custom Airspy R2 firmware), for the "
                         "Airspy health card (default: %(default)s; none to turn off)")
    ap.add_argument("--rf-reference", metavar="measure|DBFS|none",
                    help="the Airspy's own noise level, for the page's noise figures: measure walks you "
                         "through fitting a 50-ohm terminator in place of the antenna for a minute; or give "
                         "a level in dBFS measured elsewhere; none removes it. Run with sudo, then exit")
    ap.add_argument("--rf-seconds", type=int, default=60, help=argparse.SUPPRESS)    # testing only
    ap.add_argument("--mlat-log-cmd", help=argparse.SUPPRESS)                        # testing only
    ap.add_argument("--state-dir", default=os.environ.get("STATE_DIRECTORY", "/var/lib/fa-funnel"),
                    help="where the CSV files and state live (default /var/lib/fa-funnel)")
    ap.add_argument("--listen", default="0.0.0.0", help="web page address (default all interfaces)")
    ap.add_argument("--port", type=int, default=8091, help="web page port (default 8091)")
    ap.add_argument("--keep-days", type=int, default=0,
                    help="days of hourly rows to keep, in hourly.csv, uat_hourly.csv and mlat.csv (default 0 = keep everything)")
    ap.add_argument("--keep-daily-days", type=int, default=0,
                    help="days of daily rows to keep, in daily.csv and uat_daily.csv (default 0 = keep everything)")
    ap.add_argument("--name", help="site name at the start of the page title (default: this computer's hostname)")
    ap.add_argument("--peer", action="append", metavar="URL",
                    help="another fa-funnel page to compare with, e.g. http://otherbox:8091; repeat for more, "
                         "or list them in the peers file; the page's Compare with menu picks one")
    ap.add_argument("--peers-file", default=PEERS_FILE, metavar="PATH",
                    help="comparison sites, one per line as a URL and an optional name; read again when it "
                         "changes (default: %(default)s; none to ignore it)")
    ap.add_argument("--note", help="add a note to the charts and exit, e.g. --note \"switched to stream1090\"")
    ap.add_argument("--at", help="time for --note, in UTC: 2026-12-04T14:00Z or 14:00 (default now)")
    ap.add_argument("--check", type=int, metavar="SECONDS",
                    help="watch the decoder and a faup1090 copy for SECONDS, print what was seen (1090 MHz only), and exit")
    ap.add_argument("--capture", nargs=2, metavar=("SECONDS", "FILE"),
                    help="record the decoder's Beast output to FILE for SECONDS, starting on the next whole minute, and exit")
    ap.add_argument("--compare", nargs=2, metavar=("FILE_A", "FILE_B"),
                    help="compare two --capture files of the same air, frame by frame, and exit")
    ap.add_argument("--labels", metavar="A,B", help="names for the two files in --compare (default: the file names)")
    ap.add_argument("--aircraft-json", metavar="PATH",
                    help="the decoder's aircraft.json, for --check's messages per aircraft (default: the running "
                         "decoder's, /run/readsb/aircraft.json or /run/dump1090-fa/aircraft.json)")
    ap.add_argument("--period", type=int, default=3600, help=argparse.SUPPRESS)       # testing only
    ap.add_argument("--day-factor", type=int, default=24, help=argparse.SUPPRESS)     # testing only
    args = ap.parse_args()

    SOURCE["host"] = args.readsb_host
    SOURCE["override"] = (args.decoder_name or "").strip() or None
    update_source()

    if args.capture:
        sys.exit(run_capture(args.readsb_host, args.readsb_port, max(5, int(args.capture[0])), args.capture[1]))
    if args.compare:
        labels = tuple(x.strip() for x in args.labels.split(",", 1)) if args.labels and "," in args.labels else None
        sys.exit(run_compare(args.compare[0], args.compare[1], labels))
    if args.check:
        run_check(args.readsb_host, args.readsb_port, args.faup_cmd, max(5, args.check), args.aircraft_json)
        return

    if args.rf_reference:
        sys.exit(run_rf_reference(args.rf_reference, args.state_dir, args.airspy_health,
                                  seconds=max(20, args.rf_seconds)))
    if args.note:
        try:
            when = parse_when(args.at) if args.at else None
            os.makedirs(args.state_dir, exist_ok=True)
            append_note(args.state_dir, "notes.csv", args.note, "note", when)
        except (ValueError, OSError) as e:
            sys.exit(f"could not add note: {e}")
        print(f"note added to {os.path.join(args.state_dir, 'notes.csv')}")
        return

    peers = Peers(args.peer, None if args.peers_file == "none" else args.peers_file, args.name)
    peers.list()                                 # reads the file now, so its sites are in the log
    col = Collector(args.state_dir, args.period, args.period * args.day_factor,
                    max(0, args.keep_days), max(0, args.keep_daily_days), peers, args.name)
    col.event(start_event(args.state_dir), quiet_for=0)
    col.decoder_watch = DecoderWatch(col)
    col978 = None
    if not args.no_uat:
        col978 = Collector(args.state_dir, args.period, args.period * args.day_factor,
                           max(0, args.keep_days), max(0, args.keep_daily_days), None, args.name,
                           band=BAND_978)
    cols = [c for c in (col, col978) if c]
    mlog = None if args.no_mlat else MlatLog(args.state_dir, max(0, args.keep_days))
    stop = threading.Event()

    def on_signal(_signum, _frame):
        for c in cols:
            c.stopping = True
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    airspy = None if args.airspy_stats.lower() == "none" else AirspyStats(args.airspy_stats)
    health = None if args.airspy_health.lower() == "none" else AirspyHealth(args.airspy_health)
    col.health = health                         # RF levels into the hourly and daily rows
    col.rf_ref = RfReference(args.state_dir)    # the Airspy's own noise level, from 1.0.35
    server = ThreadingHTTPServer((args.listen, args.port),
                                 make_handler(col, args.state_dir, col978, mlog, airspy, health))
    server.daemon_threads = True
    workers = [
        threading.Thread(target=resilient(readsb_worker, "decoder reader", stop),
                         args=(col, args.readsb_host, args.readsb_port, stop), daemon=True),
        threading.Thread(target=resilient(faup_worker, "faup1090 reader", stop), args=(col, args.faup_cmd, stop), daemon=True),
        threading.Thread(target=ticker, args=(cols, stop, col.decoder_watch), daemon=True),
        threading.Thread(target=server.serve_forever, daemon=True),
    ]
    if mlog:
        workers.append(threading.Thread(target=resilient(mlat_worker, "MLAT log reader", stop),
                                        args=(mlog, args.mlat_log_cmd, stop), daemon=True))
    if col978:
        workers += [
            threading.Thread(target=resilient(uat_worker, "dump978-fa reader", stop),
                             args=(col978, args.uat_host, args.uat_port, stop), daemon=True),
            threading.Thread(target=resilient(faup_worker, "faup978 reader", stop), args=(col978, args.faup978_cmd, stop, "faup978",
                                                       find_faup978_cmd, faup978_parser()), daemon=True),
        ]
    for w in workers:
        w.start()
    log(f"fa-funnel {VERSION}: web page on http://{args.listen}:{args.port}/ ; data in {args.state_dir}")

    while not stop.wait(1):
        pass
    log("stopping")
    col.event("fa-funnel stopped", quiet_for=0)
    server.shutdown()
    if mlog:
        mlog.flush()
    for c in cols:
        c.finish()
        proc = c.faup_proc
        if proc and proc.poll() is None:
            proc.terminate()
        c.save_state()
    log("state saved")


if __name__ == "__main__":
    main()
