# OpenAI-Compatible Cloud Provider Adapter

## Scope

This milestone adds a reusable asynchronous adapter for OpenAI-compatible
chat-completions APIs. It supports model discovery, streamed chat, JSON-object
structured output, embeddings, health checks, cancellation and bounded
connection retries.

## Security boundaries

- The API key is injected into the adapter by its trusted caller. The adapter
  does not read environment variables, settings files, browser storage or logs.
- HTTPS is required for remote endpoints. Plain HTTP is accepted only for
  loopback development servers.
- Redirects are disabled so authorization headers cannot be forwarded to a
  different origin.
- Provider error messages are normalized and never include response bodies,
  request headers or credential values.
- API keys remain in process memory only. Call close() when retiring an adapter.
- This module is not yet wired into the desktop router. Secure native credential
  retrieval/handoff and per-request consent must be implemented before enabling
  real cloud inference.

## Supported endpoints

- GET /models
- GET /models/{model}
- POST /chat/completions (SSE streaming and JSON-object structured output)
- POST /embeddings

The adapter implements the existing LLMProvider protocol. Provider-specific
JSON-schema enforcement varies across compatible services; structured output
requests JSON-object mode and includes the requested schema in the system
instruction. Callers must still validate returned data against their own schema
before using it for actions.

## Validation

Offline tests use httpx.MockTransport. They cover protocol conformance, HTTPS
policy, loopback HTTP allowance, model discovery, SSE parsing, structured
responses, embeddings, and credential-safe error handling.
