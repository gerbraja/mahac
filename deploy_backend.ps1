# Automated Google Cloud Deployment Script - BACKEND ONLY
# For tuempresainternacional.com

$ErrorActionPreference = "Stop"

Write-Host "Starting Google Cloud Deployment for TEI BACKEND" -ForegroundColor Cyan
Write-Host "================================================" -ForegroundColor Cyan
Write-Host ""

# Configuration
$PROJECT_ID = "tei-mlm-prod"
$REGION = "us-central1"
$DB_INSTANCE = "mlm-db-us"
$DB_NAME = "tiendavirtual"
$BACKEND_SERVICE = "mlm-backend"

# Fetch Connection Name
Write-Host "Fetching Database Connection Name..." -ForegroundColor Yellow
$CONNECTION_NAME = & "C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd" sql instances describe $DB_INSTANCE --project=$PROJECT_ID --format='value(connectionName)'
Write-Host "Connection name: $CONNECTION_NAME" -ForegroundColor Green

# NOTE: Sensitive secrets (SECRET_KEY, CRON_SECRET, GEMINI_API_KEY, WOMPI_*,
# GOOGLE_MAPS_API_KEY, MAILGUN_API_KEY, SIIGO_ACCESS_KEY, FIREBASE_CREDENTIALS_JSON,
# DB_PASS) are stored in Google Cloud Secret Manager and preserved automatically
# because Cloud Run deploy uses --update-env-vars for non-secret config only.

Write-Host "Step 1: Deploying Backend to Cloud Run" -ForegroundColor Yellow
Set-Location "c:\Users\mahac\multinivel\tiendavirtual\miweb\CentroComercialTEI\backend"

Write-Host "Building and deploying backend..." -ForegroundColor Cyan
& "C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd" run deploy $BACKEND_SERVICE `
    --source . `
    --region $REGION `
    --project $PROJECT_ID `
    --allow-unauthenticated `
    --update-env-vars="CLOUD_SQL_CONNECTION_NAME=$CONNECTION_NAME,DB_USER=postgres,DB_NAME=$DB_NAME,MAILGUN_DOMAIN=tuempresainternacional.online,MAILGUN_API_URL=https://api.mailgun.net,EMAIL_SENDER=soporte@tuempresainternacional.online,SMTP_SERVER=smtp.mailgun.org,SMTP_PORT=587" `
    --add-cloudsql-instances=$CONNECTION_NAME `
    --port=8000

$BACKEND_URL = & "C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd" run services describe $BACKEND_SERVICE --region=$REGION --format='value(status.url)'
Write-Host "[OK] Backend deployed" -ForegroundColor Green
Write-Host "Backend URL: $BACKEND_URL" -ForegroundColor Cyan
