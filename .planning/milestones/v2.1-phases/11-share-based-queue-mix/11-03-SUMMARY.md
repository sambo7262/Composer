---
phase: 11-share-based-queue-mix
plan: 03
subsystem: debug-ui
tags: [debug, suggestions, queue-mix]
requires:
  - 11-01 SHARE_SOURCES / normalize_source / share_targets / SuggestionsMirror.source
provides:
  - /debug/suggestions "Queue mix" line (count vs target per share)
  - Per-row source label on the debug queue
  - Queue heading shows the real target (SUGGESTIONS_TARGET_SIZE = 40)
affects:
  - app/routers/pages.py::read_debug_suggestions
  - app/templates/pages/debug_suggestions.html
tech-stack:
  added: []
  patterns:
    - Lazy import of suggestions_service share helpers inside the route
key-files:
  created: []
  modified:
    - app/routers/pages.py
    - app/templates/pages/debug_suggestions.html
    - tests/test_pages_debug_suggestions.py
decisions:
  - "Phase 11 D-12: queue mix counts every mirror row, including rows whose track no longer resolves, so it matches what the refill allocator sees"
  - "Phase 11 D-12: the row label shows the raw source ('discovery' stays visible); NULL renders as 'vibe_fit (legacy)'"
metrics:
  duration: ~12min
  completed: 2026-12-22
  tasks: 1
  files: 3
---

# Phase 11 Plan 03: Debug Queue Mix Summary

`/debug/suggestions` now has a "Queue mix" section: one copy-friendly `<pre>` line such as `vibe_fit 24/24 · popular 8/8 · rediscovery 3/4 · new_arrival 4/4`, listed in SHARE_SOURCES order. Each queued row also shows `source: <value>`, and the queue heading shows the real target (`/ 40`) instead of a hard-coded 30.

## What Was Built

**Task 1 (308e096)**
- In the route, `SHARE_SOURCES`, `SUGGESTIONS_TARGET_SIZE`, `normalize_source` and `share_targets` are lazy-imported from `suggestions_service`.
- `queue_mix` is a list of `{name, count, target}`. NULL-source rows and weekly `discovery` rows count toward vibe_fit.
- Each queue item gains a `source_label`. The docstring section list now mentions DEBUG-06.
- In the template: the new Queue mix section reuses the existing h2 and pre classes. The heading reads `({{ queue|length }} / {{ target }})`. The meta line starts with `source: {{ s.source_label | e }} ·`. No script and no new CSS classes.
- In the tests: `_seed_mirror` gains a backward-compatible `source=None` kwarg. The new `TestDebugSuggestionsQueueMix` class has 6 tests:
  - mix counts (3/24, 2/8, 1/4, 1/4)
  - SHARE_SOURCES ordering
  - per-row labels, including raw `discovery` and `vibe_fit (legacy)`
  - an empty mirror shows 0 for every share
  - the heading shows `/ 40)`
  - the template contains no `/ 30)` and no `<script`

## Verification

- `tests/test_pages_debug_suggestions.py`: 15 passed.
- Full suite: **14 failed / 1100 passed**. The 14 failures are exactly the known baseline set (audio_analyzer x3, chat_service x4, suggestions_discovery REQUIREMENTS doc test, sync_api x1, sync_scheduler x3, sync_service x2). No new failures.
- Acceptance greps all pass:
  - "Queue mix" = 1
  - "/ 30)" = 0
  - source_label in the template = 1
  - queue_mix in pages.py = 2
  - `<script` = 0

## Deviations from Plan

None. The plan executed as written. One detail the plan left open: the mix is counted over all mirror rows (not only rows whose track resolves), so it matches what `_read_mirror_source_counts_sync` returns.

## TDD Gate Compliance

Warning: there is no standalone RED `test(...)` commit. Tests and implementation went into a single feat commit, as in 11-01 and 11-02.

## Known Stubs

None.

## Self-Check: PASSED

- FOUND: app/routers/pages.py, app/templates/pages/debug_suggestions.html, tests/test_pages_debug_suggestions.py
- FOUND commit: 308e096
