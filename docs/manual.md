# Manual

Setup and day-to-day use, feature by feature. For what the project is and how it fits together, see the [README](../README.md).

**Finding and filling.** Press **Start finding jobs** in the extension popup. Until you press Stop, it searches LinkedIn and opens matching jobs in a "Jobs" tab group, in random bursts. Each job is filled in for you, and **you press Submit yourself**. The one exception is LinkedIn Easy Apply with `runner: easy_apply: fill` (see [Security notes](#security-notes)). Questions Simplify leaves empty are answered by Claude, using your sheet's **Questions and Answer** tab, your resume and your journey notes in `../jobs/`. Facts it can't find are asked in Slack. Details are under [Finding and filling](#finding-and-filling).

**Tracking.** When you submit an application, the extension asks whether to log it to your Google Sheet, and Gmail replies (confirmations, rejections, assessments, interviews, offers) update its status. Each change stamps **Last Updated**, and every email about a job adds a line to its kind's two columns: the date in **<Kind> Date** and a clickable "Open email" link in **<Kind> Email** (kinds: Confirmation, Assessment, Interview, Offer, Rejection). Lines in the two columns match up, oldest first. The database keeps the same list in `email_events`, one row per email against the Tracker ID. Interview, assessment and offer emails ping Slack. Gmail has no link that opens one email in the Android app, so emails that need action (offer, interview, assessment, outreach, rejections for companies not in the sheet) are also posted in full in the Slack message's thread.

```
Chrome extension ──POST──▶ local service (jobs serve) ──▶ SQLite ──▶ Google Sheet
                                   ▲                         ▲
                       Gmail poll every 60 min ──▶ classifier (rules + local LLM)
                                                        └──▶ Slack
```

The Gmail poll reads every received email, not just known ATS senders, since companies also write from their own domains or Gmail. The local LLM shortlists which tracked applications an email could be about and then decides what it means. Only a confirmation for an untracked job adds a row; an interview, assessment, offer or rejection that matches no tracked application is only reported in Slack.

## Setup

### 1. Install
```bash
uv sync
cp config.example.yaml config.yaml     # adjust column_map to your sheet's headers
```

### 2. Google (Gmail read-only + Sheets)
1. Open https://console.cloud.google.com/ and create a project, e.g. `job-search`.
2. Go to **APIs & Services → Library**. Enable the **Gmail API** and the **Google Sheets API**.
3. Go to **APIs & Services → OAuth consent screen**:
   - Choose **External**.
   - Add your own Gmail address under **Test users**.
   - Then press **Publish app** (Audience → Publishing status → **In production**). Left in **Testing**, Google revokes the sign-in every 7 days. You don't need Google's verification for your own account: at sign-in, click **Advanced → Go to … (unsafe)**.
4. Go to **Credentials → Create credentials → OAuth client ID**:
   - Choose **Desktop app**.
   - Download the JSON and save it as `credentials.json` in this folder.
5. Run `uv run jobs auth`. A browser opens. Approve access, and `token.json` gets saved.

### 3. Map your sheet's columns
Open your sheet and look at the header row. In `config.yaml`, under `sheet.column_map`, set each field to your existing header name, e.g. `company: Company Name`. The tool appends any field it can't find as a new column at the end. It never writes to your other columns.

Then run:
```bash
uv run jobs backfill    # imports existing rows, adds Tracker ID + new columns
```

### 4. Local LLM
```bash
ollama pull qwen2.5:7b-instruct      # or qwen2.5:3b for speed
```
Obvious emails are classified by rules. The model only handles the ambiguous ones.

### 5. Slack (optional, recommended)
1. Go to https://api.slack.com/apps and choose **Create New App → From scratch**. Pick your workspace.
2. Under **OAuth & Permissions**, add the bot scope `chat:write`. Install the app to the workspace.
3. Put the bot token in `.env`:
   ```
   SLACK_BOT_TOKEN=xoxb-...
   ```
4. Create the `#job-search` channel (or set `slack.channel` in the config) and `/invite` the bot to it.
5. For replies and buttons (answering questions in Slack, "Add to Q&A", "Apply prompt change"):
   - **Socket Mode:** turn it on. It asks you to create an app-level token with the `connections:write` scope. Put that token in `.env` as `SLACK_APP_TOKEN=xapp-...`.
   - **Interactivity & Shortcuts:** turn it on. Socket Mode means no request URL is needed.
   - **OAuth & Permissions:** add the bot scopes `channels:history` (and `groups:history` if the channel is private). Reinstall the app.
   - **Event Subscriptions:** turn it on and subscribe to the bot event `message.channels` (and `message.groups` for a private channel).
   - `jobs serve` connects by itself once `SLACK_APP_TOKEN` is set.

### 6. Chrome extension
1. Open `chrome://extensions` and turn on **Developer mode**.
2. Click **Load unpacked** and select the `extension/` folder.
3. Pin **Job Tracker** to the toolbar.

It detects submits on about 18 job platforms (Greenhouse, Lever, Ashby, Workable, Wellfound, LinkedIn Easy Apply, Rippling, Workday and others) and opens its popup asking whether to log the application, with the company and role filled in. Choose **Log this application** or **Not now**; nothing is logged without a yes. After logging, the popup closes itself in 20 seconds; press any key or click in it to keep it open. If Chrome can't open the popup (the window isn't focused), you get a notification and a "1" badge on the icon instead. On any other site, click the toolbar button after submitting.

## Finding and filling

**The runner (LinkedIn).** Press **Start finding jobs** in the popup.
- **Searches:** set in the popup, under **Find LinkedIn jobs**: **What to search for** (one search per line; `runner: searches` in `config.yaml` until you type your own), **Location** (United States, United Kingdom or India; United States by default) and **Workplace** (Remote, Hybrid, In person; Remote by default, none ticked = all). **Job type: Contract only** (off by default) limits it to contract jobs: LinkedIn's newer page keeps that filter out of the link, so the runner ticks Contract in **All filters** on each search page; if it can't find it, that search is skipped and logged as an issue. A search that needs the All filters click only reads its first page (25 newest jobs) each round, since applying the filter takes the list back to page 1. They become LinkedIn's own filters on its newer search page (`/jobs/search-results/`, where the Apply button links to the company's site), posted in the past 24 hours, newest first. Cards LinkedIn shows anyway with a workplace you didn't tick are dropped. The runner pages through each search (25 jobs a page, up to 40 pages) in its own tab. Your own LinkedIn tabs aren't used as searches.
- **Reading links:** for each job's turn it selects the next card on the search page and reads its company link, then opens it; it doesn't read the whole page first. A job whose panel doesn't load is tried again in a later search.
- **Pace:** bursts of 3–7 jobs, 30–60 s apart, then a 5–15 minute break, up to 300 jobs a day. It doesn't wait for you to submit the tabs already open, or for a form to finish filling; only **Stop** or the daily cap stops it. A job it found but didn't get to (you pressed Stop) comes back in a later search.
- **Skipped jobs:** onsite or hybrid jobs (from the search card, or the job page), and jobs already in your tracker (same link, or same company and role). Each skipped tab closes by itself.
- **No company link read:** the job stays in the list and comes back in a later search; the page is saved once an hour for the nightly review. It isn't sent to Slack.
- **Easy Apply:** applied to *inline*, in the runner's own LinkedIn search tab, with no new window, during the break after each burst: company-site jobs keep the same bursts, gaps and breaks as before, Easy Apply jobs found while searching are set aside, and the break is spent applying to them (then to older ones), starting a new one only while 2+ minutes of the break are left. The tab comes to the front while it applies, then goes back to its search page. The runner selects the card, presses Easy Apply in the side pane, fills every step and, on the review step, presses **Submit application** only if every answer it wrote is Claude's (or your own: a Slack reply, the cover letter), nothing required is empty and LinkedIn shows no error. Otherwise it closes the dialog and presses **Save** in LinkedIn's "Save this application?" prompt (never Discard), and posts the job to Slack with the reason ("2 answers by Qwen", "not answered: …"). A submitted Easy Apply is logged automatically, with no popup, and flagged `easy_apply = 1` in the database; so is a saved one you submit yourself later. At most `runner: easy_apply_daily_cap` (30) automatic submits a day; past it, Easy Apply jobs wait for the next day. Older Easy Apply jobs (found before inline applying existed) follow the set-aside ones in the breaks, newest first, each on its own job page in the same search tab. `runner: easy_apply: slack` goes back to posting them to Slack. This is the one place the tracker submits an application; the plan is in docs/plans/2026-11-13-easy-apply-inline.md.
- **Apply on company site:** on the search page it selects the job and reads the link on its **Apply on company website** button (not links in the description), then opens the company's form directly in its own small window, because Simplify only fills a page that's on screen. Once Simplify and the tracker have filled it, the tab moves into the **Jobs** group in the window where you pressed Start (without coming to the front), and the small window closes. At most 5 fill at once (`runner: max_fill_windows`); one still filling after 6 minutes is moved anyway. The LinkedIn job page is never opened.
- **Closing a tab without submitting** counts as a skip, so that job isn't opened again.
- LinkedIn must be signed in; if it signs you out, the runner stops and tells you.

**Filling a form** happens on any application form the extension runs on, whether the runner opened it or you did.
- **When:** Simplify only fills a page after its **Autofill This Page** button is pressed, so the extension presses that button (and, on a job's posting page, Simplify's **Start Application**, which opens the form) and waits until Simplify says **Autofill complete!**. It then answers the fields still empty. Fields Simplify filled but asks you to review keep Simplify's value and get a note with Simplify's reason. If Simplify isn't on the page, or doesn't start, the extension goes ahead after 15 s; if Simplify takes more than 3 minutes, it goes ahead anyway.
- **Posting pages (Claude opens the form):** in a tab the runner opened, if the page has no form after 5 s and Simplify's Start Application isn't there, Claude takes over. It gets the page's cleaned HTML with every clickable element numbered, plus a screenshot of the window, and answers with one step: click element N (Apply, a cookie banner, an Application tab…), wait, or none (the job is closed, a login wall, not a job page). Up to 4 clicks per page, 8 s apart. If Apply opens the form in a new tab, the runner follows it there and closes the posting. If Apply loads another site in the same tab, the filler is added there too. A click that could send a form (a submit button, or any button of a form with fields) is refused whatever Claude says. It uses `claude -p` on your subscription; set `pilot: claude_model: haiku` in `config.yaml` for speed (about 7 s a step).
- **Workday (multi-step):** Workday applies in one page that changes step (account → My Information → My Experience → Application Questions → Voluntary Disclosures → Self Identify → Review) without a reload. On each step the extension lets Simplify go first (its continuous autofill, or its Autofill button), waits until Simplify is done and the fields stop changing, and answers only what's still empty: it re-checks each field right before writing, so it never overwrites Simplify. It understands Workday's own dropdowns, skill pickers and month/year dates. Then it presses Simplify's **Continue Application** (or the page's Save and Continue if Simplify can't find it). It stops at **Review** and pings Slack: you check and press Submit. Simplify's Submit Application is never pressed. If a step won't go through (still errors after two tries, or a required field it couldn't fill), it stops and pings Slack. **Accounts:** put one password in `.env` as `WORKDAY_PASSWORD=` (8+ characters with upper, lower, number and symbol; not your Gmail password). On the account page it presses Simplify's Create Account & Autofill, types that password into Password and Verify, ticks the agreement and presses Create Account (or signs in if you already have one there). If the company emails a verification link, the tracker finds it in Gmail and opens it in the same tab, and only links to that same Workday site. The password is only handed to Workday sites and never logged. Companies you have accounts with are in the `workday_accounts` table. **Check once:** in Simplify's settings, **Continue and submit automatically** must be off (the extension can't read Simplify's settings); **Continuously autofill multipage forms** should stay on. To check the selectors against real pages, each Workday step's field labels and types (no values) are saved to `data/snapshots/` and deleted after 7 days.
- **Where answers come from:** Claude writes every answer, in one `claude -p` call per job for all the questions left. A **lookup** picks what each question needs first: the 2–3 closest **Questions and Answer** rows and the best journey-note excerpts from `../jobs/` (8 for a written answer, 2 for a short field), matched by meaning (the local `qwen3-embedding:0.6b` model) and by words. Only those, with your resume, go to Claude, in one turn with no tools: about 17k tokens a form instead of about 130k when it browsed the notes itself. The index is kept in the tracker's database and updates itself when a notes file or a Q&A row changes. The model is your Claude Code default unless `answers: claude_model` says otherwise. A Q&A row on the same question is used as Claude's example and facts; it isn't pasted in as it is. Only two things skip Claude:
  1. this job's earlier answers, so reloading the page doesn't ask again
  2. your cover letter (`../cover_letter.pdf` for uploads, the `.txt` for text boxes)
- **Resume uploads** are left to Simplify.
- **Marking:** each filled field is outlined and gets a "Filled by Job Tracker. Please check." note. A status box in the corner says what happened.

**Facts nobody wrote down** (expected salary, your city…) are asked in Slack. Reply in the thread:
- the open form fills in within a minute
- the answer is saved to **Questions and Answer**, so Claude has it next time and doesn't ask again

**Learning from your edits.** When you submit, the extension records what the tracker wrote and what you sent. At 00:30 (`jobs review-answers`, run by the nightly timer), Slack shows each answer you changed, with an **Add to Q&A** button. Claude also suggests one prompt change based on your edits, with an **Apply prompt change** button. Nothing changes until you tap.

**The prompt** lives in your sheet's **Prompt** tab, cell A2. Rewrite it any time, from any device.
- The tracker notices each change and adds a row to **Prompt History**: date, who changed it (you, or a nightly suggestion), the reason, and the full text.
- A suggestion made before you edited the prompt is refused, so it can't undo your edit.

Run the nightly answer review by hand: `uv run jobs review-answers`.

**US-only jobs: flagged, never skipped.** When the tracker answers a form, it also reads the job's text and the form's questions for signs the job hires only in the US (`jobsearch/eligibility.py`):
- **strong:** must live or be based in the US, US citizens only, a security clearance, or must be authorized to work in the US
- **weak:** no visa sponsorship, US time zones or hours, or "Remote (US)"
- **form:** the form asks if you may work in, or need sponsorship for, the United States

If the text also says the job hires worldwide, outside the US or from India, a strong sign becomes weak and a weak one is dropped. The form fills as usual, and the extension's chip shows a lasting **Heads-up** line quoting the sentence. On Easy Apply, a strong or form sign means the runner saves a draft and posts it to Slack ("may be US-only: …") instead of submitting. Each job's sign is kept in `job_texts.eligibility`. `uv run jobs eligibility` re-checks every saved job and shows how flagged and unflagged applications went, so you can decide later whether skipping them is worth it.

## Outreach emails (separate extension)

Cold outreach emails have their own Chrome extension, **Outreach Email**, in `email-extension/`. Load it like the tracker's: chrome://extensions → Developer mode → **Load unpacked** → `email-extension`. It updates itself while `jobs serve` runs (it checks `/email-extension/version` every minute). It never sends email: you click Send on everything, follow-ups included. The one thing that sends is the **/outreach** page (below), and only after you press Send all.

**Setup, once:** create the Slack channel **#outreach** and `/invite` the bot (`outreach: slack_channel`); run `uv run jobs auth` and allow Gmail drafts (`gmail.compose`). That scope also allows sending, and the code uses it: follow-ups and Popup-inserted emails stay drafts you send yourself, but the first emails written on **/outreach** are sent by the server (`jobsearch/outreach_send.py`, Gmail `drafts.send`) once you press **Send all unsent drafts**, spread over the `outreach: send` window.

- **Email Templates tab** (Name | Kind | Subject | Body): Kind **first** rows are the A/B versions of the first email; **follow-up 1**, **follow-up 2**, **follow-up 3** and **fresh** rows guide the follow-ups (a plain **follow-up** row serves any of 1-3). Starter follow-up rows are added once if you have none. Placeholders: `{company}` (or `{companyName}`), `{first_name}`, `{role}`, `{my_name}`.
- **Subjects tab**: one subject per row (20 to start, edit freely, `{company}` allowed). Sent / Responded / Response rate are filled in beside each.
- **First email:** in Gmail, Compose and add the recipient, click in the email, open the popup. **Version** is preselected (the one sent least, so the A/B stays even; change it if you like); pick a **Subject** (least used first, with its reply rate). Press **Insert email**, type the company name where it says `{company}`, and send. Within one email check (an hour) the tracker finds it in Sent, logs it in **Cold Outreach** and starts the follow-ups. **The company** is what you typed in place of `{company}`; else the recipient's domain; else Qwen reads the email; else the Slack message says "Company unknown" and you type it in the Cold Outreach tab's Company column.
- **Follow-ups** (`outreach: steps`, `fresh_after`): follow-up 1, 2, 3 in the same thread on business days 4, 10 and 15 after the first email (never sooner after your last email than the gap between steps), then one fresh email in a new thread with a subject they haven't had, 38 days after follow-up 3 (about 2 months after the first email); then it stops. On the day, at the first email check after 9:00 (`draft_hour`), Qwen writes it from your follow-up templates, the whole thread and your resume (only facts from those; under 120 words), and it's saved as a **Gmail draft** with a message in the channel: the text, **Open the draft**, and **Stop following up**. Send the draft as is or edited; deleting it stops their follow-ups. If Qwen is down or goes off script (too long, a link you never used, a `<...>` left in), the template goes in as written and the message says so.
- **Replies:** a reply stops the follow-ups and is posted in the channel with its first lines and a **Resume follow-ups** button. Only that button restarts them (the next step, counted from the day you press it); Stop and Resume flip on the same message. A bounce ends them; an out-of-office reply moves the next one back 3 business days.
- **Cold Outreach tab**: Company | Email | Sent by | Link | Receiver responded? | **Sequence** (FU2 due Thu 14 Nov, FU1 draft ready, Replied, Stopped, Bounced, Done) | First interacted | Last interacted | Follow-up 1-9 dates.
- **Log this email** (popup): logs any other email you sent, by hand. A first email logged this way in the last 14 days gets follow-ups too. **Which template:** Qwen compares the sent email with Email Templates (at least 50% sure, else the popup's pick). **A/B counts:** Sent, Responded, Ghosted, Waiting, Response rate in Email Templates columns E-I (`template_stats` view).
- **Backdoor AI:** emails Backdoor sends from your Gmail are picked up on their own: every email poll (hourly) looks at new mail in Sent and logs the ones whose `Received` header shows they came through the Gmail API from Backdoor's Google Cloud project (`backdoor: api_projects`, your project number). They count as the **Backdoor AI** row in Email Templates and get no follow-up drafts. `uv run jobs backdoor` runs the pick-up now. Turn it off with `backdoor: enabled: false`.
- The nightly summary counts follow-ups by state, and still lists other logged emails with no reply after 7 days (`email: followup_days`).

## Security notes

- **Local server token:** `jobs serve` only answers requests that carry the per-install token. On its first run the server generates `JOBS_API_TOKEN` in `.env` and writes it to `extension/local_token.js` and `email-extension/local_token.js` (both git-ignored). Reload both extensions in chrome://extensions after that first run so they pick it up.
- **Secrets on disk:** keep `token.json`, `.env` and `credentials.json` readable only by you: `chmod 600 token.json .env credentials.json`. They, `config.yaml`, the database and `logs/` are git-ignored; don't commit them.
- **Gmail sending:** the `gmail.compose` scope can send mail. The code sends only the **/outreach** first emails, and only after you press Send all (see [Outreach emails](#outreach-emails-separate-extension)).
- **Auto-submit:** the extension never submits company-site forms. It submits LinkedIn Easy Apply only when `runner: easy_apply` is `fill` (and every answer is Claude's or yours), capped by `runner: easy_apply_daily_cap`. Set `easy_apply: slack` to turn that off.

## Run
```bash
uv run jobs serve        # extension endpoint + email polling + 9pm IST Slack summary
```
Other commands: `jobs sync-email`, `jobs push`, `jobs summary`, `jobs backfill`.

## Tests
```bash
uv run pytest
uv run playwright install chromium   # once: the extension tests load it into Playwright's Chromium
```
The filler tests run `extension/filler.js` and `extension/sources/linkedin.js` in headless Chrome against saved forms (`tests/fixtures/forms/`). They check that nothing is ever submitted.

## Adding an ATS to the extension
In `extension/extract.js`, add a host check to `detectAts` and a branch to `extractFor`. Then add the domain to `content_scripts.matches` in `manifest.json`.

## Nightly email sync (systemd timer)
`deploy/jobs-sync-email.timer` runs `jobs sync-email` every night at 00:00 IST. If the laptop was asleep, it runs as soon as the laptop wakes up.
```bash
ln -sf "$PWD"/deploy/jobs-sync-email.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now jobs-sync-email.timer
systemctl --user list-timers jobs-sync-email.timer   # next run
journalctl --user -u jobs-sync-email -n 50           # last run's output
systemctl --user start jobs-sync-email               # run it now
```

## Mistake log (`data/issues.jsonl`)
Every mistake is one JSON line: what happened (`actual`), what should have happened (`expected`), what it was about (`ref`: Gmail id / Tracker ID / URL), and `context`. This log is the input for a later self-correcting step.
- **The tool logs its own doubts** (`source: auto`): downgraded LLM answers, rejected matches, failed classifications, rejections for unknown companies, and duplicate sheet links. Captures go through the popup, so capture problems are logged only when you tick **Log this for a fix**.
- **Popup:** tick **Log this for a fix** when logging an application by hand. It saves what the extension extracted, what you corrected the fields to, and the page HTML. Nothing from the popup is logged for a fix unless you tick it. Page HTML is deleted after 7 days; the issue line stays.
- **Nightly review:** at 00:30 IST (`deploy/jobs-review-issues.timer`), `jobs review-answers` posts your answer edits to Slack, then `jobs review-issues` opens a terminal with Claude Code in plan mode on the issues logged since the last review. It suggests fixes but can't edit files. Run it by hand any time; `--no-terminal` prints the prompt instead.
- **You log what you spot** (`source: user`):
  ```bash
  uv run jobs report "this was a confirmation, not an assessment" -r "<gmail link from Slack>" -e confirmation
  uv run jobs report "role came out blank" -a capture -r JS-815110
  uv run jobs report "skipped the visa question" -a applying -r https://jobs.lever.co/acme/123
  uv run jobs issues            # recent entries;  -a capture  to filter
  ```

## Updates

Both parts update themselves when the code changes:
- `jobs serve` restarts when a file in `jobsearch/`, `config.yaml` or `.env` changes. Pass `--no-reload` to turn this off.
- The extension checks the tracker once a minute and reloads itself when a file in `extension/` changes. Tabs that were already open pick up the new version when you refresh them.
