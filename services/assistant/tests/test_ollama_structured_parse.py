"""Tests for tolerant JSON-object extraction and Ollama structured parsing."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from jarvis.api.ollama import OllamaClient, OllamaMalformedOutputError
from jarvis.providers.structured_parse import extract_json_object

_ANSWER_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"answer": "ok"}', {"answer": "ok"}),
        ('```json\n{"answer": "fenced"}\n```', {"answer": "fenced"}),
        ("```\n{\"answer\": \"plain fence\"}\n```", {"answer": "plain fence"}),
        (
            'Sure! Here is the JSON:\n{"answer": "prose"}\nHope that helps.',
            {"answer": "prose"},
        ),
        (
            'note {"answer": "type \\"hi {there}\\" }"} done',
            {"answer": 'type "hi {there}" }'},
        ),
        (
            '{"a": {"b": [1, {"c": 2}]}, "d": true}',
            {"a": {"b": [1, {"c": 2}]}, "d": True},
        ),
        ('Example {not closed and then {"answer": "later"}', {"answer": "later"}),
        ('{"first": 1} and {"second": 2}', {"first": 1}),
        (r'{"path": "C:\\temp\\", "n": 1}', {"path": "C:\\temp\\", "n": 1}),
        (
            'Use {curly} braces:\n```json\n{"answer": "fenced-first"}\n```',
            {"answer": "fenced-first"},
        ),
        (
            'prefix ```JSON\n{"answer": "upper"}\n``` suffix',
            {"answer": "upper"},
        ),
    ],
)
def test_extract_json_object_handles_raw_fenced_and_embedded(
    text: str, expected: dict[str, Any]
) -> None:
    assert extract_json_object(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n\t",
        "not json at all",
        "{ broken",
        "{{{{",
        "[1, 2, 3]",
        '"just a string"',
        '{"answer": "trailing comma",}',
        "```json\nnot json\n```",
        "prose } { prose",
        "{" * 50,
        "}",
    ],
)
def test_extract_json_object_returns_none_without_raising(text: str) -> None:
    assert extract_json_object(text) is None


def _handler_for_content(content: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["stream"] is False
        assert payload["format"] == _ANSWER_SCHEMA
        return httpx.Response(200, json={"message": {"content": content}})

    return httpx.MockTransport(handler)


async def _structured_client(content: str) -> OllamaClient:
    client = OllamaClient("http://127.0.0.1:11434")
    await client._client.aclose()  # noqa: SLF001 — replace network client in tests
    client._client = httpx.AsyncClient(  # noqa: SLF001
        base_url=client.base_url,
        transport=_handler_for_content(content),
    )
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ('```json\n{"answer": "fenced"}\n```', {"answer": "fenced"}),
        ('Here you go:\n{"answer": "embedded"}\nDone.', {"answer": "embedded"}),
        ('Prefix {"answer": "brace } and \\"quote\\""} suffix', {"answer": 'brace } and "quote"'}),
    ],
)
async def test_chat_structured_tolerates_fenced_and_prose_json(
    content: str, expected: dict[str, Any]
) -> None:
    client = await _structured_client(content)
    try:
        result = await client.chat_structured(
            [{"role": "user", "content": "respond"}],
            _ANSWER_SCHEMA,
            model="test-model",
        )
    finally:
        await client.close()
    assert result == expected


@pytest.mark.asyncio
async def test_chat_structured_still_validates_schema_after_extraction() -> None:
    client = await _structured_client('```json\n{"wrong": "shape"}\n```')
    try:
        with pytest.raises(OllamaMalformedOutputError) as exc_info:
            await client.chat_structured(
                [{"role": "user", "content": "respond"}],
                _ANSWER_SCHEMA,
                model="test-model",
            )
    finally:
        await client.close()
    assert exc_info.value.error_code == "ollama_malformed_output"
    assert "missing required property 'answer'" in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["I cannot help with that.", "[1, 2, 3]"])
async def test_chat_structured_keeps_strict_failure_for_non_object(content: str) -> None:
    client = await _structured_client(content)
    try:
        with pytest.raises(OllamaMalformedOutputError) as exc_info:
            await client.chat_structured(
                [{"role": "user", "content": "respond"}],
                _ANSWER_SCHEMA,
                model="test-model",
            )
    finally:
        await client.close()
    assert exc_info.value.error_code == "ollama_malformed_output"
