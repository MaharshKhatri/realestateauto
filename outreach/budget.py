"""Atomic allocation of USD microdollars before each billable operation."""

from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from .migration import LIMIT_MICRO_USD, charges, locked, release

ET = ZoneInfo("America/New_York")
LOOKUP = 10_000
SMS_PART = 30_000


def month(now):
    return datetime.fromtimestamp(now, ET).strftime("%Y-%m")


def reserve(engine, operation, cost, now, balance):
    if type(cost) is not int or cost <= 0 or type(balance) is not int or cost > balance:
        raise ValueError("balance_or_price_hold")
    period = month(now)
    with locked(engine) as con:
        limit = con.scalar(select(release.c.cap_micro_usd).where(release.c.id == 1))
        if not limit or limit > LIMIT_MICRO_USD:
            raise ValueError("missing_budget")
        if con.scalar(
            select(charges.c.operation).where(charges.c.operation == operation)
        ):
            raise ValueError("already_reserved")
        if (con.scalar(select(func.max(charges.c.recorded_at))) or 0) > now:
            raise ValueError("clock_regression")
        used = (
            con.scalar(
                select(func.sum(charges.c.cost_micro_usd)).where(
                    charges.c.period == period
                )
            )
            or 0
        )
        if used + cost > limit:
            raise ValueError("monthly_budget_exhausted")
        con.execute(
            charges.insert().values(
                operation=operation, period=period, cost_micro_usd=cost, recorded_at=now
            )
        )
    return limit - used - cost


def opening(engine, statement, now):
    """One pre-integration allocation per Eastern month. Reject stale statements."""
    period = month(now)
    amount = statement["cost_micro_usd"]
    if (
        statement["period"] != period
        or not statement.get("evidence_ref")
        or type(amount) is not int
        or not 0 <= amount <= LIMIT_MICRO_USD
    ):
        raise ValueError("bad statement")
    if amount == 0:
        return {"period": period, "opening_micro_usd": 0}
    remaining = reserve(engine, "opening/" + period, amount, now, LIMIT_MICRO_USD)
    return {
        "period": period,
        "opening_micro_usd": amount,
        "remaining_micro_usd": remaining,
    }
