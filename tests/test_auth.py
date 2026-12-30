from conftest import API, last_token, register


def test_signup_requires_matching_passwords(client):
    r = client.post(API + "/auth/signup", json={"first_name": "A", "last_name": "B", "email": "x@example.com",
                                               "password": "Password123", "confirm_password": "Password124"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "password_mismatch"


def test_weak_password_rejected(client):
    r = client.post(API + "/auth/signup", json={"first_name": "A", "last_name": "B", "email": "x@example.com",
                                               "password": "password", "confirm_password": "password"})
    assert r.status_code == 400


def test_duplicate_signup(client):
    register(client, "dup@example.com")
    r = client.post(API + "/auth/signup", json={"first_name": "A", "last_name": "B", "email": "dup@example.com",
                                               "password": "Password123", "confirm_password": "Password123"})
    assert r.status_code == 409


def test_login_blocked_until_email_verified(client):
    client.post(API + "/auth/signup", json={"first_name": "A", "last_name": "B", "email": "nv@example.com",
                                           "password": "Password123", "confirm_password": "Password123"})
    r = client.post(API + "/auth/login", json={"email": "nv@example.com", "password": "Password123"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "email_not_verified"
    tok = last_token("verify")
    assert client.post(API + "/auth/verify-email", json={"token": tok}).status_code == 200
    assert client.post(API + "/auth/verify-email", json={"token": tok}).status_code == 400  # single use
    assert client.post(API + "/auth/login", json={"email": "nv@example.com", "password": "Password123"}).status_code == 200


def test_refresh_rotation_and_reuse_detection(client):
    a = register(client)
    old = a.tokens["refresh_token"]
    r = client.post(API + "/auth/refresh", json={"refresh_token": old})
    assert r.status_code == 200
    new = r.json()["refresh_token"]
    assert new != old
    # reusing the rotated token revokes the family
    assert client.post(API + "/auth/refresh", json={"refresh_token": old}).status_code == 401
    assert client.post(API + "/auth/refresh", json={"refresh_token": new}).status_code == 401


def test_logout_revokes_access_token(client):
    a = register(client)
    assert a.get("/auth/me").status_code == 200
    assert a.post("/auth/logout").status_code == 200
    assert a.get("/auth/me").status_code == 401


def test_password_reset_flow(client):
    a = register(client, "reset@example.com")
    r = client.post(API + "/auth/forgot-password", json={"email": "reset@example.com"})
    assert r.status_code == 200
    tok = last_token("reset")
    r = client.post(API + "/auth/reset-password", json={"token": tok, "new_password": "NewPassword456"})
    assert r.status_code == 200
    assert a.get("/auth/me").status_code == 401  # sessions revoked
    assert client.post(API + "/auth/login", json={"email": "reset@example.com", "password": "Password123"}).status_code == 401
    assert client.post(API + "/auth/login", json={"email": "reset@example.com",
                                                 "password": "NewPassword456"}).status_code == 200
    assert client.post(API + "/auth/reset-password", json={"token": tok, "new_password": "Another123"}).status_code == 400


def test_forgot_password_does_not_reveal_accounts(client):
    r = client.post(API + "/auth/forgot-password", json={"email": "nobody@example.com"})
    assert r.status_code == 200


def test_profile_update_validates_phone(client):
    a = register(client)
    assert a.patch("/auth/me", {"country": "NG", "phone": "12345"}).status_code == 422
    r = a.patch("/auth/me", {"country": "ng", "phone": "08012345678", "expected_salary_day": 31})
    assert r.status_code == 200
    assert r.json()["country"] == "NG"
    assert r.json()["expected_salary_day"] == 31


def test_protected_routes_require_auth(client):
    for path in ["/dashboard", "/wallets", "/transactions", "/admin/users"]:
        assert client.get(API + path).status_code == 401
