"""Rebuild Riverside 2018 general precinct results from the county's STATE_EXCEL files.

The previous CSV mixed countywide/city/district "Grand Total" summary rows into the
precinct column, used two different county names ("Riverside" and "Riverside County"),
and split opposing candidates of the same contest under those different county names
(so e.g. Jose Medina and Mohammed-Ali Mazarei never appeared in the same "location").

Source: Riverside CA 2018 General SOV.zip -> STATE_EXCEL.zip
Each workbook holds one or more contests side by side in candidate_1..candidate_12
(columns 10..21, with None spacer columns between contests).  For every precinct there
are two rows, "Precincts Reporting" (in-person) and "Vote by Mail Reporting"; their sum
is the precinct total.  Bottom-of-sheet rows such as "City of ..." and "Grand Totals"
are excluded by matching only precinct names that start with the 5-digit precinct code.

Verification: sums per candidate are checked against the workbook's "Grand Totals"
row, and precinct-level totals are cross-checked against the Statewide Database (SWDB)
consolidated precinct file (srprec) for every contest and district.
"""
import csv
import io
import os
import re
import zipfile
from collections import defaultdict

import openpyxl
import requests

DEFAULT_ZIP = os.path.expanduser(
    "~/code/openelections-sources-ca/2018/general/Riverside CA 2018 General SOV.zip"
)
OUT_CSV = "2018/counties/20181106__ca__general__riverside__precinct.csv"
SWDB_SRPREC_URL = (
    "https://statewidedatabase.org/pub/data/G18/c065/c065_g18_sov_data_by_g18_srprec.csv"
)

FIELDNAMES = ["county", "precinct", "office", "district", "candidate", "party", "votes"]

# (column offset within candidate_1..12, office, district, candidate, party, swdb_srprec_col, swdb_dist_field)
CONTESTS = {
    "STATE_EXCEL/GOVERNOR.xlsx": [
        (0, "Governor", "", "John Cox", "Rep", "GOVREP01", None),
        (1, "Governor", "", "Gavin Newsom", "Dem", "GOVDEM01", None),
        (3, "Lieutenant Governor", "", "Ed Hernandez", "Dem", "LTGDEM01", None),
        (4, "Lieutenant Governor", "", "Eleni Kounalakis", "Dem", "LTGDEM02", None),
        (6, "Secretary of State", "", "Alex Padilla", "Dem", "SOSDEM01", None),
        (7, "Secretary of State", "", "Mark Meuser", "Rep", "SOSREP01", None),
        (9, "Controller", "", "Konstantinos Roditis", "Rep", "CONREP01", None),
        (10, "Controller", "", "Betty Yee", "Dem", "CONDEM01", None),
    ],
    "STATE_EXCEL/TREAS__ATTY_GEN__INS_COMM.xlsx": [
        (0, "Treasurer", "", "Greg Conlon", "Rep", "TRSREP01", None),
        (1, "Treasurer", "", "Fiona Ma", "Dem", "TRSDEM01", None),
        (3, "Attorney General", "", "Steven Bailey", "Rep", "ATGREP01", None),
        (4, "Attorney General", "", "Xavier Becerra", "Dem", "ATGDEM01", None),
        (6, "Insurance Commissioner", "", "Ricardo Lara", "Dem", "INSDEM01", None),
        (7, "Insurance Commissioner", "", "Steve Poizner", "NPP", "INSIND01", None),
    ],
    "STATE_EXCEL/US_SENATOR.xlsx": [
        (0, "U.S. Senate", "", "Dianne Feinstein", "Dem", "USSDEM02", None),
        (1, "U.S. Senate", "", "Kevin DeLeon", "Dem", "USSDEM01", None),
    ],
    "STATE_EXCEL/SUPERINTENDENT_PUBLIC_INSTRUCTION.xlsx": [
        (0, "Superintendent of Public Instruction", "", "Marshall Tuck", "None", "SPINOP01", None),
        (1, "Superintendent of Public Instruction", "", "Tony Thurmond", "None", "SPINOP02", None),
    ],
    "STATE_EXCEL/SENATE_28.xlsx": [
        (0, "State Senate", "28", "Jeff Stone", "Rep", "SENREP01", "sddist"),
        (1, "State Senate", "28", "Joy Silver", "Dem", "SENDEM01", "sddist"),
    ],
    "STATE_EXCEL/US_REP_36.xlsx": [
        (0, "U.S. House", "36", "Raul Ruiz", "Dem", "CNGDEM01", "cddist"),
        (1, "U.S. House", "36", "Kimberlin Brown Pelzer", "Rep", "CNGREP01", "cddist"),
    ],
    "STATE_EXCEL/US_REP_41.xlsx": [
        (0, "U.S. House", "41", "Mark Takano", "Dem", "CNGDEM01", "cddist"),
        (1, "U.S. House", "41", "Aja Smith", "Rep", "CNGREP01", "cddist"),
    ],
    "STATE_EXCEL/US_REP_42.xlsx": [
        (0, "U.S. House", "42", "Ken Calvert", "Rep", "CNGREP01", "cddist"),
        (1, "U.S. House", "42", "Julia Peacock", "Dem", "CNGDEM01", "cddist"),
    ],
    "STATE_EXCEL/US_REP_50.xlsx": [
        (0, "U.S. House", "50", "Ammar Campa-Najjar", "Dem", "CNGDEM01", "cddist"),
        (1, "U.S. House", "50", "Duncan Hunter", "Rep", "CNGREP01", "cddist"),
    ],
    "STATE_EXCEL/ASSMB_42.xlsx": [
        (0, "State Assembly", "42", "Chad Mayes", "Rep", "ASSREP01", "addist"),
        (1, "State Assembly", "42", "Deni Mazingo", "Dem", "ASSDEM01", "addist"),
    ],
    "STATE_EXCEL/ASSMB_56.xlsx": [
        (0, "State Assembly", "56", "Eduardo Garcia", "Dem", "ASSDEM01", "addist"),
        (1, "State Assembly", "56", "Jeff Gonzalez", "Rep", "ASSREP01", "addist"),
    ],
    "STATE_EXCEL/ASSMB_60.xlsx": [
        (0, "State Assembly", "60", "Sabrina Cervantes", "Dem", "ASSDEM01", "addist"),
        (1, "State Assembly", "60", "Bill Essayli", "Rep", "ASSREP01", "addist"),
    ],
    "STATE_EXCEL/ASSMB_61.xlsx": [
        (0, "State Assembly", "61", "Mohammed-Ali Mazarei", "Rep", "ASSREP01", "addist"),
        (1, "State Assembly", "61", "Jose Medina", "Dem", "ASSDEM01", "addist"),
    ],
    "STATE_EXCEL/ASSMB_67.xlsx": [
        (0, "State Assembly", "67", "Melissa Melendez", "Rep", "ASSREP01", "addist"),
        (1, "State Assembly", "67", "Michelle Singleton", "Dem", "ASSDEM01", "addist"),
    ],
    "STATE_EXCEL/ASSMB_71.xlsx": [
        (0, "State Assembly", "71", "James Elia", "Dem", "ASSDEM01", "addist"),
        (1, "State Assembly", "71", "Randy Voepel", "Rep", "ASSREP01", "addist"),
    ],
    "STATE_EXCEL/ASSMB_75.xlsx": [
        (0, "State Assembly", "75", "Marie Waldron", "Rep", "ASSREP01", "addist"),
        (1, "State Assembly", "75", "Alan Geraci", "Dem", "ASSDEM01", "addist"),
    ],
}


def load_swdb_srprec(cache_path=None):
    if cache_path and os.path.exists(cache_path):
        text = open(cache_path, encoding="utf-8").read()
    else:
        resp = requests.get(SWDB_SRPREC_URL, timeout=60)
        resp.raise_for_status()
        text = resp.text
        if cache_path:
            os.makedirs(os.path.dirname(os.path.abspath(cache_path)), exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as f:
                f.write(text)
    rows = csv.DictReader(io.StringIO(text))
    return {r["srprec"]: r for r in rows if r["srprec"] != "CNTYTOT"}


def parse(zip_path=DEFAULT_ZIP, swdb_cache=None):
    swdb = load_swdb_srprec(swdb_cache)
    out_rows = []

    with zipfile.ZipFile(zip_path) as outer:
        with zipfile.ZipFile(io.BytesIO(outer.read("STATE_EXCEL.zip"))) as inner:
            for member, mapping in CONTESTS.items():
                wb = openpyxl.load_workbook(
                    io.BytesIO(inner.read(member)), data_only=True, read_only=True
                )
                ws = wb.active
                rows = [r for r in ws.iter_rows(min_row=2, values_only=True) if r[0] is not None]
                gt_rows = [
                    r for r in rows if r[6] == "Grand Totals" and r[24] == "Grand Totals"
                ]
                assert len(gt_rows) == 1, f"{member}: expected one Grand Totals row"
                gtr = gt_rows[0]

                totals = defaultdict(lambda: [0] * len(mapping))
                for r in rows:
                    if r[24] not in ("Precincts Reporting", "Vote by Mail Reporting"):
                        continue
                    m = re.match(r"^(\d{5})\s", r[6] or "")
                    if not m:
                        continue
                    precinct = m.group(1)
                    for j, (col_idx, *_) in enumerate(mapping):
                        totals[precinct][j] += r[9 + col_idx] or 0

                # District contests must cover exactly that district's precincts.
                dist_field = mapping[0][6]
                if dist_field:
                    dist = mapping[0][2]
                    expected_p = {p for p, r in swdb.items() if r[dist_field] == dist}
                    assert set(totals) == expected_p, (
                        f"{member}: precinct set mismatch vs SWDB {dist_field}={dist}: "
                        f"only in xlsx={sorted(set(totals) - expected_p)[:5]}, "
                        f"only in swdb={sorted(expected_p - set(totals))[:5]}"
                    )

                for j, (col_idx, office, dist, cand, party, swdb_col, _) in enumerate(mapping):
                    county_sum = sum(v[j] for v in totals.values())
                    gt_val = gtr[9 + col_idx] or 0
                    assert county_sum == gt_val, (
                        f"{member} {cand}: precinct sum {county_sum} != Grand Totals {gt_val}"
                    )
                    mismatches = [
                        (p, v[j], int(swdb[p][swdb_col]))
                        for p, v in totals.items()
                        if p in swdb and v[j] != int(swdb[p][swdb_col])
                    ]
                    if mismatches:
                        raise AssertionError(
                            f"{member} {cand}: {len(mismatches)} precinct mismatches vs SWDB, "
                            f"first: {mismatches[:5]}"
                        )
                    for p, v in sorted(totals.items()):
                        if v[j] != 0:
                            out_rows.append(
                                {
                                    "county": "Riverside",
                                    "precinct": p,
                                    "office": office,
                                    "district": dist,
                                    "candidate": cand,
                                    "party": party,
                                    "votes": v[j],
                                }
                            )
                print(f"Verified {member}: {len(totals)} precincts, {len(mapping)} candidates OK")

    out_rows.sort(
        key=lambda r: (r["office"], int(r["district"] or 0), r["precinct"], r["candidate"])
    )
    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES, lineterminator="\n")
        writer.writeheader()
        writer.writerows(out_rows)
    print(f"Wrote {len(out_rows)} rows to {OUT_CSV}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip-path", default=DEFAULT_ZIP)
    parser.add_argument("--swdb-cache", default=None)
    args = parser.parse_args()
    parse(args.zip_path, args.swdb_cache)
