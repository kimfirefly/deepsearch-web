# DeepSearch Web

A local single-page search UI on top of DeepSeek's official **Search / Fetch** endpoints
(`/v1/tools/search`, `/v1/tools/fetch`).

The point of this project is to make the metadata the official API returns visible instead of hiding it:
cache hit vs. live request, latency, per-request limits, `rerank_score` and `authority`.

Chinese version: [README.zh.md](README.zh.md)

## Quick start

```
python server.py            # http://127.0.0.1:8765
python server.py --port 8888
```

On Windows you can also double-click `start.bat`.

Requires **Python 3.9+** and **no third-party packages** (standard library only).

## Providing the API key (never copied, never printed)

The server looks for `DEEPSEEK_API_KEY` in this order:

1. Environment variable `DEEPSEEK_API_KEY`
2. `%USERPROFILE%\.deepseek_key` — a one-line text file (optional fallback)
3. The DSH credential store (`$DSH_HOME/.credentials.yaml`, key `refs.DEEPSEEK_API_KEY`) —
   **off by default**; enable it explicitly with `--allow-dsh-credentials`

The key lives only in the server process memory. The page never receives it; `/api/health`
returns only the source name and the first 4 characters. Server logs record method + status code only —
never query text, never request headers.

## Billing model (as documented by the provider)

| Item | Rule |
|---|---|
| Price | Search / Fetch are both **5 CNY / 1000 successful requests** |
| Billable | Only **HTTP 200 with results** is billed; failures, empty results and timeouts are not billed |
| `count` | Controls the number of results (1-50) and **does not change the per-request price**, so request the maximum |
| Rate limit | 100 QPS for Search, 25 QPS for Fetch (account-level; back off on 429) |

The page keeps a small local ledger in `localStorage` that estimates cost from billable requests only.
The same query is served from a **local** cache for 10 minutes (the page marks it "cached", not billed).

## Features

- Search syntax is passed through verbatim: `site:` `-site:` `"exact phrase"` `-exclude` `lang:` `after:` `before:`
- Time filter (any / 1 day / 1 week / 1 month / 1 year) appends `after:YYYY-MM-DD`; the language dropdown appends `lang:`
- Sort by relevance or time, 10/20/50 results per page, optional `need_content`
- Result cards show site + path, title, summary (click to expand), publication date
  - *relevance* = `rerank_score` (>= 1.5 is flagged as "high relevance")
  - *authority* = `authority` (>= 3 is flagged as "authoritative"; `-1` means "authority unknown")
- **Page text extraction**: uses `content` from the search result when present, otherwise calls the Fetch endpoint
- Keyboard: `/` focuses the search box, `Esc` closes the text panel

## Files

```
deepsearch-web/
├─ server.py           # local server: static hosting + two proxy endpoints + TTL cache
├─ start.bat           # ASCII + LF, double-click to run
├─ ci/test.yml         # GitHub Actions template (copy to .github/workflows/)
├─ README.md           # this file
├─ README.zh.md        # Chinese version
├─ LICENSE
└─ static/
   ├─ index.html
   ├─ style.css
   └─ app.js
```

## Upstream override (for testing / local gateways)

By default the server proxies to `https://api.deepseek.com`. You can override the base URL with
`--upstream-base` or the environment variable `DEEPSEARCH_UPSTREAM` (the CLI flag wins; trailing slashes
are stripped). Example: `python server.py --upstream-base http://127.0.0.1:9000`.

## Testing

Run the offline test suite with the standard library only:

```
python -B -m unittest discover -s tests -v
```

**Testing scope:** all tests run against local mock servers bound to `127.0.0.1` on random ports.
They **do not call the real DeepSeek Search / Fetch API**, because they deliberately use fake keys and
no public network. Tests never read your real `.deepseek_key` or credential store (temporary home
directories are passed explicitly). A GitHub Actions template is provided at `ci/test.yml`
(`permissions: contents: read`, Python 3.10–3.12 matrix); copy it to `.github/workflows/` to enable CI.

## Boundaries (stated plainly)

- Binds `127.0.0.1` only. This is **not** a public service; do not change it to `0.0.0.0` unless you know why.
- "cached" is a **local** cache, not a field returned by the API.
- Fetch depends on the target site's own policy; `403` / `404` are normal and are **not billed**.
- `402` always means an insufficient balance, not a bug.

## License

MIT
