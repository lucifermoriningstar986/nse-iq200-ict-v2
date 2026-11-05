# NSE IQ200 ICT V2 - Cloud Run

Research/decision-support bridge for Angel One SmartAPI -> Google Sheets.
It does not place orders and does not guarantee trading outcomes.

## Required Cloud Run environment variables

- `ANGEL_API_KEY`
- `ANGEL_CLIENT_CODE`
- `ANGEL_PIN`
- `ANGEL_TOTP_SECRET`
- `GOOGLE_JSON_FILE=/secrets/google/service_account.json`
- `GOOGLE_SHEET_NAME=NSE_IQ200_ICT_FVG_Command_Center`
- `GOOGLE_WORKSHEET_NAME=1_IQ200_Command_Center`

Mount the Google service-account JSON as a Secret Manager volume at
`/secrets/google/service_account.json`. Do not commit it to GitHub.

## Cloud Run service settings

- Region: choose a region near your users/data requirements.
- Minimum instances: 1
- Maximum instances: 1 (prevents duplicate polling workers)
- CPU allocation: always allocated / instance-based billing
- Container port: 8080
- Authentication: require authentication unless you have a specific reason
  to expose the health endpoint publicly.
- Set `START_BRIDGE=true`.

The worker uses a background thread. Cloud Run must keep the instance
running and CPU allocated between HTTP requests for continuous polling.
A Cloud Run service is not a guaranteed exchange-grade streaming platform;
monitor logs and verify data freshness before using any output.

## Local run

Install requirements, set the environment variables, provide the service
account JSON file, then run:

    gunicorn --bind 0.0.0.0:8080 --workers 1 --threads 8 --timeout 0 app:app

Health endpoint: `/health`.
