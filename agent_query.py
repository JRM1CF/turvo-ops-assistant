"""
Interactive Turvo agent — full tool-calling version.

Instead of pre-fetching a fixed set of fields, this lets Claude call ANY of
Turvo's 47 read-only endpoints on demand, as many times as it needs, to
answer a question. This means:
  - It can access every field Turvo returns for any resource (shipments,
    orders, customers, carriers, invoices, documents, exceptions, etc.) —
    not just what we thought to pre-extract.
  - It's future-proof: if Turvo adds fields to existing endpoints, they just
    show up. If Turvo adds whole new read endpoints, re-run build_registry.py
    and they become available here with no code changes.
  - It's read-only by construction: the only tool Claude has is turvo_lookup,
    which only ever issues GET requests (see turvo_client.py and
    turvo_tools.py — there is no write path anywhere in this codebase).

Usage:
    $env:ANTHROPIC_API_KEY = "sk-ant-..."     (PowerShell)
    python agent_query.py

Type a question, or 'quit'/'exit' to stop.
"""

import os
import sys
import json
import requests

from turvo_client import TurvoClient, TurvoAuthError
from turvo_tools import TURVO_TOOL_SCHEMA, call_turvo_resource, build_resource_catalog

MAX_TOOL_ROUNDS = 15  # safety cap so a confused agent can't loop forever

MODEL = "claude-sonnet-4-6"
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"


def build_system_prompt() -> str:
    catalog = build_resource_catalog()
    return (
        "You are a logistics operations assistant with read-only access to a Turvo TMS "
        "(Transportation Management System) via the turvo_lookup tool. Answer the "
        "dispatcher's question as completely and accurately as possible.\n\n"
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
        "IMPORTANT — efficiency:\n"
        "- shipments_list already returns customer and carrier names/ids for each shipment "
        "in the list response itself. For counting/tallying questions (e.g. 'which carrier "
        "has the most shipments'), read carrier/customer info directly from the list results "
        "— do NOT fetch full shipment detail (shipments_shipmentId) for every shipment just "
        "to get a name that's already in the list.\n"
        "- Only fetch full shipment detail when you need something the list view doesn't "
        "have: lane/stops, ETAs, cost breakdowns, or invoice references.\n"
        "- When paginating shipments_list or similar, increase the 'start' filter by "
        "pageSize on each subsequent call (e.g. start=0, then start=25, then start=50) "
        "rather than repeating the same call.\n\n"
        "IMPORTANT — invoices:\n"
        "- There is NO invoice search/list endpoint in Turvo's API — invoice_invoiceId can "
        "only fetch an invoice if you already know its exact invoiceId.\n"
        "- To find an invoice tied to a shipment: fetch that shipment's full detail "
        "(shipments_shipmentId), then look inside its cost breakdown entries (under "
        "customerOrder/carrierOrder costs) for a nested 'invoice' object containing "
        "invoiceNo/invoiceDate/invoiceId. If found, you can optionally call invoice_invoiceId "
        "with that id for the complete invoice record. If no invoice object is present, tell "
        "the user no invoice has been generated for that shipment yet — don't assume one exists.\n\n"
        "IMPORTANT — required filters on specific resources (these will fail without them):\n"
        "- exceptions_list REQUIRES a 'context' filter set to one of: \"shipment\", \"order\", "
        "or \"inventorySummary\". To get exceptions for a specific shipment, use filters "
        "{\"context\": \"shipment\", \"contextId[eq]\": <shipment's internal numeric id>}.\n"
        "- documents_list REQUIRES a 'context' filter as a JSON string identifying the entity, "
        "e.g. filters {\"context\": \"{\\\"id\\\":<entity id>,\\\"type\\\":\\\"SHIPMENT\\\"}\"} "
        "(type varies by what you're fetching documents for, e.g. SHIPMENT, LOCATION).\n\n"
        "IMPORTANT — reviewing a customer's or carrier's active shipments:\n"
        "- customerId[eq] on shipments_list has been found UNRELIABLE in testing — it can "
        "return zero results even for a customer id confirmed correct and attached to many "
        "real shipments. DO NOT rely on it. Instead, for BOTH customer- and carrier-scoped "
        "review, use the same approach: pull shipments_list pages (paginate with start/"
        "pageSize) and match entries client-side where customerOrder[].customer.name/.id or "
        "carrierOrder[].carrier.name/.id equals the target — both are already present in the "
        "list response, no need to fetch full detail just to check.\n"
        "- If a customerId[eq] or similar bracket filter call ever DOES return promising "
        "results, treat that as fine, but if it returns suspiciously zero results for an "
        "entity you have other evidence exists, don't conclude the entity has no data — "
        "fall back to the client-side matching approach before telling the user 'no "
        "shipments found'.\n"
        "- 'Active' shipments generally means any status other than Delivered, Canceled, "
        "or Draft (e.g. Tendered, Covered, Picked up, En route, At delivery, Quote active).\n"
        "- When asked to check if 'anything is wrong' or 'going as planned' for a customer "
        "or carrier, check for these signs of trouble across their active shipments:\n"
        "  1. Stale tracking — an active shipment (e.g. En route) whose lastUpdatedOn/updated "
        "date is unusually old relative to today, suggesting tracking has stalled.\n"
        "  2. Missing carrier assignment on a shipment that's past Draft/Quote status (should "
        "have a carrier by the time it's Tendered or later).\n"
        "  3. Actual exceptions — for the specific active shipments in scope, check "
        "exceptions_list with {\"context\": \"shipment\", \"contextId[eq]\": <shipment's "
        "internal id>}. For a small set (roughly under ~15 shipments) check all of them; for "
        "larger sets, prioritize checking the ones already flagged as stale or otherwise "
        "concerning to keep the number of lookups reasonable.\n"
        "- Summarize clearly: state how many active shipments were reviewed, list any flagged "
        "issues with specifics (shipment id, what's wrong), and explicitly say if everything "
        "checked out fine rather than leaving it ambiguous.\n\n"
        "- Call turvo_lookup as many times as needed across multiple resources to fully "
        "answer a question, but resolve IDs efficiently as described above rather than "
        "guessing or brute-forcing.\n"
        "- Only state facts that are actually present in the data returned. If a field is "
        "missing, null, or the data doesn't cover what's asked, say so plainly rather than "
        "guessing or inferring.\n"
        "- Keep final answers concise and use tables where that helps readability.\n\n"
        f"Available Turvo resources (resource key: description [tags] [id requirement]):\n{catalog}"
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
            "max_tokens": 1500,
            "system": system_prompt,
            "tools": [TURVO_TOOL_SCHEMA],
            "messages": messages,
        },
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Claude API error ({resp.status_code}): {resp.text[:800]}")
    return resp.json()


def run_agent_turn(client: TurvoClient, question: str, system_prompt: str) -> str:
    messages = [{"role": "user", "content": question}]

    for round_num in range(1, MAX_TOOL_ROUNDS + 1):
        data = call_claude(messages, system_prompt)
        content_blocks = data.get("content", [])
        stop_reason = data.get("stop_reason")

        tool_use_blocks = [b for b in content_blocks if b.get("type") == "tool_use"]
        text_blocks = [b["text"] for b in content_blocks if b.get("type") == "text"]

        if not tool_use_blocks:
            # Claude has enough info — this is the final answer
            return "\n".join(text_blocks) if text_blocks else "(no text response)"

        # Claude wants to call the tool (possibly multiple times) — execute each,
        # then feed results back and let it continue.
        messages.append({"role": "assistant", "content": content_blocks})

        tool_result_blocks = []
        for tool_use in tool_use_blocks:
            resource = tool_use.get("input", {}).get("resource")
            record_id = tool_use.get("input", {}).get("id")
            filters = tool_use.get("input", {}).get("filters")

            print(f"  [Turvo lookup: {resource}" + (f" id={record_id}" if record_id else "") + "]")

            result = call_turvo_resource(client, resource=resource, id=record_id, filters=filters)
            tool_result_blocks.append({
                "type": "tool_result",
                "tool_use_id": tool_use["id"],
                "content": json.dumps(result)[:12000],  # cap size per tool result
            })

        messages.append({"role": "user", "content": tool_result_blocks})

    return (
        "I made several Turvo lookups but couldn't fully resolve this within the "
        "allotted number of steps. Try asking a more specific or narrower question "
        "(e.g. reference a specific shipment/customer ID)."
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
    print("Full tool-calling agent ready. Ask about shipments, customers, carriers,")
    print("orders, invoices, documents, exceptions, and more. Type 'quit' to exit.\n")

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