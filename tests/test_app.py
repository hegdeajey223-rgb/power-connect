import io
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
        self.assertIn(b'name="house_identifier"', public.data)
        self.assertIn(b'name="supply_status"', public.data)
        self.assertIn(b"Power failure time", public.data)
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

    def test_admin_can_delete_report_without_deleting_outage(self):
        class Result:
            rowcount = 1

        class Connection:
            def __init__(self):
                self.executed = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, parameters):
                self.executed.append((query, parameters))
                return Result()

        connection = Connection()
        previous_secret = powerconnect.app.config["SECRET_KEY"]
        powerconnect.app.config["SECRET_KEY"] = "test-only-secret"
        self.addCleanup(powerconnect.app.config.__setitem__, "SECRET_KEY", previous_secret)
        with self.client.session_transaction() as admin_session:
            admin_session["admin_authenticated"] = True
        with patch.object(powerconnect, "ensure_schema"):
            with patch.object(powerconnect, "get_connection", return_value=connection):
                response = self.client.delete("/api/admin/reports/42")
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"deleted": True})
        self.assertEqual(
            connection.executed,
            [("DELETE FROM resident_reports WHERE id = %s", (42,))],
        )

    def test_admin_report_delete_requires_a_session(self):
        with patch.object(powerconnect, "ensure_schema"):
            response = self.client.delete("/api/admin/reports/42")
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

    def test_report_discards_personal_details_and_photo_before_database_write(self):
        class Result:
            def __init__(self, row=None):
                self.row = row

            def fetchone(self):
                return self.row

        class Connection:
            def __init__(self):
                self.statements = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, parameters=None):
                self.statements.append((query, parameters))
                if "SELECT id FROM outages" in query:
                    return Result()
                if "INSERT INTO outages" in query:
                    return Result({"id": 41})
                if "INSERT INTO resident_reports" in query:
                    return Result({"id": 42})
                raise AssertionError(f"Unexpected query: {query}")

        connection = Connection()
        with patch.object(powerconnect, "ensure_schema"):
            with patch.object(powerconnect, "get_connection", return_value=connection):
                response = self.client.post(
                    "/api/reports",
                    data={
                        "name": "Private Test Name",
                        "mobile": "+1 555 123 4567",
                        "area": "Demo Area",
                        "issue": "Complete outage",
                        "time": "2026-12-14T12:00:00Z",
                        "description": "Private test description",
                        "houses": "2",
                        "photo": (io.BytesIO(b"\xff\xd8\xfftest"), "photo.jpg", "image/jpeg"),
                    },
                )
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 201)
        report_query, report_values = next(
            (query, values) for query, values in connection.statements
            if "INSERT INTO resident_reports" in query
        )
        self.assertNotIn("Private Test Name", report_query)
        self.assertEqual(report_values[1:3], (None, None))
        self.assertEqual(report_values[6:], ("", None, None))
        self.assertNotIn("Private test description", repr(connection.statements))

    def test_registered_house_outage_updates_status_without_storing_contact(self):
        house = {
            "house_id": "H-101",
            "consumer_id": "C-101",
            "transformer_id": "T-1",
            "line_group": "LINE-A",
            "registered_mobile": "+1 555 123 4567",
            "area": "Demo Area",
        }

        class Result:
            rowcount = 1

            def __init__(self, row=None, rows=None):
                self.row = row
                self.rows = rows or []

            def fetchone(self):
                return self.row

            def fetchall(self):
                return self.rows

        class Connection:
            def __init__(self):
                self.statements = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, parameters=None):
                normalized_query = " ".join(query.split())
                self.statements.append((normalized_query, parameters))
                if "FROM houses h JOIN transformers" in normalized_query:
                    return Result(house)
                if normalized_query.startswith("SELECT id FROM outages"):
                    return Result({"id": 51})
                if "COUNT(*)::INTEGER AS count FROM houses" in normalized_query:
                    return Result({"count": 1})
                if normalized_query.startswith("SELECT 1 FROM houses"):
                    return Result({"exists": 1})
                if normalized_query.startswith("INSERT INTO resident_reports"):
                    return Result({"id": 71})
                return Result(rows=[])

        connection = Connection()
        with patch.object(powerconnect, "ensure_schema"):
            with patch.object(powerconnect, "get_connection", return_value=connection):
                response = self.client.post(
                    "/api/reports",
                    data={
                        "name": "Private Test Name",
                        "mobile": "+15551234567",
                        "house_identifier": "C-101",
                        "supply_status": "off",
                        "area": "",
                        "issue": "Complete outage",
                        "time": "2026-12-14T12:00",
                        "transformer_id": "",
                        "line_group": "",
                    },
                )
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["supply_status"], "off")
        house_update = next(
            (query, values) for query, values in connection.statements
            if query.startswith("UPDATE houses SET supply_status = 'off'")
        )
        self.assertEqual(house_update[1][1], "H-101")
        report_insert = next(
            (query, values) for query, values in connection.statements
            if query.startswith("INSERT INTO resident_reports")
        )
        self.assertEqual(report_insert[1][1:3], (None, None))
        self.assertNotIn("+15551234567", repr([
            (query, values) for query, values in connection.statements
            if query.startswith(("INSERT", "UPDATE"))
        ]))

    def test_registered_house_power_restoration_resolves_empty_line_outage(self):
        house = {
            "house_id": "H-101",
            "consumer_id": "C-101",
            "transformer_id": "T-1",
            "line_group": "LINE-A",
            "registered_mobile": "+1 555 123 4567",
            "area": "Demo Area",
        }

        class Result:
            rowcount = 1

            def __init__(self, row=None):
                self.row = row

            def fetchone(self):
                return self.row

        class Connection:
            def __init__(self):
                self.statements = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, parameters=None):
                normalized_query = " ".join(query.split())
                self.statements.append((normalized_query, parameters))
                if "FROM houses h JOIN transformers" in normalized_query:
                    return Result(house)
                if normalized_query.startswith("SELECT id FROM outages"):
                    return Result({"id": 51})
                if "COUNT(*)::INTEGER AS count FROM houses" in normalized_query:
                    return Result({"count": 0})
                return Result()

        connection = Connection()
        with patch.object(powerconnect, "ensure_schema"):
            with patch.object(powerconnect, "get_connection", return_value=connection):
                response = self.client.post(
                    "/api/reports",
                    data={
                        "name": "Private Test Name",
                        "mobile": "+1 555 123 4567",
                        "house_identifier": "H-101",
                        "supply_status": "on",
                    },
                )
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["supply_status"], "on")
        self.assertTrue(any("SET status = 'resolved'" in query for query, _ in connection.statements))
        self.assertTrue(any("notification_type" in query for query, _ in connection.statements))
        self.assertFalse(any(query.startswith("INSERT INTO resident_reports") for query, _ in connection.statements))

    def test_registered_house_status_rejects_unmatched_mobile(self):
        house = {
            "house_id": "H-101",
            "consumer_id": "C-101",
            "transformer_id": "T-1",
            "line_group": "LINE-A",
            "registered_mobile": "+1 555 123 4567",
            "area": "Demo Area",
        }

        class Result:
            def fetchone(self):
                return house

        class Connection:
            def __init__(self):
                self.statements = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, parameters=None):
                self.statements.append((query, parameters))
                return Result()

        connection = Connection()
        with patch.object(powerconnect, "ensure_schema"):
            with patch.object(powerconnect, "get_connection", return_value=connection):
                response = self.client.post(
                    "/api/reports",
                    data={
                        "name": "Demo Resident",
                        "mobile": "+1 555 000 0000",
                        "house_identifier": "H-101",
                        "supply_status": "off",
                        "issue": "Complete outage",
                        "time": "2026-12-14T12:00",
                    },
                )
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"do not match", response.data)
        self.assertEqual(len(connection.statements), 1)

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
