# Upgrade 1.2 → 1.3 on WSL2 (read this section first)

Release 1.3 changes tooling and the verify command; it does not change the database schema, the target app or any frozen evaluation component. Keep the 1.2 checkout (`~/releasepilot-1.2/releasepilot`) as your rollback and extract 1.3 beside it (`~/releasepilot-1.3/releasepilot`). Do not run both stacks: they share the fixed ports 8765 and 8766.

1. **Offline checks in the new directory** (no Docker, no keys): `bash scripts/setup.sh`, then `bash scripts/wsl_acceptance.sh offline`.
2. **Back up before switching stacks.** Run the new backup script with the old checkout explicitly identified. Set NEW to the actual 1.3 directory (for example, `$HOME/ReleasePilot` for a Git clone). The second command stops the old stack and keeps the volume.

   ```bash
   OLD="$HOME/releasepilot-1.2/releasepilot"
   NEW="$HOME/releasepilot-1.3/releasepilot"
   RP_OLD_CHECKOUT="$OLD" bash "$NEW/scripts/backup.sh" --check-only &&
     RP_OLD_CHECKOUT="$OLD" bash "$NEW/scripts/backup.sh"
   ```

   Stop on any failure. Confirm the backup and disposable migration check both succeeded before starting the new stack. No stack transition is required for offline checks.
3. **Switch the stack:** `bash scripts/engine up` in the 1.3 checkout; start `bash scripts/engine devops-server` in a second terminal only for incident demos.
4. **Verification-only retries now check eligibility first.** `bash scripts/qa verify RUN --check` prints whether a run may be re-verified; `bash scripts/wsl_acceptance.sh verify-append RUN` refuses unapproved, rejected, unrelated, malformed or stale runs (exit 2) before doing anything.
5. **Compare saved experiment reports offline:** `bash scripts/qa eval-compare REPORT.json --markdown out.md`.

**Rollback:** `bash scripts/engine down` in 1.3, `bash scripts/engine up` in 1.2. The volume is never deleted by any 1.3 script; the verified backup is a spare copy. Reports written by 1.3 remain readable by 1.2 (additive fields only).

---

# Upgrade 1.1 → 1.2 on WSL2 (historical, release 1.2)

Principle: **install 1.2 in its own directory. Do not delete the 1.1 checkout, its `.rp/` history, the Docker volume or `.env`.** The Compose project name is fixed to `releasepilot` and the backend/broker ports are loopback singletons, so the 1.1 and 1.2 stacks cannot run at once. 1.2 changes no database schema (the 1.1 migration already ran on your volume), keeps every existing report format readable (new fields are additive), and leaves `docs/wsl-evidence/` byte-identical.

Every command below is a separate step. Run them one at a time. Nothing here is chained into a pipeline, and the seeded-defect stages say when to reset.

## 0 · Get the diagnosis evidence from your 1.1 runs (read-only, 1 minute)

```bash
mkdir -p ~/releasepilot-1.2 && unzip -q /mnt/c/Users/hp/Downloads/releasepilot-1.2.zip -d ~/releasepilot-1.2
cd "$HOME/releasepilot-1.1/releasepilot"
.venv/bin/python ~/releasepilot-1.2/releasepilot/scripts/inspect_run.py --labels \
  pricing=4a5aa3dc-82f3-4ace-a34b-b4a926c68f09 \
  X6=808c5ed8-0a6a-4b9e-9f62-b8a754a67f6c \
  X8=a08c341d-109d-4062-ab6c-941fc8314c62
```

It reads `.rp/runs/*/report.json` only. Paste the output back if you want the causes in [HOSTED_BOUNDARY.md](HOSTED_BOUNDARY.md) upgraded from hypothesis to finding. (Your pasted heredoc from 7 December was interleaved with other lines; this script replaces it.)

## 1 · Setup, offline checks (no Docker, no keys)

```bash
cd ~/releasepilot-1.2/releasepilot
bash scripts/setup.sh
env -u GEMINI_API_KEY -u GROQ_API_KEY bash scripts/wsl_acceptance.sh offline
```

## 2 · Verified backup, then the stack switch

`backup.sh` inspects or pulls the helper image **while the old stack is still up**, pins it under a local tag, stops the old stack, copies from the volume read-only, verifies the file (SQLite header, `PRAGMA integrity_check`, columns, row count, SHA-256 sidecar) and runs the migration check on a disposable copy. It never removes the volume.

```bash
cd "$HOME/releasepilot-1.1/releasepilot"                      # the checkout whose stack is running
bash ~/releasepilot-1.2/releasepilot/scripts/backup.sh --check-only   # dry run: helper only, nothing stopped
bash ~/releasepilot-1.2/releasepilot/scripts/backup.sh --dest "$HOME/rp-backups"
```

Run it from the old checkout (or set `RP_OLD_CHECKOUT=/path/to/old`): the script stops the stack with *that* checkout's own `scripts/engine`, because the project guard compares the container's working directory, and uses the new checkout only for the verifier, the migration check and its venv. If the helper cannot be resolved it stops before touching anything.

```bash
cd ~/releasepilot-1.2/releasepilot
cp ../../releasepilot-1.1/releasepilot/.env . 2>/dev/null || cp "$HOME/releasepilot-1.1/releasepilot/.env" .
bash scripts/engine up                    # rebuilds the backend image from this checkout
```

Second terminal, same directory: `bash scripts/engine devops-server`.

## 3 · Preflight, seeded and corrected state

```bash
bash scripts/wsl_acceptance.sh preflight seeded
bash scripts/wsl_acceptance.sh baseline
bash scripts/wsl_acceptance.sh idempotency
bash scripts/wsl_acceptance.sh help-projection
```

`preflight` fails with the fix when the target source is not in the requested state, the stack is unreachable, the backend lacks `/api/requests/KEY` (a 1.0 image), the served `price.js` differs from the checkout's, or the broker is not listening. `baseline` leaves the member regression pending; reject it (`bash scripts/qa reject RUN`) or continue to the approval stage, then `bash scripts/wsl_acceptance.sh reset` before anything else that needs the seeded bug.

## 4 · Hosted: canary first, then one complete trace

```bash
set -a; source .env; set +a
bash scripts/wsl_acceptance.sh canary
```

The canary runs one ordinary case (X1) with the hosted model. It passes only on a conclusive `pass` with no refused, malformed or failed attempt. On failure it prints the provider and terminal reasons; inspect with `.venv/bin/python scripts/inspect_run.py RUN`. **Do not run the matrix until it passes.** To test the provider schema in isolation first:

```bash
RP_PROVIDER_SMOKE=1 .venv/bin/python scripts/provider_smoke.py --provider gemini
```

```bash
bash scripts/wsl_acceptance.sh preflight seeded
bash scripts/wsl_acceptance.sh agent-trace
```

`agent-trace` saves the original report and diff before you decide, saves the updated report right after approval, checks the remediation outcome and its single dispatch, and then checks the verification. If the hosted verification is inconclusive it exits **3**, prints the saved reason, and tells you the next command. The remediation result and the inconclusive attempt stay in the report:

```bash
bash scripts/wsl_acceptance.sh verify-append RUN_ID      # one deterministic attempt on the SAME run; no engine call
bash scripts/wsl_acceptance.sh reset                     # restore the seeded bug when YOU choose
```

(`verify-append` expects the corrected state, which the approved fix just produced; reset afterwards.)

## 5 · Paired experiment (only after a passing canary)

```bash
bash scripts/qa eval --suite experiment --mode all --repeats 2 --plan
bash scripts/wsl_acceptance.sh experiment
bash scripts/qa eval --suite experiment --mode both --help-notes without --repeats 1      # ablation
```

`--mode all` adds the opt-in assisted mode. `experiment` asks you to type `RUN` after printing the maximum provider attempts. Use `MODE=all REPEATS=1 STATE=seeded bash scripts/wsl_acceptance.sh experiment` to choose. Read [EXPERIMENT.md](EXPERIMENT.md) before drawing a conclusion: nothing here is an accuracy claim until you have run it.

## 6 · Resource measurement

```bash
bash scripts/wsl_acceptance.sh measure
```

Report the four series separately (WSL used, WSL swap, container use, QA process-tree PSS, Windows `vmmem`); they overlap and must not be added. Sample spacing is recorded.

## Rollback

```bash
cd ~/releasepilot-1.2/releasepilot && bash scripts/engine down
cd ~/releasepilot-1.1/releasepilot && bash scripts/engine up
```

The volume is untouched by 1.2, so 1.1 runs on it as before. Reports written by 1.2 remain readable by 1.1 except that 1.1 ignores the additive fields. To restore from the verified backup instead (only if the volume itself is damaged), copy the `.sqlite` back with a read-write helper after `engine down` and compare against the `.sha256` sidecar.

---

# Upgrade and run sequence for 1.1 (historical)

## Original 1.0 → 1.1 notes (checkout at `~/releasepilot-build/releasepilot`)

Principle: **validate 1.1 in a separate directory. Do not delete the old checkout, its `.rp/` history, the Docker volume or `.env`.**
Two things in 1.0 constrain this: the Compose project name is fixed to `releasepilot` and `scripts/engine` refuses to
touch containers whose working-directory label is another checkout, and ports 8765/8766 are loopback singletons.
So the old and new stacks cannot run at once.

## A. Fresh-install verification (no Docker, no keys, touches nothing of yours)

```bash
mkdir -p ~/releasepilot-1.1 && unzip -q /mnt/c/Users/hp/Downloads/releasepilot-hardened.zip -d ~/releasepilot-1.1
cd ~/releasepilot-1.1/releasepilot
bash scripts/setup.sh                                  # venv, locked deps, Chromium, offline tests
env -u GEMINI_API_KEY -u GROQ_API_KEY bash scripts/wsl_acceptance.sh offline
```

This uses a separate `.rp/` inside the new directory, so it does not read or write your old history.

## B. Test the database migration on a disposable COPY of your old data

The migration is additive: it creates one new table (`quote_requests`) and does not alter `quotes`, so 1.0 code
still works on a migrated database. The check below never modifies the file you give it.

```bash
cd ~/releasepilot-1.1/releasepilot
sudo docker --host unix:///var/run/docker.sock run --rm -v releasepilot_quotes:/data:ro -v "$PWD":/out alpine cp /data/quotes.sqlite /out/quotes-copy.sqlite
.venv/bin/python scripts/migration_check.py quotes-copy.sqlite
```

(If your volume has another name, list it with `sudo docker volume ls`.) Delete `quotes-copy.sqlite` when done.

## C. Switch the live stack to 1.1

Back up the volume first. Starting 1.1 on the existing volume migrates it in place (additively).

```bash
cd ~/releasepilot-build/releasepilot && bash scripts/engine down                  # keeps the volume and .rp/
sudo docker --host unix:///var/run/docker.sock run --rm -v releasepilot_quotes:/data:ro -v "$HOME":/out alpine cp /data/quotes.sqlite /out/quotes-backup-$(date +%Y%m%d).sqlite
cd ~/releasepilot-1.1/releasepilot && bash scripts/engine up                       # rebuilds the backend image
# second terminal, same directory:  bash scripts/engine devops-server
```

Keep your own settings: copy `.env` and any edits to `config/local.toml` into the new directory by hand. New limit keys
have defaults, so an old `local.toml` still loads. Model IDs are not changed by this release.

Rollback: `bash scripts/engine down` here, `bash scripts/engine up` in the old checkout. Because `quotes` is untouched,
the old backend keeps working on the migrated volume; the extra table is ignored.

## D. Live acceptance (in the new directory)

```bash
bash scripts/wsl_acceptance.sh baseline       # no keys: clean + member regression
bash scripts/wsl_acceptance.sh idempotency    # one quote per final journey; previews write nothing
bash scripts/wsl_acceptance.sh approval       # fresh-process approval + verification-only retry
bash scripts/wsl_acceptance.sh recovery       # rejected then approved service start
bash scripts/wsl_acceptance.sh agent-trace    # needs keys; one full hosted pricing trace
bash scripts/wsl_acceptance.sh reset          # restore the seeded bug when YOU choose
bash scripts/wsl_acceptance.sh experiment     # plan, confirm, then paired live run
bash scripts/wsl_acceptance.sh measure        # one-run memory measurement
.venv/bin/python scripts/native_probe.py      # real Chromium + real app on loopback; stop the Compose stack first (port 8765)
```

Fresh-install verification (A) and live acceptance (D) are different claims: A needs no Docker; D needs the engine, the
broker and, for two stages, hosted keys.
