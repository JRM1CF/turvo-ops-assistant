"""
Auto-generated registry of Turvo READ (GET) endpoints.
Generated from the Turvo OpenAPI spec (turvo_spec.json).
Regenerate with build_registry.py if Turvo updates their spec.

Each entry: name -> (path, description)
Path parameters (e.g. {shipmentId}) should be filled in with .format(...)
"""

READ_ENDPOINTS = {
    "users_userId": {
        "path": "/users/{userId}",
        "summary": "Retrieve a user",
        "tags": "Users",
    },
    "users_list": {
        "path": "/users/list",
        "summary": "Filter users",
        "tags": "Users",
    },
    "v2_accounts_accountId": {
        "path": "/v2/accounts/{accountId}",
        "summary": "Retrieve a Parent OR Other account",
        "tags": "Parent Or Other Accounts",
    },
    "v2_accounts_accountType_list": {
        "path": "/v2/accounts/{accountType}/list",
        "summary": "Filter Parent OR Other account",
        "tags": "Parent Or Other Accounts",
    },
    "groups_groupId": {
        "path": "/groups/{groupId}",
        "summary": "Retrieve a group",
        "tags": "Groups",
    },
    "groups_list": {
        "path": "/groups/list",
        "summary": "Filter Groups",
        "tags": "Groups",
    },
    "locations_locationId": {
        "path": "/locations/{locationId}",
        "summary": "Retrieve a location",
        "tags": "Locations",
    },
    "locations_list": {
        "path": "/locations/list",
        "summary": "Filter locations",
        "tags": "Locations",
    },
    "factors_factorId": {
        "path": "/factors/{factorId}",
        "summary": "Retrieve a factor",
        "tags": "Factors",
    },
    "factors_list": {
        "path": "/factors/list",
        "summary": "Filter factors",
        "tags": "Factors",
    },
    "customers_customerId": {
        "path": "/customers/{customerId}",
        "summary": "Retrieve a customer",
        "tags": "Customers",
    },
    "customers_list": {
        "path": "/customers/list",
        "summary": "Filter customers",
        "tags": "Customers",
    },
    "carriers_carrierId": {
        "path": "/carriers/{carrierId}",
        "summary": "Retrieve a carrier",
        "tags": "Carriers",
    },
    "carriers_list": {
        "path": "/carriers/list",
        "summary": "Filter carriers",
        "tags": "Carriers",
    },
    "contacts_contactId": {
        "path": "/contacts/{contactId}",
        "summary": "Retrieve a contact",
        "tags": "Contacts",
    },
    "contacts_list": {
        "path": "/contacts/list",
        "summary": "Filter contacts",
        "tags": "Contacts",
    },
    "assets_assetId": {
        "path": "/assets/{assetId}",
        "summary": "Retrieve an asset",
        "tags": "Assets",
    },
    "assets_list": {
        "path": "/assets/list",
        "summary": "Filter assets",
        "tags": "Assets",
    },
    "items_item_itemId": {
        "path": "/items/item/{itemId}",
        "summary": "Retrieve an item",
        "tags": "Items",
    },
    "items_item_list": {
        "path": "/items/item/list",
        "summary": "Filter items",
        "tags": "Items",
    },
    "items_inventory_inventoryId": {
        "path": "/items/inventory/{inventoryId}",
        "summary": "Retrieve an inventory",
        "tags": "Inventory",
    },
    "items_inventory_list": {
        "path": "/items/inventory/list",
        "summary": "Filter inventory",
        "tags": "Inventory",
    },
    "items_inventory_level_palletId": {
        "path": "/items/inventory/level/{palletId}",
        "summary": "Retrieve a pallet",
        "tags": "Inventory",
    },
    "items_inventory_level_list": {
        "path": "/items/inventory/level/list",
        "summary": "Filter pallets",
        "tags": "Inventory",
    },
    "items_inventory_summary_inventorySummaryId": {
        "path": "/items/inventory/summary/{inventorySummaryId}",
        "summary": "Retrieve a summary",
        "tags": "Inventory",
    },
    "items_inventory_summary_list": {
        "path": "/items/inventory/summary/list",
        "summary": "Filter summary",
        "tags": "Inventory",
    },
    "items_inventory_raw_inventoryId": {
        "path": "/items/inventory/raw/{inventoryId}",
        "summary": "Retrieve an inventory",
        "tags": "Inventory 2.0",
    },
    "shipments_shipmentId": {
        "path": "/shipments/{shipmentId}",
        "summary": "Retrieve a Shipment",
        "tags": "Shipments",
    },
    "shipments_list": {
        "path": "/shipments/list",
        "summary": "Filter shipments",
        "tags": "Shipments",
    },
    "ltl_quotes_quoteId": {
        "path": "/ltl/quotes/{quoteId}",
        "summary": "Retrieve an LTL quote",
        "tags": "LTL Quotes",
    },
    "quick-rates_quoteId": {
        "path": "/quick-rates/{quoteId}",
        "summary": "Retrieve an LTL Quick rate quote",
        "tags": "LTL Quotes",
    },
    "offers": {
        "path": "/offers",
        "summary": "Get offers",
        "tags": "Offers",
    },
    "offers_offerId": {
        "path": "/offers/{offerId}",
        "summary": "Retrieve an offer",
        "tags": "Offers",
    },
    "routing-guides": {
        "path": "/routing-guides",
        "summary": "Get routing guides",
        "tags": "Routing Guide",
    },
    "routing-guides_routingGuideId": {
        "path": "/routing-guides/{routingGuideId}",
        "summary": "Retrieve a routing guide",
        "tags": "Routing Guide",
    },
    "orders_orderId": {
        "path": "/orders/{orderId}",
        "summary": "Retrieve an Order",
        "tags": "Orders",
    },
    "orders_list": {
        "path": "/orders/list",
        "summary": "Filter orders",
        "tags": "Orders",
    },
    "v1_calendar_appointments_confirmation_number": {
        "path": "/v1/calendar/appointments/{confirmation_number}",
        "summary": "Retrieve an appointment",
        "tags": "Appointments",
    },
    "v2_calendar_appointments_confirmation_number?idType=idType": {
        "path": "/v2/calendar/appointments/{confirmation_number}?idType={idType}",
        "summary": "Retrieve an appointment v2",
        "tags": "Appointments 2.0",
    },
    "documents_documentId": {
        "path": "/documents/{documentId}",
        "summary": "Fetch details of a document",
        "tags": "Documents",
    },
    "documents_list": {
        "path": "/documents/list",
        "summary": "Fetch a list of document details",
        "tags": "Documents",
    },
    "documents_id_id": {
        "path": "/documents/id/{id}",
        "summary": "Retrieve a document",
        "tags": "Documents",
    },
    "invoice_invoiceId": {
        "path": "/invoice/{invoiceId}",
        "summary": "Retrieve an invoice",
        "tags": "Settlements 2.0",
    },
    "tasks_taskId": {
        "path": "/tasks/{taskId}",
        "summary": "Retrieve a task",
        "tags": "Tasks",
    },
    "exceptions_list": {
        "path": "/exceptions/list",
        "summary": "Filter Exceptions",
        "tags": "Exceptions",
    },
    "vin_vinId": {
        "path": "/vin/{vinId}",
        "summary": "Retrieve VIN details",
        "tags": "VIN",
    },
    "apikeys_keyname_keyName": {
        "path": "/apikeys/keyname/{keyName}",
        "summary": "Retrieve an API Gateway Key",
        "tags": "API Gateway Key",
    },
}