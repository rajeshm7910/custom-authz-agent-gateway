"""Configuration for scan-service (GCP Model Armor + Envoy ext_proc)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

VALID_ACTIONS = {"block", "redact", "audit"}


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _parse_csv(value: Optional[str], default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    return items


def _parse_action(value: Optional[str], default: str) -> str:
    action = (value or default).strip().lower()
    if action not in VALID_ACTIONS:
        raise ValueError(f"Invalid action '{action}'. Must be one of: {sorted(VALID_ACTIONS)}")
    return action


@dataclass(frozen=True)
class Settings:
    """Runtime settings loaded from environment variables."""

    port: int = 8080
    project_id: str = ""
    location: str = "us-central1"
    template_id: str = "scan-service-template"
    request_template_name: str = ""
    response_template_name: str = ""
    api_endpoint: str = ""
    timeout_seconds: float = 1.8
    fail_open: bool = False

    # Enforcement actions on Model Armor MATCH_FOUND:
    # - "block": return HTTP 403 ImmediateResponse (or error verdict)
    # - "redact": replace with SDP de-identified text (if SDP-only) or safe redaction message
    # - "audit": log violation and allow traffic through unchanged
    action_on_request_match: str = "block"
    action_on_response_match: str = "redact"

    blocked_request_message: str = "Request blocked by Model Armor security policy."
    blocked_response_message: str = "Response blocked by Model Armor security policy."

    # Optional scanning of specific request headers (e.g., custom prompt headers)
    scan_headers: bool = False
    scanned_headers: tuple[str, ...] = ("x-user-prompt", "x-agent-prompt")

    # Paths that bypass Model Armor body scanning
    skip_paths: tuple[str, ...] = ("/health", "/healthz", "/ready", "/metrics")

    # Strip Accept-Encoding on ingress so upstream responses arrive uncompressed for inspection
    strip_accept_encoding: bool = True

    # Maximum body payload size (bytes) inspected per message
    max_body_bytes: int = 1_048_576

    log_level: str = "INFO"

    def resolve_template_name(self, template_ref: Optional[str], default_template: str) -> str:
        """Resolve a template ID or full Model Armor template resource name."""
        ref = (template_ref or "").strip()
        if not ref:
            return default_template
        if ref.startswith("projects/"):
            return ref
        if not self.project_id:
            raise ValueError(
                "GCP_PROJECT_ID (or GOOGLE_CLOUD_PROJECT) must be set when using a short template ID."
            )
        return f"projects/{self.project_id}/locations/{self.location}/templates/{ref}"

    @classmethod
    def from_env(cls) -> "Settings":
        project_id = (
            os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or ""
        ).strip()
        location = (os.getenv("MODEL_ARMOR_LOCATION") or "us-central1").strip()
        template_id = (os.getenv("MODEL_ARMOR_TEMPLATE_ID") or "scan-service-template").strip()

        def _build_full_name(explicit_name: Optional[str], explicit_id: Optional[str], fallback: str) -> str:
            if explicit_name and explicit_name.strip():
                return explicit_name.strip()
            tid = (explicit_id or "").strip()
            if tid:
                if tid.startswith("projects/"):
                    return tid
                return f"projects/{project_id}/locations/{location}/templates/{tid}" if project_id else tid
            return fallback

        default_template = _build_full_name(
            os.getenv("MODEL_ARMOR_TEMPLATE_NAME"),
            template_id,
            "",
        )
        request_template = _build_full_name(
            os.getenv("MODEL_ARMOR_REQUEST_TEMPLATE_NAME"),
            os.getenv("MODEL_ARMOR_REQUEST_TEMPLATE_ID"),
            default_template,
        )
        response_template = _build_full_name(
            os.getenv("MODEL_ARMOR_RESPONSE_TEMPLATE_NAME"),
            os.getenv("MODEL_ARMOR_RESPONSE_TEMPLATE_ID"),
            default_template,
        )

        api_endpoint = (
            os.getenv("MODEL_ARMOR_API_ENDPOINT")
            or f"modelarmor.{location}.rep.googleapis.com"
        ).strip()

        return cls(
            port=int(os.getenv("PORT", "8080")),
            project_id=project_id,
            location=location,
            template_id=template_id,
            request_template_name=request_template,
            response_template_name=response_template,
            api_endpoint=api_endpoint,
            timeout_seconds=float(os.getenv("MODEL_ARMOR_TIMEOUT_SECONDS", "1.8")),
            fail_open=_parse_bool(os.getenv("FAIL_OPEN"), default=False),
            action_on_request_match=_parse_action(os.getenv("ACTION_ON_REQUEST_MATCH"), "block"),
            action_on_response_match=_parse_action(os.getenv("ACTION_ON_RESPONSE_MATCH"), "redact"),
            blocked_request_message=os.getenv(
                "BLOCKED_REQUEST_MESSAGE",
                "Request blocked by Model Armor security policy.",
            ),
            blocked_response_message=os.getenv(
                "BLOCKED_RESPONSE_MESSAGE",
                "Response blocked by Model Armor security policy.",
            ),
            scan_headers=_parse_bool(os.getenv("SCAN_HEADERS"), default=False),
            scanned_headers=tuple(
                h.lower()
                for h in _parse_csv(
                    os.getenv("SCANNED_HEADERS"),
                    ("x-user-prompt", "x-agent-prompt"),
                )
            ),
            skip_paths=_parse_csv(
                os.getenv("SKIP_PATHS"),
                ("/health", "/healthz", "/ready", "/metrics"),
            ),
            strip_accept_encoding=_parse_bool(os.getenv("STRIP_ACCEPT_ENCODING"), default=True),
            max_body_bytes=int(os.getenv("MAX_BODY_BYTES", str(1_048_576))),
            log_level=(os.getenv("LOG_LEVEL") or "INFO").strip().upper(),
        )
