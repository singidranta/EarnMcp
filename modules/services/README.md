# services: earning on paid tasks

Finds paid work Claude is good at (code, writing, translation, data work), scores it, lets
Claude judge fit and draft a proposal, submits it only after approval (or returns a
ready-to-paste text), then tracks the job to delivery and books the payment in the ledger.

```
found -> drafted -> approval_pending -> submitted | needs_manual_submit -> submitted
      -> accepted -> delivered -> paid          (any active state -> lost; found -> ignored)
```

## Sources

| source | how | official | listing | API submission |
|---|---|---|---|---|
| `github` | GitHub REST search (`label:"💎 Bounty"` = Algora, `label:bounty`) | yes | public, token optional | issue comment (`/attempt #N` added for Algora) with `SERVICES_GITHUB_TOKEN` |
| `freelancer` | Freelancer.com API `projects/0.1/projects/active` | yes | public | bid (`projects/0.1/bids`) with `SERVICES_FREELANCER_TOKEN` |
| `flru` | FL.ru RSS `https://www.fl.ru/rss/all.xml` | no (RSS feed, no API) | public | manual only |
| `remoteok` | Remote OK JSON `https://remoteok.com/api` (off by default: jobs, not tasks) | yes | public | manual only |

Checked and not implemented: Algora's public JSON API (`console.algora.io/api/trpc/bounty.list`)
returns an empty list now and the new site has no listing API, so Algora bounties come in through
GitHub search; their amount is read from labels/title/body and from the Algora bot comment in
`github_context`. Kwork's RSS lists sellers' services, not buyer requests. Habr Freelance and
Weblancer don't serve RSS anymore.

Each adapter lives in `sources/` behind `SourceAdapter`; a failing source is reported in
`services_sources`/`earn_status` and doesn't stop the others.

## Tools (`services_*`)
- `sources`: adapters, official or not, platform rules, API submission available, last fetch.
- `fetch_now(sources?)`: fetch now (the background job runs every `fetch_every_s`).
- `search_tasks(query, source, state, min_score, min_budget_usd, include_blocked, limit)`
- `top_tasks(limit, source)`: best open tasks with the full description, score breakdown and rules.
- `task(task_id)`: everything, including the draft's exact final text, the submission and history.
- `ignore_task(task_id, reason)`
- `github_context(task_id)`: repo info, clone URL, issue, comments (who already `/attempt`-ed),
  linked PRs, Algora amount, a separate checkout path under the module data dir.
- `save_proposal(task_id, text, bid_amount?, bid_currency?, period_days?)`: Claude writes the text.
- `submit_proposal(task_id)`: **money action** `submit_proposal` (kind OTHER, cost None).
- `accept_job(task_id, note)`: **money action** `accept_job`, submitted -> accepted.
- `move_task(task_id, state, note)`, `add_note(task_id, note)`, `pipeline(state?)`
- `record_payment(task_id, amount, currency, fee?, ref?, note)`: **money action**
  `record_payment`: +amount as `income` and the platform fee as a separate negative `fee` entry.
  Default fee = configured rate for the source; pass `fee="0"` for none.

`opportunities()` gives the top open tasks with a budget: expected profit = budget (the lower end
of a range; hourly × `scoring.hourly_hours`) minus the platform fee, in the task's currency; risk from
competition, deadline and skill fit; action `submit_proposal`.

## Safety rules built in
- Submitting and accepting are commitments: they go through the money guard. **Use
  `mode = "manual"`** for this module: with `cost=None` the guard runs them without asking in
  `limits`/`auto` mode.
- A task is submitted once at most, ever (the tool and the handler both check the `submissions` table).
- Anti-spam: `max_submissions_per_day` (all sources, plus optional per-source) and
  `min_minutes_between_submissions`, checked again when an approval is executed later.
- AI disclosure: `disclosure` is appended to every proposal (`append_disclosure = true`).
- `block_keywords` (fake reviews, followers/upvotes, homework/exam cheating, captcha farms,
  account verification...) block a task from scoring, opportunities and submission.
- Dry run: the simulator returns the text that would be sent, sends nothing, and returns the task to `drafted`.
  Payments are booked to the simulated ledger.
- Secrets are read with `ctx.secret` only when a request is made and never returned. Health shows only `true/false`.
- If an approval is rejected or expires, the task stays `approval_pending`; move it back with
  `move_task(task_id, "drafted")`.

## Config (`[modules.services]`)
| key | default | meaning |
|---|---|---|
| `mode` | from `[money]` | use `"manual"` |
| `fetch_every_s` | 1800 (min 300) | background fetch interval |
| `retention_days` | 30 | forget untouched found/ignored tasks |
| `skills` / `avoid_keywords` / `block_keywords` / `extra_block_keywords` | built-in lists | scoring keywords |
| `fx_to_usd` | approx. table | for comparing budgets only |
| `scoring.{min_budget_usd,target_budget_usd,hourly_hours,max_competitors,stale_days,min_hours_left}` | 20, 500, 10, 30, 30, 24 | |
| `fees` | `{freelancer=0.10}` | platform fee rate per source |
| `disclosure`, `append_disclosure` | see code, true | AI-disclosure line |
| `max_submissions_per_day`, `min_minutes_between_submissions` | 5, 20 | anti-spam |
| `notify_min_score` | 70 | notify about new tasks above this score |
| `opportunity_min_score`, `opportunity_limit` | 40, 10 | |
| `github.{enabled,queries,per_page,exclude_repos,post_comments,algora_attempt,request_gap_s,max_submissions_per_day}` | | |
| `freelancer.{enabled,queries,project_types,limit,api_bids,milestone_percentage,request_gap_s}` | | |
| `flru.{enabled,url}`, `remoteok.{enabled,tags}` | | |

## Secrets (`.env`)
- `SERVICES_GITHUB_TOKEN` (optional): fine-grained token with *Issues: read & write* on public
  repos. Raises search limits and enables posting comments/attempts.
- `SERVICES_FREELANCER_TOKEN` (optional): Freelancer OAuth token (`basic advanced` scopes) for API bids.

## Risks
- Spam bounty repos exist (many "bounty" issues with no real budget or pool-only payouts). Check
  `github_context` and the repo before working. The score is only a pre-filter.
- Bounties are competitive: work is paid only if your PR is merged. Check `linked_prs` and attempts first.
- Freelancer bids use your membership's bid quota. Budgets in INR, etc. are converted with rough FX.
- FL.ru RSS has no client info, and many projects are PRO-only.
- You are responsible for delivered work. Claude does the work, the human account holder answers for it.
