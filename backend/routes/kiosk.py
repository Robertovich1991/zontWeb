"""Kiosk API for hotel lobby self-service booking terminals."""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime, timezone
import httpx
import logging
import secrets
import string
import re
import os
import stripe
import qrcode
import io
import base64

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/kiosk", tags=["kiosk"])

CSHARP_API = os.environ.get("CSHARP_API_URL", "https://api.zont.cab")
TIMEOUT = 15.0
STRIPE_SECRET = os.environ.get("STRIPE_LIVE_SECRET_KEY", "")
stripe.api_key = STRIPE_SECRET

db = None

def set_db(database):
    global db
    db = database


# ---------- Models ----------

class KioskCustomPriceRequest(BaseModel):
    destinationLat: float
    destinationLng: float
    destinationAddress: str
    destinationName: str


class KioskBookingRequest(BaseModel):
    hotelSlug: str
    clientName: str
    clientPhone: str
    clientEmail: Optional[str] = ""
    destination: str
    destinationAddress: str
    destLat: Optional[float] = None
    destLng: Optional[float] = None
    date: str
    time: str
    vehicleType: str
    price: float
    passengers: int = 1
    utcOffset: Optional[int] = None
    deviceId: Optional[str] = None
    searchId: Optional[str] = None
    receptionCode: Optional[str] = None


# ---------- Helpers ----------

def gen_reference():
    return "ZK-" + ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(5))


POPULAR_DESTINATIONS = [
    {"name": "Charles de Gaulle (CDG)", "address": "Aeroport Charles de Gaulle (CDG), 95700 Roissy-en-France", "lat": 49.0097, "lng": 2.5479, "icon": "plane"},
    {"name": "Orly (ORY)", "address": "Aeroport d'Orly, 94390 Orly", "lat": 48.7262, "lng": 2.3652, "icon": "plane"},
    {"name": "Beauvais (BVA)", "address": "Aeroport de Beauvais-Tille, 60000 Tille", "lat": 49.4544, "lng": 2.1128, "icon": "plane"},
    {"name": "Gare de Lyon", "address": "Gare de Lyon, 75012 Paris", "lat": 48.8443, "lng": 2.3743, "icon": "train"},
    {"name": "Gare du Nord", "address": "Gare du Nord, 75010 Paris", "lat": 48.8809, "lng": 2.3553, "icon": "train"},
    {"name": "Disneyland Paris", "address": "Disneyland Paris, 77700 Marne-la-Vallee", "lat": 48.8674, "lng": 2.7836, "icon": "star"},
]


async def ensure_demo_hotel():
    """Create a demo hotel if none exist."""
    if db is None:
        return
    count = await db.kiosk_hotels.count_documents({})
    if count == 0:
        await db.kiosk_hotels.insert_one({
            "slug": "bristol",
            "name": "Hotel Le Bristol Paris",
            "address": "112 Rue du Faubourg Saint-Honore, 75008 Paris",
            "lat": 48.8718,
            "lng": 2.3161,
            "destinations": POPULAR_DESTINATIONS,
            "createdAt": datetime.now(timezone.utc).isoformat(),
        })
        logger.info("Demo kiosk hotel 'bristol' created")


# ---------- Endpoints ----------

@router.post("/{slug}/reset-destinations")
async def reset_kiosk_destinations(slug: str):
    """Reset a hotel's destination list to the current defaults (admin utility)."""
    if db is None:
        raise HTTPException(500, "Database not available")
    result = await db.kiosk_hotels.update_one(
        {"slug": slug},
        {"$set": {"destinations": POPULAR_DESTINATIONS}},
    )
    if result.matched_count == 0:
        raise HTTPException(404, f"Hotel '{slug}' not found")
    return {"success": True, "destinations": POPULAR_DESTINATIONS}


@router.get("/{slug}/manifest.json")
async def get_kiosk_manifest(slug: str):
    """Dynamic PWA manifest for a specific hotel kiosk.
    Makes "Add to Home Screen" install the kiosk directly to that hotel.
    """
    if db is None:
        raise HTTPException(500, "Database not available")
    hotel = await db.kiosk_hotels.find_one({"slug": slug}, {"_id": 0})
    if not hotel:
        raise HTTPException(404, "Hotel not found")

    return {
        "name": f"Zont Transfer — {hotel.get('name', 'Kiosk')}",
        "short_name": "Zont Kiosk",
        "description": "Reservez votre chauffeur prive — service hotel 24h/24",
        "start_url": f"/kiosk/{slug}",
        "scope": f"/kiosk/{slug}",
        "display": "fullscreen",
        "orientation": "any",
        "background_color": "#0b1120",
        "theme_color": "#0b1120",
        "categories": ["travel", "business"],
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }


@router.get("/{slug}")
async def get_hotel_kiosk(slug: str):
    """Get hotel info for kiosk display."""
    if db is None:
        raise HTTPException(500, "Database not available")
    hotel = await db.kiosk_hotels.find_one({"slug": slug}, {"_id": 0})
    if not hotel:
        raise HTTPException(404, "Hotel not found")
    return hotel


@router.post("/{slug}/prices")
async def get_kiosk_prices(slug: str):
    """Fetch real-time prices from C# API for all popular destinations."""
    if db is None:
        raise HTTPException(500, "Database not available")
    hotel = await db.kiosk_hotels.find_one({"slug": slug}, {"_id": 0})
    if not hotel:
        raise HTTPException(404, "Hotel not found")

    # One-time auto-migration: replace legacy "CDG Terminal 1/2" entries with the new airport list
    if any((d.get("name") or "").startswith("CDG Terminal") for d in hotel.get("destinations", [])):
        await db.kiosk_hotels.update_one({"slug": slug}, {"$set": {"destinations": POPULAR_DESTINATIONS}})
        hotel["destinations"] = POPULAR_DESTINATIONS
        logger.info(f"Kiosk '{slug}': legacy destinations migrated to new airport list")

    hotel_coords = {"latitude": hotel["lat"], "longitude": hotel["lng"]}
    results = []

    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for dest in hotel.get("destinations", []):
            if dest.get("hidden"):
                continue  # borne config: destination masquee pour cet hotel
            dest_coords = {"latitude": dest["lat"], "longitude": dest["lng"]}
            try:
                resp = await client.post(
                    f"{CSHARP_API}/api/PreorderDistance/driverTypesTwo",
                    json=[hotel_coords, dest_coords],
                )
                if resp.status_code == 200:
                    data = resp.json()
                    vehicles = []
                    if isinstance(data, list):
                        for v in data:
                            vehicles.append({
                                "tripType": (v.get("tripType") or "").strip(),
                                "minAmount": round(v.get("minAmount", 0)),
                                "maxAmount": round(v.get("maxAmount", 0)),
                                "duration": round(v.get("duration", 0)),
                                "distance": round(v.get("distance", 0)),
                                "passenger": v.get("passenger", 0),
                                "luggage": v.get("luggage", 0),
                                "imagePath": v.get("imagePath", ""),
                                "description": v.get("description", ""),
                            })
                    results.append({
                        **dest,
                        "vehicles": vehicles,
                        "cheapest": min((v["maxAmount"] for v in vehicles if v["maxAmount"] > 0), default=0),
                    })
                else:
                    logger.warning(f"C# pricing for {dest['name']}: HTTP {resp.status_code}")
                    results.append({**dest, "vehicles": [], "cheapest": 0})
            except Exception as e:
                logger.warning(f"C# pricing error for {dest['name']}: {e}")
                results.append({**dest, "vehicles": [], "cheapest": 0})

    return {"hotel": hotel, "destinations": results}


class KioskHourlyPriceRequest(BaseModel):
    hours: int


# Cache for C# TripsPrice grid (refreshed every 1h)
_trips_price_cache = {"data": None, "fetched_at": None}


async def fetch_csharp_trips_price():
    """Fetch authoritative hourly pricing grid from C# admin (per-vehicle perMinuteForTime + baseFare).
    Cached in memory for 1h to avoid hammering C#.
    """
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    now = _dt.now(_tz.utc)
    if _trips_price_cache["data"] and _trips_price_cache["fetched_at"] \
            and (now - _trips_price_cache["fetched_at"]) < _td(hours=1):
        return _trips_price_cache["data"]

    company_user = os.environ.get("CSHARP_COMPANY_USERNAME") or "Nandetiri1@gmail.com"
    company_pwd = os.environ.get("CSHARP_COMPANY_PASSWORD") or "12345678"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        login = await client.post(
            f"{CSHARP_API}/api/Login/company",
            json={"username": company_user, "password": company_pwd},
            headers={"Content-Type": "application/json"},
        )
        if login.status_code != 200:
            raise HTTPException(502, "C# company auth failed")
        token = login.json().get("accessToken", "")
        resp = await client.get(
            f"{CSHARP_API}/api/TripsPrice",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        if resp.status_code != 200:
            raise HTTPException(502, "C# TripsPrice unreachable")
        data = resp.json()

    _trips_price_cache["data"] = data
    _trips_price_cache["fetched_at"] = now
    return data


@router.post("/{slug}/hourly-price")
async def get_kiosk_hourly_price(slug: str, req: KioskHourlyPriceRequest):
    """Compute disposal (chauffeur-by-hour) pricing from the public C# driverTypesWithStatus API.

    Same source as the main site's /hourly-booking page (no auth required).
    Formula: price = baseFare + (perMinuteForTime * hours * 60), bounded by minimum.
    """
    if db is None:
        raise HTTPException(500, "Database not available")
    if req.hours < 1 or req.hours > 24:
        raise HTTPException(400, "Hours must be between 1 and 24")
    hotel = await db.kiosk_hotels.find_one({"slug": slug}, {"_id": 0})
    if not hotel:
        raise HTTPException(404, "Hotel not found")

    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{CSHARP_API}/api/Distance/driverTypesWithStatus",
            json={"latitude": hotel["lat"], "longitude": hotel["lng"]},
            headers={"Content-Type": "application/json"},
        )
        if resp.status_code != 200:
            raise HTTPException(502, "C# driverTypes unreachable")
        grid = resp.json() or []

    minutes = req.hours * 60
    vehicles = []
    for v in grid:
        trip_type = (v.get("tripTypes") or "").strip()
        if not trip_type:
            continue
        base = float(v.get("baseFare") or 0)
        per_min = float(v.get("perMinuteForTime") or 0)
        minimum = float(v.get("minimum") or 0)
        price = base + (per_min * minutes)
        if minimum > price:
            price = minimum
        vehicles.append({
            "tripType": trip_type,
            "minAmount": round(price),
            "maxAmount": round(price),
            "duration": minutes,
            "distance": 0,
            "passenger": v.get("passenger", 0),
            "luggage": v.get("luggage", 0),
            "imagePath": v.get("imagePath", "") or "",
            "description": v.get("description", "") or "",
        })
    vehicles.sort(key=lambda x: x["minAmount"])

    return {
        "name": f"Chauffeur a disposition ({req.hours}h)",
        "address": "Region parisienne",
        "lat": hotel["lat"],
        "lng": hotel["lng"],
        "hours": req.hours,
        "vehicles": vehicles,
        "cheapest": min((v["maxAmount"] for v in vehicles), default=0),
    }


@router.post("/{slug}/custom-price")
async def get_kiosk_custom_price(slug: str, req: KioskCustomPriceRequest):
    """Fetch real-time prices for a custom destination entered via Google Places."""
    if db is None:
        raise HTTPException(500, "Database not available")
    hotel = await db.kiosk_hotels.find_one({"slug": slug}, {"_id": 0})
    if not hotel:
        raise HTTPException(404, "Hotel not found")

    hotel_coords = {"latitude": hotel["lat"], "longitude": hotel["lng"]}
    dest_coords = {"latitude": req.destinationLat, "longitude": req.destinationLng}

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            resp = await client.post(
                f"{CSHARP_API}/api/PreorderDistance/driverTypesTwo",
                json=[hotel_coords, dest_coords],
            )
            if resp.status_code == 200:
                data = resp.json()
                vehicles = []
                if isinstance(data, list):
                    for v in data:
                        vehicles.append({
                            "tripType": (v.get("tripType") or "").strip(),
                            "minAmount": round(v.get("minAmount", 0)),
                            "maxAmount": round(v.get("maxAmount", 0)),
                            "duration": round(v.get("duration", 0)),
                            "distance": round(v.get("distance", 0)),
                            "passenger": v.get("passenger", 0),
                            "luggage": v.get("luggage", 0),
                            "imagePath": v.get("imagePath", ""),
                            "description": v.get("description", ""),
                        })
                return {
                    "name": req.destinationName,
                    "address": req.destinationAddress,
                    "lat": req.destinationLat,
                    "lng": req.destinationLng,
                    "vehicles": vehicles,
                    "cheapest": min((v["maxAmount"] for v in vehicles if v["maxAmount"] > 0), default=0),
                }
            raise HTTPException(502, "Pricing service unavailable")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Custom kiosk pricing error: {e}")
        raise HTTPException(502, "Failed to get pricing")


@router.post("/book")
async def create_kiosk_booking(req: KioskBookingRequest):
    """Create a kiosk booking with Stripe payment link + QR code."""
    if db is None:
        raise HTTPException(500, "Database not available")

    hotel = await db.kiosk_hotels.find_one({"slug": req.hotelSlug}, {"_id": 0})
    if not hotel:
        raise HTTPException(404, "Hotel not found")

    reference = gen_reference()
    price_cents = int(req.price * 100)

    # A reception code is valid only when it starts with REC.
    # Valid code => email the Stripe payment link. Anything else => terminal + QR as usual.
    reception_code = (req.receptionCode or "").strip()
    is_reception = reception_code.upper().startswith("REC")
    if not is_reception:
        reception_code = ""
    payment_mode = "email_link" if is_reception else "terminal"
    email_clean = (req.clientEmail or "").strip()

    # Create Stripe Checkout Session
    frontend_url = os.environ.get("FRONTEND_URL", "https://www.zont.cab")
    try:
        session = stripe.checkout.Session.create(
            # Payment methods are configured in Stripe Dashboard → Payment Methods
            # (card + Apple Pay + Google Pay enabled). Do not pass payment_method_types
            # or automatic_payment_methods here — let Stripe honor Dashboard settings.
            line_items=[{
                "price_data": {
                    "currency": "eur",
                    "unit_amount": price_cents,
                    "product_data": {
                        "name": f"Transfer {hotel['name']} → {req.destination}",
                        "description": f"{req.vehicleType} | {req.date} {req.time} | Ref: {reference}",
                    },
                },
                "quantity": 1,
            }],
            mode="payment",
            success_url=f"{frontend_url}/kiosk/{req.hotelSlug}?paid={reference}",
            cancel_url=f"{frontend_url}/kiosk/{req.hotelSlug}?cancelled={reference}",
            metadata={
                "kiosk_reference": reference,
                "hotel_slug": req.hotelSlug,
                "client_name": req.clientName,
                "client_phone": req.clientPhone,
            },
            expires_at=int((datetime.now(timezone.utc).timestamp()) + 1800),  # 30 min expiry
            **({"customer_email": email_clean} if email_clean else {}),
        )
    except Exception as e:
        logger.error(f"Stripe session creation failed: {e}")
        raise HTTPException(502, "Payment service unavailable")

    # Generate QR code as base64 — black on white for maximum camera compatibility
    qr_data = session.url
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=10, border=4)
    qr.add_data(qr_data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    qr_base64 = base64.b64encode(buffer.getvalue()).decode()

    # Store booking in MongoDB with pending status
    booking = {
        "reference": reference,
        "hotelSlug": req.hotelSlug,
        "hotelName": hotel["name"],
        "pickup": hotel["address"],
        "pickupLat": hotel["lat"],
        "pickupLng": hotel["lng"],
        "destination": req.destination,
        "destinationAddress": req.destinationAddress,
        "destLat": req.destLat,
        "destLng": req.destLng,
        "clientName": req.clientName,
        "clientPhone": req.clientPhone,
        "clientEmail": (req.clientEmail or "").strip(),
        "date": req.date,
        "time": req.time,
        "vehicleType": req.vehicleType,
        "price": req.price,
        "passengers": req.passengers,
        "utcOffset": req.utcOffset,
        "deviceId": req.deviceId,
        "searchId": req.searchId,
        "status": "awaiting_payment",
        "receptionCode": reception_code or None,
        "paymentMode": payment_mode,
        "stripeSessionId": session.id,
        "paymentUrl": session.url,
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }

    await db.kiosk_bookings.insert_one(booking)
    booking.pop("_id", None)

    # Email-link flow: the C# backend (SMTP) sends the Stripe payment link to the guest.
    payment_email_sent = None
    payment_email_error = None
    if payment_mode == "email_link" and email_clean:
        payment_email_sent, payment_email_error = await send_payment_link_via_csharp({
            "clientEmail": email_clean,
            "clientName": req.clientName,
            "hotelName": hotel["name"],
            "destination": req.destination,
            "date": req.date,
            "time": req.time,
            "vehicleType": req.vehicleType,
            "price": req.price,
            "reference": reference,
            "receptionCode": reception_code,
            "paymentUrl": session.url,
        })
        await db.kiosk_bookings.update_one(
            {"reference": reference},
            {"$set": {"paymentEmailSent": payment_email_sent, "paymentEmailError": payment_email_error}},
        )

    return {
        "reference": reference,
        "paymentMode": payment_mode,
        "paymentUrl": session.url,
        "qrCode": f"data:image/png;base64,{qr_base64}",
        "paymentEmailSent": payment_email_sent,
        "paymentEmailError": payment_email_error,
        "booking": booking,
    }


async def send_payment_link_via_csharp(payload: dict):
    """Ask the C# backend (SMTP) to email the Stripe payment link.
    Returns (sent: bool, error: str|None). Never raises."""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            resp = await client.post(
                f"{CSHARP_API}/api/AdminNotify/kioskPaymentLink",
                json=payload,
                headers={"Content-Type": "application/json", "Origin": "https://zont.cab", "Referer": "https://zont.cab/"},
            )
        if resp.status_code in (200, 201, 204):
            logger.info(f"C# payment-link email sent for {payload.get('reference')}")
            return True, None
        err = f"C# returned {resp.status_code}: {resp.text[:200]}"
        logger.error(f"Kiosk payment-link email failed: {err}")
        return False, err
    except Exception as e:
        logger.error(f"Kiosk payment-link C# call failed for {payload.get('reference')}: {e}")
        return False, str(e)


class SendPaymentLinkRequest(BaseModel):
    reference: str


@router.post("/send-payment-link")
async def kiosk_send_payment_link(req: SendPaymentLinkRequest):
    """Thin proxy to re-send the Stripe payment link email via the C# SMTP backend."""
    if db is None:
        raise HTTPException(500, "Database not available")
    booking = await db.kiosk_bookings.find_one({"reference": req.reference}, {"_id": 0})
    if not booking:
        raise HTTPException(404, "Booking not found")
    email = (booking.get("clientEmail") or "").strip()
    if not email:
        raise HTTPException(400, "Booking has no client email")
    sent, error = await send_payment_link_via_csharp({
        "clientEmail": email,
        "clientName": booking.get("clientName", ""),
        "hotelName": booking.get("hotelName") or booking.get("hotelSlug", ""),
        "destination": booking.get("destination", ""),
        "date": booking.get("date", ""),
        "time": booking.get("time", ""),
        "vehicleType": booking.get("vehicleType", ""),
        "price": booking.get("price", 0),
        "reference": booking.get("reference", ""),
        "receptionCode": booking.get("receptionCode") or "",
        "paymentUrl": booking.get("paymentUrl", ""),
    })
    await db.kiosk_bookings.update_one(
        {"reference": req.reference},
        {"$set": {"paymentEmailSent": sent, "paymentEmailError": error}},
    )
    return {"paymentEmailSent": sent, "paymentEmailError": error}


class KioskSearchLog(BaseModel):
    hotelSlug: str
    deviceId: Optional[str] = None
    fromAddress: Optional[str] = None
    destinationName: str
    destinationAddress: Optional[str] = None
    price: Optional[float] = None


@router.post("/search-log")
async def kiosk_search_log(req: KioskSearchLog):
    """Log a destination search on the borne (no personal data). Status defaults to not_booked."""
    if db is None:
        raise HTTPException(500, "Database not available")
    search_id = secrets.token_hex(12)
    await db.kiosk_searches.insert_one({
        "id": search_id,
        "hotel_slug": req.hotelSlug,
        "device_id": req.deviceId,
        "from_address": req.fromAddress,
        "destination_name": req.destinationName,
        "destination_address": req.destinationAddress,
        "price": req.price,
        "status": "not_booked",
        "last_step": "date_time",
        "step_rank": 1,
        "booking_reference": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    return {"searchId": search_id}


# Furthest kiosk step a (non-booked) search reached, so the hotel can see where
# the customer abandoned: date/time screen, prices screen, client info or payment.
SEARCH_STEP_RANKS = {"date_time": 1, "vehicle": 2, "customer_info": 3, "payment": 4, "booked": 5}


class KioskSearchStep(BaseModel):
    searchId: str
    step: str


@router.post("/search-step")
async def kiosk_search_step(req: KioskSearchStep):
    """Record the furthest step a search reached (only moves forward, never backward)."""
    if db is None:
        raise HTTPException(500, "Database not available")
    rank = SEARCH_STEP_RANKS.get(req.step)
    if rank is None:
        raise HTTPException(400, "Invalid step")
    await db.kiosk_searches.update_one(
        {"id": req.searchId, "$or": [{"step_rank": {"$lt": rank}}, {"step_rank": {"$exists": False}}]},
        {"$set": {"last_step": req.step, "step_rank": rank}},
    )
    return {"ok": True}


class KioskHeartbeatRequest(BaseModel):
    deviceId: str


@router.post("/heartbeat")
async def kiosk_heartbeat(req: KioskHeartbeatRequest):
    """Called periodically by a borne to report it is online (last connection)."""
    if db is None:
        raise HTTPException(500, "Database not available")
    now = datetime.now(timezone.utc).isoformat()
    res = await db.kiosk_devices.update_one({"id": req.deviceId}, {"$set": {"last_seen_at": now}})
    if res.matched_count == 0:
        # Also allow matching by device_code for convenience
        res = await db.kiosk_devices.update_one({"device_code": req.deviceId}, {"$set": {"last_seen_at": now}})
    return {"ok": res.matched_count > 0, "last_seen_at": now}


@router.post("/webhook/stripe")
async def kiosk_stripe_webhook(request: Request):
    """Handle Stripe webhook for kiosk payment confirmation → dispatch to C#."""
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")
    
    # For now, parse without signature verification (add webhook secret later)
    try:
        event = stripe.Event.construct_from(
            stripe.util.convert_to_dict(stripe.util.convert_to_stripe_object(
                __import__('json').loads(payload)
            )),
            stripe.api_key,
        )
    except Exception:
        try:
            event_data = __import__('json').loads(payload)
            event = type('Event', (), {'type': event_data.get('type'), 'data': type('Data', (), {'object': event_data.get('data', {}).get('object', {})})()})()
        except Exception as e:
            logger.error(f"Stripe webhook parse error: {e}")
            raise HTTPException(400, "Invalid payload")

    if event.type == "checkout.session.completed":
        session = event.data.object
        ref = session.get("metadata", {}).get("kiosk_reference") if isinstance(session, dict) else getattr(session, 'metadata', {}).get("kiosk_reference")
        if ref and db is not None:
            pi_id = session.get("payment_intent") if isinstance(session, dict) else getattr(session, 'payment_intent', None)
            if pi_id:
                await db.kiosk_bookings.update_one({"reference": ref}, {"$set": {"stripe_payment_intent_id": pi_id}})
            logger.info(f"Kiosk webhook: session paid for {ref}. Claiming + dispatching...")
            await _claim_and_dispatch(ref)

    elif event.type == "payment_intent.succeeded":
        pi = event.data.object
        meta = (pi.get("metadata", {}) if isinstance(pi, dict) else getattr(pi, "metadata", {})) or {}
        if meta.get("channel") == "kiosk_terminal":
            ref = meta.get("kiosk_reference")
            pi_id = pi.get("id") if isinstance(pi, dict) else getattr(pi, "id", None)
            if ref and db is not None:
                if pi_id:
                    await db.kiosk_bookings.update_one({"reference": ref}, {"$set": {"stripe_payment_intent_id": pi_id}})
                logger.info(f"Kiosk webhook: terminal PI succeeded for {ref}. Claiming + dispatching...")
                await _claim_and_dispatch(ref)

    return {"received": True}


async def _record_paid_side_effects(booking):
    """On confirmed payment: mark the linked search as booked and create a hotel_bookings
    record so the reservation appears in the hotel's commissions. Idempotent per reference."""
    ref = booking.get("reference")
    now_iso = datetime.now(timezone.utc).isoformat()
    # 1) Search history → booked
    if booking.get("searchId"):
        await db.kiosk_searches.update_one(
            {"id": booking["searchId"]},
            {"$set": {"status": "booked", "booking_reference": ref, "booked_at": now_iso, "last_step": "booked", "step_rank": 5}},
        )
    # 2) Hotel commissions → create a hotel_bookings record (once)
    if await db.hotel_bookings.find_one({"kiosk_reference": ref}, {"_id": 0, "id": 1}):
        return
    slug = booking.get("hotelSlug")
    proj = {"_id": 0, "id": 1, "commission_rate": 1, "zont_commission_rate": 1}
    # 1) direct link stored on the hotel doc
    hotel_doc = await db.hotels.find_one({"kiosk_slug": slug}, proj)
    # 2) link stored on the extranet user
    if not hotel_doc:
        hu = await db.hotel_users.find_one({"kiosk_slug": slug}, {"_id": 0, "hotel_id": 1})
        if hu:
            hotel_doc = await db.hotels.find_one({"id": hu["hotel_id"]}, proj)
    # 3) match by name — try the name saved on the booking, then the kiosk_hotels name.
    #    Case-insensitive exact match so "Novotel Evry" == "novotel evry".
    if not hotel_doc:
        candidate_names = []
        if booking.get("hotelName"):
            candidate_names.append(booking["hotelName"])
        kh = await db.kiosk_hotels.find_one({"slug": slug}, {"_id": 0, "name": 1, "hotel_id": 1})
        if kh:
            if kh.get("hotel_id"):
                hotel_doc = await db.hotels.find_one({"id": kh["hotel_id"]}, proj)
            if not hotel_doc and kh.get("name"):
                candidate_names.append(kh["name"])
        for nm in candidate_names:
            if hotel_doc:
                break
            hotel_doc = await db.hotels.find_one(
                {"name": {"$regex": f"^{re.escape(nm.strip())}$", "$options": "i"}}, proj
            )
    if not hotel_doc:
        logger.warning(f"No hotel record for kiosk slug '{slug}' — commission not recorded for {ref}")
        return
    await db.hotel_bookings.insert_one({
        "id": f"HB-{ref}",
        "kiosk_reference": ref,
        "hotel_id": hotel_doc["id"],
        "source": "kiosk",
        "reception_code": booking.get("receptionCode") or None,
        "guest_name": booking.get("clientName", ""),
        "client_name": booking.get("clientName", ""),
        "service_type": "transfer",
        "pickup_address": booking.get("pickup", ""),
        "dropoff_address": booking.get("destinationAddress") or booking.get("destination", ""),
        "ride_date": booking.get("date", ""),
        "vehicle_type": booking.get("vehicleType", ""),
        "total_price": booking.get("price", 0),
        "status": "confirmed",
        "hotel_commission_rate": hotel_doc.get("commission_rate", 0),
        "zont_commission_rate": hotel_doc.get("zont_commission_rate", 0),
        "created_at": booking.get("paidAt") or now_iso,
        "updated_at": now_iso,
    })
    logger.info(f"Hotel commission recorded for {ref} (hotel {hotel_doc['id']})")


async def _claim_and_dispatch(ref):
    """Atomically claim a booking (so it dispatches to C# only once), mark it paid, and
    dispatch to C#. Safe to call repeatedly from the webhook, the booking-status poll,
    or the terminal flow — the atomic claim guarantees a single dispatch. Retries a
    previously failed dispatch."""
    if db is None:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    claimed = await db.kiosk_bookings.find_one_and_update(
        {"reference": ref, "csharpDispatch": {"$nin": ["pending", "done"]}},
        {"$set": {"status": "paid", "paidAt": now_iso, "csharpDispatch": "pending"}},
    )
    if claimed is None:
        return  # already dispatched or in progress
    # Payment confirmed → mark the search as "booked" and record the hotel booking (commissions)
    try:
        await _record_paid_side_effects(claimed)
    except Exception as e:
        logger.error(f"paid side-effects failed for {ref}: {e}")
    try:
        booking = await db.kiosk_bookings.find_one({"reference": ref}, {"_id": 0})
        result = await dispatch_to_csharp(booking)
        await db.kiosk_bookings.update_one({"reference": ref}, {"$set": {
            "status": "dispatched", "csharpDispatch": "done",
            "dispatchedAt": datetime.now(timezone.utc).isoformat(),
            "csharpAuctionId": (result or {}).get("auctionId"),
            "csharpTripId": (result or {}).get("tripId"),
        }})
        logger.info(f"Kiosk booking {ref} dispatched to C#: {result}")
    except Exception as e:
        logger.error(f"C# dispatch failed for {ref}: {e}")
        await db.kiosk_bookings.update_one({"reference": ref}, {"$set": {
            "status": "paid_dispatch_failed", "csharpDispatch": "failed", "dispatchError": str(e),
        }})


@router.get("/booking-status/{reference}")
async def kiosk_booking_status(reference: str):
    """Poll-friendly status check. Verifies the Stripe Checkout Session server-side (no
    dependency on the Stripe webhook) and, once paid, dispatches to C#. Used by the kiosk
    QR flow and the phone success redirect."""
    if db is None:
        raise HTTPException(500, "Database not available")
    booking = await db.kiosk_bookings.find_one({"reference": reference}, {"_id": 0})
    if not booking:
        raise HTTPException(404, "Booking not found")

    if booking.get("csharpDispatch") != "done":
        paid = booking.get("status") in ("paid", "dispatched", "paid_dispatch_failed")
        if not paid and booking.get("stripeSessionId"):
            try:
                session = stripe.checkout.Session.retrieve(booking["stripeSessionId"])
                if session.get("payment_status") == "paid":
                    paid = True
                    if session.get("payment_intent"):
                        await db.kiosk_bookings.update_one(
                            {"reference": reference},
                            {"$set": {"stripe_payment_intent_id": session.get("payment_intent")}},
                        )
            except Exception as e:
                logger.warning(f"booking-status Stripe check failed for {reference}: {e}")
        if paid:
            await _claim_and_dispatch(reference)
        booking = await db.kiosk_bookings.find_one({"reference": reference}, {"_id": 0})

    return {
        "reference": reference,
        "status": booking.get("status"),
        "auctionId": booking.get("csharpAuctionId"),
        "tripId": booking.get("csharpTripId"),
    }


@router.get("/booking/{reference}/status")
async def kiosk_booking_status_v2(reference: str):
    """Status endpoint for the email-link flow: verifies the Stripe Checkout Session
    server-side, dispatches once paid, and returns the payment/dispatch state."""
    if db is None:
        raise HTTPException(500, "Database not available")
    booking = await db.kiosk_bookings.find_one({"reference": reference}, {"_id": 0})
    if not booking:
        raise HTTPException(404, "Booking not found")

    if booking.get("csharpDispatch") != "done":
        paid = booking.get("status") in ("paid", "dispatched", "paid_dispatch_failed")
        if not paid and booking.get("stripeSessionId"):
            try:
                session = stripe.checkout.Session.retrieve(booking["stripeSessionId"])
                if session.get("payment_status") == "paid":
                    paid = True
                    if session.get("payment_intent"):
                        await db.kiosk_bookings.update_one(
                            {"reference": reference},
                            {"$set": {"stripe_payment_intent_id": session.get("payment_intent")}},
                        )
            except Exception as e:
                logger.warning(f"booking status Stripe check failed for {reference}: {e}")
        if paid:
            await _claim_and_dispatch(reference)
        booking = await db.kiosk_bookings.find_one({"reference": reference}, {"_id": 0})

    return {
        "reference": reference,
        "status": booking.get("status"),
        "paymentMode": booking.get("paymentMode", "terminal"),
        "paidAt": booking.get("paidAt"),
        "dispatchedAt": booking.get("dispatchedAt"),
    }


CSHARP_HEADERS = {"Content-Type": "application/json", "Origin": "https://zont.cab", "Referer": "https://zont.cab/"}


async def dispatch_to_csharp(booking):
    """Send a paid kiosk booking to C# via the dedicated prepaid endpoint so it appears
    in #/admin/auctions and triggers the operator email — WITHOUT charging a card (the
    guest already paid via the Stripe Terminal). Uses the company Bearer token.
    Returns the C# response (e.g. {"auctionId": .., "tripId": ..}).
    """
    ref = booking.get("reference", "")
    # Empty .env values must NOT override the working default → use `or` (not get-default).
    company_user = os.environ.get("CSHARP_COMPANY_USERNAME") or "Nandetiri1@gmail.com"
    company_pwd = os.environ.get("CSHARP_COMPANY_PASSWORD") or "12345678"

    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        # 1. Company token (same account used across the kiosk backend)
        login_resp = await client.post(
            f"{CSHARP_API}/api/Login/company",
            json={"Username": company_user, "Password": company_pwd},  # C# requires Pascal-case or 400
            headers=CSHARP_HEADERS,
        )
        if login_resp.status_code != 200:
            raise Exception(f"C# company login failed: {login_resp.status_code}")
        token = login_resp.json().get("accessToken", "")

        # 2. startDate → dd/MM/yyyy HH:mm:ss
        date_parts = booking.get("date", "").split("-")
        time_str = booking.get("time", "00:00")
        if len(date_parts) == 3:
            cs_date = f"{date_parts[2]}/{date_parts[1]}/{date_parts[0]} {time_str}:00"
        else:
            cs_date = f"{booking.get('date', '')} {time_str}:00"

        # 3. Destination as "lat,lng" when coordinates are known. For older bookings that
        #    lack stored coordinates, look them up from the hotel's destination config.
        dest_lat = booking.get("destLat")
        dest_lng = booking.get("destLng")
        if (dest_lat is None or dest_lng is None) and db is not None:
            try:
                hotel = await db.kiosk_hotels.find_one({"slug": booking.get("hotelSlug")}, {"_id": 0, "destinations": 1})
                for d in (hotel or {}).get("destinations", []):
                    if d.get("name") == booking.get("destination") and d.get("lat") and d.get("lng"):
                        dest_lat, dest_lng = d["lat"], d["lng"]
                        break
            except Exception as e:
                logger.warning(f"dest coord lookup failed for {ref}: {e}")
        if dest_lat is not None and dest_lng is not None:
            destination = f"{dest_lat},{dest_lng}"
        else:
            destination = None

        price = booking.get("price", 0)
        email = (booking.get("clientEmail") or "").strip() or None
        reception_code = (booking.get("receptionCode") or "").strip()
        comments = f"Kiosk booking Ref: {ref}"
        if reception_code:
            comments += f" | Reception code: {reception_code}"
        ext_ref = booking.get("stripe_payment_intent_id") or booking.get("stripeSessionId") or ref

        payload = {
            "startPointLatitude": booking.get("pickupLat", 0),
            "startPointLongitude": booking.get("pickupLng", 0),
            "startAddress": booking.get("pickup", ""),
            "endAddress": booking.get("destinationAddress") or booking.get("destination", ""),
            "destination": destination,
            "endPointLatitude": dest_lat,
            "endPointLongitude": dest_lng,
            "startDate": cs_date,
            "utcOffset": 0,
            "clientPrice": price,
            "paidAmount": price,
            "carType": booking.get("vehicleType", ""),
            "tripType": "distance",
            "distance": 0,
            "passengerName": booking.get("clientName", ""),
            "passengerPhone": booking.get("clientPhone", ""),
            "passengerEmail": email,
            "paymentStatus": "prepaid",
            "externalPaymentRef": ext_ref,
            "currency": "eur",
            "source": "kiosk",
            "additionalComments": comments,
        }

        # 4. Create the prepaid auction (no card charge).
        resp = await client.post(
            f"{CSHARP_API}/api/Auction/addPrepaid",
            json=payload,
            headers={"Authorization": f"Bearer {token}", **CSHARP_HEADERS},
        )
        if resp.status_code not in (200, 201):
            raise Exception(f"C# addPrepaid failed: {resp.status_code} {resp.text[:300]}")
        data = resp.json() if resp.text else {"success": True}
        logger.info(f"C# prepaid auction created for kiosk booking {ref}: {data}")
        return data


@router.get("/{slug}/bookings")
async def get_kiosk_bookings(slug: str, limit: int = 50):
    """Get recent kiosk bookings for a hotel (for hotel admin dashboard)."""
    if db is None:
        raise HTTPException(500, "Database not available")
    cursor = db.kiosk_bookings.find({"hotelSlug": slug}, {"_id": 0}).sort("createdAt", -1).limit(limit)
    return await cursor.to_list(length=limit)
