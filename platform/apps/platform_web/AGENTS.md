# Platform Web Agent Guide

## Rules

- Build dense operational Deadlock tournament UI, not marketing pages.
- Use `lib/platform-api.ts` for API calls and `lib/platform-types.ts` for shared types.
- Keep sample data in `tests/`; production routes must not fall back to fabricated tournaments or profiles.
- Do not restore static HTML reference adapters under `public/` or `components/`.
- Put user-facing strings in the Russian-only `lib/i18n.ts` catalog.
- Keep hero/rank assets under `public/assets/` and follow existing placeholder conventions.
- Preserve targeted client-state updates; avoid full-page refreshes for workflow actions when practical.

## UI Quality

- Reuse existing CSS variables and component patterns.
- Check desktop and mobile for overflow, overlap, and unstable fixed-format controls.
- Keep cards for repeated items or framed tools only; avoid nested cards and decorative-only redesigns.
- Do not add broad visual systems or dependencies without a direct request.

## Verification

- From `platform/`, run `tools/platform_verify.py impact --changed-path <repo-relative-path>` and complete every owner gate it selects. UI changes use `web-quality`; UI/API contract changes also use `backend` when selected and `web-hermetic` when the affected paths require it. Do not replace canonical gates with raw test discovery or direct build commands.
- Run task-local builds, browser and test commands through `platform/tools/platform_task_scratch.py` as described in `platform/docs/agent-token-efficiency.md`. Configure generated output under `$TASK_OUTPUT_DIR`; keep the installed app venv and shared host state untouched.
