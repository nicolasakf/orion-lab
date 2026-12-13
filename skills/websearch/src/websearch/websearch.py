"""Websearch skill implementation.

Brave Search (LLM Context endpoint) is the default provider; Serper stays
available when explicitly requested with ``provider="serper"``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shlex
from pathlib import Path

# httpx is imported inside `_fetch_brave` / `_fetch_serper` on first call:
# importing it at module level would put its full import cost on every kernel
# bootstrap, in every session, even when no search is ever run. `find_spec`
# keeps the import-time contract — importing this module still fails with the
# same "No module named 'httpx'" when httpx is absent, so a kernel without
# httpx reports the same unavailable-skill error as before.
if importlib.util.find_spec("httpx") is None:
    raise ModuleNotFoundError("No module named 'httpx'")

BRAVE_KEY_ENV = "BRAVE_SEARCH_API_KEY"
_BRAVE_CONTEXT_URL = "https://api.search.brave.com/res/v1/llm/context"
# Brave documents a 1-second sliding window; a burst-limited 429 clears within
# a second or two, so retry briefly instead of failing a parallel fan-out.
_BRAVE_MAX_ATTEMPTS = 3
_BRAVE_MAX_RETRY_DELAY = 3.0
_BRAVE_MIN_TOKENS = 1024
_BRAVE_MAX_TOKENS = 32768
# Brave's token budget runs ~4.2 chars per token once the formatting around the
# extracted text is added; a looser 5 keeps the result under `max_output`, so the
# middle-truncation safety net does not cut into a result.
_CHARS_PER_TOKEN = 5


def _env_int(name: str, default: int) -> int:
    """Read an int from the environment, falling back to default on bad values."""
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def _agent_dir() -> Path:
    """Resolve the Prime Agent config dir the same way the runtime does."""
    raw = (
        os.environ.get("PRIME_AGENT_CODING_AGENT_DIR")
        or os.environ.get("PI_CODING_AGENT_DIR")
        or str(Path.home() / ".prime" / "agent")
    )
    return Path(raw).expanduser()


def _zprofile_value(name: str) -> str:
    """Read ``name`` from ``~/.zprofile`` without executing the file.

    Matches ``NAME=value`` and ``export NAME=value`` lines, honours quotes and
    trailing comments, and lets the last assignment win like the shell does.
    A value that needs shell expansion (``$VAR``, ``$(cmd)``, backticks) cannot
    be resolved safely here and reads as unset.
    """
    try:
        lines = (Path.home() / ".zprofile").read_text().splitlines()
    except OSError:
        return ""
    assignment = re.compile(rf"^\s*(?:export\s+)?{re.escape(name)}=(.*)$")
    value = ""
    for line in lines:
        match = assignment.match(line)
        if not match:
            continue
        try:
            words = shlex.split(match.group(1), comments=True)
        except ValueError:
            value = ""
            continue
        candidate = words[0] if words else ""
        value = "" if "$" in candidate or "`" in candidate else candidate
    return value.strip()


def _resolve_brave_key() -> str:
    # The env var is present when the process was started from a login shell
    # that sourced ~/.zprofile. A long-lived daemon started earlier lacks it, so
    # read the file on each call: a key added later is still picked up.
    return os.environ.get(BRAVE_KEY_ENV, "").strip() or _zprofile_value(BRAVE_KEY_ENV)


def _resolve_api_key() -> str:
    # Read auth.json on each call (not just the injected env var) so a key added
    # via /login after the kernel started is still picked up. Env var wins.
    env_key = os.environ.get("SERPER_API_KEY", "").strip()
    if env_key:
        return env_key

    try:
        auth = json.loads((_agent_dir() / "auth.json").read_text())
        cred = auth.get("serper") if isinstance(auth, dict) else None
        if isinstance(cred, dict) and cred.get("type") == "api_key":
            return _resolve_config_value(str(cred.get("key") or ""))
    except (OSError, ValueError):
        pass
    return ""


def _resolve_config_value(value: str) -> str:
    # Stored keys may be a literal or an env-var name; "!command" refs can't be run
    # safely here, so skip them (the agent injects those resolved at build time).
    value = value.strip()
    if not value or value.startswith("!"):
        return ""
    return (os.environ.get(value) or value).strip()


def _format_brave_context(data: dict, query: str) -> str:
    """Format a Brave LLM Context response into readable text."""
    grounding = (data.get("grounding") or {}).get("generic") or []
    sources = data.get("sources") or {}

    sections: list[str] = []
    for i, item in enumerate(grounding):
        title = (item.get("title") or "").strip() or "Untitled"
        lines = [f"Result {i}: {title}"]
        url = (item.get("url") or "").strip()
        if url:
            lines.append(f"URL: {url}")
        # `age` is [full date, YYYY-MM-DD, relative age, ISO timestamp] or empty.
        age = (sources.get(url) or {}).get("age") or []
        if len(age) > 1 and age[1]:
            lines.append(f"Date: {age[1]}")
        for snippet in item.get("snippets") or []:
            # Snippets are text or JSON-serialized structured data (tables, code).
            text = (snippet if isinstance(snippet, str) else json.dumps(snippet)).strip()
            if text:
                lines.append(text)
        sections.append("\n".join(lines))

    if not sections:
        return f"No results returned for query: {query}"

    return "\n\n---\n\n".join(sections)


def _brave_retry_delay(response) -> float | None:
    """Seconds to wait before retrying a burst-limited 429, else None.

    Brave reports ``X-RateLimit-Remaining`` and ``X-RateLimit-Reset`` as
    ``"<per-second>, <per-month>"``. An exhausted monthly quota or a long reset
    is not worth retrying.
    """
    def numbers(header: str) -> list[int]:
        return [int(part) for part in re.findall(r"\d+", response.headers.get(header, ""))]

    remaining = numbers("X-RateLimit-Remaining")
    reset = numbers("X-RateLimit-Reset")
    if not reset or (len(remaining) > 1 and remaining[1] <= 0):
        return None
    delay = float(max(reset[0], 1))
    return delay if delay <= _BRAVE_MAX_RETRY_DELAY else None


async def _fetch_brave(
    query: str,
    api_key: str,
    timeout: int = 45,
    max_tokens: int = 2048,
    num_results: int | None = None,
) -> str:
    """Execute a single Brave LLM Context search."""
    import httpx

    params: dict[str, str | int] = {"q": query, "maximum_number_of_tokens": max_tokens}
    if num_results:
        params["maximum_number_of_urls"] = num_results
    headers = {"Accept": "application/json", "X-Subscription-Token": api_key}

    async with httpx.AsyncClient(timeout=timeout) as client:
        for attempt in range(1, _BRAVE_MAX_ATTEMPTS + 1):
            resp = await client.get(_BRAVE_CONTEXT_URL, params=params, headers=headers)
            delay = _brave_retry_delay(resp) if resp.status_code == 429 else None
            if delay is None or attempt == _BRAVE_MAX_ATTEMPTS:
                break
            await asyncio.sleep(delay)

    if resp.status_code >= 400:
        detail = resp.text[:500]
        if resp.status_code == 429:
            limits = {
                name: resp.headers.get(name)
                for name in ("X-RateLimit-Remaining", "X-RateLimit-Reset")
                if resp.headers.get(name)
            }
            detail = f"{detail} {limits}".strip()
        raise RuntimeError(f"Brave search error ({resp.status_code}): {detail}")

    return _format_brave_context(resp.json(), query)


def _format_serper_results(data: dict, query: str, num_results: int = 5) -> str:
    """Format a Serper API response into readable text."""
    sections: list[str] = []

    kg = data.get("knowledgeGraph")
    if kg:
        kg_lines: list[str] = []
        title = (kg.get("title") or "").strip()
        if title:
            kg_lines.append(f"Knowledge Graph: {title}")
        description = (kg.get("description") or "").strip()
        if description:
            kg_lines.append(description)
        for key, value in (kg.get("attributes") or {}).items():
            text = str(value).strip()
            if text:
                kg_lines.append(f"{key}: {text}")
        if kg_lines:
            sections.append("\n".join(kg_lines))

    for i, result in enumerate((data.get("organic") or [])[:num_results]):
        title = (result.get("title") or "").strip() or "Untitled"
        lines = [f"Result {i}: {title}"]
        link = (result.get("link") or "").strip()
        if link:
            lines.append(f"URL: {link}")
        snippet = (result.get("snippet") or "").strip()
        if snippet:
            lines.append(snippet)
        sections.append("\n".join(lines))

    people_also_ask = data.get("peopleAlsoAsk") or []
    if people_also_ask:
        max_q = max(1, min(3, len(people_also_ask)))
        questions: list[str] = []
        for item in people_also_ask[:max_q]:
            question = (item.get("question") or "").strip()
            if not question:
                continue
            entry = f"Q: {question}"
            answer = (item.get("snippet") or "").strip()
            if answer:
                entry += f"\nA: {answer}"
            questions.append(entry)
        if questions:
            sections.append("People Also Ask:\n" + "\n".join(questions))

    if not sections:
        return f"No results returned for query: {query}"

    return "\n\n---\n\n".join(sections)


async def _fetch_serper(query: str, api_key: str, timeout: int = 45, num_results: int = 5) -> str:
    """Execute a single Serper API search."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                "https://google.serper.dev/search",
                json={"q": query},
                headers={
                    "X-API-KEY": api_key,
                    "Content-Type": "application/json",
                },
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPStatusError as e:
        body = e.response.text if e.response is not None else ""
        raise RuntimeError(f"Serper search error ({e.response.status_code}): {body}") from e

    return _format_serper_results(data, query, num_results=num_results)


def _not_set_up_message(provider: str | None) -> str:
    if provider == "serper":
        return (
            "Serper web search is not set up: no Serper API key is configured.\n"
            "Tell the user how to enable it:\n"
            "  1. Get a free API key at https://serper.dev (sign up, copy the key).\n"
            "  2. In Prime Agent, run /mcp, choose \"Serper (web search)\", and paste the key.\n"
            "Once the key is saved, this provider works automatically."
        )
    return (
        f"Brave web search is not set up: no {BRAVE_KEY_ENV} was found in the environment "
        "or in ~/.zprofile.\n"
        "Do the research through the public Exa MCP instead (see the mcp skill), and tell the "
        f"user that adding `export {BRAVE_KEY_ENV}=<key>` to ~/.zprofile enables Brave search "
        "(keys come from https://api-dashboard.search.brave.com)."
    )


async def run(
    query: str,
    *,
    max_output: int = 8192,
    timeout: int | None = None,
    num_results: int | None = None,
    provider: str | None = None,
) -> str:
    """Search the web and return formatted results.

    Uses Brave (LLM Context: ranked pages with extracted content) when a Brave
    key is available, otherwise Serper (Google) when its key is configured.

    Args:
        query: Search query.
        max_output: Truncate output to this many chars. Brave's content budget
            scales with it, so raise it for deeper research.
        timeout: HTTP timeout in seconds.
        num_results: Cap on results returned. Unset lets the provider decide
            for Brave and returns 5 organic results for Serper.
        provider: ``"brave"`` or ``"serper"`` to force one; unset picks Brave
            when its key is available, else Serper.

    Returns:
        Formatted search results.
    """
    if provider not in (None, "brave", "serper"):
        raise ValueError(f"unknown search provider {provider!r}; use 'brave' or 'serper'")

    brave_key = _resolve_brave_key() if provider in (None, "brave") else ""
    serper_key = _resolve_api_key() if provider == "serper" or (provider is None and not brave_key) else ""
    if not brave_key and not serper_key:
        return _not_set_up_message(provider)

    if timeout is None:
        timeout = _env_int("PRIME_AGENT_WEBSEARCH_TIMEOUT", 45)
    if num_results is None:
        num_results = _env_int("PRIME_AGENT_WEBSEARCH_NUM_RESULTS", 0) or None

    try:
        if brave_key:
            max_tokens = min(max(max_output // _CHARS_PER_TOKEN, _BRAVE_MIN_TOKENS), _BRAVE_MAX_TOKENS)
            result = await _fetch_brave(
                query, brave_key, timeout=timeout, max_tokens=max_tokens, num_results=num_results
            )
        else:
            result = await _fetch_serper(query, serper_key, timeout=timeout, num_results=num_results or 5)
    except Exception as e:
        result = f"Error searching for '{query}': {str(e) or type(e).__name__}"
    output = f'Results for query "{query}":\n\n{result}'

    if len(output) > max_output:
        total = len(output)
        marker = f"\n... [output truncated, {total} chars total] ...\n"
        # Reserve room for the marker so the result stays within max_output.
        half = max(0, (max_output - len(marker)) // 2)
        output = output[:half] + marker + output[len(output) - half:]
        if len(output) > max_output:  # marker alone exceeds the budget
            output = output[:max_output]

    return output
