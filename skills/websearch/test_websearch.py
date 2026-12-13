"""Tests for the websearch skill. Run: python3 -m unittest skills/websearch/test_websearch.py

Module-level helpers stay underscore-private: the prompt guard in pa-core scans every .py file
under the skill for public module-level functions and expects each one to be documented.
"""
import contextlib
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).parent / "src"))
ws = importlib.import_module("websearch.websearch")

KEY = "BSA-test-key-123"
BRAVE_BODY = {
    "grounding": {
        "generic": [
            {"url": "https://a.example/x", "title": "Page A", "snippets": ["alpha one", "alpha two"]},
            {"url": "https://b.example/y", "title": "", "snippets": [{"k": 1}]},
        ]
    },
    "sources": {
        "https://a.example/x": {
            "age": ["Monday, January 15, 2024", "2024-01-15", "380 days ago", "2024-01-15T13:45:02Z"]
        },
        "https://b.example/y": {"age": []},
    },
}


@contextlib.contextmanager
def _isolated_env(zprofile=None, **env):
    """A HOME with an optional ~/.zprofile, and none of the search keys set unless given."""
    with tempfile.TemporaryDirectory() as home:
        if zprofile is not None:
            (Path(home) / ".zprofile").write_text(zprofile)
        cleared = {"BRAVE_SEARCH_API_KEY": "", "SERPER_API_KEY": "", "PRIME_AGENT_WEBSEARCH_NUM_RESULTS": ""}
        agent_dir = str(Path(home) / "agent")
        with mock.patch.dict(
            os.environ, {**cleared, "HOME": home, "PRIME_AGENT_CODING_AGENT_DIR": agent_dir, **env}
        ):
            yield


@contextlib.contextmanager
def _served(handler):
    """Route every httpx.AsyncClient request to `handler`; yields the requests it saw."""
    seen = []
    real = httpx.AsyncClient

    def respond(request):
        seen.append(request)
        return handler(request, len(seen))

    def client(*args, **kwargs):
        return real(*args, transport=httpx.MockTransport(respond), **kwargs)

    with mock.patch.object(httpx, "AsyncClient", client), mock.patch.object(ws.asyncio, "sleep", mock.AsyncMock()):
        yield seen


class ZprofileKeyTests(unittest.TestCase):
    def test_reads_the_last_resolvable_assignment_without_running_the_file(self):
        cases = {
            "export BRAVE_SEARCH_API_KEY=abc123\n": "abc123",
            "BRAVE_SEARCH_API_KEY=abc123\n": "abc123",
            "export BRAVE_SEARCH_API_KEY='abc 123'  # work key\n": "abc 123",
            'export BRAVE_SEARCH_API_KEY="abc123"\n': "abc123",
            "export BRAVE_SEARCH_API_KEY=old\nexport BRAVE_SEARCH_API_KEY=new\n": "new",
            "# export BRAVE_SEARCH_API_KEY=abc123\n": "",
            "export OTHER_BRAVE_SEARCH_API_KEY=abc123\n": "",
            "export BRAVE_SEARCH_API_KEY=$(pass show brave)\n": "",
            "export BRAVE_SEARCH_API_KEY=old\nexport BRAVE_SEARCH_API_KEY=$OTHER\n": "",
        }
        for text, expected in cases.items():
            with self.subTest(text=text), _isolated_env(zprofile=text):
                self.assertEqual(ws._resolve_brave_key(), expected)

    def test_environment_wins_over_zprofile(self):
        with _isolated_env(zprofile="export BRAVE_SEARCH_API_KEY=from-file\n", BRAVE_SEARCH_API_KEY="from-env"):
            self.assertEqual(ws._resolve_brave_key(), "from-env")

    def test_missing_zprofile_reads_as_unset(self):
        with _isolated_env():
            self.assertEqual(ws._resolve_brave_key(), "")


class BraveSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_searches_brave_with_the_zprofile_key_and_formats_the_pages(self):
        with _isolated_env(zprofile=f"export BRAVE_SEARCH_API_KEY={KEY}\n"):
            with _served(lambda request, n: httpx.Response(200, json=BRAVE_BODY)) as seen:
                output = await ws.run("q")

        [request] = seen
        self.assertEqual(
            (request.url.path, request.headers["x-subscription-token"], dict(request.url.params)),
            ("/res/v1/llm/context", KEY, {"q": "q", "maximum_number_of_tokens": "1638"}),
        )
        self.assertEqual(
            output,
            'Results for query "q":\n\n'
            "Result 0: Page A\nURL: https://a.example/x\nDate: 2024-01-15\nalpha one\nalpha two"
            "\n\n---\n\n"
            'Result 1: Untitled\nURL: https://b.example/y\n{"k": 1}',
        )

    async def test_max_output_scales_the_content_budget_and_num_results_caps_urls(self):
        with _isolated_env(BRAVE_SEARCH_API_KEY=KEY):
            with _served(lambda request, n: httpx.Response(200, json=BRAVE_BODY)) as seen:
                await ws.run("q", max_output=24000, num_results=3)

        self.assertEqual(
            dict(seen[0].url.params),
            {"q": "q", "maximum_number_of_tokens": "4800", "maximum_number_of_urls": "3"},
        )

    async def test_burst_limited_429_is_retried_and_then_succeeds(self):
        def handler(request, n):
            if n == 1:
                return httpx.Response(
                    429, headers={"X-RateLimit-Remaining": "0, 900", "X-RateLimit-Reset": "1, 5000"}
                )
            return httpx.Response(200, json=BRAVE_BODY)

        with _isolated_env(BRAVE_SEARCH_API_KEY=KEY), _served(handler) as seen:
            output = await ws.run("q")

        self.assertEqual(len(seen), 2)
        self.assertTrue(output.startswith('Results for query "q":\n\nResult 0: Page A'))

    async def test_exhausted_quota_is_reported_without_retrying_or_leaking_the_key(self):
        def handler(request, n):
            return httpx.Response(
                429,
                text="quota",
                headers={"X-RateLimit-Remaining": "1, 0", "X-RateLimit-Reset": "1, 5000"},
            )

        with _isolated_env(BRAVE_SEARCH_API_KEY=KEY), _served(handler) as seen:
            output = await ws.run("q")

        self.assertEqual(len(seen), 1)
        self.assertEqual(
            output,
            "Results for query \"q\":\n\nError searching for 'q': Brave search error (429): "
            "quota {'X-RateLimit-Remaining': '1, 0', 'X-RateLimit-Reset': '1, 5000'}",
        )
        self.assertNotIn(KEY, output)


class ProviderSelectionTests(unittest.IsolatedAsyncioTestCase):
    SERPER_BODY = {"organic": [{"title": "S", "link": "https://s.example", "snippet": "serp"}]}

    async def test_brave_key_wins_over_serper_and_serper_covers_when_brave_is_unset(self):
        def handler(request, n):
            if request.url.host == "api.search.brave.com":
                return httpx.Response(200, json=BRAVE_BODY)
            return httpx.Response(200, json=self.SERPER_BODY)

        with _isolated_env(BRAVE_SEARCH_API_KEY=KEY, SERPER_API_KEY="serper-key"), _served(handler) as seen:
            await ws.run("q")
        with _isolated_env(SERPER_API_KEY="serper-key"), _served(handler) as seen_serper:
            serper_output = await ws.run("q")
        with _isolated_env(BRAVE_SEARCH_API_KEY=KEY, SERPER_API_KEY="serper-key"), _served(handler) as seen_forced:
            await ws.run("q", provider="serper")

        self.assertEqual(
            ([r.url.host for r in seen], [r.url.host for r in seen_serper], [r.url.host for r in seen_forced]),
            (["api.search.brave.com"], ["google.serper.dev"], ["google.serper.dev"]),
        )
        self.assertEqual(
            serper_output, 'Results for query "q":\n\nResult 0: S\nURL: https://s.example\nserp'
        )

    async def test_no_key_anywhere_points_to_the_exa_fallback_and_makes_no_request(self):
        with _isolated_env(), _served(lambda request, n: httpx.Response(500)) as seen:
            output = await ws.run("q")

        self.assertEqual(seen, [])
        self.assertIn("BRAVE_SEARCH_API_KEY", output)
        self.assertIn("Exa MCP", output)


if __name__ == "__main__":
    unittest.main()
