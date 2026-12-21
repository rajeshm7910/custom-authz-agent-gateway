"""Payload extraction and surgical text replacement for AI agent HTTP payloads.

Supports:
- ADK FastAPI `/run` and `/run_sse` payloads (request `newMessage.parts[*].text`,
  response event lists/objects `content.parts[*].text`)
- Vertex AI Reasoning Engine / Gemini API payloads (`input.message`, `contents[*].parts[*].text`,
  `candidates[*].content.parts[*].text`, `output`)
- OpenAI-compatible chat payloads (`messages[*].content`, `choices[*].message.content`,
  `choices[*].delta.content`)
- Generic JSON string fields (`prompt`, `message`, `text`, `response`, `answer`, `reply`)
- Server-Sent Events (`text/event-stream` with `data: ...` frames)
- Plain text and arbitrary JSON fallback (always preserving valid JSON on mutation)
"""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass
from typing import Any, Callable, Optional

BINARY_CONTENT_PREFIXES = ("image/", "audio/", "video/", "font/")
BINARY_CONTENT_TYPES = {
    "application/octet-stream",
    "application/pdf",
    "application/zip",
    "application/grpc",
    "application/protobuf",
}

GENERIC_TEXT_KEYS = ("prompt", "message", "text", "response", "answer", "reply", "output")


def is_binary_content_type(content_type: str) -> bool:
    ct = (content_type or "").split(";")[0].strip().lower()
    if not ct:
        return False
    if ct in BINARY_CONTENT_TYPES:
        return True
    return any(ct.startswith(prefix) for prefix in BINARY_CONTENT_PREFIXES)


def is_sse_content_type(content_type: str) -> bool:
    ct = (content_type or "").split(";")[0].strip().lower()
    return ct == "text/event-stream"


@dataclass
class TextSlot:
    """Reference to a mutable text segment inside a parsed HTTP body."""

    text: str
    replace: Callable[[str], None]


class ParsedPayload:
    """Parsed view of an HTTP body allowing targeted scanning and surgical mutation."""

    def __init__(
        self,
        *,
        raw_bytes: bytes,
        kind: str,
        slots: list[TextSlot],
        serializer: Callable[[], bytes],
        is_gzipped: bool = False,
    ):
        self.raw_bytes = raw_bytes
        self.kind = kind  # "json", "sse", "text", "raw_json"
        self.slots = slots
        self._serializer = serializer
        self.is_gzipped = is_gzipped
        self.modified = False

    def apply_replacement(self, slot_index: int, new_text: str) -> None:
        self.slots[slot_index].replace(new_text)
        self.modified = True

    def serialize(self) -> bytes:
        if not self.modified:
            return self.raw_bytes
        out = self._serializer()
        if self.is_gzipped:
            return gzip.compress(out)
        return out


def _collect_json_slots(obj: Any, slots: list[TextSlot]) -> None:
    """Collect structured AI prompt/response text fields from a JSON object/list."""
    if isinstance(obj, list):
        for item in obj:
            _collect_json_slots(item, slots)
        return

    if not isinstance(obj, dict):
        return

    found_before = len(slots)

    # 1. ADK request: newMessage.parts[*].text
    new_msg = obj.get("newMessage")
    if isinstance(new_msg, dict):
        _collect_parts(new_msg.get("parts"), slots)

    # 2. ADK / Gemini content.parts[*].text
    content = obj.get("content")
    if isinstance(content, dict):
        _collect_parts(content.get("parts"), slots)
    elif isinstance(content, str) and content.strip():
        slots.append(TextSlot(text=content, replace=_dict_setter(obj, "content")))

    # 3. Gemini contents[*].parts[*].text
    contents = obj.get("contents")
    if isinstance(contents, list):
        for c in contents:
            if isinstance(c, dict):
                _collect_parts(c.get("parts"), slots)

    # 4. Gemini candidates[*].content.parts[*].text
    candidates = obj.get("candidates")
    if isinstance(candidates, list):
        for cand in candidates:
            if isinstance(cand, dict):
                _collect_json_slots(cand, slots)

    # 5. OpenAI messages[*].content
    messages = obj.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, dict) and isinstance(msg.get("content"), str) and msg["content"].strip():
                slots.append(TextSlot(text=msg["content"], replace=_dict_setter(msg, "content")))

    # 6. OpenAI choices[*].message.content or choices[*].delta.content
    choices = obj.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            for sub_key in ("message", "delta"):
                sub = choice.get(sub_key)
                if isinstance(sub, dict) and isinstance(sub.get("content"), str) and sub["content"].strip():
                    slots.append(TextSlot(text=sub["content"], replace=_dict_setter(sub, "content")))

    # 7. Vertex AI Reasoning Engine input
    inp = obj.get("input")
    if isinstance(inp, str) and inp.strip():
        slots.append(TextSlot(text=inp, replace=_dict_setter(obj, "input")))
    elif isinstance(inp, dict):
        _collect_json_slots(inp, slots)

    # 8. Generic flat text fields (only if no deeper structured fields matched on this dict)
    if len(slots) == found_before:
        for key in GENERIC_TEXT_KEYS:
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                slots.append(TextSlot(text=val, replace=_dict_setter(obj, key)))


def _collect_parts(parts: Any, slots: list[TextSlot]) -> None:
    if not isinstance(parts, list):
        return
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip():
            slots.append(TextSlot(text=part["text"], replace=_dict_setter(part, "text")))


def _dict_setter(container: dict[str, Any], key: str) -> Callable[[str], None]:
    def _set(new_value: str) -> None:
        container[key] = new_value

    return _set


def parse_payload(
    body_bytes: bytes,
    content_type: str = "",
    content_encoding: str = "",
) -> Optional[ParsedPayload]:
    """Parse an HTTP body into scannable text slots, or return None if non-text/empty."""
    if not body_bytes or is_binary_content_type(content_type):
        return None

    is_gzipped = "gzip" in (content_encoding or "").lower()
    raw_uncompressed = body_bytes
    if is_gzipped:
        try:
            raw_uncompressed = gzip.decompress(body_bytes)
        except Exception:
            # Cannot safely decode compressed bytes; treat as opaque binary
            return None

    text = raw_uncompressed.decode("utf-8", errors="ignore")
    if not text.strip():
        return None

    # 1. Server-Sent Events (SSE)
    if is_sse_content_type(content_type) or text.lstrip().startswith("data:"):
        return _parse_sse(body_bytes, text, is_gzipped=is_gzipped)

    # 2. JSON payload
    trimmed = text.strip()
    if "json" in (content_type or "").lower() or trimmed.startswith(("{", "[")):
        try:
            data = json.loads(trimmed)
            slots: list[TextSlot] = []
            _collect_json_slots(data, slots)
            if slots:
                return ParsedPayload(
                    raw_bytes=body_bytes,
                    kind="json",
                    slots=slots,
                    serializer=lambda: json.dumps(data, ensure_ascii=False).encode("utf-8"),
                    is_gzipped=is_gzipped,
                )

            # Valid JSON without recognized chat keys (e.g., arbitrary JSON object)
            holder = {"value": trimmed, "replaced": False}

            def _replace_raw_json(new_val: str) -> None:
                holder["replaced"] = True
                try:
                    json.loads(new_val)
                    holder["value"] = new_val
                except Exception:
                    holder["value"] = json.dumps({"sanitized": True, "message": new_val})

            return ParsedPayload(
                raw_bytes=body_bytes,
                kind="raw_json",
                slots=[TextSlot(text=trimmed, replace=_replace_raw_json)],
                serializer=lambda: holder["value"].encode("utf-8"),
                is_gzipped=is_gzipped,
            )
        except Exception:
            pass

    # 3. Plain text fallback
    text_holder = {"value": text}

    def _replace_text(new_val: str) -> None:
        text_holder["value"] = new_val

    return ParsedPayload(
        raw_bytes=body_bytes,
        kind="text",
        slots=[TextSlot(text=text, replace=_replace_text)],
        serializer=lambda: text_holder["value"].encode("utf-8"),
        is_gzipped=is_gzipped,
    )


def _parse_sse(body_bytes: bytes, text: str, *, is_gzipped: bool) -> ParsedPayload:
    """Parse SSE frames (`data: ...`) while preserving exact line endings and non-data lines."""
    lines = text.splitlines(keepends=True)
    slots: list[TextSlot] = []
    # Track per-line serializers for JSON lines that may have multiple mutated slots
    line_json_objects: dict[int, tuple[Any, str]] = {}

    for idx, line in enumerate(lines):
        if not line.startswith("data:"):
            continue
        newline = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        payload_part = line[5:].rstrip("\r\n")
        leading_space = " " if payload_part.startswith(" ") else ""
        stripped = payload_part.strip()
        if not stripped or stripped == "[DONE]":
            continue

        if stripped.startswith(("{", "[")):
            try:
                obj = json.loads(stripped)
                obj_slots: list[TextSlot] = []
                _collect_json_slots(obj, obj_slots)
                if obj_slots:
                    line_json_objects[idx] = (obj, leading_space + "{PAYLOAD}" + newline)
                    slots.extend(obj_slots)
                    continue
            except Exception:
                pass

        # Plain text or unstructured JSON SSE line
        def _make_line_setter(line_idx: int, prefix_sp: str, nl: str, is_json_line: bool):
            def _setter(new_val: str) -> None:
                if is_json_line:
                    try:
                        json.loads(new_val)
                        encoded = new_val
                    except Exception:
                        encoded = json.dumps({"sanitized": True, "message": new_val})
                else:
                    encoded = new_val.replace("\r", " ").replace("\n", " ")
                lines[line_idx] = f"data:{prefix_sp}{encoded}{nl}"

            return _setter

        is_json_line = stripped.startswith(("{", "["))
        slots.append(
            TextSlot(
                text=stripped,
                replace=_make_line_setter(idx, leading_space, newline, is_json_line),
            )
        )

    def _serialize_sse() -> bytes:
        for line_idx, (obj, template) in line_json_objects.items():
            encoded = json.dumps(obj, ensure_ascii=False)
            lines[line_idx] = "data:" + template.replace("{PAYLOAD}", encoded)
        return "".join(lines).encode("utf-8")

    return ParsedPayload(
        raw_bytes=body_bytes,
        kind="sse",
        slots=slots,
        serializer=_serialize_sse,
        is_gzipped=is_gzipped,
    )
