"""Authentication, first-login bootstrap, roles, LDAPS (AD), and OIDC.

Every test runs on its own scratch Turso database and scratch `.env` file, so
nothing touches a real installation and the entire suite runs offline without
needing PostgreSQL, an Active Directory server, or an OIDC identity provider.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlparse

import httpx2
import ldap3
import pytest
from fastapi.testclient import TestClient
from ldap3.core.exceptions import LDAPBindError
from sqlalchemy import select

from lcf.core.config import reload, settings
from lcf.core.db import session
from lcf.models.tables import AppUser, Event
from lcf.services import auth, directory, doc_types, documents, oidc
from lcf.web.app import app
from lcf.web.auth import SESSION_COOKIE

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASSWORD = "correct horse battery"


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    """A freshly migrated scratch Turso DB and scratch `.env` for one test."""
    db_path = tmp_path / "lcf.db"
    env_path = tmp_path / ".env"
    db_url = f"sqlite+aioturso:///{db_path}"
    env_path.write_text(f"LCF_DB_URL={db_url}\n", encoding="utf-8")

    res = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=os.environ | {"LCF_DB_URL": db_url, "LCF_ENV_FILE": str(env_path)},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr

    # Isolate every auth-related env var so the developer's shell never leaks in.
    for key in (
        "LCF_DB_URL",
        "LCF_ENV_FILE",
        "LCF_STORAGE_DIR",
        "LCF_S3_ENDPOINT",
        "LCF_LOGIN_METHOD",
        "LCF_LOCAL_LOGIN",
        "LCF_LDAP_URL",
        "LCF_LDAP_BIND_TEMPLATE",
        "LCF_LDAP_BASE_DN",
        "LCF_LDAP_SEARCH_BIND_DN",
        "LCF_LDAP_SEARCH_BIND_PASSWORD",
        "LCF_LDAP_ADMIN_GROUP",
        "LCF_LDAP_RULE_BUILDER_GROUP",
        "LCF_OIDC_ISSUER",
        "LCF_OIDC_CLIENT_ID",
        "LCF_OIDC_CLIENT_SECRET",
        "LCF_OIDC_ADMIN_GROUP",
        "LCF_OIDC_RULE_BUILDER_GROUP",
        "LCF_PUBLIC_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("LCF_ENV_FILE", str(env_path))
    monkeypatch.setenv("LCF_STORAGE_DIR", str(tmp_path / "storage"))
    reload()
    yield tmp_path, env_path
    monkeypatch.undo()
    reload()


def _bootstrap_admin(client: TestClient, username: str = "admin", password: str = PASSWORD):
    r = client.post(
        "/setup/admin",
        data={
            "username": username,
            "display_name": "Initial Admin",
            "password": password,
            "password_confirm": password,
        },
        follow_redirects=False,
    )
    assert r.status_code == 200
    assert SESSION_COOKIE in r.cookies
    return r


# --- Pure unit checks --------------------------------------------------------


def test_password_hash_and_verify():
    stored = auth.hash_password(PASSWORD)
    assert stored.startswith("scrypt$")
    assert PASSWORD not in stored
    assert auth.verify_password(PASSWORD, stored)
    assert not auth.verify_password(PASSWORD + "!", stored)
    assert not auth.verify_password(PASSWORD, "not-a-hash")


@pytest.mark.parametrize(
    "bad_name", ["*", "anna)(uid=*", "a,b", "a b", "", "x" * 105, "anna\x00", "a/b", "a\\b"]
)
def test_unsafe_usernames_are_rejected(bad_name):
    assert auth.normalize_username(bad_name) is None


@pytest.mark.parametrize(
    ("display_name", "username", "expected"),
    [
        ("Anna Keller", "anna", "AK"),
        ("head.pumps@corp.example", "head.pumps", "HP"),
        ("", "admin", "AD"),
        ("Roger", "roger", "RO"),
    ],
)
def test_user_initials(display_name, username, expected):
    import uuid

    u = auth.User(
        id=uuid.uuid4(),
        source="local",
        username=username,
        display_name=display_name,
        is_admin=False,
        is_rule_builder=False,
        groups=frozenset(),
    )
    assert u.initials == expected


# --- First-login bootstrap, sessions, logout & rate limiting -----------------


def test_unbootstrapped_installation_diverts_to_setup_and_locks_down_after_first_admin(auth_env):
    with TestClient(app, follow_redirects=False) as c:
        # Before any user exists, `/` and `/login` redirect to `/setup#step-admin`.
        assert c.get("/").headers["location"] == "/setup#step-admin"
        assert c.get("/login").headers["location"] == "/setup#step-admin"
        assert c.get("/healthz").status_code == 200
        assert c.get("/readyz").status_code == 200
        assert c.get("/setup").status_code == 200

        # Mismatched passwords are refused.
        bad = c.post(
            "/setup/admin",
            data={
                "username": "admin",
                "password": PASSWORD,
                "password_confirm": PASSWORD + "x",
            },
        )
        assert "do not match" in bad.text
        assert SESSION_COOKIE not in bad.cookies

        # Creating the initial admin signs them in automatically.
        created = _bootstrap_admin(c)
        assert "signed in as admin" in created.text
        assert c.get("/").status_code == 200
        assert c.get("/admin/auth").status_code == 200

        # Replaying `/setup/admin` is refused once an account exists.
        replay = c.post(
            "/setup/admin",
            data={
                "username": "admin2",
                "password": PASSWORD,
                "password_confirm": PASSWORD,
            },
        )
        assert "already exists" in replay.text

    # An unauthenticated browser is now redirected to `/login` for `/`, `/admin`, and `/setup`.
    with TestClient(app, follow_redirects=False) as anon:
        assert anon.get("/").headers["location"] == "/login"
        assert anon.get("/setup").headers["location"] == "/login?next=%2Fsetup"
        assert anon.get("/admin/auth").headers["location"] == "/login?next=%2Fadmin%2Fauth"
        # HTMX requests get HX-Redirect instead of a 303 page swap.
        hx = anon.get("/admin", headers={"HX-Request": "true"})
        assert hx.status_code == 204
        assert hx.headers["HX-Redirect"] == "/login?next=%2Fadmin"


def test_login_logout_and_rate_limiting(auth_env, monkeypatch):
    monkeypatch.setenv("LCF_LOGIN_MAX_FAILURES", "3")
    reload()

    with TestClient(app, follow_redirects=False) as c:
        _bootstrap_admin(c)
        c.post("/logout")
        assert c.get("/").status_code == 303

        # Three wrong attempts trigger 429 on the fourth.
        for _ in range(3):
            r = c.post("/login", data={"username": "admin", "password": "wrong-password"})
            assert r.status_code == 401
        blocked = c.post("/login", data={"username": "admin", "password": PASSWORD})
        assert blocked.status_code == 429
        assert "Too many failed" in blocked.text


async def test_role_gating_and_actor_attribution(auth_env, spec_4d):
    with TestClient(app, follow_redirects=False) as admin_client:
        _bootstrap_admin(admin_client)
        # Create a creator (neither admin nor rule builder) and a rule builder.
        r1 = admin_client.post(
            "/admin/auth/users",
            data={
                "username": "carla",
                "display_name": "Carla Creator",
                "password": PASSWORD,
            },
        )
        assert r1.status_code == 200 and "Created local account carla" in r1.text
        r2 = admin_client.post(
            "/admin/auth/users",
            data={
                "username": "rudi",
                "display_name": "Rudi Builder",
                "password": PASSWORD,
                "is_rule_builder": "1",
            },
        )
        assert r2.status_code == 200 and "Created local account rudi" in r2.text

    async with session() as s:
        await doc_types.publish(s, spec_4d)

    # Creator: can create/edit documents and read doc types; blocked from admin/setup/authoring.
    with TestClient(app, follow_redirects=False) as creator:
        login = creator.post("/login", data={"username": "carla", "password": PASSWORD})
        assert login.status_code == 303
        assert creator.get("/").status_code == 200
        assert creator.get("/evidence").status_code == 200
        assert creator.get("/doc-types").status_code == 200
        assert creator.get("/admin").status_code == 403
        assert creator.get("/admin/auth").status_code == 403
        assert creator.get("/setup").status_code == 403
        assert creator.get("/doc-types/new").status_code == 403
        assert creator.post("/doc-types/drafts", data={"title": "Sneaky"}).status_code == 403

        # Saving a block attributes the revision to `carla`.
        created_doc = creator.post("/documents", data={"doc_type": spec_4d.id, "title": "My 4D"})
        assert created_doc.status_code == 303
        doc_path = created_doc.headers["location"].removesuffix("/guide")
        doc_id = doc_path.rsplit("/", 1)[-1]
        saved = creator.post(
            f"{doc_path}/sections/d2_problem/blocks/description",
            data={"value": "Observed crack on housing flange."},
        )
        assert saved.status_code == 200

    async with session() as s:
        import uuid

        revs = await documents.revisions(s, uuid.UUID(doc_id), "d2_problem", "description")
        assert len(revs) == 1
        assert revs[0].actor == "carla"

    # Rule builder: can open /doc-types/new and create drafts, still blocked from /admin and /setup.
    with TestClient(app, follow_redirects=False) as rb:
        assert rb.post("/login", data={"username": "rudi", "password": PASSWORD}).status_code == 303
        assert rb.get("/doc-types/new").status_code == 200
        assert rb.post("/doc-types/drafts", data={"title": "Audit"}).status_code == 303
        assert rb.get("/admin").status_code == 403
        assert rb.get("/setup").status_code == 403


async def test_cannot_disable_or_demote_last_admin(auth_env):
    with TestClient(app, follow_redirects=False) as c:
        _bootstrap_admin(c)
        async with session() as s:
            admin_row = await s.scalar(select(AppUser).where(AppUser.username == "admin"))
            assert admin_row is not None
            admin_id = admin_row.id

        r = c.post(f"/admin/auth/users/{admin_id}/status", data={"disabled": "1"})
        assert "last active administrator" in r.text

        r2 = c.post(f"/admin/auth/users/{admin_id}/roles", data={})
        assert "last active admin" in r2.text


# --- LDAPS (Active Directory), offline via ldap3 MOCK_SYNC -------------------


@pytest.fixture
def mock_ldap(auth_env, monkeypatch):
    server = ldap3.Server("mock")
    dit = ldap3.Connection(server, client_strategy=ldap3.MOCK_SYNC).strategy

    dit.add_entry("dc=corp,dc=test", {"objectClass": ["domain", "top"], "dc": "corp"})
    dit.add_entry(
        "ou=groups,dc=corp,dc=test", {"objectClass": ["organizationalUnit", "top"], "ou": "groups"}
    )
    dit.add_entry(
        "cn=lcf-admins,ou=groups,dc=corp,dc=test",
        {"objectClass": ["group", "top"], "cn": "lcf-admins"},
    )
    dit.add_entry(
        "cn=lcf-builders,ou=groups,dc=corp,dc=test",
        {"objectClass": ["group", "top"], "cn": "lcf-builders"},
    )
    dit.add_entry(
        "cn=svc-lcf,dc=corp,dc=test",
        {"objectClass": ["person", "top"], "cn": "svc-lcf", "userPassword": "svc-secret-password"},
    )
    dit.add_entry(
        "cn=alice,dc=corp,dc=test",
        {
            "objectClass": ["user", "person", "top"],
            "sAMAccountName": "alice",
            "displayName": "Alice Admin",
            "userPassword": "alice-ad-password",
            "memberOf": [
                "CN=LCF-Admins,OU=Groups,DC=corp,DC=test",
                "CN=Engineering,OU=Groups,DC=corp,DC=test",
            ],
        },
    )
    dit.add_entry(
        "cn=bob,dc=corp,dc=test",
        {
            "objectClass": ["user", "person", "top"],
            "sAMAccountName": "bob",
            "displayName": "Bob Creator",
            "userPassword": "bob-ad-password",
            "memberOf": ["CN=Engineering,OU=Groups,DC=corp,DC=test"],
        },
    )

    def fake_server(d, *, search_bind_password=None):
        if problems := d.problems(search_bind_password=search_bind_password):
            raise ValueError(directory.describe(problems))
        return server

    def fake_probe(srv, d):
        return None

    def fake_connection(srv, user, password, d):
        # Map UPN-style `alice@corp.test` to mock DN for testing AD bind templates.
        dn = f"cn={user.split('@')[0]},dc=corp,dc=test" if "@" in user else user
        conn = ldap3.Connection(server, user=dn, password=password, client_strategy=ldap3.MOCK_SYNC)
        if not conn.bind():
            raise LDAPBindError("invalid credentials")
        return conn

    monkeypatch.setattr(directory, "_server", fake_server)
    monkeypatch.setattr(directory, "_probe", fake_probe)
    monkeypatch.setattr(directory, "_connection", fake_connection)
    return dit


def test_ldaps_quick_test_test_login_and_in_app_save(auth_env, mock_ldap):
    _, env_path = auth_env
    ldap_form = {
        "method": "ldap",
        "local_login_present": "1",
        "local_login": "1",
        "url": "ldaps://dc.corp.test:636",
        "bind_template": "{username}@corp.test",
        "base_dn": "dc=corp,dc=test",
        "user_attribute": "sAMAccountName",
        "display_name_attribute": "displayName",
        "search_bind_dn": "cn=svc-lcf,dc=corp,dc=test",
        "search_bind_password": "svc-secret-password",
        "admin_group": "CN=LCF-Admins,OU=Groups,DC=corp,DC=test",
        "rule_builder_group": "CN=LCF-Builders,OU=Groups,DC=corp,DC=test",
        "timeout_s": "10",
    }

    with TestClient(app, follow_redirects=False) as c:
        _bootstrap_admin(c)

        # Quick test with unsaved settings & unsaved lookup password -> all green!
        check_ok = c.post("/admin/auth/check", data=ldap_form)
        assert check_ok.status_code == 200
        assert "Everything looks good" in check_ok.text
        assert "Connected over TLS" in check_ok.text
        assert "Bound as cn=svc-lcf,dc=corp,dc=test" in check_ok.text

        # Quick test with wrong lookup password -> unmistakable failure at Lookup account!
        check_bad = c.post("/admin/auth/check", data={**ldap_form, "search_bind_password": "wrong"})
        assert "Action needed" in check_bad.text
        assert "refused" in check_bad.text

        # Test AD login with unsaved settings -> proves bind template, entry, groups & roles!
        test_alice = c.post(
            "/admin/auth/test-ldap",
            data={**ldap_form, "test_username": "alice", "test_password": "alice-ad-password"},
        )
        assert "Everything looks good" in test_alice.text
        assert "Alice Admin" in test_alice.text
        assert "Administrator" in test_alice.text

        # Save settings -> writes lookup password to .env (0600) and config to DB.
        saved = c.post("/admin/auth/save", data=ldap_form)
        assert saved.status_code == 200
        assert "Saved" in saved.text
        assert settings().ldap_search_bind_password == "svc-secret-password"
        assert (env_path.stat().st_mode & 0o777) == 0o600

    # Real LDAPS sign-in as Alice (admin) and Bob (creator, not rule builder).
    with TestClient(app, follow_redirects=False) as alice_client:
        r = alice_client.post("/login", data={"username": "alice", "password": "alice-ad-password"})
        assert r.status_code == 303
        assert alice_client.get("/admin/auth").status_code == 200

    with TestClient(app, follow_redirects=False) as bob_client:
        r = bob_client.post("/login", data={"username": "bob", "password": "bob-ad-password"})
        assert r.status_code == 303
        assert bob_client.get("/").status_code == 200
        assert bob_client.get("/admin").status_code == 403
        assert bob_client.get("/doc-types/new").status_code == 403


# --- OIDC, offline via httpx2.MockTransport ----------------------------------

ISSUER = "https://idp.test/realms/lcf"


def _jwt(claims: dict) -> str:
    def part(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256'})}.{part(claims)}.sig"


class MockIdP:
    def __init__(self):
        self.issuer = ISSUER
        self.secret = "oidc-super-secret"
        self.nonce: str | None = None
        self.wrong_nonce = False
        self.groups = ["/lcf-admins", "/qm"]
        self.token_requests: list[dict] = []
        self.html_error = False

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return httpx2.Response(
                200,
                json={
                    "issuer": self.issuer,
                    "authorization_endpoint": f"{ISSUER}/auth",
                    "token_endpoint": f"{ISSUER}/token",
                    "userinfo_endpoint": f"{ISSUER}/userinfo",
                },
            )
        if url == f"{ISSUER}/token" and self.html_error:
            return httpx2.Response(502, text="<html>Bad Gateway</html>")
        if url == f"{ISSUER}/token":
            form = parse_qs(request.content.decode())
            self.token_requests.append(form)
            creds = base64.b64decode(request.headers["authorization"].split()[1]).decode()
            client_id, _, secret = creds.partition(":")
            if (client_id, secret) != ("lcf", self.secret):
                return httpx2.Response(401, json={"error": "invalid_client"})
            if form.get("grant_type") == ["client_credentials"]:
                return httpx2.Response(400, json={"error": "unauthorized_client"})
            claims = {
                "iss": self.issuer,
                "aud": "lcf",
                "sub": "u-42",
                "exp": time.time() + 300,
                "nonce": "wrong" if self.wrong_nonce else self.nonce,
                "preferred_username": "Clara",
                "name": "Clara OIDC",
            }
            return httpx2.Response(200, json={"id_token": _jwt(claims), "access_token": "at"})
        if url == f"{ISSUER}/userinfo":
            return httpx2.Response(200, json={"sub": "u-42", "groups": self.groups})
        return httpx2.Response(404)


@pytest.fixture
def mock_idp(auth_env, monkeypatch):
    idp = MockIdP()
    monkeypatch.setattr(
        oidc, "_client", lambda d: httpx2.Client(transport=httpx2.MockTransport(idp.handle))
    )
    return idp


def _authorize(idp: MockIdP, authorize_url: str) -> str:
    query = parse_qs(urlparse(authorize_url).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["https://lcf.test/auth/oidc/callback"]
    idp.nonce = query["nonce"][0]
    return query["state"][0]


def test_oidc_quick_test_interactive_test_and_real_sign_in(auth_env, mock_idp):
    oidc_form = {
        "method": "oidc",
        "local_login_present": "1",
        "local_login": "1",
        "oidc_issuer": ISSUER,
        "oidc_client_id": "lcf",
        "oidc_client_secret": "oidc-super-secret",
        "public_url": "https://lcf.test",
        "oidc_scopes": "openid profile email",
        "oidc_username_claim": "preferred_username",
        "oidc_display_name_claim": "name",
        "oidc_groups_claim": "groups",
        "oidc_admin_group": "/lcf-admins",
        "oidc_rule_builder_group": "/lcf-builders",
    }

    with TestClient(app, follow_redirects=False) as c:
        _bootstrap_admin(c)

        # Quick test with unsaved client secret -> all 3 steps green!
        ok = c.post("/admin/auth/check", data=oidc_form)
        assert ok.status_code == 200
        assert "Everything looks good" in ok.text
        assert "https://lcf.test/auth/oidc/callback" in ok.text

        # Quick test with wrong secret -> fails clearly at Client credentials!
        bad = c.post("/admin/auth/check", data={**oidc_form, "oidc_client_secret": "wrong"})
        assert "Action needed" in bad.text
        assert "refused" in bad.text

        # Interactive OIDC test login with unsaved settings & unsaved secret:
        # completes without replacing the admin's session!
        started = c.post("/admin/auth/test-oidc", data=oidc_form)
        assert started.status_code == 200
        state = _authorize(mock_idp, started.json()["url"])
        cb = c.get(f"/auth/oidc/callback?state={state}&code=c1")
        assert cb.status_code == 303
        assert cb.headers["location"] == f"/admin/auth/oidc-test?state={state}"
        assert SESSION_COOKIE not in cb.cookies
        assert mock_idp.token_requests[-1]["code_verifier"][0]

        result_partial = c.get(f"/admin/auth/oidc-test/{state}")
        assert result_partial.status_code == 200
        assert "Everything looks good" in result_partial.text
        assert "clara" in result_partial.text
        assert "Administrator" in result_partial.text

        # Save OIDC settings (stores client secret in .env, config in DB).
        saved = c.post("/admin/auth/save", data=oidc_form)
        assert "Saved" in saved.text
        assert settings().oidc_client_secret == "oidc-super-secret"

    # Real OIDC login flow in a fresh browser:
    with TestClient(app, follow_redirects=False) as browser:
        login_page = browser.get("/login")
        assert "Sign in with SSO (OIDC)" in login_page.text

        go = browser.get("/auth/oidc/login")
        assert go.status_code == 303
        state = _authorize(mock_idp, go.headers["location"])

        # Login CSRF: another browser presenting this state is refused.
        with TestClient(app, follow_redirects=False) as victim:
            csrf = victim.get(f"/auth/oidc/callback?state={state}&code=c1")
            assert csrf.headers["location"] == "/login?error=oidc"
            assert SESSION_COOKIE not in csrf.cookies

        # Original browser succeeds and lands signed in as Clara (admin).
        done = browser.get(f"/auth/oidc/callback?state={state}&code=c1")
        assert done.status_code == 303
        assert done.headers["location"] == "/"
        assert SESSION_COOKIE in done.cookies
        assert browser.get("/admin/auth").status_code == 200

        # State cannot be replayed.
        replay = browser.get(f"/auth/oidc/callback?state={state}&code=c1")
        assert replay.headers["location"] == "/login?error=oidc"


@pytest.mark.parametrize("tamper", ["wrong_nonce", "wrong_issuer", "html_error"])
async def test_oidc_rejects_bad_token_or_provider_error(auth_env, mock_idp, tamper):
    with TestClient(app, follow_redirects=False) as c:
        _bootstrap_admin(c)
        c.post(
            "/admin/auth/save",
            data={
                "method": "oidc",
                "local_login_present": "1",
                "local_login": "1",
                "oidc_issuer": ISSUER,
                "oidc_client_id": "lcf",
                "oidc_client_secret": "oidc-super-secret",
                "public_url": "https://lcf.test",
            },
        )

    with TestClient(app, follow_redirects=False) as browser:
        state = _authorize(mock_idp, browser.get("/auth/oidc/login").headers["location"])
        if tamper == "wrong_nonce":
            mock_idp.wrong_nonce = True
        elif tamper == "wrong_issuer":
            mock_idp.issuer = "https://evil.test/realms/lcf"
        else:
            mock_idp.html_error = True
        r = browser.get(f"/auth/oidc/callback?state={state}&code=c1")
        assert r.headers["location"] == "/login?error=oidc"
        assert SESSION_COOKIE not in r.cookies

    async with session() as s:
        latest = await s.scalar(
            select(Event).where(Event.kind == "auth.login").order_by(Event.at.desc()).limit(1)
        )
        assert latest is not None and latest.ok is False


def test_switching_auth_method_preserves_other_methods_settings(auth_env):
    with TestClient(app, follow_redirects=False) as c:
        _bootstrap_admin(c)
        r1 = c.post(
            "/admin/auth/save",
            data={
                "method": "ldap",
                "local_login_present": "1",
                "local_login": "1",
                "url": "ldaps://dc.corp.test:636",
                "bind_template": "{username}@corp.test",
                "base_dn": "dc=corp,dc=test",
            },
        )
        assert "Saved" in r1.text

        r2 = c.post(
            "/admin/auth/save",
            data={
                "method": "oidc",
                "local_login_present": "1",
                "local_login": "1",
                "oidc_issuer": ISSUER,
                "oidc_client_id": "lcf",
                "oidc_client_secret": "s3cr3t",
                "public_url": "https://lcf.test",
            },
        )
        assert "Saved" in r2.text

        # Reloading `/admin/auth` still shows the saved LDAPS URL and Base DN!
        page_html = c.get("/admin/auth").text
        assert "ldaps://dc.corp.test:636" in page_html
        assert "dc=corp,dc=test" in page_html
        assert ISSUER in page_html
