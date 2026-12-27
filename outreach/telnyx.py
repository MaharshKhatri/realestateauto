"""Authenticated reads against the configured Telnyx sender. No cached campaign fallback."""

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
from uuid import UUID

import httpx

from core import config
from engine.call_queue import normalize_phone
from engine.number_screen import structural_problem
from engine.sms_gateway import SMSGatewayConfig

from .legacy import point


def e164(raw):
    value = point("sms", raw)
    if value != normalize_phone(raw) or structural_problem(value):
        raise ValueError("unsupported NANP number")
    return value


def profile():
    config.load_dotenv()
    cfg = SMSGatewayConfig.from_env()
    if not cfg.telnyx_api_key:
        raise ValueError("TELNYX_API_KEY missing")
    return {
        "profile_id": str(UUID(cfg.telnyx_messaging_profile_id or "")),
        "number": e164(cfg.default_from_number or ""),
        "webhook": cfg.telnyx_webhook_url,
        "name": config.env("TELNYX_MESSAGING_PROFILE_NAME"),
    }


def request(path):
    if not re.fullmatch(r"/[A-Za-z0-9%_/?+.=&\[\]-]+", path) or path.startswith("//"):
        raise ValueError("invalid path")
    key = config.env("TELNYX_API_KEY")
    if not key:
        raise ValueError("authentication missing")
    r = httpx.get(
        "https://api.telnyx.com/v2" + path,
        headers={
            "Authorization": "Bearer " + key,
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        },
        follow_redirects=False,
        timeout=12,
    )
    r.raise_for_status()
    return r.json()


def status(value):
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[A-Z_]{2,40}", value)
        else "unknown"
    )


def probe(t, get=request):
    number = e164(t["number"])
    pid = str(UUID(t["profile_id"]))
    result = {
        "checked_at": datetime.now(UTC).isoformat(),
        "sender_ending": number[-4:],
        "e164": True,
        "campaign": "unknown",
        "brand": "unknown",
        "assignment": "unknown",
        "profile_match": False,
        "number_profile_match": False,
        "checked": False,
        "provider_ready": False,
        "checks": {},
    }

    def read(name, path):
        try:
            obj = get(path)
            if not isinstance(obj, dict):
                raise TypeError()
            result["checks"][name] = "ok"
            return obj
        except httpx.HTTPStatusError as exc:
            result["checks"][name] = "HTTP " + str(exc.response.status_code)
        except (ValueError, TypeError, KeyError, httpx.HTTPError) as exc:
            result["checks"][name] = type(exc).__name__
        return {}

    def row(name, path):
        data = read(name, path)
        data = data.get("data", data)
        return data if isinstance(data, dict) else {}

    def valid(x):
        return isinstance(x, str) and bool(re.fullmatch(r"[\w-]{1,80}", x, re.ASCII))

    link = row("assignment", "/10dlc/phone_number_campaigns/" + quote(number, safe=""))
    if link.get("phoneNumber") == number:
        result["assignment"] = status(link.get("assignmentStatus"))
        cid = link.get("campaignId")
        if valid(cid):
            campaign = row("campaign", "/10dlc/campaign/" + cid)
            if campaign.get("campaignId") == cid and campaign.get("mock") is not True:
                result["campaign"] = status(campaign.get("campaignStatus"))
                bid = campaign.get("brandId")
                if valid(bid) and bid == link.get("brandId"):
                    brand = row("brand", "/10dlc/brand/" + bid)
                    if brand.get("brandId") == bid and brand.get("mock") is not True:
                        result["brand"] = status(brand.get("identityStatus"))
    if "campaign" not in result["checks"]:
        result["checks"]["campaign"] = "blocked_no_verified_assignment_id"
    cfg = row("profile", "/messaging_profiles/" + pid)
    result["profile_match"] = bool(
        t.get("webhook")
        and cfg.get("id") == pid
        and cfg.get("enabled") is True
        and cfg.get("webhook_url") == t["webhook"]
        and (not t.get("name") or cfg.get("name") == t["name"])
    )
    matches = []
    for page in range(1, 101):
        response = read(
            "numbers",
            f"/messaging_profiles/{pid}/phone_numbers?page[number]={page}&page[size]=100",
        )
        pages = response.get("meta") or {}
        if (
            not isinstance(pages, dict)
            or type(pages.get("total_pages")) is not int
            or not isinstance(response.get("data"), list)
        ):
            break
        matches.extend(
            r
            for r in response["data"]
            if isinstance(r, dict) and r.get("phone_number") == number
        )
        if page >= pages["total_pages"]:
            result["number_profile_match"] = (
                len(matches) == 1 and matches[0].get("messaging_profile_id") == pid
            )
            break
    info = row("balance", "/balance")
    if info.get("currency") == "USD":
        try:
            bal = Decimal(str(info.get("balance")))
            if bal.is_finite() and abs(bal) < 10**9:
                result["balance_micro_usd"] = int(bal * 1000000)
        except (ValueError, InvalidOperation):
            pass
    result["checked"] = all(
        result[k] != "unknown" for k in ("campaign", "assignment", "brand")
    )
    result["provider_ready"] = bool(
        result["checked"]
        and result["profile_match"]
        and result["number_profile_match"]
        and result["assignment"] == "ASSIGNED"
        and result["campaign"] == "MNO_PROVISIONED"
        and result["brand"] in {"VERIFIED", "VETTED_VERIFIED"}
        and result.get("balance_micro_usd", 0) > 0
    )
    return result


def lookup(phone, get=request):
    """Only an explicit mobile result on the requested destination passes."""
    from engine.carrier_lookup import LANDLINE_TYPES

    number = e164(phone)
    try:
        record = get("/number_lookup/" + quote(number, safe="") + "?type=carrier")
        data = record["data"]
        if (
            data.get("phone_number") != number
            or data.get("valid_number") is False
            or data.get("errors")
            or record.get("errors")
        ):
            return "unknown"
        carrier = data["carrier"]
        if carrier.get("error_code") or carrier.get("error"):
            return "unknown"
        kind = carrier["type"].strip().lower()
        if kind == "mobile":
            return "mobile"
        if kind in LANDLINE_TYPES:
            return "landline"
        if kind in {"voip", "toll_free", "toll free", "fixed line or mobile"}:
            return "non_mobile"
    except (ValueError, TypeError, KeyError, AttributeError, httpx.HTTPError):
        pass
    return "unknown"
