"""v6.2c-2 item 3: runner hook. When a listing agent writes back on a deal (e-mail or text; deal_ledger stores it as last_seller_at), the
top 10 matched buyers get a no-address teaser once (city, beds / baths, a $25K band; a buy-box question only in Michigan / Alabama).
Staged as metro_pitch actions: desk_dispatch sends them under every cold gate."""
from __future__ import annotations

from datetime import datetime


def tick(now: datetime) -> int:
    from engine import anthropic_dispo_brain
    return anthropic_dispo_brain.tick_reply_teasers(now)


RUNNER_HOOKS = {"reply_teasers": tick}
