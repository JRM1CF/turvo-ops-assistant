"""
Generic Turvo tool dispatcher for Claude tool-use.

Exposes the approved read-only Turvo endpoints (turvo_endpoints_registry.py,
minus turvo_client.BLOCKED_ENDPOINTS) as a single callable surface, so Claude can look up any resource by
name rather than us pre-guessing which fields matter.

Because this reads directly from the registry, re-running build_registry.py
after a future Turvo spec update automatically makes new read endpoints
available here too — no code changes needed, as long as the new endpoints are
still GET-only. Every request also passes through the gatekeeper in
turvo_client.py, which refuses anything that isn't an approved lookup.
"""

import re
from turvo_client import TurvoClient, TurvoAPIError, ReadOnlyViolation
from turvo_client import ALLOWED_ENDPOINTS as READ_ENDPOINTS   # approved lookups only

PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


def _clean_path(raw_path: str) -> str:
    """Strip any embedded query string from a path (one registry entry has
    a literal '?idType={idType}' baked into its path)."""
    return raw_path.split("?", 1)[0]


def build_resource_catalog() -> str:
    """Human-readable list of every available resource, for the system prompt."""
    lines = []
    for key, meta in sorted(READ_ENDPOINTS.items()):
        path = _clean_path(meta["path"])
        needs_id = "id required" if PLACEHOLDER_RE.search(path) else "no id needed"
        lines.append(f"- {key}: {meta['summary']} ({meta['tags']}) [{needs_id}]")
    return "\n".join(lines)


DEFAULT_LIST_PAGE_SIZE = 24  # Turvo's confirmed hard cap — requesting more silently
                              # gets capped to exactly 24 regardless, confirmed via testing

def call_turvo_resource(client: TurvoClient, resource: str, id: str = None, filters: dict = None):
    """
    Execute a Turvo GET call for the given resource key.

    resource: one of the keys in READ_ENDPOINTS (e.g. "shipments_shipmentId", "shipments_list")
    id: value to substitute into the resource's path parameter, if it has one
    filters: dict of query-string filters/params (e.g. {"status[eq]": "covered", "pageSize": 25})
    """
    if resource not in READ_ENDPOINTS:
        return {"error": f"Unknown resource '{resource}'. Not in the Turvo endpoint registry."}

    path = _clean_path(READ_ENDPOINTS[resource]["path"])
    placeholder_match = PLACEHOLDER_RE.search(path)

    if placeholder_match:
        if not id:
            return {
                "error": f"Resource '{resource}' requires an 'id' value "
                         f"(path parameter '{placeholder_match.group(1)}') but none was provided."
            }
        path = PLACEHOLDER_RE.sub(str(id), path, count=1)

    filters = dict(filters or {})
    # For list-style endpoints, default to a large page size unless the caller
    # (or the LLM) explicitly specified one — cuts down round trips for
    # broad/paginated questions without depending on the model remembering to ask.
    if resource.endswith("_list") and "pageSize" not in filters:
        filters["pageSize"] = DEFAULT_LIST_PAGE_SIZE

    try:
        return client.get(path, **(filters or {}))
    except (TurvoAPIError, ReadOnlyViolation) as e:
        return {"error": str(e)}


TURVO_TOOL_SCHEMA = {
    "name": "turvo_lookup",
    "description": (
        "Look up data from Turvo (a Transportation Management System). This is READ-ONLY — "
        "it can never create, modify, or delete anything. Use this to fetch shipments, orders, "
        "customers, carriers, contacts, locations, documents, invoices, exceptions, users, groups, "
        "inventory/items, LTL quotes, routing guides, offers, appointments, VIN details, tasks, or "
        "accounts. Call it as many times as needed — e.g. list shipments first, then look up full "
        "detail on a specific shipment ID, then look up the customer or invoice tied to it."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "resource": {
                "type": "string",
                "description": (
                    "Which Turvo resource to query. See the resource catalog in the system "
                    "prompt for the full list and what each one returns."
                ),
            },
            "id": {
                "type": "string",
                "description": (
                    "The ID to look up (e.g. a shipment ID, customer ID, invoice ID). "
                    "Only needed for resources marked '[id required]' in the catalog — "
                    "omit entirely for list/filter-style resources."
                ),
            },
            "filters": {
                "type": "object",
                "description": (
                    "Optional query filters, as key/value pairs. For list-style resources, "
                    "supports pagination (pageSize, start) and Turvo's bracket filter syntax, "
                    "e.g. {\"status[eq]\": \"covered\", \"pageSize\": 25}. Consult each "
                    "resource's Turvo documentation conventions; when unsure, omit filters "
                    "and use pageSize/start only."
                ),
            },
        },
        "required": ["resource"],
    },
}