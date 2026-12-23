# Project Retrospective

*A living document updated after each milestone. Lessons feed forward into future planning.*

## Milestone: v2.1 — Suggestions Freshness

**Shipped:** 2026-12-23
**Phases:** 2 | **Plans:** 6 | **Sessions:** 1

### What Was Built
- Plex popularity (`ratingCount`) and `skipCount` synced; popularity ranked within each artist
- Song-level dedupe (rated on any album / duplicate copies), skip filter, queue size 40
- Share-based refill (60/20/10/10) with carry + overflow + backfill so the queue never stalls
- `/debug/suggestions` queue mix and per-row source tags
- Epoch `last_viewed_at` normalization (fixed a latent bug: the soft-negative sweep had never fired)

### What Worked
- Locking user decisions in the milestone discussion (shares, "not all Coldplay", single deploy) meant no discuss-phase round-trips; CONTEXT went straight from those decisions
- Skipping research for well-understood code paths kept ceremony lean without hurting quality
- Code review earned its keep: both phases had real critical bugs (deficit-1 stall, share starvation, epoch date comparison), each fixed with a test that failed on the old code
- Single combined deploy + log lines designed for UAT ("Library signals after sync:", "refill shares:") made NAS verification a one-paste check

### What Was Inefficient
- `gsd-sdk milestone.complete` auto-extracted junk accomplishments from SUMMARY files; MILESTONES entry had to be rewritten by hand
- The first post-deploy refill ran before the library sync populated popularity ranks, so the popular share started empty; a deploy runbook step ("sync first, then play") would have shown the full mix immediately
- Log labels written during review (`rediscovery=4/0`, discovery `removed=40`) read as bugs on the NAS and needed code inspection to clear

### Patterns Established
- Pure allocation function (`allocate_share_slots`) + per-share SQL pool readers + shared variety state across shares in one refill
- `_raw_int_attr` — read PlexAPI attributes from raw XML to avoid per-track reload-on-None HTTP calls
- Per-event-loop lazy asyncio lock for refill serialization
- Startup idempotent data-normalization UPDATEs in `init_db` alongside column-add migrations

### Key Lessons
1. When a new feature depends on synced data, write the UAT/deploy steps in the order that data becomes available (sync → play → inspect).
2. Log lines meant for human verification should print the numbers a human will compare (picked vs effective budget), not internal intermediate values.
3. Mixed storage formats for the same column (epoch vs ISO) silently break string comparisons. Normalize at the write boundary and migrate existing rows once.

### Cost Observations
- Model mix: ~100% opus (quality profile)
- Sessions: 1 (with one context compaction)
- Notable: two-day milestone end-to-end, including review fix rounds

---

## Cross-Milestone Trends

### Process Evolution

| Milestone | Sessions | Phases | Key Change |
|-----------|----------|--------|------------|
| v2.1 | 1 | 2 | Decisions locked at milestone start; no discuss-phase; single combined deploy |

### Cumulative Quality

| Milestone | Tests | Coverage | Zero-Dep Additions |
|-----------|-------|----------|-------------------|
| v2.1 | 1108 passing (14 known baseline failures) | — | 0 new deps |

### Top Lessons (Verified Across Milestones)

1. NAS is the test environment: make every new behavior observable in logs or `/debug/*` (v2.0 + v2.1).
2. Existing DBs need explicit column-add and data migrations; `create_all` is not enough (v2.0 + v2.1).
