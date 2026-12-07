"""Build split-adjusted volume from the original share count (never compound a rounded value)."""
from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta
from fractions import Fraction
import logging
import math

from sqlalchemy import text


START = date(2016, 1, 1)
EVENT_TYPES = {"株式分割": "1", "株式併合": "2", "ライツイシュー": "3"}
logger = logging.getLogger(__name__)


def volume_intervals(events, last_day):
    """Disjoint inclusive intervals, with each split applied strictly before its ex-date."""
    end = last_day
    multiplier = Fraction(1)
    for cutoff, ratio in sorted(events.items(), reverse=True):
        if cutoff < end:
            yield cutoff + timedelta(days=1), end, multiplier
        multiplier *= ratio
        end = min(cutoff, end)
    if START <= end:
        yield START, end, multiplier


def _split_events(engine, api_client):
    with engine.connect() as conn:
        days = list(conn.execute(text(
            "SELECT DISTINCT Date FROM org.daily_prices ORDER BY Date"
        )).scalars())
        logs = conn.execute(text("""
            SELECT scode, exe_date, ratio, type FROM jps.sp_rev_log
            WHERE exe_date >= :start ORDER BY scode, exe_date
        """), {"start": START}).all()
        raw = conn.execute(text("""
            SELECT Code, Date, AdjustmentFactor, ExRT FROM org.daily_prices
            WHERE Date >= :start AND RIGHT(Code, 1)='0' AND AdjustmentFactor <> 1
        """), {"start": START}).all()
    if not days:
        raise RuntimeError("No trading dates found in org.daily_prices")
    last_day = days[-1]
    logged = {}
    for code, cutoff, ratio, kind in logs:
        key = (code, cutoff)
        if key in logged and logged[key] != (ratio, kind):
            raise ValueError(f"Conflicting adjustment records for {key}")
        logged[key] = (ratio, kind)

    result = defaultdict(dict)
    types = []
    for full_code, ex_date, factor, kind in raw:
        code = full_code[:4]
        i = bisect_right(days, ex_date) - 1
        cutoff = days[i - 1] if i else ex_date - timedelta(days=1)
        log = logged.pop((code, cutoff), None)
        if not kind:
            # Older installations did not persist the J-Quants ex-rights type.
            if log and log[1] in EVENT_TYPES and (
                log[1] == "ライツイシュー" or math.isclose(log[0] * factor, 1, rel_tol=1e-5)
            ):
                kind = EVENT_TYPES[log[1]]
            else:
                rows = api_client.get("/equities/bars/daily", params={
                    "code": full_code, "from": ex_date.isoformat(), "to": ex_date.isoformat(),
                }).get("data", [])
                if len(rows) != 1 or (rows[0]["Code"], rows[0]["Date"]) != (full_code, str(ex_date)):
                    raise ValueError(f"Cannot identify the ex-rights type for {full_code} {ex_date}")
                kind = rows[0].get("ExRT")
                if kind in ("1", "2") and not math.isclose(rows[0]["AdjFactor"], factor):
                    raise ValueError(f"Conflicting split factors for {full_code} {ex_date}")
            types.append({"code": full_code, "day": ex_date, "kind": kind})
        if kind not in ("1", "2", "3") or not math.isfinite(factor) or factor <= 0:
            raise ValueError(f"Invalid adjustment for {full_code} {ex_date}: {kind}, {factor}")
        if kind != "3" and cutoff >= START:
            result[code][cutoff] = 1 / Fraction(str(factor)).limit_denominator(1_000_000)

    # For issues/dates outside J-Quants coverage, use the historic applied split log.
    # An available quote with factor 1 takes precedence over a conflicting log.
    with engine.begin() as conn:
        if types:
            conn.execute(text("""
                UPDATE org.daily_prices SET ExRT=:kind WHERE Code=:code AND Date=:day AND ExRT IS NULL
            """), types)
        for (code, cutoff), (ratio, kind) in logged.items():
            if kind not in ("株式分割", "株式併合") or cutoff >= last_day:
                continue
            if cutoff >= days[0]:
                next_day = days[bisect_right(days, cutoff)]
                exists = conn.execute(text("""
                    SELECT 1 FROM org.daily_prices WHERE Code=:code AND Date=:day
                """), {"code": code + "0", "day": next_day}).first()
                if exists:
                    continue
            if not math.isfinite(ratio) or ratio <= 0:
                raise ValueError(f"Invalid split ratio for {code} {cutoff}: {ratio}")
            result[code][cutoff] = Fraction(str(ratio)).limit_denominator(1_000_000)
    return result


def refresh_adjusted_volume(engine, api_client):
    """Reconcile all stored equities, including delistings, late quotes and revised events."""
    events = _split_events(engine, api_client)
    with engine.connect() as conn:
        codes = conn.execute(text("""
            SELECT scode, MAX(date) FROM jps.sp_d
            WHERE scode NOT IN ('0001', '0002') GROUP BY scode HAVING MAX(date)>=:start
            ORDER BY scode
        """), {"start": START}).all()

    # Round a rational share count to tenths, avoiding intermediate decimal division rounding.
    value = "ROUND(CAST(Volume AS DECIMAL(40,16)) * :num / :den, 1)"
    changed = 0
    for offset in range(0, len(codes), 25):
        with engine.begin() as conn:
            for code, last_day in codes[offset:offset + 25]:
                for begin, end, ratio in volume_intervals(events[code], last_day):
                    params = {"code": code, "begin": begin, "end": end,
                              "num": ratio.numerator, "den": ratio.denominator}
                    expected = "Volume" if ratio == 1 else value
                    where = (f"scode=:code AND date BETWEEN :begin AND :end "
                             f"AND NOT (AdjustedVolume <=> {expected})")
                    if conn.execute(text(f"SELECT 1 FROM jps.sp_d WHERE {where} LIMIT 1"), params).first():
                        changed += conn.execute(text(
                            f"UPDATE jps.sp_d SET AdjustedVolume={expected} WHERE {where}"
                        ), params).rowcount
        if offset % 500 == 0:
            logger.info("Adjusted volume: %s/%s codes, %s updated rows",
                        min(offset + 25, len(codes)), len(codes), changed)
    logger.info("Adjusted volume complete: %s codes, %s updated rows", len(codes), changed)
    return changed
