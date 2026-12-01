"""
AjayaDesign Automation — Stripe Payment Link API.

Creates on-demand Stripe Payment Links with a custom amount and the
card-processing fee grossed up so the recipient nets the full amount.

Used by client admin panels (e.g. Sanz the Nanny) to generate a
pay-by-card link that can be texted to a customer.

Security: requires an X-Admin-Token header matching PAYMENT_ADMIN_TOKEN.
"""

import logging
import math

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from api.config import settings

logger = logging.getLogger(__name__)

payments_router = APIRouter(prefix="/payments", tags=["payments"])

STRIPE_API = "https://api.stripe.com/v1"

# Stripe standard US card fee.
FEE_PERCENT = 0.029
FEE_FIXED = 0.30


class PaymentLinkRequest(BaseModel):
    amount_net: float = Field(..., gt=0, le=100000, description="Amount the recipient should net, in USD")
    description: str = Field(..., min_length=1, max_length=200)
    client_name: str | None = Field(default=None, max_length=120)
    client_phone: str | None = Field(default=None, max_length=40)
    add_fee: bool = Field(default=True, description="Add the card fee on top of amount_net")
    track_id: str | None = Field(default=None, max_length=80, description="Firebase key for the tracked /pay page")


class PaymentLinkResponse(BaseModel):
    url: str
    payment_link_id: str
    amount_net: float
    fee: float
    amount_total: float
    description: str


def _gross_up(net: float) -> float:
    """Return the total to charge so the recipient nets `net` after Stripe fees."""
    gross = (net + FEE_FIXED) / (1 - FEE_PERCENT)
    return math.ceil(gross * 100) / 100  # round up to the cent


def _check_admin(token: str | None) -> None:
    expected = settings.payment_admin_token
    if not expected:
        raise HTTPException(status_code=503, detail="Payment endpoint not configured (PAYMENT_ADMIN_TOKEN unset)")
    if not token or token != expected:
        raise HTTPException(status_code=401, detail="Invalid admin token")


async def _stripe_post(client: httpx.AsyncClient, path: str, data: dict) -> dict:
    resp = await client.post(
        f"{STRIPE_API}/{path}",
        data=data,
        auth=(settings.stripe_secret_key, ""),
    )
    body = resp.json()
    if resp.status_code >= 400:
        msg = body.get("error", {}).get("message", "Stripe API error")
        logger.error("Stripe %s failed: %s", path, msg)
        raise HTTPException(status_code=502, detail=f"Stripe: {msg}")
    return body


@payments_router.post("/create-link", response_model=PaymentLinkResponse)
async def create_payment_link(
    req: PaymentLinkRequest,
    x_admin_token: str | None = Header(default=None),
) -> PaymentLinkResponse:
    """Create a Stripe Payment Link for a custom amount (+ optional card fee)."""
    _check_admin(x_admin_token)

    if not settings.stripe_secret_key:
        raise HTTPException(status_code=503, detail="STRIPE_SECRET_KEY not configured")

    net = round(req.amount_net, 2)
    total = _gross_up(net) if req.add_fee else net
    fee = round(total - net, 2)
    total_cents = int(round(total * 100))

    async with httpx.AsyncClient(timeout=20.0) as client:
        # 1. Create a one-off price with an ad-hoc product name.
        price = await _stripe_post(
            client,
            "prices",
            {
                "unit_amount": total_cents,
                "currency": "usd",
                "product_data[name]": req.description[:200],
            },
        )

        # 2. Create the payment link for that price.
        link_data = {
            "line_items[0][price]": price["id"],
            "line_items[0][quantity]": 1,
            "metadata[source]": "sanz_nanny",
            "metadata[amount_net]": f"{net:.2f}",
            "metadata[card_fee]": f"{fee:.2f}",
            "metadata[description]": req.description[:200],
        }
        if req.track_id:
            link_data["metadata[track_id]"] = req.track_id
        if req.client_name:
            link_data["metadata[client_name]"] = req.client_name
        if req.client_phone:
            link_data["metadata[client_phone]"] = req.client_phone

        link = await _stripe_post(client, "payment_links", link_data)

    logger.info("Created payment link %s for $%.2f (net $%.2f, fee $%.2f)", link["id"], total, net, fee)

    return PaymentLinkResponse(
        url=link["url"],
        payment_link_id=link["id"],
        amount_net=net,
        fee=fee,
        amount_total=total,
        description=req.description,
    )


@payments_router.get("/whoami")
async def whoami(request: Request) -> dict:
    """
    Return the caller's public IP + approximate geo, resolved server-side.

    Used by the /pay tracking page: third-party client-side geo services are
    often blocked by ad-blockers/VPNs, but this endpoint sees the real client
    IP via Cloudflare headers and looks up geo from the server (not blocked).
    """
    # Cloudflare tunnel forwards the real client IP in CF-Connecting-IP.
    ip = (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "")
    )
    result = {
        "ip": ip or "unknown",
        "city": "",
        "region": "",
        "country": request.headers.get("cf-ipcountry", ""),
    }

    if ip:
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                r = await client.get(
                    f"http://ip-api.com/json/{ip}",
                    params={"fields": "status,country,regionName,city,query"},
                )
                d = r.json()
                if d.get("status") == "success":
                    result["ip"] = d.get("query", ip)
                    result["city"] = d.get("city", "")
                    result["region"] = d.get("regionName", "")
                    result["country"] = d.get("country", result["country"])
        except Exception as e:
            logger.debug("whoami geo lookup failed: %s", e)

    return result
