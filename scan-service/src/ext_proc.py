"""Envoy ext_proc v3 ExternalProcessor servicer backed by GCP Model Armor."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

import envoy.config.core.v3.base_pb2 as base_pb2
import envoy.extensions.filters.http.ext_proc.v3.processing_mode_pb2 as processing_mode_pb2
import envoy.service.ext_proc.v3.external_processor_pb2 as ext_proc_pb2
import envoy.service.ext_proc.v3.external_processor_pb2_grpc as ext_proc_pb2_grpc
import envoy.type.v3.http_status_pb2 as http_status_pb2

from config import Settings
from model_armor import ModelArmorScanner, ScanVerdict
from payload_codec import (
    is_binary_content_type,
    is_sse_content_type,
    parse_payload,
)

logger = logging.getLogger(__name__)


def extract_headers_dict(http_headers) -> dict[str, str]:
    """Extract lowercase key -> string value mapping from Envoy HttpHeaders."""
    headers_dict: dict[str, str] = {}
    if not hasattr(http_headers, "headers"):
        return headers_dict

    h_obj = http_headers.headers
    header_list = h_obj.headers if hasattr(h_obj, "headers") else h_obj
    for h in header_list:
        raw_k = h.key
        k = (raw_k.decode("utf-8", errors="ignore") if isinstance(raw_k, bytes) else str(raw_k or "")).lower()
        if not k:
            continue
        if getattr(h, "raw_value", b""):
            v = h.raw_value.decode("utf-8", errors="ignore")
        else:
            raw_v = h.value
            v = raw_v.decode("utf-8", errors="ignore") if isinstance(raw_v, bytes) else str(raw_v or "")
        headers_dict[k] = v
    return headers_dict


def build_header_mutation(
    set_headers: Optional[dict[str, str]] = None,
    remove_headers: Optional[list[str]] = None,
) -> ext_proc_pb2.HeaderMutation:
    """Build an Envoy v3 HeaderMutation using raw_value only (mutually exclusive with value)."""
    options = []
    for k, v in (set_headers or {}).items():
        options.append(
            base_pb2.HeaderValueOption(
                header=base_pb2.HeaderValue(
                    key=k.lower(),
                    raw_value=str(v).encode("utf-8"),
                ),
                append_action=base_pb2.HeaderValueOption.OVERWRITE_IF_EXISTS_OR_ADD,
            )
        )
    return ext_proc_pb2.HeaderMutation(
        set_headers=options,
        remove_headers=[h.lower() for h in (remove_headers or [])],
    )


def build_immediate_response(
    *,
    status_code: int,
    direction: str,
    reason: str,
    matched_filters: Optional[list[str]] = None,
    message: Optional[str] = None,
) -> ext_proc_pb2.ProcessingResponse:
    """Build a JSON HTTP ImmediateResponse to short-circuit blocked requests/responses."""
    filters = matched_filters or []
    payload = {
        "error": "blocked_by_model_armor",
        "direction": direction,
        "message": message or reason,
        "reason": reason,
        "matched_filters": filters,
    }
    headers = {
        "content-type": "application/json",
        "x-model-armor-service": "scan-service",
        "x-model-armor-verdict": "BLOCKED",
        "x-model-armor-direction": direction,
    }
    if filters:
        headers["x-model-armor-filters"] = ",".join(filters)

    return ext_proc_pb2.ProcessingResponse(
        immediate_response=ext_proc_pb2.ImmediateResponse(
            status=http_status_pb2.HttpStatus(code=status_code),
            headers=build_header_mutation(set_headers=headers),
            body=json.dumps(payload).encode("utf-8"),
            details=reason[:256],
        )
    )


class ModelArmorExternalProcessor(ext_proc_pb2_grpc.ExternalProcessorServicer):
    """
    Envoy ext_proc v3 Servicer for bidirectional GCP Model Armor sanitization.

    Lifecycle per HTTP transaction:
    1. request_headers:
       - Skips health/metrics paths via mode_override.
       - Optionally strips Accept-Encoding so upstream responses arrive uncompressed.
       - Optionally scans configured prompt headers via Model Armor.
       - Requests BUFFERED mode for request bodies.
    2. request_body:
       - Extracts text slots (ADK, Vertex AI, OpenAI, SSE, or plain text) and calls
         Model Armor `sanitize_user_prompt`.
       - Enforces `action_on_request_match` (`block`, `redact`, or `audit`).
    3. response_headers:
       - Selects `STREAMED` for `text/event-stream` responses, `NONE` for binary/empty
         responses, or `BUFFERED` for JSON/text responses.
       - Injects `x-model-armor-service: scan-service`.
    4. response_body:
       - Extracts text slots and calls Model Armor `sanitize_model_response`.
       - Enforces `action_on_response_match` (`redact` default, `block`, or `audit`),
         preserving valid JSON/SSE framing on redaction.
    5. request_trailers / response_trailers:
       - Clean pass-through (`TrailersResponse`) to support `FULL_DUPLEX_STREAMED` / trailers.
    """

    def __init__(self, scanner: ModelArmorScanner, settings: Settings):
        self.scanner = scanner
        self.settings = settings

    def _should_skip_path(self, path: str) -> bool:
        clean_path = (path or "").split("?", 1)[0]
        return any(clean_path == p or clean_path.startswith(f"{p}/") for p in self.settings.skip_paths)

    async def Process(self, request_iterator, context):
        path = "/"
        method = ""
        req_content_type = ""
        req_content_encoding = ""
        resp_content_type = ""
        resp_content_encoding = ""
        skip_scan = False
        response_chunks_sent = 0

        try:
            async for request in request_iterator:
                req_type = request.WhichOneof("request")

                # --- 1. REQUEST HEADERS ---
                if req_type == "request_headers":
                    http_headers = request.request_headers
                    headers = extract_headers_dict(http_headers)
                    path = headers.get(":path", "/")
                    method = headers.get(":method", "")
                    req_content_type = headers.get("content-type", "")
                    req_content_encoding = headers.get("content-encoding", "")
                    skip_scan = self._should_skip_path(path)

                    logger.info(
                        "ext_proc request_headers: method=%s path=%s content_type=%s skip=%s",
                        method,
                        path,
                        req_content_type,
                        skip_scan,
                    )

                    if skip_scan:
                        yield ext_proc_pb2.ProcessingResponse(
                            request_headers=ext_proc_pb2.HeadersResponse(
                                response=ext_proc_pb2.CommonResponse()
                            ),
                            mode_override=processing_mode_pb2.ProcessingMode(
                                request_body_mode=processing_mode_pb2.ProcessingMode.NONE,
                                response_header_mode=processing_mode_pb2.ProcessingMode.SKIP,
                                response_body_mode=processing_mode_pb2.ProcessingMode.NONE,
                            ),
                        )
                        continue

                    # Optional inspection of explicitly configured request headers
                    if self.settings.scan_headers:
                        header_texts = [
                            f"{name}: {headers[name]}"
                            for name in self.settings.scanned_headers
                            if name in headers and headers[name].strip()
                        ]
                        if header_texts:
                            verdict = await self.scanner.sanitize_user_prompt("\n".join(header_texts))
                            if verdict.action == "BLOCK":
                                status_code = (
                                    http_status_pb2.StatusCode.Forbidden
                                    if verdict.match_found
                                    else http_status_pb2.StatusCode.ServiceUnavailable
                                )
                                logger.warning(
                                    "ext_proc blocking request_headers: path=%s reason=%s",
                                    path,
                                    verdict.reason,
                                )
                                yield build_immediate_response(
                                    status_code=status_code,
                                    direction="request",
                                    reason=verdict.reason,
                                    matched_filters=verdict.matched_filters,
                                    message=self.settings.blocked_request_message,
                                )
                                return

                    remove_headers = ["accept-encoding"] if self.settings.strip_accept_encoding else []
                    has_request_body = not http_headers.end_of_stream and not is_binary_content_type(
                        req_content_type
                    )

                    yield ext_proc_pb2.ProcessingResponse(
                        request_headers=ext_proc_pb2.HeadersResponse(
                            response=ext_proc_pb2.CommonResponse(
                                header_mutation=build_header_mutation(
                                    set_headers={"x-model-armor-service": "scan-service"},
                                    remove_headers=remove_headers,
                                )
                            )
                        ),
                        mode_override=processing_mode_pb2.ProcessingMode(
                            request_body_mode=(
                                processing_mode_pb2.ProcessingMode.BUFFERED
                                if has_request_body
                                else processing_mode_pb2.ProcessingMode.NONE
                            ),
                            response_header_mode=processing_mode_pb2.ProcessingMode.SEND,
                            response_body_mode=processing_mode_pb2.ProcessingMode.BUFFERED,
                        ),
                    )

                # --- 2. REQUEST BODY ---
                elif req_type == "request_body":
                    body_bytes = request.request_body.body
                    if skip_scan or not body_bytes:
                        yield ext_proc_pb2.ProcessingResponse(
                            request_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse()
                            )
                        )
                        continue

                    if len(body_bytes) > self.settings.max_body_bytes:
                        reason = (
                            f"Request body size ({len(body_bytes)} bytes) exceeds "
                            f"MAX_BODY_BYTES ({self.settings.max_body_bytes})"
                        )
                        logger.warning("ext_proc %s", reason)
                        if not self.settings.fail_open:
                            yield build_immediate_response(
                                status_code=http_status_pb2.StatusCode.Forbidden,
                                direction="request",
                                reason=reason,
                                message=self.settings.blocked_request_message,
                            )
                            return
                        yield ext_proc_pb2.ProcessingResponse(
                            request_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse()
                            )
                        )
                        continue

                    parsed = parse_payload(body_bytes, req_content_type, req_content_encoding)
                    if parsed is None or not parsed.slots:
                        yield ext_proc_pb2.ProcessingResponse(
                            request_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse()
                            )
                        )
                        continue

                    verdicts = await asyncio.gather(
                        *(self.scanner.sanitize_user_prompt(slot.text) for slot in parsed.slots)
                    )
                    blocking = _first_verdict_by_action(verdicts, "BLOCK")
                    if blocking is not None:
                        status_code = (
                            http_status_pb2.StatusCode.Forbidden
                            if blocking.match_found
                            else http_status_pb2.StatusCode.ServiceUnavailable
                        )
                        logger.warning(
                            "ext_proc blocked request_body: path=%s filters=%s latency_ms=%.2f",
                            path,
                            blocking.matched_filters,
                            blocking.latency_ms,
                        )
                        yield build_immediate_response(
                            status_code=status_code,
                            direction="request",
                            reason=blocking.reason,
                            matched_filters=blocking.matched_filters,
                            message=self.settings.blocked_request_message,
                        )
                        return

                    redacted = False
                    all_filters: list[str] = []
                    for idx, verdict in enumerate(verdicts):
                        all_filters.extend(verdict.matched_filters)
                        if verdict.action == "REDACT":
                            if verdict.sdp_only_match and verdict.deidentified_text:
                                parsed.apply_replacement(idx, verdict.deidentified_text)
                                redacted = True
                            else:
                                # Non-SDP violation on request cannot be safely de-identified; block it.
                                logger.warning(
                                    "ext_proc request_body violation not eligible for SDP redaction; blocking: %s",
                                    verdict.matched_filters,
                                )
                                yield build_immediate_response(
                                    status_code=http_status_pb2.StatusCode.Forbidden,
                                    direction="request",
                                    reason=verdict.reason,
                                    matched_filters=verdict.matched_filters,
                                    message=self.settings.blocked_request_message,
                                )
                                return

                    if redacted:
                        mutated_bytes = parsed.serialize()
                        logger.info(
                            "ext_proc redacted request_body via SDP de-identification: path=%s filters=%s",
                            path,
                            sorted(set(all_filters)),
                        )
                        yield ext_proc_pb2.ProcessingResponse(
                            request_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse(
                                    header_mutation=build_header_mutation(
                                        set_headers={
                                            "x-model-armor-request-verdict": "REDACTED",
                                            "x-model-armor-request-filters": ",".join(
                                                sorted(set(all_filters))
                                            ),
                                        },
                                        remove_headers=["content-length"],
                                    ),
                                    body_mutation=ext_proc_pb2.BodyMutation(body=mutated_bytes),
                                )
                            )
                        )
                    else:
                        audit_match = _first_verdict_by_action(verdicts, "AUDIT")
                        verdict_hdr = "AUDIT_MATCH" if audit_match else "ALLOWED"
                        if audit_match:
                            logger.warning(
                                "ext_proc AUDIT mode allowed request_body match: path=%s filters=%s",
                                path,
                                sorted(set(all_filters)),
                            )
                        yield ext_proc_pb2.ProcessingResponse(
                            request_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse(
                                    header_mutation=build_header_mutation(
                                        set_headers={"x-model-armor-request-verdict": verdict_hdr}
                                    )
                                )
                            )
                        )

                # --- 3. RESPONSE HEADERS ---
                elif req_type == "response_headers":
                    http_headers = request.response_headers
                    headers = extract_headers_dict(http_headers)
                    resp_status = headers.get(":status", "")
                    resp_content_type = headers.get("content-type", "")
                    resp_content_encoding = headers.get("content-encoding", "")

                    logger.info(
                        "ext_proc response_headers: path=%s status=%s content_type=%s encoding=%s",
                        path,
                        resp_status,
                        resp_content_type,
                        resp_content_encoding,
                    )

                    skip_resp_body = (
                        skip_scan
                        or http_headers.end_of_stream
                        or resp_status in ("204", "304")
                        or is_binary_content_type(resp_content_type)
                    )

                    if skip_resp_body:
                        resp_mode = processing_mode_pb2.ProcessingMode.NONE
                    elif is_sse_content_type(resp_content_type):
                        resp_mode = processing_mode_pb2.ProcessingMode.STREAMED
                    else:
                        resp_mode = processing_mode_pb2.ProcessingMode.BUFFERED

                    yield ext_proc_pb2.ProcessingResponse(
                        response_headers=ext_proc_pb2.HeadersResponse(
                            response=ext_proc_pb2.CommonResponse(
                                header_mutation=build_header_mutation(
                                    set_headers={"x-model-armor-service": "scan-service"}
                                )
                            )
                        ),
                        mode_override=processing_mode_pb2.ProcessingMode(
                            response_body_mode=resp_mode,
                        ),
                    )

                # --- 4. RESPONSE BODY ---
                elif req_type == "response_body":
                    body_bytes = request.response_body.body
                    if skip_scan or not body_bytes:
                        yield ext_proc_pb2.ProcessingResponse(
                            response_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse()
                            )
                        )
                        continue

                    if len(body_bytes) > self.settings.max_body_bytes:
                        reason = (
                            f"Response body size ({len(body_bytes)} bytes) exceeds "
                            f"MAX_BODY_BYTES ({self.settings.max_body_bytes})"
                        )
                        logger.warning("ext_proc %s", reason)
                        if self.settings.fail_open:
                            response_chunks_sent += 1
                            yield ext_proc_pb2.ProcessingResponse(
                                response_body=ext_proc_pb2.BodyResponse(
                                    response=ext_proc_pb2.CommonResponse()
                                )
                            )
                            continue
                        if self.settings.action_on_response_match == "block" and response_chunks_sent == 0:
                            yield build_immediate_response(
                                status_code=http_status_pb2.StatusCode.Forbidden,
                                direction="response",
                                reason=reason,
                                message=self.settings.blocked_response_message,
                            )
                            return
                        response_chunks_sent += 1
                        yield ext_proc_pb2.ProcessingResponse(
                            response_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse(
                                    body_mutation=ext_proc_pb2.BodyMutation(
                                        body=self.settings.blocked_response_message.encode("utf-8")
                                    )
                                )
                            )
                        )
                        continue

                    parsed = parse_payload(body_bytes, resp_content_type, resp_content_encoding)
                    if parsed is None or not parsed.slots:
                        response_chunks_sent += 1
                        yield ext_proc_pb2.ProcessingResponse(
                            response_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse()
                            )
                        )
                        continue

                    verdicts = await asyncio.gather(
                        *(self.scanner.sanitize_model_response(slot.text) for slot in parsed.slots)
                    )

                    blocking = _first_verdict_by_action(verdicts, "BLOCK")
                    if blocking is not None and response_chunks_sent == 0:
                        status_code = (
                            http_status_pb2.StatusCode.Forbidden
                            if blocking.match_found
                            else http_status_pb2.StatusCode.ServiceUnavailable
                        )
                        logger.warning(
                            "ext_proc blocked response_body: path=%s filters=%s latency_ms=%.2f",
                            path,
                            blocking.matched_filters,
                            blocking.latency_ms,
                        )
                        yield build_immediate_response(
                            status_code=status_code,
                            direction="response",
                            reason=blocking.reason,
                            matched_filters=blocking.matched_filters,
                            message=self.settings.blocked_response_message,
                        )
                        return

                    redacted = False
                    all_filters: list[str] = []
                    for idx, verdict in enumerate(verdicts):
                        all_filters.extend(verdict.matched_filters)
                        if verdict.action in ("REDACT", "BLOCK"):
                            replacement = (
                                verdict.deidentified_text
                                if (verdict.sdp_only_match and verdict.deidentified_text)
                                else self.settings.blocked_response_message
                            )
                            parsed.apply_replacement(idx, replacement)
                            redacted = True

                    if redacted:
                        mutated_bytes = parsed.serialize()
                        logger.warning(
                            "ext_proc redacted response_body: path=%s filters=%s",
                            path,
                            sorted(set(all_filters)),
                        )
                        response_chunks_sent += 1
                        yield ext_proc_pb2.ProcessingResponse(
                            response_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse(
                                    header_mutation=build_header_mutation(
                                        set_headers={
                                            "x-model-armor-response-verdict": "REDACTED",
                                            "x-model-armor-response-filters": ",".join(
                                                sorted(set(all_filters))
                                            ),
                                        },
                                        remove_headers=["content-length"],
                                    ),
                                    body_mutation=ext_proc_pb2.BodyMutation(body=mutated_bytes),
                                )
                            )
                        )
                    else:
                        audit_match = _first_verdict_by_action(verdicts, "AUDIT")
                        if audit_match:
                            logger.warning(
                                "ext_proc AUDIT mode allowed response_body match: path=%s filters=%s",
                                path,
                                sorted(set(all_filters)),
                            )
                        response_chunks_sent += 1
                        yield ext_proc_pb2.ProcessingResponse(
                            response_body=ext_proc_pb2.BodyResponse(
                                response=ext_proc_pb2.CommonResponse()
                            )
                        )

                # --- 5. TRAILERS ---
                elif req_type == "request_trailers":
                    yield ext_proc_pb2.ProcessingResponse(
                        request_trailers=ext_proc_pb2.TrailersResponse()
                    )

                elif req_type == "response_trailers":
                    yield ext_proc_pb2.ProcessingResponse(
                        response_trailers=ext_proc_pb2.TrailersResponse()
                    )

                else:
                    logger.warning("ext_proc received unknown request type: %s", req_type)
                    yield ext_proc_pb2.ProcessingResponse(
                        request_headers=ext_proc_pb2.HeadersResponse(
                            response=ext_proc_pb2.CommonResponse()
                        )
                    )

        except Exception as exc:
            logger.exception("Unhandled error in ext_proc Process stream: %s", exc)
            if not self.settings.fail_open and response_chunks_sent == 0:
                yield build_immediate_response(
                    status_code=http_status_pb2.StatusCode.ServiceUnavailable,
                    direction="request",
                    reason=f"Internal scan-service error: {exc}",
                )


def _first_verdict_by_action(verdicts: list[ScanVerdict], action: str) -> Optional[ScanVerdict]:
    for v in verdicts:
        if v.action == action:
            return v
    return None
