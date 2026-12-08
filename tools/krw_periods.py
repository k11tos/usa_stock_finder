"""KST date windows for the precomputed KRW dashboard."""

import pandas as pd

PERIODS = ("1W", "1M", "3M", "YTD", "ALL")


def period_windows(dates, calendar):
    """Yield inclusive windows ending at the latest selected KST observation."""
    end = dates.iloc[-1] if len(dates) else None
    starts = (end - pd.DateOffset(days=7), end - pd.DateOffset(months=1),
              end - pd.DateOffset(months=3), end.replace(month=1, day=1)) if end is not None else (None,) * 4
    for name, start in zip(PERIODS, starts):
        offset = 0 if start is None else int(dates.searchsorted(start))
        opening = dates.iloc[offset] if end is not None else None
        coverage = None
        if start is not None and start < opening:
            leading_days = pd.date_range(start, opening, inclusive="left")
            closed = not calendar.warnings and all(
                calendar.days.get(day.date().isoformat()) == "closed" for day in leading_days
            )
            coverage = "closed_start" if closed else "short_history"
        yield name, offset, {
            "requested_start_date": start.date().isoformat() if start is not None else None,
            "requested_end_date": end.date().isoformat() if end is not None else None,
            "period_coverage": coverage,
        }
