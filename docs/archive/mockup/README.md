# BridgeWatch wireframe (Milestone 2)

Open [`index.html`](index.html) in a browser (no build step). Each screen also
opens directly, e.g. `index.html#detail`. The PNGs are renders of each screen.

The wireframe shows the full product the Milestone 2 skeleton grows into. Chips
on every screen mark what is **built** (the dashboard's upload and repository
list, the RAG retrieval, the monitor), what has **data but no UI yet**, and what
is **planned**.

| Screen | Shows |
|---|---|
| [1 Connect](1-connect.png) | Install the GitHub App (planned) or upload a repository (built) |
| [2 Repository](2-overview.png) | Integrations found in the project, pinned vs. latest versions, impact status |
| [3 Upstream changes](3-changes.png) | Changes recorded by the monitor and whether each affects this repository |
| [4 Change detail](4-detail.png) | Affected code, cited evidence from RAG, proposed fix, validation results |
| [5 Outcome](5-outcome.png) | One reviewable result per change: a GitHub pull request, a blocker report, or no change |
| [6 Monitoring](6-monitoring.png) | Watched streams, update rates, wasted hourly checks, and the planned ML scheduler |

The repository `acme-billing`, its code and the proposed fix are illustrative.
Upstream versions, dates, the 26-minute detection delay and the monitoring
statistics are real data from [`monitor/examples/`](../../../monitor/examples/).
