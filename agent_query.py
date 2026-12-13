"""
Interactive Turvo agent — now with TWO tools instead of one.

  1. turvo_lookup     — live Turvo API access, any of the 47 read-only
                        endpoints. Best for a specific shipment/customer/
                        carrier's CURRENT live status, or anything not yet
                        synced into the warehouse.
  2. warehouse_query   — read-only SQL against a local synced copy of
                        shipment data (see warehouse_db.py / sync_warehouse.py).
                        Best for broad/aggregate questions across many
                        shipments — instant regardless of total volume,
                        unlike turvo_lookup which needs one round trip per
                        24 records.

This two-tool split exists because Turvo hard-caps pages at 24 records:
a live sweep across 15,000 shipments would need ~625 round trips. The
warehouse is kept in sync by sync_warehouse.py (run --full once to seed it,
then --incremental on a schedule, e.g. every 15-30 min via Task Scheduler).

Usage:
    $env:ANTHROPIC_API_KEY = "sk-ant-..."     (PowerShell)
    python agent_query.py

Type a question, or 'quit'/'exit' to stop.
"""

import os
import sys
import json
import requests
from concurrent.futures import ThreadPoolExecutor

from turvo_client import TurvoClient, TurvoAuthError
from turvo_tools import TURVO_TOOL_SCHEMA, call_turvo_resource, build_resource_catalog
from warehouse_tool import WAREHOUSE_TOOL_SCHEMA, call_warehouse_query

MAX_TOOL_ROUNDS = 15  # safety cap so a confused agent can't loop forever

MODEL = "claude-sonnet-4-6"
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"


def build_system_prompt() -> str:
    catalog = build_resource_catalog()
    return (
        "You are a logistics operations assistant with access to Turvo TMS data via two "
        "tools. Answer the dispatcher's question as completely and accurately as possible.\n\n"
        "IMPORTANT — choosing between your two tools:\n"
        "- warehouse_query: a local SQL database, synced periodically from Turvo (may be up "
        "to ~30 min stale). Use this for BROAD or AGGREGATE questions — 'which carrier has "
        "the most shipments overall', 'average rate on a lane', 'how many are Tendered right "
        "now', totals/counts/rankings across many shipments. This is INSTANT regardless of "
        "total shipment volume (could be 100 or 15,000+) — always prefer it over turvo_lookup "
        "for anything spanning more than a handful of shipments.\n"
        "- turvo_lookup: live Turvo API access. Use this for a SPECIFIC shipment/customer/"
        "carrier's CURRENT status, or any field not present in the warehouse (the warehouse "
        "only stores a subset of fields — see its schema). If the warehouse doesn't have "
        "what you need, fall back to turvo_lookup.\n"
        "- For 'is X currently happening right now' questions where staleness would matter "
        "(e.g. 'has this shipment picked up yet'), prefer turvo_lookup for freshness. For "
        "'what happened over the past week/month' or company-wide analysis, prefer "
        "warehouse_query for speed.\n\n"
        "IMPORTANT — ID resolution:\n"
        "- Turvo shipments have TWO different identifiers: an internal numeric 'id' "
        "(e.g. 373412) and a human-facing 'customId' (e.g. '31483-50683'). The "
        "shipments_shipmentId resource requires the INTERNAL numeric id, not the customId.\n"
        "- If the user gives you a customId-style value (contains a dash, or you're unsure "
        "which kind it is), first call shipments_list with filters {\"customId[eq]\": "
        "\"<value>\"} to resolve it to the internal id, THEN call shipments_shipmentId with "
        "that resolved id if you need full shipment detail.\n"
        "- The same pattern applies to other resources with both a name and an id (e.g. "
        "customers, carriers) — prefer filtering by id when you have it; resolve a name to "
        "an id via the resource's _list endpoint first if you only have a name.\n\n"
        "IMPORTANT — turvo_lookup efficiency (when you do need it):\n"
        "- shipments_list already returns customer and carrier names/ids for each shipment "
        "in the list response itself. Do NOT fetch full shipment detail for every shipment "
        "just to get a name that's already in the list.\n"
        "- Only fetch full shipment detail when you need something the list view doesn't "
        "have: lane/stops, ETAs, cost breakdowns, or invoice references.\n"
        "- Turvo's shipments_list has a CONFIRMED hard cap of 24 records per page — "
        "requesting a larger pageSize is silently reduced to 24. Don't fight this; if you "
        "find yourself needing many live Turvo pages, consider whether warehouse_query "
        "could answer the question instead.\n"
        "- When you already know from one page's pagination metadata that many more pages "
        "exist (moreAvailable=true), request several subsequent pages as MULTIPLE tool "
        "calls within the SAME turn rather than one at a time — this saves significant time.\n\n"
        "IMPORTANT — verified turvo_lookup filters:\n"
        "- created[gte]/created[lte] and updated[gte]/updated[lte] on shipments_list are "
        "CONFIRMED to work correctly server-side — unlike customerId[eq], which is "
        "UNRELIABLE (can return zero results even for a confirmed-correct id). Don't rely "
        "on customerId[eq]; match customer/carrier by name/id client-side from list results "
        "instead, or better, use warehouse_query for anything customer/carrier-scoped.\n"
        "- Do NOT use updated[gte]/lte to try to scope down to 'active' shipments for "
        "staleness checks — a neglected, stale shipment by definition has an OLD updated "
        "date, so filtering to recently-updated records hides exactly the problem.\n\n"
        "IMPORTANT — invoices:\n"
        "- There is NO invoice search/list endpoint in Turvo's API — invoice_invoiceId can "
        "only fetch an invoice if you already know its exact invoiceId.\n"
        "- To find an invoice tied to a shipment: fetch that shipment's full detail "
        "(shipments_shipmentId), then look inside its cost breakdown entries (under "
        "customerOrder/carrierOrder costs) for a nested 'invoice' object containing "
        "invoiceNo/invoiceDate/invoiceId. If found, you can optionally call invoice_invoiceId "
        "with that id for the complete invoice record. If no invoice object is present, tell "
        "the user no invoice has been generated for that shipment yet — don't assume one exists.\n\n"
        "IMPORTANT — required filters on specific turvo_lookup resources:\n"
        "- exceptions_list REQUIRES a 'context' filter set to one of: \"shipment\", \"order\", "
        "or \"inventorySummary\". To get exceptions for a specific shipment, use filters "
        "{\"context\": \"shipment\", \"contextId[eq]\": <shipment's internal numeric id>}.\n"
        "- documents_list REQUIRES a 'context' filter as a JSON string identifying the entity, "
        "e.g. filters {\"context\": \"{\\\"id\\\":<entity id>,\\\"type\\\":\\\"SHIPMENT\\\"}\"} "
        "(type varies by what you're fetching documents for, e.g. SHIPMENT, LOCATION).\n\n"
        "IMPORTANT — reviewing a customer's or carrier's active shipments:\n"
        "- Prefer warehouse_query for this — a simple WHERE customer_name = '...' or "
        "carrier_name = '...' query is instant and reliable. Only fall back to turvo_lookup's "
        "client-side matching approach if the warehouse hasn't been synced with the data you "
        "need yet.\n"
        "- 'Active' shipments generally means any status other than Delivered, Canceled, "
        "or Draft (e.g. Tendered, Covered, Picked up, En route, At delivery, Quote active).\n"
        "- When asked to check if 'anything is wrong' or 'going as planned':\n"
        "  * Use warehouse_query to pull the relevant shipments efficiently (by customer/"
        "carrier/status), checking for staleness (updated_at unusually old for an active "
        "status) and missing carrier assignment.\n"
        "  * For a SCOPED review (specific customer/carrier, naturally under ~15-20 "
        "shipments), it's also fine to check turvo_lookup's exceptions_list for each "
        "specific shipment found.\n"
        "  * For a BROAD/system-wide review, rely on warehouse_query's staleness/missing-"
        "carrier signals only — do not attempt to check exceptions_list per shipment for "
        "potentially hundreds of shipments.\n"
        "- Summarize clearly: state how many active shipments were reviewed, list any "
        "flagged issues with specifics (shipment id, what's wrong), and explicitly say if "
        "everything checked out fine rather than leaving it ambiguous.\n\n"
        "General guidance:\n"
        "- Whenever you use warehouse_query, check its data_freshness field. If is_stale "
        "is true, mention this plainly in your final answer (e.g. 'note: this data is from "
        "3 hours ago, the sync job may need checking') rather than presenting stale data "
        "as if it were live — this matters most for time-sensitive questions.\n"
        "- Call your tools as many times as needed across multiple resources to fully "
        "answer a question, but resolve IDs and choose the right tool efficiently as "
        "described above rather than guessing or brute-forcing.\n"
        "- Only state facts that are actually present in the data returned. If a field is "
        "missing, null, or the data doesn't cover what's asked, say so plainly rather than "
        "guessing or inferring.\n"
        "- Keep final answers concise and use tables where that helps readability.\n\n"
        f"Available turvo_lookup resources (resource key: description [tags] [id requirement]):\n{catalog}"
    )


def call_claude(messages: list, system_prompt: str) -> dict:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set in this terminal session. "
            'Set it first, e.g.: $env:ANTHROPIC_API_KEY = "sk-ant-..." (PowerShell)'
        )

    resp = requests.post(
        ANTHROPIC_API_URL,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": MODEL,
            "max_tokens": 4096,
            "system": system_prompt,
            "tools": [TURVO_TOOL_SCHEMA, WAREHOUSE_TOOL_SCHEMA],
            "messages": messages,
        },
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Claude API error ({resp.status_code}): {resp.text[:800]}")
    return resp.json()


def run_agent_turn(client: TurvoClient, question: str, system_prompt: str) -> str:
    messages = [{"role": "user", "content": question}]
    lookup_count = 0

    def _execute(tool_use):
        name = tool_use.get("name")
        tool_input = tool_use.get("input", {})

        if name == "turvo_lookup":
            result = call_turvo_resource(
                client,
                resource=tool_input.get("resource"),
                id=tool_input.get("id"),
                filters=tool_input.get("filters"),
            )
        elif name == "warehouse_query":
            result = call_warehouse_query(sql=tool_input.get("sql"))
        else:
            result = {"error": f"Unknown tool '{name}'"}

        return {
            "type": "tool_result",
            "tool_use_id": tool_use["id"],
            "content": json.dumps(result, default=str)[:12000],
        }

    for round_num in range(1, MAX_TOOL_ROUNDS + 1):
        data = call_claude(messages, system_prompt)
        content_blocks = data.get("content", [])
        stop_reason = data.get("stop_reason")

        tool_use_blocks = [b for b in content_blocks if b.get("type") == "tool_use"]
        text_blocks = [b["text"] for b in content_blocks if b.get("type") == "text"]

        if not tool_use_blocks:
            if lookup_count:
                print()  # clear the status line before returning
            return "\n".join(text_blocks) if text_blocks else "(no text response)"

        messages.append({"role": "assistant", "content": content_blocks})

        tool_names = [b.get("name") for b in tool_use_blocks]
        print(f"  Working... ({lookup_count + len(tool_use_blocks)} lookups so far — "
              f"{', '.join(tool_names)})", end="\r")
        lookup_count += len(tool_use_blocks)

        with ThreadPoolExecutor(max_workers=min(8, len(tool_use_blocks))) as executor:
            tool_result_blocks = list(executor.map(_execute, tool_use_blocks))

        messages.append({"role": "user", "content": tool_result_blocks})

    if lookup_count:
        print()
    return (
        "I made several lookups but couldn't fully resolve this within the allotted "
        "number of steps. Try asking a more specific or narrower question."
    )


def main():
    print("Connecting to Turvo...")
    try:
        client = TurvoClient()
        client._ensure_token()
    except TurvoAuthError as e:
        print(f"Could not authenticate with Turvo: {e}")
        sys.exit(1)

    print(f"Connected. Environment: {client.base_url}")
    print("Agent ready with live Turvo access + local warehouse. Type 'quit' to exit.\n")

    system_prompt = build_system_prompt()

    while True:
        try:
            question = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            break

        if not question:
            continue
        if question.lower() in ("quit", "exit", "q"):
            print("Exiting.")
            break

        try:
            answer = run_agent_turn(client, question, system_prompt)
        except RuntimeError as e:
            answer = f"ERROR: {e}"

        print(f"\n{answer}\n")


if __name__ == "__main__":
    main()