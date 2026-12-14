import os
import unittest
from unittest.mock import patch

import app as powerconnect


class PowerConnectTests(unittest.TestCase):
    def setUp(self):
        self.client = powerconnect.app.test_client()

    def test_public_and_admin_pages_are_served(self):
        public = self.client.get("/")
        admin = self.client.get("/admin")
        self.addCleanup(public.close)
        self.addCleanup(admin.close)
        self.assertEqual(public.status_code, 200)
        self.assertIn(b"Live outage map", public.data)
        self.assertEqual(admin.status_code, 200)
        self.assertIn(b"Outage management", admin.data)

    def test_stylesheet_and_scripts_are_served(self):
        for path in ("/styles.css", "/script.js", "/admin.js"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.addCleanup(response.close)
                self.assertEqual(response.status_code, 200)

    def test_admin_api_requires_a_session(self):
        with patch.object(powerconnect, "ensure_schema"):
            response = self.client.get("/api/admin/overview")
        self.assertEqual(response.status_code, 401)

    def test_admin_login_sets_an_authenticated_session(self):
        previous_secret = powerconnect.app.config["SECRET_KEY"]
        powerconnect.app.config["SECRET_KEY"] = "test-only-secret"
        self.addCleanup(powerconnect.app.config.__setitem__, "SECRET_KEY", previous_secret)
        with patch.object(powerconnect, "ensure_schema"):
            with patch.dict(os.environ, {"ADMIN_USERNAME": "demo", "ADMIN_PASSWORD": "safe-test-password"}):
                response = self.client.post(
                    "/api/admin/login",
                    json={"username": "demo", "password": "safe-test-password"},
                )
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertIn("session=", response.headers.get("Set-Cookie", ""))

    def test_report_rejects_invalid_phone_before_database_write(self):
        with patch.object(powerconnect, "ensure_schema"):
            response = self.client.post(
                "/api/reports",
                data={
                    "name": "Demo Resident",
                    "mobile": "not-a-phone",
                    "area": "Demo Area",
                    "issue": "Complete outage",
                    "time": "2026-12-14T12:00:00Z",
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"valid phone number", response.data)

    def test_datetime_accepts_timezone_aware_iso_values(self):
        parsed = powerconnect.parse_datetime("2026-12-14T12:00:00+05:30", "Failure time")
        self.assertEqual(parsed.utcoffset().total_seconds(), 19800)

    def test_unconfigured_database_returns_clear_service_error(self):
        with patch.object(powerconnect, "ensure_schema", side_effect=RuntimeError("DATABASE_URL is not configured.")):
            with patch.dict(os.environ, {"ADMIN_USERNAME": "demo", "ADMIN_PASSWORD": "demo"}):
                response = self.client.post(
                    "/api/admin/login",
                    json={"username": "demo", "password": "demo"},
                )
        self.assertEqual(response.status_code, 503)
        self.assertIn(b"not configured correctly", response.data)


if __name__ == "__main__":
    unittest.main()
