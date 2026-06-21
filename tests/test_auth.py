import unittest
import asyncio

try:
    from fastapi.testclient import TestClient
    HAS_FASTAPI_TESTCLIENT = True
except ModuleNotFoundError:
    from test_depth_one import _install_import_stubs

    _install_import_stubs()
    TestClient = None
    HAS_FASTAPI_TESTCLIENT = False

import main
from schemas import CrawlRequest, ExtractRequest


class AuthDependencyUnitTests(unittest.TestCase):
    def setUp(self):
        self.original_decode = main.decode_session_token
        self.original_admin_emails = set(main.ADMIN_EMAILS)
        main.ADMIN_EMAILS.clear()
        main._approved_users.clear()
        main._pending_users.clear()

    def tearDown(self):
        main.decode_session_token = self.original_decode
        main.ADMIN_EMAILS.clear()
        main.ADMIN_EMAILS.update(self.original_admin_emails)
        main._approved_users.clear()
        main._pending_users.clear()

    def test_missing_bearer_credentials_are_rejected(self):
        with self.assertRaises(main.HTTPException) as raised:
            asyncio.run(main.require_approved_user(None))
        self.assertEqual(raised.exception.status_code, 401)

    def test_invalid_session_is_rejected(self):
        main.decode_session_token = lambda _token: None
        with self.assertRaises(main.HTTPException) as raised:
            main._approved_identity_from_token("invalid")
        self.assertEqual(raised.exception.status_code, 401)

    def test_pending_session_is_rejected(self):
        main.decode_session_token = lambda _token: {
            "email": "pending@example.com",
            "name": "Pending User",
        }
        with self.assertRaises(main.HTTPException) as raised:
            main._approved_identity_from_token("pending-token")
        self.assertEqual(raised.exception.status_code, 403)

    def test_approved_session_returns_lightweight_identity(self):
        email = "approved@example.com"
        main._approved_users[email] = {
            "email": email,
            "name": "Approved User",
            "approved_at": "2026-06-21T00:00:00+00:00",
            "is_admin": False,
        }
        main.decode_session_token = lambda _token: {
            "email": email,
            "name": "Stale Token Name",
            "is_admin": True,
        }
        identity = main._approved_identity_from_token("approved-token")
        self.assertEqual(identity["user_id"], email)
        self.assertEqual(identity["email"], email)
        self.assertEqual(identity["name"], "Approved User")
        self.assertFalse(identity["is_admin"])

    def test_current_admin_configuration_controls_admin_access(self):
        user = {
            "user_id": "user@example.com",
            "email": "user@example.com",
            "name": "User",
            "is_admin": False,
        }
        with self.assertRaises(main.HTTPException) as raised:
            asyncio.run(main.require_admin_user(user))
        self.assertEqual(raised.exception.status_code, 403)

    def test_extraction_schemas_accept_current_frontend_payload(self):
        payload = {
            "url": "https://www.lcca.ac.uk/courses/",
            "debug": True,
            "extractionMode": "catalog",
            "extract_details": True,
            "max_detail_pages": 10,
            "include_non_award_short_courses": False,
        }
        extract_request = ExtractRequest(**payload)
        crawl_request = CrawlRequest(
            **payload,
            return_partial_on_timeout=True,
        )
        self.assertIsNone(extract_request.password)
        self.assertIsNone(crawl_request.password)
        self.assertTrue(extract_request.extract_details)
        self.assertEqual(crawl_request.extractionMode, "catalog")


@unittest.skipUnless(
    HAS_FASTAPI_TESTCLIENT,
    "FastAPI test client dependencies are not installed",
)
class AuthMigrationTests(unittest.TestCase):
    def setUp(self):
        self.original_session_secret = main.SESSION_SECRET
        self.original_admin_emails = set(main.ADMIN_EMAILS)
        main.SESSION_SECRET = "test-session-secret"
        main.ADMIN_EMAILS.clear()
        main._approved_users.clear()
        main._pending_users.clear()
        self.client = TestClient(main.app)

    def tearDown(self):
        main.SESSION_SECRET = self.original_session_secret
        main.ADMIN_EMAILS.clear()
        main.ADMIN_EMAILS.update(self.original_admin_emails)
        main._approved_users.clear()
        main._pending_users.clear()

    def token_for(self, email, *, name="Test User", is_admin=False):
        return main.create_session_token(email, name, is_admin)

    def approve(self, email, *, name="Test User", is_admin=False):
        main._approved_users[email] = {
            "email": email,
            "name": name,
            "approved_at": "2026-06-21T00:00:00+00:00",
            "is_admin": is_admin,
        }

    def test_missing_auth_is_rejected_before_crawl_handler(self):
        response = self.client.post(
            "/crawl",
            json={"url": "https://example.edu", "debug": False},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"], "Bearer session token required.")

    def test_invalid_token_is_rejected(self):
        response = self.client.post(
            "/crawl",
            headers={"Authorization": "Bearer invalid-token"},
            json={"url": "https://example.edu", "debug": False},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"], "Session expired or invalid.")

    def test_pending_user_is_rejected(self):
        email = "pending@example.com"
        main._pending_users[email] = {
            "email": email,
            "requested_at": "2026-06-21T00:00:00+00:00",
        }
        response = self.client.post(
            "/crawl",
            headers={"Authorization": f"Bearer {self.token_for(email)}"},
            json={"url": "https://example.edu", "debug": False},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("pending approval", response.json()["detail"])

    def test_approved_session_without_password_reaches_crawl_handler(self):
        email = "approved@example.com"
        self.approve(email)
        response = self.client.post(
            "/crawl",
            headers={"Authorization": f"Bearer {self.token_for(email)}"},
            json={
                "url": "https://example.edu",
                "debug": False,
                "extractionMode": "catalog",
                "extract_details": True,
                "max_detail_pages": 10,
                "include_non_award_short_courses": False,
                "return_partial_on_timeout": True,
            },
        )
        self.assertNotEqual(response.status_code, 400)
        self.assertNotIn(
            "Full production depth-1 extraction is not implemented yet",
            str(response.json()),
        )

    def test_openapi_declares_bearer_security(self):
        schema = main.app.openapi()
        security_schemes = schema["components"]["securitySchemes"]
        self.assertEqual(security_schemes["HTTPBearer"]["scheme"], "bearer")
        for path, method in [
            ("/render", "post"),
            ("/extract", "post"),
            ("/crawl", "post"),
            ("/admin/pending", "get"),
            ("/admin/approved", "get"),
            ("/admin/approve", "post"),
            ("/admin/reject", "post"),
        ]:
            self.assertIn(
                {"HTTPBearer": []},
                schema["paths"][path][method]["security"],
            )

    def test_cors_allows_authorization_and_content_type(self):
        response = self.client.options(
            "/crawl",
            headers={
                "Origin": "https://www.uniscrape.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization, Content-Type",
            },
        )
        self.assertEqual(response.status_code, 200)
        allowed = response.headers["access-control-allow-headers"].lower()
        self.assertIn("authorization", allowed)
        self.assertIn("content-type", allowed)

    def test_admin_routes_reject_non_admin_and_accept_admin(self):
        user_email = "user@example.com"
        self.approve(user_email)
        non_admin = self.client.get(
            "/admin/pending",
            headers={"Authorization": f"Bearer {self.token_for(user_email)}"},
        )
        self.assertEqual(non_admin.status_code, 403)

        admin_email = "admin@example.com"
        main.ADMIN_EMAILS.add(admin_email)
        admin = self.client.get(
            "/admin/pending",
            headers={
                "Authorization": (
                    f"Bearer {self.token_for(admin_email, is_admin=True)}"
                )
            },
        )
        self.assertEqual(admin.status_code, 200)
        self.assertEqual(admin.json(), [])


if __name__ == "__main__":
    unittest.main()
