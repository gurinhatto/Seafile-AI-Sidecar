from memories.auth import token_cache


def test_login_returns_seafile_token(client, seafile, conn):
    seafile.add_user("ana", "pw", "ana@example.com")
    r = client.post("/memories/v1/auth/login", json={"username": "ana", "password": "pw"})
    assert r.status_code == 200
    assert r.json()["token"] == "tok-ana@example.com"
    row = conn.execute("SELECT * FROM users WHERE email = 'ana@example.com'").fetchone()
    assert row["token_enc"] and b"tok-ana" not in row["token_enc"]  # stored encrypted


def test_login_wrong_password(client, seafile):
    seafile.add_user("ana", "pw", "ana@example.com")
    r = client.post("/memories/v1/auth/login", json={"username": "ana", "password": "nope"})
    assert r.status_code == 401


def test_login_two_factor(client, seafile):
    seafile.add_user("ana", "pw", "ana@example.com", otp="123456")
    r = client.post("/memories/v1/auth/login", json={"username": "ana", "password": "pw"})
    assert r.status_code == 401 and r.json()["detail"] == "otp_required"
    assert r.headers["X-Seafile-OTP"] == "required"
    r = client.post("/memories/v1/auth/login", json={"username": "ana", "password": "pw", "otp": "123456"})
    assert r.status_code == 200


def test_login_other_server_refused(client, seafile):
    seafile.add_user("ana", "pw", "ana@example.com")
    r = client.post("/memories/v1/auth/login", json={"server": "https://evil.test", "username": "ana", "password": "pw"})
    assert r.status_code == 400


def test_token_from_seafile_app_is_accepted_and_cached(client, seafile):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    assert client.get("/memories/v1/auth/me", headers=h).json()["email"] == "ana@example.com"
    before = seafile.calls.count("/api2/account/info/")
    client.get("/memories/v1/auth/me", headers=h)
    assert seafile.calls.count("/api2/account/info/") == before  # cached


def test_missing_or_bad_token(client, seafile):
    assert client.get("/memories/v1/timeline").status_code == 401
    assert client.get("/memories/v1/timeline", headers={"Authorization": "Token nope"}).status_code == 401


def test_revoked_token_marks_user_for_relogin(client, seafile, conn):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    client.get("/memories/v1/auth/me", headers=h)
    del seafile.tokens[token]
    token_cache.clear()
    assert client.get("/memories/v1/auth/me", headers=h).status_code == 401
    row = conn.execute("SELECT needs_login, token_enc FROM users").fetchone()
    assert row["needs_login"] == 1 and row["token_enc"] is None


def test_seafile_down_answers_from_cache(client, seafile):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    client.get("/memories/v1/auth/me", headers=h)
    token_cache.clear()
    seafile.down = True
    r = client.get("/memories/v1/timeline", headers=h)
    assert r.status_code == 200 and r.headers["X-Seafile-Unreachable"] == "1"
    # A token never seen before cannot be checked.
    assert client.get("/memories/v1/timeline", headers={"Authorization": "Token other"}).status_code == 503


def test_logout_forgets_token(client, seafile, conn):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    assert client.post("/memories/v1/auth/logout", headers=h).status_code == 200
    assert conn.execute("SELECT token_enc FROM users").fetchone()["token_enc"] is None


def test_login_rate_limit(client, seafile, monkeypatch):
    seafile.add_user("ana", "pw", "ana@example.com")
    codes = [client.post("/memories/v1/auth/login", json={"username": "ana", "password": "x"}).status_code for _ in range(12)]
    assert 429 in codes
