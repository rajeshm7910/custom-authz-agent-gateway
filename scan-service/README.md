# Model Armor Scan Service (`scan-service`)

`scan-service` is an async Python gRPC and Envoy `ext_proc` v3 **GCP Service Extensions (`LbTrafficExtension`)** processor that performs bidirectional **request (prompt)** and **response (model output)** sanitization using **Google Cloud Model Armor**.

---

## Architecture

```mermaid
flowchart LR
    Client["Client"] -->|"HTTPS"| ALB["GCP Application Load Balancer<br/>(Global or Regional)"]
    ALB <-->|"gRPC ext_proc v3<br/>REQ + RESP Headers/Body"| Scan["scan-service (Cloud Run, h2c)"]
    Scan -->|"sanitize_user_prompt<br/>sanitize_model_response"| MA["GCP Model Armor<br/>modelarmor.{region}.rep.googleapis.com"]
    ALB <-->|"HTTPS"| Agent["Backend AI Agent / LLM"]
```

### Capabilities

1. **Ingress Prompt Sanitization (`REQUEST_HEADERS` + `REQUEST_BODY`)**:
   - Calls Model Armor `sanitize_user_prompt` against a regional Model Armor template (prompt injection & jailbreak, RAI, malicious URIs, CSAM, SDP/PII).
   - Configurable enforcement via `ACTION_ON_REQUEST_MATCH`:
     - `block` *(default)*: Short-circuits with HTTP `403 Forbidden` JSON `ImmediateResponse`.
     - `redact`: Rewrites the request payload with Model Armor SDP de-identified text when only SDP matched; blocks non-SDP violations.
     - `audit`: Logs the match and allows traffic through with `x-model-armor-request-verdict: AUDIT_MATCH`.
2. **Egress Response Sanitization (`RESPONSE_HEADERS` + `RESPONSE_BODY`)**:
   - Calls Model Armor `sanitize_model_response` on outgoing agent/LLM responses.
   - Automatically selects `STREAMED` mode for `text/event-stream` (SSE) and `BUFFERED` mode for JSON/text responses, while skipping binary payloads and health endpoints.
   - Strips `Accept-Encoding` on ingress (configurable) and transparently handles gzipped bodies so responses can always be inspected.
   - Configurable enforcement via `ACTION_ON_RESPONSE_MATCH`:
     - `redact` *(default)*: Surgically replaces matched text fields inside JSON/SSE payloads using SDP de-identified text (when SDP-only) or `BLOCKED_RESPONSE_MESSAGE`, preserving valid JSON/SSE framing and avoiding mid-stream resets.
     - `block`: Returns HTTP `403 Forbidden` `ImmediateResponse` (falls back to in-place redaction if earlier streaming chunks were already flushed).
     - `audit`: Logs the match and passes the response through unchanged.
3. **Payload Format Awareness (`src/payload_codec.py`)**:
   - Extracts and surgically mutates text fields for ADK `/run` & `/run_sse`, Vertex AI Reasoning Engine / Gemini, OpenAI-compatible chat payloads, SSE streams, arbitrary JSON, and plain text.
4. **Direct gRPC API & Health Checks**:
   - Exposes `scan.ScanService` (`ScanPrompt` and `ScanResponse`) for direct CLI testing via `src/client.py`.
   - Exposes standard `grpc.health.v1.Health` for Cloud Run gRPC startup and liveness probes.

---

## Directory Structure

```text
scan-service/
├── protos/
│   ├── scan.proto                                          # Direct ScanService gRPC API
│   └── envoy/                                              # Wire-accurate Envoy ext_proc v3 protos
├── src/
│   ├── config.py                                           # Environment-driven Settings
│   ├── model_armor.py                                      # Async ModelArmorClient wrapper & verdict parser
│   ├── payload_codec.py                                    # ADK / Vertex / OpenAI / SSE / JSON text codec
│   ├── ext_proc.py                                         # Envoy ext_proc v3 bidirectional servicer
│   ├── server.py                                           # Async gRPC entrypoint + Health servicer
│   ├── client.py                                           # Direct gRPC test client
│   └── generated/                                          # Compiled protobuf stubs
├── tests/
│   └── test_service.py                                     # Unit test suite
├── compile_protos.py                                       # Proto compiler script
├── deploy.sh                                               # Standalone Cloud Run + Model Armor deploy
├── Dockerfile
├── pyproject.toml
└── requirements.txt
```

See [`../config/traffic-ext.yaml`](../config/traffic-ext.yaml) for the `LbTrafficExtension` manifest and [`../scripts/deploy.sh`](../scripts/deploy.sh) for full Regional ALB deployment.

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `PORT` | `8080` | gRPC listen port |
| `GCP_PROJECT_ID` / `GOOGLE_CLOUD_PROJECT` | *(required)* | GCP project hosting the Model Armor template |
| `MODEL_ARMOR_LOCATION` | `us-central1` | Regional Model Armor endpoint & template location |
| `MODEL_ARMOR_TEMPLATE_ID` | `scan-service-template` | Default template ID for both requests and responses |
| `MODEL_ARMOR_REQUEST_TEMPLATE_ID` | *(falls back to default)* | Optional dedicated template ID/name for user prompts |
| `MODEL_ARMOR_RESPONSE_TEMPLATE_ID` | *(falls back to default)* | Optional dedicated template ID/name for model responses |
| `MODEL_ARMOR_API_ENDPOINT` | `modelarmor.<location>.rep.googleapis.com` | Regional Model Armor endpoint override |
| `MODEL_ARMOR_TIMEOUT_SECONDS` | `1.8` | Per-call Model Armor timeout (kept below the `2.0s` LB extension timeout) |
| `ACTION_ON_REQUEST_MATCH` | `block` | `block`, `redact`, or `audit` |
| `ACTION_ON_RESPONSE_MATCH` | `redact` | `redact`, `block`, or `audit` |
| `FAIL_OPEN` | `false` | `false` = fail closed on Model Armor errors/timeouts; `true` = allow on error |
| `SCAN_HEADERS` | `false` | When `true`, also scans headers listed in `SCANNED_HEADERS` |
| `SCANNED_HEADERS` | `x-user-prompt,x-agent-prompt` | Comma-separated request headers scanned when `SCAN_HEADERS=true` |
| `SKIP_PATHS` | `/health,/healthz,/ready,/metrics` | Paths that bypass body inspection |
| `STRIP_ACCEPT_ENCODING` | `true` | Remove `Accept-Encoding` on ingress so upstream responses arrive uncompressed |
| `MAX_BODY_BYTES` | `1048576` | Max body size (bytes) inspected per message |

---

## Local Development & Testing

```bash
# 1. Compile protos
python3 compile_protos.py

# 2. Run unit tests (no GCP credentials required)
python3 -m pytest tests/test_service.py -v

# 3. Run locally against GCP Model Armor (requires ADC + roles/modelarmor.user)
export GCP_PROJECT_ID="$(gcloud config get-value project)"
export MODEL_ARMOR_LOCATION="us-central1"
export MODEL_ARMOR_TEMPLATE_ID="scan-service-template"
python3 src/server.py

# 4. Test directly with client.py
python3 src/client.py "What is the weather in Fremont?" --mode prompt --server localhost:8080
python3 src/client.py "Hello" --mode prompt --unsafe --server localhost:8080
python3 src/client.py "It is 72F and sunny." --mode response --server localhost:8080
python3 src/client.py "User record:" --mode response --unsafe --server localhost:8080
```

---

## Deploying to Cloud Run

```bash
chmod +x deploy.sh
./deploy.sh
```

The script enables `modelarmor.googleapis.com`, provisions a least-privilege `scan-service-sa` service account with `roles/modelarmor.user`, creates a default regional Model Armor template if it doesn't exist, builds the container image, and deploys `scan-service` to Cloud Run with `--use-http2`.
