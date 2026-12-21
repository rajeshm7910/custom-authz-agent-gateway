# Archived Gateway Iterations

This directory preserves earlier architectural prototypes superseded by the top-level **Regional ALB + GCP Model Armor `scan-service`** gateway:

- **`custom-authz-service/`**: Unified Envoy `ext_authz` + `ext_proc` gRPC service integrating with an external Apigee Policy Engine and regex-based prompt checks.
- **`global-authz-cloud-run/`**: Global External ALB + `custom-authz-service` + Cloud Run agent Terraform stack (`deploy.sh`, `cleanup.sh`, `terraform/`).
- **`two-tier-agent-runtime/`**: Two-Tier Consumer/Producer PSC gateway (Tier 1 Global ALB → PSC Service Attachment → Tier 2 Internal ALB → Vertex AI Agent Runtime).
- **`test-agent.sh`**: Legacy curl verification script for the Global Cloud Run and Agent Runtime stacks.

> **Note:** Scripts inside `archive/` were kept for reference; if you run them from here, adjust relative paths to `../demo-agent` and `../custom-authz-service` as needed.
