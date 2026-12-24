"""
Parse 2026 California November general precinct sources into OpenElections
CSVs, ``2026/counties/20261103__ca__general__<county>__precinct.csv``.

Every county's precinct sums are checked against the countywide totals
printed in its own source; a county that does not reconcile is reported and
NOT written.  State propositions, judges and local contests are skipped, as in
the other California precinct files.  A count the county withheld for voter
privacy gets no row (it is unknown, not zero).

    uv run python src/parse_general_2026_precincts.py [county ...]
                  [--source DIR ...] [--dry-run] [--jobs N]
"""

import argparse
import csv
import html
import io
import json
import re
import subprocess
import sys
import time
import traceback
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from itertools import chain, islice
from pathlib import Path

import openpyxl
import xlrd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.parsers2026.common import match_key  # noqa: E402
from src.parsers2026.general import (  # noqa: E402
    REDACTED, Ballot, Results, cell_value, channel_of,
)

SOURCE_DIRS = [Path.home() / "code/openelections-sources-ca/2026/general"]

_ROLLUP_RE = re.compile(
    r"electionwide|countywide|cumulative|california|\bcounty\b|district|"
    r"\btotals?\b|unincorporated|^city\b|city of|^\*|indicates", re.I)


# canvass workbooks: a precinct is a single token containing a digit
_PRECINCT_ID_RE = re.compile(r"(?=\S*\d)[\w.\-/]+|\d+-\d+-\S.*")


def sheet_rows(path, wanted):
    """Non-empty rows of each sheet whose heading passes ``wanted``.  Only the
    heading is read for the many proposition/local sheets, which keeps the
    large workbooks fast."""
    if path.suffix == ".zip":  # San Diego: the SOVC, not its by-batch copies
        z, names = zip_member(path, r"^(?!.*by Batch).*\.xlsx$")
        path = io.BytesIO(z.read(names[0]))
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    for name in wb.sheetnames:
        it = (r + (None, None) for r in wb[name].iter_rows(values_only=True)
              if any(c not in (None, "") for c in r))
        head = list(islice(it, 12))
        if wanted(head):
            yield name, chain(head, it)


def split_titles(cell):
    """'1 Controller  2 Treasurer' -> ['Controller', 'Treasurer']."""
    s = re.sub(r"\s+", " ", str(cell or "")).strip()
    return [t.strip() for t in re.split(r"(?:^|\s)\d{1,2}\s+(?=[A-Z])", s)
            if t.strip()]


def match_header(res, ods, header):
    """[(column, od, canonical candidate)] for a header row."""
    cols = []
    for c, cell in enumerate(header):
        if not isinstance(cell, str) or not cell.strip():
            continue
        for od in ods:
            cand = res.ballot.candidate(od, cell)
            if cand:
                cols.append((c, od, cand))
                break
        else:
            res.unmatched.add(re.sub(r"\s+", " ", cell).strip())
    return cols


def parse_pageformat(res, path):
    """"Page: N of M" Statement of Votes Cast workbook: one contest a sheet,
    values on the precinct's own row or on channel rows beneath it.  Later
    city/district sections reprint partial precincts, so only the first
    section (up to its first rollup total) is read for precincts."""
    found = {}

    def wanted(head):
        found["od"] = next(filter(None, (
            res.office(r[0]) for r in head[:4] if r[0])), None)
        return found["od"] is not None

    for _name, rows in sheet_rows(path, wanted):
        od, rows = found["od"], list(rows)
        # Sutter's Controller sheet lost its first header row; every header
        # on a sheet is the same, so any one will do
        h = next((i for i, r in enumerate(rows)
                  if str(r[0] or "").strip().lower() == "precinct"), None)
        if h is None:
            continue
        cols = match_header(res, [od], rows[h])
        if not cols:
            continue
        current, rollup, done = None, None, set()
        for r in rows:
            label = str(r[0] or "").strip()
            if not label or res.office(label) or label.lower() == "precinct":  # reprinted header
                continue
            vals = [(cand, cell_value(r[c])) for c, _od, cand in cols]
            ch = channel_of(label)
            if ch:
                if current:
                    for cand, v in vals:
                        res.add(od, current, cand, ch, v)
                continue
            current = None
            if _ROLLUP_RE.search(label):
                if label.lower().endswith("total"):
                    for cand, v in vals:
                        res.total(od, cand, v)
                continue
            if label in done:
                continue
            done.add(label)
            current = label
            if any(v is not None for _c, v in vals):
                for cand, v in vals:
                    res.add(od, label, cand, "total", v)


def parse_canvass(res, path):
    """"Statement of Votes"/"District Canvass" workbook: up to three stacked
    contests a sheet, precinct in column 0 and channel in column 1.
    Precincts reprinted under further groupings must carry equal values."""
    found = {}

    def wanted(head):
        h = next((i for i, r in enumerate(head) if any(
            isinstance(c, str) and "registered" in c.lower() for c in r)), None)
        ods = [od for r in head[:h or 0] for c in r if isinstance(c, str)
               for od in [res.office(t)
                          for t in split_titles(c)] if od]
        found.update(h=h, ods=ods, head=head)
        return bool(ods)

    for _name, rows in sheet_rows(path, wanted):
        h, ods = found["h"], found["ods"]
        cols = match_header(res, ods, found["head"][h])
        if not cols:
            continue
        for r in islice(rows, h + 1, None):
            label, ch = str(r[0] or "").strip(), channel_of(r[1])
            if not label:
                continue
            if label.lower() == "contest total":
                for c, od, cand in cols:
                    res.total(od, cand, cell_value(r[c]))
            elif ch and _PRECINCT_ID_RE.fullmatch(label):
                youth = "youth" in str(r[1]).lower()
                for c, od, cand in cols:
                    res.add(od, label, cand, ch, cell_value(r[c]), add=youth)


def pdf_text(path):
    """pdftotext -layout, as a list of pages."""
    out = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                         capture_output=True).stdout
    return out.decode("utf-8", "replace").split("\f")


def read_summary_pdf(res, path):
    """Official totals from a county "Election Summary"/"Cumulative" report:
    the last whole number on each candidate's line."""
    od = None
    for page in pdf_text(path):
        for line in page.split("\n"):
            text = line.strip()
            if re.search(r"Vote for", text, re.I) or res.office(text):
                od = res.office(text)
                continue
            nums = [n for n in re.findall(r"(?<!\S)[\d,]+(?!\S)", text)]
            name = re.split(r"\s{2,}|\s(?=\d)", text)[0]
            if od and nums:
                cand = res.ballot.candidate(od, re.sub(
                    r"\s+(DEM|REP|NPP)$", "", name))
                if cand:
                    res.total(od, cand, cell_value(nums[-1]))


def zip_member(path, pattern):
    z = zipfile.ZipFile(path)
    names = [n for n in z.namelist() if re.search(pattern, n)]
    return z, names


def parse_clarity_xml(res, path):
    z, names = zip_member(path, r"detail\.xml$")
    for contest in ET.parse(z.open(names[0])).getroot().iter("Contest"):
        od = res.office(contest.get("text"))
        if not od:
            continue
        for choice in contest.findall("Choice"):
            cand = res.ballot.candidate(od, choice.get("text"))
            if not cand:
                res.unmatched.add(choice.get("text"))
                continue
            res.total(od, cand, cell_value(choice.get("totalVotes")))
            for vt in choice.findall("VoteType"):
                ch = channel_of(vt.get("name"))
                if ch is None:
                    raise ValueError(f"vote type {vt.get('name')!r}")
                for p in vt.findall("Precinct"):
                    res.add(od, p.get("name"), cand, ch,
                            cell_value(p.get("votes")))


def parse_clarity_text(res, path):
    """Fixed-width detail.txt: 30-character columns; a contest line, a
    candidate line, a header line, then precincts and a "Total:" row."""
    z, names = zip_member(path, r"detail\.txt$")
    lines = z.read(names[0]).decode("utf-8-sig").splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("Precinct ") or i < 2:
            continue
        od = res.office(lines[i - 2])
        if not od:
            continue
        heads = [line[c:c + 30].strip() for c in range(0, len(line), 30)]
        # each candidate's block is its vote types closed by a "Total" column
        cands = [n for n in re.split(r"\s{3,}", lines[i - 1].strip()) if n]
        cols, k = [], 0
        for c, head in enumerate(heads[2:], 2):
            if k < len(cands):
                cols.append((c, channel_of(head), cands[k]))
                k += head == "Total"
        for row in lines[i + 1:]:
            if not row.strip():
                break
            cells = [row[c:c + 30].strip() for c in range(0, len(row), 30)]
            for c, ch, label in cols:
                cand = res.ballot.candidate(od, label)
                if not cand:
                    res.unmatched.add(label)
                elif cells[0].lower().startswith("total"):
                    if ch == "total":
                        res.total(od, cand, cell_value(cells[c]))
                else:
                    res.add(od, cells[0], cand, ch, cell_value(cells[c]))


def parse_nevada_json(res, path):
    """Precincts under the privacy threshold show 0 votes for everybody with
    null vote types (a genuine zero has zeros there): withheld, not zero."""
    res.withheld_size = 20  # the smallest precinct shown has 56 votes
    data = json.load(open(path))
    for item in data["results"]["ballotItems"]:
        od = res.office(item["name"])
        shown = {p["id"] for opt in item["ballotOptions"]
                 for p in opt["precinctResults"] if p["voteCount"]
                 or any(g["voteCount"] is not None for g in p["groupResults"])}
        for opt in item["ballotOptions"] if od else ():
            cand = res.ballot.candidate(od, opt["name"])
            if not cand:
                res.unmatched.add(opt["name"])
                continue
            res.total(od, cand, opt["voteCount"])
            for p in opt["precinctResults"]:
                res.add(od, p["name"], cand, "total",
                        p["voteCount"] if p["id"] in shown else REDACTED)
                for g in p["groupResults"]:
                    if g["voteCount"] is not None:
                        res.add(od, p["name"], cand,
                                channel_of(g["groupName"]), g["voteCount"])


def parse_sacramento_csv(res, path):
    res.no_total = "source has no countywide totals"
    for r in csv.DictReader(open(path, encoding="cp1252", newline="")):
        od = res.office(r["ContestName"])
        cand = od and res.ballot.candidate(od, r["ChoiceName"])
        if cand:
            res.add(od, r["PrecinctName"], cand, "total",
                    cell_value(r["Total"]))
        elif od:
            res.unmatched.add(r["ChoiceName"])


def parse_san_mateo_csv(res, path, summary):
    for r in csv.DictReader(open(path, encoding="utf-8-sig", newline="")):
        od = res.office(r["Contest_title"])
        cand = od and res.ballot.candidate(od, r["candidate_name"])
        if not cand:
            if od:
                res.unmatched.add(r["candidate_name"])
            continue
        for ch, col in (("total", "total_votes"),
                        ("election_day", "Vote Centers_votes"),
                        ("mail", "Vote by Mail_votes")):
            res.add(od, r["Precinct_name"], cand, ch, cell_value(r[col]),
                    add=True)
    read_summary_pdf(res, summary)


def parse_orange_txt(res, path, summary):
    z, names = zip_member(path, r"results\.txt$")
    fh = io.TextIOWrapper(z.open(names[0]), encoding="utf-8-sig", newline="")
    reader = csv.DictReader(fh, delimiter="\t")
    pct = reader.fieldnames[0]
    for r in reader:
        od = res.office(r["Contest Title"])
        cand = od and res.ballot.candidate(od, r["Choice Name1"])
        if not cand:
            if od:
                res.unmatched.add(r["Choice Name1"])
            continue
        for ch, col in (("total", "Total Votes"),
                        ("election_day", "Vote Center Votes"),
                        ("mail", "Vote by Mail Votes")):
            res.add(od, r[pct], cand, ch, cell_value(r[col]), add=True)
    read_summary_pdf(res, summary)


_SOLANO_RACE_RE = re.compile(
    r'aria-label="(?:Precinct: ([^"]+?) - )?Contest: ([^"]+)"')
_SOLANO_ROW_RE = re.compile(
    r'class="sr-only">([^<]+)</span>\s*</td>.*?'
    r'(?:dv|data-votes)="true"[^>]*>([^<]*)<', re.S)


def parse_solano_html(res, path):
    """Saved results portal: a countywide table for each contest, then one
    table for each precinct and contest."""
    text = path.read_text(encoding="utf-8", errors="replace")
    marks = list(_SOLANO_RACE_RE.finditer(text))
    for m, after in zip(marks, marks[1:] + [None]):
        od = res.office(html.unescape(m.group(2)))
        if not od:
            continue
        block = text[m.end():after.start() if after else len(text)]
        for name, votes in _SOLANO_ROW_RE.findall(block):
            cand = res.ballot.candidate(od, html.unescape(name))
            if not cand:
                res.unmatched.add(name)
            elif m.group(1):
                res.add(od, m.group(1), cand, "total", cell_value(votes))
            else:
                res.total(od, cand, cell_value(votes))


def parse_los_angeles(res, path):
    """One .xls per contest; each precinct has polling, mail and TOTAL rows."""
    res.no_total = "source has no countywide totals"
    z, names = zip_member(path, r"\.xls$")
    for n in names:
        title = n.rsplit("/", 1)[-1].split("_11-03-26")[0].replace("_", " ")
        if not re.search(r"DIST$|EQUAL|GOVERNOR|STATE|TREASURER|CONTROLLER|"
                         r"ATTORNEY|INSUR|SPI|INST", title):
            continue
        sheet = xlrd.open_workbook(file_contents=z.read(n)).sheet_by_index(0)
        title = str(sheet.cell_value(1, 0))
        title = re.sub(r"\bD(\d+)$", r"DISTRICT \1", title)
        od = res.office(title)
        if not od:
            res.notes.append(f"skipped file: {title}")
            continue
        cols = match_header(res, [od], sheet.row_values(2))
        for i in range(3, sheet.nrows):
            r = sheet.row_values(i)
            ch = channel_of(str(r[6]).replace("VBM PORTION", "mail"))
            if not r[1] or ch is None:
                continue
            for c, _od, cand in cols:
                res.add(od, str(r[1]).strip(), cand, ch, cell_value(r[c]))


def parse_trinity_csv(res, path, summary):
    """No precinct column: blocks run in the printed order, CONSOLIDATION 1..N,
    a new one starting each time the Governor contest comes round again."""
    block, was_gov = 0, False
    for r in csv.reader(open(path, encoding="utf-8-sig", newline="")):
        if len(r) < 19 or r[6] in ("", "ChoiceName"):
            continue
        od = res.office(r[0])
        gov = od == ("Governor", "")
        block += gov and not was_gov
        was_gov = gov
        cand = od and res.ballot.candidate(od, r[6])
        if cand:
            for ch, c in (("election_day", 8), ("mail", 10),
                          ("early_voting", 12), ("total", 18)):
                res.add(od, f"Consolidation {block}", cand, ch,
                        cell_value(r[c]))
    for r in csv.reader(open(summary, encoding="utf-8-sig", newline="")):
        od = res.office(r[0]) if len(r) > 24 else None
        cand = od and res.ballot.candidate(od, r[13])
        if cand:
            res.total(od, cand, sum(cell_value(r[c]) for c in
                                    (15, 17, 19, 21, 23)))

# ---------------------------------------------------------------------------
# PDF families.  pdftotext untangles the rotated column headings; which value
# column belongs to whom comes from where each candidate's name sits.
# ---------------------------------------------------------------------------

def locate_candidates(res, od, words):
    """Candidates of ``od`` in left-to-right column order, as [(x, name)].
    ``words`` are (text, x) from a page heading, with x in points."""
    keyed = [(k, x) for text, x in words for k in match_key(text).split()]
    found = []
    for key, name in res.ballot.ref.by_key[od].items():
        toks = [t for t in key.split() if t not in ("jr", "sr", "ii", "iii")]
        for x in {x for k, x in keyed if k == toks[-1]}:
            near = {k for k, kx in keyed if abs(kx - x) < 75}
            hit = sum(t in near for t in toks)
            if hit >= 2 or (hit == len(toks) == 1):
                found.append((x, name))
    return sorted(found)


def text_words(lines, scale=4.0):
    return [(m.group(), m.end() * scale) for line in lines
            for m in re.finditer(r"\S+", line)]


_SB_ID_RE = re.compile(r"C\d+S\d+A\d+E\d+B\d+\w+")
_VALUE_RE = re.compile(r"\*+|\d[\d,]*")


def values_of(tokens):
    """Vote cells among tokens, dropping percentages and N/A."""
    return [cell_value(t) for t in tokens if _VALUE_RE.fullmatch(t)]


def parse_sovc_pdf(res, *paths, add=False):
    """"Page: N of M" Statement of Votes Cast.  Row labels print twice, once
    before the turnout columns and once before the vote columns."""
    for path in paths:
        od = current = None
        done, fresh = set(), False
        for page in pdf_text(path):
            lines = [x for x in page.split("\n") if x.strip()]
            if not lines or not lines[0].lstrip().startswith("Page:"):
                continue
            for i, line in enumerate(lines[1:6], 1):
                if re.match(r"\s*(Precinct|District)\b", line):
                    break  # row labels below can look like contest titles
                if res.office(line) or "(Vote for" in line:
                    title = " ".join(x.strip() for x in lines[1:i + 1])
                    od = res.office(title)
                    current, done = None, set()
                    break
            if not od:
                continue
            h = next((i for i, x in enumerate(lines[:16])
                      if x.strip().startswith("Precinct")), None)
            if h is None:
                continue
            body = h + 1
            while body < len(lines) and re.match(
                    r"\s*(Voters|Registered|\(\w+\))\b", lines[body]):
                body += 1
            cands = [n for _x, n in locate_candidates(
                res, od, text_words(lines[1:body]))]
            for line in lines[body:]:
                chunks = re.split(r"\s{2,}", line.strip())
                label = chunks[0]
                dup = [j for j, c in enumerate(chunks) if j and c == label]
                has_nums = any(_VALUE_RE.fullmatch(c) for c in chunks[1:]
                               if c != label)
                # a precinct number can equal its own turnout count: the
                # second label never comes straight after the first
                if has_nums and len(dup) > 1:
                    dup = [j for j in dup if j >= 2]
                vals = values_of(" ".join(chunks[dup[0] + 1:]).split()) \
                    if dup else []
                if has_nums and cands and vals:
                    if REDACTED in vals[:len(cands)]:
                        vals = [REDACTED] * len(cands)
                    elif len(vals) > len(cands) and "Total Votes" in \
                            " ".join(lines[1:body]) and \
                            sum(vals[:len(cands)]) != vals[len(cands)]:
                        res.notes.append(f"row does not add up: {od} {line}")
                ch = channel_of(label)
                if ch:
                    fresh = False
                    if current and vals:
                        for cand, v in zip(cands, vals):
                            res.add(od, current, cand, ch, v, add=add)
                    continue
                if fresh and not has_nums and _SB_ID_RE.fullmatch(
                        current or ""):
                    current += label  # San Bernardino id wrapped on two lines
                    continue
                current, fresh = None, False
                if _ROLLUP_RE.search(label) or label.endswith(" -"):
                    if label.lower().endswith("total"):
                        for cand, v in zip(cands, vals):
                            res.total(od, cand, v)
                    continue
                if not dup:
                    continue
                key = (label, tuple(cands))
                # a wrapped San Bernardino id is not complete yet, so its
                # first line legitimately repeats
                if key in done and not _SB_ID_RE.fullmatch(label):
                    continue
                done.add(key)
                current, fresh = label, not has_nums
                for cand, v in zip(cands, vals):
                    res.add(od, label, cand, "total", v)


def parse_el_dorado(res, path):
    """Vote centers and election-day polls are separate rows; both are
    in-person votes and are combined in election_day."""
    parse_sovc_pdf(res, path, add=True)


def parse_san_bernardino(res, path):
    """One PDF per contest, the contest in the file name."""
    files = [p for p in sorted(path.parent.glob("*.pdf")) if res.office(
        re.sub(r"^\d+", "", p.stem).replace("_", " "))]
    parse_sovc_pdf(res, *files)


def report_parser(channels, precinct_line=None, precinct_after=None):
    """Precinct-by-precinct reports: a precinct heading, contest titles, then
    one line per candidate with the vote types in ``channels`` order."""
    def parse(res, path):
        res.no_total = "report prints no countywide candidate totals"
        cast, printed, pct, od = {}, None, None, None
        for page in pdf_text(path):
            lines = [x.strip() for x in page.split("\n") if x.strip()]
            for i, line in enumerate(lines):
                if printed is None and precinct_line:
                    m = re.fullmatch(r"([\d,]+) of [\d,]+ = [\d.]+%", line)
                    printed = m and cell_value(m.group(1))
                if precinct_after and i and \
                        re.search(precinct_after, lines[i - 1]):
                    pct, od = line, None
                    continue
                m = precinct_line and re.match(precinct_line, line)
                if m:
                    pct, od = m.group(1).strip(), None
                    cast[pct] = cell_value(m.group(2))
                    continue
                nxt = lines[i + 1] if i + 1 < len(lines) else ""
                if re.match(r"Vote For\b|Choice\b", nxt) and \
                        not re.match(r"Vote For\b|Choice\b", line):
                    od = res.office(line)
                    continue
                if not (od and pct):
                    continue
                name = re.split(r"\s{2,}", line)[0]
                cand = res.ballot.candidate(od, name)
                if not cand:
                    continue
                vals = values_of(line[len(name):].split())
                if len(vals) != len(channels):
                    raise ValueError(f"{pct}: {line!r}")
                for ch, v in zip(channels, vals):
                    # Modoc splits mail into two columns
                    res.add(od, pct, cand, ch, v, add=channels.count(ch) > 1)
        if cast:
            res.no_total += (f"; precinct ballots cast add to "
                             f"{sum(cast.values())}, report says {printed}")
            if sum(cast.values()) != printed:
                res.errors.append("ballots cast do not add up")
    return parse


_SECTIONS = [("cumulative", "total"), ("grand", "total"),
             ("vote center", "election_day"), ("vote by mail", "mail"),
             ("election day", "election_day"), ("early voting", "early_voting"),
             ("conditional", "provisional")]


def parse_district_report(res, path, pages=None):
    """"District Results": per-contest tables, "Precinct" ones giving precinct
    values and "District" ones giving rollups that include the whole county.
    A row whose votes are withheld ends after the turnout percentage."""
    section = "total"
    for page in pages or pdf_text(path):
        lines = [x for x in page.split("\n") if x.strip()]
        if len(lines) < 4 or "District Results" not in lines[0] and \
                "Statement of Votes" not in lines[0]:
            continue
        od = next(filter(None, (res.office(x) for x in lines[1:5])), None)
        if not od:
            continue
        kind, cands = None, []
        for i, line in enumerate(lines):
            text = line.strip()
            sec = next((c for k, c in _SECTIONS
                        if re.match(k, text, re.I)), None)
            if sec and not re.search(r"\d", text):
                section, kind = sec, None
                continue
            if re.match(r"(Precinct|District)\b", text) and \
                    not re.search(r"\d", text):
                kind = text.split()[0]
                cands = [n for _x, n in locate_candidates(
                    res, od, text_words(lines[1:i + 1]))]
                continue
            m = re.match(r"(.+?)\s{2,}([\d,]+)\s+([\d,]+)\s+([\d.]+)(.*)$",
                         text)
            if not (m and kind and cands):
                continue
            vals = values_of(m.group(5).split())
            if not vals:
                hidden = REDACTED if cell_value(m.group(3)) else 0
                vals = [hidden] * len(cands)
            if len(vals) != len(cands):
                raise ValueError(f"{od}: {text!r} for {cands}")
            label = m.group(1)
            for cand, v in zip(cands, vals):
                if kind == "District" or _ROLLUP_RE.search(label):
                    if section == "total":
                        res.total(od, cand, v)
                else:
                    res.add(od, label, cand, section, v)


def ocr_page(path, number, cache):
    """[[text, score, [x0, y0, x1, y1]]] for one page, cached."""
    key = cache / f"p{number:03d}.json"
    if not key.exists():
        from paddleocr import PaddleOCR
        cache.mkdir(parents=True, exist_ok=True)
        stem = cache / f"p{number:03d}"
        subprocess.run(["pdftoppm", "-r", "144", "-png", "-singlefile", "-f",
                        str(number), "-l", str(number), str(path), str(stem)],
                       check=True)
        r = PaddleOCR(lang="en", use_doc_orientation_classify=False,
                      use_doc_unwarping=False, use_textline_orientation=False
                      ).predict(f"{stem}.png")[0]
        key.write_text(json.dumps(
            [[t, float(s), [int(v) for v in b]] for t, s, b in
             zip(r["rec_texts"], r["rec_scores"], r["rec_boxes"])]))
    return json.loads(key.read_text())


def parse_stanislaus(res, path):
    """A district report whose Governor and Lieutenant Governor precinct pages
    are partly images.  OCR reads the rows; the vertical candidate headers are
    taken from the same contest's text pages."""
    cache = Path(__file__).resolve().parent.parent / \
        ".paddleocr_cache/stanislaus2026"
    pages = pdf_text(path)
    first = next(i for i, t in enumerate(pages) if "District Results" in t)
    stats = {}  # precinct -> registration, ballots cast on the text pages
    for t in pages:
        if "Cumulative Totals" in t:
            for m in re.finditer(r"^\s*(\d{6})\s+([\d,]+)\s+([\d,]+)\s", t, re.M):
                stats.setdefault(m[1], set()).add((m[2], m[3]))
    for i, t in enumerate(pages):
        if t.strip() or not first - 4 <= i or i == len(pages) - 1:
            continue
        rows = lines_of([(w, b[0], b[2], (b[1] + b[3]) / 2) for w, _s, b in
                         ocr_page(path, i + 1, cache)], height=6)
        rows = [[w[0] for w in r] for r in rows]
        od = next(filter(None, (res.office(" ".join(r)) for r in rows[:4])))
        twin = next(p.split("\n") for p in pages if "Vote Center Totals" in p
                    and any(res.office(x) == od for x in p.split("\n")[:6]))
        top = next(j for j, x in enumerate(twin) if x.startswith("District"))
        order = [n for _x, n in locate_candidates(
            res, od, text_words(twin[:top + 1]))]
        body = next(j for j, r in enumerate(rows) if "Precinct" in r)
        for r in rows[body + 1:]:
            if re.fullmatch(r"\d{6}", r[0]) and \
                    stats.get(r[0]) != {tuple(r[1:3])}:
                res.errors.append(f"OCR page {i + 1}: {r} is not {stats.get(r[0])}")
        pages[i] = "\n".join(
            ["District Results", " ".join(rows[1]), "Cumulative Totals",
             (" " * 40).join(order), "Precinct"] +
            ["   ".join(r) for r in rows[body + 1:]])
    parse_district_report(res, path, pages)


def positioned_pages(path, keep):
    """Words as (text, x0, x1, y) for each page whose text passes ``keep``.
    (-tsv rather than -bbox, which aborts on Placer's and Del Norte's files.)"""
    pages = [i for i, t in enumerate(pdf_text(path), 1) if keep(t)]
    while pages:
        n = 1
        while n < len(pages) and pages[n] == pages[0] + n:
            n += 1
        out = subprocess.run(
            ["pdftotext", "-tsv", "-f", str(pages[0]), "-l",
             str(pages[n - 1]), str(path), "-"], check=True,
            capture_output=True).stdout.decode("utf-8", "replace")
        by_page = defaultdict(list)
        for line in out.split("\n"):
            f = line.rstrip("\r").split("\t")
            if len(f) == 12 and f[0] == "5":
                x, y, w = float(f[6]), float(f[7]), float(f[8])
                by_page[int(f[1])].append((f[11], x, x + w, y))
        yield from (by_page[k] for k in sorted(by_page))
        pages = pages[n:]


def lines_of(words, height=3):
    """Words grouped into lines, top to bottom, left to right."""
    lines, last = [], None
    for w in sorted(words, key=lambda w: w[3]):
        if last is None or w[3] - last > height:
            lines.append([])
        last = w[3]
        lines[-1].append(w)
    return [sorted(x, key=lambda w: w[1]) for x in lines]


def parse_del_norte(res, path):
    """An SOVC PDF whose left (turnout) and right (votes) halves drift apart
    vertically, so the right half is read on its own."""
    od = cands = current = None
    state = {"od": None}

    def keep(text):
        lines = [x for x in text.split("\n") if x.strip()][:4]
        if any("(Vote for" in x for x in lines):
            state["od"] = next(filter(None, map(res.office, lines)), None)
        return state["od"] is not None

    for words in positioned_pages(path, keep):
        rows = lines_of(words)
        titled = next((" ".join(w[0] for w in r) for r in rows[:4]
                       if "(Vote for" in " ".join(w[0] for w in r)), None)
        if titled:
            od, current = res.office(titled), None
        # the right-hand block starts at its repeated row labels
        split = max(w[1] for w in words if w[0].upper() == "PRECINCT") - 4
        right = [w for w in words if w[1] >= split]
        if titled:
            top = min(w[3] for w in words if w[0] == "Electionwide")
            cands = [n for _x, n in locate_candidates(
                res, od, [(w[0], (w[1] + w[2]) / 2) for w in words
                          if w[3] < top])]
        for r in lines_of(right):
            text = [w[0] for w in r]
            k = next((i for i, t in enumerate(text)
                      if _VALUE_RE.fullmatch(t) and i and
                      text[i - 1].upper() != "PRECINCT"), len(text))
            label, vals = " ".join(text[:k]), values_of(text[k:])
            ch = channel_of(label)
            if ch and current and vals:
                for cand, v in zip(cands, vals):
                    res.add(od, current, cand, ch, v)
            elif re.fullmatch(r"PRECINCT \d+", label):
                current = label
            elif not ch and label and not re.search(r"\d+/\d+/\d+|AM|PM", label):
                current = None
                if label.endswith("Total"):
                    for cand, v in zip(cands, vals):
                        res.total(od, cand, v)


def parse_canvass_pdf(res, path):
    """"Precinct/District Canvass": id, vote type, registered, cast, turnout %
    and then right-aligned vote columns in which zeros are left blank, so
    cells are placed by position."""
    label_re = re.compile(
        r"(?:(\d{3,7})|(Contest Total)) ?(.*?) ?([\d,]+) ([\d,]+) ([\d.]+%)$")
    def keep(text):
        return any(res.office(t) for line in text.split("\n")[:14]
                   if line.strip() for t in split_titles(line))

    for words in positioned_pages(path, keep):
        table = []
        for row in lines_of(words):
            pct = next((i for i, w in enumerate(row)
                        if re.fullmatch(r"[\d.]+%", w[0])), None)
            m = pct is not None and label_re.match(
                " ".join(w[0] for w in row[:pct + 1]))
            if m:
                table.append((min(w[3] for w in row), m, row[pct + 1:]))
        if not table:
            continue
        top = table[0][0]
        head = [w for w in words if w[3] < top - 2]
        head_rows = defaultdict(list)
        for w in sorted(head, key=lambda w: (w[3], w[1])):
            head_rows[round(w[3])].append(w[0])
        ods = [od for ws in head_rows.values()
               for t in split_titles(" ".join(ws)) or []
               for od in [res.office(t)] if od]
        cols = [(x, od, name) for od in dict.fromkeys(ods)
                for x, name in locate_candidates(
                    res, od, [(w[0], (w[1] + w[2]) / 2) for w in head])]
        # numbers are right-aligned: a candidate's column is the one whose
        # right edge is the first at or beyond the middle of the name
        edges = sorted({round(c[2]) for _y, _m, cells in table for c in cells
                        if _VALUE_RE.fullmatch(c[0])})
        col_at = {}
        for x, od, name in cols:
            edge = next((e for e in edges if e >= x - 2), None)
            if edge is not None and edge - x < 24:
                if col_at.get(edge, (od, name)) != (od, name):
                    raise ValueError(f"{name} and {col_at[edge]} share a column")
                col_at[edge] = (od, name)
        if not cols:
            continue
        for _y, m, cells in table:
            ch = channel_of(m.group(3)) if m.group(1) else "total"
            if ch is None:
                raise ValueError(f"vote type {m.group(3)!r}")
            got = {}
            if any(c[0] == "Redact" for c in cells):  # Placer's marker
                got = {(od, n): REDACTED for _x, od, n in cols}
                cells = []
            for text, x0, x1, _wy in cells:
                if not _VALUE_RE.fullmatch(text):
                    continue
                key = next((col_at[e] for e in (round(x1), round(x1) - 1,
                            round(x1) + 1) if e in col_at), None)
                if key:
                    got[key] = cell_value(text)
            for _x, od, name in cols:
                v = got.get((od, name), 0)
                if m.group(1):
                    res.add(od, m.group(1), name, ch, v)
                else:
                    res.total(od, name, v)


def parse_sierra_pdf(res, path):
    """One contest a page: precinct name, a column per candidate, then ballot
    statistics; "Totals" closes the table."""
    for page in pdf_text(path):
        lines = [x for x in page.split("\n") if x.strip()]
        h = next((i for i, x in enumerate(lines)
                  if x.strip().startswith("Precinct") and i > 6), None)
        od = next(filter(None, (res.office(x) for x in lines[:h])), None)
        if h is None or not od:
            continue
        cands = [n for _x, n in locate_candidates(
            res, od, text_words(lines[7:h + 1]))]
        for line in lines[h + 1:]:
            chunks = re.split(r"\s{2,}", line.strip())
            vals = values_of(" ".join(chunks[1:]).split())
            if len(vals) < len(cands) + 1:
                continue
            if sum(vals[:len(cands)]) != vals[len(cands)]:
                raise ValueError(f"row does not add up: {line}")
            for cand, v in zip(cands, vals):
                if chunks[0] == "Totals":
                    res.total(od, cand, v)
                else:
                    res.add(od, chunks[0], cand, "total", v)


COUNTYWIDE_ONLY = ["Amador", "Calaveras", "Imperial", "Plumas", "Siskiyou",
                   "Tehama"]  # no precinct rows published
# Napa publishes a precinct CSV, but the export dropped every candidate name
# except write-ins, so its vote columns cannot be labelled.

# display name -> (parser, regex for each file it needs, under the county dir)
SOURCES = {
    "Alameda": (parse_canvass, r"Statement-of-Vote\.xlsx$"),
    "Alpine": (report_parser(["total", "election_day"],
                             precinct_after=r"ALPINE COUNTY$"), r"\.pdf$"),
    "Butte": (parse_sovc_pdf, r"\.pdf$"),
    "Colusa": (parse_pageformat, r"\.xlsx$"),
    "Contra Costa": (parse_pageformat, r"\.xlsx$"),
    "Del Norte": (parse_del_norte, r"\.pdf$"),
    "El Dorado": (parse_el_dorado, r"\.pdf$"),
    "Fresno": (parse_pageformat, r"\.xlsx$"),
    "Glenn": (parse_sovc_pdf, r"\.pdf$"),
    "Humboldt": (report_parser(["election_day", "mail", "total"],
                               r"(.+?)\s{2,}([\d,]+) of [\d,]+ registered"),
                 r"\.pdf$"),
    "Inyo": (parse_pageformat, r"\.xlsx$"),
    "Kern": (parse_pageformat, r"\.xlsx$"),
    "Kings": (parse_sovc_pdf, r"\.pdf$"),
    "Lake": (parse_district_report, r"\.pdf$"),
    "Lassen": (report_parser(["total", "election_day", "mail", "provisional"],
                             precinct_after=r"LASSEN COUNTY$"), r"\.pdf$"),
    "Los Angeles": (parse_los_angeles, r"\.zip$"),
    "Madera": (parse_canvass, r"\.xlsx$"),
    "Marin": (parse_pageformat, r"\.xlsx$"),
    "Mariposa": (parse_canvass_pdf, r"Statement-of-Votes\.pdf$"),
    "Mendocino": (report_parser(["mail", "election_day", "total"],
                                r"(.+?)\s{2,}([\d,]+) of [\d,]+ registered"),
                  r"\.pdf$"),
    "Merced": (parse_clarity_xml, r"xml\.zip$"),
    "Modoc": (report_parser(["total", "election_day", "mail", "mail",
                             "provisional"],
                            precinct_after=r"Modoc County$"), r"\.pdf$"),
    "Mono": (parse_sovc_pdf, r"\.pdf$"),
    "Monterey": (parse_canvass, r"\.xlsx$"),
    "Nevada": (parse_nevada_json, r"\.json$"),
    "Orange": (parse_orange_txt, r"media\.zip$", r"cumulative-summary\.pdf$"),
    "Placer": (parse_canvass_pdf, r"\.pdf$"),
    "Riverside": (parse_canvass, r"\.xlsx$"),
    "Sacramento": (parse_sacramento_csv, r"\.csv$"),
    "San Benito": (parse_pageformat, r"\.xlsx$"),
    "San Bernardino": (parse_san_bernardino, r"\.pdf$"),
    "San Diego": (parse_canvass, r"Votes-Cast\.zip$"),
    "San Francisco": (parse_pageformat, r"\.xlsx$"),
    "San Joaquin": (parse_district_report, r"\.pdf$"),
    "San Luis Obispo": (parse_pageformat, r"\.xlsx$"),
    "San Mateo": (parse_san_mateo_csv, r"\.csv$", r"Summary\w*\.pdf$"),
    "Santa Barbara": (parse_pageformat, r"\.xlsx$"),
    "Santa Clara": (parse_clarity_xml, r"xml\.zip$"),
    "Santa Cruz": (parse_canvass_pdf, r"\.pdf$"),
    "Shasta": (parse_clarity_xml, r"xml\.zip$"),
    "Sierra": (parse_sierra_pdf, r"\.pdf$"),
    "Solano": (parse_solano_html, r"\.html$"),
    "Sonoma": (parse_clarity_text, r"txt\.zip$"),
    "Stanislaus": (parse_stanislaus, r"\.pdf$"),
    "Sutter": (parse_pageformat, r"\.xlsx$"),
    "Trinity": (parse_trinity_csv, r"Precinct\S*\.csv$", r"Cumulative\S*\.csv$"),
    "Tulare": (parse_canvass, r"Canvass-a\.xlsx$"),
    "Tuolumne": (parse_pageformat, r"\.xlsx$"),
    "Ventura": (parse_clarity_xml, r"xml\.zip$"),
    "Yolo": (parse_district_report, r"\.pdf$"),
    "Yuba": (parse_canvass, r"\.xlsx$"),
}
SLUGS = {n.lower().replace(" ", "_"): n for n in SOURCES}


def find_source(name, pattern, dirs):
    for d in dirs:
        for p in sorted(d.glob(f"2026 {name} County*/**/*")):
            if p.is_file() and re.search(pattern, p.name):
                return p
    return None


def run(slug, dirs, dry):
    name = SLUGS[slug]
    fn, *patterns = SOURCES[name]
    paths = [find_source(name, p, dirs) for p in patterns]
    if None in paths:
        return False, f"[{slug}] NO SOURCE for {patterns}"
    start = time.time()
    res = Results(name, Ballot())
    try:
        fn(res, *paths)
    except Exception:
        return False, f"[{slug}] CRASH\n{traceback.format_exc()[-900:]}"
    rows = res.rows()
    errors, short = res.check(rows)
    ok = bool(rows) and not errors
    if ok and not dry:
        res.write(rows)
    pcts = {r["precinct"] for r in rows}
    contests = {(r["office"], r["district"]) for r in rows}
    lines = [f"[{slug}] {'OK ' if ok else 'FAIL'} rows={len(rows)} "
             f"precincts={len(pcts)} contests={len(contests)} "
             f"columns={','.join(res.columns) or '-'} "
             f"withheld={len(res.redacted)} rows in "
             f"{len({p for _o, p, _c in res.redacted})} precincts "
             f"({time.time() - start:.0f}s)"]
    if res.no_total:
        lines.append(f"   no total to check against: {res.no_total}")
    if short:
        lines.append(f"   withheld votes: {sum(s for s, _n, _m in short)} over "
                     f"{len(short)} candidates; worst {max(short)[2]}")
    lines += [f"   ! {e}" for e in errors[:12]]
    lines += [f"   note {n}" for n in res.notes[:3]]
    if len(res.notes) > 3:
        lines.append(f"   note ... {len(res.notes)} in all")
    odd = sorted(p for p in pcts if not re.search(r"\d", p))
    if odd:
        lines.append(f"   precinct names without digits: {odd[:12]}")
    lines.append(f"   ignored headers: {sorted(res.unmatched)[:14]}")
    return ok, "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("counties", nargs="*")
    ap.add_argument("--source", type=Path, action="append")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--jobs", type=int, default=5)
    a = ap.parse_args()
    dirs = a.source or SOURCE_DIRS
    good = 0
    slugs = a.counties or list(SLUGS)
    with ProcessPoolExecutor(a.jobs) as ex:
        slugs.sort(key=lambda s: -(p.stat().st_size if (
            p := find_source(SLUGS[s], SOURCES[SLUGS[s]][1], dirs)) else 0))
        jobs = [ex.submit(run, s, dirs, a.dry_run) for s in slugs]
        for j in jobs:
            ok, text = j.result()
            good += ok
            print(text, flush=True)
    print(f"\n{good}/{len(slugs)} counties reconcile")
    return 0 if good == len(slugs) else 1


if __name__ == "__main__":
    sys.exit(main())
