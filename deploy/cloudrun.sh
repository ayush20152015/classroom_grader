#!/usr/bin/env bash
# Deploy Classroom Grader to Google Cloud Run.
#
#   PROJECT_ID=my-project ./deploy/cloudrun.sh
#
# Optional env:
#   REGION=asia-south1        Cloud Run / Cloud SQL region
#   USE_CLOUD_SQL=1           create a small Cloud SQL Postgres (paid, ~$10/month)
#                             otherwise you're asked for a Postgres URL (e.g. a free Neon/Supabase DB)
#
# Secrets are typed in by you at the prompts and stored in Secret Manager;
# they are never written to disk or passed on the command line.
set -euo pipefail

: "${PROJECT_ID:?set PROJECT_ID}"
REGION="${REGION:-asia-south1}"
SERVICE="classroom-grader"
BUCKET="${PROJECT_ID}-grader-files"
SA="grader-run@${PROJECT_ID}.iam.gserviceaccount.com"
SQL_INSTANCE="grader-db"

cd "$(dirname "$0")/.."
gcloud config set project "$PROJECT_ID" >/dev/null

echo "==> Enabling APIs"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com classroom.googleapis.com drive.googleapis.com \
  ${USE_CLOUD_SQL:+sqladmin.googleapis.com}

echo "==> Service account"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gcloud iam service-accounts create grader-run --display-name "Classroom Grader (Cloud Run)"
gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$SA" \
  --role roles/secretmanager.secretAccessor --condition=None >/dev/null

echo "==> File storage bucket (uploads, OCR crops, CSV exports)"
gcloud storage buckets describe "gs://$BUCKET" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://$BUCKET" --location "$REGION" --uniform-bucket-level-access
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" --member "serviceAccount:$SA" \
  --role roles/storage.objectAdmin >/dev/null

put_secret() {  # name value
  if gcloud secrets describe "$1" >/dev/null 2>&1; then
    printf '%s' "$2" | gcloud secrets versions add "$1" --data-file=- >/dev/null
  else
    printf '%s' "$2" | gcloud secrets create "$1" --data-file=- --replication-policy=automatic >/dev/null
  fi
}
ask_secret() {  # name prompt  (skips if it already exists)
  if gcloud secrets describe "$1" >/dev/null 2>&1; then echo "    $1: already set (keeping)"; return; fi
  read -rsp "    $2: " v; echo
  put_secret "$1" "$v"
}

echo "==> Secrets"
gcloud secrets describe SESSION_SECRET >/dev/null 2>&1 || put_secret SESSION_SECRET "$(openssl rand -hex 32)"
gcloud secrets describe TOKEN_ENCRYPTION_KEY >/dev/null 2>&1 || \
  put_secret TOKEN_ENCRYPTION_KEY "$(openssl rand -base64 32 | tr '+/' '-_')"
ask_secret GOOGLE_CLIENT_SECRET "Google OAuth client secret"
ask_secret ANTHROPIC_API_KEY "Anthropic API key"
if [[ -z "${GOOGLE_CLIENT_ID:-}" ]]; then read -rp "    Google OAuth client ID: " GOOGLE_CLIENT_ID; fi

SQL_FLAGS=()
if [[ -n "${USE_CLOUD_SQL:-}" ]]; then
  echo "==> Cloud SQL Postgres"
  if ! gcloud sql instances describe "$SQL_INSTANCE" >/dev/null 2>&1; then
    gcloud sql instances create "$SQL_INSTANCE" --database-version POSTGRES_16 \
      --edition enterprise --tier db-f1-micro --region "$REGION" --storage-size 10
    gcloud sql databases create grader --instance "$SQL_INSTANCE"
    DB_PASS="$(openssl rand -hex 24)"
    gcloud sql users create grader --instance "$SQL_INSTANCE" --password "$DB_PASS"
    CONN="$(gcloud sql instances describe "$SQL_INSTANCE" --format 'value(connectionName)')"
    put_secret DATABASE_URL "postgresql+psycopg://grader:${DB_PASS}@/grader?host=/cloudsql/${CONN}"
  fi
  CONN="$(gcloud sql instances describe "$SQL_INSTANCE" --format 'value(connectionName)')"
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$SA" \
    --role roles/cloudsql.client --condition=None >/dev/null
  SQL_FLAGS=(--add-cloudsql-instances "$CONN")
else
  ask_secret DATABASE_URL "Postgres connection string (paste it from Neon/Supabase as-is)"
fi

echo "==> Building and deploying (Cloud Build, takes ~10 min the first time)"
# max-instances=1: the publisher queue lives in one process.
# no-cpu-throttling: background publish jobs keep running after the request returns.
gcloud run deploy "$SERVICE" --source . --region "$REGION" \
  --service-account "$SA" --allow-unauthenticated \
  --memory 1Gi --cpu 1 --timeout 3600 --concurrency 20 \
  --min-instances 0 --max-instances 1 --no-cpu-throttling \
  --add-volume "name=files,type=cloud-storage,bucket=$BUCKET" \
  --add-volume-mount "volume=files,mount-path=/data" \
  ${SQL_FLAGS[@]+"${SQL_FLAGS[@]}"} \
  --set-env-vars "GOOGLE_CLIENT_ID=$GOOGLE_CLIENT_ID,STORAGE_DIR=/data/storage,PUBLISH_OUTPUT_DIR=/data/publish_output,SECURE_COOKIES=true" \
  --set-secrets "GOOGLE_CLIENT_SECRET=GOOGLE_CLIENT_SECRET:latest,ANTHROPIC_API_KEY=ANTHROPIC_API_KEY:latest,SESSION_SECRET=SESSION_SECRET:latest,TOKEN_ENCRYPTION_KEY=TOKEN_ENCRYPTION_KEY:latest,DATABASE_URL=DATABASE_URL:latest"

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format 'value(status.url)')"
gcloud run services update "$SERVICE" --region "$REGION" \
  --update-env-vars "GOOGLE_REDIRECT_URI=$URL/auth/callback" >/dev/null

echo
echo "Deployed: $URL"
echo "Health:   $(curl -s "$URL/health")"
echo
echo "Last step (Google Cloud console → APIs & Services → Credentials → your OAuth client):"
echo "  add Authorized redirect URI:  $URL/auth/callback"
echo "Then sign in at: $URL/auth/login"
