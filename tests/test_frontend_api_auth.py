"""Static checks that the browser sends the admin token on protected API calls.

apiFetch adds "Authorization: Bearer <token>". After PR #2 every /api/ route
except health and inspection intake needs the admin token, so a plain fetch
to a protected route gets 401. These checks read src/App.jsx as text; they
need no database and no browser.
"""

import re
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "src" / "App.jsx"


class FrontendApiAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = APP.read_text(encoding="utf-8")

    def test_api_fetch_adds_the_bearer_token(self):
        match = re.search(r"function apiFetch\(url, options = \{\}\) \{(.*?)\n\}", self.source, re.S)
        self.assertIsNotNone(match, "apiFetch is not defined in src/App.jsx")
        body = match.group(1)
        self.assertIn("headers.set('Authorization', `Bearer ${apiTokenValue}`)", body)

    def test_install_panel_calls_use_api_fetch(self):
        calls = re.findall(
            r"\b(apiFetch|fetch)\(\s*[`'](/api/v1/ocp-install[^`']*)[`']\s*(,\s*\{[^}]*\})?",
            self.source,
        )
        self.assertEqual(len(calls), 3, calls)
        for name, url, options in calls:
            self.assertEqual(name, "apiFetch", (url, options))
        methods = sorted(
            (re.search(r"method: '(\w+)'", options).group(1) if "method:" in options else "GET")
            for _, _, options in calls
        )
        self.assertEqual(methods, ["DELETE", "GET", "POST"])
        # The CSRF header stays on the install POST and DELETE.
        for name, url, options in calls:
            if "method:" in options:
                self.assertIn("headers: OCP_INSTALL_HEADERS", options, url)

    def test_no_plain_fetch_to_protected_api_routes(self):
        plain = re.findall(r"(?<!api)(?<![\w.])fetch\(\s*[`'](/api/[^`']*)",
                           self.source)
        self.assertEqual(plain, [], f"plain fetch to protected API routes: {plain}")


if __name__ == "__main__":
    unittest.main()
