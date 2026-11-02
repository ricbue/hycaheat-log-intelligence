#!/bin/bash
# SPDX-FileCopyrightText: © 2026 Hyca Heat GmbH
# SPDX-License-Identifier: LicenseRef-HyCa-Proprietary

# Configuration
PROJECT_ID="premium-gear-486210-f2"
# Separate project hosting the TCO simulator (tco.hyca.app) — the function
# reads its Cloud Run logs cross-project.
TCO_PROJECT_ID="hyboid"
REGION="europe-west10"
FUNCTION_NAME="log-intelligence"
ENTRY_POINT="log_intelligence_webhook"
RUNTIME="python311"
STATE_BUCKET="${STATE_BUCKET:-$PROJECT_ID-log-intelligence-state}"
LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-90}"
# Cloud Scheduler is not available in europe-west10 (Berlin); the job's
# region is irrelevant for an HTTP target, so it lives in Frankfurt.
SCHEDULER_REGION="${SCHEDULER_REGION:-europe-west3}"
# Vertex AI (inference). "global" maximises model availability but routes the
# prompt — which contains request logs: IPs, URLs, user agents — anywhere in
# the world. Set an EU region here to keep that data in the EU, provided the
# model is served there.
VERTEX_LOCATION="${VERTEX_LOCATION:-global}"
VERTEX_MODEL="${VERTEX_MODEL:-gemini-3.8-flash}"

# Secrets come from the environment or a local .env (gitignored) — never
# hardcode them here; GitHub push protection blocks the push.
if [ -f .env ]; then
  set -a
  source .env
  set +a
fi
# Manual state snapshot: ./deploy.sh --snapshot
# Copies the live state (baselines, cursors, standing instructions) from GCS
# into the repo so it can be committed as a versioned snapshot. Needs no
# secrets, so it runs before the .env checks.
if [ "$1" = "--snapshot" ]; then
  echo "📸 Copying gs://$STATE_BUCKET/intelligence_state.json into the repo..."
  gcloud storage cp "gs://$STATE_BUCKET/intelligence_state.json" intelligence_state.json
  echo "✅ Snapshot updated — review & commit intelligence_state.json to version it."
  exit 0
fi

: "${CHAT_WEBHOOK_URL:?Set CHAT_WEBHOOK_URL in the environment or .env}"
: "${ANALYZE_TOKEN:?Set ANALYZE_TOKEN in .env (e.g. openssl rand -hex 24) — shared secret for the Scheduler trigger}"

# GEO probe (weekly LLM-visibility test): provider API keys live in Secret
# Manager, never in env vars or this repo. Format: ENV_VAR:secret-name.
# A provider whose secret does not exist is skipped by the probe.
GEO_SECRET_MAP="OPENAI_API_KEY:geo-openai-api-key ANTHROPIC_API_KEY:geo-anthropic-api-key XAI_API_KEY:geo-xai-api-key"
GEO_SECRETS_ALL=$(for m in $GEO_SECRET_MAP; do printf '%s ' "${m#*:}"; done)

# Chat token audience = project number (Google signs Chat events with it).
PROJECT_NUMBER=$(gcloud projects describe $PROJECT_ID --format="value(projectNumber)")

# One-time infrastructure: ./deploy.sh --setup
# Creates the state/archive bucket, the lifecycle rule that rotates the raw
# log archive (deletes logs/ objects after $LOG_RETENTION_DAYS days; state/
# is untouched), and the hourly Cloud Scheduler trigger.
if [ "$1" = "--setup" ]; then
  echo "🪣 Creating bucket gs://$STATE_BUCKET (if missing)..."
  gcloud storage buckets create "gs://$STATE_BUCKET" \
    --project=$PROJECT_ID --location=$REGION 2>/dev/null || true

  echo "♻️  Setting lifecycle rule: delete logs/* after $LOG_RETENTION_DAYS days..."
  LIFECYCLE_FILE=$(mktemp)
  cat > "$LIFECYCLE_FILE" <<EOF
{
  "rule": [
    {
      "action": {"type": "Delete"},
      "condition": {"age": $LOG_RETENTION_DAYS, "matchesPrefix": ["logs/"]}
    }
  ]
}
EOF
  gcloud storage buckets update "gs://$STATE_BUCKET" \
    --project=$PROJECT_ID --lifecycle-file="$LIFECYCLE_FILE"
  rm -f "$LIFECYCLE_FILE"

  echo "⏰ Creating hourly Cloud Scheduler job (POST without Chat payload = scheduled mode)..."
  FUNCTION_URL=$(gcloud functions describe $FUNCTION_NAME --project=$PROJECT_ID \
    --region=$REGION --gen2 --format="value(serviceConfig.uri)" 2>/dev/null)
  if [ -n "$FUNCTION_URL" ]; then
    SCHEDULER_BODY="{\"token\": \"$ANALYZE_TOKEN\"}"
    gcloud scheduler jobs create http log-intelligence-hourly \
      --project=$PROJECT_ID --location=$SCHEDULER_REGION \
      --schedule="0 * * * *" --uri="$FUNCTION_URL" \
      --http-method=POST --message-body="$SCHEDULER_BODY" \
      --headers "Content-Type=application/json" 2>/dev/null \
      || gcloud scheduler jobs update http log-intelligence-hourly \
        --project=$PROJECT_ID --location=$SCHEDULER_REGION \
        --schedule="0 * * * *" --uri="$FUNCTION_URL" \
        --http-method=POST --message-body="$SCHEDULER_BODY" \
        --update-headers "Content-Type=application/json"
    echo "⏰ Creating weekly digest Cloud Scheduler job (Monday 07:00 Berlin)..."
    WEEKLY_BODY="{\"token\": \"$ANALYZE_TOKEN\", \"mode\": \"weekly\"}"
    gcloud scheduler jobs create http log-intelligence-weekly \
      --project=$PROJECT_ID --location=$SCHEDULER_REGION \
      --schedule="0 7 * * 1" --time-zone="Europe/Berlin" --uri="$FUNCTION_URL" \
      --http-method=POST --message-body="$WEEKLY_BODY" \
      --headers "Content-Type=application/json" 2>/dev/null \
      || gcloud scheduler jobs update http log-intelligence-weekly \
        --project=$PROJECT_ID --location=$SCHEDULER_REGION \
        --schedule="0 7 * * 1" --time-zone="Europe/Berlin" --uri="$FUNCTION_URL" \
        --http-method=POST --message-body="$WEEKLY_BODY" \
        --update-headers "Content-Type=application/json"
    echo "⏰ Creating weekly LLM-visibility probe job (Monday 06:30 Berlin)..."
    # The probe runs ~220 provider calls (~55 per provider); give the attempt
    # far more than the 180 s default deadline.
    GEO_BODY="{\"token\": \"$ANALYZE_TOKEN\", \"mode\": \"geo\"}"
    gcloud scheduler jobs create http log-intelligence-geo \
      --project=$PROJECT_ID --location=$SCHEDULER_REGION \
      --schedule="30 6 * * 1" --time-zone="Europe/Berlin" --uri="$FUNCTION_URL" \
      --http-method=POST --message-body="$GEO_BODY" --attempt-deadline=900s \
      --headers "Content-Type=application/json" 2>/dev/null \
      || gcloud scheduler jobs update http log-intelligence-geo \
        --project=$PROJECT_ID --location=$SCHEDULER_REGION \
        --schedule="30 6 * * 1" --time-zone="Europe/Berlin" --uri="$FUNCTION_URL" \
        --http-method=POST --message-body="$GEO_BODY" --attempt-deadline=900s \
        --update-headers "Content-Type=application/json"
  else
    echo "   ⚠️ Function not deployed yet — run ./deploy.sh first, then --setup again."
  fi
  echo "🔑 Allowing the function's service account to run the job (/analyze command)..."
  gcloud projects add-iam-policy-binding $PROJECT_ID \
    --member="serviceAccount:$PROJECT_NUMBER-compute@developer.gserviceaccount.com" \
    --role="roles/cloudscheduler.jobRunner" --condition=None --quiet >/dev/null \
    && echo "   ok" || echo "   ⚠️ IAM binding failed — /analyze will not work."

  echo "🔌 Enabling the Vertex AI API (inference runs as the function's SA)..."
  gcloud services enable aiplatform.googleapis.com --project=$PROJECT_ID --quiet >/dev/null \
    && echo "   ok" || echo "   ⚠️ Enable failed — every Gemini call will return 403."

  echo "🔑 Allowing the function's service account to call Vertex AI..."
  gcloud projects add-iam-policy-binding $PROJECT_ID \
    --member="serviceAccount:$PROJECT_NUMBER-compute@developer.gserviceaccount.com" \
    --role="roles/aiplatform.user" --condition=None --quiet >/dev/null \
    && echo "   ok" || echo "   ⚠️ IAM binding failed — every Gemini call will return 403."

  echo "🔑 Allowing the function to read TCO-sim logs in project $TCO_PROJECT_ID..."
  gcloud projects add-iam-policy-binding $TCO_PROJECT_ID \
    --member="serviceAccount:$PROJECT_NUMBER-compute@developer.gserviceaccount.com" \
    --role="roles/logging.viewer" --condition=None --quiet >/dev/null \
    && echo "   ok" || echo "   ⚠️ IAM binding failed — tco-* services will show no logs."

  echo "🔑 Allowing the function's service account to read the GEO-probe API keys..."
  for SECRET in $GEO_SECRETS_ALL; do
    if gcloud secrets describe "$SECRET" --project=$PROJECT_ID >/dev/null 2>&1; then
      gcloud secrets add-iam-policy-binding "$SECRET" --project=$PROJECT_ID \
        --member="serviceAccount:$PROJECT_NUMBER-compute@developer.gserviceaccount.com" \
        --role="roles/secretmanager.secretAccessor" --quiet >/dev/null \
        && echo "   ok: $SECRET" || echo "   ⚠️ binding failed: $SECRET"
    else
      echo "   – $SECRET missing (provider skipped). Create: printf %s \"\$KEY\" | gcloud secrets create $SECRET --project=$PROJECT_ID --data-file=-"
    fi
  done

  echo "✅ Setup finished."
  exit 0
fi

SECRETS_ARG=""
for m in $GEO_SECRET_MAP; do
  if gcloud secrets describe "${m#*:}" --project=$PROJECT_ID >/dev/null 2>&1; then
    SECRETS_ARG="${SECRETS_ARG:+$SECRETS_ARG,}${m%%:*}=${m#*:}:latest"
  fi
done
[ -n "$SECRETS_ARG" ] && echo "🔐 GEO probe keys: $SECRETS_ARG" || echo "   (no GEO probe keys in Secret Manager — only Gemini will be probed)"

echo "🚀 Deploying $FUNCTION_NAME to $REGION in project $PROJECT_ID..."

gcloud functions deploy $FUNCTION_NAME \
  --project=$PROJECT_ID \
  --gen2 \
  --runtime=$RUNTIME \
  --region=$REGION \
  --trigger-http \
  --entry-point=$ENTRY_POINT \
  --set-env-vars "VERTEX_LOCATION=$VERTEX_LOCATION,VERTEX_MODEL=$VERTEX_MODEL,CHAT_WEBHOOK_URL=$CHAT_WEBHOOK_URL,STATE_BUCKET=$STATE_BUCKET,CHAT_AUDIENCE=$PROJECT_NUMBER,ANALYZE_TOKEN=$ANALYZE_TOKEN,ANALYZE_JOB=projects/$PROJECT_ID/locations/$SCHEDULER_REGION/jobs/log-intelligence-hourly" \
  ${SECRETS_ARG:+--set-secrets "$SECRETS_ARG"} \
  --timeout=900 \
  --allow-unauthenticated

echo "✅ Deployment attempt finished."
