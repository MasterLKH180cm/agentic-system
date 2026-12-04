# Business tools over MCP

Agentic owns a packaged stdio MCP service for office and business operations.
RAGs continues to own tenant knowledge ingestion, retrieval and original citations.
Reuse the existing managed target, subject and tool grants, workflow dispatcher,
independent approval, audit, revision and revocation checks.

1. Ship bounded, typed, useful offline operations across office, documents,
   administration/HR, software delivery, legal operations, accounting, purchasing,
   sales, inventory/logistics, ERP and service operations. Use input facts for
   computations/drafts. Each tool has an identifiable business outcome, domain,
   input schema and runnable example. No ambient external system access.
2. A browseable catalog and a configuration generator let operators enable an
   explicit subset for an explicit tenant. End users discover granted tools and
   use the normal workflow UI/API. Personal stdio clients may use the stateless
   tools directly. Internal knowledge search uses the existing authenticated RAG
   tools with tenant credentials; document how to combine it with business tools.
3. Include an optional operator-owned, tenant-isolated SQLite business journal.
   Provide actual inventory receipts/issues, stock inquiry, ERP purchasing request
   creation/status, with changes approved through managed tool policies and atomic
   operation-ID deduplication across restarts. Never accept a file path, tenant
   identity or operation ID in model-supplied business arguments. Treat this as
   a local system of record, not an external ERP/office vendor integration.
4. Catalog and tool registration use a single allowlisted definition per tool.
   Bounds must fit existing managed MCP input/output/capacity limits. Display
   examples to users and provide reproducible direct and managed invocation.
5. Validate arithmetic with explicit units, revision/tenant isolation, read vs
   effect policy, duplicate delivery, input bounds, real JSON-RPC discovery and
   use, and an actual Agent API/worker workflow. Preserve existing coverage and
   integration/CI gates. Record support boundaries in README and inventory.
