# Site Agent Contributor Guide

This repository is a small, single-instance-at-runtime Python service. Keep
changes easy to trace from an HTTP request or scheduled job to a persisted
state change.

## Mission Lock: Manual Intake, Ada Provisions, the Owner Approves

Intake is manual. The owner briefs Ada and Ada provisions the account, the
workspace, the site, GA4/Search Console/CrawlSEO, domain email and Cloudflare
resources. Ada is the management interface for a site's lifecycle.

A new site is born designed-by-nobody on purpose: it is provisioned from the
canonical template, so its home route publishes a scaffold of empty framed
sections. Ada's one authoring job is the first page of that site: she
establishes the brief with the owner (business model, audience, voice, colours,
imagery), then replaces the scaffold with one real page carrying a design of
its own. She never widens that into inventing pages, products or claims the
brief does not support, and she never treats a delivered site as hers to
redesign: after the first page, design changes are again the owner's and the
coding agent's work in this shell.

Every change, including Ada's first page, is a pending draft the owner reviews
as a preview. Production changes only by explicit owner approval.

Consequences to hold to:

- No intake session, confirmed-intake record or design run is required to
  provision or release a site, and none is evidence that a site works.
- A scaffold home page is not a design and must not be reported as one; the
  site is live and undelivered until the owner approves a first page.
- Do not claim a site is delivered from source code, a passing build, a green
  unit test, a receipt, or a health response. Verify the actual owner-visible
  page after the release, including motion and reduced-motion behavior.
- Ada may research, monitor, propose and report. She must not silently take over
  authorship of an authored site, and a site the owner designed must not be
  described as Ada's generated output.
- Browser console errors, failed module requests and failed asset requests are
  failures, in authored designs as much as anywhere else.

At the start and end of every site task, answer these questions:

1. Did the owner approve the design, and is the released artifact the one they
   approved?
2. Was the defining behavior observed in the real owner-visible page, at the
   viewports the owner uses?
3. Did any step bypass the provisioning, queue or approval contract?
4. Is Ada's reported state consistent with the live workspace, website and
   measurement state?
5. Is the result honestly ready for owner feedback?

Any `no` means the task is not complete.

Read `docs/manual-intake-and-ada-as-management-interface.md` for the
responsibility split, what this retires, and the decisions that are still open.
The older intake-and-generation plans in `docs/` are archival context for
existing generated tenants; they are not the current owner journey.

## One app, many tenants

Site-Agent is one application. A tenant is configuration plus isolated
resources, never a case in the code. Every behavior, route, job, template,
release step and integration belongs to the app and applies to every tenant
identically; the tenant id is a parameter, not a branch.

Legitimately per-tenant, and nothing else:

- identity: tenant id, display name, repository, Worker name, public domain;
- isolation: D1, R2, queues, Worker secrets, the tenant's credential store;
- mappings an external app issued for that tenant, such as its CrawlSEO
  project/site id and client token.

Everything else is shell configuration: `src/site_agent/defaults.yaml`, the site
template in `src/site_agent/templates/next-payload`, and the release scripts.
It must be identical for every tenant. A key copied into every tenant config
with the same value is shell configuration in the wrong place; move it instead
of maintaining the copies.

Integrations are app-to-app. Site-Agent holds one connection to CrawlSEO and one
to the AI provider; a tenant is mapped inside that app once and is then reached
at runtime, like any other backend. A release never provisions, repairs,
re-verifies or re-tokenizes an integration, and no integration URL, token or
enable flag is duplicated per tenant.

Rollout is inheritance, not migration. A change lands in the template and
defaults, and the fleet mechanism installs it everywhere
(`scripts/sync-tenant-repository-check.py` for repository bytes). There is no
pilot-then-wave plan, no per-tenant onboarding to a mechanism, and no "do
casamigo, then oceanicvibes". A tenant that needs a separate step to receive a
platform change means the mechanism is wrong.

Prove it on a disposable tenant, never on a customer. A release or lane change
is exercised end to end against a scratch tenant repository before any customer
push. Finding the failure on a customer is the defect, not the test.

Before writing a change, answer:

1. Does this apply to every tenant identically?
2. Is the only per-tenant part identity, isolation, or an externally issued
   mapping?
3. Did this change create a tenant config key, flag, env var, release step or
   rollout list?
4. Would a tenant receive this by inheritance, with no edit of its own?

A `no` to 1, 2 or 4, or a `yes` to 3, means the change is in the wrong layer.
Recognise the pattern in its usual disguises: a per-tenant switch that turns a
behavior on or off, a release step that provisions an integration, a wave of
tenants to migrate, a fix proven only on one tenant, and the same value written
into every tenant's config.

### Where the rule is enforced

Prose does not fail a build, so these checks do. Quote them instead of arguing
about the principle:

- **No platform route in the tenant runtime.**
  `templates/next-payload/tests/growth-workspace-paths.test.mjs` fails if the bridge maps
  a canonical namespace; `helloAdaWorkspacePath` answers `undefined` for it and
  the bridge returns `workspace_route_not_owned`, naming the site-agent. A
  route reachable from `helloada.app` belongs to the app and the site-agent,
  never to a tenant build.
- **No hand-queued per-tenant runtime move.**
  `validate_queue` in `scripts/reconcile-payload-releases.py` refuses a
  `sharedRuntimeFingerprint` for a subset of tenants unless the identity is a
  planner batch (`runtime-<timestamp>-<nonce>`). An ordinary owner release
  carries no fingerprint and inherits whatever the control plane builds.
- **Proof on a disposable tenant.**
  `scripts/prove-lane.py --lane <lane>` resolves a tenant flagged
  `disposable` in `deploy/payload-customers.json`, refuses a customer, and
  records the answering layer next to the receipts; the API receipt carries
  `laneProof`. A lane that cannot be proven there is unproven, not fine.
- **No tenant-scoped release step.** `deploy/desired-releases.json` is the only
  per-tenant release surface, and it exists because each tenant has its own
  immutable commit. Nothing else may be per-tenant.

## Invariants

- A site mutation is either an explicit owner action or a pending draft.
- Payload holds CMS content only: articles, products, media and the collections
  that own them. Page copy is not CMS content. Page text, prices, course
  details and navigation labels are source, they live in the repository, and
  Ada changes them like any other code: a reviewed source draft, a build, a
  deploy. A CMS content publication builds nothing; a source change always
  does. Never move page copy into Payload to avoid a build - two sources of
  truth for one page's text costs more to manage than the build it saves, and a
  design that is not made of generic blocks cannot be driven by them without
  inventing block types per site.
- Content recovery follows `docs/content-recovery.md`: every Payload write records the exact base version it replaced, restores are draft-only and CAS-verified, and discarding a design draft restores the content versions it replaced.
- A pending visual build is reviewed in the Design tab; do not add raw preview
  links as a substitute for the review flow.
- Production is changed only by an explicit approval operation.
- Provisioning never mutates Worker secrets. GA4, Search Console, sender and
  mailbox bindings are staged in the registered tenant's protected `tenant.env`
  and delivered only by the canonical release queue; delivery is proven from
  the activated receipt's secret-free `runtimeBindings` hashes. See
  `docs/seo-provisioning-and-domain-lifecycle.md`.
- Chat jobs are durable. A job may disappear from the active-jobs list after it
  finishes, but it must remain inspectable by its ID and conversation.
- Preview URLs must work under the deployment mount point, currently `/ada/`.
- A tenant is configuration and isolation, never a case in the code; see
  "One app, many tenants".
- Plugins and MCP providers must call application services and contracts. They
  must not call route functions or access `Memory.conn` directly.
- Owner dashboards are functional workspaces: no marketing hero/H1 occupying
  chat/preview space. Simplification must retain visible Growth, analytics,
  SEO, research, reports and activity; reveal details progressively.
- HelloAda connection changes must follow `docs/helloada-connection-contract.md`.
  Never claim a customer release ready from a public health response or local
  fixture: verify the correct tenant in an authenticated production session.
- New-site onboarding follows `docs/helloada-project-selector-to-payload-intake-contract.md`
  for topology only: HelloAda is the multi-project selector/create entry,
  Site-Agent prepares the canonical Payload workspace, and the owner is handed
  into that admin. Its intake-and-design journey steps are superseded by
  `docs/manual-intake-and-ada-as-management-interface.md`. The older Intake Lab
  journey plan is superseded as well; it must not be used to reintroduce an
  owner-facing intake/design surface.

For the current Growth owner experience, article-schema repair, connected
backlog, recommendation progression and coordinated API/Worker release
acceptance, follow `docs/growth-owner-experience-implementation-plan.md`. It
includes the October 21 area/service model and GitHub issue-to-exact-approval,
release/publication and live-verification contract tracked in #260–#268.
GitHub is the engineering journal, not an approval or deployment authority.
Reuse existing tenant-scoped work IDs, jobs, approvals and immutable receipts;
never add a parallel workflow, local-only fallback or manual customer deployment.
Do not build the dashboard before the underlying causal acceptance gate passes.
It is the current owner-approved implementation contract and supersedes the
earlier screen/state plan now in
`docs/archive/growth-decision-workspace-implementation-plan.md`. Rendering a screen
is not end-to-end Growth validation. The research, evidence, goals, budget and
orchestration requirements behind it are recorded in
`docs/archive/ada-growth-seo-aeo-pipeline-implementation-plan.md`; where that plan
and the current contract disagree, the current contract wins. Reuse the canonical
evidence, candidate, approval and outcome path; do not introduce silent
degradation or independent customer-specific workflows. Ada's investigation
and recommendation topics are open-ended and evidence-led: the typed
opportunity `kind` is only an execution route, not a closed list of problems
she may notice. Do not force unsupported ideas into fake approval candidates;
retain them as clearly labelled analysis until a shared, exact review route can
prepare them. Only exact validated candidates become owner publication
approvals, and failed work is never reported as completed.

For customer schema migrations, also follow
`docs/workspace-preview-repair.md` for the configured preview mount and its
distinction from exact unpublished-revision verification;
`docs/customer-presentation-migration-repair.md`: preserve the approved frontend
composition and motion; a canonical schema is not a generic presentation.

For shared Payload content and owner review, follow
`docs/private-package-deployment.md` for central credentials, exact authenticated
package fetching and disk-backed build temporary storage;
`docs/payload-context-repair.md` for the shared client-context boundary; and the
canonical `packages/helloada-payload-core` contract. Historical status notes are
in `docs/archive/helloada-shared-content-and-owner-review-status.md`. `site-agent` owns the schema, field
bindings, admin and default scaffold; customer sites own only tenant data and
their frontend composition. Never add a local schema/reader/bridge copy or let
Ada mutate schemas, migrations, admin, auth, package pins or runtime configuration.
Save and publish exact Payload document revisions separately. The Growth write
receipt/guard is not a substitute for proving atomic compare-and-swap against
every possible concurrent Payload writer.

For website enquiries, Messages, Contacts, bookings and domain email, follow
`docs/mailflare-single-worker-contract.md`. It supersedes the earlier
Payload/Resend message and mailbox/calendar plans wherever they conflict. The
owner-facing app uses the fixed HelloAda brand; the pinned upstream name and
mark remain only in internal provenance and required notices. The isolated
mailbox service owns Contacts, Inbox and Calendar records; Payload owns website
content and owner authentication. Enquiries become Inbox conversations linked
to Contacts; confirmed bookings become Calendar events linked to the same
Contact and conversation. Preserve explicit owner approval for sending,
tenant-scoped access, durable idempotency, and the official release/migration
contract. Do not expose retired Payload mailbox/calendar stores at runtime.
Domain email uses the same registered-tenant lifecycle as GA4/GSC. Workspace
bootstrap enables automatic reconciliation with the `hello` local part;
custom-origin tenants derive their email domain from the registered custom
origin. A `workers.dev` tenant without an explicitly registered email domain
remains `domain_required`; fully automatic shared-domain assignment for every
new workspace is still the separately tracked phase-two work.
site-agent-api.service is the sole runtime owner of tenant schedulers. Tenant
jobs are registered from the canonical tenant registry and run through the
shared API; do not enable a separate site-agent@<tenant>.service process.
The official-main host bootstrap retires the exact known legacy systemd
template, preserves it as site-agent@.service.retired, and restarts the shared
API so it reacquires tenant scheduler locks. Unknown unit contents fail closed.
The shared tenant scheduler retries readiness and transient failures hourly after
bootstrap/deployment. The first Worker release may omit all mailbox runtime
settings only when the registered tenant explicitly enables automatic email
provisioning and has registered Mailflare D1 resources; partial settings and
manual setup remain hard failures. After exact Worker health and authenticated
connection gates pass, the release runner wakes `next_run:email_provisioning`
using that tenant's registered `data_dir/memory.db`. The API adapter is the
only path that changes Cloudflare Email Service or DNS. Unknown MX/SPF/routing state is a
hard stop; do not click through Cloudflare or substitute another provider.
Tenant mail is sent by the tenant's own Worker through Cloudflare Email
Sending from its mailbox address; there is no third-party sender account, no
per-tenant sending key and no provider domain quota. Every managed domain
therefore provisions and sends without a separate provider step or plan limit.
For one existing tenant, run
`site-agent provision-email --tenant <registered-id>` first (read only),
inspect its domain/address/operation summary, then use `--apply` to persist
the tenant setting and perform the reviewed plan. The command resolves
tenant identity only from `provisioned_root/tenants.json`; it accepts no
arbitrary Worker target, and any explicit email domain must resolve to an
active zone visible to the host DNS profile. Exact legacy Mailgun MX/SPF replacement and
exact-address forwarding-rule cutover require the dedicated
`--approve-mailgun-cutover` and `--allow-forwarding-cutover` flags. The before
state is retained in a mode-0600 tenant receipt; never print or commit its
forward destination. Automatic activation requires Cloudflare and Payload to
both confirm the same mailbox. Email Routing is not a general-purpose mailbox
or unrestricted Gmail replacement.

Email provisioning uses distinct protected `cloudflare_dns` and
`cloudflare_email` credential profiles. The former requires Zone Read, DNS
Read and DNS Write; the latter requires Email Routing Rules Read/Edit and Zone
Settings Read/Edit on managed zones plus Email Sending Edit on the owning
account. Do not reuse the general Worker-management token for Email Service
calls or merge these scopes. The Email token is host configuration for every
tenant, so it must include every managed zone: a token scoped to a fixed list
of zones silently strands each new customer domain. A zone the credential
cannot manage is recorded as `action_required` on that tenant and printed by
`provision-email`, never retried as a transient failure.
The registered mailbox identity follows the registered site origin: a domain
change rewrites the domain and wakes `email_provisioning` immediately, while
the learned local part and an explicitly owner-registered mailbox domain stay
put. The owner may set the local part and mailbox domain in website settings;
the platform never invents them per tenant.
For a tenant without a custom website domain, a read-only plan may specify an
explicit host-owned email domain and unique local part with `--email-domain`
and `--local-part`; `--apply` persists those values to that registered tenant.
The current implementation supports zone-apex email domains only. Do not use
Cloudflare's deprecated Email Routing subdomain DNS query as a fallback.

### No parallel architecture or silent recovery path

- Every managed or publishable new site starts from
  `src/site_agent/templates/next-payload`, imports the version-pinned shared
  Payload core package, and receives the admin from that template's shared
  runtime source through the release overlay. There is no admin package, admin
  release asset or tenant admin pin. The isolated blank toolchain is an
  experiment only; it cannot be adopted, provisioned, or deployed as a customer
  site.
- Payload owns collections and schema: articles, products, listings, media and
  their relations, plus owner auth and admin. Presentation pages are committed
  source served by the static presentation profile, and Payload serves only the
  tenant's declared managed bases (`managedPaths`); presentation must not be
  bound to Payload page documents or section compositions. Do not add
  customer-local collection/global definitions, mirrored collection data,
  second static-site engines, remote-vs-local readers, source-ID-as-relation
  behavior, or alternate CMS/API paths. Collection transformations must be
  explicit operator-run migrations into the shared Payload contract; runtime
  content conversion is not supported. See
  `docs/manual-intake-and-ada-as-management-interface.md`.
- Runtime reads and writes are fail-closed. Missing required documents, media,
  configuration, bindings, locale data, package identity, or tenant identity
  produce an explicit error; they must not switch to JSX copy, static files,
  another endpoint, another credential, an empty success result, or a second
  schema. Optional content is omitted only when the canonical schema declares
  it optional.
- The shared API's `workspace_api.tenants` map stays empty. Every persistent
  tenant, existing or newly spawned, is loaded from the single protected
  `provisioned_root/tenants.json` registry and its per-tenant `tenant.env`.
  Never add a tenant-specific systemd `EnvironmentFile` or a second static
  tenant list; migrate old host declarations with
  `scripts/migrate-static-tenants-to-registry.py`.
- A production Worker reads tenant secrets only from its Cloudflare runtime
  bindings. Process variables are a local-development/test source only. Payload
  CLI execution is explicit through package scripts; production CLI operations
  require Cloudflare credentials and have no local-D1 override.
- There is no legacy static-site engine, article file publisher, or parallel CMS
  route. Website pages and articles use the shared Payload schema and the
  canonical Next.js/React build profile only.
- Pelican is retired: do not restore a dependency, build profile, scaffold,
  importer, journal API, static article publisher, or compatibility branch.
  Historical plan documents are archival context, not executable guidance.
- Deployment never runs `payload migrate:create` or guesses SQL. A new-site
  bootstrap request may apply the exact committed scaffold migration chain only
  after the registered tenant D1 is proven empty. An existing-tenant schema
  migration must be an explicit release-queue request naming the exact prior
  ledger identity and registered target head. The pipeline verifies the live
  ledger is that exact strict prefix of the candidate's committed chain, uploads
  the candidate without promoting it, applies only the committed migration,
  verifies the full target ledger and Payload contract, then promotes that exact
  uploaded version. Ordinary Worker releases never apply migrations; any
  mismatch, missing ledger, unrecognized prefix, or unrequested schema change
  fails closed. No migration generation or SQL guessing occurs in deployment.
- Bootstrap and source promotion must use the one canonical VPS release queue.
  They may not call Wrangler/OpenNext production deployment directly or replace
  an existing tenant checkout to “repair” its baseline. A mismatched or
  untracked baseline stops with an operator-visible diagnostic.
- New-site bootstrap provisions and durably records the Cloudflare Worker
  identity before queueing its first version. `wrangler versions upload` only
  uploads versions for an existing Worker; it does not create the Worker
  resource. Use the idempotent Cloudflare resource provisioner and the same
  version-upload/verified-promotion pipeline used for later releases. Do not
  seed a placeholder Worker or bypass the VPS release queue with a first-deploy
  `wrangler deploy` path. A workers.dev origin must be built from the account's
  Workers subdomain returned by Cloudflare, never guessed as
  `<worker>.workers.dev`. The canonical release enables that script's
  workers.dev route only after the exact version is promoted and before live
  health/connection verification; a custom-domain release does not change the
  workers.dev route. Keep generated Worker script names at or below Cloudflare's
  54-character limit when the workers.dev preview route is enabled; long tenant
  IDs must be shortened deterministically with a tenant-specific hash, while
  already-valid resource names stay stable.
- Shared Python API releases use `deploy/desired-api-release.json` and the same
  VPS release timer. Queue one new release ID plus the full official `main` SHA;
  the VPS tests that exact source, builds and smoke-checks one wheel, checks its
  runtime dependencies against the service environment, installs it into an
  immutable release slot, then restarts and checks `/healthz`. The current slot
  changes atomically and a failed health gate restores the prior slot. Never
  `pip install` from a checkout, `git pull` the running `/SOCIAL/site-agent`,
  restart the API by hand, or deploy a moving branch. The current source checkout
  may be dirty and is not the API release artifact.
- HelloAda's project-selector Worker is also released through that one VPS
  dispatcher, using `deploy/desired-helloada-app-release.json` with a unique ID
  and exact full SHA on `weareheadless/helloada/main`. It must pass the pinned
  Node/npm checks, tests, lint, typecheck, Next build and local-binding OpenNext
  build before the dispatcher uploads and promotes the exact Worker version.
  `/api/health` must report the same SHA after promotion or the pipeline restores
  the exact prior Worker version. The owner-handoff private key is read only from
  the protected mode-`0600` VPS secret file and injected only into the Worker
  upload; it must never enter Git, build processes, logs, browser bundles or
  chat. No direct Wrangler release, manual Worker upload, or separate release
  path is permitted. The release token requires Workers Routes Write scoped only
  to zones managed by Site-Agent. If an atomic Durable Object deployment has an
  ambiguous CLI outcome, use only the canonical reconciliation evidence path:
  preserve the failed receipt, prove the exact live version and namespace, then
  queue a fresh unique canary release. Lifecycle proof is not a canary pass.
  See `deploy/README.md` for queue, permission and receipt procedure.
- The VPS release service executes only
  `/SOCIAL/payload-releases/bin/current/dispatch-payload-releases.py`. The dispatcher
  fetches official `site-agent/main`, snapshots its exact full SHA, and runs the
  reconciler from that immutable snapshot. It synchronizes only its own reviewed
  dispatcher into a versioned slot; it never installs host units or runs `sudo`.
  The release service keeps `NoNewPrivileges=true`, because it builds customer
  code. API promotion requests a restart only for the fixed
  `site-agent-api.service` through the root-owned, fixed-function socket broker
  installed by the reviewed host bootstrap. The broker accepts no command or
  unit arguments. The bootstrap installs systemd units and broker from the exact
  official-main snapshot and removes the exact obsolete Polkit rule path. If a
  host unit changes, run that bootstrap explicitly; never let a tenant build or
  routine release rewrite host policy. Never point systemd at
  `/SOCIAL/site-agent/scripts` or any mutable checkout.

## Module Ownership

- `config.py`: config loading, validation, secret resolution.
- `core/memory.py`: SQLite persistence and migrations.
- `core/chat_jobs.py`: durable owner-message execution only.
- `core/scheduler.py`: schedule calculation and execution only.
- `brain/`: decisions, prompts, and tool-loop policy.
- `hands/`: external systems and repository mutations.
- `web/server.py`: HTTP/session translation; keep business workflows out of
  route handlers when extracting or changing them.
- `web/preview.py`: staged output builds, preview URL rewriting, and preview
  cache only.
- `web/static/`: current no-build admin UI. Keep Design state transitions
  explicit and do not introduce a framework for small fixes.

## Debugging Workflow

For a design request, follow this chain in order:

1. `GET /api/chat/jobs/{job_id}`: confirm queued, running, done, or error.
2. For a completed result, read `result.merge_draft_id` or `result.proposal_id`.
3. `GET /api/drafts`: confirm the referenced draft is pending.
4. `GET /api/pages?draft_id={draft_id}`: confirm the Design page list.
5. Load the iframe through `/ada/api/review/{draft_id}/{page}` and inspect
   every CSS/image request under the same `/ada` prefix.
7. Approve or decline only from the Design controls.

Do not infer completion from `GET /api/chat/jobs`; that endpoint intentionally
returns active jobs only.

## Fix the cause, not the symptom

Fixing a bug is never about patching. It is about the bug not happening in the
first place. A change that adds a mechanism to survive an existing split is a
patch, even when it is correct, tested and shipped.

Before writing the fix, state the structural cause in one sentence: which
ownership boundary, contract, or process split produced this failure. If you
cannot name it, you are not ready to fix it. Then fix that, not the symptom.

- Prefer the change that deletes a layer, a process hop, a fallback, a retry, a
  special case, or a configuration switch over the one that adds one.
- Never make a caller work around a boundary it should not have crossed. Move
  the work to its owner instead.
- A second fix on the same boundary is evidence that the boundary is wrong.
  Stop and collapse it; do not add the next layer.
- Leave no parallel path, compatibility switch, or dead fallback behind. Remove
  the old route in the same change instead of keeping it "just in case".
- Make the class of failure impossible, and test the class. A test that only
  reproduces this instance proves the patch, not the fix.
- Patch only when the structural fix is genuinely blocked: an external
  contract, a release boundary, or a defect whose blast radius is larger than
  the change. Then record, next to the code or in the issue, what the
  structural fix is and why it is deferred. An undocumented patch is not
  allowed.
- This applies to a split you inherit. Do not preserve a wrong boundary because
  it is already there.

## Change Rules

- Start with a failing focused test or a reproducible API request.
- Prefer one behavior-preserving extraction over a rewrite.
- Prompts carry contracts, typed shapes, and behavioral rules only. Never embed
  worked conversational examples, sample replies, sample questions, or canned
  phrasings in model prompts: models imitate them — language, tone, and content —
  instead of answering from the owner's own context. This is a standing invariant,
  not a style choice. The model mirrors the owner's language, tone, and business
  context from the conversation itself; the host never detects, classifies, or
  injects language. Host-side conversation heuristics (message-kind detection,
  "nudge" retries, restatement rules) are scaffolding that traps the model and
  must not replace the model's own conversational judgment.
- Keep public API paths stable while moving business logic behind them.
- Use typed result objects or documented dictionaries at new boundaries.
- Include job, draft, conversation, provider, or adapter IDs in diagnostics.
- Never commit credentials, databases, caches, worktrees, screenshots, or
  generated OpenCode configuration.
- Run the focused tests first, then the full suite and package smoke test.

## Extension Rules

The supported extension direction is:

`HTTP/MCP adapter -> application service -> typed contract -> adapter/provider`

New integrations should first implement a narrow capability contract. Do not
add automatic Python module loading or a universal plugin base class until a
real external integration requires it. Any external mutation must create a
draft or use an explicit owner-approved service.

## Verification Commands

```bash
.venv/bin/pytest -q
.venv/bin/python -m compileall -q src
.venv/bin/python -m build --wheel --outdir /tmp/site-agent-wheel
```

If the repository has no Git history, stop before creating an initial commit:
recover the original remote/history or obtain approval to create an imported
baseline.

## Source-control and deployment connection

Use `/SOCIAL/configs/host-credentials.yaml` as the non-secret source of truth
for GitHub and Cloudflare connection wiring. It contains protected-file paths,
environment-variable names, and the GitHub SSH identity path; it never contains
credential values. Resolve credentials through `site_agent.credentials` or the
protected environment files at runtime. Never copy tokens, account secrets, or
credential-file contents into this repository, `AGENTS.md`, prompts, logs, or
commits.

Before pushing code:

1. Confirm the intended repository URL and branch explicitly. This checkout
   uses `git@github.com:weareheadless/site-agent.git` with `main` as the
   upstream branch. Never infer a destination from a tenant's website
   repository; stop if the remote is absent or differs from that target.
2. Inspect `git status`, `git diff`, and `git log --oneline -10`.
3. Run the relevant tests and compile checks.
4. Commit only source, tests, and safe documentation; exclude `.env` files,
   databases, generated output, and deployment credentials.
5. Push the reviewed commit with the credential that has access to the explicit
   remote (prefer the configured SSH identity; use a protected credential
   helper for token-only accounts, never a token-bearing URL) and report the
   commit and remote branch.

For Cloudflare checks, load the protected environment selected by the host
credential profile and use a read-only identity command such as `wrangler
whoami` before any deployment. Deployment remains a separate, explicit action
from a Git push.

## Tenant deployment handoff

Each tenant's frontend or Payload application is a separate repository named by
the central tenant manifest. The VPS-owned Payload release pipeline in
`deploy/payload-customers.json` and
`scripts/deploy-payload-customer.py` owns production promotion for every
tenant. A local site-agent change, a customer-repository push, or a direct
`wrangler deploy` is not a deployment.

### Mandatory Payload/Worker release pipeline

Every managed site releases through its own repository's GitHub run by default
(`deployment_pipeline.provider: github`). The owner approval merges the exact
approved commit to the tenant repository's `main`; that push starts
`.github/workflows/release-deploy.yml`, which proves itself with GitHub OIDC,
receives one run's deploy material, builds/uploads/promotes/verifies the exact
commit and reports its receipt to the platform. The platform activates from
that receipt and marks the approved change live; it never builds or deploys
production itself. `scripts/sync-tenant-repository-check.py --apply` installs
the workflow and the pinned release identity in every tenant repository, so a
new tenant inherits the lane instead of being onboarded to it. A repository
without the canonical workflow cannot be approved for release: the platform
refuses the approval with the fleet-sync instruction instead of leaving the
change waiting forever. Retrying a failed release asks the repository to run
the same commit again (`repository_dispatch`) while that commit is still
`main`; after `main` moves, the approved change must be re-applied.

The legacy central queue remains selectable with
`deployment_pipeline.provider: vps` for an isolated deployment. In that lane,
commit the approved tenant's full 40-character customer SHA and a new release ID
to `deploy/desired-releases.json` on the official `main` branch. The VPS
`helloada-release.timer` polls that file through the configured GitHub SSH
identity every minute. `helloada-release.service` snapshots the exact control
commit and runs `scripts/deploy-payload-customer.py` from that snapshot. Full
operating and installation instructions are in `deploy/README.md`.

The queue operation determines the required Payload gate. An exact
`initializeSchema` request is passed as `--release-purpose workspace-bootstrap`:
it proves the committed schema/migration identity and the live authenticated
workspace contract, but it does not require or publish business content. Every
other queued site release is passed as `--release-purpose website` and runs the
canonical Payload verifier. The release manifest must explicitly declare
`websitePresent`: false allows an intentionally empty site after all
schema/draft/version/media/global reads pass; true additionally requires the
published business identity, shared navigation and complete homepage. Never
infer the flag from missing content or relax the verifier for a failed check.
After exact live health and 100% promotion, every Worker release must use the
authenticated `activate-runtime` handoff to pin that receipt's Payload
identity and website state into the central tenant config before the
authenticated API connection check. API release preflight compares each
tenant config to its currently active Worker's health identity, not a queued
candidate manifest. See `deploy/README.md` for the full contract.

The same release gate owns Cloudflare's non-versioned Queue consumer
registrations. It must attach and read back the exact Messages and
dead-letter consumers declared in the candidate's `wrangler.jsonc`, scoped to
the registered tenant Worker and Queue IDs. A healthy Worker or successful
version promotion is not proof that the message pipeline is active. Fail the
release on missing, ambiguous, or unrelated consumer registrations; do not
repair them manually in Cloudflare or with ad-hoc Wrangler commands.

The central script is a hard gate, not a repair or fallback layer. It must:

1. resolve the tenant from the manifest and reject an unregistered target;
2. clone the configured repository into an isolated temporary workspace under
   `/SOCIAL/payload-releases/work`, verify the immutable SHA is on official
   `main`, and use a detached checkout;
3. resolve Cloudflare through `/SOCIAL/configs/host-credentials.yaml` using
   `site_agent.credentials`, never by sourcing `/SOCIAL/site-agent/.env`;
4. verify the exact Node/npm versions from the release manifest, then run
   `npm ci`, typecheck and the full OpenNext build with isolated local bindings
   and no production credentials;
5. inspect the generated `.open-next` artifact and reject legacy `/api/atelier`
   source, missing Growth contract markers, or stale Payload admin markers;
6. resolve the tenant's registered runtime secrets and attach them to the
   exact candidate through a private, mode-`0600`, short-lived `--secrets-file`
   passed through OpenNext `upload`; remove that file immediately after upload,
   promote that immutable version, then verify that exact version receives 100%
   of traffic, check the live source SHA, and perform the authenticated
   Ada/Payload connection gate; and
7. persist a secret-free receipt in `/SOCIAL/payload-releases/runs`. Build
   checkouts, `node_modules`, caches and OpenNext output exist only in the
   isolated workspace while the release runs. The runner removes that workspace
   after success or failure; the next locked queue poll removes any workspace
   left by an interrupted systemd job. The receipt retains the exact Git SHA,
   per-file artifact hashes, uploaded Cloudflare version and deployment
   identity; GitHub and Cloudflare are the durable source/artifact stores.
   Never mutate Worker secrets after promotion through Cloudflare's
   script-secrets endpoint or `wrangler secret put`: those operations create a
   different version, and `wrangler secret put` deploys it immediately,
   invalidating the exact-version release receipt. Failed or interrupted
   releases stop. Fix their cause and commit a new release ID to retry; never
   repeat failed builds automatically or bypass their gate.

The shared site-agent preview builder uses the same explicit toolchain policy.
The API root config's `source_deployment` section must specify `node_path`,
`node_version`, `npm_command`, and `npm_version`; `TenantRegistry` carries that
policy into every declared and newly registered tenant. Both versions are
checked before a preview build. Missing configuration, an unavailable
executable, or a version mismatch is a hard failure; never fall back to the
machine's system `PATH` or a shell-installed Node/npm.

For a promoted version whose live gate failed during rollout, the documented
`--verify-only` command may repeat the exact read-only checks under the queue
lock without rebuilding or deploying. It validates the receipt's artifact-hash
manifest and resolves the active 100%-traffic version directly from Cloudflare.
During adoption only, a Cloudflare secret-triggered version is accepted when
its code and non-secret binding identity exactly match the uploaded version;
the verifier rechecks the active deployment around live health and authenticated
connection checks. The control-plane activation receives that verifier proof and
validates it against the canonical release identity; it does not require a
temporary `running` receipt. Failed read-only verification does not rewrite the
canonical promotion receipt. It requires no local checkout or archived build.
Never edit a failed receipt into success by hand.

There is no customer-facing legacy admin API. The canonical Payload bridge is
`/api/helloada/*`; customer source containing `/api/atelier` is rejected. The
Python/FastAPI service remains the internal shared API only where an application
contract explicitly requires it; it is not an alternative customer admin
surface, deployment path, or fallback.

GitHub CI success and a public health response are not sufficient live
verification. After a passing receipt, reload a fresh authenticated browser
document with a cache-busting release query and verify the changed UI and
connection behavior. Do not report a release as live until this check passes.

### Host credential source of truth

The non-secret GitHub/Cloudflare wiring is defined once in
`/SOCIAL/configs/host-credentials.yaml`. Package defaults load that file through
`credentials.profile_file`, so every tenant inherits the same host profile. Do
not copy credential blocks into tenant configs unless an intentionally isolated
deployment is being created.

The profile names protected host resources and environment variables without
storing their values. `site_agent.credentials` is the only resolver for these
profiles. Check readiness through the resolved profile, never by rediscovering
keys or tokens per website. A safe Cloudflare check is:

```bash
npx wrangler whoami
```

Never print, paste, commit, or pass credential values to Ada/model prompts.

- Backend/API changes: validate here, then queue a full-SHA API release through the central release pipeline; never restart the service by hand.
- Every managed Payload gateway uses exactly `/api/workspace`. Keep this path explicit in defaults and tenant provisioning, reject any other runtime route, and migrate existing registered host configs with `scripts/migrate_payload_gateway_prefix.py` before releasing that strict API contract. Never probe or fall back to another route.
- Frontend/Payload changes: validate and push the tenant's configured repository,
  then promote only by committing its SHA to the central release queue.
- Never commit protected credential files, tenant memory databases, or generated
  Worker/build output.
- Keep the packaged intake defaults stable while the intake pipeline remains in
  the codebase; database-only intake/research must never trigger a design build
  or production publish. Intake is no longer the owner's route into a new site
  (see the mission lock).


## Two tiers in a tenant bundle

A tenant Worker holds exactly two kinds of code. Every file in the shared runtime
overlay, and every route added to the customer template, belongs to one of them:

- **The website** — the tenant repository's design, presentation, content and
  migration history. Tenant-owned; it changes when the owner changes the site.
- **The data tier** — the code that must execute beside this tenant's own D1, R2
  and queues: `payload.config.ts`, the workspace content/media/global routes, the
  `/api/helloada` bridge, forms, booking, the Mailflare runtime, and the
  destination-enforced publication guard. It changes when the shared schema or a
  write contract changes, and it reaches every tenant because every tenant owns
  its own database.

Platform code that needs no tenant binding is neither, and does not belong in the
bundle. It runs in the shared Python API and reaches the tenant as an
authenticated proxy, the way `/api/helloada` already carries chat jobs, history,
SEO and media analysis. A platform surface sitting in a tenant bundle is a defect
with a name, not a judgement call: move it at its next change, and never keep a
second copy of it in the template while it is being moved.

Apply this test to every new file, route, package and overlay entry:

1. Does it read or write this tenant's D1, R2 or a queue? It is the data tier and
   lives in the Worker.
2. Otherwise? It is platform code and lives in the Python API, reached by the
   registered tenant id.

Three consequences that do not need re-deriving:

- A data-tier change is fleet-wide by nature. That fan-out is not a scaling defect
  — it is what per-tenant databases mean — and the canary and batch machinery
  exists for exactly that case.
- A platform-tier change must never be fleet-wide. If a visitor-facing feature, a
  dashboard or a report would require every tenant to be rebuilt, the code is in
  the wrong tier. Fix the tier, not the rollout.
- Packaging does not cross the tier boundary. Moving shared source into a package
  (`helloada-payload-core`, `helloada-mailflare`, the admin package) changes who
  owns it, not when it deploys: a version bump still rebuilds every tenant. Never
  cite packaging as the reason a platform change is cheap.

Tenant-owned configuration stays in the tenant repository even when the code that
reads it is platform-tier: a site's assistant persona or model is the owner's
content, not an argument for keeping the assistant in the bundle.

## Shared runtime ownership and customer fan-out

- src/site_agent/templates/next-payload plus the declared deploy/shared-runtime-overlay.json boundary is the source of truth for code shared by tenant Workers. Every file the overlay copies must pass the tier test above; a platform surface added to the overlay is a defect, not a convenience. Tenant repositories own approved site design, content, migration history and domain routes; the release runner overlays the shared runtime into a disposable build workspace and never rewrites those repositories.
- A central runtime change is identified by shared_runtime_fingerprint. The fingerprint covers the overlay contract, exact central runtime files, package pins and the complete packages/helloada-mailflare build source. If a runtime input changes, the VPS timer records a new, immutable fan-out release in deploy/desired-releases.json.
- Runtime rollout is canary-first and bounded: the registered canary must pass the normal build, Cloudflare deployment and live-health gates before automatic tenants are released in batches of five. New tenants are enrolled as automatic; the first release already includes the current runtime. Existing one-off test workspaces can explicitly remain manual.
- Each fan-out request uses that tenant’s last successfully deployed full source SHA and a unique release ID. It does not inspect, modify, commit or push a tenant repository. The tenant still receives its own generated Worker artifact because its site design/content is bundled into that Worker; builds and promotions are automated by the single VPS queue.
- The queue pins the requested runtime fingerprint, the build rejects a mismatch, and the receipt records both tenant source SHA and shared-runtime fingerprint. Pending requests are never overwritten, failed/interrupted IDs are never retried, and failed canaries hold the automatic rollout until the failure is addressed.
- Do not use customer-specific Wrangler commands or ad-hoc repo commits to propagate common code. The only customer release path is the GitHub desired-release queue processed by helloada-release.timer; inspect its per-tenant receipt and journal on failure.
- A deployed receipt and health check do not prove the customer-visible UI. Use a fresh authenticated browser document for user-facing verification before reporting the experience as verified.

## Durable Object lifecycle release boundary

The first Worker version that introduces an unapplied Durable Object migration for a tenant must use the explicit atomic lifecycle path in `scripts/deploy-payload-customer.py`. Do not upload that candidate as a version and do not add an automatic deploy fallback. The runner applies the exact Payload migration/verifier gates before atomic deployment, supplies the same secrets/vars/SHA/tag as an ordinary release, persists the lifecycle identity/state in the tenant receipt, and verifies a new Cloudflare deployment at 100% before continuing. Receipts proving the same migration identity was applied select version upload plus verified promotion for all later releases. A changed lifecycle identity is a new atomic boundary.

An `applying` or `outcome-unknown` receipt is a hard stop until the exact Cloudflare state is reconciled; never retry its release ID or infer lifecycle state. The atomic lifecycle migration is not reversible by reverting the Worker code. Canary validation still gates the automatic tenant batches, and every tenant uses the one central queue/timer without tenant-repository edits.
# CrawlSEO and the owner's business data

CrawlSEO owns research and SEO decisions: the story map, the plan and its order,
and the monthly review. Its only plan is `docs/SPEC.md` in weareheadless/crawlseo.
Business data (profile, services, owner statements, the story) is the owner's,
edited and accepted in the weareheadless platform; CrawlSEO keeps the published
copy that every lane reads. Site-Agent carries out accepted work and does not set
SEO priority. The earlier UI-001–UI-018 centralized-intelligence baseline is
superseded by that spec. Preserve this repository's existing CMS, approval,
target and release contracts.

## Agent task coordination

For UI/OPS implementation work, follow `docs/agent-coordination.md`: claim one
unblocked issue with the actual run ID and bounded plan, keep an early draft PR,
record real tests and hand off for latest-diff manager review. Scope changes
require explicit replanning; agents stop before merge or deployment. Reuse the
shared key and existing issues and CI; do not add a bot-management system.

On this shared coding host, load `GITHUB_PROJECTS_TOKEN` from
`/SOCIAL/configs/github.env` as `GH_TOKEN`; do not print or commit the key.
The existing key includes repository and Projects API access. Its loading commands
are in the canonical coding-agent workflow linked by the architecture reference.
Each bash call is a fresh shell, so export the key in the same command that uses
it. The `github_*` MCP tools use a different credential and return 404 for these
repositories; use `curl` with `$GH_TOKEN` or the pinned checker instead.

Selection is dependency-driven and parallel by default. The manager reads every
open issue's native `blockedBy` links, and runs one worker per independently
scoped unblocked issue rather than working through the tracker serially.
Parallelism is bounded by review capacity and by artefact overlap, not by
repository identity: separate checkouts and branches, one migration directory
per worker, sequential merges in dependency order with a rebase between them.
See "Parallel work and dependency-driven selection" in
`docs/agent-coordination.md`.

The manager owns task definition, acceptance and architecture: worker questions are
resolved by the manager from the repository and constraints, recorded in the issue,
PR or plan document, and never bounced to the owner. Escalate only spending,
customer-facing promises, production mutation, credentials or product direction.
Keep the codebase lean: extend existing contracts, never duplicate a store, model,
route, workflow or copy of data that already has an owner. See "Decision authority"
in `docs/agent-coordination.md`.

Tests must be green deterministically. A failure is fixed at its cause — no
retries, no sleeps, no skips, no "passed on rerun" — and concurrency, database,
queue or filesystem changes are run twice before handoff. A flaky test blocks a
merge like any other defect. See "Tests must be green, deterministically" in
`docs/agent-coordination.md`.

Host disk hygiene: keep one reusable checkout per repository instead of cloning per
task or release (each `node_modules` is ~1.3 GB), delete temporary checkouts when
done, check `df -h /` before a release or large install, keep only the current and
one previous release slot, and never prune paths you did not create. A full `/`
breaks the production release pipeline, not just builds. See "Host disk hygiene" in
`docs/agent-coordination.md`.

The issue is the status. A merge or deploy is not finished until its issue
reflects it — closed with the merge SHA and what remains, or kept open with the
specific next step named. Never leave an issue open on delivered work, and
reconcile open issues before reporting status. There is no separate project
board; see "The issue is the status" in `docs/agent-coordination.md` and the
retired board's static record in `archive/`.
