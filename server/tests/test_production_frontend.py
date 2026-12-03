import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import HTTPException

from app.production import production_frontend


class ProductionFrontendTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.dist = Path(self.temporary_directory.name)
        (self.dist / "index.html").write_text("<div id='app'></div>")
        (self.dist / "favicon.svg").write_text("<svg/>")
        self.dist_patch = patch("app.production.DIST_DIR", self.dist)
        self.dist_patch.start()

    def tearDown(self):
        self.dist_patch.stop()
        self.temporary_directory.cleanup()

    def test_missing_api_never_returns_frontend_html(self):
        for path in ["api", "api/v1/reports/missing-report", "api/v1/unknown"]:
            with self.subTest(path=path), self.assertRaises(HTTPException) as raised:
                production_frontend(path)
            self.assertEqual(404, raised.exception.status_code)
            self.assertIn("接口不存在", raised.exception.detail)

    def test_client_routes_still_return_uncached_frontend_entry(self):
        response = production_frontend("operations/monthly-person-hours")

        self.assertEqual(self.dist / "index.html", response.path)
        self.assertEqual("no-cache", response.headers["cache-control"])

    def test_existing_public_file_is_served_directly(self):
        response = production_frontend("favicon.svg")

        self.assertEqual(self.dist / "favicon.svg", response.path)
