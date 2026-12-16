# The VeriKYB MCP server

The pipeline's agents reach every registry, list and policy through one MCP server, and any MCP
client can use the same tools. Every tool is read-only: none can change, approve or submit a
request.

| Tool | What it answers |
| --- | --- |
| `search_fca_firm(name)` | FCA register firms matching a name |
| `get_fca_firm(frn)` | A firm's register details and permissions |
| `lookup_company(query, jurisdiction)` | A company by registration number, or companies by name (GB, IN) |
| `get_officers(company_number, jurisdiction)` | Current officers, with the other companies each serves |
| `get_psc(company_number, jurisdiction)` | Persons with significant control (GB) or shareholders (IN) |
| `gleif_parents(company_number)` | The LEI record and its direct and ultimate parents |
| `get_financials(entity_id, source)` | Up to five years of figures from Companies House iXBRL or SEC EDGAR |
| `screen_name(name, kind)` | Sanctions and PEP list entries that resemble a name, and which lists were searched |
| `ownership_paths(company_number, jurisdiction)` | Effective ownership through every chain, beneficial owners, cycles, untraced owners |
| `search_policy(query, jurisdiction, limit, document_id)` | Policy passages from the internal policy, FATF and RBI guidance |

A tool that cannot answer (a source is down, a recording is missing, a company is not found)
returns an error that says why, never an empty answer that looks clean. `screen_name` names any
configured sanctions list that has not been downloaded yet in `lists_missing`.

## Run it

    uv run python -m verikyb.mcp_server

It speaks MCP over stdio. By default it answers from the recorded fixtures (`VERIKYB_SOURCES=replay`),
so it needs no API keys; set `VERIKYB_SOURCES=live` and the keys in `.env` to query the live APIs.
Screening uses the synthetic list, plus the public lists once `make data` has downloaded them.

## Plug it into Claude Desktop

Add the server to `claude_desktop_config.json` (Settings > Developer > Edit Config), with the
absolute path to your clone of this repository, then restart Claude Desktop:

```json
{
  "mcpServers": {
    "verikyb": {
      "command": "uv",
      "args": ["--directory", "/path/to/verikyb", "run", "python", "-m", "verikyb.mcp_server"]
    }
  }
}
```

Then ask, for example: "Who ultimately owns company 99000101, and are any of them beneficial
owners?" Claude calls `ownership_paths` and answers from the registry data.
