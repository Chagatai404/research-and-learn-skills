# Video lecture playlist contract

## Inputs and objective map

Accept a syllabus, lecture notes, textbook sections, a topic list, existing curriculum/graph, research goal or any combination. Treat course sources as authoritative for assigned scope, not as independently verified scientific truth. For conflicts show both the source and the external clarification. Use a general topic route only where the user has not provided a scope. Track each objective with a stable local ID, title, source locator(s), priority, requested depth, and prerequisite objective IDs. Prefer already existing capability IDs when a verified mapping exists; otherwise keep IDs local.

Depth is the performance sought: recognize/explain, calculate/apply, derive/prove, implement, or evaluate. Map resources at this depth, not only by title. Do not claim coverage of uninspected pages or extrapolate this year's assessments from last year's notes.

## Search and evidence

Prioritize official course pages, instructor-authored series and institutional open courseware. Official indexes are particularly useful for validating video IDs and ordering. Then search for missing proof variants, algorithms, visual explanations or prerequisites. Prefer free-to-watch materials; free access does not imply an open license. Link/embed only as allowed by the source/platform; do not download, rehost or redistribute copyrighted lectures without permission. Never bypass logins, access controls or platform restrictions. Record regional/login constraints and access uncertainty rather than claiming global availability.

Keep a compact search log: queries or course indexes, important exclusions and unresolved searches. A resource needs both identity evidence and coverage evidence.

Verification levels:
- direct: direct watch page identity verified against the page or official provider, or official course index linking that exact video. Record whether playback was actually tested.
- index-only: only the official course index is accessible; a direct watch URL could not be confirmed. Clearly label as a fallback.
- pending: identity/access unresolved. Do not represent as a verified recommendation.

Coverage evidence levels:
- content: inspected video, transcript or sufficiently detailed chapters/slides with locator.
- outline: only official lesson title/description or course outline supports the match; avoid asserting exact derivations.
- unknown: insufficient evidence.

A direct link does not prove playback, free access, correctness or pedagogical completeness. Unknown duration is null; unknown segment means whole lecture with no invented timestamp. Record verification date, evidence URL and access condition. Check video titles after following links, not just search snippets. If evidence conflicts, reject or flag the item.

## Selection and sequencing

1. Place prerequisites first, unless the learner already has suitable demonstrated evidence or explicitly wants syllabus order with clearly marked bridges. Detect cycles or unresolved prerequisite dependencies; report them rather than pretending an order is valid.
2. Cover every required objective; prefer one strong resource per objective set, adding focused resources only for real gaps. Choose required resources for accuracy, depth, coverage, level and continuity before minimizing total minutes. Do not create arbitrary weighted scores or confidence percentages.
3. Canonicalize identity (e.g., YouTube video ID across watch, share and embed links) separately from the displayed URL. Keep one resource record and reuse segments only as justified; avoid duplicated full-video watch tasks. Alternative lectures are clearly optional, not mandatory.
4. If a time budget exists, first find a complete required route, then optimize length or report missing coverage and tradeoffs. Use verified durations only and sum the union of required segments per resource. For unknown durations give the known-time subtotal and count of unknown items; optional time is separate.
5. For each module add an independent recall, derivation, exercise or application aligned to its objective. Keep solutions out of the live assessment prompt. Watching, clicking, checking off a lecture and self-report are exposure/activity only, not proof of competency.

## Markdown checklist (default)

Start with scope, source versions, route assumptions, total required videos/known watch time and coverage summary (objective counts, not invented percentage of learning). Group by source week/part or meaningful prerequisite module. Each group contains:

- [ ] Lecture title — instructor / provider | required or optional | duration (or unknown)
  - Watch: direct link (or clearly labeled official index fallback).
  - Segment: verified start/end if needed; otherwise whole video.
  - Objectives: specific topics and target depth; note what the lecture does not cover.
  - Evidence: official index, transcript/chapter/slide locator or description; date checked and playback/access limitations.
  - Why here: prerequisite or continuity reason.

After each module include precise reading-only gaps and one independent check. End with a coverage audit table: objective ID, source locator, full/partial/missing video coverage, resource ID(s), evidence level and reading/next action. List unresolved searches, optional alternatives and any differences between current and historical scope. Mark completion only when the learner supplies completion information. On updates retain IDs and user progress; distinguish added/removed/replaced tasks and stale sources.

## Structured handoff (optional)

Use [video-playlist.schema.json](video-playlist.schema.json) when a caller requests machine-readable output. It is a versioned exchange contract, not a claim that any current application implements it. Markdown can be rendered from the same data. Objectives, resources and ordered modules are separate. A single resource can support multiple objectives. Validate unique IDs; all references resolve; prerequisite graph is acyclic; required sequence respects dependencies or records an explicit bridge/exception; each required objective has a coverage row; coverage claims match actual evidence; optional-only resources cannot satisfy required coverage unless clearly promoted; segment bounds are valid and within known duration; repeated segments do not inflate watch-time estimates. JSON Schema alone cannot enforce these cross-record invariants; check them in the caller.

For future graph-based learning engines, map objective IDs to existing concept/capability IDs only after resolution. Import public resource metadata and prerequisite proposals separately from learner state; the caller approves or reconciles graph changes. Preserve source provenance, completion as exposure, and independently assessed evidence as distinct records. Recompute a route after a goal, dependency, verified source or demonstrated competency changes; preserve completed tasks and avoid deleting historical evidence. No app-specific API, database or account access is required. Do not publish private source notes in a public artifact.

## Acceptance cases for evaluating an agent

- Supplied syllabus + older scanned notes: inventory both, cite exact parts/pages, retain extra proofs and mark syllabus-only topics separately.
- Independent novice subject: identify prerequisite sequence, include bridges and one check per module; do not assume mastery.
- Research prerequisite: select only material needed for the actual next research action and include an independent application check.
- Link mismatch / blocked YouTube: reject mismatch, accept official-index evidence with honest playback status, never invent a video ID or timestamp.
- Same lecture covers three objectives: one canonical resource and one watch task unless verified segments warrant splitting; no inflated time.
- No exact proof video: mark partial or missing video coverage and attach a precise reading; never present reading as video.
- Offline host: output provisional scope and pending searches; no fabricated links or coverage.
- Revision with learner progress: retain stable IDs and completion; no mastery promotion from watch activity.
