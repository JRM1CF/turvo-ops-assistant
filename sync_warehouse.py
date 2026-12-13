"""
sync_warehouse.py - syncs Turvo shipment data into the local warehouse database.

Modes:
  python sync_warehouse.py --full   Full sync. Pages through ALL shipments, then
                                    fetches full detail (lane, pickup, drayage/LFD)
                                    for active ones. Run once to seed, then
                                    occasionally (e.g. weekly) as a safety net.
  python sync_warehouse.py          Incremental sync (default). Only shipments
                                    updated since the last sync. Schedule this
                                    every 15-30 minutes via Task Scheduler.

refresh_recent() is the on-demand version used by the app's "Pull new loads
now" button: it grabs only what changed since the last sync, fetches detail
for Tendered loads only, and runs those fetches in parallel so it finishes in
seconds. It does not move the sync bookmark, so the scheduled incremental
sync still processes everything else normally.
"""

import sys
import argparse
import datetime
from datetime import timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

from turvo_client import TurvoClient, TurvoAuthError, TurvoAPIError
import warehouse_db
import offer_db

ACTIVE_STATUSES_LOWER = {
    "tendered", "covered", "dispatched", "at pickup", "picked up",
    "en route", "at delivery", "draft", "quote active",
}

PAGE_SIZE = 24  # Turvo's confirmed hard cap - requesting more has no effect


# ---------------------------------------------------------------------------
# Small helpers (kept here so this file has no dependency on ops_status_report)
# ---------------------------------------------------------------------------

def parse_iso(date_str):
    if not date_str:
        return None
    try:
        return datetime.datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def to_tz(dt, tz_name):
    if dt is None or not tz_name:
        return dt
    try:
        return dt.astimezone(ZoneInfo(tz_name))
    except Exception:
        return dt


def is_drayage(mode_info_list):
    return any(
        ((mi.get("mode") or {}).get("value") or "").lower() == "drayage"
        for mi in (mode_info_list or [])
    )


def get_lfd(mode_info_list):
    for mi in (mode_info_list or []):
        lfd = (((mi.get("integrationMetadata") or {}).get("destination") or {}).get("lastFreeDay") or {})
        if lfd.get("date"):
            return lfd
    return None


def to_turvo_timestamp(dt):
    """Turvo filters expect UTC in YYYY-MM-DDTHH:MM:SSZ form."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Row building
# ---------------------------------------------------------------------------

def extract_list_row(s: dict) -> dict:
    status = (s.get("status") or {}).get("code", {}).get("value", "")
    customer = (s.get("customerOrder") or [{}])[0].get("customer") or {}
    carrier = (s.get("carrierOrder") or [{}])[0].get("carrier") or {}
    return {
        "id": s.get("id"),
        "custom_id": s.get("customId"),
        "status": status,
        "customer_name": customer.get("name"),
        "customer_id": customer.get("id"),
        "carrier_name": carrier.get("name"),
        "carrier_id": carrier.get("id"),
        "created_at": s.get("createdDate") or s.get("created"),
        "updated_at": s.get("lastUpdatedOn") or s.get("updated"),
        "lane_start": None,
        "lane_end": None,
        "is_drayage": None,
        "lfd_date": None,
        "raw_detail": None,
    }


def fetch_detail_fields(client: TurvoClient, shipment_id) -> dict:
    """Fetch full detail for a shipment and return just the enrichable fields."""
    fields = {"lane_start": None, "lane_end": None, "is_drayage": None,
              "lfd_date": None, "raw_detail": None}
    try:
        detail = client.get(f"shipments/{shipment_id}")
    except Exception:
        return fields

    d = detail.get("details", detail)
    lane = d.get("lane") or {}
    mode_info = d.get("modeInfo") or []

    fields["lane_start"] = lane.get("start")
    fields["lane_end"] = lane.get("end")
    fields["is_drayage"] = is_drayage(mode_info)

    lfd = get_lfd(mode_info)
    if lfd and lfd.get("date"):
        lfd_dt = to_tz(parse_iso(lfd["date"]), lfd.get("timeZone"))
        fields["lfd_date"] = lfd_dt.date().isoformat() if lfd_dt else None

    fields["raw_detail"] = d
    return fields


def empty_row(shipment_id) -> dict:
    """A row with only the id set - used for detail-only backfill upserts.
    upsert_shipment COALESCEs every field, so this never wipes list-level data."""
    return {
        "id": shipment_id, "custom_id": None, "status": None,
        "customer_name": None, "customer_id": None,
        "carrier_name": None, "carrier_id": None,
        "created_at": None, "updated_at": None,
        "lane_start": None, "lane_end": None,
        "is_drayage": None, "lfd_date": None, "raw_detail": None,
    }


# Turvo's search can't page past about its 10,000th result (it returns an
# error at start=10,000). So every sweep asks for shipments in date ranges,
# and any range busy enough to get near that limit is split in half.
MAX_OFFSET = 9600


class WindowFilterNotSupported(Exception):
    pass


def _pull_range(client, field, lo, hi, on_page, sort_by="created"):
    """Every shipment whose `field` (created/updated) is between lo and hi
    (inclusive, to the second). Calls on_page(list_of_shipments) per page."""
    start = 0
    while True:
        if start >= MAX_OFFSET:
            # Too many in this range to page through: split it and redo each half.
            if hi - lo <= timedelta(seconds=2):
                raise TurvoAPIError(f"More than {MAX_OFFSET} shipments share the {field} time "
                                    f"{to_turvo_timestamp(lo)}; can't split further.")
            mid = lo + (hi - lo) / 2
            print(f"    {to_turvo_timestamp(lo)[:10]} to {to_turvo_timestamp(hi)[:10]} is busy, splitting it...")
            _pull_range(client, field, lo, mid, on_page, sort_by)
            _pull_range(client, field, mid + timedelta(seconds=1), hi, on_page, sort_by)
            return
        result = client.get(
            "shipments/list", start=start, pageSize=PAGE_SIZE, sortBy=sort_by,
            **{f"{field}[gte]": to_turvo_timestamp(lo), f"{field}[lte]": to_turvo_timestamp(hi)}
        )
        page = result.get("details", {}).get("shipments", [])
        pagination = result.get("details", {}).get("pagination", {})
        if not page:
            return
        on_page(page)
        if not pagination.get("moreAvailable"):
            return
        start += PAGE_SIZE


DATE_RANGE_ERROR = "allowed query date range"


def _created_window(client, lo, hi):
    return client.get("shipments/list", start=0, pageSize=PAGE_SIZE, sortBy="created",
                      **{"created[gte]": to_turvo_timestamp(lo), "created[lte]": to_turvo_timestamp(hi)})


def _date_searchable(client, day):
    """True if Turvo accepts a 'created' search starting on this day.
    Turvo only allows shipment searches within a limited date range."""
    try:
        _created_window(client, day, day + timedelta(days=1))
        return True
    except TurvoAPIError as e:
        if DATE_RANGE_ERROR in str(e):
            return False
        raise


def find_earliest_searchable_date(client):
    """Earliest day Turvo will search shipments by creation date (binary search)."""
    now = datetime.datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if _date_searchable(client, datetime.datetime(2000, 1, 1, tzinfo=timezone.utc)):
        return datetime.datetime(2000, 1, 1, tzinfo=timezone.utc)
    lo_days, hi_days = 0, (now - datetime.datetime(2000, 1, 1, tzinfo=timezone.utc)).days
    # lo_days: known NOT searchable (offset from 2000-01-01); hi_days: assume today is searchable
    base = datetime.datetime(2000, 1, 1, tzinfo=timezone.utc)
    while hi_days - lo_days > 1:
        mid = (lo_days + hi_days) // 2
        if _date_searchable(client, base + timedelta(days=mid)):
            hi_days = mid
        else:
            lo_days = mid
    return base + timedelta(days=hi_days)


def _check_window_filter(client):
    """Confirm Turvo honors 'created on or before' before relying on it: a one-day
    range in the recent past must not return anything created after that day."""
    now = datetime.datetime.now(timezone.utc)
    for days_back in (30, 7, 60, 120, 200):
        lo = now - timedelta(days=days_back)
        hi = lo + timedelta(days=1)
        try:
            page = _created_window(client, lo, hi).get("details", {}).get("shipments", [])
        except TurvoAPIError as e:
            if DATE_RANGE_ERROR in str(e):
                continue
            raise
        if not page:
            continue
        for sh in page:
            created = parse_iso(sh.get("createdDate") or sh.get("created"))
            if created and created > hi + timedelta(minutes=1):
                raise WindowFilterNotSupported(
                    "Turvo ignored the 'created on or before' filter, so the sync can't split "
                    "its work into date ranges. Nothing was changed. Send this message to Claude.")
        return       # found shipments and every one fell inside the range: filter works


def _month_windows(first_day):
    """(start, end) for each month from first_day through now."""
    now = datetime.datetime.now(timezone.utc)
    y, m = first_day.year, first_day.month
    while datetime.datetime(y, m, 1, tzinfo=timezone.utc) <= now:
        lo = max(datetime.datetime(y, m, 1, tzinfo=timezone.utc), first_day)
        y2, m2 = (y + 1, 1) if m == 12 else (y, m + 1)
        hi = min(datetime.datetime(y2, m2, 1, tzinfo=timezone.utc) - timedelta(seconds=1), now)
        yield lo, hi
        y, m = y2, m2


def _pull_changed_since(client: TurvoClient, cutoff_dt):
    """All shipments Turvo reports as updated since cutoff_dt (list view only)."""
    shipments = []
    _pull_range(client, "updated", cutoff_dt, datetime.datetime.now(timezone.utc),
                shipments.extend, sort_by="updated")
    seen, unique = set(), []
    for sh in shipments:                       # a split range can return a shipment twice
        if sh.get("id") not in seen:
            seen.add(sh.get("id"))
            unique.append(sh)
    return unique


def backfill_details(client: TurvoClient, shipment_ids, batch_size=24, workers=6):
    """Fetch full detail for many shipments: several Turvo lookups at once,
    then one database save per batch (instead of one connection per shipment)."""
    total = len(shipment_ids)
    for start in range(0, total, batch_size):
        batch = shipment_ids[start:start + batch_size]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            details = list(pool.map(lambda sid: fetch_detail_fields(client, sid), batch))
        rows = []
        for sid, d in zip(batch, details):
            row = empty_row(sid)
            row.update(d)
            rows.append(row)
        warehouse_db.upsert_shipments(rows)
        print(f"  Enriched {min(start + batch_size, total)}/{total}...", end="\r")
    if total:
        print()


# ---------------------------------------------------------------------------
# Sync modes
# ---------------------------------------------------------------------------

def full_sync(client: TurvoClient, backfill_detail_for_active: bool = True):
    print("Starting FULL sync...")
    warehouse_db.init_schema()
    started_at = datetime.datetime.now(timezone.utc)

    _check_window_filter(client)

    seen_ids = set()
    active_ids = set()

    def save_page(page):
        rows = [extract_list_row(sh) for sh in page]
        warehouse_db.upsert_shipments(rows)
        seen_ids.update(r["id"] for r in rows)
        for r in rows:
            if (r["status"] or "").strip().lower() in ACTIVE_STATUSES_LOWER:
                active_ids.add(r["id"])
            else:
                active_ids.discard(r["id"])

    print("  Finding how far back Turvo allows shipment searches...")
    first_day = find_earliest_searchable_date(client)
    print(f"  Turvo allows searching shipments created on or after {first_day:%Y-%m-%d}.")
    for lo, hi in _month_windows(first_day):
        before = len(seen_ids)
        _pull_range(client, "created", lo, hi, save_page)
        if len(seen_ids) > before:
            print(f"  {lo:%Y-%m}: {len(seen_ids) - before} shipments (total {len(seen_ids)})")
    total_synced = len(seen_ids)
    active_ids_needing_detail = sorted(active_ids)

    print(f"\nList-level sync complete: {total_synced} shipments.")

    if backfill_detail_for_active:
        already_done = warehouse_db.ids_with_recent_detail(hours=24)
        todo = [sid for sid in active_ids_needing_detail if sid not in already_done]
        skipped = len(active_ids_needing_detail) - len(todo)
        print(f"Backfilling full detail for {len(todo)} active shipments"
              + (f" ({skipped} already done in the last 24 hours, skipping)" if skipped else "") + "...")
        backfill_details(client, todo)

        history_backfill(client)

    # Bookmark the time the sync STARTED, so anything that changed while it
    # was running gets picked up by the next incremental sync.
    warehouse_db.update_sync_state(full_sync_time=started_at)
    print("Full sync complete.")


def history_backfill(client: TurvoClient):
    """Full detail (carrier, what we paid them, lane, mode) for every booked
    shipment that doesn't have it yet - feeds the carrier history shown on
    each load. Only the first run is long; later runs pick up stragglers."""
    todo = warehouse_db.ids_needing_history_detail()
    print(f"Saving carrier history detail for {len(todo)} booked shipments...")
    backfill_details(client, todo)
    print("Working out pickup/delivery locations for nearby-lane matching...")
    print(f"  {offer_db.fill_lane_geo()} shipments mapped.")


def incremental_sync(client: TurvoClient):
    print("Starting INCREMENTAL sync...")
    warehouse_db.init_schema()

    state = warehouse_db.get_sync_state()
    last_sync = state.get("last_incremental_sync") or state.get("last_full_sync")
    if not last_sync:
        print("No previous sync found - running a full sync instead.")
        full_sync(client)
        return

    started_at = datetime.datetime.now(timezone.utc)
    print(f"Pulling shipments updated since {to_turvo_timestamp(last_sync)}...")
    changed = _pull_changed_since(client, last_sync)

    rows = [extract_list_row(s) for s in changed]
    warehouse_db.upsert_shipments(rows)
    # Full detail for active loads, and for booked loads too, so carrier pay
    # stays current in the carrier history as loads move along and close out.
    not_booked = set(warehouse_db.NOT_BOOKED_STATUSES) - {"tendered", "draft", "quote active"}
    detail_ids = [r["id"] for r in rows
                  if (r["status"] or "").strip().lower() not in not_booked]
    backfill_details(client, detail_ids)
    offer_db.fill_lane_geo()

    warehouse_db.update_sync_state(incremental_sync_time=started_at)
    print(f"\nIncremental sync complete: {len(changed)} shipments updated.")


def refresh_recent(client: TurvoClient, fallback_hours: int = 6) -> dict:
    """On-demand quick refresh for the Offer Manager's "Pull new loads now" button.

    Pulls every shipment changed since the last scheduled sync (or the last
    `fallback_hours` if there has never been one), updates their status, and
    fetches full detail in parallel for the ones that are Tendered so they
    show up on the board with lane and pickup time. Does not move the sync
    bookmark.
    """
    warehouse_db.init_schema()
    state = warehouse_db.get_sync_state() or {}
    candidates = [t for t in [state.get("last_incremental_sync"), state.get("last_full_sync")] if t]
    cutoff = max(candidates) if candidates else (
        datetime.datetime.now(timezone.utc) - timedelta(hours=fallback_hours))

    changed = _pull_changed_since(client, cutoff)
    rows = [extract_list_row(s) for s in changed]
    tendered = [r for r in rows if (r["status"] or "").strip().lower() == "tendered"]

    if tendered:
        with ThreadPoolExecutor(max_workers=min(8, len(tendered))) as pool:
            details = list(pool.map(lambda r: fetch_detail_fields(client, r["id"]), tendered))
        for r, d in zip(tendered, details):
            r.update(d)

    warehouse_db.upsert_shipments(rows)

    return {"changed": len(rows), "tendered": len(tendered),
            "since": to_turvo_timestamp(cutoff)}


def main():
    parser = argparse.ArgumentParser(description="Sync Turvo shipments into the local warehouse.")
    parser.add_argument("--full", action="store_true", help="Run a full sync instead of incremental.")
    parser.add_argument("--history", action="store_true",
                        help="Only fill in carrier history detail for booked shipments that lack it.")
    args = parser.parse_args()

    print("Connecting to Turvo...")
    try:
        client = TurvoClient()
        client._ensure_token()
    except TurvoAuthError as e:
        print(f"Could not authenticate with Turvo: {e}")
        sys.exit(1)

    print(f"Connected. Environment: {client.base_url}\n")

    try:
        if args.history:
            warehouse_db.init_schema()
            history_backfill(client)
            print("Carrier history detail complete.")
        elif args.full:
            full_sync(client)
        else:
            incremental_sync(client)
    except WindowFilterNotSupported as e:
        print(f"\nSTOPPED: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
