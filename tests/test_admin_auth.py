import os
import tempfile
import unittest

os.environ["TRIBBLE_SKIP_AUTO_APP"] = "1"

from werkzeug.security import generate_password_hash

from backend import admin_auth
from backend.app import create_app
from backend.extensions import db


class AdminAuthTest(unittest.TestCase):
    def setUp(self):
        db_file = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        db_file.close()
        self.db_path = db_file.name
        self.previous_database_url = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = f"sqlite:///{self.db_path}"
        os.environ.setdefault("JWT_SECRET", "test-jwt-secret")
        self.app = create_app(mode="admin")
        self.app.config.update(TESTING=True, ADMIN_USERNAME="admin", ADMIN_PASSWORD="s3nha-forte", ADMIN_PASSWORD_HASH="")
        self.client = self.app.test_client()
        admin_auth._failed_logins.clear()

    def tearDown(self):
        admin_auth._failed_logins.clear()
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        if self.previous_database_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self.previous_database_url
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _csrf(self):
        self.client.get("/admin/login")
        with self.client.session_transaction() as sess:
            return sess["admin_csrf_token"]

    def _login(self, username="admin", password="s3nha-forte", next_url=None):
        data = {"username": username, "password": password, "csrf_token": self._csrf()}
        if next_url:
            data["next"] = next_url
        return self.client.post("/admin/login", data=data)

    def test_admin_pages_redirect_to_login_when_anonymous(self):
        response = self.client.get("/admin/media-servers")
        self.assertEqual(302, response.status_code)
        self.assertIn("/admin/login?next=/admin/media-servers", response.headers["Location"])

    def test_admin_json_requests_return_401_when_anonymous(self):
        response = self.client.get("/admin/system-stats", headers={"X-Requested-With": "fetch"})
        self.assertEqual(401, response.status_code)

    def test_anonymous_post_is_rejected(self):
        csrf = self._csrf()
        response = self.client.post("/admin/media-servers/create", data={"name": "x", "csrf_token": csrf})
        self.assertEqual(302, response.status_code)
        self.assertIn("/admin/login", response.headers["Location"])

    def test_login_with_valid_credentials_grants_access(self):
        response = self._login(next_url="/admin/media-servers")
        self.assertEqual(302, response.status_code)
        self.assertTrue(response.headers["Location"].endswith("/admin/media-servers"))
        self.assertEqual(200, self.client.get("/admin/media-servers").status_code)

    def test_login_ignores_external_next_url(self):
        response = self._login(next_url="https://evil.example/")
        self.assertEqual(302, response.status_code)
        self.assertNotIn("evil.example", response.headers["Location"])

    def test_login_with_invalid_credentials_is_rejected(self):
        self.assertEqual(401, self._login(password="errada").status_code)
        self.assertEqual(302, self.client.get("/admin/media-servers").status_code)

    def test_login_with_password_hash(self):
        self.app.config.update(ADMIN_PASSWORD="", ADMIN_PASSWORD_HASH=generate_password_hash("hash-pw"))
        self.assertEqual(401, self._login(password="s3nha-forte").status_code)
        self.assertEqual(302, self._login(password="hash-pw").status_code)

    def test_login_disabled_without_configured_password(self):
        self.app.config.update(ADMIN_PASSWORD="", ADMIN_PASSWORD_HASH="")
        self.assertEqual(503, self._login().status_code)
        self.assertEqual(302, self.client.get("/admin/media-servers").status_code)

    def test_login_requires_csrf_token(self):
        self.client.get("/admin/login")
        response = self.client.post("/admin/login", data={"username": "admin", "password": "s3nha-forte"})
        self.assertEqual(302, response.status_code)
        self.assertIn("/admin/login", response.headers["Location"])
        with self.client.session_transaction() as sess:
            self.assertNotIn("admin_user", sess)

    def test_login_is_rate_limited_after_repeated_failures(self):
        for _ in range(admin_auth.LOGIN_MAX_FAILURES):
            self.assertEqual(401, self._login(password="errada").status_code)
        self.assertEqual(429, self._login().status_code)

    def test_authenticated_post_requires_csrf_token(self):
        self._login()
        data = {"name": "Srv", "public_url": "http://srv.example", "server_type": "panel"}
        response = self.client.post("/admin/media-servers/create", data=data)
        self.assertEqual(302, response.status_code)
        response = self.client.post(
            "/admin/media-servers/create",
            data=data,
            headers={"X-Requested-With": "fetch", "X-CSRFToken": "invalido"},
        )
        self.assertEqual(400, response.status_code)
        self.assertEqual(0, self._media_server_count())

    def _media_server_count(self):
        from backend.models import MediaServer

        with self.app.app_context():
            return MediaServer.query.count()

    def test_csrf_header_is_accepted(self):
        self._login()
        with self.client.session_transaction() as sess:
            token = sess["admin_csrf_token"]
        response = self.client.post(
            "/admin/media-servers/create",
            data={"name": "Srv", "public_url": "http://srv.example", "server_type": "panel"},
            headers={"X-CSRFToken": token},
        )
        self.assertEqual(302, response.status_code)
        self.assertEqual(1, self._media_server_count())

    def test_logout_clears_session(self):
        self._login()
        with self.client.session_transaction() as sess:
            token = sess["admin_csrf_token"]
        self.assertEqual(302, self.client.post("/admin/logout", data={"csrf_token": token}).status_code)
        self.assertEqual(302, self.client.get("/admin/media-servers").status_code)

    def test_login_and_logout_preserve_other_session_data(self):
        with self.client.session_transaction() as sess:
            sess["client_user_id"] = 42
        self._login()
        with self.client.session_transaction() as sess:
            self.assertEqual(42, sess["client_user_id"])
            token = sess["admin_csrf_token"]
        self.client.post("/admin/logout", data={"csrf_token": token})
        with self.client.session_transaction() as sess:
            self.assertEqual(42, sess["client_user_id"])
            self.assertNotIn("admin_user", sess)

    def test_pages_render_csrf_token_in_forms(self):
        self._login()
        html = self.client.get("/admin/media-servers/create").get_data(as_text=True)
        self.assertIn('name="csrf_token"', html)
        self.assertIn('name="csrf-token"', html)

    def test_admin_app_uses_dedicated_session_cookie(self):
        self.assertEqual("tribble_admin_session", self.app.config["SESSION_COOKIE_NAME"])

    def test_insecure_default_secret_key_is_replaced(self):
        previous = os.environ.get("SECRET_KEY")
        os.environ["SECRET_KEY"] = "dev-secret"
        try:
            app = create_app(mode="admin")
        finally:
            if previous is None:
                os.environ.pop("SECRET_KEY", None)
            else:
                os.environ["SECRET_KEY"] = previous
        self.assertNotIn(app.config["SECRET_KEY"], admin_auth.INSECURE_SECRET_KEYS)
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


if __name__ == "__main__":
    unittest.main()
