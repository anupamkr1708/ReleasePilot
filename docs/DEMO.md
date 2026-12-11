# Two-minute walkthrough after setup

Sections 1 to 3 cover the baseline journeys, the pricing regression and service recovery. Sections 4 to 6 cover idempotent submission, verification-only retries, the hosted agent trace and the experiment; section 7 covers diagnosing a hosted run. For the full acceptance procedure with assertions use [`scripts/wsl_acceptance.sh`](../scripts/wsl_acceptance.sh).

**Seeded-defect demos need the seeded state.** Section 2, section 5 and the agent trace in section 6 each start from the seeded pricing bug and each one fixes it. Run them one at a time and reset between them: `bash scripts/qa reset-display` (the commands below include it). `bash scripts/wsl_acceptance.sh preflight seeded` tells you in one line whether the target is seeded, the stack is up, the backend has the key-lookup route and the broker is listening.

Open two Ubuntu terminals in the repository root. In terminal one run `bash scripts/engine up` and then `bash scripts/engine devops-server`. Leave the broker running. Terminal two runs the following commands. A shell variable captures each run ID. Every CLI invocation is a fresh process.

## 1 · Show a clean customer journey

```bash
A=$(bash scripts/qa run standard --id-only)
bash scripts/qa show "$A"
```

Point to contract INR 100, visible INR 100, successful POST and the API lookup with the matching quote ID. There is no incident payload for a passing run.

## 2 · Find and correct the pricing regression

```bash
B=$(bash scripts/qa run member --id-only)
bash scripts/qa show "$B"
cat ".rp/runs/$B/display.diff"
bash scripts/qa approve "$B"
bash scripts/qa show "$B"
```

The member expects INR 90. Show the original visible INR 100, matching quote ID for API INR 90, HTTP 200, the read source line, the exact diff and the pending proposal. The approve command is the human's local authorization to apply that reviewed diff. The verifier must obtain a new member quote and display INR 90. Rerun approval to inspect the existing result. The report now separates the action outcome from the customer verification; `show --summary` prints the typed view. Reset the known file to repeat the demo.

```bash
bash scripts/qa approve "$B"
bash scripts/qa reset-display
```

## 3 · Reject, then approve service recovery

```bash
bash scripts/engine stop-demo-backend
C=$(bash scripts/qa run standard --id-only)
bash scripts/qa show "$C"
bash scripts/qa reject "$C"
bash scripts/qa show "$C"
D=$(bash scripts/qa run standard --id-only)
bash scripts/qa show "$D"
```

The stop command validates Compose labels and full container ID, then stops only this checkout's existing backend. Both browsers should show a failed POST. Triage separately inspects the engine, correlates the stop marker to this exact exit, and proposes starting the displayed container. Rejection leaves it stopped. Save D or copy it into a new terminal if you close the shell. Resume using one of the following fresh-process commands.

```bash
bash scripts/qa approve "$D"
bash scripts/qa resume "$D"
bash scripts/qa show "$D"
```

Inspect the completed action ledger, readiness and the original standard customer verification. Resume before a decision simply displays the pending state. To walk all three journeys with assertions and interactive approval prompts, use `bash scripts/compose_acceptance.sh` on a seeded target with the broker running.

## Agent and benchmarks

```bash
cp -n .env.example .env
chmod 600 .env
# Edit .env locally and set GEMINI_API_KEY and/or GROQ_API_KEY.
bash scripts/qa run member --mode agent --variant wording
bash scripts/qa eval --suite offline --mode both
bash scripts/qa eval --suite seeded --mode both
```

Inspect qa.choices, qa.model_calls and qa.views. Model IDs are in config/local.toml. To request Gemini 2.5 Flash where available, set gemini to gemini-2.5-flash. Gemini can route deprecated IDs to replacements. A fallback attempt consumes the same four-attempt budget; each attempt is one provider dispatch because SDK retries are disabled. Two unavailable providers produce an inconclusive run with the failed attempts recorded.

## 4 · One quote per final journey, and a preview that writes nothing

```bash
E=$(bash scripts/qa run standard-final --variant desk --id-only)
bash scripts/qa show "$E" --summary
F=$(bash scripts/qa run standard-preview --variant desk-wording --id-only)
bash scripts/qa show "$F" --summary
```

`show --summary` prints `request_key` and `submission` (dispatches, reconciles, persisted). Each journey carries a request key minted by the runner, passed in the page URL, sent by the page as `Idempotency-Key` and enforced by SQLite. `curl -s http://127.0.0.1:8765/api/requests/KEY` (use the key printed above) shows the one quote bound to it and how many times it was presented. The preview journey has no such quote: it only reads `/api/estimate`.

## 5 · Approval, then a verification-only retry

Start from the seeded bug (section 2 ended with a reset; if unsure, reset now):

```bash
bash scripts/qa reset-display
B=$(bash scripts/qa run member --id-only)
bash scripts/qa approve "$B"
bash scripts/qa verify "$B"
bash scripts/qa show "$B" --summary
bash scripts/qa reset-display
```

`verify` is a fresh process that reruns only the original customer journey and appends the result to `verifications`. It needs no approval and cannot reach the engine, so it is safe to repeat. After an approved action whose verification timed out, the recovery reads `verification_inconclusive`; `verify` can resolve it without repeating the start (the ledger's `dispatches` stays at 1). The final `reset-display` restores the seeded bug so the next demo starts from a known state.

1.2 adds an explicit way to choose the verifier. A run made with `--mode agent` verifies in agent mode by default (the original mode). If that hosted verification is inconclusive, append one deterministic attempt to the same run:

```bash
bash scripts/qa verify "$B" --verifier baseline
```

Each attempt records its `mode`, the run's `original_mode`, the `verifier` (`original_mode` or `baseline_override`) and the contract version. The remediation outcome and its single dispatch are untouched. The deterministic verifier is opt-in because a verification that quietly uses a different evaluator than the run would change what "passed" means.

## 6 · The agent trace, the experiment and a memory measurement

These are separate stages. Run each one on its own (never chain them into one pipeline): the first two change the target, and the hosted ones spend provider quota.

```bash
bash scripts/wsl_acceptance.sh preflight seeded
bash scripts/wsl_acceptance.sh canary
bash scripts/wsl_acceptance.sh agent-trace
```

Then restore the seeded bug before anything else that assumes it:

```bash
bash scripts/wsl_acceptance.sh reset
```

```bash
bash scripts/qa eval --suite experiment --mode both --repeats 2 --plan
bash scripts/qa eval --suite experiment-offline --mode all
bash scripts/qa eval-show docs/wsl-evidence/hosted-before-receipt-fix.json
bash scripts/wsl_acceptance.sh measure
```

`canary` runs ONE ordinary hosted case and is the gate for the full matrix (a live experiment that uses a model refuses to run without a passing canary for the current build). `agent-trace` runs the hosted agent on the member regression, saves the original report and diff before you decide, applies the known reviewed correction on `APPLY`, saves the updated report before it checks anything, and keeps the whole incident (browser detection, approval, correction, fresh member journey, model attempts, timings) under one run ID in `docs/measured/`. If the hosted verification is inconclusive the script exits 3 with the saved reason and the exact `verify --verifier baseline` command; the remediation outcome stays in the report. The correction is predefined and reviewed, not model-written. `eval-show` renders the archived 1.0 results with a derived typed view of the failure categories. `measure` samples one run; see [SETUP.md](SETUP.md#measure-on-the-8-gb-laptop) for how to read it.

## 7 · Diagnose a hosted run

```bash
.venv/bin/python scripts/inspect_run.py --labels RUN_ID
```

Prints, for the QA run and every verification attempt, the planner's choices (flagging fields that do not belong to their kind), the terminal code and category, dispatches, the declared intent next to the effect the app observed, and each provider attempt's typed outcome, safe field names and finish reason. It never prints element references, request keys or provider text, and it also reads 1.1 reports. See [HOSTED_BOUNDARY.md](HOSTED_BOUNDARY.md).

## Optional GitHub publication

Use a disposable repository you control. Put RP_GITHUB_REPO and GITHUB_PERSONAL_ACCESS_TOKEN in .env. Install the pinned official binary into your user bin directory (x86-64 Ubuntu). Run the install from the repository root.

```bash
mkdir -p .rp/github-install ~/.local/bin
(
  set -euo pipefail
  cd .rp/github-install
  base=https://github.com/github/github-mcp-server/releases/download/v0.27.0
  curl -fLO "$base/github-mcp-server_Linux_x86_64.tar.gz"
  curl -fLO "$base/github-mcp-server_0.27.0_checksums.txt"
  grep '  github-mcp-server_Linux_x86_64.tar.gz$' github-mcp-server_0.27.0_checksums.txt | sha256sum -c -
  tar xzf github-mcp-server_Linux_x86_64.tar.gz github-mcp-server
  install -m 755 github-mcp-server ~/.local/bin/github-mcp-server
)
export PATH="$HOME/.local/bin:$PATH"
bash scripts/qa publish "$B" --repo OWNER/DEMO-REPO
```

Use the exact configured repository in place of OWNER/DEMO-REPO. Only explicit publication sends data. After timeout repeat the same publish command to reconcile the stable fingerprint. An unresolved attempt stays unconfirmed. Check the repo directly before taking any manual publication action.

## Troubleshooting

| Observation | Next check |
|---|---|
| Tool unavailable or inconclusive | Inspect report.qa.reason and steps. Run `bash scripts/qa schema` to list installed MCP tools. Re-run setup if Chromium or libraries are missing. |
| Browser refuses writable engine socket | Use the QA launcher as an ordinary user. Check socket owner, primary group and ACL. QA must lack write access to the socket. |
| Failed request with root cause unconfirmed | Check the broker terminal, native daemon and exact checkout path. Source edits or a missing broker can preclude a supported proposal. |
| Patch refused | Compare the recorded release and diff hash with the working tree. Preserve edits and start a new run or extract a fresh demo tree. |
| Approval expired or identity changed | Review the current state and open a new run. An old approval cannot authorize a replacement container. |
| Missing RAM or disk | Run one journey at a time and inspect the separate measurements in SETUP.md. |
| Port 8765 or 8766 busy | Identify the owning process with `ss -ltnp`. Use a single checkout at a time. |
| `submission_unknown` or `submission_persisted_unverified` | A click's outcome could not be established, or the quote exists but no trustworthy receipt rendered. Read `qa.events`, `qa.submission` and `qa.observed.persisted`. Check `curl` on `/api/requests/KEY`. Neither is an application incident. |
| Every run is inconclusive after upgrading | The running backend is still the 1.0 image, which has no key lookup. Run `bash scripts/engine up` from the new directory so the image is rebuilt. |
| Exit code 0 but journey failed | A run command returns a recorded outcome. Read classification. The eval and acceptance commands return nonzero for unmet expectations. |
