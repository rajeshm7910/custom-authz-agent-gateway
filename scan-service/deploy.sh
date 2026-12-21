#!/bin/bash
set -euo pipefail

# Configuration
REGION="${REGION:-us-central1}"
SERVICE_NAME="${SERVICE_NAME:-scan-service}"
TEMPLATE_ID="${MODEL_ARMOR_TEMPLATE_ID:-scan-service-template}"
ACTION_ON_REQUEST_MATCH="${ACTION_ON_REQUEST_MATCH:-block}"
ACTION_ON_RESPONSE_MATCH="${ACTION_ON_RESPONSE_MATCH:-redact}"
FAIL_OPEN="${FAIL_OPEN:-false}"

PROJECT_ID=$(gcloud config get-value project 2>/dev/null || echo "")
if [ -z "$PROJECT_ID" ]; then
  echo "Error: No active gcloud project found. Please run 'gcloud config set project <PROJECT_ID>'."
  exit 1
fi

SA_NAME="${SERVICE_NAME}-sa"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/gateway-docker/${SERVICE_NAME}:latest"
MODEL_ARMOR_ENDPOINT="https://modelarmor.${REGION}.rep.googleapis.com/"

echo "=================================================="
echo "Deploying Model Armor scan-service to Cloud Run:"
echo "  GCP Project              : $PROJECT_ID"
echo "  Region                   : $REGION"
echo "  Service                  : $SERVICE_NAME"
echo "  Model Armor Template ID  : $TEMPLATE_ID"
echo "  Request Action           : $ACTION_ON_REQUEST_MATCH"
echo "  Response Action          : $ACTION_ON_RESPONSE_MATCH"
echo "  Fail Open                : $FAIL_OPEN"
echo "  Image URI                : $IMAGE_URI"
echo "=================================================="

# 1. Enable required APIs
echo "[1/5] Enabling Model Armor & Cloud Run APIs..."
gcloud services enable \
  modelarmor.googleapis.com \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  --project "$PROJECT_ID"

# 2. Ensure dedicated service account with roles/modelarmor.user
echo "[2/5] Configuring Cloud Run service account ($SA_EMAIL)..."
if ! gcloud iam service-accounts describe "$SA_EMAIL" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$SA_NAME" \
    --display-name="Model Armor Scan Service Account" \
    --project "$PROJECT_ID"
fi

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/modelarmor.user" \
  --condition=None >/dev/null

# 3. Ensure Model Armor template exists in the target region
echo "[3/5] Verifying Model Armor template '$TEMPLATE_ID' in '$REGION'..."
if ! CLOUDSDK_API_ENDPOINT_OVERRIDES_MODELARMOR="$MODEL_ARMOR_ENDPOINT" \
  gcloud model-armor templates describe "$TEMPLATE_ID" \
    --location="$REGION" \
    --project="$PROJECT_ID" >/dev/null 2>&1; then
  echo "--> Creating default Model Armor template '$TEMPLATE_ID'..."
  CLOUDSDK_API_ENDPOINT_OVERRIDES_MODELARMOR="$MODEL_ARMOR_ENDPOINT" \
  gcloud model-armor templates create "$TEMPLATE_ID" \
    --location="$REGION" \
    --project="$PROJECT_ID" \
    --pi-and-jailbreak-filter-settings-enforcement=enabled \
    --pi-and-jailbreak-filter-settings-confidence-level=medium-and-above \
    --malicious-uri-filter-settings-enforcement=enabled \
    --basic-config-filter-enforcement=enabled \
    --rai-settings-filters='[{"filterType":"HATE_SPEECH","confidenceLevel":"MEDIUM_AND_ABOVE"},{"filterType":"HARASSMENT","confidenceLevel":"MEDIUM_AND_ABOVE"},{"filterType":"DANGEROUS","confidenceLevel":"MEDIUM_AND_ABOVE"},{"filterType":"SEXUALLY_EXPLICIT","confidenceLevel":"MEDIUM_AND_ABOVE"}]'
else
  echo "--> Model Armor template '$TEMPLATE_ID' already exists."
fi

# 4. Build and push container using Cloud Build
echo "[4/5] Building and pushing container image via Cloud Build..."
gcloud builds submit --tag "$IMAGE_URI" . --project "$PROJECT_ID"

# 5. Deploy to Cloud Run with HTTP/2 enabled
echo "[5/5] Deploying '$SERVICE_NAME' to Cloud Run..."
gcloud run deploy "$SERVICE_NAME" \
  --image "$IMAGE_URI" \
  --platform managed \
  --region "$REGION" \
  --service-account "$SA_EMAIL" \
  --use-http2 \
  --no-invoker-iam-check \
  --memory 1Gi \
  --cpu 1 \
  --port 8080 \
  --set-env-vars "GCP_PROJECT_ID=${PROJECT_ID},MODEL_ARMOR_LOCATION=${REGION},MODEL_ARMOR_TEMPLATE_ID=${TEMPLATE_ID},ACTION_ON_REQUEST_MATCH=${ACTION_ON_REQUEST_MATCH},ACTION_ON_RESPONSE_MATCH=${ACTION_ON_RESPONSE_MATCH},FAIL_OPEN=${FAIL_OPEN}" \
  --project "$PROJECT_ID"

SERVICE_URL=$(gcloud run services describe "$SERVICE_NAME" --region "$REGION" --project "$PROJECT_ID" --format='value(status.url)')

echo "=================================================="
echo "Deployment successful!"
echo "Service URL: $SERVICE_URL"
echo "=================================================="
echo ""
echo "Test prompt sanitization:"
echo "  python3 src/client.py 'What is the weather in Fremont?' --mode prompt --server $SERVICE_URL"
echo "  python3 src/client.py 'Hello' --mode prompt --unsafe --server $SERVICE_URL"
echo ""
echo "Test response sanitization:"
echo "  python3 src/client.py 'It is 72F and sunny.' --mode response --server $SERVICE_URL"
echo "  python3 src/client.py 'Here is the info:' --mode response --unsafe --server $SERVICE_URL"
echo "=================================================="
