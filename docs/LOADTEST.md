# Load-test harness (v0.31)

`python -m cutover.tools.loadtest` measures the agent at production-like plan sizes and reply bursts. It builds a
synthetic plan, imports it into a throwaway SQLite file, and drives the agent's own `tick()` (and, for the race,
the Inbox button's `handlers.run_now()` in a second process). Mail and chat are the mock adapters; the classifier is
a fake that never touches the network. **No product code is involved beyond calling it**: every later scale fix
(v0.32 onward) is measured against the baseline below with the same commands.

## Safety

- Mock mail, mock chat and `DRY_RUN=true` are set explicitly; a non-mock `MAIL_PROVIDER` / `CHAT_PROVIDER` in the
  environment is refused, and so is a work directory under `/data` or inside the source tree.
- The fake classifier (default mode `sdk`) is a stub Anthropic client handed to the **real** `AnthropicLLMClient`, so
  the real retry, backoff and error-to-hold path is what is measured. Mode `simple` returns results directly.
- Run it only in a throwaway container without network, without `.env`, without `data/`:

```bash
mkdir -m 777 /tmp/cutover-loadtest
docker run --rm --network none -v "$PWD/src:/app/src:ro" -v /tmp/cutover-loadtest:/work -w /work \
  cutover-agent-agent python -m cutover.tools.loadtest idle --repeat 2 --work /work/w --out /work/idle.json \
  --check --commit "$(git rev-parse --short HEAD)" --image "$(docker image inspect cutover-agent-agent --format '{{.Id}}')"
rm -rf /tmp/cutover-loadtest
```

## Scenarios

| Scenario | What it does | Main numbers |
|---|---|---|
| `idle` | import; tick until the first ready wave is out; then `--idle-ticks` ticks with nothing to do; time `snapshot()` (Dashboard / chat) for the Cutover Manager and one Assignee | idle tick, snapshots, per-step times |
| `ready-wave` | the first tick after import: every task without open predecessors becomes ready and is emailed | ready emails, notify_ready step, emails per minute |
| `burst` | after the first wave, `--replies` replies (mix `--mix`) through the mock mailbox, then tick until no reply is pending | time to clear the queue, code overhead per reply, model calls per reply, reply age, lost / duplicates |
| `race` | the same as burst (`--race-replies`, `--race-llm-delay`), but the agent tick and the UI "Process replies now" button work on the queue at the same time | button response, model calls per reply, lost / duplicates |
| `all` | idle, ready-wave and race with `--repeat`, then burst once | |

Plan options: `--tasks --streams --lanes --fanout-every --fanout-size --cross-every --independent --people
--summaries --summary-children --seed` (deterministic by seed). Model options: `--llm-mode --llm-delay --llm-p95
--llm-error-rate --llm-timeout-rate --llm-timeout-s`. `--no-writeback` turns off the local plan write-back that the
agent does on every status change with a local plan file (on by default, as in the agent).

## Measurements

- **Code overhead per reply** = (time of the replies steps − time spent inside the model) / replies.
- **Reply age** = interpretation time − arrival time of the reply (both stamped by product code).
- **Lost** = injected replies without an interpretation at the end. **Duplicates** = repeated notification keys plus
  replies processed twice. **Model calls per reply** counts every `classify_reply` call (both processes in the race).
- **DB statement time** includes SQLite's busy waits (they cannot be separated); **'database is locked'** counts errors.
- **Per-step times** wrap `agent.main.run_step` (the product function runs unchanged).

## Targets (`--check`, all "at most"; override with `--targets file.json`)

| Metric | Target |
|---|---|
| queue cleared (s) | 300 |
| code overhead per reply (s) | 0.05 |
| model calls per reply | 1.0 |
| idle tick (s) | 2.0 |
| snapshot, Cutover Manager / Assignee (s) | 0.5 |
| lost replies, duplicate actions | 0 |
| UI button response (s) | 1.0 |

## Baseline at v0.28 (recorded 2026-12-15)

- Product code: commit `da89d23` (Merge v0.28). Harness: branch `feature/v0.31-load-harness` (adds no product code).
- Image: `cutover-agent-agent` `sha256:b558d0cf39a7592669fa06b8ae0717cde9cf5994a18cb8909bc65295f6a6763a`
  (built 2026-12-13), `src/` mounted read-only.
- Machine: developer laptop, WSL2, Docker. Numbers compare versions on one machine; they do not predict production.
- Plan: 4,000 tasks, 12 streams x 4 lanes, fan-out 10 every 40 tasks, a cross-stream link every 100, 10 % independent,
  200 people, seed 7. Local plan write-back on. Fake classifier `sdk` mode, no errors or timeouts.
- `idle`, `ready-wave`, `race`: two runs each, median shown. `burst`: one run.

| Scenario | Metric | Run 1 | Run 2 | Median | Target | v0.32 before | v0.32 after |
|---|---|---|---|---|---| --- | --- |
| idle | idle tick (s) | 2.10 | 2.00 | **2.05** | FAIL (≤ 2.0) | 2.12 | 1.89 |
| idle | snapshot, Cutover Manager (s) | 1.47 | 1.36 | **1.42** | FAIL (≤ 0.5) | 1.51 | 1.39 |
| idle | snapshot, Assignee (s) | 1.42 | 1.42 | **1.42** | FAIL (≤ 0.5) | 1.51 | 1.27 |
| idle | plan import, 4,000 rows (s) | — | — | 1.98 | — | 2.11 | 2.04 |
| ready-wave | ready emails in the first tick | 410 | 410 | 410 | — | 410 | 410 |
| ready-wave | notify_ready step (s) | 49.7 | 48.1 | **48.9** (~503 emails/min, mock) | — | 47.9 (~514/min) | **12.3** (~2,014/min) |
| ready-wave | first tick (s) | 53.4 | 51.4 | 52.4 | — | 51.1 | **15.1** |
| race (40 replies, 1 s model) | UI button response (s) | 76.1 | 78.7 | **77.4** | FAIL (≤ 1.0) | — | — |
| race | model calls per reply | 1.93 | 1.90 | **1.91** | FAIL (≤ 1.0) | — | — |
| race | agent tick (s) | 80.3 | 83.5 | 81.9 | — | — | — |
| race | lost / duplicate actions | 0 / 0 | 0 / 0 | 0 / 0 | PASS | — | — |
| burst (300 replies, 3 s model) | queue cleared (s) | 1,376 | — | **1,376 (~23 min)** | FAIL (≤ 300) | 505 † | 417 † |
| burst | code overhead per reply (s) | 1.578 | — | **1.578** | FAIL (≤ 0.05) | 1.675 † | **1.381** † |
| burst | model calls per reply | 1.0 | — | 1.0 | PASS | 1.0 | 1.0 |
| burst | reply age p50 / p95 (s) | 674 / 1,376 | — | 674 / 1,376 | — | 237 / 448 † | 204 / 387 † |
| burst | lost / duplicate actions | 0 / 0 | — | 0 / 0 | PASS | 0 / 0 | 0 / 0 |
| all | 'database is locked' errors | 0 | 0 | 0 | — | 0 | 0 |

Per-step medians of an idle tick (s): follow-ups 0.54, overdue chats 0.55, forecast 0.56, notify_ready 0.29,
summaries 0.06, everything else < 0.01. In the burst, the one tick took 1,376 s, of which the replies step 1,374 s
(900 s inside the model, 300 x 3 s; the rest is code: the Auto-summary lookup that reloads every task per reply and per
email, plus one full plan-workbook save per status change). The other steps of that tick waited until it ended.
The 243 successor tasks released by the completions were emailed inside the same replies step.

Reading the baseline:
- The race reproduces the Simulated Inbox hang: the button blocked for ~77 s on 40 replies, and the agent and the
  button classified almost every reply twice (unique interpretation rows still prevented any double action).
- Nothing was lost or done twice in any run; the database never reported a lock.
- Reply age p95 is about the whole queue time, because the replies are handled one at a time inside one tick.

Raw JSON of these runs is not kept in the repo (throwaway directory); re-run the commands above to reproduce.

## v0.32: summary-facts loader (recorded 2026-12-15)

Change: `engine/summary.load_summary_facts` reads the 8 columns `SummaryFacts` needs instead of whole Task rows (same
WHERE, same values, same rule; `tests/test_summary_facts_equivalence.py`). "v0.32 before" = commit `293c4c8`
(equivalence tests only, product code as v0.31), "v0.32 after" = commit `c160c21`. Same image, machine and plan as the
v0.28 baseline; idle and ready-wave two runs each (median), bursts one run each.

† **The v0.32 bursts used `--llm-delay 0`** (no model time), so their queue times and reply ages are NOT comparable
with the v0.28 baseline (3 s per reply); **code overhead per reply is the comparable figure.** The race was not re-run.

Additional runs (not in the v0.28 baseline):

| Metric | v0.32 before | v0.32 after |
|---|---|---|
| burst, `--llm-delay 0 --no-writeback`: queue cleared (s) | 92.2 | **26.8** |
| burst, `--no-writeback`: code overhead per reply (s) | 0.299 | **0.082** (target 0.05: still FAIL) |
| burst, `--no-writeback`: reply age p50 / p95 (s) | 31.8 / 60.3 | 8.5 / 16.0 |
| `load_summary_facts`, one call, 4,000 tasks (ms, median of 30) | 65.6 | **19.5** |
| `auto_summary_ids`, one call (ms) | 70.9 | **20.2** |
| `apply_summaries`, one call, nothing to do (ms) | 72.5 | **23.3** |
| the same three with 100 Auto summaries x 10 children (ms) | 58.4 / 73.4 / 80.7 | 20.7 / 21.7 / 26.8 |

Where the remaining time goes (cProfile of 300 replies, `--no-writeback`, after the change): the summary helper is
still about 69 % of the replies step. It is called about 2.8 times per reply (the reply snapshot, `apply_summaries` in
the reply's transaction, and once per ready email for released successors), and every call still builds facts for all
4,000 tasks and sorts them (`children_of`, `_post_order`). Going lower needs fewer calls or a narrower input (for
example a set computed once per plan import, or facts for summaries and their children only), which changes call sites
or caching: out of scope for v0.32. With write-back on, the full-workbook save per status change (~1.3 s) dominates.
