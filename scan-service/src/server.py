"""Async gRPC server for scan-service (ScanService + Envoy ext_proc + gRPC Health)."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Optional

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

# Ensure src and generated directories are importable when executed directly
SRC_DIR = Path(__file__).parent.resolve()
GENERATED_DIR = SRC_DIR / "generated"
for p in (str(SRC_DIR), str(GENERATED_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from generated import scan_pb2, scan_pb2_grpc
import envoy.service.ext_proc.v3.external_processor_pb2_grpc as ext_proc_pb2_grpc

from config import Settings
from ext_proc import ModelArmorExternalProcessor
from model_armor import ModelArmorScanner, ScanVerdict

logger = logging.getLogger(__name__)


class ScanServiceServicer(scan_pb2_grpc.ScanServiceServicer):
    """
    Direct gRPC API for testing and programmatic prompt/response Model Armor sanitization.
    """

    def __init__(self, scanner: ModelArmorScanner, settings: Settings):
        self.scanner = scanner
        self.settings = settings

    async def ScanPrompt(self, request: scan_pb2.ScanRequest, context) -> scan_pb2.ScanReply:
        verdict = await self.scanner.sanitize_user_prompt(
            request.text,
            template_name=request.template_name or None,
        )
        return await self._to_reply(
            verdict=verdict,
            original_text=request.text,
            blocked_placeholder=self.settings.blocked_request_message,
            context=context,
        )

    async def ScanResponse(self, request: scan_pb2.ScanRequest, context) -> scan_pb2.ScanReply:
        verdict = await self.scanner.sanitize_model_response(
            request.text,
            template_name=request.template_name or None,
        )
        return await self._to_reply(
            verdict=verdict,
            original_text=request.text,
            blocked_placeholder=self.settings.blocked_response_message,
            context=context,
        )

    async def _to_reply(
        self,
        *,
        verdict: ScanVerdict,
        original_text: str,
        blocked_placeholder: str,
        context,
    ) -> scan_pb2.ScanReply:
        metadata = [
            ("x-service-name", "scan-service"),
            ("x-model-armor-direction", verdict.direction),
            ("x-model-armor-action", verdict.action),
            ("x-model-armor-verdict", "MATCH_FOUND" if verdict.match_found else "NO_MATCH_FOUND"),
        ]
        if verdict.matched_filters:
            metadata.append(("x-model-armor-filters", ",".join(verdict.matched_filters)))

        if context is not None and hasattr(context, "send_initial_metadata"):
            await context.send_initial_metadata(tuple(metadata))

        if verdict.action == "BLOCK":
            sanitized_text = ""
        elif verdict.action == "REDACT":
            sanitized_text = (
                verdict.deidentified_text
                if (verdict.sdp_only_match and verdict.deidentified_text)
                else blocked_placeholder
            )
        else:
            sanitized_text = original_text

        return scan_pb2.ScanReply(
            allowed=verdict.allowed,
            match_found=verdict.match_found,
            action=verdict.action,
            sanitized_text=sanitized_text,
            matched_filters=verdict.matched_filters,
            reason=verdict.reason,
            template_name=verdict.template_name,
            latency_ms=verdict.latency_ms,
        )


async def serve(settings: Optional[Settings] = None) -> None:
    cfg = settings or Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    scanner = ModelArmorScanner(cfg)
    server = grpc.aio.server()

    scan_pb2_grpc.add_ScanServiceServicer_to_server(
        ScanServiceServicer(scanner=scanner, settings=cfg), server
    )
    ext_proc_pb2_grpc.add_ExternalProcessorServicer_to_server(
        ModelArmorExternalProcessor(scanner=scanner, settings=cfg), server
    )

    health_servicer = health.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    health_servicer.set("", health_pb2.HealthCheckResponse.SERVING)
    health_servicer.set("scan.ScanService", health_pb2.HealthCheckResponse.SERVING)
    health_servicer.set(
        "envoy.service.ext_proc.v3.ExternalProcessor",
        health_pb2.HealthCheckResponse.SERVING,
    )

    server_address = f"[::]:{cfg.port}"
    server.add_insecure_port(server_address)

    logger.info(
        "Starting scan-service on %s (endpoint=%s, request_template=%s, response_template=%s, "
        "request_action=%s, response_action=%s, fail_open=%s)",
        server_address,
        cfg.api_endpoint,
        cfg.request_template_name or "<unset>",
        cfg.response_template_name or "<unset>",
        cfg.action_on_request_match,
        cfg.action_on_response_match,
        cfg.fail_open,
    )

    await server.start()

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _handle_stop() -> None:
        logger.info("Shutdown signal received. Stopping scan-service gracefully...")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_stop)
        except NotImplementedError:
            pass

    await stop_event.wait()
    await server.stop(grace=5.0)
    await scanner.close()
    logger.info("scan-service stopped cleanly.")


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
