# Roadmap

Work that is designed but not authorized to build. Each item states the gap it closes, the approach
settled for it, and the gate that must be met before it starts. Nothing in the current plans depends
on anything here. Companions: [Block 2 editorial architecture](editorial-architecture.md),
[Block 3 publishing architecture](publisher-architecture.md),
[Block 3 implementation](publisher-architecture.md), and the
[decision log](decision-log.md).

---

## Sources without public RSS

**Status: deferred. Ignore sources without public RSS feeds for now.** Settled 14 September 2026.

Zetland, Weekendavisen, AP, and Reuters are candidates to revisit. Hosted services such as
[RSS.app](https://rss.app/), [Feeder](https://feeder.co/), and
[Inoreader](https://www.inoreader.com/) can generate feeds from public web pages, potentially filling
these gaps while existing first-party RSS collection stays direct. RSS.app extracts entries
automatically or through a visual builder, optionally renders JavaScript, and periodically updates a
hosted RSS feed. Feeder explicitly offers AI-assisted extraction; RSS.app's use of an LLM was not
established. This buys managed extraction and hosting, not complete wire coverage or subscriber text.

RSS.app is the first trial candidate if this is revisited; it advertises AP and Reuters support, but
actual output for all four publishers remains untested. Feeder and Inoreader are more attractive if a
personal reader is also wanted. Check current pricing and external-feed export limits before choosing.
Weekendavisen's Google News sitemap, already recorded in the source contracts, is a possible
first-party alternative to generated RSS.

**Gate:** explicitly decide that missing-source coverage warrants expanding the first-party RSS policy.
Then trial output against public listings for missed articles, stable URLs/IDs, accurate dates, usable
teasers, and refresh/item-window limits. Retain third-party provenance; generated ordering is not
publisher-prominence evidence, and generated summaries are not publisher-authored text. Local XML
processing can remain deterministic, but upstream extraction adds uncertainty and page-change failures.
No integration or scraping work is authorized by this note.

References: [RSS.app extraction and limitations](https://help.rss.app/en/articles/10522151-generator-and-builder-faq),
[Feeder AI feeds](https://feeder.co/product/ai-feeds),
[Feeder RSS/JSON export](https://feeder.co/help/rss/how-to-export-your-posts-as-rss-and-json-feeds/).

---

## Edition revisions and correction notices

**Status: designed; promoted on 30 September 2026, now that the site is delivered and shared.**
Settled 11 September 2026 as deferred.

**The interim path, used once on 30 September 2026.** A layout fix was pushed to the live paper by
publishing the day's checked edition again under a new id (`<id>-second-printing`), keeping its number
and cutoff, with the name "Wednesday edition, second printing". The store orders by cutoff and then
generation time, so the reprint became the latest without changing the day, and the archive shows two
rows for it. That is the newspaper's honest answer to a mistake, and it works today with no new code,
but it is hand-assembled and leaves the original unlinked to its correction. The design below turns it
into a routine action.

### The gap

The first release publishes each edition id exactly once. A mistake is corrected in the next edition,
and the erroneous edition stays as published. That is acceptable for a pilot and wrong for a newspaper:
a correction should be attached to the piece that was wrong, at the address people already have for it.

### The approach

Standard newspaper practice: the erroneous text stays where it was published, and a correction is
appended rather than the record being replaced. This is achieved without weakening the immutability of
the store, because the plan already has two layers and the notice belongs in the mutable one.

**Revision-qualified permalinks.** Every revision of an edition has its own immutable bundle at
`n/<edition-id>/r<revision>/` and its own permalink at `/n/<id>/r<N>/`. Every link the site emits uses
the qualified form, so a link a reader copied stays pointing at exactly what they read, including a
critic's link to an error. The bare `/n/<id>/` becomes a shell redirect to the newest revision. The
archive and the latest pointer follow the newest revision. The device pointer advances to the newest
revision that produced pages.

**The notice lives in the release, not the bundle.** The web page template reserves a marked placeholder
near the masthead. When the release is built, any revision that has been superseded has its page written
into the release as a derived copy rather than a hard link: the store's HTML with a notice substituted
into the placeholder. The notice says when the edition was revised, what changed, and links to the new
revision. Its text comes from the newer bundle, which carries an optional `correction_note` from block 2
in the contract. Every other file stays a hard link. The manifest keeps hashing store bytes; `verify`
regenerates the derived copy and compares it.

What weakens, deliberately and in one place, is the rule that the served page is byte-identical to the
store, and only for superseded revisions. Immutability of the record is untouched: the store bundle is
still published by one rename, read-only, and hashed.

**Why not edit the original.** Editing the bundle stales the manifest hashes, makes `verify` learn which
edits are legitimate, turns the read-only mode into decoration, and loses the one-rename publication
guarantee, all to write one sentence the release layer can write for free. It is also less honest to a
critic: an edited original invites the question of what else was edited. A hashed original plus a
visibly separate notice answers it.

### What it costs

The contract gains `edition.revision` and an optional `correction_note`. The store path gains one
segment. The web template gains the placeholder. The release build gains one substitution step. `verify`
gains one branch. The acceptance criterion that re-publishing an id fails becomes re-publishing an id
and revision fails. Block 2 gains the ability to re-issue an edition with an incremented revision through
its own validation boundary, which is also how human overrides would enter: an edited headline or a
pinned story becomes a recorded override that creates a new revision, never an in-place rewrite of
generated JSON.

### The gate

Met on 30 September 2026: a fix was needed on a published edition and the hand-assembled reprint
served, but only just. Build it after the staging paper below, since a re-issue should be rehearsed
there first.

---

## Late discoveries in the candidate window

**Status: designed, not scheduled.** Recorded 30 September 2026, from finding 7 of
[the block 2 review](reviews/block-two-code-review-2026-09-30.md).

### The gap

The desk asks block 1 for `export --since <cutoff minus 72 hours> --until <cutoff>`, and the export
selects on publication time alone. An article published four days ago but first observed today, or an
older article a publisher corrected today, never enters the window, so the `newly_observed` flag the
desk computes can only mark rows that were admitted anyway. The editorial architecture plan says
plainly that a publication window is insufficient on its own and that a changed-since input handles
late discoveries and corrections.

### The approach

Block 1's export gains a bounded observation input, `--observed-since <previous cutoff>`, that adds
articles first seen or changed since the last edition whatever their publication time, deduplicated
by article identity with the publication-window rows, each carrying its provenance (why it is in the
bundle). The desk's window builder then reads both, keeps `newly_observed` as it is, and marks
late-discovered and corrected rows so the ranking's recency term can treat them honestly: a late
discovery is new to the paper, a correction is a development of a covered story. The producer's own
limit stands: changed-since sees content changes from the retained revision stream, not every
intervening publisher edit.

### What it costs

A day: the export flag and its SQL in block 1 with tests for an old newly seen article and an old
corrected one, the window builder's second input, and the two provenance marks in the ranking.

Two facts about block 1 bound what this can deliver, and both are by design. `rebuild-articles`
restores an article's historical change time when it repairs a row, so a repair is invisible to a
changed-since export: the observation input will surface late discoveries and publisher corrections,
never the owner's own repairs. And the export now runs under the collector's process lock, waiting up
to ninety seconds for a poll in flight, so the cursor it stamps can never fall behind rows that poll
commits; the observation input inherits that guarantee for free.

### The gate

None on the code. Do it when a real late discovery or correction is seen to have been missed, or with
the next block 1 change, whichever comes first.

---

## A staging paper

**Status: designed, not scheduled.** Recorded 30 September 2026.

### The gap

Every change to the pipeline runs for the first time on the production paper at 05:30, with nobody
watching. The failures met so far, a Node version on the job's PATH, a guard that refused the
owner's work in progress, a column layout that only misbehaved in Safari, were all in the publishing
and scheduling layers, and each was found by readers or by the morning's failure notice. The local
`preview` action covers layout and copy, but not delivery, the edge functions, the archive on a real
index, or the launchd environment.

### The approach

A second, complete paper that nobody reads. Everything is already parameterised, so it is
configuration rather than code:

- A second publish root, `publisher/var/staging/site`, with its own store and releases.
- A second bucket and CloudFront distribution at `staging.copenhagen-daily.net`, with the same edge
  functions and the same `noindex` posture, and the deliver IAM policy widened to both buckets.
- A `target` on the desk's delivery config (`live` or `staging`) that `deliver`, `verify-live`, and
  `run` accept, so any edition, the golden editions included, can be published end to end to staging
  with one flag, through the same launchd environment when wanted.
- A rule: a change to block 3, the desk runner, the delivery step, or the jobs is published to staging
  with the golden edition or the day's copy, and checked there by `verify-live --target staging`,
  before it is committed to `main`.

The model sessions do not run against staging routinely. Their output is validated by the
deterministic tools before anything is published, and staging exercises the layers where the failures
have actually been, at no editor cost.

### To do alongside it: recovery must verify the whole release

The block 3 code review of 30 September 2026 (finding 3 in
[the review](reviews/block-three-code-review-2026-09-30.md)) showed that recovery after a crash verifies the
candidate bundle, the shared assets, and the manifest's copy in the release, but not the rest of the
release shell: `index.json`, `latest.json`, the archive and navigation pages, the root page, and the
historical links. A shell file corrupted between the durable intent and recovery is activated as it
stands, and the next publish fails while reading the live index. The fix is a digest inventory of the
complete release in the durable intent, validated before activation, with the failure evidence kept
and `live` left alone when it fails. It changes the journal format, so it belongs with the staging
paper: build it, rehearse a corrupted release on staging, then let it reach production. The review's
other findings, on recovery (1, 2), verification (4), and the device path (5, 6, 7), were fixed the
same day.

### Also alongside it: two loose ends from the block 2 review

Both are small, both touch the run's journal, and both should be rehearsed on staging with an
interrupted run rather than tried on the morning paper.

- **The send-back counter is not persisted.** A run resumed after an interruption starts its check
  at round one again, so an edition that had already spent its one send-back can be sent back once
  more. Record the round and whether the saved verdicts were the final ones in the run directory,
  and let the resumed check continue from there.
- **Status and phase files are written in place.** A process or machine failure during a write can
  leave a truncated `status.json` or phase file that the presence-based resume treats as a
  checkpoint. Write them to a temporary file and rename, as the thread registry already does, and
  have the resume validate a checkpoint before trusting it.

### What it costs

An afternoon for the paper itself: the bucket, the distribution, the certificate's extra name, the DNS
record, a dozen lines in the desk config, and the `target` option in three actions. Running cost is
nil on the free CloudFront plan. The recovery inventory is a further day, mostly tests; the two loose
ends above are an hour or two each.

### The gate

None. It should go in before the next change to block 3 or the delivery path, and before the
correction path above is built.

---

## Terraform for the delivery

**Status: wanted, not scheduled.** Recorded 30 September 2026.

### The gap

Everything on the AWS side, the bucket and its policy, the distribution and its two functions, the
certificate, the hosted zone's records, and the deliver user with its inline policy, was created in
the console. It works, it is documented in [AWS delivery](aws-delivery.md), and it cannot be
reproduced except by hand.

### The approach

One Terraform module for a paper: bucket, distribution, functions, certificate name, DNS records,
and the IAM policy statement that lets a deliver user reach it. Import the live resources into its
state and confirm a plan shows no drift before changing anything. The staging paper above is the
same module applied a second time with a different name, which is the practical reason to write it
first.

### What it costs

A day, most of it the imports and the two functions' source in the module.

### The gate

None. Do it before the staging paper, since that is a second copy of exactly this.

---

## Headlines-only degraded edition

**Status: deferred. Not in the first release.** Settled 24 September 2026.

### The gap

When the editor or the checker fails or runs past its wall clock, the run stops, the last activated
edition stays in place with its own date, and the 07:30 retry resumes the run from its first missing
file. If that fails too, the reader has yesterday's paper until someone reruns by hand. On a morning
with real news that is a paper the reader does not get. A clearly labelled headlines-only edition,
built by deterministic policy from the ranking alone, would give the reader today's headlines with
links and no copy.

### The approach

The ranking already exists as a file before any writing happens. A degraded edition takes the top of
`ranking.json`, uses each story's primary headline and link, writes no copy and no callouts, marks the
edition emphasis as degraded, and carries a coverage note that says the desk did not write today. It
goes through `build`, `validate`, and `publish` like any other edition, so the contract, the store, and
the receipt are unchanged. It never reuses an old summary against corrected source text, and it never
presents itself as a written edition.

### The gate

The runner has failed for real, on 29 and 30 September, and each time the paper was late rather than
missing: the retry or a rerun by hand got it out. The gate that is left is a morning on which neither
did, with real news in it, and the owner would rather have had the headlines than yesterday's paper.
Do not build it for lateness; the retry and the notifications are the answer to that.

---

## More golden editions

**Status: wanted, not scheduled.** Recorded 24 September 2026.

One golden edition exists, `examples/2026-09-15-morning`. It is the quality bar, the worked example
the desk skill reads, and the fixture for `build` and the checker. The style guide, `STYLE.md`, now
exists as a first draft written from the three editions of 15, 19, and 24 September and the checker's
notes on them, so the example is no longer the only writing reference, but one is thin: a quiet day, a
day dominated by one story, a day with a material correction, and a day where a Danish outlet made
sport or culture news are each a case the desk skill will meet and the examples do not yet show. The
mechanism is already in place: a run the owner judges good moves from `runs/` to `examples/` with its
notes. The work is the judging, one edition at a time, from the scheduled runs now accumulating.

**Gate:** none. Add one whenever a run is judged good and shows something the existing examples do not.

---

## Monitoring and observability

**Status: designed, not scheduled.** Recorded 30 September 2026. The owner's stated reason is to
be able to claim, credibly, the technologies that keep software running in production; the design
below is chosen so that every layer also earns its place in this project.

### The gap

Today's signals are the ones the desk posts to Discord: a failure notice from the 05:30 edition run
or its 07:30 retry, the `verify-live` verdict at 06:00 every morning, good or bad, and the 09:00
freshness job when no edition is fresh. Behind them are block 1's `health` command, a `status.json`
per run, and the launchd logs. Because the verify job speaks every day, its silence is itself a
signal, which covers most of the case where the Mac never ran a job (asleep, agent unloaded, PATH
broken, which is how the 30 September edition was late); but a person has to notice the silence, and
the verify job is a launchd job on the same machine. Nothing is kept over time, and nothing ties an
edition's quality back to what the model sessions did.

### The approach, in order of value for effort

**1. A dead-man's switch for the scheduled jobs.** Healthchecks.io (open source, free tier) or
Cronitor. Each launchd job pings a URL on start and on success; the service alerts when the 06:00
verify job's ping has not arrived by 06:30, or the edition's success ping by 08:00, after the retry.
This turns the silence into a message from outside the machine, which is the one thing the Discord
verdict cannot be. An hour's work. Do this first.

**2. OpenTelemetry for metrics, logs, and traces.** OpenTelemetry is the vendor-neutral standard and
the name that matters on a CV. Instrument the block 2 runner so each run is a trace with a span per
phase, and emit metrics from numbers already computed: poll duration and database time in block 1,
articles per feed, feed failures, phase durations, editor turns and cost, strikes per edition,
delivery time, and edition age as a gauge. The headless Claude Code editor session exports natively
with no code: `CLAUDE_CODE_ENABLE_TELEMETRY=1` with the OTLP metrics and logs exporters set in the
runner's environment emits session count, cost, token usage and tool events, and
`OTEL_RESOURCE_ATTRIBUTES` tags each session with its edition id. Codex has an `[otel]` exporter for
logs and traces in its config, though `codex exec` does not yet emit metrics. Push straight to
Grafana Cloud's free tier (hosted Prometheus, Loki, Tempo) rather than running a collector on the Mac;
a batch pipeline pushes, and Prometheus scraping assumes a long-lived server.

**3. Dashboards, alerts, and one SLO.** Grafana dashboards over that data: edition timeline, poll
health, cost per edition, strike rate per brief version. Alert rules worth having: no edition by
08:00, poll database time above a minute, a feed failing three polls running, cost per edition above
a threshold. Then state one service-level objective, such as "the paper is on the site by 06:00 on
95% of weekdays", which is what `verify-live` already measures one morning at a time; talking about
SLOs and error budgets from experience is what separates having run software from having installed a
dashboard.

**4. LLM observability.** The field's tools are Langfuse (open source, self-hostable: traces, cost,
prompt versioning, datasets, scores), Arize Phoenix (open source, on OpenTelemetry, strong on evals),
LangSmith, Braintrust, and Weights & Biases Weave. Langfuse fits best because its trace, score, and
dataset model matches what block 2 already produces. Each run becomes a trace; the scores are numbers
the runner already computes (strikes, send-backs, stories fallen to the headline, the editor's
self-reported checks); the golden edition and the seeded-error edition become datasets, so every
change to the handbook, style guide, or checker brief gets a regression run before it goes live.
Record a hash of the skill and brief files on every trace, so a change in strike rate can be tied to
the brief change that caused it. The question of how conservative the checker is then becomes a chart
rather than a transcript search.

**5. The AWS side: a CloudWatch Synthetics canary.** The one check that catches a dead Mac is one
that does not run on it. A CloudWatch Synthetics canary, on the `GET`-only or Node runtime, fetches
`https://copenhagen-daily.net/live/latest.json` every hour, parses the edition date, and fails when it
is not today's after 06:30 Copenhagen time; a CloudWatch alarm on the canary's `SuccessPercent` metric
notifies through an SNS topic to email and, through a small subscription, to the same Discord
webhook the desk uses. The canary also keeps a screenshot and HAR of the front page on every run,
which is a free visual record of what readers saw. Cost is on the order of a dollar a month at that
cadence. It replaces the Lambda sketched here before: same outside vantage point, less to write,
and the canary, alarm, and topic are the things a reader of a CV recognises. Define it in CDK or a
CloudFormation template in `docs/aws/` next to the delivery stack, so the whole AWS side is one
deployable unit. CloudFront already reports requests and errors to CloudWatch for free, and standard
logs to S3 with Athena would answer readership once the link is shared. None of this exists today.
Recorded 8 October 2026 after the morning the desk could not log in: the Mac's own notices covered
that case, but a Mac that is off sends no notice at all.

### What not to do

Run Prometheus scraping on a desk machine that sleeps, adopt Datadog at its price for a one-person project, or stand up
an ELK stack. Each is more to operate than the thing being watched.

### The gate

None for step 1; it should go in before the next week of scheduled runs. Steps 2 to 4 wait until the
scheduled pipeline has run unattended for a fortnight, so the dashboards show a steady state rather
than the shakedown, and so the instrumentation is added to a runner whose phases have stopped moving.

---

## Multi-page device output

**Status: deferred. Not in the first release.** Settled 11 September 2026.

### The gap

The first release renders exactly one device page. On a busy day the fit policy drops callouts and then
omits optional stories, so the panel shows less of the edition than the web does. A second page would
let the panel carry more of the paper. The reading-time cost is real: a page is read at arm's length,
and a two-page paper on a display that shows one page at a time is two separate visits.

### The approach

**An ordered list of pages, each with its own composition.** Page 1 keeps the three lead compositions.
Inside pages need their own catalog entries, because they have no lead: an *inside* composition with
three to five medium-length secondaries and a *briefs* composition that is briefs-heavy. Page 2 without
a composition of its own is not a design; it is page 1 with a hole where the lead was.

**Fit policy gains a budget.** `fit_policy.page_budget` and `page_maximum`, defaulting to 1 and 2. The
repair ladder gains a step between composition substitution and omission: move the story to a later
page within the maximum, restarting the ladder. Repairs apply page ascending, then slot order. Never
split a sentence across pages; a story moves whole. The receipt and the composition record gain a
`page` per story and a `pages` count.

**File naming is already reserved.** `device/page-1.png` is numbered so that `page-2.png` is additive.
Each page is its own document at its own URL; never stack pages in one document and clip.

**Delivery is a second file on the site, or a second playlist slot.** Today the kitchen screen's
TRMNL Image Display plugin reads `device/current.png` from the site. A second page is a second file
delivered the same way, beside it, and on the TRMNL side one Image
Display instance per active page, in reading order, with page number, page count, edition date, and
edition ID visible on every page. Publication and device refresh are separate events, and a playlist
is not a transactional document viewer: the hosted service may refresh slots at different times. With
a fixed two-slot configuration, generate a truthful "end of edition" second image when an edition has
only one page, so the panel cannot keep showing yesterday's page two. Verify multi-page refresh and
next-screen navigation on the actual firmware before relying on it.

### What it costs

Two new compositions with device trials at physical size, the page dimension through the fit engine,
receipt, composition record, and manifest, a second delivery slot, and the test cases a one-page paper
does not need: a two-page edition, a one-page edition after a two-page day, and the end-of-edition slot.

### The gate

A week of real editions in which optional stories are omitted often enough to matter, judged against
the reading-time cost of a second visit. Since 30 September 2026 the lead is the only required story
and every other story is optional in prominence order, so the other half of the old gate, repeated
required-story fit failures, now means a lead that does not fit, which is a layout bug rather than a
reason for a second page. The lead is never silently omitted from a successful device edition.

---

## Multiple titles

**Status: deferred. Not in the first release.** Settled 11 September 2026.

### The gap

The first release is one newspaper. A second remit, for example a sports-and-culture paper beside the
news paper, is a second title: its own policy, schedule, masthead, archive, and panel image, publishing
one public edition that everyone gets.

### The approach

**Block 2 shares the expensive work.** Collection, clustering, and matching run once across all titles.
Each title's policy selects and orders from the shared candidate set, which is ordinary ranking code
with no model call in it. Selection happens before writing: the selections are unioned, each distinct
story is written exactly once, and each title's edition draws its own subset from that written pool. A
second title therefore adds writing cost only for stories the first did not run and no matching cost at
all. Repeat-suppression memory and selection state are keyed by title, because two titles are two
publications with their own continuity, and a story may legitimately appear in both. Relevance
assessment caches per title, since it depends on the title's policy; matching and writing cache across
titles. Each title has its own editorial policy file and section-vocabulary table. Titles publish
independently: one title's failure must not delay or block another's edition.

**Block 3 puts the title in the path.** `config/title.yaml` becomes `config/titles.yaml`, keyed by title
id, and a title block 3 does not know is `resource_not_found` rather than a guess. Edition ids are unique
only within a title, so the store and release gain a `<title>/` prefix:

```text
store/<title>/n/<edition-id>/      bundles, unique because the title is in the path
live/<title>/index.json            that title's activated release index snapshot
store/a/<layout-version>/          shared assets stay title-independent
live/<title>/                      that title's site root, latest.json, archive/, go/
live/<title>/n/<edition-id>/       hard links into the store
live/<title>/device/current.png    that title's panel image
```

Every pointer answers its question per title, so a reader of one title gets that title's latest edition
and a panel showing one title gets that title's latest page. Web permalinks gain the same segment, so a
link identifies the paper as well as the issue. Titles are independent all the way down: one title's
failed build cannot disturb another's, and adding a title is a config entry plus a masthead, not a code
change.

### What it costs

One path segment through the store, release, permalink routes, and `verify`; the config file keyed by
id; per-title keying of block 2's memory and cache tables; a second policy file and section table; and
a test that two titles publishing the same edition id on the same day do not collide.

### The gate

A second remit is actually wanted. Do not build the prefix for one paper.

---

## Visual prominence capture

**Status: deferred. Not authorized to build.** Recorded 9 September 2026.

### The gap this would close

Prominence answers "how prominently did this publisher display the story", which is the publisher's own
judgment of importance and the one signal breadth cannot supply. Breadth says many publishers cared.
Prominence says one publisher cared a great deal, which is how a single-publisher scoop gets recognised
instead of buried.

Only Børsen's homepage feed and Jyllands-Posten's top-stories feed supply it in a way that counts.
Feed ordering was tested on 8 September 2026: homepage feeds are editorially ranked, while every
`latest` feed and most section feeds are in strict reverse-publication order and therefore carry no
placement signal at all; the policy's `ranked_feeds` is exactly those two. Only the nine Danish
scoring publishers contribute to prominence, so the international homepage feeds do not enter the
calculation, and the other seven Danish publishers are recorded as unknown. Capturing the nine Danish
homepages is therefore the whole of this item.

### Why the obvious fixes were rejected

**Per-publisher markup extraction** was assessed against the three Danish homepages on 9 September 2026.
Politiken is tractable, exposing `data-article-id` in document order plus `data-page-section` naming the
layout slot and an explicit `data-is-super-article` flag. Berlingske hides its content in a `__NEXT_DATA__`
blob with no article-shaped nodes at reasonable depth. DR is server-rendered but carries no semantic
attributes and uses hashed class names that change on every build, so a scraper would break silently and
return plausible wrong numbers rather than an error. One publisher out of three is not worth a subsystem.

**Reading rendered markup with a browser** solves nothing that plain HTTP does not. All three homepages
are server-rendered, and hashed class names are hashed in a rendered DOM too.

### The shape worth building

Capture the page and have a vision-capable model read it. This is the one approach that is
publisher-agnostic: one prompt serves all nine, a redesign does not break it, and any page legible to a
person stays legible to the model. It also measures the actual quantity, since prominence genuinely is
size, position, imagery, and whether a story sits above the fold. Every markup signal is a proxy for that.

Three constraints make it sound rather than merely clever.

**Put the browser in its own component, not in block 2.** Both architecture plans state that the
editorial model has no browser and no acquisition tools, and that neither the model nor the publishing
browser fetches publisher pages. That is a containment boundary. Untrusted publisher text currently
reaches block 2 as data from a file it cannot influence; giving block 2 a browser would make prompt
injection from a publisher page a live path. Instead add a small capture component that owns the browser,
runs on a schedule, holds no editorial model credentials, talks to nothing downstream, and emits ranked
observations into the appearance records block 1 already produces. Block 1 stays browser-free and block 2
stays fetch-free.

**Let it rank only what RSS already collected.** The model returns an ordered list of headlines; code
matches each to a known article by URL or title and discards anything unmatched. The capture can reorder
the newspaper's existing candidates and can never introduce content into it. This is both a cheap
validator and the property that makes the whole idea safe.

**Capture once per edition, immediately before the run.** Front-page position is wanted at deadline, not
as a time series. Nine renders and nine model calls per edition is negligible. Continuous polling would be
hundreds of captures a day and easily the most expensive thing in the system, spent on the smallest term
in the ranking formula.

### Choosing a tool, when the time comes

No preference is expressed here between self-hosted browser automation and a hosted capture service. The
requirement is a rendered page image plus a stable way past consent and paywall interstitials. Decide on
these axes rather than on a product name:

| Axis | Self-hosted browser | Hosted capture service |
|---|---|---|
| Consent walls, bot challenges, IP reputation | Yours to solve, and the hardest part | Largely handled, which is the main thing being bought |
| Third party sees the target URLs | No | Yes, and it fetches on your behalf, which changes the posture toward publishers |
| Marginal cost | None beyond compute | Per request, negligible at nine per edition |
| Failure surface | A browser to pin and keep working | An external dependency and its availability |
| Reuse | Block 3 already pins a browser, though for a different purpose and under a different boundary | New dependency |

At nine captures per edition the volume is too small for per-request cost to matter, so the
decision turns on who handles bot mitigation and whether routing publisher URLs through a third party is
acceptable. Some hosted services also return structured extraction, which would substitute for the vision
model but reintroduces the markup-reading fragility this design exists to avoid.

**Hosted services to explore first: Tavily and Firecrawl.** Both fetch and render a URL on your behalf
and return the page as text, structured content, or a screenshot, and both are built to get past the
consent walls and bot challenges that are the costly part here. Evaluate them on the axes above and on
three specific questions: whether they return a full-page screenshot of the rendered homepage, which is
what the vision model needs; whether a Danish consent wall is dismissed or captured as the page; and
whether their terms and the publishers' terms permit fetching a homepage on a schedule. Their extraction
output is a secondary interest, since the design reads the image rather than the markup. Neither is a
commitment; the self-hosted browser block 3 already pins remains the comparison.

### What remains genuinely costly

Getting to the page. Every Danish site presents a consent wall, and some add paywalls and possible
bot challenges. That is per-publisher work, though it is one-time session state rather than selectors
that churn with redesigns. Rendering pages to extract editorial ordering also sits further from a
publisher's terms than reading their feed, which compounds the redistribution question recorded elsewhere.

Prominence would also stop being deterministic, moving from a computed number to a retained model
judgment. The existing mitigation applies: retain the accepted response and its inputs.

### The gate

Do not begin until the editorial log shows a recurring, named complaint that single-publisher scoops are
being buried, across at least several weeks of real editions. Prominence carries a tenth of the ranking
weight, the restriction to two ranked surfaces has only run in production since the desk was scheduled
and has not been measured against the editions it produced, and building an acquisition subsystem for
the smallest term before that evidence exists is the wrong order.

---

## Shell-free editor for non-Claude desk providers

**Status: designed, not scheduled.** Recorded 27 November 2026, from the design review of the
modular model providers rollout.

### The gap

Block 2's `writer` and `checker` roles are portable across `claude` and `codex`: the Claude writer
runs in `read_dir` mode (`--tools Read` inside `stories/<id>/`), while the Codex writer and every
checker (`claude` and `codex`) run as tool-free (`text_only`) sessions with zero shell or
filesystem access. The `editor` (desk) session stays locked to Claude because today it executes two
shell actions (`edit_news.sh check-clusters` and `edit_news.sh score`), writes files inside the run
directory, and dispatches a subagent to read `window-linked.md`. On Codex (`-s workspace-write`),
granting shell execution would open an unrestricted shell with whole-disk read over untrusted RSS
text—exposing paths outside the repository such as `~/.aws/credentials` to prompt-injected
exfiltration into `selection.edition.note` (published live) or `NOTES.md` (committed to git). Even
on Claude today, `--add-dir` on the repository with `Read` leaves repo-local `editorial/var/*.env`
readable by the desk session; removing filesystem access from the editor (or relocating secrets
outside the repository) closes that pre-existing exposure too. On Antigravity (`agy`), stripping
web/browser tools for an in-repo desk session would require a root `.agents/` custom agent (claiming
the repo root) and verifying subagent permission inheritance.

### The approach

Remove shell, file-read/write, and subagent privileges from the editor entirely by splitting the
desk phase into runner-orchestrated deterministic steps around three pure `text_only` sessions:

1. **Cluster pass (`text_only`):** runner supplies `policy.yaml`, `HANDBOOK.md`, `memory.json`, and
   `window.md` to a `text_only` session and writes its JSON output atomically to `clusters.json`.
   (Check `window.md` prompt-size budgets on heavy news days and chunk or pre-trim deterministically
   if the window approaches a provider's single-turn context ceiling.)
2. **Attach-linked pass (`text_only`):** runner extracts `id: event` lines from `clusters.json`,
   supplies them with `window-linked.md` to a second `text_only` session, and merges the returned
   linked article numbers into `clusters.json` in Python—replacing the desk's Step 4 subagent tool
   completely.
3. **Deterministic validation, repair, and scoring:** runner calls `check_clusters()` in Python. If
   `check_clusters()` reports structural problems (duplicate article ids, dropped sources, bad
   cluster ids), the runner sends the targeted problems back to a bounded repair pass (1–2 attempts)
   before calling `rank()` in Python, writing `clusters-checked.json` and `ranking.json` with no
   shell tool exposed to any model.
4. **Selection and log pass (`text_only`):** runner supplies `clusters-checked.json`, `ranking.json`,
   `memory.json`, `feeds.json`, and the golden `NOTES.md` to a `text_only` session, parses its
   JSON output (`selection` + `notes`), and writes `selection.json` and `NOTES.md` atomically.

Once the editor needs no shell, no file tools, and no subagent tool, it uses the exact same
`text_only` provider profile and runtime zero-tool enforcement as `writer` and `checker`—closing
both the Codex shell gap and the Claude repo-local `editorial/var/` read exposure—and making
`editor` safely portable across `claude`, `codex`, Antigravity (`agy`), or a direct HTTP backend.

### Also deferred alongside it: Antigravity (`agy`) provider rollout

Adding `editorial/src/news_editorial/providers/antigravity.py` (`capabilities = {"text_only"}`) for
Antigravity-served Gemini models (`gemini-4-neon-*`, `gemini-4-carbon-*`, etc.) on `writer` and
`checker` is deferred until Phase 1 (`claude` + `codex`) has baked. Its pre-implementation gate is
verifying live via `agy`: (a) custom-agent `tools: []` or staged `PreToolUse` hook removes
`search_web` and `browser_*` from `stream-json` `init.tools`, (b) no cross-conversation memory or
Knowledge Items leak between story writers, (c) 4-way concurrent writers hit no local lock
contention, and (d) unattended `launchd` Keychain auth works cleanly if scheduled at 05:30.

### What it costs

Roughly a day to build plus one full `--dry-run` rehearsal edition to verify clustering quality and
repair-loop behavior: three `text_only` prompt builders, deterministic merge/check/repair/score
orchestration in `Runner._editor`, schema validation on `clusters.json` and the selection+notes
payload, prompt-size guards on `window.md`, and resume checkpoints for each sub-phase.

### The gate

Wanting to run the `editor` (desk) role on a non-Claude provider (Codex, Antigravity, or HTTP API),
closing the desk's repo-local `editorial/var/` read access, or finding that the current
single-session desk subagent/shell loop becomes a reliability or containment bottleneck.
