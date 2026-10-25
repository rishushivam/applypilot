# Requirements recorded for Phase 2 (tailoring and resume)

Not built yet. Each item needs a test when tailoring exists.

1. **A `listed` skill is not proof of hands-on use.** A skill that is in the profile only as `listed` (it appears in
   the candidate's own skills section but is tied to no role or project) may appear in the resume's skills section.
   **No resume bullet may claim hands-on use of it** (no "built X with Kafka" when Kafka is only listed). The
   provenance checker must reject a bullet that names a `listed`-only skill as a tool used, unless the bullet's cited
   source is a profile bullet that itself mentions that skill. Test with a profile where `Kafka` is `listed` and no
   bullet mentions it: a generated bullet containing "Kafka" must be rejected; the skills section line is allowed.
   (Background: `docs/assumptions.md` P1-A2.)
2. Every other rule in spec 7.5 stands: every bullet cites profile sources; numbers, employers, tools and dates must
   appear in the cited sources; at most 2 regenerations, then `needs_attention`.
