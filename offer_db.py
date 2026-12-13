"""
Offer Manager database layer.

Two jobs:
  1. Live board  - lists shipments currently Tendered in Turvo (read from the
                   shipments_warehouse table that sync_warehouse.py keeps
                   fresh) and the carrier offers logged against each one.
  2. Lane history - every offer is saved permanently in load_offers, with the
                   lane copied onto the row, so a future search for the same
                   lane returns who quoted it, when, and at what rate.

Uses the same Supabase Postgres database as warehouse_db.py (DATABASE_URL).
"""

import os
import re
import datetime
from datetime import timezone
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

from warehouse_db import db_conn, with_retry, retry_on_disconnect

load_dotenv()


def get_connection():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is not configured.")
    return psycopg2.connect(database_url)


@retry_on_disconnect
def init_schema():
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS load_offers (
                    id SERIAL PRIMARY KEY,
                    shipment_id BIGINT NOT NULL,
                    custom_id TEXT,
                    origin TEXT,
                    destination TEXT,
                    lane_key TEXT,
                    mc_number TEXT NOT NULL,
                    truck_location TEXT,
                    our_offer NUMERIC,
                    their_ask NUMERIC,
                    notes TEXT,
                    logged_by TEXT,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("ALTER TABLE load_offers ADD COLUMN IF NOT EXISTS "
                        "no_capacity BOOLEAN NOT NULL DEFAULT FALSE;")
            cur.execute("ALTER TABLE load_offers ADD COLUMN IF NOT EXISTS "
                        "is_live BOOLEAN NOT NULL DEFAULT TRUE;")
            cur.execute("ALTER TABLE load_offers ADD COLUMN IF NOT EXISTS callback_number TEXT;")
            cur.execute("ALTER TABLE load_offers ADD COLUMN IF NOT EXISTS status_changed_by TEXT;")
            cur.execute("ALTER TABLE load_offers ADD COLUMN IF NOT EXISTS status_changed_at TIMESTAMPTZ;")
            cur.execute("UPDATE load_offers SET is_live = FALSE WHERE no_capacity AND is_live;")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_offers_shipment ON load_offers(shipment_id);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_offers_lane ON load_offers(lane_key);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_offers_mc ON load_offers(mc_number);")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS load_comments (
                    id SERIAL PRIMARY KEY,
                    shipment_id BIGINT NOT NULL,
                    custom_id TEXT,
                    author TEXT NOT NULL,
                    author_email TEXT,
                    body TEXT NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_comments_shipment ON load_comments(shipment_id);")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS hot_shipments (
                    shipment_id BIGINT PRIMARY KEY,
                    custom_id TEXT,
                    is_hot BOOLEAN NOT NULL DEFAULT TRUE,
                    changed_by TEXT,
                    changed_by_email TEXT,
                    changed_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS turvo_carrier_mc (
                    carrier_id BIGINT PRIMARY KEY,
                    mc_number TEXT,
                    fetched_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS turvo_user_names (
                    user_id BIGINT PRIMARY KEY,
                    name TEXT,
                    fetched_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------

def normalize_place(text):
    """'Detroit,MI' / ' detroit ,  mi ' -> 'detroit,mi' (used for matching only)."""
    if not text:
        return ""
    collapsed = " ".join(text.split())
    return re.sub(r"\s*,\s*", ",", collapsed).lower()


def make_lane_key(origin, destination):
    return f"{normalize_place(origin)}|{normalize_place(destination)}"


def format_city_state(text):
    """'toledo,oh' -> 'Toledo, OH'. Returns None if it isn't 'City, ST'."""
    if not text or "," not in text:
        return None
    city, state = text.rsplit(",", 1)
    city, state = " ".join(city.split()), state.strip()
    if not city or not re.fullmatch(r"[A-Za-z]{2}", state):
        return None
    if not re.fullmatch(r"[A-Za-z][A-Za-z .'\-]*", city):   # letters, spaces, . ' - only
        return None
    return f"{city.title()}, {state.upper()}"


def clean_mc(text):
    """'MC: 123-456' -> '123456'. Returns None if there are no digits."""
    digits = re.sub(r"\D", "", text or "")
    return digits or None


def time_ago(dt, now=None):
    if dt is None:
        return ""
    now = now or datetime.datetime.now(timezone.utc)
    minutes = int((now - dt).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} hr {mins} min ago" if mins else f"{hours} hr ago"
    days = hours // 24
    return f"{days} day{'s' if days != 1 else ''} ago"


def pick_best(offers):
    """Lowest asking rate wins; ties go to whoever offered first."""
    candidates = [o for o in offers if o.get("their_ask") is not None
                  and not o.get("no_capacity") and o.get("is_live", True)]
    if not candidates:
        return None
    return min(candidates, key=lambda o: (float(o["their_ask"]), o["created_at"]))


# ---------------------------------------------------------------------------
# Tendered loads (read from the warehouse)
# ---------------------------------------------------------------------------

def _appointment(stop):
    """(datetime in the stop's local timezone, whether a real time was set)."""
    appt = (stop or {}).get("appointment") or {}
    date_str = appt.get("date")
    if not date_str:
        return None, False
    try:
        dt = datetime.datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    except ValueError:
        return None, False
    tz_name = appt.get("timeZone") or stop.get("timezone")
    if tz_name:
        try:
            dt = dt.astimezone(ZoneInfo(tz_name))
        except Exception:
            pass
    return dt, appt.get("hasTime", True) is not False


def _route_stops(raw_detail):
    """Every stop on the shipment, in route order, with map coordinates."""
    route = (raw_detail or {}).get("globalRoute") or []
    ordered = sorted(route, key=lambda s: ((s.get("segmentSequence") or 0), (s.get("sequence") or 0)))
    stops = []
    for s in ordered:
        if s.get("deleted"):
            continue
        addr = s.get("address") or {}
        dt, has_time = _appointment(s)
        try:
            lat = float(addr["lat"]) if addr.get("lat") is not None else None
            lon = float(addr["lon"]) if addr.get("lon") is not None else None
        except (TypeError, ValueError):
            lat = lon = None
        sched = s.get("schedulingType") or {}
        sched_text = f"{sched.get('key', '')} {sched.get('value', '')}".lower()
        if "9400" in sched_text or "fcfs" in sched_text or "first come" in sched_text:
            scheduling = "fcfs"
        elif "9401" in sched_text or "appointment" in sched_text:
            scheduling = "appointment"
        else:
            scheduling = None
        flex = (s.get("appointment") or {}).get("flex") or 0
        stops.append({
            "scheduling": scheduling,
            "window_seconds": flex if isinstance(flex, (int, float)) else 0,
            "type": (s.get("stopType") or {}).get("value") or "Stop",
            "name": s.get("name") or "",
            "address": addr.get("line1") or "",
            "city": addr.get("city"),
            "state": addr.get("state"),
            "lat": lat,
            "lon": lon,
            "appointment": dt,
            "has_time": has_time,
        })
    return stops


def _first_pickup(stops):
    for s in stops:
        if s["type"].lower() == "pickup":
            return s
    return None


def _pickup_deadline(stop):
    """The time the countdown runs to, and how to describe it.

    By appointment -> the appointment time.
    FCFS           -> the END of the window (window start + window length).
    Returns (None, reason) when Turvo doesn't give a usable time.
    """
    if not stop or stop["appointment"] is None:
        return None, "No pickup appointment in Turvo"
    if not stop["has_time"]:
        return None, "No pickup time set in Turvo"
    start = stop["appointment"]
    if stop["scheduling"] == "fcfs":
        if stop["window_seconds"]:
            end = start + datetime.timedelta(seconds=stop["window_seconds"])
            return end, f"FCFS window closes {end.strftime('%a %b %d, %I:%M %p %Z')}"
        return start, f"FCFS (no window length set) {start.strftime('%a %b %d, %I:%M %p %Z')}"
    return start, f"Appt {start.strftime('%a %b %d, %I:%M %p %Z')}"


def _load_facts(raw_detail):
    """Mileage, mode, equipment, weight, commodity and the min/max pay guidance."""
    d = raw_detail or {}
    orders = [o for o in (d.get("customerOrder") or []) if not o.get("deleted")]

    miles = next((o.get("totalMiles") for o in orders if o.get("totalMiles")), None)
    if not miles:
        legs = [s.get("stop_level_fragment_distance") for s in (d.get("globalRoute") or [])]
        legs = [x for x in legs if isinstance(x, (int, float))]
        miles = sum(legs) if legs and sum(legs) > 0 else None

    modes = []
    for mi in d.get("modeInfo") or []:
        if mi.get("deleted"):
            continue
        m = (mi.get("mode") or {}).get("value")
        if m and m not in modes:
            modes.append(m)

    equipment = []
    for e in d.get("equipment") or []:
        if e.get("deleted"):
            continue
        size = (e.get("size") or {}).get("value")
        etype = (e.get("type") or {}).get("value")
        text = " ".join(x for x in [size, etype] if x)
        if e.get("temp") is not None:
            text += f" ({e['temp']}{(e.get('tempUnits') or {}).get('value', '')})"
        if text and text not in equipment:
            equipment.append(text)

    total_weight, weight_unit, commodities = 0.0, None, []
    for o in orders:
        for item in o.get("items") or []:
            if item.get("deleted"):
                continue
            w = item.get("grossWeight") or item.get("netWeight") or {}
            if isinstance(w.get("weight"), (int, float)):
                total_weight += w["weight"]
                weight_unit = weight_unit or (w.get("weightUnit") or {}).get("value")
            name = (item.get("name") or "").strip()
            if name and name not in commodities:
                commodities.append(name)

    margin = d.get("margin") or {}
    return {
        "miles": miles,
        "mode": " / ".join(modes) or None,
        "equipment": ", ".join(equipment) or None,
        "weight": total_weight or None,
        "weight_unit": weight_unit or "lb",
        "commodity": ", ".join(commodities) or None,
        "min_pay": margin.get("minPay"),
        "max_pay": margin.get("maxPay"),
    }


# Mode names that count as truckload. Equipment doesn't matter: vans, box
# trucks, sprinters and cargo vans on any of these modes go on the Truckload board.
TRUCKLOAD_EXACT = {"tl", "ftl", "truckload", "full truckload"}
TRUCKLOAD_WORDS = ("truckload", "partial", "expedite", "hotshot", "power only")
TRUCKLOAD_KEYS = {"24105"}
DRAYAGE_KEYS = {"24106"}


def classify_board(raw_detail, is_drayage=False):
    """Which Offer Manager board a load belongs on: drayage, truckload or other."""
    modes = [mi.get("mode") or {} for mi in ((raw_detail or {}).get("modeInfo") or [])
             if not mi.get("deleted")]
    values = [(m.get("value") or "").strip().lower() for m in modes]
    keys = {str(m.get("key") or "") for m in modes}

    # Any drayage segment puts the whole load on the drayage board.
    if is_drayage or keys & DRAYAGE_KEYS or any("dray" in v for v in values):
        return "drayage"
    if keys & TRUCKLOAD_KEYS:
        return "truckload"
    for v in values:
        if v == "ltl" or "less than" in v:
            continue
        if v in TRUCKLOAD_EXACT or any(w in v for w in TRUCKLOAD_WORDS):
            return "truckload"
    return "other"


def _contributors(raw_detail):
    """People attached to the shipment in Turvo, with their role (account owner,
    sales rep, operator, ...). Names are filled in later if Turvo omits them."""
    people = []
    for c in (raw_detail or {}).get("contributors") or []:
        if c.get("deleted"):
            continue
        user = c.get("contributorUser") or {}
        if user.get("id") is None:
            continue
        people.append({
            "user_id": user["id"],
            "name": user.get("name") or user.get("fullName"),
            "role": (c.get("title") or {}).get("value") or "Team member",
        })
    return people


@retry_on_disconnect
def fill_rep_names(loads, fetch_name=None):
    """Fill in rep names Turvo left out, using a saved cache first and then
    fetch_name(user_id) for any still unknown. Saves new names for next time."""
    missing = {p["user_id"] for l in loads for p in l["team"] if not p["name"]}
    if not missing:
        return
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT user_id, name FROM turvo_user_names WHERE user_id = ANY(%s)",
                    (list(missing),))
        known = {uid: name for uid, name in cur.fetchall() if name}

    new = {}
    if fetch_name:
        for uid in sorted(missing - known.keys())[:50]:
            try:
                name = fetch_name(uid)
            except Exception:
                name = None
            if name:
                new[uid] = name
    if new:
        with db_conn() as conn, conn.cursor() as cur:
            for uid, name in new.items():
                cur.execute("""INSERT INTO turvo_user_names (user_id, name) VALUES (%s, %s)
                               ON CONFLICT (user_id) DO UPDATE SET name = EXCLUDED.name,
                               fetched_at = NOW()""", (uid, name))
    known.update(new)
    for l in loads:
        for p in l["team"]:
            if not p["name"]:
                p["name"] = known.get(p["user_id"]) or f"User #{p['user_id']}"


def share_text(load, offers, best, pickup_note=None):
    """Plain-text summary of a load and its offers, for pasting into Teams,
    email or a text. Leaves out the min/max pay guidance on purpose."""
    lines = [f"Load {load['custom_id']} - {load['customer'] or 'Unknown customer'}"]
    if load["origin"] and load["destination"]:
        lane = f"{load['origin']} -> {load['destination']}"
        if load["miles"]:
            lane += f" ({load['miles']:,.0f} mi)"
        lines.append(lane)
    weight = f"{load['weight']:,.0f} {load['weight_unit']}" if load["weight"] else None
    details = [x for x in [load["mode"], load["equipment"], weight, load["commodity"]] if x]
    if details:
        lines.append(" | ".join(details))
    if pickup_note:
        lines.append(f"Pickup: {pickup_note}")
    lines.append("")
    quotes, no_cap = split_offers(offers)
    if not offers:
        lines.append("No offers logged yet.")
    else:
        n = offer_counts(offers)
        summary = (f"Activities: {n['activities']} | Live offers: {n['live']} | "
                   f"Dead offers: {n['dead']} | No capacity: {n['no_capacity']}")
        if best:
            summary += f"\nBest live ask ${float(best['their_ask']):,.0f} from MC {best['mc_number']}"
        lines.append(summary + ":")
        for o in offers:
            if o.get("no_capacity"):
                lines.append(f"- MC {o['mc_number']} | NO CAPACITY | {time_ago(o['created_at'])}"
                             + (f" by {o['logged_by']}" if o.get("logged_by") else ""))
                continue
            mark = "  <- BEST" if o is best else ("  (DEAD)" if not o.get("is_live", True) else "")
            our = f"${float(o['our_offer']):,.0f}" if o["our_offer"] is not None else "-"
            ask = f"${float(o['their_ask']):,.0f}" if o["their_ask"] is not None else "-"
            lines.append(f"- MC {o['mc_number']} | truck in {o['truck_location'] or '?'} | "
                         f"we offered {our} / they asked {ask} | {time_ago(o['created_at'])}"
                         + (f" by {o['logged_by']}" if o.get("logged_by") else "") + mark)
    return "\n".join(lines)


@retry_on_disconnect
def get_tendered_loads(include_past=False):
    """Shipments currently Tendered in the warehouse, soonest pickup first.

    Loads whose pickup date has already passed are hidden unless
    include_past=True (sandbox has hundreds of stale test loads).
    """
    with db_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, custom_id, customer_name, lane_start, lane_end, raw_detail, is_drayage
                FROM shipments_warehouse
                WHERE LOWER(status) = 'tendered'
            """)
            rows = cur.fetchall()

    loads = []
    for r in rows:
        stops = _route_stops(r["raw_detail"])
        first_pickup = _first_pickup(stops)
        pickup = first_pickup["appointment"] if first_pickup else None
        if pickup and not include_past:
            today_there = datetime.datetime.now(pickup.tzinfo).date()
            if pickup.date() < today_there:
                continue
        loads.append({
            "id": r["id"],
            "custom_id": r["custom_id"] or str(r["id"]),
            "customer": r["customer_name"],
            "origin": r["lane_start"],
            "destination": r["lane_end"],
            "pickup": pickup,
            "pickup_has_time": first_pickup["has_time"] if first_pickup else False,
            "pickup_deadline": _pickup_deadline(first_pickup)[0],
            "pickup_deadline_note": _pickup_deadline(first_pickup)[1],
            "stops": stops,
            "board": classify_board(r["raw_detail"], r.get("is_drayage")),
            "team": _contributors(r["raw_detail"]),
            **_load_facts(r["raw_detail"]),
        })

    far_future = datetime.datetime.max.replace(tzinfo=timezone.utc)
    loads.sort(key=lambda l: l["pickup"] or far_future)
    return loads


# ---------------------------------------------------------------------------
# Offers
# ---------------------------------------------------------------------------

def clean_phone(text):
    """'5551234567' / '1-555-123-4567 x12' -> '(555) 123-4567 x12'. Anything that
    isn't a US number is kept as typed (trimmed), so nothing gets lost."""
    text = " ".join((text or "").split())[:40]
    if not text:
        return None
    m = re.match(r"^(.*?)\s*(?:x|ext\.?|extension)\s*(\d+)\s*$", text, flags=re.I)
    main, ext = (m.group(1), m.group(2)) if m else (text, "")
    if re.search(r"[A-Za-z]", main):
        return text
    digits = re.sub(r"\D", "", main)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return text
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}" + (f" x{ext}" if ext else "")


@retry_on_disconnect
def insert_offer(shipment_id, custom_id, origin, destination, mc_number,
                 truck_location, our_offer, their_ask, notes=None, logged_by=None,
                 no_capacity=False, callback_number=None):
    """no_capacity=True records that the carrier was contacted but had no truck
    for this load, so location and rates are left blank on purpose."""
    if no_capacity:
        truck_location = our_offer = their_ask = None
    with db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO load_offers
                    (shipment_id, custom_id, origin, destination, lane_key,
                     mc_number, truck_location, our_offer, their_ask, notes, logged_by,
                     no_capacity, is_live, callback_number)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (shipment_id, custom_id, origin, destination,
                  make_lane_key(origin, destination),
                  mc_number, truck_location, our_offer, their_ask, notes, logged_by,
                  bool(no_capacity), not no_capacity, clean_phone(callback_number)))


@retry_on_disconnect
def set_offer_live(offer_id, is_live, changed_by):
    """Mark a quote live or dead. No-capacity entries can't be made live."""
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE load_offers
            SET is_live = %s, status_changed_by = %s, status_changed_at = NOW()
            WHERE id = %s AND NOT no_capacity
        """, (bool(is_live), changed_by, offer_id))
        return cur.rowcount == 1


def offer_counts(offers):
    """Activities = everything logged; live/dead split the priced quotes."""
    quotes = [o for o in offers if not o.get("no_capacity")]
    live = [o for o in quotes if o.get("is_live", True)]
    return {"activities": len(offers), "live": len(live),
            "dead": len(quotes) - len(live), "no_capacity": len(offers) - len(quotes)}


def split_offers(offers):
    """(priced quotes, no-capacity contacts)."""
    quotes = [o for o in offers if not o.get("no_capacity")]
    return quotes, [o for o in offers if o.get("no_capacity")]


@retry_on_disconnect
def get_offers_for_shipments(shipment_ids):
    """{shipment_id: [offers newest first]} for the given shipments."""
    if not shipment_ids:
        return {}
    with db_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT * FROM load_offers
                WHERE shipment_id = ANY(%s)
                ORDER BY created_at DESC
            """, (list(shipment_ids),))
            rows = cur.fetchall()
    grouped = {}
    for r in rows:
        grouped.setdefault(r["shipment_id"], []).append(dict(r))
    return grouped


@retry_on_disconnect
def search_lane(origin, destination, limit=500):
    """Every past offer on a lane, newest first (date, MC#, rates only)."""
    with db_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT created_at, custom_id, mc_number, our_offer, their_ask, no_capacity
                FROM load_offers
                WHERE lane_key = %s
                ORDER BY created_at DESC
                LIMIT %s
            """, (make_lane_key(origin, destination), limit))
            return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Carrier history: past booked loads on the same lane and mode
# ---------------------------------------------------------------------------

HISTORY_LIMIT = 100
MAX_RADIUS_MILES = 150
EARTH_RADIUS_MILES = 3958.8


def _lane_points(stops):
    """(pickup stop, delivery stop) to measure from: the first pickup and the
    last delivery that have map coordinates."""
    located = [s for s in stops if s["lat"] is not None and s["lon"] is not None]
    pickups = [s for s in located if s["type"].lower() == "pickup"]
    drops = [s for s in located if s["type"].lower() == "delivery"]
    origin = pickups[0] if pickups else (located[0] if located else None)
    dest = drops[-1] if drops else (located[-1] if len(located) > 1 else None)
    return origin, dest


def fill_lane_geo(batch=200, max_rows=None, progress=False):
    """Work out pickup/delivery coordinates and mode for saved shipments that
    don't have them yet (or whose detail changed since). Database only - no
    Turvo calls. Saves each batch in one go, so a stop part-way loses nothing.
    Returns how many rows were updated."""
    done = 0
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*) FROM shipments_warehouse
            WHERE raw_detail IS NOT NULL
              AND (geo_at IS NULL OR (detail_synced_at IS NOT NULL AND geo_at < detail_synced_at))
        """)
        total = cur.fetchone()[0]
    if max_rows is not None:
        total = min(total, max_rows)
    while done < total:
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT id, raw_detail FROM shipments_warehouse
                WHERE raw_detail IS NOT NULL
                  AND (geo_at IS NULL OR (detail_synced_at IS NOT NULL AND geo_at < detail_synced_at))
                LIMIT %s
            """, (batch,))
            rows = cur.fetchall()
            if not rows:
                break
            values = []
            for sid, raw in rows:
                origin, dest = _lane_points(_route_stops(raw))
                values.append((sid, origin and origin["lat"], origin and origin["lon"],
                               dest and dest["lat"], dest and dest["lon"], _load_facts(raw)["mode"]))
            psycopg2.extras.execute_values(cur, """
                UPDATE shipments_warehouse AS w
                SET origin_lat = v.olat, origin_lon = v.olon, dest_lat = v.dlat, dest_lon = v.dlon,
                    mode_text = v.mode, geo_at = NOW()
                FROM (VALUES %s) AS v(id, olat, olon, dlat, dlon, mode)
                WHERE w.id = v.id
            """, values, template="(%s::bigint, %s::float8, %s::float8, %s::float8, %s::float8, %s::text)")
        done += len(rows)
        if progress:
            print(f"  Mapped {done}/{total}...", end="\r", flush=True)
    if progress and done:
        print()
    return done


def _miles_sql(lat_col, lon_col):
    """Straight-line miles from (%s lat, %s lon) to the row's point."""
    return (f"({EARTH_RADIUS_MILES} * 2 * ASIN(SQRT("
            f"POWER(SIN(RADIANS({lat_col} - %s) / 2), 2) + "
            f"COS(RADIANS(%s)) * COS(RADIANS({lat_col})) * "
            f"POWER(SIN(RADIANS({lon_col} - %s) / 2), 2))))")


def _booked_carrier(raw_detail):
    """(carrier name, carrier id, total carrier pay) from a shipment's carrier
    orders, skipping deleted ones. Pay is None when Turvo has no costs on it."""
    orders = [o for o in ((raw_detail or {}).get("carrierOrder") or [])
              if not o.get("deleted") and o.get("carrier")]
    if not orders:
        return None, None, None
    names = []
    for o in orders:
        n = (o.get("carrier") or {}).get("name")
        if n and n not in names:
            names.append(n)
    pays = [((o.get("costs") or {}).get("totalAmount")) for o in orders
            if not (o.get("costs") or {}).get("deleted")]
    pays = [p for p in pays if isinstance(p, (int, float))]
    return " / ".join(names) or None, (orders[0].get("carrier") or {}).get("id"), (sum(pays) if pays else None)


def _place_sql(column):
    return f"REGEXP_REPLACE(LOWER(TRIM({column})), '\\s*,\\s*', ',', 'g')"


@retry_on_disconnect
def carrier_history(load, origin_radius=0, dest_radius=0, limit=HISTORY_LIMIT):
    """Booked shipments on this load's lane (any mode or equipment), most recent pickup first.

    With a radius of 0 the pickup (or delivery) city must match exactly; with a
    radius, any pickup (or delivery) within that many straight-line miles counts.
    Each result also says how far its pickup and delivery are from this load's."""
    if not load.get("origin") or not load.get("destination"):
        return []
    import warehouse_db
    fill_lane_geo(max_rows=400)        # normally already done by the sync; catches stragglers

    origin_pt, dest_pt = _lane_points(load.get("stops") or [])
    origin_radius = max(0, min(int(origin_radius or 0), MAX_RADIUS_MILES))
    dest_radius = max(0, min(int(dest_radius or 0), MAX_RADIUS_MILES))

    params = []

    def side(place_col, lat_col, lon_col, place, point, radius):
        same_city = f"{_place_sql(place_col)} = %s"
        params.append(normalize_place(place))
        if radius and point:
            params.extend([point["lat"], point["lat"], point["lon"], radius])
            return (f"({same_city} OR ({lat_col} IS NOT NULL AND "
                    f"{_miles_sql(lat_col, lon_col)} <= %s))")
        return same_city

    where_origin = side("lane_start", "origin_lat", "origin_lon", load["origin"], origin_pt, origin_radius)
    where_dest = side("lane_end", "dest_lat", "dest_lon", load["destination"], dest_pt, dest_radius)

    with db_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(f"""
            SELECT id, custom_id, status, created_at, lane_start, lane_end, raw_detail,
                   origin_lat, origin_lon, dest_lat, dest_lon
            FROM shipments_warehouse
            WHERE id <> %s
              AND raw_detail IS NOT NULL
              AND LOWER(COALESCE(status, '')) <> ALL(%s)
              AND {where_origin}
              AND {where_dest}
        """, [load["id"], list(warehouse_db.NOT_BOOKED_STATUSES)] + params)
        rows = cur.fetchall()

    def miles(point, lat, lon):
        if not point or lat is None or lon is None:
            return None
        import math
        p1, p2 = math.radians(point["lat"]), math.radians(lat)
        dp, dl = p2 - p1, math.radians(lon - point["lon"])
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        return EARTH_RADIUS_MILES * 2 * math.asin(math.sqrt(a))

    history = []
    for r in rows:
        carrier, carrier_id, pay = _booked_carrier(r["raw_detail"])
        if not carrier:
            continue
        facts = _load_facts(r["raw_detail"])
        pickup = _first_pickup(_route_stops(r["raw_detail"]))
        when = (pickup["appointment"] if pickup else None) or r["created_at"]
        history.append({
            "id": r["id"], "custom_id": r["custom_id"] or str(r["id"]),
            "pickup_date": when, "origin": r["lane_start"], "destination": r["lane_end"],
            "mode": facts["mode"], "equipment": facts["equipment"],
            "carrier": carrier, "carrier_id": carrier_id,
            "carrier_pay": pay, "status": r["status"], "miles": facts["miles"],
            "origin_off": miles(origin_pt, r["origin_lat"], r["origin_lon"]),
            "dest_off": miles(dest_pt, r["dest_lat"], r["dest_lon"]),
        })
    far_past = datetime.datetime.min.replace(tzinfo=timezone.utc)
    history.sort(key=lambda h: h["pickup_date"] or far_past, reverse=True)
    return history[:limit]


def fill_carrier_mcs(history, fetch_mc=None):
    """Add each carrier's MC number: saved ones first, then fetch_mc(carrier_id)
    for the rest (a read-only Turvo lookup), saved for next time."""
    ids = {h["carrier_id"] for h in history if h["carrier_id"]}
    if not ids:
        return
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT carrier_id, mc_number FROM turvo_carrier_mc WHERE carrier_id = ANY(%s)",
                    (list(ids),))
        known = dict(cur.fetchall())
    missing = sorted(ids - known.keys())[:40]
    new = {}
    if fetch_mc and missing:
        from concurrent.futures import ThreadPoolExecutor

        def one(cid):
            try:
                return fetch_mc(cid)
            except Exception:
                return "__error__"
        with ThreadPoolExecutor(max_workers=min(6, len(missing))) as pool:
            for cid, mc in zip(missing, pool.map(one, missing)):
                if mc != "__error__":
                    new[cid] = mc       # None is saved too: the carrier has no MC in Turvo
    if new:
        with db_conn() as conn, conn.cursor() as cur:
            for cid, mc in new.items():
                cur.execute("""INSERT INTO turvo_carrier_mc (carrier_id, mc_number) VALUES (%s, %s)
                               ON CONFLICT (carrier_id) DO UPDATE SET mc_number = EXCLUDED.mc_number,
                               fetched_at = NOW()""", (cid, mc))
    known.update(new)
    for h in history:
        h["mc_number"] = known.get(h["carrier_id"])


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------

MAX_COMMENT_LENGTH = 1000


@retry_on_disconnect
def add_comment(shipment_id, custom_id, author, author_email, body):
    body = (body or "").strip()
    if not body:
        raise ValueError("Comment is empty.")
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO load_comments (shipment_id, custom_id, author, author_email, body)
            VALUES (%s, %s, %s, %s, %s)
        """, (shipment_id, custom_id, author, author_email, body[:MAX_COMMENT_LENGTH]))


@retry_on_disconnect
def get_comments_for_shipments(shipment_ids):
    """{shipment_id: [comments oldest first]}, so threads read top to bottom."""
    if not shipment_ids:
        return {}
    with db_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            SELECT * FROM load_comments
            WHERE shipment_id = ANY(%s)
            ORDER BY created_at ASC, id ASC
        """, (list(shipment_ids),))
        rows = cur.fetchall()
    grouped = {}
    for r in rows:
        grouped.setdefault(r["shipment_id"], []).append(dict(r))
    return grouped


# ---------------------------------------------------------------------------
# Hot shipments (a flag kept in our own database; nothing is written to Turvo)
# ---------------------------------------------------------------------------

def hot_admin_emails():
    """Who may mark loads hot: the emails listed in HOT_SHIPMENT_ADMINS."""
    raw = os.environ.get("HOT_SHIPMENT_ADMINS", "")
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def can_mark_hot(email):
    return bool(email) and email.strip().lower() in hot_admin_emails()


@retry_on_disconnect
def set_hot(shipment_id, custom_id, is_hot, changed_by, changed_by_email):
    if not can_mark_hot(changed_by_email):
        raise PermissionError("Only the owner can mark shipments hot.")
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            INSERT INTO hot_shipments (shipment_id, custom_id, is_hot, changed_by, changed_by_email, changed_at)
            VALUES (%s, %s, %s, %s, %s, NOW())
            ON CONFLICT (shipment_id) DO UPDATE SET
                is_hot = EXCLUDED.is_hot, custom_id = EXCLUDED.custom_id,
                changed_by = EXCLUDED.changed_by, changed_by_email = EXCLUDED.changed_by_email,
                changed_at = NOW()
        """, (shipment_id, custom_id, bool(is_hot), changed_by, changed_by_email))


@retry_on_disconnect
def get_hot_shipment_ids(shipment_ids):
    if not shipment_ids:
        return set()
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT shipment_id FROM hot_shipments WHERE is_hot AND shipment_id = ANY(%s)",
                    (list(shipment_ids),))
        return {r[0] for r in cur.fetchall()}


@retry_on_disconnect
def latest_activity():
    """Newest offer, comment or synced shipment change, as one timestamp.
    The board compares this against what it last drew to spot new activity."""
    with db_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT GREATEST(
                (SELECT MAX(created_at) FROM load_offers),
                (SELECT MAX(status_changed_at) FROM load_offers),
                (SELECT MAX(created_at) FROM load_comments),
                (SELECT MAX(changed_at) FROM hot_shipments),
                (SELECT MAX(synced_at) FROM shipments_warehouse)
            )
        """)
        return cur.fetchone()[0]
