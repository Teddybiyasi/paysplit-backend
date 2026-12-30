"""Generate docs/paysplit.postman_collection.json from docs/openapi.json."""
import json
import uuid

spec = json.load(open("docs/openapi.json"))

EXAMPLES = {
    "/api/v1/auth/signup": {"first_name": "Ada", "last_name": "Obi", "email": "{{user_email}}", "password": "{{user_password}}", "confirm_password": "{{user_password}}"},
    "/api/v1/auth/login": {"email": "{{user_email}}", "password": "{{user_password}}"},
    "/api/v1/admin/auth/login": {"email": "{{admin_email}}", "password": "{{admin_password}}"},
    "/api/v1/auth/verify-email": {"token": "{{verification_token}}"},
    "/api/v1/auth/refresh": {"refresh_token": "{{refresh_token}}"},
    "/api/v1/auth/forgot-password": {"email": "{{user_email}}"},
    "/api/v1/admin/auth/forgot-password": {"email": "{{admin_email}}"},
    "/api/v1/auth/reset-password": {"token": "{{reset_token}}", "new_password": "NewPassword456"},
    "/api/v1/admin/auth/reset-password": {"token": "{{reset_token}}", "new_password": "NewPassword456"},
    "/api/v1/auth/me": {"country": "NG", "phone": "08012345678", "expected_salary_day": 25},
    "/api/v1/kyc/start": {"id_type": "nin", "id_number": "70123456789"},
    "/api/v1/kyc/liveness": {"image_base64": "<base64 selfie>"},
    "/api/v1/salary-account/expected-salary-date": {"expected_salary_day": 25},
    "/api/v1/wallets": {"name": "Savings", "category": "savings", "target_amount_kobo": 20000000},
    "/api/v1/wallets/{wallet_id}": {"target_amount_kobo": 30000000},
    "/api/v1/wallets/{wallet_id}/transfer-to-salary": {"amount_kobo": 500000},
    "/api/v1/beneficiaries": {"name": "Mother", "category": "family", "bank_name": "GTBank", "bank_code": "058", "account_number": "0123456789"},
    "/api/v1/beneficiaries/lookup": {"bank_code": "058", "account_number": "0123456789"},
    "/api/v1/split-rules": {"name": "Save 20%", "destination_type": "wallet", "destination_id": "{{wallet_id}}", "allocation_type": "percentage", "percentage": 20, "priority": 1},
    "/api/v1/split-rules/{rule_id}": {"priority": 2},
    "/api/v1/admin/pay-ins": {"user_id": "{{user_id}}", "amount_kobo": 60000000},
    "/api/v1/webhooks/hepaid": {"id": "evt_1", "type": "virtual_account.credited", "data": {"transaction": {"reference": "va-1", "status": "Succeeded", "amount": 60000000, "amountPaid": 60000000}, "virtualAccount": {"reference": "salary-<userhex>"}}},
}

SAVE_TOKENS = {
    "/api/v1/auth/login": "user_token",
    "/api/v1/admin/auth/login": "admin_token",
}

folders = {}
for path, ops in spec["paths"].items():
    for method, op in ops.items():
        tag = (op.get("tags") or ["Health"])[0]
        headers = [{"key": "Content-Type", "value": "application/json"}] if method in ("post", "patch", "put") else []
        if "admin" in path and "/auth/" not in path:
            headers.append({"key": "Authorization", "value": "Bearer {{admin_token}}"})
        elif op.get("security") or "Authorization" in json.dumps(op.get("parameters", [])) or True:
            public = any(x in path for x in ["/auth/signup", "/auth/login", "/auth/verify", "/auth/resend", "/auth/refresh",
                                             "/auth/forgot", "/auth/reset", "/webhooks", "/health"]) or path == "/health"
            if not public and not ("admin" in path and "/auth/" not in path):
                headers.append({"key": "Authorization", "value": "Bearer {{user_token}}"})
        if path.endswith("/run-now") or path.endswith("transfer-to-salary"):
            headers.append({"key": "Idempotency-Key", "value": "{{$guid}}"})
        raw_path = path
        segments = []
        variables = []
        for seg in path.strip("/").split("/"):
            if seg.startswith("{"):
                name = seg[1:-1]
                segments.append(":" + name)
                variables.append({"key": name, "value": "{{%s}}" % name})
            else:
                segments.append(seg)
        query = []
        for prm in op.get("parameters", []):
            if prm.get("in") == "query":
                query.append({"key": prm["name"], "value": "", "description": prm.get("description", ""), "disabled": not prm.get("required")})
        url = {"raw": "{{base_url}}/" + "/".join(segments) + (("?" + "&".join(f"{q['key']}=" for q in query if not q["disabled"])) if any(not q["disabled"] for q in query) else ""),
               "host": ["{{base_url}}"], "path": segments}
        if variables:
            url["variable"] = variables
        if query:
            url["query"] = query
        item = {
            "name": f"{method.upper()} {path}" + (f" — {op.get('summary')}" if op.get("summary") else ""),
            "request": {"method": method.upper(), "header": headers, "url": url,
                        "description": op.get("description") or op.get("summary") or ""},
            "response": [],
        }
        if method in ("post", "patch", "put") and "requestBody" in op:
            body = EXAMPLES.get(raw_path, {})
            item["request"]["body"] = {"mode": "raw", "raw": json.dumps(body, indent=2), "options": {"raw": {"language": "json"}}}
        if path in SAVE_TOKENS:
            var = SAVE_TOKENS[path]
            item["event"] = [{"listen": "test", "script": {"type": "text/javascript", "exec": [
                "const j = pm.response.json();",
                f"if (j.access_token) pm.collectionVariables.set('{var}', j.access_token);",
                "if (j.refresh_token) pm.collectionVariables.set('refresh_token', j.refresh_token);",
            ]}}]
        if path == "/api/v1/wallets" and method == "post":
            item["event"] = [{"listen": "test", "script": {"type": "text/javascript", "exec": [
                "const j = pm.response.json();", "if (j.id) pm.collectionVariables.set('wallet_id', j.id);"]}}]
        folders.setdefault(tag, []).append(item)

collection = {
    "info": {
        "_postman_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "paysplit-postman")),
        "name": "PaySplit API",
        "description": "PaySplit backend collection. Set base_url, user_email and user_password. Login saves user_token automatically. Admin login saves admin_token. All amounts are integer kobo.",
        "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    "variable": [
        {"key": "base_url", "value": "http://localhost:8000"},
        {"key": "user_email", "value": "ada@example.com"},
        {"key": "user_password", "value": "Password123"},
        {"key": "admin_email", "value": "admin@example.com"},
        {"key": "admin_password", "value": ""},
        {"key": "user_token", "value": ""},
        {"key": "admin_token", "value": ""},
        {"key": "refresh_token", "value": ""},
        {"key": "verification_token", "value": ""},
        {"key": "reset_token", "value": ""},
        {"key": "wallet_id", "value": ""},
        {"key": "beneficiary_id", "value": ""},
        {"key": "rule_id", "value": ""},
        {"key": "run_id", "value": ""},
        {"key": "txn_id", "value": ""},
        {"key": "user_id", "value": ""},
        {"key": "notification_id", "value": ""},
        {"key": "pay_in_id", "value": ""},
        {"key": "credit_id", "value": ""},
    ],
    "item": [{"name": tag, "item": items} for tag, items in folders.items()],
}
json.dump(collection, open("docs/paysplit.postman_collection.json", "w"), indent=2)
print("folders", {k: len(v) for k, v in folders.items()})
