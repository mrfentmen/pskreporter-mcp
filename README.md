# pskreporter-mcp

MCP server over the [PSK Reporter](https://pskreporter.info/) propagation network — near-realtime reception reports from thousands of amateur-radio digital-mode receivers worldwide (FT8, FT4, WSPR, CW, RTTY…).

**Gap:** no existing MCP server for PSK Reporter (checked npm, PyPI, awesome-mcp-servers, GitHub — zero hits as of Oct 2026).

## Tools

| Tool | What it does |
|---|---|
| `who_heard_me` | Which receivers worldwide heard a station's transmissions, with SNR, frequency and time |
| `who_did_i_hear` | Which stations a receiver heard |
| `propagation_check` | One-shot summary: reports count, countries, bands, SNR spread, distance reach (via Maidenhead math) |
| `get_active_monitors` | Currently-active monitoring receivers, optional band filter |
| `best_frequency` | PSK Reporter's recommended HF frequencies for a lat/lon |

Politeness: PSK Reporter rate-limits per IP, so identical queries are cached for 90 s and rate-limit hits return a friendly message instead of retry spam.

## Usage

```bash
pipx install pskreporter-mcp      # or: pip install pskreporter-mcp

# stdio (default) — for Claude Code / Cursor / any MCP client
pskreporter-mcp

# SSE / streamable HTTP for remote clients
pskreporter-mcp --transport sse --port 8000
pskreporter-mcp --transport http --port 8000
```

Claude Code config:

```json
{"mcpServers": {"pskreporter": {"command": "pskreporter-mcp"}}}
```

No API keys. No configuration. Read-only.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest tests/ -q
```

## Example

```
> propagation_check K1JT
## Propagation summary for K1JT

- Reports in window: 87 from 62 distinct receivers
- Received in: England, Germany, Japan, United States, …
- Bands: 14.0956 MHz, 21.0956 MHz  Modes: FT8, WSPR
- SNR: best 21 dB, median 3 dB, worst -18 dB
- Heard up to 9,412 km away (median 3,205 km)
```

MIT licensed.
