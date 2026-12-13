"""
Warehouse query tool for Claude tool-use.

Lets Claude run read-only SQL against the local shipments_warehouse table
(kept in sync by sync_warehouse.py) instead of paginating through live Turvo
API calls for broad/aggregate questions. This is the fix for the "15,000
shipments" scaling problem: a SELECT against an indexed local table is
near-instant regardless of how many shipments exist, while a live Turvo sweep
requires one network round trip per 24 records.

Read-only is enforced in warehouse_db.run_readonly_query() at the code level
(rejects anything that isn't SELECT/WITH, and rejects write keywords even if
smuggled in after a semicolon) — same defense-in-depth pattern already used
for Turvo's GET-only enforcement.
"""

import warehouse_db

WAREHOUSE_TOOL_SCHEMA = {
    "name": "warehouse_query",
    "description": (
        "Run a read-only SQL SELECT query against a local warehouse database containing "
        "a synced copy of Turvo shipment data. Use this for BROAD or AGGREGATE questions "
        "(e.g. 'which carrier has the most shipments overall', 'average rate on a lane', "
        "'how many shipments are currently Tendered', historical/trend questions) instead "
        "of turvo_lookup — querying this local table is instant regardless of total "
        "shipment volume, while turvo_lookup needs many slow round trips for broad "
        "sweeps (Turvo caps pages at 24 records).\n\n"
        "The warehouse may be up to ~30 minutes stale (synced periodically, not live) — "
        "for a single specific shipment's CURRENT live status, prefer turvo_lookup instead. "
        "For anything involving totals, counts, rankings, or 'across all shipments' style "
        "questions, warehouse_query is almost always the right choice.\n\n"
        "Every result includes a 'data_freshness' field: {last_synced, minutes_ago, "
        "is_stale, note}. ALWAYS check this. If is_stale is true (sync is older than "
        "expected, e.g. the scheduled sync job may have stopped running), mention this "
        "to the user plainly rather than presenting the data as fully current.\n\n"
        "Table schema — shipments_warehouse:\n"
        "  id BIGINT, custom_id TEXT, status TEXT,\n"
        "  customer_name TEXT, customer_id BIGINT,\n"
        "  carrier_name TEXT, carrier_id BIGINT,\n"
        "  created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ,\n"
        "  lane_start TEXT, lane_end TEXT (format 'City, State' — only populated for "
        "shipments that have had full detail synced, typically active ones),\n"
        "  is_drayage BOOLEAN, lfd_date DATE (drayage Last Free Day, if applicable),\n"
        "  raw_detail JSONB (full Turvo shipment detail — only populated for actively-"
        "synced shipments, may be NULL for older/inactive ones — use Postgres JSONB "
        "operators like raw_detail->'globalRoute' if you need something not in a "
        "dedicated column),\n"
        "  detail_synced_at TIMESTAMPTZ, synced_at TIMESTAMPTZ.\n\n"
        "Only SELECT (or WITH ... SELECT) statements are allowed — any write attempt is "
        "rejected. Results are capped at 500 rows per query — use aggregates (COUNT, AVG, "
        "GROUP BY) rather than pulling raw rows when answering a summary-style question."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "sql": {
                "type": "string",
                "description": "A read-only SQL SELECT (or WITH...SELECT) query against shipments_warehouse.",
            },
        },
        "required": ["sql"],
    },
}


def call_warehouse_query(sql: str):
    try:
        rows = warehouse_db.run_readonly_query(sql)
        freshness = warehouse_db.get_freshness_info()
        return {"rows": rows, "row_count": len(rows), "data_freshness": freshness}
    except ValueError as e:
        # Query rejected by the read-only guard (e.g. contained a write keyword)
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"Query failed: {e}"}