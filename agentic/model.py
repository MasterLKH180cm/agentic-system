"""Purpose routing, conservative budget reservation and provider usage accounting."""
import asyncio
from contextlib import AsyncExitStack, suppress
import json
import math

import httpx

from agentic.config import ModelRoute, Settings, model_ssl_context
from agentic.async_io import OffloadBusy, run_sync, submit_sync
from agentic.evidence import strict_json_loads
from agentic.model_schema import format_units, response_format, validate_structured_text
from agentic.store import Store
from agentic.telemetry import span

MAX_REQUEST_BYTES = 1_000_000


def estimated_cost(route: ModelRoute, input_tokens: int, output_tokens: int) -> int | None:
    """Return micro-USD using operator-supplied per-million token prices."""
    if route.input_cost_per_million is None or route.output_cost_per_million is None:
        return None
    return math.ceil(input_tokens * route.input_cost_per_million + output_tokens * route.output_cost_per_million)


def reported_usage(provider: str, usage: object) -> tuple[int, int] | None:
    """Validate provider counters, including Anthropic cached input tokens.

    Incomplete or malformed usage cannot replace a conservative reservation.
    Boolean counters are invalid even though Python treats them as integers.
    """
    if not isinstance(usage, dict):
        return None
    names = ("prompt_tokens", "completion_tokens") if provider == "openai" else (
        "input_tokens", "output_tokens"
    )
    input_tokens, output_tokens = (usage.get(name) for name in names)
    cached = () if provider == "openai" else (
        usage.get("cache_read_input_tokens", 0), usage.get("cache_creation_input_tokens", 0)
    )
    if not all(type(value) is int and 0 <= value <= 2_000_000_000
               for value in (input_tokens, output_tokens, *cached)):
        return None
    return input_tokens + sum(cached), output_tokens


def _openai_text(data):
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ValueError("Model returned invalid response choices")
    choice = choices[0]
    if choice.get("finish_reason") == "length":
        raise ValueError("Model output was truncated by its token limit")
    if "finish_reason" in choice and choice["finish_reason"] != "stop":
        raise ValueError("Model did not finish a text response normally")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ValueError("Model returned invalid response message")
    if message.get("refusal"):
        raise ValueError("Model refused the requested response")
    if message.get("tool_calls") not in (None, []) or message.get("function_call") is not None:
        raise ValueError("Model returned tool calls in a text response")
    return message.get("content")


def _collect_blocks(blocks, fragments):
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError("Model returned invalid content block")
        kind = block.get("type")
        if kind == "text":
            if not isinstance(block.get("text"), str):
                raise ValueError("Model returned invalid text block")
            fragments.append(block["text"])
        elif kind in ("thinking", "redacted_thinking"):
            field = "thinking" if kind == "thinking" else "data"
            if not isinstance(block.get(field), str):
                raise ValueError("Model returned invalid reasoning block")
        else:
            raise ValueError("Model returned nontext content in a text response")


def response_text(provider: str, data: dict) -> str:
    """Accept only a complete text response, preserving separate reasoning blocks."""
    if provider == "openai":
        text = _openai_text(data)
    else:
        if data.get("stop_reason") == "max_tokens":
            raise ValueError("Model output was truncated by its token limit")
        if "stop_reason" in data and data["stop_reason"] not in ("end_turn", "stop_sequence"):
            raise ValueError("Model did not finish a text response normally")
        blocks = data.get("content")
        if not isinstance(blocks, list) or not blocks:
            raise ValueError("Model returned invalid content blocks")
        fragments = []
        _collect_blocks(blocks, fragments)
        text = "".join(fragments)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Model returned no text")
    if len(text) > 32000:
        raise ValueError("Model text exceeds the response limit")
    return text


class ModelGateway:
    def __init__(self, config: Settings, store: Store | None = None):
        self.config = config
        self.store = store or Store(
            config.db_path, lease_seconds=config.lease_seconds, max_attempts=config.max_attempts,
            step_timeout_seconds=config.step_timeout_seconds, interactive_reserved_slots=config.interactive_reserved_slots,
            interactive_burst=config.interactive_burst,
        )

    @staticmethod
    def input_units(system: str, message: str, *, response_schema: dict | None = None) -> int:
        # Includes system/schema text and conservative chat-message framing.
        return (len(system.encode("utf-8")) + len(message.encode("utf-8")) + 128
                + format_units(response_format(response_schema)))

    def input_capacity(self, system: str, *, tenant: str, run_id: str | None,
                       response_schema: dict | None = None) -> int:
        if self.config.provider == "offline":
            return 14000
        self.config.features.require("model_generation", self._snapshot(tenant, run_id))
        remaining = self.store.remaining_model_tokens(tenant, run_id, self.config.max_model_tokens)
        return max(0, min(14000, remaining - self.config.max_model_output_tokens
                          - self.input_units(system, "", response_schema=response_schema)))

    def _snapshot(self, tenant: str, run_id: str | None) -> dict | None:
        run = self.store.get(tenant, run_id) if run_id is not None else None
        return run["specification"].get("feature_flags") if run is not None else None

    def routes(self, purpose: str, snapshot: dict | None = None) -> list[ModelRoute]:
        routes = list(self.config.routes)
        if not routes and self.config.provider in {"openai", "anthropic"}:
            is_openai = self.config.provider == "openai"
            routes = [ModelRoute(
                "default", self.config.provider,
                self.config.openai_model if is_openai else self.config.anthropic_model,
                self.config.openai_base_url if is_openai else "https://api.anthropic.com/v1",
                self.config.openai_key if is_openai else self.config.anthropic_key,
            )]
        result = [route for route in routes if purpose in route.purposes]
        if not result:
            raise ValueError("No model route configured for this purpose")
        return result if self.config.features.enabled("model_fallback", snapshot) else result[:1]

    @staticmethod
    def _request_body(route, system, message, output_limit, format_spec):
        if route.provider == "openai":
            payload = {"model": route.model, "messages": [
                {"role": "system", "content": system}, {"role": "user", "content": message},
            ], route.output_token_parameter or "max_completion_tokens": output_limit}
            if route.solospec_qwen38:
                payload.update(temperature=0, chat_template_kwargs={"enable_thinking": False})
            if route.reasoning_effort is not None:
                payload["reasoning_effort"] = route.reasoning_effort
            if format_spec is not None:
                payload["response_format"] = format_spec
        else:
            payload = {"model": route.model, "system": system,
                       "messages": [{"role": "user", "content": message}], "max_tokens": output_limit}
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(body) > MAX_REQUEST_BYTES:
            raise ValueError("Model request exceeds size limit")
        return body

    @staticmethod
    async def _request(client, route, body, run_id, telemetry_allowed):
        with span("model.request", {"run.id": run_id or "unbound", "model.route": route.name,
                                    "model.provider": route.provider}, allowed=telemetry_allowed):
            if route.provider == "openai":
                path = "/chat/completions"
                headers = {"Authorization": "Bearer " + route.api_key} if route.auth_mode == "required" else {}
            else:
                path = "/messages"
                headers = {"x-api-key": route.api_key, "anthropic-version": "2023-06-01"}
            headers["Accept-Encoding"] = "identity"
            headers["Content-Type"] = "application/json"
            async with client.stream("POST", route.base_url + path, headers=headers, content=body) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("Compressed model responses are not accepted")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 1_000_000:
                        raise ValueError("Model response exceeds size limit")
                    body.extend(chunk)
                return httpx.Response(response.status_code, content=bytes(body), request=response.request)

    async def _route_client(self, route, transports, clients):
        transport_key = route.ca_file
        if transport_key not in transports:
            options = {} if route.ca_file is None else {
                "verify": await run_sync(model_ssl_context, route.ca_file),
            }
            transports[transport_key] = await clients.enter_async_context(httpx.AsyncClient(
                timeout=self.config.model_timeout_seconds, follow_redirects=False, trust_env=False, **options,
            ))
        return transports[transport_key]

    def _settlement_handlers(self, reservation):
        settlement_started = False

        def begin_settlement(_reservation=reservation, **kwargs):
            nonlocal settlement_started
            if settlement_started:
                return None
            # Cancellation may leave this operation running. Do not
            # race it with a second, less precise settlement.
            future = submit_sync(self.store.settle_usage, _reservation, **kwargs)
            settlement_started = True
            return future

        async def settle(_begin=begin_settlement, **kwargs):
            future = _begin(**kwargs)
            if future is not None:
                await asyncio.shield(future)

        def record_stop(_begin=begin_settlement, **kwargs):
            # Retain the conservative durable reservation on saturation.
            # An expired caller cannot wait for a contended database lock.
            with suppress(OffloadBusy):
                _begin(**kwargs)
        return settle, record_stop

    @staticmethod
    async def _consume_response(response, route, settle, output_limit, format_spec):
        if len(response.content) > 1_000_000:
            raise ValueError("Model response exceeds size limit")
        data = strict_json_loads(response.content)
        if not isinstance(data, dict):
            raise ValueError("Model returned invalid response envelope")
        counts = reported_usage(route.provider, data.get("usage"))
        if counts is not None:
            await settle(
                input_tokens=counts[0], output_tokens=counts[1],
                cost_microusd=estimated_cost(route, *counts), status="reported",
            )
        else:
            await settle(status="estimated_missing_usage")
        # Fermion accepts arbitrary requested IDs but reports its resident model.
        if route.neutrino_2 and data.get("model") != route.model:
            raise ValueError("Unexpected Fermion model identity")
        text = response_text(route.provider, data)
        if route.neutrino_2:
            choice = data["choices"][0]
            if "finish_reason" not in choice or choice["message"].get("role", "assistant") != "assistant":
                raise ValueError("Incomplete Fermion response")
        if counts is not None and counts[1] > output_limit:
            raise ValueError("Model exceeded its configured output token limit")
        if format_spec is not None:
            validate_structured_text(text, format_spec)
        return text

    async def _available_routes(self, tenant, run_id, purpose, format_spec):
        snapshot = await run_sync(self._snapshot, tenant, run_id)
        self.config.features.require("model_generation", snapshot)
        routes = self.routes(purpose, snapshot)
        if format_spec is not None and any(not route.supports_json_schema for route in routes):
            raise ValueError("Every selected model route must explicitly support JSON schema output")
        return snapshot, routes

    async def _try_route(
        self, client, route: ModelRoute, body: dict, *, run_id: str | None, snapshot,
        deadline: float, reservation, output_limit: int, format_spec: dict | None, last_route: bool,
    ) -> str | None:
        """Settle this reservation once. Only transient failures allow another route."""
        settle, record_stop = self._settlement_handlers(reservation)
        clock = asyncio.get_running_loop().time
        try:
            if clock() >= deadline:
                raise TimeoutError("Model call deadline elapsed")
            response = await self._request(client, route, body, run_id,
                                           self.config.features.enabled("telemetry", snapshot))
            response.raise_for_status()
            text = await self._consume_response(response, route, settle, output_limit, format_spec)
            if clock() >= deadline:
                raise TimeoutError("Model call deadline elapsed")
            return text
        except asyncio.CancelledError:
            record_stop(status=(
                "uncertain_timeout" if clock() >= deadline else "uncertain_cancelled"
            ))
            raise
        except TimeoutError:
            record_stop(status="uncertain_timeout")
            raise
        except httpx.HTTPStatusError as exc:
            await settle(status="uncertain_http_error")
            transient = exc.response.status_code == 429 or 500 <= exc.response.status_code < 600
            if not transient or last_route:
                raise
        except httpx.TransportError:
            await settle(status="uncertain_transport_error")
            if last_route:
                raise
        except Exception:
            await settle(status="uncertain_response_error")
            raise
        return None

    async def complete(
        self, system: str, message: str, *, tenant: str = "local",
        run_id: str | None = None, purpose: str = "synthesis",
        response_schema: dict | None = None,
    ) -> str | None:
        if self.config.provider == "offline":
            if response_schema is not None:
                raise ValueError("Structured output requires a configured model route")
            return None
        clock = asyncio.get_running_loop().time
        deadline = clock() + self.config.model_timeout_seconds
        if len(system) + len(message) > 100000:
            raise ValueError("Model input exceeds size limit")
        # UTF-8 bytes plus message overhead intentionally over-reserves compared
        # with typical text tokenizers. Reported usage replaces it when available.
        format_spec = response_format(response_schema)
        estimated_input = self.input_units(system, message) + format_units(format_spec)
        output_limit = self.config.max_model_output_tokens
        # One elapsed budget covers all routes, connection, headers and body.
        # HTTPX's per-read inactivity timeout alone allows endless dribbling.
        async with asyncio.timeout_at(deadline), AsyncExitStack() as clients:
            snapshot, routes = await self._available_routes(tenant, run_id, purpose, format_spec)
            transports = {}
            for index, route in enumerate(routes):
                if route.auth_mode == "required" and not route.api_key:
                    raise ValueError("Configured model route requires an API key")
                body = self._request_body(route, system, message, output_limit, format_spec)
                # Credentialed service traffic has an explicit destination and
                # CA policy. Ambient proxy/CA variables must not reroute it.
                client = await self._route_client(route, transports, clients)
                if clock() >= deadline:
                    raise TimeoutError("Model call deadline elapsed")
                reservation = await run_sync(self.store.reserve_usage,
                    tenant, run_id, route.name, purpose, estimated_input + output_limit,
                    estimated_cost(route, estimated_input, output_limit),
                    default_limit=self.config.max_model_tokens,
                )
                text = await self._try_route(
                    client, route, body, run_id=run_id, snapshot=snapshot, deadline=deadline,
                    reservation=reservation, output_limit=output_limit, format_spec=format_spec,
                    last_route=index == len(routes) - 1,
                )
                if text is not None:
                    return text
        raise ValueError("No model route completed")
