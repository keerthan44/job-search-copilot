# Job Search Copilot

A personal tool that finds remote jobs, fills in their application forms and tracks every application through to a reply. **You always press Submit.**

It runs on one laptop. It is made of:
- a Chrome extension
- a local FastAPI service with SQLite
- Gmail, a Google Sheet and Slack
- a local LLM (Ollama, Qwen) for high-volume work
- Claude Code for the answers that need quality

> **A note on how this was built.** This project is vibe coded. I was applying to US remote jobs from India and needed something working within days, not weeks. Most of the code was written with Claude Code. I made the design calls, used it every day on real applications, and turned each failure into a test. It is a scrappy, single-user tool, not a product. It has 736 tests, and lint and tests run in CI. The rough edges are listed [below](#known-rough-edges).

## Contents

- [The problem](#the-problem)
- [How it grew](#how-it-grew)
- [How it works, step by step](#how-it-works-step-by-step)
- [Architecture](#architecture)
- [Code map](#code-map)
- [Design rules](#design-rules)
- [Scraping politely](#scraping-politely)
- [Quick start](#quick-start)
- [Development](#development)
- [Known rough edges](#known-rough-edges)

## The problem

Applying for jobs was three manual loops, and none of them talked to the others:

1. **Finding:** I searched LinkedIn and other job boards by hand for US remote roles that hire from India.
2. **Applying:** Simplify filled the basic fields. Free-text and role-specific questions went into ChatGPT one by one, and I pasted each answer back.
3. **Tracking:** a Google Sheet that I updated by hand after reading every confirmation, rejection and interview email.

## How it grew

It started with one job source, LinkedIn, and one goal: stop the copy-pasting. Each stage below was added when the previous one became the bottleneck.

### 1. Tracking (Gmail → Sheet)

- **What was built:** the extension spots when an application is submitted and asks whether to log it. Applications are stored in SQLite and mirrored to the Google Sheet.
- **Email sync:** an hourly Gmail sync reads every incoming email.
  - Rules handle the obvious emails.
  - A local 7B model handles the rest. It shortlists which application an email could be about, then decides what kind of email it is: confirmation, assessment, interview, offer or rejection.
- **Updates:** the status only moves forward. Every email about a job adds a dated "Open email" link in the sheet. Interviews and offers ping Slack.

### 2. LinkedIn: finding and filling

The **runner** is a loop in the extension. You press Start, and it:
- searches LinkedIn
- skips jobs you've seen or applied to, and onsite jobs
- opens each match's "Apply on company website" link in its own tab

Pacing is randomized so it doesn't look like a bot: bursts of 3–7 jobs, then a 5–15 minute break, up to a daily cap.

**Filling** works in two passes:
1. Simplify fills what it can.
2. The extension answers the fields still empty. Claude (`claude -p`) writes every answer in one call per job. Its inputs are my resume, my notes on past jobs, and a Q&A tab of earlier answers in the sheet.

A fact nobody wrote down, such as expected salary, is asked in Slack. My reply fills the open form and is saved for next time.

### 3. Easy Apply, Workday and the page pilot

- **LinkedIn Easy Apply** is filled inline, in the runner's own tab. It is the one place the tool submits: only when Claude wrote every answer, and up to a daily cap. Otherwise the application is saved as a draft for me.
- **Workday** is handled step by step until the Review step.
- **The page pilot** handles posting pages where the form isn't on screen yet. It looks at a screenshot plus the numbered clickable elements and picks one step: click Apply, accept cookies, wait, or give up.

### 4. Beyond LinkedIn

LinkedIn was one source. Many startups post only on their own ATS. So the tool now also reads jobs from:
- **ATS boards:** Ashby, Greenhouse, Lever, Workable, SmartRecruiters, Recruitee and others, through their public JSON APIs. Boards are found through Common Crawl, search, YC company lists and shared sheets of board links.
- **Remote job feeds:** Hacker News "Who is hiring", Remote OK, We Work Remotely, Himalayas, Jobicy, Working Nomads and AI Dev Jobs.
- **Companies' own careers pages**, read politely.

Every job is scored:
1. Free rules come first: title, location, seniority and a remote region.
2. Then Qwen gives a 0–10 score.
3. Jobs scoring 8 or more are queued for the runner. Jobs scoring 5–7 wait on a review page.

The same job reached from two sources is opened only once, because each posting gets one key.

### 5. Making it cheaper and sturdier

- **Answer lookup:** the tool picks the closest Q&A examples and note excerpts before calling Claude. A form costs about 17k tokens instead of about 130k.
- **Claude accounts:** two accounts are rotated. When both hit their usage limit, local Qwen answers section by section, and those answers are marked for review.
- **A local page pilot:** Qwen3-VL-4B, fine-tuned (LoRA) on 836 recorded Claude decisions.
  - It agrees with Claude on 86% of recorded steps; the base model managed about 40%.
  - It runs in production. The benchmark scripts are in [`experiments/`](experiments/).
- **Every model call is recorded**, so moving a step to a local model can be measured first.

### 6. Outreach

> **Experimental.** Outreach is new and still changing week to week. It is the one part that sends messages on its own (only after I press *Send all*), so treat it as a trial: check the drafts, the addresses and the schedule before you rely on it.

A nightly run collects startups that may be hiring, from three sources:
- YC companies
- funding news
- SEC Form D filings

It then researches each one: the company site, GitHub, and founders' public profiles. Qwen scores each startup on several factors, and Claude ranks them.

A separate small extension and the `/outreach` page help write cold emails and LinkedIn messages:
- one draft per person at a company (CEO, CTO, ...), each with their own name and editable on its own
- *Send all* spreads first messages over US weekday mornings, a few minutes apart, with a daily cap
- A/B versions and subject lines, with reply rates tracked in the sheet
- follow-ups saved as Gmail drafts for me to send; a reply from anyone at the company stops the rest

## How it works, step by step

What happens to one job, from search to reply:

1. **Find.** The runner reads a LinkedIn search page, or the server's ATS queue.
   - `extension/runner.js` and `extension/sources/linkedin.js`
   - `jobsearch/ats/pipeline.py`
2. **Filter.** The server refuses a job it has seen, a job already in the tracker, or the same posting reached from another source.
   - `jobsearch/finder.py` and `jobsearch/urls.py`
3. **Open.** The company's form opens in its own tab. If the page shows only a job post, the page pilot clicks through to the form.
   - `jobsearch/page_pilot.py`, or the local model in `jobsearch/pilot_model.py`
4. **Fill.** Simplify goes first. The extension then collects the empty fields and asks the server for answers.
   - `extension/filler.js`
5. **Answer.** The server finds the closest examples and note excerpts, and Claude writes all of the job's answers in one call. If Claude is unavailable, Qwen answers instead. A fact that no source holds is asked in Slack.
   - `jobsearch/lookup.py` and `jobsearch/answers.py`
   - `jobsearch/qwen_answers.py`
   - `jobsearch/slack_actions.py`
6. **Flag.** A job that looks US-only gets a "Heads-up" line on the form, quoting the sentence that says so.
   - `jobsearch/eligibility.py`
7. **Submit.** I review the form and press Submit. The extension sees the submit and asks whether to log it. The application goes to SQLite and the Sheet, and every field, with who filled it, is recorded.
   - `jobsearch/tracker.py` and `jobsearch/sheets.py`
   - `jobsearch/form_record.py`
8. **Track.** The hourly Gmail sync classifies each reply and matches it to the application. It moves the status forward and pings Slack for interviews, assessments and offers.
   - `jobsearch/gmail.py`, `jobsearch/email_classifier.py`, `jobsearch/matcher.py` and `jobsearch/status.py`
9. **Learn.** At night, Slack shows every answer I edited before submitting, with an "Add to Q&A" button. Claude suggests one prompt change, and it is applied only if I press its button.
   - `jobsearch/answer_review.py`

## Architecture

```mermaid
flowchart LR
  subgraph Chrome
    R[Runner<br/>LinkedIn search, ATS queue]
    F[Filler<br/>Simplify + empty fields]
    P[Popup<br/>log, save, settings]
  end
  subgraph Local service [jobs serve: FastAPI]
    API[HTTP API<br/>per-install token]
    ANS[Answers<br/>lookup + Claude / Qwen]
    PIL[Page pilot<br/>Claude or local VLM]
    ATS[ATS + feeds pipeline]
    LEADS[Leads pipeline]
    DB[(SQLite<br/>source of truth)]
  end
  R --> API
  F --> API
  P --> API
  API --> ANS
  API --> PIL
  API --> DB
  ATS --> DB
  LEADS --> DB
  DB --> SHEET[Google Sheet<br/>a view of the DB]
  GMAIL[Gmail] -->|hourly sync| CLS[Classifier<br/>rules + Qwen] --> DB
  DB --> SLACK[Slack<br/>questions, alerts, buttons]
  SLACK -->|replies, button presses| API
```

Some choices worth knowing:
- **SQLite is the source of truth.** The Sheet is a view of it that can be rebuilt. I edit some tabs (Q&A, Prompt, Email Templates), and those are read back.
- **Two kinds of model.** Local models (Ollama) do the high-volume work: classifying, scoring and shortlisting. Claude, through the Claude Code CLI on a subscription, is used only where quality matters. No paid API keys are needed.
- **Scheduled jobs run as systemd user timers** (`deploy/`): email sync, the leads run and the nightly issue review.

## Code map

| Path | What it holds |
|---|---|
| `jobsearch/server.py` | The local HTTP API the extensions call; the `/ats`, `/leads`, `/outreach` and `/saved` pages |
| `jobsearch/service.py` | Wires config, DB, Gmail, Sheets and Slack together; email sync and the daily summary |
| `jobsearch/cli.py` | The `jobs` command: `serve`, `auth`, `sync-email`, `push`, `review-answers` and more |
| `jobsearch/db.py` | Schema and light migrations |
| `jobsearch/tracker.py`, `status.py`, `sheets.py`, `sheet_tabs.py` | Applications, status rules, Sheet sync |
| `jobsearch/gmail.py`, `email_classifier.py`, `matcher.py` | Reading email and matching it to applications |
| `jobsearch/answers.py`, `lookup.py`, `qwen_answers.py`, `llm.py` | Writing form answers; LLM backends and Claude account rotation |
| `jobsearch/page_pilot.py`, `pilot_model.py`, `pilot_rules.py` | Getting from a job post to its form |
| `jobsearch/finder.py`, `urls.py`, `eligibility.py` | De-duplicating jobs across sources; US-only checks |
| `jobsearch/ats/` | ATS boards, job feeds and careers pages: discovery, polite fetching, scoring, review |
| `jobsearch/leads/` | Startup leads: sources, research, scoring, ranking, the dashboard |
| `jobsearch/outreach.py`, `outreach_send.py`, `sent_emails.py` | Cold email follow-ups, scheduled sends, A/B stats |
| `extension/` | The main Chrome extension: runner, filler, Simplify and Workday hooks, popup |
| `email-extension/` | A small Gmail extension for inserting and logging outreach emails |
| `deploy/` | systemd timers, and a local SearXNG for web search |
| `experiments/` | One-off benchmarks used to choose and fine-tune local models (not maintained) |
| `tests/` | pytest. The browser tests load the extension into headless Chromium against saved pages |

## Design rules

- **A human submits.** Company-site forms are never submitted. The only exception is Easy Apply that Claude answered in full, and it has a daily cap and an off switch.
- **Text from outside is untrusted.** Job pages, emails and ATS HTML are wrapped as untrusted data before they reach a model. An answer that looks like it contains a credential is never typed into a form.
- **The local service needs a per-install token.** It is generated on first run and given only to the two extensions. Outbound fetches go through an SSRF guard that refuses private, loopback and metadata addresses, on every redirect too.
- **Only one module sends email.** The single function that sends mail is in `outreach_send.py`, and a test enforces that.
- **Personal data stays out of the code.** Sheet IDs, salary figures and contact details live in `config.yaml` and `.env`, and both are git-ignored.

## Scraping politely

The ATS and feed readers (`jobsearch/ats/fetch.py`, `jobsearch/leads/web.py`) are built to be good citizens:
- **Public APIs first:** job data comes from public JSON APIs and feeds wherever they exist. Most feed modules note in their docstring what the source's robots.txt and terms allow.
- **robots.txt:** careers pages, which have no API, are read only where robots.txt allows it, and `Crawl-delay` is honoured.
- **Throttling:** concurrency is limited per host, and the limit halves after a 429. Retries back off with jitter.
- **Captchas and logins:** these raise `NeedsHuman`. The run posts once to Slack and skips that source; it never tries to get around them.

## Quick start

```bash
uv sync
cp config.example.yaml config.yaml   # then fill in your sheet ID and column names
uv run jobs auth                     # Google sign-in (Gmail read, Sheets)
ollama pull qwen2.5:7b-instruct
uv run jobs serve
```

Then load `extension/` as an unpacked extension in `chrome://extensions`. [docs/manual.md](docs/manual.md) is the full guide. It covers Google Cloud and Slack setup, each feature, and the systemd timers.

## Development

```bash
uv sync
uv run playwright install chromium   # once, for the extension tests
uv run pytest -n auto                # 736 tests, about 2 minutes in parallel
uv run ruff check . && uv run ruff format --check .
```

- **Live tests:** tests that call real services are marked `live` and skipped by default. Run them with `-m live`.
- **CI:** `.github/workflows/ci.yml` runs lint and the full test suite on every push.

## Known rough edges

These are honest notes, as you'd expect in a scrappy codebase:
- **Outreach is experimental.** Founder emails found on the web can be wrong (a sample address on a page, an old university address), so check each address before *Send all*. LinkedIn sending depends on LinkedIn's page layout and can break when it changes.
- **Single user.** Some defaults assume my setup: an India time zone, US remote roles, a 6 GB GPU, and Simplify installed.
- **Long functions.** A few are long and would be the first to split: `ats/pipeline.run`, `ats/boards.parse` and `ats/careers.Site.check`.
- **Plain JavaScript.** The extension has no TypeScript and no bundler. It is tested end to end through Playwright.
- **SSRF gap.** The SSRF guard checks resolved addresses before each request but does not pin them, so DNS rebinding is not fully covered.
- **Comments.** They are dense and explain *why*. Many describe a real failure that a test now covers.

## License

MIT. See [LICENSE](LICENSE).
