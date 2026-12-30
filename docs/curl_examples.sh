#!/usr/bin/env bash
# PaySplit API walkthrough with curl.
# Requires: curl, jq.
# Live (https://paysplit-api-ugkk.onrender.com): the verification token arrives by email via ZeptoMail.
# Local: start the API with PAYMENT_PROVIDER=sandbox KYC_PROVIDER=sandbox EMAIL_PROVIDER=console.
# The console adapter keeps outgoing mail in memory; it is not printed in the server log.
#
# Defaults to the live Render API. Override BASE_URL for a local server.
# Usage (live):  VERIFY_TOKEN=<token from the verification email> bash docs/curl_examples.sh
# Usage (local): BASE_URL=http://localhost:8000 VERIFY_TOKEN=<token> bash docs/curl_examples.sh
set -euo pipefail

BASE_URL="${BASE_URL:-https://paysplit-api-ugkk.onrender.com}"
API="$BASE_URL/api/v1"
EMAIL="${EMAIL:-ada+$(date +%s)@example.com}"
PASSWORD="${PASSWORD:-Password123}"

echo "== Health"
curl -s "$BASE_URL/health" | jq .

echo "== 1. Sign up"
curl -s -X POST "$API/auth/signup" -H 'Content-Type: application/json' \
  -d "{\"first_name\":\"Ada\",\"last_name\":\"Obi\",\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\",\"confirm_password\":\"$PASSWORD\"}" | jq .

if [ -n "${VERIFY_TOKEN:-}" ]; then
  echo "== 2. Verify email"
  curl -s -X POST "$API/auth/verify-email" -H 'Content-Type: application/json' -d "{\"token\":\"$VERIFY_TOKEN\"}" | jq .
fi

echo "== 3. Sign in"
TOKENS=$(curl -s -X POST "$API/auth/login" -H 'Content-Type: application/json' -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\"}")
echo "$TOKENS" | jq .
TOKEN=$(echo "$TOKENS" | jq -r .access_token)
REFRESH=$(echo "$TOKENS" | jq -r .refresh_token)
AUTH=(-H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json')

echo "== 4. Refresh (rotates the refresh token)"
curl -s -X POST "$API/auth/refresh" -H 'Content-Type: application/json' -d "{\"refresh_token\":\"$REFRESH\"}" | jq 'del(.access_token)'

echo "== 5. Profile: country + phone"
curl -s -X PATCH "$API/auth/me" "${AUTH[@]}" -d '{"country":"NG","phone":"08012345678","expected_salary_day":25}' | jq .

echo "== 6. KYC: NIN (Dojah sandbox test NIN 70123456789) then liveness"
curl -s -X POST "$API/kyc/start" "${AUTH[@]}" -d '{"id_type":"nin","id_number":"70123456789"}' | jq .
curl -s -X POST "$API/kyc/liveness" "${AUTH[@]}" -d '{"image_base64":"c2VsZmll"}' | jq .
curl -s "$API/kyc/status" "${AUTH[@]}" | jq .
curl -s "$API/salary-account" "${AUTH[@]}" | jq .

echo "== 7. Wallets and beneficiaries"
WALLET=$(curl -s -X POST "$API/wallets" "${AUTH[@]}" -d '{"name":"Savings","category":"savings","target_amount_kobo":20000000}' | jq -r .id)
BEN=$(curl -s -X POST "$API/beneficiaries" "${AUTH[@]}" -d '{"name":"Mother","category":"family","bank_name":"GTBank","bank_code":"058","account_number":"0123456789"}' | jq -r .id)
echo "wallet=$WALLET beneficiary=$BEN"

echo "== 8. Split rules (percentage of original salary, priority order)"
R1=$(curl -s -X POST "$API/split-rules" "${AUTH[@]}" -d "{\"name\":\"Save 20%\",\"destination_type\":\"wallet\",\"destination_id\":\"$WALLET\",\"allocation_type\":\"percentage\",\"percentage\":20,\"priority\":1}" | jq -r .id)
R2=$(curl -s -X POST "$API/split-rules" "${AUTH[@]}" -d "{\"name\":\"Mum 100k\",\"destination_type\":\"beneficiary\",\"destination_id\":\"$BEN\",\"allocation_type\":\"fixed\",\"amount_kobo\":10000000,\"priority\":2}" | jq -r .id)
curl -s -X POST "$API/split-rules/$R1/activate" "${AUTH[@]}" | jq .status
curl -s -X POST "$API/split-rules/$R2/activate" "${AUTH[@]}" | jq .status
# A second rule for the same wallet is rejected with 409 destination_has_rule
curl -s -X POST "$API/split-rules" "${AUTH[@]}" -d "{\"name\":\"dup\",\"destination_type\":\"wallet\",\"destination_id\":\"$WALLET\",\"allocation_type\":\"fixed\",\"amount_kobo\":100,\"priority\":3}" | jq .

echo "== 9. Salary arrives"
echo "With HePaid, salary arrives as a signed virtual_account.credited webhook to $API/webhooks/hepaid."
echo "For testing, an admin triggers a test pay-in (see step 12)."

echo "== 10. Run Now preview and execution"
curl -s "$API/splits/preview" "${AUTH[@]}" | jq .
curl -s -X POST "$API/splits/run-now" "${AUTH[@]}" -H "Idempotency-Key: run-$(date +%s)" | jq .

echo "== 11. Dashboard, history, statements"
curl -s "$API/dashboard" "${AUTH[@]}" | jq '{kyc_status, salary_balance_kobo, confirmed_salary_total_kobo, total_allocated_kobo}'
curl -s "$API/transactions?page=1&page_size=20" "${AUTH[@]}" | jq '.total'
curl -s "$API/statements?format=csv" "${AUTH[@]}" -o /tmp/paysplit-statement.csv && echo "saved /tmp/paysplit-statement.csv"
curl -s "$API/ledger/reconciliation" "${AUTH[@]}" | jq '{balanced, total_debits_kobo, total_credits_kobo}'

if [ -n "${ADMIN_EMAIL:-}" ] && [ -n "${ADMIN_PASSWORD:-}" ]; then
  echo "== 12. Admin test salary pay-in"
  ADMIN_TOKEN=$(curl -s -X POST "$API/admin/auth/login" -H 'Content-Type: application/json' \
    -d "{\"email\":\"$ADMIN_EMAIL\",\"password\":\"$ADMIN_PASSWORD\"}" | jq -r .access_token)
  USER_ID=$(curl -s "$API/admin/users?q=$EMAIL" -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.items[0].id')
  curl -s -X POST "$API/admin/pay-ins" -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
    -d "{\"user_id\":\"$USER_ID\",\"amount_kobo\":60000000}" | jq .
  curl -s "$API/splits" "${AUTH[@]}" | jq '.items[] | {reference, trigger, status, allocated_kobo}'
fi

echo "== 13. Wallet -> salary account"
curl -s -X POST "$API/wallets/$WALLET/transfer-to-salary" "${AUTH[@]}" -H "Idempotency-Key: w2s-$(date +%s)" -d '{"amount_kobo":100000}' | jq .

echo "== 14. Logout"
curl -s -X POST "$API/auth/logout" "${AUTH[@]}" | jq .
