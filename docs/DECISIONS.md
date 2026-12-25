# St. Helena digitizing: decisions

Decisions that change how skipped deeds are handled. The generated per-deed notes (`<doc>.md`) and
`README.md` are rebuilt by `build_skip_docs.py`; this file is not, so keep policy decisions here.

## 2026-11-08: DOTD right-of-way deeds may be placed on TIGER

- **Decision:** DOTD right-of-way deeds described by highway survey stations and offsets may be placed
  using TIGER road centerlines (`tiger.roads`) when the centerline is the only road reference. The
  project plans (station equations and centerline coordinates) are NOT required.
- **Accuracy accepted:** TIGER centerlines are about 10–30 ft off. Offsets in these deeds are often 25–110 ft.
  Placements carry `confidence = "low"` and a caveat stating the TIGER tie and its distance from the
  computed line.
- **Still required:** the section must be verified in SONRIS layer 13, the strip must fall inside the
  section it names, and the row must pass the overlap check (no overlap over 100 m2 with any existing row).
- **Previously skipped for "no project centerline":** these are candidates to re-try under this decision.
- **Affected project numbers cited in the skips:** 262-06-14, 262-05-14, 846-01-05, 846-11-04, 61-08-12.
- **Reason:** user decision after the centerline question (2026-11-08). The project plans are not being requested.
