# Platform documentation governance

- Status: Active reference and maintenance how-to
- Owner: Platform maintainers
- Last reviewed: 2026-12-15

This document defines where platform facts belong and how to keep the
repository's documentation, agent instructions and project skills coherent.

## Source-of-truth map

| Information | Owner |
| --- | --- |
| Recorded development and production observations and open operational/QA gates | [`CURRENT.md`](CURRENT.md) |
| Build, deployment and QA run history | [GitHub Actions](https://github.com/StrayForest/old_sparky/actions) |
| Document routing and reading contract | [`README.md`](README.md) |
| Product behavior, user roles, permissions and workflow contracts | [`product-reference.md`](product-reference.md) |
| Components, data ownership and flow, trust boundaries and deployment topology | [`production-architecture.md`](production-architecture.md) |
| Repeatable operator actions and recovery procedures | The task-specific runbook in [`docs/`](.) |
| Project roles, local task claims/reports, routing and branch assessment | [`agent-orchestration.md`](agent-orchestration.md) |
| Executable project agent settings | [`.codex/config.toml`](../../.codex/config.toml) and the configured role files |
| Model and effort selection, task metrics and routing rollback | [`agent-model-routing.md`](agent-model-routing.md) |
| Test placement, verification gates and CI route contracts | [`test-suite-governance.md`](test-suite-governance.md) |
| Performance profiles and matrix | [`platform/performance/README.md`](../performance/README.md) |
| External-load runner safety and evidence boundaries | [`performance-external-load-safety.md`](performance-external-load-safety.md) |
| One accepted architectural decision | The relevant record in [`adr/`](adr/) |
| Prior implementation evidence and superseded checkpoints | [`archive/`](archive/) |
| Prioritized future work | [`platform-roadmap.md`](platform-roadmap.md) |
| Repository-wide or path-specific agent behavior | The nearest [`AGENTS.md`](../../AGENTS.md) |
| Reusable task workflow and trigger conditions | The relevant project skill in [`../../.agents/skills/`](../../.agents/skills/) |

One fact has one owner. Other documents may summarize it only when they link
back to the owner. A review date means that the document was checked; it is
not evidence that a production or operator-only condition is currently true.

## Instruction hierarchy

- Root `AGENTS.md` contains repository-wide rules.
- A nested `AGENTS.md` adds rules for its subtree; it must not silently
  contradict a broader rule.
- A project skill is selected by its frontmatter description and contains the
  reusable workflow for that task. Keep path-specific detail in the skill or
  the nearest nested instruction file.
- Do not add `CLAUDE.md`, `GEMINI.md` or Copilot instruction mirrors merely to
  duplicate `AGENTS.md`. Add a tool-specific file only when its behavior or
  format is genuinely different, and link the ownership decision here.

## Documentation shape

Use the smallest useful form from the Diátaxis model:

- tutorials teach a newcomer a complete path;
- how-to guides solve a known operational task;
- reference documents define stable contracts and interfaces;
- explanation documents capture context, rationale and trade-offs.

ADRs are short records of one decision: status, context, decision and
consequences. When a decision changes, add a superseding ADR and preserve the
accepted record as historical context.

## Maintenance workflow

For a code, workflow, deployment, instruction or skill change:

1. Read `CURRENT.md` and `README.md`, then the relevant owner documents.
2. Trace changed facts to code, migrations, tests, workflow YAML, deployment
   evidence or a dated external/operator report. Identify whether the change
   alters product behavior, permissions/workflow, data ownership/flow, a trust
   boundary, runtime/deployment/recovery, a verification gate or an operator
   procedure; use the source-of-truth map above to select each affected owner.
3. Update each affected owner and its navigation or directly affected links in
   the same package. Architecture and contract changes must leave their owner
   documents accurate before the change is complete. A refactor, formatting or
   test-only change that changes no owned behavior does not need a documentation
   edit; state briefly in the handoff why the relevant owner documents remain
   accurate. This is a semantic review, not a rule that every code diff needs a
   documentation diff.
4. Move completed plans and dated checkpoints to `archive/`; label them as
   historical and remove “latest/current” language from active navigation.
5. Remove obsolete commands, paths, statuses, duplicate copies and personal
   or secret data. Use configuration names and placeholders instead.
6. Read the diff as a new operator or contributor: every command should be
   copyable, every mutation should be marked, and every unresolved action
   should have an owner.

When work exposes a stale, incorrect or ambiguous instruction, or a repeated
failure shows that an instruction is incomplete, trace it to its owner document
and repair that document or its owning script in the same task before declaring
the affected stage complete. First distinguish a documentation defect from an
execution error against a correct procedure: in the latter case, follow the
existing procedure and do not add duplicate rules or checks. Replace obsolete
steps instead of appending an incident narrative. Make operational instructions
reproducible: state exact commands, required inputs and source bindings,
validation and success criteria, and abort and cleanup steps. Keep unrelated
work moving when the documentation repair does not block it.

## Checking current state

The [startup context check](agent-orchestration.md) compares the recorded dev
head in `CURRENT.md` with the local `origin/dev` tracking ref. A match means
only that the cached ref agrees with the record. A difference calls for review
when the task depends on that state. `unknown` can mean missing local Git
metadata or an invalid observations table. Routine context uses one local Git
lookup and does not fetch, query Actions, contact production or write files.
Its advisory result leaves the checkout and instruction checks independent.

For a task that needs fresh evidence, verify the exact dev ref in GitHub or
the exact workflow run and attempt using the [deployment runbook](deployment-runbook.md).
Verify an installed release through the [read-only host procedure](read-only-production-readiness.md#post-deployment-active-release-verification)
only when the task depends on installed state. Use the exact automatic
sequencer and its [QA and cleanup evidence](csp-live-qa-runbook.md) for QA.
The installed release, workflow and deploy-job results, and QA outcome are
separate observations. Health checks and a recovered release do not establish
workflow success or QA credit.

From the repository root, compare only the observations needed for the task:

```bash
python3 -B platform/tools/platform_orchestrator_state.py --repo-root . --evidence "$TASK_OUTPUT_DIR/current-evidence.json"
```

Make the evidence file in task scratch using mode `0600`. Use a JSON object
with `schema` set to the integer `1`, `repository` set to
`StrayForest/old_sparky`, and one or more of `dev`, `installed`, `deploy`, and
`qa`. Each signal is an object containing exactly four strings:
`observed_on` (UTC date in `YYYY-MM-DD` form), `source_sha` (full commit),
`reference`, and `result`. Copy only verified values using these forms:

| Signal | Reference | Result |
| --- | --- | --- |
| `dev` | `refs/heads/dev` | `observed` |
| `installed` | Exact installed `gha-<run>-<attempt>-<source-prefix>` slug | `opened_release_verified` |
| `deploy` | Exact production deploy `<run>/<attempt>` | Workflow and `Deploy production` job conclusions joined by `/` |
| `qa` | Associated deploy `<run>/<attempt>` for a skipped gate, or `<deploy run>/<attempt> + <sequencer run>/<attempt>` when dispatched | Verified automatic QA conclusion, `skipped`, or `unknown` |

Keep raw receipts, logs, credentials and private reports out of the input.
The comparison checks the closed format, source and attempt relationships and
observation dates. The caller verifies the underlying evidence. An absent
signal remains unchecked. Earlier, unbound, incomplete and unordered same-day
disagreements cannot establish a newer state. A malformed file or observations
table returns exit status 2. A completed comparison returns status 0 and prints
its findings, including differences.

Update only the affected `CURRENT.md` observation after independently
checking the source and chronology. Preserve each unmodified row's date and
keep the deploy and automatic QA bindings consistent when recording a new
attempt. Ordinary branch pushes and check invocations do not publish state
updates. Keep run history in Actions and stable rules in their owner files.

## Verification

From `platform/`, run:

```bash
tools/platform_run_quiet.sh "Platform docs gate" -- .venv_platform/bin/python tools/platform_verify.py docs
tools/platform_run_quiet.sh "Platform verification contract gate" -- .venv_platform/bin/python tools/platform_verify.py verification-contract
git diff --check
```

The docs gate checks document shape, repository-local Markdown links and
fragments, project skill metadata, and closed command-option rules in fenced
Bash snippets. Local fragments resolve against Markdown headings and explicit
HTML `id` attributes or named `<a>` anchors. The checker ignores links inside
fenced and inline code examples and parses Bash snippets without executing
them. Reviewers use the source-of-truth map and change handoff to verify that
the owner documents accurately describe the changed code. For a newly
created skill, also run the system skill creator's
`quick_validate.py` when available. A local gate blocked by a missing safe
dependency is not a pass; report it as `LOCAL GATE BLOCKED`.

## External orientation

Keep always-applied agent instructions focused and route deeper context to
task-specific documents, following [OpenAI's Codex guidance on skills and
prompts](https://developers.openai.com/blog/rethinking-skills-and-prompts-for-gpt-6-astra).
Use [skill metadata to select reusable workflows](https://developers.openai.com/plugins/concepts/skills),
and keep repository-wide and path-specific guidance scoped to the files it
governs, as described by [GitHub's custom-instructions model](https://docs.github.com/en/copilot/concepts/prompting-and-context/custom-instructions).
Use [Diátaxis](https://diataxis.fr/) as a lightweight way to distinguish
procedures, reference, learning and explanatory context, not as a reason to
create extra document layers.
