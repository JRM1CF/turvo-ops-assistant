"""
Local shipment warehouse - schema and connection management.

A LOCAL COPY of Turvo shipment data, kept in sync by sync_warehouse.py, so
broad questions and the Offer Manager board can be answered instantly from
our own database instead of paging through Turvo 24 records at a time.

Uses the same Supabase Postgres database as offer_db.py (DATABASE_URL).

Connection handling: every connection is opened, used and CLOSED right away
(db_conn below). Saves that hit a dropped connection are retried. This
matters because Supabase's pooler cuts off clients that open lots of
connections without closing them.
"""

import os
import time
import datetime
import threading
import functools
from contextlib import contextmanager
from datetime import timezone

import psycopg2
import psycopg2.extras
import psycopg2.pool
from dotenv import load_dotenv

load_dotenv()

RETRYABLE = (psycopg2.OperationalError, psycopg2.InterfaceError)


def get_connection():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is not configured.")
    return psycopg2.connect(
        database_url,
        connect_timeout=15,
        keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
    )


# A few connections are kept open and reused. Opening a new connection to
# Supabase costs a few hundred milliseconds, and one page load makes several
# database requests, so reusing them is the biggest speed win in the app.
POOL_MAX = 8
IDLE_CHECK_SECONDS = 60      # re-check a connection that has sat unused this long

_pool = None
_pool_lock = threading.Lock()
_last_used = {}


def _get_pool():
    global _pool
    with _pool_lock:
        if _pool is None or _pool.closed:
            database_url = os.environ.get("DATABASE_URL")
            if not database_url:
                raise RuntimeError("DATABASE_URL is not configured.")
            _pool = psycopg2.pool.ThreadedConnectionPool(
                1, POOL_MAX, database_url, connect_timeout=15,
                keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
            )
        return _pool


def _checkout():
    """A pooled connection that is known to be alive, plus whether it's pooled."""
    try:
        pool = _get_pool()
        conn = pool.getconn()
    except psycopg2.pool.PoolError:
        return get_connection(), False        # every pooled connection busy: use a fresh one
    idle_for = time.monotonic() - _last_used.get(id(conn), 0)
    if conn.closed or idle_for > IDLE_CHECK_SECONDS:
        try:
            with conn.cursor() as cur:   # Supabase drops idle connections; make sure it's alive
                cur.execute("SELECT 1")
            conn.rollback()
        except Exception:
            pool.putconn(conn, close=True)
            conn = pool.getconn()
    return conn, True


@contextmanager
def db_conn():
    """A database connection: commits on success, rolls back on error, and goes
    back to the pool afterwards (or is closed if it broke)."""
    conn, pooled = _checkout()
    broken = False
    try:
        yield conn
        conn.commit()
    except Exception as e:
        broken = isinstance(e, RETRYABLE) or conn.closed
        try:
            conn.rollback()
        except Exception:
            broken = True
        raise
    finally:
        if pooled:
            _last_used[id(conn)] = time.monotonic()
            try:
                _get_pool().putconn(conn, close=broken or bool(conn.closed))
            except Exception:
                pass
        else:
            try:
                conn.close()
            except Exception:
                pass


def with_retry(fn, attempts=4, first_wait=2):
    """Run fn(); if the database connection drops, wait and try again."""
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except RETRYABLE:
            if attempt == attempts:
                raise
            time.sleep(first_wait * attempt)


def retry_on_disconnect(fn):
    """If the database connection drops mid-request (Supabase restarts, idle
    timeouts), reconnect and try again instead of showing the user an error."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return with_retry(lambda: fn(*args, **kwargs), attempts=3, first_wait=0.2)
    return wrapper


def init_schema():
    def run():
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS shipments_warehouse (
                    id BIGINT PRIMARY KEY,
                    custom_id TEXT,
                    status TEXT,
                    customer_name TEXT,
                    customer_id BIGINT,
                    carrier_name TEXT,
                    carrier_id BIGINT,
                    created_at TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ,
                    lane_start TEXT,
                    lane_end TEXT,
                    is_drayage BOOLEAN DEFAULT FALSE,
                    lfd_date DATE,
                    raw_detail JSONB,
                    detail_synced_at TIMESTAMPTZ,
                    synced_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            # Where each load picks up and delivers (map coordinates) and its mode,
            # worked out from the saved detail; used to find nearby lanes.
            for col, kind in [("origin_lat", "DOUBLE PRECISION"), ("origin_lon", "DOUBLE PRECISION"),
                              ("dest_lat", "DOUBLE PRECISION"), ("dest_lon", "DOUBLE PRECISION"),
                              ("mode_text", "TEXT"), ("geo_at", "TIMESTAMPTZ")]:
                cur.execute(f"ALTER TABLE shipments_warehouse ADD COLUMN IF NOT EXISTS {col} {kind};")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_wh_status ON shipments_warehouse(status);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_wh_customer ON shipments_warehouse(customer_name);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_wh_carrier ON shipments_warehouse(carrier_name);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_wh_updated ON shipments_warehouse(updated_at);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_wh_created ON shipments_warehouse(created_at);")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS warehouse_sync_state (
                    id INT PRIMARY KEY DEFAULT 1,
                    last_full_sync TIMESTAMPTZ,
                    last_incremental_sync TIMESTAMPTZ,
                    CHECK (id = 1)
                );
            """)
            cur.execute("INSERT INTO warehouse_sync_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING;")
    with_retry(run)


def get_sync_state():
    def run():
        with db_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM warehouse_sync_state WHERE id = 1;")
            return cur.fetchone()
    return with_retry(run)


def update_sync_state(full_sync_time=None, incremental_sync_time=None):
    def run():
        with db_conn() as conn, conn.cursor() as cur:
            if full_sync_time:
                cur.execute("UPDATE warehouse_sync_state SET last_full_sync = %s WHERE id = 1;",
                            (full_sync_time,))
            if incremental_sync_time:
                cur.execute("UPDATE warehouse_sync_state SET last_incremental_sync = %s WHERE id = 1;",
                            (incremental_sync_time,))
    with_retry(run)


def get_freshness_info(stale_threshold_minutes: int = 60) -> dict:
    """How long ago the warehouse was last synced, and whether that's too old."""
    state = get_sync_state()
    last_sync = None
    if state:
        candidates = [t for t in [state.get("last_incremental_sync"), state.get("last_full_sync")] if t]
        if candidates:
            last_sync = max(candidates)

    if not last_sync:
        return {"last_synced": None, "minutes_ago": None, "is_stale": True,
                "note": "The warehouse has never been synced — run sync_warehouse.py --full first."}

    minutes_ago = (datetime.datetime.now(timezone.utc) - last_sync).total_seconds() / 60
    if minutes_ago < 120:
        note = f"Warehouse data last synced {round(minutes_ago)} minute(s) ago."
    else:
        note = f"Warehouse data last synced {round(minutes_ago / 60, 1)} hour(s) ago."
    return {"last_synced": last_sync.isoformat(), "minutes_ago": round(minutes_ago, 1),
            "is_stale": minutes_ago > stale_threshold_minutes, "note": note}


_UPSERT_SQL = """
    INSERT INTO shipments_warehouse
        (id, custom_id, status, customer_name, customer_id,
         carrier_name, carrier_id, created_at, updated_at,
         lane_start, lane_end, is_drayage, lfd_date, raw_detail,
         detail_synced_at, synced_at)
    VALUES
        (%(id)s, %(custom_id)s, %(status)s, %(customer_name)s, %(customer_id)s,
         %(carrier_name)s, %(carrier_id)s, %(created_at)s, %(updated_at)s,
         %(lane_start)s, %(lane_end)s, %(is_drayage)s, %(lfd_date)s,
         %(raw_detail)s,
         CASE WHEN %(raw_detail)s IS NOT NULL THEN NOW() ELSE NULL END,
         NOW())
    ON CONFLICT (id) DO UPDATE SET
        custom_id = COALESCE(EXCLUDED.custom_id, shipments_warehouse.custom_id),
        status = COALESCE(EXCLUDED.status, shipments_warehouse.status),
        customer_name = COALESCE(EXCLUDED.customer_name, shipments_warehouse.customer_name),
        customer_id = COALESCE(EXCLUDED.customer_id, shipments_warehouse.customer_id),
        carrier_name = COALESCE(EXCLUDED.carrier_name, shipments_warehouse.carrier_name),
        carrier_id = COALESCE(EXCLUDED.carrier_id, shipments_warehouse.carrier_id),
        created_at = COALESCE(EXCLUDED.created_at, shipments_warehouse.created_at),
        updated_at = COALESCE(EXCLUDED.updated_at, shipments_warehouse.updated_at),
        lane_start = COALESCE(EXCLUDED.lane_start, shipments_warehouse.lane_start),
        lane_end = COALESCE(EXCLUDED.lane_end, shipments_warehouse.lane_end),
        is_drayage = COALESCE(EXCLUDED.is_drayage, shipments_warehouse.is_drayage),
        lfd_date = COALESCE(EXCLUDED.lfd_date, shipments_warehouse.lfd_date),
        raw_detail = COALESCE(EXCLUDED.raw_detail, shipments_warehouse.raw_detail),
        detail_synced_at = CASE
            WHEN EXCLUDED.raw_detail IS NOT NULL THEN NOW()
            ELSE shipments_warehouse.detail_synced_at
        END,
        synced_at = NOW();
"""


def _prepare(row):
    return {**row, "raw_detail": psycopg2.extras.Json(row["raw_detail"])
            if row.get("raw_detail") is not None else None}


def upsert_shipments(rows):
    """Save a batch of shipment rows on ONE connection (retried if it drops)."""
    if not rows:
        return

    def run():
        with db_conn() as conn, conn.cursor() as cur:
            for row in rows:
                cur.execute(_UPSERT_SQL, _prepare(row))
    with_retry(run)


def upsert_shipment(row):
    upsert_shipments([row])


def ids_with_recent_detail(hours=24):
    """Shipment ids whose full detail was saved within the last `hours` -
    lets a re-run of the full sync skip work it already finished."""
    def run():
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT id FROM shipments_warehouse
                WHERE detail_synced_at > NOW() - make_interval(hours => %s)
            """, (hours,))
            return {r[0] for r in cur.fetchall()}
    return with_retry(run)


# Statuses where no carrier has been booked yet (or the load died), so the
# shipment has nothing to teach about what we paid a carrier.
NOT_BOOKED_STATUSES = ("tendered", "draft", "quote active", "quote", "quoted",
                       "cancelled", "canceled", "plan", "planned", "offered", "expired")


def ids_needing_history_detail():
    """Booked shipments whose full detail (carrier, carrier pay, lane, mode)
    was never saved, or is older than the shipment's last change in Turvo."""
    def run():
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT id FROM shipments_warehouse
                WHERE LOWER(COALESCE(status, '')) <> ALL(%s)
                  AND COALESCE(status, '') <> ''
                  AND (raw_detail IS NULL OR detail_synced_at IS NULL
                       OR (updated_at IS NOT NULL AND detail_synced_at < updated_at))
                ORDER BY created_at DESC NULLS LAST
            """, (list(NOT_BOOKED_STATUSES),))
            return [r[0] for r in cur.fetchall()]
    return with_retry(run)


def run_readonly_query(sql: str, params: tuple = None, limit_rows: int = 500):
    """Read-only SQL against the warehouse. Enforces SELECT-only at the code level."""
    normalized = sql.strip().lstrip("(").strip().upper()
    if not normalized.startswith("SELECT") and not normalized.startswith("WITH"):
        raise ValueError("Only SELECT (or WITH ... SELECT) queries are allowed against the warehouse.")

    forbidden = ["INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE", "CREATE", "GRANT", "REVOKE"]
    for word in forbidden:
        if word in normalized:
            raise ValueError(f"Query contains forbidden keyword '{word}' — only read-only SELECT queries are allowed.")

    def run():
        with db_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params or ())
            return [dict(r) for r in cur.fetchmany(limit_rows)]
    return with_retry(run)


def data_version():
    """Changes whenever a sync writes to the warehouse. The app uses it to know
    when its saved copy of the board is out of date."""
    def run():
        with db_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT MAX(synced_at), COUNT(*) FROM shipments_warehouse")
            latest, count = cur.fetchone()
            return f"{latest}|{count}"
    return with_retry(run)
