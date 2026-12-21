#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="${1:-gen-lang-client-0241519023}"
REGION="${2:-us-central1}"
SERVICE_NAME="content-rewards-studio"

echo "Checking Google Cloud billing status for project: ${PROJECT_ID}..."
BILLING_ENABLED="$(gcloud billing projects describe "${PROJECT_ID}" --format='value(billingEnabled)' --quiet 2>/dev/null || echo 'False')"

if [[ "${BILLING_ENABLED}" != "True" && "${BILLING_ENABLED}" != "true" ]]; then
  echo ""
  echo "Billing is not currently active on project '${PROJECT_ID}'."
  echo "Enable billing at:"
  echo "  https://console.cloud.google.com/billing/linkedaccount?project=${PROJECT_ID}"
  echo "Then re-run: ./deploy_cloud_run.sh ${PROJECT_ID} ${REGION}"
  exit 1
fi

echo "Enabling required Google Cloud APIs..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  --project "${PROJECT_ID}" \
  --quiet

echo "Deploying ${SERVICE_NAME} to Cloud Run (${REGION})..."
gcloud run deploy "${SERVICE_NAME}" \
  --source . \
  --project "${PROJECT_ID}" \
  --region "${REGION}" \
  --platform managed \
  --allow-unauthenticated \
  --memory 2Gi \
  --cpu 2 \
  --timeout 300 \
  --concurrency 10 \
  --min-instances 0 \
  --max-instances 3 \
  --set-env-vars DATA_DIR=/tmp/cr_studio_data \
  --quiet

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --project "${PROJECT_ID}" --region "${REGION}" --format='value(status.url)' --quiet)"
echo ""
echo "Live Mobile PWA URL:"
echo "  ${SERVICE_URL}"
