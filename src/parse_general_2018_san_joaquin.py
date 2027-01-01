"""Rebuild San Joaquin 2018 general precinct results from SWDB consolidated precinct data.

The previous CSV mislabelled candidates, districts and parties for U.S. House and State
Assembly (e.g. Josh Harder and Jeff Denham of CD 10 labelled as district 9; Harry He
labelled variously as Dem and Rep in districts 9 and 13; Antonio Garcia's name attached
to Harry He's votes), mixed differently truncated precinct codes, and included a county
summary row ("SAN JOAQUIN CA") as a precinct.

Source: Statewide Database (SWDB) consolidated precinct results (srprec) for San Joaquin
(COUNTY 077), November 6, 2018 General Election, plus the county SOV report
(San Joaquin CA sovc_20181106_part3.pdf) for official candidate names, parties and totals.

In the SWDB file the candidate columns CNGDEM01/CNGREP01 and ASSDEM01/ASSDEM02/ASSREP01
are shared across districts; the district of each row is given by cddist (for Congress)
and addist (for State Assembly).  In AD 9 both candidates (Harry He and Jim Cooper) ran
as Democrats, so both are coded under ASSDEM01 and ASSDEM02 (see 077.codes and the SOVC
header "HARRY HE (DEM) ... JIM COOPER (DEM)").

Verification: checks row sums against SWDB CNTYTOT, verifies that no unmapped Assembly
or Congressional vote columns are non-zero in any precinct, and checks each contest's
votes and candidate totals against the official county SOVC report totals below.
"""
import csv
import io
import os
from collections import defaultdict

import requests

OUT_CSV = "2018/counties/20181106__ca__general__san_joaquin__precinct.csv"
SWDB_SRPREC_URL = (
    "https://statewidedatabase.org/pub/data/G18/c077/c077_g18_sov_data_by_g18_srprec.csv"
)

FIELDNAMES = ["county", "precinct", "office", "district", "candidate", "party", "votes"]

# (swdb_col, office, candidate, party)
STATEWIDE = [
    ("GOVREP01", "Governor", "John Cox", "Rep"),
    ("GOVDEM01", "Governor", "Gavin Newsom", "Dem"),
    ("LTGDEM01", "Lieutenant Governor", "Ed Hernandez", "Dem"),
    ("LTGDEM02", "Lieutenant Governor", "Eleni Kounalakis", "Dem"),
    ("SOSDEM01", "Secretary of State", "Alex Padilla", "Dem"),
    ("SOSREP01", "Secretary of State", "Mark Meuser", "Rep"),
    ("CONREP01", "Controller", "Konstantinos Roditis", "Rep"),
    ("CONDEM01", "Controller", "Betty Yee", "Dem"),
    ("TRSREP01", "Treasurer", "Greg Conlon", "Rep"),
    ("TRSDEM01", "Treasurer", "Fiona Ma", "Dem"),
    ("ATGREP01", "Attorney General", "Steven Bailey", "Rep"),
    ("ATGDEM01", "Attorney General", "Xavier Becerra", "Dem"),
    ("INSDEM01", "Insurance Commissioner", "Ricardo Lara", "Dem"),
    ("INSIND01", "Insurance Commissioner", "Steve Poizner", "NPP"),
    ("USSDEM02", "U.S. Senate", "Dianne Feinstein", "Dem"),
    ("USSDEM01", "U.S. Senate", "Kevin DeLeon", "Dem"),
    ("SPINOP01", "Superintendent of Public Instruction", "Marshall Tuck", "None"),
    ("SPINOP02", "Superintendent of Public Instruction", "Tony Thurmond", "None"),
]

# Official county totals from San Joaquin CA sovc_20181106_part3.pdf
STATEWIDE_TOTALS = {
    "John Cox": 92966,
    "Gavin Newsom": 101474,
    "Ed Hernandez": 66294,
    "Eleni Kounalakis": 95660,
    "Alex Padilla": 108189,
    "Mark Meuser": 83011,
    "Konstantinos Roditis": 79583,
    "Betty Yee": 111711,
    "Greg Conlon": 84059,
    "Fiona Ma": 106475,
    "Steven Bailey": 87558,
    "Xavier Becerra": 104052,
    "Ricardo Lara": 90069,
    "Steve Poizner": 94211,
    "Dianne Feinstein": 79088,
    "Kevin DeLeon": 92351,
    "Marshall Tuck": 95563,
    "Tony Thurmond": 73936,
}

# district -> list of (swdb_col, candidate, party), and official (votes, contest total votes) from SOVC PDF
ASSEMBLY = {
    "9": (
        [("ASSDEM01", "Harry He", "Dem"), ("ASSDEM02", "Jim Cooper", "Dem")],
        {"Harry He": 6040, "Jim Cooper": 11699},
        17739,
    ),
    "12": (
        [("ASSDEM01", "Robert Chase", "Dem"), ("ASSREP01", "Heath Flora", "Rep")],
        {"Robert Chase": 20409, "Heath Flora": 33860},
        54269,
    ),
    "13": (
        [("ASSDEM01", "Susan Egg", "Dem"), ("ASSREP01", "Antonio Garcia", "Rep")],
        {"Susan Egg": 74813, "Antonio Garcia": 39532},
        114345,
    ),
}

CONGRESS = {
    "9": (
        [("CNGDEM01", "Jerry McNerney", "Dem"), ("CNGREP01", "Marla Livengood", "Rep")],
        {"Jerry McNerney": 70533, "Marla Livengood": 56889},
        127422,
    ),
    "10": (
        [("CNGDEM01", "Josh Harder", "Dem"), ("CNGREP01", "Jeff Denham", "Rep")],
        {"Josh Harder": 34553, "Jeff Denham": 30609},
        65162,
    ),
}

ALL_ASS_COLS = ("ASSDEM01", "ASSDEM02", "ASSIND01", "ASSLIB01", "ASSREP01")
ALL_CNG_COLS = ("CNGDEM01", "CNGDEM02", "CNGGRN01", "CNGIND01", "CNGREP01", "CNGREP02")


def load_srprec(cache_path=None):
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
    return list(csv.DictReader(io.StringIO(text)))


def parse(swdb_cache=None):
    rows = load_srprec(swdb_cache)
    cnty = [r for r in rows if r["srprec"] == "CNTYTOT"]
    assert len(cnty) == 1
    cnty = cnty[0]
    data = [r for r in rows if r["srprec"] != "CNTYTOT"]
    assert all(r["srprec"].isdigit() for r in data)

    out = []

    # Statewide contests
    for col, office, cand, party in STATEWIDE:
        total = sum(int(r[col]) for r in data)
        assert total == int(cnty[col]), f"{cand}: SWDB sum {total} != CNTYTOT {cnty[col]}"
        assert total == STATEWIDE_TOTALS[cand], (
            f"{cand}: sum {total} != official SOVC total {STATEWIDE_TOTALS[cand]}"
        )
        for r in data:
            v = int(r[col])
            if v:
                out.append(["San Joaquin", r["srprec"], office, "", cand, party, v])
    print(f"Verified {len(STATEWIDE)} statewide contests against CNTYTOT and official SOVC")

    # State Assembly by addist
    used_ass_cols = set()
    for dist, (cands, exp_totals, exp_total_votes) in ASSEMBLY.items():
        drows = [r for r in data if r["addist"] == dist]
        for r in drows:
            extra = {c for c in ALL_ASS_COLS if c not in {x[0] for x in cands} and int(r[c]) != 0}
            assert not extra, f"Unexpected Assembly columns {extra} in precinct {r['srprec']}"
        contest_sum = 0
        for col, cand, party in cands:
            used_ass_cols.add(col)
            s = sum(int(r[col]) for r in drows)
            assert s == exp_totals[cand], (
                f"AD {dist} {cand}: precinct sum {s} != official SOVC {exp_totals[cand]}"
            )
            contest_sum += s
            for r in drows:
                v = int(r[col])
                if v:
                    out.append(["San Joaquin", r["srprec"], "State Assembly", dist, cand, party, v])
        assert contest_sum == exp_total_votes, (
            f"AD {dist}: total votes {contest_sum} != SOVC Total Votes {exp_total_votes}"
        )
        print(f"Verified State Assembly district {dist}: {len(drows)} precincts, totals OK")
    assert {r["addist"] for r in data} == set(ASSEMBLY)

    # U.S. House by cddist
    for dist, (cands, exp_totals, exp_total_votes) in CONGRESS.items():
        drows = [r for r in data if r["cddist"] == dist]
        for r in drows:
            extra = {c for c in ALL_CNG_COLS if c not in {x[0] for x in cands} and int(r[c]) != 0}
            assert not extra, f"Unexpected Congress columns {extra} in precinct {r['srprec']}"
        contest_sum = 0
        for col, cand, party in cands:
            s = sum(int(r[col]) for r in drows)
            assert s == exp_totals[cand], (
                f"CD {dist} {cand}: precinct sum {s} != official SOVC {exp_totals[cand]}"
            )
            contest_sum += s
            for r in drows:
                v = int(r[col])
                if v:
                    out.append(["San Joaquin", r["srprec"], "U.S. House", dist, cand, party, v])
        assert contest_sum == exp_total_votes, (
            f"CD {dist}: total votes {contest_sum} != SOVC Total Votes {exp_total_votes}"
        )
        print(f"Verified U.S. House district {dist}: {len(drows)} precincts, totals OK")
    assert {r["cddist"] for r in data} == set(CONGRESS)

    out.sort(key=lambda r: (r[2], int(r[3] or 0), r[1], r[4]))
    with open(OUT_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(FIELDNAMES)
        writer.writerows(out)
    print(f"Wrote {len(out)} rows to {OUT_CSV}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--swdb-cache", default=None)
    args = parser.parse_args()
    parse(args.swdb_cache)
