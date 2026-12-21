#!/bin/bash
# ==============================================================================
# scripts/deploy.sh
#
# Creates a GCP Regional External Application Load Balancer (EXTERNAL_MANAGED)
# frontending the Demo Agent on Cloud Run, and attaches the GCP Model Armor
# scan-service as a bidirectional Service Extension (LB Traffic Extension)
# using ONLY gcloud commands.
#
# Usage:
#   ./scripts/deploy.sh [LB_NAME] [REGION] [NETWORK] [MODEL_ARMOR_TEMPLATE_ID]
#
# Examples:
#   ./scripts/deploy.sh
#   ./scripts/deploy.sh my-agent-lb
#   ./scripts/deploy.sh my-agent-lb us-central1 default scan-service-template
# ==============================================================================

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# ------------------------------------------------------------------------------
# 1. Inputs & Default Configurations
# ------------------------------------------------------------------------------
LB_NAME="${1:-custom-agent-regional-lb}"
REGION="${2:-us-central1}"
NETWORK="${3:-default}"
MODEL_ARMOR_TEMPLATE_ID="${4:-scan-service-template}"

PROJECT_ID=$(gcloud config get-value project 2>/dev/null || echo "")
if [ -z "$PROJECT_ID" ]; then
  echo "Error: No active GCP project configured. Run 'gcloud config set project <PROJECT_ID>'."
  exit 1
fi

AGENT_SERVICE_NAME="custom-authz-demo-agent"
AGENT_IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/gateway-docker/${AGENT_SERVICE_NAME}:latest"

SCAN_SERVICE_NAME="scan-service"
SCAN_IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/gateway-docker/${SCAN_SERVICE_NAME}:latest"
SCAN_SA_NAME="${SCAN_SERVICE_NAME}-sa"
SCAN_SA_EMAIL="${SCAN_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
MODEL_ARMOR_ENDPOINT="https://modelarmor.${REGION}.rep.googleapis.com/"

TEMP_DIR=$(mktemp -d)
trap 'rm -rf "$TEMP_DIR"' EXIT

echo "=============================================================================="
echo " Starting Regional Load Balancer + Model Armor Scan Service Setup via gcloud"
echo "=============================================================================="
echo " Project ID              : $PROJECT_ID"
echo " Region                  : $REGION"
echo " Network                 : $NETWORK"
echo " Load Balancer Name      : $LB_NAME"
echo " Agent Service Name      : $AGENT_SERVICE_NAME"
echo " Scan Service Name       : $SCAN_SERVICE_NAME"
echo " Model Armor Template ID : $MODEL_ARMOR_TEMPLATE_ID"
echo "=============================================================================="

# ------------------------------------------------------------------------------
# 2. Verify / Deploy Agent on Cloud Run
# ------------------------------------------------------------------------------
echo -e "\n[Step 1/9] Verifying Agent Service in Cloud Run ($AGENT_SERVICE_NAME)..."
AGENT_READY_REV=$(gcloud run services describe "$AGENT_SERVICE_NAME" --region "$REGION" --project "$PROJECT_ID" --format='value(status.latestReadyRevisionName)' 2>/dev/null || echo "")
if [ -z "$AGENT_READY_REV" ]; then
  echo "--> Agent service '$AGENT_SERVICE_NAME' not found or has no ready revision in $REGION. Deploying to Cloud Run..."

  if [ -d "${REPO_ROOT}/demo-agent" ]; then
    echo "--> Building Agent container image via Cloud Build..."
    gcloud builds submit --tag "$AGENT_IMAGE_URI" "${REPO_ROOT}/demo-agent/" --project "$PROJECT_ID"
  else
    echo "Error: Directory '${REPO_ROOT}/demo-agent' not found to build image."
    exit 1
  fi

  echo "--> Deploying '$AGENT_SERVICE_NAME' to Cloud Run..."
  gcloud run deploy "$AGENT_SERVICE_NAME" \
    --image "$AGENT_IMAGE_URI" \
    --platform managed \
    --region "$REGION" \
    --no-allow-unauthenticated \
    --memory 2Gi \
    --cpu 2 \
    --port 8080 \
    --set-env-vars "GOOGLE_GENAI_USE_VERTEXAI=true,GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=${REGION}" \
    --project "$PROJECT_ID"
else
  echo "--> Agent service '$AGENT_SERVICE_NAME' is already deployed."
fi

# ------------------------------------------------------------------------------
# 3. Provision Model Armor Template & Dedicated Scan Service Account
# ------------------------------------------------------------------------------
echo -e "\n[Step 2/9] Verifying Model Armor API, IAM, and Template ($MODEL_ARMOR_TEMPLATE_ID)..."
gcloud services enable modelarmor.googleapis.com --project "$PROJECT_ID"

if ! gcloud iam service-accounts describe "$SCAN_SA_EMAIL" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating service account '$SCAN_SA_EMAIL'..."
  gcloud iam service-accounts create "$SCAN_SA_NAME" \
    --display-name="Model Armor Scan Service Account" \
    --project "$PROJECT_ID"
fi

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${SCAN_SA_EMAIL}" \
  --role="roles/modelarmor.user" \
  --condition=None >/dev/null

if ! CLOUDSDK_API_ENDPOINT_OVERRIDES_MODELARMOR="$MODEL_ARMOR_ENDPOINT" \
  gcloud model-armor templates describe "$MODEL_ARMOR_TEMPLATE_ID" \
    --location="$REGION" \
    --project="$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating regional Model Armor template '$MODEL_ARMOR_TEMPLATE_ID' in '$REGION'..."
  CLOUDSDK_API_ENDPOINT_OVERRIDES_MODELARMOR="$MODEL_ARMOR_ENDPOINT" \
  gcloud model-armor templates create "$MODEL_ARMOR_TEMPLATE_ID" \
    --location="$REGION" \
    --project="$PROJECT_ID" \
    --pi-and-jailbreak-filter-settings-enforcement=enabled \
    --pi-and-jailbreak-filter-settings-confidence-level=medium-and-above \
    --malicious-uri-filter-settings-enforcement=enabled \
    --basic-config-filter-enforcement=enabled \
    --rai-settings-filters='[{"filterType":"HATE_SPEECH","confidenceLevel":"MEDIUM_AND_ABOVE"},{"filterType":"HARASSMENT","confidenceLevel":"MEDIUM_AND_ABOVE"},{"filterType":"DANGEROUS","confidenceLevel":"MEDIUM_AND_ABOVE"},{"filterType":"SEXUALLY_EXPLICIT","confidenceLevel":"MEDIUM_AND_ABOVE"}]'
else
  echo "--> Model Armor template '$MODEL_ARMOR_TEMPLATE_ID' already exists."
fi

# ------------------------------------------------------------------------------
# 4. Verify / Deploy Model Armor Scan Service on Cloud Run
# ------------------------------------------------------------------------------
echo -e "\n[Step 3/9] Verifying Model Armor Scan Service in Cloud Run ($SCAN_SERVICE_NAME)..."
SCAN_READY_REV=$(gcloud run services describe "$SCAN_SERVICE_NAME" --region "$REGION" --project "$PROJECT_ID" --format='value(status.latestReadyRevisionName)' 2>/dev/null || echo "")
if [ -z "$SCAN_READY_REV" ]; then
  echo "--> Scan service '$SCAN_SERVICE_NAME' not found or has no ready revision in $REGION. Deploying to Cloud Run..."

  if [ -d "${REPO_ROOT}/scan-service" ]; then
    echo "--> Building scan-service container image via Cloud Build..."
    gcloud builds submit --tag "$SCAN_IMAGE_URI" "${REPO_ROOT}/scan-service/" --project "$PROJECT_ID"
  else
    echo "Error: Directory '${REPO_ROOT}/scan-service' not found to build image."
    exit 1
  fi

  echo "--> Deploying '$SCAN_SERVICE_NAME' to Cloud Run (HTTP/2 enabled)..."
  gcloud run deploy "$SCAN_SERVICE_NAME" \
    --image "$SCAN_IMAGE_URI" \
    --platform managed \
    --region "$REGION" \
    --service-account "$SCAN_SA_EMAIL" \
    --use-http2 \
    --no-invoker-iam-check \
    --memory 1Gi \
    --cpu 1 \
    --port 8080 \
    --set-env-vars "GCP_PROJECT_ID=${PROJECT_ID},MODEL_ARMOR_LOCATION=${REGION},MODEL_ARMOR_TEMPLATE_ID=${MODEL_ARMOR_TEMPLATE_ID},ACTION_ON_REQUEST_MATCH=block,ACTION_ON_RESPONSE_MATCH=redact,FAIL_OPEN=false" \
    --project "$PROJECT_ID"
else
  echo "--> Scan service '$SCAN_SERVICE_NAME' is already deployed."
fi

SCAN_URL=$(gcloud run services describe "$SCAN_SERVICE_NAME" --region "$REGION" --project "$PROJECT_ID" --format='value(status.url)')
SCAN_HOST=$(echo "$SCAN_URL" | sed -e 's|^https://||' -e 's|/$||')
echo "--> Scan Service Authority/Host: $SCAN_HOST"

# ------------------------------------------------------------------------------
# 5. Configure Regional Proxy-Only Subnet (Required for Regional Envoy ALB)
# ------------------------------------------------------------------------------
echo -e "\n[Step 4/9] Checking for Regional Proxy-Only Subnet in region '$REGION'..."
EXISTING_PROXY_SUBNET=$(gcloud compute networks subnets list \
  --filter="region:($REGION) AND purpose:(REGIONAL_MANAGED_PROXY) AND network:($NETWORK)" \
  --format='value(name)' --project "$PROJECT_ID" 2>/dev/null || echo "")

if [ -z "$EXISTING_PROXY_SUBNET" ]; then
  PROXY_SUBNET_NAME="${LB_NAME}-proxy-subnet"
  echo "--> Creating Regional Proxy-Only Subnet '$PROXY_SUBNET_NAME'..."

  SUBNET_CREATED=false
  for CIDR_CANDIDATE in "10.0.0.0/23" "10.1.0.0/23" "172.16.0.0/23" "192.168.100.0/23"; do
    if gcloud compute networks subnets create "$PROXY_SUBNET_NAME" \
        --purpose=REGIONAL_MANAGED_PROXY \
        --role=ACTIVE \
        --region="$REGION" \
        --network="$NETWORK" \
        --range="$CIDR_CANDIDATE" \
        --project="$PROJECT_ID" 2>/dev/null; then
      echo "--> Successfully created Regional Proxy-Only Subnet with CIDR $CIDR_CANDIDATE"
      SUBNET_CREATED=true
      break
    fi
  done

  if [ "$SUBNET_CREATED" = false ]; then
    echo "Error: Failed to create Regional Proxy-Only Subnet with standard non-overlapping CIDR blocks."
    exit 1
  fi
else
  echo "--> Found existing Regional Proxy-Only Subnet: $EXISTING_PROXY_SUBNET"
fi

# ------------------------------------------------------------------------------
# 6. Create Serverless NEGs
# ------------------------------------------------------------------------------
echo -e "\n[Step 5/9] Configuring Serverless Network Endpoint Groups (NEGs)..."
AGENT_NEG_NAME="${LB_NAME}-agent-neg"
if ! gcloud compute network-endpoint-groups describe "$AGENT_NEG_NAME" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating Serverless NEG for Agent: $AGENT_NEG_NAME"
  gcloud compute network-endpoint-groups create "$AGENT_NEG_NAME" \
    --region="$REGION" \
    --network-endpoint-type=serverless \
    --cloud-run-service="$AGENT_SERVICE_NAME" \
    --project="$PROJECT_ID"
else
  echo "--> Serverless NEG '$AGENT_NEG_NAME' already exists."
fi

SCAN_NEG_NAME="${LB_NAME}-scan-neg"
if ! gcloud compute network-endpoint-groups describe "$SCAN_NEG_NAME" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating Serverless NEG for Scan Service: $SCAN_NEG_NAME"
  gcloud compute network-endpoint-groups create "$SCAN_NEG_NAME" \
    --region="$REGION" \
    --network-endpoint-type=serverless \
    --cloud-run-service="$SCAN_SERVICE_NAME" \
    --project="$PROJECT_ID"
else
  echo "--> Serverless NEG '$SCAN_NEG_NAME' already exists."
fi

# ------------------------------------------------------------------------------
# 7. Create Regional Backend Services
# ------------------------------------------------------------------------------
echo -e "\n[Step 6/9] Configuring Regional Backend Services..."
AGENT_BACKEND_NAME="${LB_NAME}-agent-backend"
if ! gcloud compute backend-services describe "$AGENT_BACKEND_NAME" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating Agent Regional Backend Service: $AGENT_BACKEND_NAME"
  gcloud compute backend-services create "$AGENT_BACKEND_NAME" \
    --region="$REGION" \
    --load-balancing-scheme=EXTERNAL_MANAGED \
    --protocol=HTTPS \
    --project="$PROJECT_ID"

  echo "--> Attaching Agent NEG to Backend Service..."
  gcloud compute backend-services add-backend "$AGENT_BACKEND_NAME" \
    --region="$REGION" \
    --network-endpoint-group="$AGENT_NEG_NAME" \
    --network-endpoint-group-region="$REGION" \
    --project="$PROJECT_ID"
else
  echo "--> Agent Regional Backend Service '$AGENT_BACKEND_NAME' already exists."
fi

SCAN_BACKEND_NAME="${LB_NAME}-scan-backend"
if ! gcloud compute backend-services describe "$SCAN_BACKEND_NAME" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating Scan Service Regional Backend Service (HTTP2/gRPC): $SCAN_BACKEND_NAME"
  gcloud compute backend-services create "$SCAN_BACKEND_NAME" \
    --region="$REGION" \
    --load-balancing-scheme=EXTERNAL_MANAGED \
    --protocol=HTTP2 \
    --project="$PROJECT_ID"

  echo "--> Attaching Scan NEG to Backend Service..."
  gcloud compute backend-services add-backend "$SCAN_BACKEND_NAME" \
    --region="$REGION" \
    --network-endpoint-group="$SCAN_NEG_NAME" \
    --network-endpoint-group-region="$REGION" \
    --project="$PROJECT_ID"
else
  echo "--> Scan Service Regional Backend Service '$SCAN_BACKEND_NAME' already exists."
fi

# ------------------------------------------------------------------------------
# 8. Create Regional Static IP, SSL Certificate, URL Map, Proxy & Forwarding Rule
# ------------------------------------------------------------------------------
echo -e "\n[Step 7/9] Creating Regional Load Balancer Frontend components..."

IP_NAME="${LB_NAME}-ip"
if ! gcloud compute addresses describe "$IP_NAME" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Reserving Regional Static IP Address: $IP_NAME"
  gcloud compute addresses create "$IP_NAME" \
    --region="$REGION" \
    --project="$PROJECT_ID"
else
  echo "--> Regional Static IP '$IP_NAME' already exists."
fi
LB_IP=$(gcloud compute addresses describe "$IP_NAME" --region "$REGION" --project "$PROJECT_ID" --format='value(address)')

SSL_CERT_NAME="${LB_NAME}-ssl-cert"
if ! gcloud compute ssl-certificates describe "$SSL_CERT_NAME" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Generating self-signed SSL Certificate for $LB_NAME..."
  CERT_KEY="$TEMP_DIR/key.pem"
  CERT_FILE="$TEMP_DIR/cert.pem"
  openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
    -keyout "$CERT_KEY" \
    -out "$CERT_FILE" \
    -subj "/CN=${LB_NAME}.example.com"

  echo "--> Uploading Regional SSL Certificate resource '$SSL_CERT_NAME'..."
  gcloud compute ssl-certificates create "$SSL_CERT_NAME" \
    --certificate="$CERT_FILE" \
    --private-key="$CERT_KEY" \
    --region="$REGION" \
    --project="$PROJECT_ID"
else
  echo "--> Regional SSL Certificate '$SSL_CERT_NAME' already exists."
fi

URL_MAP_NAME="${LB_NAME}-url-map"
if ! gcloud compute url-maps describe "$URL_MAP_NAME" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating Regional URL Map: $URL_MAP_NAME"
  gcloud compute url-maps create "$URL_MAP_NAME" \
    --region="$REGION" \
    --default-service="$AGENT_BACKEND_NAME" \
    --project="$PROJECT_ID"
else
  echo "--> Regional URL Map '$URL_MAP_NAME' already exists."
fi

TARGET_PROXY_NAME="${LB_NAME}-https-proxy"
if ! gcloud compute target-https-proxies describe "$TARGET_PROXY_NAME" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating Regional Target HTTPS Proxy: $TARGET_PROXY_NAME"
  gcloud compute target-https-proxies create "$TARGET_PROXY_NAME" \
    --region="$REGION" \
    --url-map="$URL_MAP_NAME" \
    --ssl-certificates="$SSL_CERT_NAME" \
    --project="$PROJECT_ID"
else
  echo "--> Regional Target HTTPS Proxy '$TARGET_PROXY_NAME' already exists."
fi

FWD_RULE_NAME="${LB_NAME}-fwd-rule"
if ! gcloud compute forwarding-rules describe "$FWD_RULE_NAME" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating Regional Forwarding Rule: $FWD_RULE_NAME"
  gcloud compute forwarding-rules create "$FWD_RULE_NAME" \
    --region="$REGION" \
    --load-balancing-scheme=EXTERNAL_MANAGED \
    --network="$NETWORK" \
    --address="$IP_NAME" \
    --ports=443 \
    --target-https-proxy="$TARGET_PROXY_NAME" \
    --target-https-proxy-region="$REGION" \
    --project="$PROJECT_ID"
else
  echo "--> Regional Forwarding Rule '$FWD_RULE_NAME' already exists."
fi

# ------------------------------------------------------------------------------
# 9. Attach Model Armor Scan Service Extension (LB Traffic Extension)
# ------------------------------------------------------------------------------
echo -e "\n[Step 8/9] Configuring and Attaching Model Armor Service Extension (LB Traffic Extension)..."
EXTENSION_NAME="${LB_NAME}-scan-extension"
EXTENSION_MANIFEST="$TEMP_DIR/traffic-ext.yaml"

cat <<EOF > "$EXTENSION_MANIFEST"
name: projects/${PROJECT_ID}/locations/${REGION}/lbTrafficExtensions/${EXTENSION_NAME}
loadBalancingScheme: EXTERNAL_MANAGED
forwardingRules:
  - https://www.googleapis.com/compute/v1/projects/${PROJECT_ID}/regions/${REGION}/forwardingRules/${FWD_RULE_NAME}
extensionChains:
  - name: "model-armor-scan-chain"
    matchCondition:
      celExpression: "true"
    extensions:
      - name: "scan-service-proc"
        authority: "${SCAN_HOST}"
        service: "https://www.googleapis.com/compute/v1/projects/${PROJECT_ID}/regions/${REGION}/backendServices/${SCAN_BACKEND_NAME}"
        timeout: 2.0s
        failOpen: false
        supportedEvents:
          - REQUEST_HEADERS
          - REQUEST_BODY
          - RESPONSE_HEADERS
          - RESPONSE_BODY
EOF

echo "--> Importing Service Extension '$EXTENSION_NAME' into location '$REGION'..."
gcloud service-extensions lb-traffic-extensions import "$EXTENSION_NAME" \
  --source="$EXTENSION_MANIFEST" \
  --location="$REGION" \
  --project="$PROJECT_ID"

echo -e "\n[Step 9/9] Deployment Complete!"
echo "=============================================================================="
echo " Regional Load Balancer + Model Armor Scan Service Summary"
echo "=============================================================================="
echo " Project ID              : $PROJECT_ID"
echo " Region                  : $REGION"
echo " Load Balancer Name      : $LB_NAME"
echo " Assigned Static IP      : $LB_IP"
echo " Forwarding Rule         : $FWD_RULE_NAME"
echo " Agent Backend Service   : $AGENT_BACKEND_NAME"
echo " Scan Backend Service    : $SCAN_BACKEND_NAME"
echo " Model Armor Template    : projects/${PROJECT_ID}/locations/${REGION}/templates/${MODEL_ARMOR_TEMPLATE_ID}"
echo " Scan Traffic Extension  : $EXTENSION_NAME"
echo "=============================================================================="
echo ""
echo "Run full bidirectional verification suite (clean + request block + response redact):"
echo "  ./scripts/test.sh --all ${LB_NAME} ${REGION}"
echo ""
echo "Or test a single custom prompt:"
echo "  ./scripts/test.sh \"What is the weather in Fremont?\" ${LB_NAME} ${REGION}"
echo "=============================================================================="
