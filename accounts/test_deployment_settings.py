import os
import subprocess
import sys

from django.test import SimpleTestCase, TestCase


class DeploymentSettingsTests(SimpleTestCase):
    def load_settings(self, **overrides):
        env = os.environ.copy()
        env.update({
            "DJANGO_DEBUG": "False",
            "DJANGO_SECRET_KEY": "test-key-not-used-in-production-12345678901234567890",
            "DATABASE_URL": "postgresql://test:test@localhost/test",
            "REDIS_URL": "redis://localhost:6379/0",
            **overrides,
        })
        return subprocess.run(
            [sys.executable, "-c", "import config.settings"],
            env=env, capture_output=True, text=True, check=False,
        )

    def test_production_requires_secret_postgres_and_shared_cache(self):
        for variables in (
            {"DJANGO_SECRET_KEY": ""},
            {"DATABASE_URL": ""},
            {"DATABASE_URL": "invalid"},
            {"REDIS_URL": ""},
        ):
            with self.subTest(variables=variables):
                self.assertNotEqual(self.load_settings(**variables).returncode, 0)
        self.assertEqual(self.load_settings().returncode, 0)

    def test_development_still_requires_secret_but_can_use_sqlite(self):
        self.assertEqual(self.load_settings(DJANGO_DEBUG="True", DATABASE_URL="", REDIS_URL="").returncode, 0)
        self.assertNotEqual(self.load_settings(DJANGO_DEBUG="True", DJANGO_SECRET_KEY="").returncode, 0)


class HealthEndpointTests(TestCase):
    def test_health_endpoint_reports_database_status(self):
        response = self.client.get("/health/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
