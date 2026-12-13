---
name: websearch
description: "Default for web research: `await websearch(query)` searches Brave and returns ranked pages with extracted content, using BRAVE_SEARCH_API_KEY from the environment or ~/.zprofile. If it errors or is rate-limited, fall back to the public Exa MCP (../mcp/SKILL.md). Use Serper only when the user asks for it."
---

# Web Research

## Default: Brave

```python
print(await websearch("search query"))
```

`websearch` calls Brave's LLM Context endpoint. One call returns ranked pages with
text chunks already extracted from them, so it usually answers the question without
fetching each result. Results carry a `Date:` line when Brave knows the page's date.

- **Key.** It reads `BRAVE_SEARCH_API_KEY` from the environment, then from an
  `export BRAVE_SEARCH_API_KEY=...` line in `~/.zprofile` (read as text on every
  call, never executed). Never print, log, or echo the key. If it is missing,
  `websearch` says so: continue with the Exa fallback below and tell the user;
  do not go looking for the key or ask for it as setup.
- **Depth.** `max_output` (default 8192 characters) also sets the content budget
  Brave extracts, so raise it for research, for example
  `await websearch(q, max_output=24000)`. `num_results` caps how many pages come back.
- **Concurrency.** Independent queries can run together with `asyncio.gather`.
  The plan allows many requests per second, and a brief per-second 429 is retried
  automatically.
- **Known URLs.** `websearch` searches; it does not fetch a page. To read a specific
  URL, fetch it from the kernel (for example with `httpx`).

## Fallback: public Exa MCP

Only if `websearch` returns an error (rate limit, exhausted quota, outage) or reports
that Brave is not set up, run the same research through Exa's public MCP. Read
[the MCP skill](../mcp/SKILL.md) and follow its
[public HTTP recipe](../mcp/references/public-http.md), including the anonymous
rate-limit guidance. If Exa also fails, report both failures; do not retry in a loop
or start credential setup.

## Optional: explicitly requested Serper

`await websearch(q, provider="serper")` searches Google through Serper. Use it only
when the user asks for Serper. It uses `SERPER_API_KEY` if set; otherwise it reads the
stored `serper` credential from `auth.json`. If the user requests Serper and has no key
configured, explain that this optional provider requires a key from
https://serper.dev, stored through `/mcp` → **Serper (web search)** in Prime Env Harness.

## Environment overrides

- `PRIME_AGENT_WEBSEARCH_TIMEOUT` — HTTP timeout in seconds (default 45).
- `PRIME_AGENT_WEBSEARCH_NUM_RESULTS` — cap on results returned (default: provider's
  choice for Brave, 5 for Serper).
