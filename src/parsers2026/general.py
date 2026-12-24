"""Shared core for the 2026 November general precinct parsers.

California's top-two primary means every partisan general contest has at most
two candidates, and all of them already appear (with their official spelling
and party) in the 2026 primary county file.  ``Ballot`` uses that file to turn
any county's contest titles and candidate labels into canonical names, so a
label that is not one of a contest's known candidates (write-in, total,
turnout column, ...) can never be mistaken for one.

``Results`` collects per-precinct values from any source layout, keeps the
source's own countywide totals, and applies the redaction rule: counts the
county withholds for voter privacy (``****``) are *not* zeros, so no row is
written for them.
"""

import csv
import re
from collections import defaultdict
from pathlib import Path

from src.parsers2026.common import CountyReference, _levenshtein, match_key

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
OUT_DIR = REPO_ROOT / "2026/counties"
DATE = "20261103"
# One name on the November ballot (confirmed in every county that votes on it)
UNCONTESTED = {("State Assembly", "4"), ("State Assembly", "8"),
               ("State Assembly", "22"), ("State Assembly", "32")}
CHANNELS = ["early_voting", "election_day", "provisional", "mail"]
REDACTED = "REDACTED"

_CHANNEL_LABELS = {
    "total": "total",
    "election day": "election_day", "election day voting": "election_day",
    "poll": "election_day", "polls": "election_day",
    "polling": "election_day", "polling place": "election_day",
    "in-person": "election_day", "in person": "election_day",
    "vote center": "election_day", "vote centers": "election_day",
    "vote center (in person)": "election_day",
    "youth voting election day": "election_day",
    "youth voting vote by mail": "mail",
    "mail": "mail", "vote by mail": "mail", "vote-by-mail": "mail",
    "vbm": "mail", "mail ballot": "mail", "mail voting": "mail",
    "absentee": "mail", "absentee voting": "mail", "vbm portion": "mail",
    "early vote": "early_voting", "early voting": "early_voting",
    "provisional": "provisional", "cvr": "provisional",
    "provisional voting": "provisional",
    "conditional/provisional": "provisional",
    "election day prov/cvr": "provisional",
    "in person voting": "election_day", "vote by mail voting": "mail",
}


def channel_of(label):
    """Vote-type column for a row label, 'total', or None if not a channel."""
    s = re.sub(r"\s+", " ", str(label or "")).strip().lower()
    return _CHANNEL_LABELS.get(s) or \
        _CHANNEL_LABELS.get(re.sub(r"\s*\((?:vbm|pp)\)$", "", s))


def cell_value(cell):
    """int, None (blank) or REDACTED for a vote cell."""
    if cell is None:
        return None
    if isinstance(cell, (int, float)):
        return int(cell)
    s = str(cell).replace(",", "").strip()
    if not s:
        return None
    if re.fullmatch(r"\*+", s):
        return REDACTED
    if re.fullmatch(r"\d+(\.0+)?", s):
        return int(float(s))
    raise ValueError(f"unexpected vote cell {cell!r}")


_STATEWIDE = [
    ("Lieutenant Governor", r"(?:LIEUTENANT|LT\.?) GOVERNOR"),
    ("Governor", r"GOVERNOR"),
    ("Secretary of State", r"SEC(?:RETARY|\.)? OF STATE"),
    ("Controller", r"(?:STATE )?CONTROLLER"),
    ("Treasurer", r"(?:STATE )?TREASURER"),
    ("Attorney General", r"ATTORNEY GENERAL"),
    ("Insurance Commissioner", r"(?:INSURANCE|INS\.?) (?:COMMISSIONER|COMM\.?)"),
    ("Superintendent of Public Instruction",
     r"(?:STATE )?(?:SUPERINTENDENT|SUPT\.?)(?: OF)? PUBLIC (?:INSTRUCTION|INSTR?\.?)"
     r"|STATE (?:SUPERINTENDENT|SUPT\.?)"),
]
_DISTRICTED = [
    ("Board of Equalization", r"EQUAL"),
    ("State Senate", r"STATE SENAT|SENATE DIST|SENATORIAL|^SENATOR|^SD-?\d"),
    ("State Assembly", r"ASSEMBLY|^AD-?\d"),
    ("U.S. House", r"REPRESENTATIVE|CONGRESS|^US REP|^CA-?\d"),
]
_NOT_STATE = re.compile(
    r"COUNTY|CITY|TOWN|SCHOOL|COLLEGE|EDUCATION|JUSTICE|COURT|PROPOSITION|"
    r"MEASURE|SUPERVISOR|MAYOR|COUNCIL|TRUSTEE|WATER|FIRE")


def parse_office(title):
    """(office, district) for a partisan state/federal contest or the state
    schools chief; None for everything else.  Statewide titles must match in
    full, so "Treasurer" is accepted and "Treasurer, City of X" is not."""
    t = re.sub(r"\s+", " ", str(title or "")).upper().strip()
    t = re.sub(r"^\d+ (?=[A-Z])|^STATE OF CALIFORNIA |\*{2,}.*$", "", t)
    t = re.sub(r"\(VOTE FOR[^)]*\)?|[-–,]?\s*VOTE FOR (?:ONE|1|NO MORE).*$|"
               r"\(\s*1\s*\)", "", t)
    t = t.strip(" -–,:")
    for office, pattern in _STATEWIDE:
        if re.fullmatch(pattern, t):
            return office, ""
    if _NOT_STATE.search(t):
        return None
    for office, pattern in _DISTRICTED:
        if re.search(pattern, t):
            nums = {int(n) for n in re.findall(r"\d+", t)}
            return (office, str(nums.pop()) if nums else None) \
                if len(nums) < 2 else None
    return None


class Ballot:
    def __init__(self):
        self.ref = CountyReference()

    def candidate(self, od, label):
        """Canonical name for a candidate label within contest ``od``."""
        s = re.sub(r"\s+", " ", str(label or "")).strip()
        s = re.sub(r"\([A-Z/&\- ]{2,8}\)", " ", s)
        s = re.sub(r"^[A-Z]{2,4}\s*-\s+|^(?:DEM|REP|NPP|GRN|LIB) (?=\S+ \S)", "", s)
        s = re.sub(r"\s-\s*(DEM|REP|NPP|GRN|LIB|PF|AI)\b", " ", s)
        mk = match_key(s)
        known = self.ref.by_key.get(od, {})
        if not mk or not known:
            return None
        if mk in known:
            return known[mk]
        squash = mk.replace(" ", "")
        near = [n for k, n in known.items()
                if _levenshtein(squash, k.replace(" ", "")) <= 2]
        if len(near) == 1:
            return near[0]
        # nicknames / dropped middle names: same surname and one shared or
        # prefix-compatible given name
        toks = mk.split()
        if len(toks) == 1:  # initials only, e.g. "C J MENZIES"
            hits = [n for k, n in known.items() if k.split()[-1] == toks[0]]
            return hits[0] if len(hits) == 1 else None
        hits = []
        for k, n in known.items():
            kt = k.split()
            if set(toks) <= set(kt) or set(kt) <= set(toks):
                hits.append(n)
        return hits[0] if len(hits) == 1 else None

    def party(self, od, name):
        return self.ref.canonical_party(od[0], od[1], name)


class Results:
    def __init__(self, county, ballot):
        self.county, self.ballot = county, ballot
        self.cells = defaultdict(dict)   # (od, precinct, cand) -> {channel: v}
        self.totals = {}                 # (od, cand) -> official county total
        self.withheld_size = 12  # most votes a hidden precinct can hide
        self.notes = []
        self.errors = []                 # raised by the parser itself
        self.conflicts = []
        self.unmatched = set()
        self.no_total = ""               # why a county has no total to check

    def office(self, title):
        """Contest for a title; a district office printed without its number
        (Modoc) is resolved when the county has only one such district."""
        od = parse_office(title)
        if od and od[1] is None:
            local = [c for c in self.ballot.ref.contests[self.county]
                     if c[0] == od[0]]
            od = local[0] if len(local) == 1 else None
        return od if od in self.ballot.ref.by_key else None

    def add(self, od, precinct, cand, channel, value, add=False):
        """First value wins; a differing reprint is recorded as a conflict."""
        cell = self.cells[(od, precinct, cand)]
        if value is None:
            value = 0
        if add and channel in cell:
            cell[channel] = REDACTED if REDACTED in (cell[channel], value) \
                else cell[channel] + value
            return
        if channel in cell:
            if cell[channel] != value:
                self.conflicts.append((od, precinct, cand, channel,
                                       cell[channel], value))
            return
        cell[channel] = value

    def total(self, od, cand, value):
        """Largest rollup seen is the countywide one."""
        if value in (None, REDACTED):
            return
        self.totals[(od, cand)] = max(value, self.totals.get((od, cand), 0))

    def rows(self):
        out, redacted = [], []
        used = set()
        for (od, pct, cand), cell in self.cells.items():
            parts = {c: cell[c] for c in CHANNELS if c in cell}
            votes = cell.get("total")
            if votes is None:
                votes = REDACTED if REDACTED in parts.values() \
                    else sum(parts.values())
            if votes == REDACTED:
                redacted.append((od, pct, cand))
                continue
            split = parts if parts and REDACTED not in parts.values() \
                and sum(parts.values()) == votes else {}
            used |= set(split)
            out.append(dict(county=self.county, precinct=pct, office=od[0],
                            district=od[1], candidate=cand,
                            party=self.ballot.party(od, cand), votes=votes,
                            **split))
            if parts and REDACTED not in parts.values() and not split:
                self.notes.append(f"channels != total: {od} {pct} {cand} "
                                  f"{parts} vs {votes}")
        self.redacted = redacted
        self.columns = [c for c in CHANNELS if c in used]
        return out

    def write(self, rows, out_dir=OUT_DIR):
        slug = re.sub(r"\s+", "_", self.county.lower())
        path = out_dir / f"{DATE}__ca__general__{slug}__precinct.csv"
        head = ["county", "precinct", "office", "district", "candidate",
                "party", "votes"] + self.columns
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, head, restval="", lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
        return path

    def check(self, rows):
        """Compare precinct sums with the source's own countywide totals.

        Returns (errors, shortfalls).  A shortfall is only acceptable when the
        contest has withheld precincts; everything else is an error."""
        sums, seen = defaultdict(int), defaultdict(set)
        for r in rows:
            od = (r["office"], r["district"])
            sums[(od, r["candidate"])] += r["votes"]
            seen[od].add(r["candidate"])
        hidden = defaultdict(set)
        for od, pct, cand in self.redacted:
            hidden[(od, cand)].add(pct)
        errors, short = list(self.errors), []
        # every contest on this county's June ballot goes on to November
        expected = self.ballot.ref.contests[self.county]
        for od in sorted(expected ^ set(seen)):
            if od in expected and any(k[0] == od for k in hidden):
                self.notes.append(f"{od}: every precinct withheld")
                continue
            errors.append(f"{od}: " + ("no rows" if od in expected
                                       else "not on this county's ballot"))
        for od, cands in seen.items():
            if len(cands) != (1 if od in UNCONTESTED else 2):
                errors.append(f"{od}: {len(cands)} candidate(s) {cands}")
        for key in sorted(set(sums) | set(self.totals) | set(hidden)):
            got, want = sums.get(key, 0), self.totals.get(key)
            label = f"{key[0][0]} {key[0][1]} {key[1]}".replace("  ", " ")
            if want is None and (self.no_total or key[0] not in seen):
                continue
            if want is None:
                errors.append(f"{label}: no official total to compare ({got})")
            elif got != want:
                n = len(hidden.get(key, ()))
                msg = f"{label}: precincts {got} official {want} ({got-want:+})"
                # withheld precincts are tiny (usually under ten ballots); a bigger
                # gap means rows were lost, not hidden
                if got < want and want - got <= self.withheld_size * n:
                    short.append((want - got, n, msg))
                else:
                    errors.append(msg)
        if self.conflicts:
            errors.append(f"{len(self.conflicts)} conflicting reprints, e.g. "
                          f"{self.conflicts[0]}")
        return errors, short
