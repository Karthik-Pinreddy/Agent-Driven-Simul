# Test fixtures

| File | In repo | Purpose |
|---|---|---|
| `hr_agent.drawio` | yes | Synthetic HR agent architecture diagram (draw.io) for the diagram-intake tests |
| `it_helpdesk.mmd` | yes | Synthetic IT helpdesk architecture (Mermaid) for the diagram-intake tests |
| `hpe_hr_agent.zip` | **no** | Real Copilot Studio export used by the export-parsing, flow-engine and dialog-engine tests |
| `it_support_agent.zip` | **no** | Small real Copilot Studio export (generative agent with a flow tool, MCP server, Work IQ, .docx knowledge) |

The two `.zip` exports contain customer material and are deliberately not committed (`tests/fixtures/*.zip` is git-ignored).
Tests that need them are skipped when the files are missing. To run the full suite, copy the exports into this folder
or point the fixtures at any other Copilot Studio solution export.
