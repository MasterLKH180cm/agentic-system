# Technical inventory publication contract

## Scope

Publish a source-linked inventory of the execution plane and connect it to the
companion RAG knowledge-plane inventory. This is a documentation change; it does
not add model integrations, expand tool authority or change workflow behavior.

## Required content

- Identify package/runtime dependencies and the deployment boundary between the
  Agent API, independent workers, stores and RAGs.
- Describe actual model selectors, effective capabilities, protocols, routes,
  structured output and accounting limits without equating compatible endpoints
  with independently implemented native adapters.
- Explain that embedding/tokenizer selection belongs to RAGs, with navigation to
  its complete catalog and user-facing configuration guide.
- Distinguish stdio MCP tools, validated JSON workflow planning and native model
  function calling. List public and internal tools with their authorization and
  effect boundaries.
- Inventory workflows, recovery, memory, registry, approvals, identity, optional
  infrastructure, event streaming, observability and operational limits.
- Link each technical table to implementation sources and retain the distinction
  between shipped defaults, optional integrations, measured execution and quality
  claims. Historical validation remains identified by its original report.
- Add README and architecture navigation. Keep CI companion pins tied to the
  exact reviewed RAG change through the normal integration workflow.

## Acceptance

Review inventory counts/defaults against source; validate Markdown destinations
and existing documentation checks. Preserve all runtime security and execution
contracts. Run repository regression tests and the real two-service smoke before
publishing the final result, then require CI/review on the exact published head.

## README publication requirements

The repository README must provide an in-page technical specification summary,
not just navigation to a separate document. Include actual model selectors,
route adapters, model defaults and budgets; the companion's six embedding
providers, 22 presets and eight tokenizer choices; the three named stdio MCP
tools; six public tools and two internal steps; and workflow, storage, identity,
memory and observability boundaries. Explain that embeddings/tokenizers run in
RAGs and distinguish JSON-plan execution from native model function calling.
Keep existing quick-start commands and detailed anchors usable, link further
details rather than duplicating long operational instructions, and validate
Markdown destinations plus the existing real two-service smoke and CI gates.
