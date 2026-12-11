# Integration contracts and version provenance

The Python dependencies resolved by uv are recorded in uv.lock. The npm tree is recorded in package-lock.json. The backend requirements file was generated with uv pip compile and includes hashes. The editable Python package is run from the extracted repository. Container base tags can receive upstream rebuilds. Record local image IDs with `sudo docker compose -p releasepilot images` when comparing host benchmarks.

| Integration | Resolved or selected version | Primary reference and usage |
|---|---|---|
| LangGraph | 1.2.25 | StateGraph, interrupt, Command(resume=...) and the original configurable.thread_id. Nodes can replay after an interrupt. [Interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts) |
| SQLite checkpointer | 3.1.3 | AsyncSqliteSaver.from_conn_string as an async context; synchronous graph durability. [AsyncSqliteSaver](https://reference.langchain.com/python/langgraph.checkpoint.sqlite/aio/AsyncSqliteSaver) |
| langchain-mcp-adapters | 0.2.2 | MultiServerMCPClient.session creates a persistent MCP ClientSession for a browser journey. Clients list installed schemas before calling tools. [Repository](https://github.com/langchain-ai/langchain-mcp-adapters) |
| Playwright MCP | 0.0.68 | Chromium executable from the npm-installed Playwright release, headless, isolated profile, stdio and full accessibility snapshots. [Pinned README](https://github.com/microsoft/playwright-mcp/blob/v0.0.68/README.md) |
| Python MCP SDK | 1.30.0 | FastMCP from mcp.server.fastmcp with @server.tool decorators and streamable-http. Clients accept structuredContent or decode a single text JSON object. [Official SDK](https://github.com/modelcontextprotocol/python-sdk) |
| Gemini adapter | 4.5.4 | ChatGoogleGenerativeAI.with_structured_output uses a Pydantic action schema. One SDK attempt per recorded call. [LangChain integration](https://docs.langchain.com/oss/python/integrations/chat/google_generative_ai) |
| Groq adapter | 1.2.1 | ChatGroq.with_structured_output, max_retries=0, include_raw for reported usage. [LangChain integration](https://docs.langchain.com/oss/python/integrations/chat/groq) |
| Model IDs | configuration examples | Google's model catalog lists Gemini 2.5 Flash as deprecated and identifies gemini-3.5-flash-lite as its replacement. The model ID remains editable. Groq's model card documents llama-3.3-70b-versatile. Provider availability and quotas depend on the account. [Google models](https://ai.google.dev/gemini-api/docs/models) · [Groq model card](https://console.groq.com/docs/model/llama-3.3-70b-versatile) |
| Official GitHub MCP | v0.27.0 | search_issues(query, perPage) and issue_write(method="create", owner, repo, title, body). [Pinned issue tool implementation](https://github.com/github/github-mcp-server/blob/v0.27.0/pkg/github/issues.go) · [Release](https://github.com/github/github-mcp-server/releases/tag/v0.27.0) |

The two JSON files in this directory contain the relevant tool schemas returned by the installed Playwright and pinned GitHub servers. GitHub schema discovery used a placeholder token and issued no GitHub API requests. Inspect schemas in your installation with `bash scripts/qa schema`.

## Browser evidence format

At this pin, browser_network_requests renders method, URL and status lines. Its supported read-only input does not include response-body retrieval. The runner requires one POST to /api/quotes, records its response status and discards other traffic. A separate GET of the receipt's quote ID supplies the persisted server amount. The report labels this source correlated_get. The browser receives no arbitrary evaluation capability.

The parser reads a single Page URL and a fenced YAML Snapshot. It extracts current button and combobox roles, labels, temporary references, selected tier and the unique result heading. It retains console error counts only. The model sees the bounded projection of the current accessibility snapshot at each step. The receipt shape is an explicit contract of the local target. A changed text format or extra receipt produces an inconclusive assertion. This parser intentionally supports the included app and pin.

fixtures/captured-member.mcp.txt is an actual Windows headless Chromium snapshot of the included local app. Its quote ID is a disposable demo ID. fixtures/observations.json is synthetic and drives the offline MCP transport. Live and synthetic execution use the same browser action validation, receipt parser, classifier, graph and ledger. Synthetic container actions, provider results and publication results do not measure real service availability.
