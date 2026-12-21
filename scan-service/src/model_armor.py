"""Async Google Cloud Model Armor scanner for prompt and response sanitization."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from config import Settings

logger = logging.getLogger(__name__)


def _enum_name(val: Any) -> str:
    """Normalize protobuf enum, Python Enum, int, or string to an uppercase name."""
    if val is None:
        return ""
    if hasattr(val, "name"):
        return str(val.name).upper()
    return str(val).upper()


def _is_match_found(val: Any) -> bool:
    """Return True if a FilterMatchState value represents MATCH_FOUND."""
    if val is None:
        return False
    name = _enum_name(val)
    if name == "MATCH_FOUND":
        return True
    # Model Armor FilterMatchState enum: 0=UNSPECIFIED, 1=NO_MATCH_FOUND, 2=MATCH_FOUND
    if isinstance(val, int) and not isinstance(val, bool):
        return val == 2
    return False


def _is_invocation_success(val: Any) -> bool:
    """Return True if InvocationResult is SUCCESS (or unset in minimal mocks)."""
    if val is None:
        return True
    name = _enum_name(val)
    if name in ("SUCCESS", "INVOCATION_RESULT_UNSPECIFIED", ""):
        return True
    # Model Armor InvocationResult enum: 0=UNSPECIFIED, 1=SUCCESS, 2=PARTIAL, 3=FAILURE
    if isinstance(val, int) and not isinstance(val, bool):
        return val in (0, 1)
    return False


@dataclass
class ScanVerdict:
    """Structured result from evaluating text against GCP Model Armor."""

    direction: str  # "request" or "response"
    allowed: bool
    match_found: bool
    action: str  # "ALLOW", "REDACT", "BLOCK", "AUDIT"
    matched_filters: list[str] = field(default_factory=list)
    deidentified_text: Optional[str] = None
    sdp_only_match: bool = False
    template_name: str = ""
    invocation_result: str = "SUCCESS"
    reason: str = "Passed Model Armor sanitization."
    latency_ms: float = 0.0
    error: Optional[str] = None


class ModelArmorScanner:
    """
    Async wrapper around google.cloud.modelarmor_v1.ModelArmorAsyncClient.

    Supports both:
    - sanitize_user_prompt (ingress request path)
    - sanitize_model_response (egress response path)
    """

    def __init__(self, settings: Settings, client: Optional[Any] = None):
        self.settings = settings
        self._client = client
        self._client_lock = asyncio.Lock()

    async def _get_client(self) -> Any:
        if self._client is not None:
            return self._client

        async with self._client_lock:
            if self._client is not None:
                return self._client

            from google.api_core.client_options import ClientOptions
            from google.cloud import modelarmor_v1

            client_options = ClientOptions(api_endpoint=self.settings.api_endpoint)
            self._client = modelarmor_v1.ModelArmorAsyncClient(
                client_options=client_options,
            )
            logger.info(
                "Initialized ModelArmorAsyncClient for endpoint=%s",
                self.settings.api_endpoint,
            )
            return self._client

    async def close(self) -> None:
        """Close the underlying async gRPC channel if owned by this scanner."""
        if self._client is None:
            return
        transport = getattr(self._client, "transport", None)
        close_fn = getattr(transport, "close", None)
        if callable(close_fn):
            res = close_fn()
            if asyncio.iscoroutine(res):
                await res

    async def sanitize_user_prompt(
        self,
        text: str,
        template_name: Optional[str] = None,
    ) -> ScanVerdict:
        """Inspect and sanitize an incoming user prompt via Model Armor."""
        return await self._sanitize(
            direction="request",
            text=text,
            template_ref=template_name,
            default_template=self.settings.request_template_name,
            action_policy=self.settings.action_on_request_match,
        )

    async def sanitize_model_response(
        self,
        text: str,
        template_name: Optional[str] = None,
    ) -> ScanVerdict:
        """Inspect and sanitize an outgoing model/agent response via Model Armor."""
        return await self._sanitize(
            direction="response",
            text=text,
            template_ref=template_name,
            default_template=self.settings.response_template_name,
            action_policy=self.settings.action_on_response_match,
        )

    async def _sanitize(
        self,
        *,
        direction: str,
        text: str,
        template_ref: Optional[str],
        default_template: str,
        action_policy: str,
    ) -> ScanVerdict:
        if not text or not text.strip():
            return ScanVerdict(
                direction=direction,
                allowed=True,
                match_found=False,
                action="ALLOW",
                template_name=default_template,
                reason="Empty payload skipped.",
            )

        start = time.perf_counter()
        try:
            resolved_template = self.settings.resolve_template_name(
                template_ref, default_template
            )
            if not resolved_template or not resolved_template.startswith("projects/"):
                raise ValueError(
                    "Model Armor template resource name is not configured. "
                    "Set GCP_PROJECT_ID + MODEL_ARMOR_TEMPLATE_ID or MODEL_ARMOR_TEMPLATE_NAME."
                )

            client = await self._get_client()
            response = await asyncio.wait_for(
                self._call_api(client, direction, resolved_template, text),
                timeout=self.settings.timeout_seconds,
            )
            latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
            return self._evaluate_response(
                direction=direction,
                response=response,
                template_name=resolved_template,
                action_policy=action_policy,
                latency_ms=latency_ms,
            )
        except asyncio.TimeoutError:
            latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
            err = f"Model Armor {direction} sanitization timed out after {self.settings.timeout_seconds}s"
            logger.error("%s (latency_ms=%.2f)", err, latency_ms)
            return self._handle_error(direction, default_template, action_policy, err, latency_ms)
        except Exception as exc:
            latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
            err = f"Model Armor {direction} sanitization failed: {exc}"
            logger.exception("%s (latency_ms=%.2f)", err, latency_ms)
            return self._handle_error(direction, default_template, action_policy, err, latency_ms)

    async def _call_api(
        self,
        client: Any,
        direction: str,
        template_name: str,
        text: str,
    ) -> Any:
        try:
            from google.cloud import modelarmor_v1

            data_item = modelarmor_v1.DataItem(text=text)
            if direction == "request":
                req = modelarmor_v1.SanitizeUserPromptRequest(
                    name=template_name,
                    user_prompt_data=data_item,
                )
                return await client.sanitize_user_prompt(request=req)
            req = modelarmor_v1.SanitizeModelResponseRequest(
                name=template_name,
                model_response_data=data_item,
            )
            return await client.sanitize_model_response(request=req)
        except ImportError:
            # Allows unit tests with injected async mock clients to run without SDK installed.
            if direction == "request":
                req = {"name": template_name, "user_prompt_data": {"text": text}}
                return await client.sanitize_user_prompt(request=req)
            req = {"name": template_name, "model_response_data": {"text": text}}
            return await client.sanitize_model_response(request=req)

    def _evaluate_response(
        self,
        *,
        direction: str,
        response: Any,
        template_name: str,
        action_policy: str,
        latency_ms: float,
    ) -> ScanVerdict:
        result = getattr(response, "sanitization_result", None)
        if result is None:
            return self._handle_error(
                direction,
                template_name,
                action_policy,
                "Model Armor returned empty sanitization_result",
                latency_ms,
            )

        inv_state = getattr(result, "invocation_result", None)
        inv_name = _enum_name(inv_state) or "SUCCESS"
        match_found = _is_match_found(getattr(result, "filter_match_state", None))

        matched_filters, deidentified_text, sdp_matched, non_sdp_matched = (
            self._extract_filter_details(getattr(result, "filter_results", None) or {})
        )

        # If a specific filter matched even when overall state wasn't populated (e.g., partial), treat as match.
        if matched_filters and not match_found:
            match_found = True

        # Handle partial/failed Model Armor invocations when no match was detected.
        if not match_found and not _is_invocation_success(inv_state):
            err = f"Model Armor invocation returned non-success state: {inv_name}"
            logger.warning("%s (template=%s)", err, template_name)
            return self._handle_error(direction, template_name, action_policy, err, latency_ms)

        if not match_found:
            return ScanVerdict(
                direction=direction,
                allowed=True,
                match_found=False,
                action="ALLOW",
                template_name=template_name,
                invocation_result=inv_name,
                reason="Passed Model Armor sanitization.",
                latency_ms=latency_ms,
            )

        sdp_only_match = bool(sdp_matched and not non_sdp_matched)
        filters_desc = ", ".join(matched_filters) if matched_filters else "policy_match"
        reason = f"Model Armor {direction} violation matched: {filters_desc}"

        if action_policy == "audit":
            return ScanVerdict(
                direction=direction,
                allowed=True,
                match_found=True,
                action="AUDIT",
                matched_filters=matched_filters,
                deidentified_text=deidentified_text,
                sdp_only_match=sdp_only_match,
                template_name=template_name,
                invocation_result=inv_name,
                reason=reason,
                latency_ms=latency_ms,
            )

        if action_policy == "redact":
            return ScanVerdict(
                direction=direction,
                allowed=True,
                match_found=True,
                action="REDACT",
                matched_filters=matched_filters,
                deidentified_text=deidentified_text,
                sdp_only_match=sdp_only_match,
                template_name=template_name,
                invocation_result=inv_name,
                reason=reason,
                latency_ms=latency_ms,
            )

        return ScanVerdict(
            direction=direction,
            allowed=False,
            match_found=True,
            action="BLOCK",
            matched_filters=matched_filters,
            deidentified_text=deidentified_text,
            sdp_only_match=sdp_only_match,
            template_name=template_name,
            invocation_result=inv_name,
            reason=reason,
            latency_ms=latency_ms,
        )

    def _extract_filter_details(
        self,
        filter_results: Any,
    ) -> tuple[list[str], Optional[str], bool, bool]:
        """Parse Model Armor FilterResult map into filter names and optional SDP de-identified text."""
        matched: list[str] = []
        deidentified_text: Optional[str] = None
        sdp_matched = False
        non_sdp_matched = False

        items = filter_results.items() if hasattr(filter_results, "items") else []
        for key, filter_result in items:
            if filter_result is None:
                continue

            if key == "pi_and_jailbreak":
                sub = getattr(filter_result, "pi_and_jailbreak_filter_result", None)
                if sub and _is_match_found(getattr(sub, "match_state", None)):
                    matched.append("pi_and_jailbreak")
                    non_sdp_matched = True

            elif key == "rai":
                sub = getattr(filter_result, "rai_filter_result", None)
                if sub and _is_match_found(getattr(sub, "match_state", None)):
                    non_sdp_matched = True
                    type_results = getattr(sub, "rai_filter_type_results", None) or {}
                    rai_cats = [
                        cat
                        for cat, cat_res in (
                            type_results.items() if hasattr(type_results, "items") else []
                        )
                        if _is_match_found(getattr(cat_res, "match_state", None))
                    ]
                    if rai_cats:
                        matched.extend(f"rai:{c}" for c in sorted(rai_cats))
                    else:
                        matched.append("rai")

            elif key == "malicious_uris":
                sub = getattr(filter_result, "malicious_uri_filter_result", None)
                if sub and _is_match_found(getattr(sub, "match_state", None)):
                    matched.append("malicious_uris")
                    non_sdp_matched = True

            elif key == "csam":
                sub = getattr(filter_result, "csam_filter_filter_result", None) or getattr(
                    filter_result, "csam_filter_result", None
                )
                if sub and _is_match_found(getattr(sub, "match_state", None)):
                    matched.append("csam")
                    non_sdp_matched = True

            elif key == "sdp":
                sub = getattr(filter_result, "sdp_filter_result", None)
                if not sub:
                    continue

                inspect_res = getattr(sub, "inspect_result", None)
                deid_res = getattr(sub, "deidentify_result", None)

                info_types: list[str] = []
                if inspect_res and _is_match_found(getattr(inspect_res, "match_state", None)):
                    sdp_matched = True
                    for finding in getattr(inspect_res, "findings", None) or []:
                        info_type = getattr(finding, "info_type", None)
                        if info_type:
                            info_types.append(str(info_type))

                if deid_res and _is_match_found(getattr(deid_res, "match_state", None)):
                    sdp_matched = True
                    for info_type in getattr(deid_res, "info_types", None) or []:
                        if info_type:
                            info_types.append(str(info_type))
                    data_obj = getattr(deid_res, "data", None)
                    text_val = getattr(data_obj, "text", None) if data_obj is not None else None
                    if text_val:
                        deidentified_text = str(text_val)

                if sdp_matched:
                    unique_types = sorted(set(info_types))
                    if unique_types:
                        matched.extend(f"sdp:{t}" for t in unique_types)
                    else:
                        matched.append("sdp")

            else:
                # Generic fallback for any newer Model Armor filter types (e.g., virus_scan)
                for attr_name in dir(filter_result):
                    if attr_name.endswith("_result"):
                        sub = getattr(filter_result, attr_name, None)
                        if sub and _is_match_found(getattr(sub, "match_state", None)):
                            matched.append(str(key))
                            non_sdp_matched = True
                            break

        return matched, deidentified_text, sdp_matched, non_sdp_matched

    def _handle_error(
        self,
        direction: str,
        template_name: str,
        action_policy: str,
        error_msg: str,
        latency_ms: float,
    ) -> ScanVerdict:
        if self.settings.fail_open:
            return ScanVerdict(
                direction=direction,
                allowed=True,
                match_found=False,
                action="ALLOW",
                template_name=template_name,
                invocation_result="FAILURE",
                reason=f"FAIL_OPEN allowed traffic despite error: {error_msg}",
                latency_ms=latency_ms,
                error=error_msg,
            )

        if direction == "response" and action_policy == "redact":
            return ScanVerdict(
                direction=direction,
                allowed=False,
                match_found=False,
                action="REDACT",
                template_name=template_name,
                invocation_result="FAILURE",
                reason=f"FAIL_CLOSED redacted response due to scanner error: {error_msg}",
                latency_ms=latency_ms,
                error=error_msg,
            )

        return ScanVerdict(
            direction=direction,
            allowed=False,
            match_found=False,
            action="BLOCK",
            template_name=template_name,
            invocation_result="FAILURE",
            reason=f"FAIL_CLOSED blocked {direction} due to scanner error: {error_msg}",
            latency_ms=latency_ms,
            error=error_msg,
        )
