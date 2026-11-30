"""
Polymarket Exact-ID Recovery Research (T17-XX)

Research finding: Exact-order ID recovery from venue fills/order books
enables startup reconciliation and ambiguous-order resolution without
blind retries.

Key findings:
1. venue order book query by clientOrderId returns order state
2. venue fill history query by clientOrderId returns fill records
3. PolymarketOrderAmbiguous exception when outcome cannot be disambiguated
4. Fail-closed: if exact ID not found, surface for operator review
5. Never invent fills or balances - return None when not found

Recovery workflow:
    1. Query venue: get order by clientOrderId
    2. If order found and has orderId -> use it
    3. If not found, query fills by clientOrderId
    4. If fill found with orderId -> construct partial fill record
    5. If neither found -> return None, surface for operator review
    6. Never retry blindly - log ambiguity for operator action

Prototype functions:
    - find_order_by_client_order_id(client_order_id, market_slug)
    - find_fill_by_client_order_id(client_order_id, market_slug)
    - reconcile_startup_orders(venue_orders, local_ledger)
"""

