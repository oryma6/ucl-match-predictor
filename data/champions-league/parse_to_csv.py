
from pathlib import Path
import re
import csv
import argparse
from datetime import datetime

MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12
}

DATE_LINE_RE = re.compile(r"^\s{2,}[A-Za-z]{3}\s+([A-Za-z]{3})\/(\d{1,2})(?:\s+(\d{4}))?$")
STAGE_LINE_RE = re.compile(r"^»\s*(.+)$")
MATCH_LINE_RE = re.compile(
    r"^\s*(?:(\d{1,2})\.(\d{2})\s+)?"
    r"(.+?)\s+\(([A-Z]{3})\)\s+v\s+(.+?)\s+\(([A-Z]{3})\)\s+(.*)$"
)

SCORE_RE = re.compile(r"(\d+)\s*-\s*(\d+)")
AET_TAG_RE = re.compile(r"\ba\.e\.t\.\b", re.IGNORECASE)
PEN_TAG_RE = re.compile(r"\bpen\.\b", re.IGNORECASE)

def infer_year(month_str: str, season_dirname: str, explicit_year: str | None):
    """
    Infer the calendar year for a given month within a season like '2011-12'.
    Aug-Dec -> start year; Jan-Jul -> end year.
    If explicit_year is provided in the date line, use that.
    """
    if explicit_year:
        return int(explicit_year)
    start, end = season_dirname.split("-")
    start_year = int(start)
    # Some season folders might be like 2019-20, map to end 2020
    # If end like '12', map to 2012 relative to start century:
    if len(end) == 2:
        end_year = (start_year // 100) * 100 + int(end)
        if end_year < start_year:
            end_year += 100
    else:
        end_year = int(end)

    month = MONTHS[month_str]
    if month >= 8:  # Aug..Dec
        return start_year
    else:  # Jan..Jul
        return end_year

def norm_time(hh: str | None, mm: str | None, last_time: str | None):
    """
    Convert '18.45' into '18:45'. If missing on a line, reuse last_time.
    """
    if hh and mm:
        return f"{int(hh):02d}:{int(mm):02d}"
    return last_time  # can be None for some lines; that's acceptable

def parse_tail(tail: str):
    """
    Parse the 'tail' of a match line to extract FT, HT, AET, and penalties flags.
    Returns dict with keys:
      - ft: tuple[int|None, int|None]
      - ht: tuple[int|None, int|None]
      - aet: tuple[int|None, int|None]
      - went_to_penalties: bool
    Rules implemented to cope with OpenFootball quirks:
      - If 'a.e.t.' present, score immediately before it is treated as AET final score.
      - Parentheses at end '(... )' may include one or two scores:
          * no a.e.t.: single score = HT
          * with a.e.t.: try to interpret as '(HT, FT90)' if two present; if one present, assume it's HT.
      - If 'pen.' present, we *do not* trust any 'x-y' immediately before 'pen.' as real shootout score.
    """
    s = tail.strip()
    went_to_penalties = bool(PEN_TAG_RE.search(s))

    # Extract trailing parenthetical content (e.g., '(1-0)' or '(0-1, 1-1)')
    paren_ht = None
    paren_ft90 = None
    m_paren = re.search(r"\(([^)]+)\)\s*$", s)
    if m_paren:
        inner = m_paren.group(1).strip()
        # Remove the parentheses part from further text
        s = s[:m_paren.start()].rstrip()
        parts = [p.strip() for p in inner.split(",")]
        if len(parts) == 1:
            m_sc = SCORE_RE.search(parts[0])
            if m_sc:
                paren_ht = (int(m_sc.group(1)), int(m_sc.group(2)))
        elif len(parts) >= 2:
            m_sc1 = SCORE_RE.search(parts[0])
            m_sc2 = SCORE_RE.search(parts[1])
            if m_sc1:
                paren_ht = (int(m_sc1.group(1)), int(m_sc1.group(2)))
            if m_sc2:
                paren_ft90 = (int(m_sc2.group(1)), int(m_sc2.group(2)))

    # AET score if present
    aet = None
    if AET_TAG_RE.search(s):
        # Look for the score immediately before 'a.e.t.'
        m_aet = re.search(r"(\d+)\s*-\s*(\d+)\s*a\.e\.t\.", s, flags=re.IGNORECASE)
        if m_aet:
            aet = (int(m_aet.group(1)), int(m_aet.group(2)))
        # Remove everything up to and including 'a.e.t.' to avoid confusion when searching FT
        s = re.sub(r".*a\.e\.t\.\s*", "", s, flags=re.IGNORECASE).strip()

    # After removing AET and parentheses, try to get a sensible FT.
    # If 'pen.' is present, ignore any score immediately before it (often '4-4' placeholder).
    ft = None
    if went_to_penalties:
        # Prefer FT90 from parentheses if present; otherwise leave None
        if paren_ft90:
            ft = paren_ft90
        else:
            # Sometimes parentheses only had HT; in that case, FT90 unknown
            ft = None
    else:
        # No penalties; take the last score in the remaining string as FT, if any
        m_scores = list(SCORE_RE.finditer(s))
        if m_scores:
            g = m_scores[-1]
            ft = (int(g.group(1)), int(g.group(2)))
        elif paren_ft90:
            ft = paren_ft90  # fallback

    # HT from parentheses if available
    ht = paren_ht

    return {
        "ft": ft,
        "ht": ht,
        "aet": aet,
        "went_to_penalties": went_to_penalties,
    }

def result_from_perspective(team_goals: int | None, opp_goals: int | None):
    if team_goals is None or opp_goals is None:
        return None
    if team_goals > opp_goals:
        return "W"
    if team_goals < opp_goals:
        return "L"
    return "D"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="Root folder containing season folders (e.g., ./data/champions-league)")
    ap.add_argument("--out", required=True, help="Output CSV file path")
    args = ap.parse_args()

    root = Path(args.root)
    out_path = Path(args.out)
    rows = []

    # Sort season folders like '2011-12', '2012-13', ...
    for season_dir in sorted(root.iterdir()):
        if not season_dir.is_dir():
            continue
        season_name = season_dir.name  # e.g., '2011-12'
        cl_txt = season_dir / "cl.txt"
        if not cl_txt.exists():
            continue

        # Season string for CSV (e.g., '2011/12')
        season_parts = season_name.split("-")
        if len(season_parts) == 2 and len(season_parts[1]) == 2:
            season_csv = f"{season_parts[0]}/{season_parts[1]}"
        else:
            season_csv = f"{season_parts[0]}/{season_parts[1]}" if len(season_parts) == 2 else season_name.replace("-", "/")

        current_stage = None
        current_date = None
        last_time = None

        with cl_txt.open("r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.rstrip("\n")
                if not line.strip():
                    continue

                # Stage line
                m_stage = STAGE_LINE_RE.match(line)
                if m_stage:
                    current_stage = m_stage.group(1).strip()

                    # Normalize group stage names: collapse "Group A", "Group B", ... into just "Group"
                    if current_stage.lower().startswith("group"):
                        # remove any trailing letter/number after "Group"
                        current_stage = re.sub(r"^Group\s+[A-Z0-9]+", "Group", current_stage, flags=re.IGNORECASE)

                    continue

                # Date line
                m_date = DATE_LINE_RE.match(line)
                if m_date:
                    month_str, day_str, explicit_year = m_date.groups()
                    year = infer_year(month_str, season_name, explicit_year)
                    month = MONTHS[month_str]
                    day = int(day_str)
                    try:
                        current_date = datetime(year, month, day).strftime("%Y-%m-%d")
                    except ValueError:
                        # Fallback: skip invalid dates
                        current_date = None
                    last_time = None  # reset time at new date block
                    continue

                # Match line
                m_match = MATCH_LINE_RE.match(line)
                if m_match and current_date:
                    hh, mm, team_a, country_a, team_b, country_b, tail = m_match.groups()
                    match_time = norm_time(hh, mm, last_time)
                    if match_time:
                        last_time = match_time  # update sticky time

                    parsed = parse_tail(tail)

                    # Compose two long-format rows: team A (home) and team B (away)
                    def add_row(team, team_cty, opp, opp_cty, venue, ft, ht, aet, went_to_penalties):
                        # Decide which score to use for 'result':
                        # Prefer AET if present; else FT; if penalties, leave result None (unknown winner here)
                        res_goals = None
                        opp_goals = None
                        if aet is not None:
                            res_goals, opp_goals = aet
                        elif ft is not None:
                            res_goals, opp_goals = ft

                        # Flip scores depending on perspective
                        if venue == "home":
                            tg, og = res_goals, opp_goals
                            ft_team, ft_opp = ft if ft is not None else (None, None)
                            ht_team, ht_opp = ht if ht is not None else (None, None)
                            aet_team, aet_opp = aet if aet is not None else (None, None)
                        else:
                            # Away perspective: swap
                            tg, og = (res_goals, opp_goals) if res_goals is not None else (None, None)
                            if tg is not None and og is not None:
                                tg, og = og, tg  # invert
                            if ft is not None:
                                ft_team, ft_opp = ft[1], ft[0]
                            else:
                                ft_team, ft_opp = None, None
                            if ht is not None:
                                ht_team, ht_opp = ht[1], ht[0]
                            else:
                                ht_team, ht_opp = None, None
                            if aet is not None:
                                aet_team, aet_opp = aet[1], aet[0]
                            else:
                                aet_team, aet_opp = None, None

                        result = None
                        if not went_to_penalties:
                            result = result_from_perspective(tg, og)
                        else:
                            # For penalties, we cannot reliably infer winner from this file alone.
                            # Leave result empty; can be backfilled by cross-stage logic later.
                            result = None

                        rows.append({
                            "date": current_date,
                            "time": match_time,
                            "competition": "UEFA Champions League",
                            "season": season_csv,
                            "stage": current_stage,
                            "team": team,
                            "team_country": team_cty,
                            "opponent": opp,
                            "opponent_country": opp_cty,
                            "venue": venue,
                            "ht_team_score": ht_team,
                            "ht_opponent_score": ht_opp,
                            "ft_team_score": ft_team,
                            "ft_opponent_score": ft_opp,
                            "aet_score": f"{aet_team}-{aet_opp}" if (aet_team is not None and aet_opp is not None) else None,
                            "pen_score": None,  # not available reliably in OpenFootball text
                            "result": result,
                        })

                    add_row(team_a, country_a, team_b, country_b, "home",
                            parsed["ft"], parsed["ht"], parsed["aet"], parsed["went_to_penalties"])
                    add_row(team_b, country_b, team_a, country_a, "away",
                            parsed["ft"], parsed["ht"], parsed["aet"], parsed["went_to_penalties"])
                # else: ignore lines we don't understand for now

    # Write CSV
    fieldnames = [
        "date","time","competition","season","stage",
        "team","team_country","opponent","opponent_country",
        "venue",
        "ht_team_score","ht_opponent_score",
        "ft_team_score","ft_opponent_score",
        "aet_score","pen_score","result"
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)

    print(f"Done. Wrote {len(rows)} rows to {out_path}")

if __name__ == "__main__":
    main()
