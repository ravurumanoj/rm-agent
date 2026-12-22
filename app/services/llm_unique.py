from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Optional

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage

from app.config import settings
from app.constants import LLM_BLOCKING_POOL_WORKERS
from app.observability import normalize_token_usage, set_current_attributes
from app.services.unique_sdk_client import configure_unique_sdk
from app.utils.blocking import BlockingPool
from app.utils.logger import logger

try:
    import unique_sdk  # type: ignore[reportMissingImports]
except Exception:
    unique_sdk = None

# Every Unique LLM call runs here: the SDK is synchronous, so a call holds a thread for its whole duration.
_LLM_POOL = BlockingPool("llm", LLM_BLOCKING_POOL_WORKERS, log=logger)


# Identity of the current turn (e.g. the webhook's userId/companyId); empty means use the configured settings.
_turn_identity: ContextVar[tuple[str, str]] = ContextVar("unique_turn_identity", default=("", ""))


@contextmanager
def use_unique_identity(user_id: str, company_id: str) -> Generator[None]:
    """Make every Unique LLM call inside the block act as this user/company; settings stay the fallback."""
    token = _turn_identity.set(((user_id or "").strip(), (company_id or "").strip()))
    try:
        yield
    finally:
        _turn_identity.reset(token)


class UniqueAILLM:
    """Unique provider wrapper with explicit SDK contract validation.

    Primary path:
        unique_sdk.ChatCompletion.create(company_id=..., user_id=..., model=..., messages=...)

    Optional fallback path:
        langchain_openai.ChatOpenAI against UNIQUE_API_BASE_URL when unique-sdk is unavailable.
    """

    PROVIDER_NAME = "unique_ai"
    HANDLES_OWN_RETRY = False

    def __init__(self, model: Optional[str] = None, bound_tools: Optional[list] = None) -> None:
        self.model = model or settings.UNIQUE_MODEL_NAME
        self._bound_tools = list(bound_tools or [])
        self._openai_compatible_client = None

    def _resolve_identity(self, **kwargs) -> tuple[str, str]:
        turn_user_id, turn_company_id = _turn_identity.get()
        company_id = str(
            kwargs.get("company_id")
            or turn_company_id
            or settings.UNIQUE_COMPANY_ID
            or ""
        ).strip()
        user_id = str(
            kwargs.get("user_id")
            or turn_user_id
            or settings.UNIQUE_USER_ID
            or ""
        ).strip()
        if not company_id or not user_id:
            # "Missing required" is what makes this non-retryable: app/components/resilience.py matches that
            # wording, so the call fails once instead of being retried down the whole fallback chain.
            raise RuntimeError(
                "Missing required Unique identity (company_id, user_id). Send userId/companyId with the "
                "event, set UNIQUE_COMPANY_ID and UNIQUE_USER_ID, or pass company_id/user_id per call."
            )
        return company_id, user_id

    def _validate_config(self) -> None:
        missing: list[str] = []
        if not self.model:
            missing.append("UNIQUE_MODEL_NAME")
        if not settings.UNIQUE_API_BASE_URL:
            missing.append("UNIQUE_API_BASE_URL")
        if not settings.UNIQUE_APP_ID:
            missing.append("UNIQUE_APP_ID")
        if not settings.UNIQUE_APP_KEY:
            missing.append("UNIQUE_APP_KEY")
        if missing:
            raise RuntimeError("Missing required Unique AI settings: " + ", ".join(missing))

    def _configure_unique_sdk(self) -> Any:
        return configure_unique_sdk(sdk_module=unique_sdk, settings_obj=settings)

    def _to_unique_messages(self, messages: list[BaseMessage]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for m in messages:
            role = getattr(m, "type", "user")
            if role == "human":
                role = "user"
            elif role == "ai":
                role = "assistant"
            elif role == "system":
                role = "system"
            else:
                role = "user"

            content = getattr(m, "content", "")
            if isinstance(content, list):
                content = "\n".join(str(item) for item in content)
            normalized.append({"role": role, "content": str(content or "")})
        return normalized

    def _extract_text(self, payload: Any) -> str:
        if isinstance(payload, str):
            return payload.strip()
        if isinstance(payload, dict):
            choices = payload.get("choices", [])
            if choices and isinstance(choices[0], dict):
                message = choices[0].get("message", {})
                if isinstance(message, dict):
                    return str(message.get("content") or "").strip()
            return ""
        if hasattr(payload, "to_dict") and callable(payload.to_dict):
            try:
                return self._extract_text(payload.to_dict())
            except Exception:
                return ""
        choices = getattr(payload, "choices", None)
        if isinstance(choices, list) and choices:
            first = choices[0]
            message = first.get("message") if isinstance(first, dict) else getattr(first, "message", None)
            if isinstance(message, dict):
                return str(message.get("content") or "").strip()
            if message is not None:
                return str(getattr(message, "content", "") or "").strip()
        return ""

    def _extract_tool_calls(self, payload: Any) -> list[dict[str, Any]]:
        if not isinstance(payload, dict):
            if hasattr(payload, "to_dict") and callable(payload.to_dict):
                try:
                    payload = payload.to_dict()
                except Exception:
                    return []
            else:
                return []

        choices = payload.get("choices", [])
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return []
        message = choices[0].get("message", {})
        if not isinstance(message, dict):
            return []
        raw_tool_calls = message.get("tool_calls") or message.get("toolCalls") or []
        if not isinstance(raw_tool_calls, list):
            return []
        normalized: list[dict[str, Any]] = []
        for tc in raw_tool_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function", {})
            if not isinstance(fn, dict) or not fn.get("name"):
                continue
            normalized.append(
                {
                    "id": str(tc.get("id") or f"call_{fn['name']}"),
                    "type": "function",
                    "function": {
                        "name": str(fn.get("name")),
                        "arguments": str(fn.get("arguments") or "{}"),
                    },
                }
            )
        return normalized

    def _extract_usage(self, payload: Any) -> Optional[dict[str, int]]:
        """Token usage from a Unique response in whichever key spelling it uses (snake_case or camelCase)."""
        if not isinstance(payload, dict) and callable(getattr(payload, "to_dict", None)):
            try:
                payload = payload.to_dict()
            except Exception:
                pass
        candidates: list[Any] = []
        if isinstance(payload, dict):
            candidates += [payload.get(key) for key in ("usage", "token_usage", "usage_metadata", "tokenUsage")]
            response_metadata = payload.get("response_metadata")
        else:
            candidates.append(getattr(payload, "usage", None))
            response_metadata = getattr(payload, "response_metadata", None)
        if isinstance(response_metadata, dict):
            candidates += [response_metadata.get(key) for key in ("token_usage", "usage", "usage_metadata")]
        for candidate in candidates:
            usage = normalize_token_usage(candidate)
            if usage:  # LangChain's response_metadata convention: snake_case token_usage
                return {
                    "prompt_tokens": usage.get("prompt"),
                    "completion_tokens": usage.get("completion"),
                    "total_tokens": usage.get("total"),
                }
        return None

    @staticmethod
    def _extract_finish_reason(payload: dict[str, Any]) -> str | None:
        """Why the model stopped ("stop", "length", "tool_calls", ...), from the first choice in either spelling."""
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return None
        reason = choices[0].get("finish_reason") or choices[0].get("finishReason")
        return str(reason) if reason else None

    def _serialize_response_metadata(self, payload: Any) -> dict[str, Any]:
        usage = self._extract_usage(payload)
        metadata: dict[str, Any] = {}
        if usage:
            metadata["token_usage"] = usage

        raw_payload: Any = payload
        if hasattr(payload, "to_dict") and callable(payload.to_dict):
            try:
                raw_payload = payload.to_dict()
            except Exception:
                raw_payload = payload

        if isinstance(raw_payload, dict):
            metadata["unique_response_keys"] = sorted(str(key) for key in raw_payload.keys())
            finish_reason = self._extract_finish_reason(raw_payload)
            if finish_reason:  # same key as LangChain's ChatOpenAI, so the LLM span reads both the same way
                metadata["finish_reason"] = finish_reason
            if not usage:
                for key in ("usage", "token_usage", "usage_metadata", "response_metadata"):
                    value = raw_payload.get(key)
                    if value is not None:
                        try:
                            metadata[f"unique_{key}"] = json.dumps(value, default=str)[:2000]
                        except Exception:
                            metadata[f"unique_{key}"] = str(value)[:2000]
        return metadata

    def _coerce_tool_defs(self, tools: Optional[list]) -> list[dict[str, Any]]:
        if not tools:
            return []
        result: list[dict[str, Any]] = []
        for item in tools:
            if isinstance(item, dict):
                if item.get("type") == "function" and isinstance(item.get("function"), dict):
                    result.append(item)
                    continue
                if "name" in item:
                    result.append(
                        {
                            "type": "function",
                            "function": {
                                "name": str(item.get("name")),
                                "description": str(item.get("description", "")),
                                "parameters": item.get("parameters", {"type": "object", "properties": {}}),
                            },
                        }
                    )
                    continue
            name = getattr(item, "name", None)
            if name:
                description = getattr(item, "description", "")
                args_schema = getattr(item, "args_schema", None)
                params: dict[str, Any] = {"type": "object", "properties": {}}
                if isinstance(args_schema, dict):
                    # MCP tools carry the server's JSON schema as a plain dict: pass it on as is, so the model sees
                    # every parameter, its type and format, and which ones are required.
                    params = args_schema
                elif args_schema is not None and hasattr(args_schema, "model_json_schema"):
                    try:
                        params = args_schema.model_json_schema()
                    except Exception:
                        params = {"type": "object", "properties": {}}
                result.append(
                    {
                        "type": "function",
                        "function": {
                            "name": str(name),
                            "description": str(description),
                            "parameters": params,
                        },
                    }
                )
        return result

    def _build_openai_fallback_client(self):
        if self._openai_compatible_client is not None:
            return self._openai_compatible_client
        try:
            from langchain_openai import ChatOpenAI  # type: ignore[reportMissingImports]
        except Exception as exc:
            raise RuntimeError(
                "Unique AI fallback path requires langchain-openai (pip install -e .[openai])"
            ) from exc

        kwargs: dict[str, Any] = {
            "model": self.model,
            "api_key": settings.UNIQUE_APP_KEY,
            "base_url": settings.UNIQUE_API_BASE_URL,
        }
        client = ChatOpenAI(**kwargs)
        if self._bound_tools:
            client = client.bind_tools(self._bound_tools)
        self._openai_compatible_client = client
        return self._openai_compatible_client

    def _invoke_sync_unique_sdk(self, messages: list[BaseMessage], **kwargs) -> AIMessage:
        self._validate_config()
        company_id, user_id = self._resolve_identity(**kwargs)

        sdk = self._configure_unique_sdk()
        chat_completion = getattr(sdk, "ChatCompletion", None)
        create = getattr(chat_completion, "create", None) if chat_completion else None
        if create is None or not callable(create):
            raise RuntimeError("unique_sdk.ChatCompletion.create is unavailable in installed SDK")

        tool_defs = self._coerce_tool_defs(kwargs.get("tools") or self._bound_tools)
        tool_choice = kwargs.get("tool_choice")

        options: dict[str, Any] = {}
        if tool_defs:
            options["tools"] = tool_defs
        if tool_choice is not None:
            options["tool_choice"] = tool_choice
        if "temperature" in kwargs and kwargs["temperature"] is not None:
            options["temperature"] = kwargs["temperature"]

        payload: dict[str, Any] = {
            "company_id": company_id,
            "user_id": user_id,
            "model": self.model,
            "messages": self._to_unique_messages(messages),
        }
        if options:
            payload["options"] = options

        result = create(**payload)
        text = self._extract_text(result)
        tool_calls = self._extract_tool_calls(result)
        response_metadata = self._serialize_response_metadata(result)
        logger.debug(
            "[LLM] unique_sdk_call model=%s messages=%s tools=%s tool_choice=%s tool_calls=%s output_chars=%s "
            "usage_returned=%s response_keys=%s",
            self.model, len(payload["messages"]), len(tool_defs), tool_choice is not None, len(tool_calls), len(text),
            bool(response_metadata.get("token_usage")), response_metadata.get("unique_response_keys", []),
        )
        return AIMessage(
            content=text,
            additional_kwargs={"tool_calls": tool_calls} if tool_calls else {},
            response_metadata=response_metadata,
        )

    async def ainvoke(self, messages: list[BaseMessage], **kwargs) -> AIMessage:
        # No span of its own: the router already opened the LLM span for this call (one span per call, no
        # duplicates in Arize). Provider details are added to that span; output and tokens are recorded by it.
        # Identity is resolved here, on the event loop, where the turn's context var is in scope, and travels
        # into the pool as plain arguments. The pool copies the context too, so this is belt and braces: it
        # keeps the call working whichever thread ends up running it.
        company_id, user_id = self._resolve_identity(**kwargs)
        try:
            # Its own pool, not asyncio's default executor: the SDK call blocks a thread for its whole duration,
            # and on the shared pool a few parallel calls (map-reduce fans out by design) take every worker and
            # hold up the database writes, the tool calls and the Stop poll behind them (app/utils/blocking.py).
            # kwargs itself is left alone: it is handed to the OpenAI-compatible fallback below, which would
            # reject the two identity keys.
            result = await _LLM_POOL.run(
                self._invoke_sync_unique_sdk, messages, **{**kwargs, "company_id": company_id, "user_id": user_id}
            )
        except RuntimeError as exc:
            if "unique-sdk" not in str(exc):
                raise
            logger.warning("[LLM] unique_sdk_unavailable model=%s error=%s; using the OpenAI-compatible fallback", self.model, exc)
            set_current_attributes({"app.llm.unique.fallback_provider": "openai_compatible"})
            return await self._build_openai_fallback_client().ainvoke(messages, **kwargs)

        response_metadata = getattr(result, "response_metadata", {}) or {}
        details: dict[str, Any] = {
            "app.llm.unique.bound_tool_count": len(self._bound_tools),
            "app.llm.unique.usage_returned": bool(response_metadata.get("token_usage")),
            "app.llm.unique.response_keys": response_metadata.get("unique_response_keys"),
        }
        for key in ("unique_usage", "unique_token_usage", "unique_usage_metadata", "unique_response_metadata"):
            details[f"app.llm.{key}"] = response_metadata.get(key) or None
        set_current_attributes(details)
        return result

    async def astream(self, messages: list[BaseMessage], **kwargs) -> AsyncIterator[AIMessageChunk]:
        # unique-sdk path is synchronous; convert full response to one chunk.
        response = await self.ainvoke(messages, **kwargs)
        yield AIMessageChunk(content=response.content, additional_kwargs=response.additional_kwargs)

    def bind_tools(self, tools: list, **kwargs) -> "UniqueAILLM":
        return UniqueAILLM(model=self.model, bound_tools=list(tools))
