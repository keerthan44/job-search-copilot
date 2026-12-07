"""The user-edited tabs: Questions and Answer, Prompt, Prompt History, Email Templates and Cold Outreach.

The Prompt tab holds the whole answering prompt in cell A2, so it can be rewritten from
anywhere (including a phone). Every version seen is appended to Prompt History.
Email Templates holds the user's own emails to insert in Gmail; Cold Outreach has one row per person
written to, with each logged email as an interaction.
"""

import json
import logging
import time

log = logging.getLogger(__name__)
SHEET_RETRIES = 3  # a slow or dropped Sheets call is retried this many times

PROMPT_NOTE = "The prompt Claude uses to answer application questions is in A2. Edit it freely; every version is kept in the Prompt History tab."
HISTORY_HEADER = ["Date", "Changed by", "Reason", "Prompt"]
TEMPLATES_HEADER = ["Name", "Kind (first / follow-up 1-3 / fresh)", "Subject", "Body"]
# Kinds: "first" rows are the A/B versions of the first email; "follow-up 1".."follow-up 3" and "fresh"
# (a new thread after the follow-ups) guide Qwen's drafts (outreach.py); a plain "follow-up" serves any step.
TEMPLATE_KINDS = ["first", "follow-up", "follow-up 1", "follow-up 2", "follow-up 3", "fresh"]
# Added once to Email Templates when it has no follow-up or fresh rows yet (outreach.seed_templates). Yours to edit.
FOLLOWUP_SEEDS = [
    [
        "Bump",
        "follow-up 1",
        "",
        "Hi {first_name},\n\nBumping this up in case it got buried. Happy to share more about what I've built if it's useful "
        "for {company}.\n\nThanks,\n{my_name}",
    ],
    [
        "Something new",
        "follow-up 2",
        "",
        "Hi {first_name},\n\nOne more thing since my last note: <a recent project, demo or result from my resume that fits "
        "{company}>. I'd still love 15 minutes to talk about how I could help.\n\nThanks,\n{my_name}",
    ],
    [
        "Last note",
        "follow-up 3",
        "",
        "Hi {first_name},\n\nI'll stop here so I don't crowd your inbox. If {company} needs an engineer who ships fast "
        "later on, I'd love to hear from you.\n\nThanks,\n{my_name}",
    ],
    [
        "Fresh start",
        "fresh",
        "",
        "Hi {first_name},\n\nI reached out a while back. Since then <what's new: a project, a result, or {company}'s recent "
        "news that I could help with>. Would a quick chat make sense now?\n\nThanks,\n{my_name}",
    ],
]
SUBJECTS_HEADER = ["Subject", "Sent", "Responded", "Response rate"]
SUBJECT_SEEDS = [  # the user's own, lower case, plus two from the founder-persona review
    "professionally allergic to waiting",
    "not another job application",
    "from one builder to another",
    "i turn coffee into infrastructure",
    "i break things professionally",
    "born to debug, forced to attend meetings",
    "i make apis behave",
    "plot twist: i actually build things",
    "hold music survivor",
    "ten days flat",
]
# Written by the tracker next to each template (E onwards); A-D stay yours.
STATS_HEADER = [
    "Sent",
    "Companies",
    "Responded",
    "Ghosted",
    "Response rate",
]  # Companies: unique ones
TEMPLATE_EXAMPLE = [
    "Cold intro",
    "first",
    "Engineer interested in {company}",
    "Hi {first_name},\n\nI'm a software engineer building voice AI and backend systems, and I'd love to work on "
    "what {company} is doing. Would you be open to a short chat about {role} roles?\n\nThanks,\n{my_name}",
]
BACKDOOR_TEMPLATE = (
    "Backdoor AI"  # Backdoor's emails, counted as one more template for the A/B numbers
)
BACKDOOR_ROW = [
    BACKDOOR_TEMPLATE,
    "backdoor (no fixed text)",
    "",
    "",
]  # no subject or body: never offered or matched
OUTREACH_FOLLOWUPS = 9  # follow-ups with a date column each; later ones only move Last interacted
# One row per person; the emails are one thread, so one Link (the latest email).
OUTREACH_HEADER = [
    "Company",
    "Email",
    "LinkedIn",
    "Status",
    "Sent by",
    "Link",
    "Receiver responded?",
    "Sequence",
    "First interacted",
    "Last interacted",
] + [f"Follow-up {i}" for i in range(1, OUTREACH_FOLLOWUPS + 1)]

UNSENT = (
    "DRAFT",
    "SCHEDULED",
    "FAILED",
)  # Status of a row written for /outreach drafts not sent yet


def template_kind(cell: str) -> str:
    """The Kind column, forgiving about case, spaces and hyphens ("Follow up 2" -> "follow-up 2")."""
    k = (cell or "").strip().lower().replace(" ", "").replace("-", "").replace("_", "")
    if k.startswith("followup"):
        return f"follow-up {k[8:]}" if k[8:] in ("1", "2", "3") else "follow-up"
    if k in ("fresh", "freshthread", "new", "newthread"):
        return "fresh"
    return "backdoor" if k.startswith("backdoor") else "first"


class SheetTabs:
    def __init__(
        self,
        service,
        spreadsheet_id: str,
        qa_tab: str = "Questions and Answer",
        prompt_tab: str = "Prompt",
        history_tab: str = "Prompt History",
        ttl: int = 300,
        templates_tab: str = "Email Templates",
        outreach_tab: str = "Cold Outreach",
        conn=None,
        subjects_tab: str = "Subjects",
    ):
        self.api = service.spreadsheets()
        self.sid = spreadsheet_id
        self.qa_tab, self.prompt_tab, self.history_tab = qa_tab, prompt_tab, history_tab
        self.templates_tab, self.outreach_tab = templates_tab, outreach_tab
        self.subjects_tab = subjects_tab
        self.ttl = ttl
        self._cache: dict[str, tuple[float, list]] = {}
        self.conn = conn  # with it, failed writes wait in sheet_outbox instead of being lost

    @staticmethod
    def _a1(tab: str, rng: str) -> str:
        return f"'{tab.replace(chr(39), chr(39) * 2)}'!{rng}"

    def _titles(self) -> set[str]:
        return set(self._sheet_ids())

    def _sheet_ids(self) -> dict[str, int]:
        meta = self.api.get(spreadsheetId=self.sid, fields="sheets.properties").execute()
        return {s["properties"]["title"]: s["properties"]["sheetId"] for s in meta["sheets"]}

    def _read(self, tab: str, rng: str = "A:D") -> list[list[str]]:
        hit = self._cache.get(tab)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        try:
            values = (
                self.api.values()
                .get(spreadsheetId=self.sid, range=self._a1(tab, rng))
                .execute(num_retries=SHEET_RETRIES)
                .get("values", [])
            )
        # Sheets timed out or is down: the last copy read beats failing the caller
        except Exception as e:
            if not hit:
                raise
            log.warning(
                "couldn't read the %s tab (%s); using the copy from %d min ago",
                tab,
                e,
                (time.time() - hit[0]) // 60,
            )
            return hit[1]
        self._cache[tab] = (time.time(), values)
        return values

    def _append(self, tab: str, row: list[str]) -> None:
        self.api.values().append(
            spreadsheetId=self.sid,
            range=self._a1(tab, "A1"),
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": [row]},
        ).execute(num_retries=SHEET_RETRIES)
        self._cache.pop(tab, None)

    def _add_tab(self, tab: str, rows: list[list[str]]) -> None:
        self.api.batchUpdate(
            spreadsheetId=self.sid,
            body={"requests": [{"addSheet": {"properties": {"title": tab}}}]},
        ).execute()
        self.api.values().update(
            spreadsheetId=self.sid,
            range=self._a1(tab, "A1"),
            valueInputOption="RAW",
            body={"values": rows},
        ).execute()
        self._cache.pop(tab, None)

    # -- Questions and Answer --------------------------------------------------

    # -- writes that wait for Sheets when it's down ------------------------------
    # add_qa, set_prompt and add_history go through _write: a write that fails is kept in sheet_outbox
    # and pushed, in order, by flush() (run after every email check). While any wait, new ones queue
    # behind them, so the order in the sheet stays the order they happened. Reads see queued writes.

    def _queued(self, op: str | None = None) -> list[tuple[int, str, list]]:
        if self.conn is None:
            return []
        sql = (
            "SELECT id, op, args FROM sheet_outbox"
            + (" WHERE op = ?" if op else "")
            + " ORDER BY id"
        )
        return [(r[0], r[1], json.loads(r[2])) for r in self.conn.execute(sql, (op,) if op else ())]

    def _enqueue(self, op: str, args: list, error: str) -> None:
        from .timeutil import now_utc

        self.conn.execute(
            "INSERT INTO sheet_outbox(op, args, created_at, last_error) VALUES(?, ?, ?, ?)",
            (op, json.dumps(args), now_utc(), error[:300]),
        )

    def _write(self, op: str, *args) -> None:
        if self.conn is not None and self._queued():
            self._enqueue(op, list(args), "queued behind earlier writes")
            self.flush()
            return
        try:
            getattr(self, "_" + op)(*args)
        except Exception as e:
            if self.conn is None:
                raise
            log.warning(
                "couldn't write to the sheet (%s: %s); queued %s to push when Sheets is back",
                type(e).__name__,
                e,
                op,
            )
            self._enqueue(op, list(args), f"{type(e).__name__}: {e}")

    def pending(self) -> int:
        """Writes waiting for Sheets."""
        return len(self._queued())

    def flush(self) -> int:
        """Push the waiting writes, oldest first, stopping at the first that still fails. Returns how many went."""
        done = 0
        for wid, op, args in self._queued():
            try:
                getattr(self, "_" + op)(*args)
            except Exception as e:
                self.conn.execute(
                    "UPDATE sheet_outbox SET tries = tries + 1, last_error = ? WHERE id = ?",
                    (f"{type(e).__name__}: {e}"[:300], wid),
                )
                break
            self.conn.execute("DELETE FROM sheet_outbox WHERE id = ?", (wid,))
            done += 1
        if done:
            log.info("pushed %d queued write%s to the sheet", done, "" if done == 1 else "s")
        return done

    def qa(self) -> list[tuple[str, str]]:
        """(question, answer) rows, header skipped, plus rows still waiting to be written."""
        rows = self._read(self.qa_tab, "A:B")
        out = [
            (r[0].strip(), r[1].strip())
            for r in rows[1:]
            if len(r) >= 2 and r[0].strip() and r[1].strip()
        ]
        return out + [(q, a) for _, _, (q, a) in self._queued("add_qa")]

    def references(self, tab: str = "References") -> list[str]:
        """One text per person: the Combined cell (column B), else the name in A. Header skipped; [] with no tab."""
        try:
            rows = self._read(tab, "A:B")
        except Exception as e:
            if "Unable to parse range" in str(e):  # the tab doesn't exist
                return []
            raise
        return [
            (r[1] if len(r) > 1 and r[1].strip() else r[0]).strip()
            for r in rows[1:]
            if any(c.strip() for c in r)
        ]

    def add_qa(self, question: str, answer: str) -> None:
        self._write("add_qa", question, answer)

    def _add_qa(self, question: str, answer: str) -> None:
        self._append(self.qa_tab, [question, answer])

    # -- Prompt ----------------------------------------------------------------

    def prompt(self, default: str) -> str:
        """The prompt in A2, creating the tab with `default` the first time. A prompt still waiting to
        be written wins: it's the newest."""
        if waiting := self._queued("set_prompt"):
            return waiting[-1][2][0]
        if self.prompt_tab not in self._titles():
            self._add_tab(self.prompt_tab, [[PROMPT_NOTE], [default]])
            return default
        rows = self._read(self.prompt_tab, "A1:A2")
        text = rows[1][0].strip() if len(rows) > 1 and rows[1] else ""
        return text or default

    def set_prompt(self, text: str) -> None:
        self._write("set_prompt", text)

    def _set_prompt(self, text: str) -> None:
        self.api.values().update(
            spreadsheetId=self.sid,
            range=self._a1(self.prompt_tab, "A2"),
            valueInputOption="RAW",
            body={"values": [[text]]},
        ).execute(num_retries=SHEET_RETRIES)
        self._cache.pop(self.prompt_tab, None)

    def add_history(self, date: str, by: str, reason: str, text: str) -> None:
        self._write("add_history", date, by, reason, text)

    def _add_history(self, date: str, by: str, reason: str, text: str) -> None:
        if self.history_tab not in self._titles():
            self._add_tab(self.history_tab, [HISTORY_HEADER])
        self._append(self.history_tab, [date, by, reason, text])

    # -- Email Templates and Cold Outreach -------------------------------------

    def templates(self) -> list[dict]:
        """{name, kind, subject, body} rows, header skipped, creating the tab (with an example) the first time."""
        if self.templates_tab not in self._cache and self.templates_tab not in self._titles():
            self._add_tab(self.templates_tab, [TEMPLATES_HEADER, TEMPLATE_EXAMPLE])
        rows = self._read(self.templates_tab, "A:D")
        out = []
        for r in rows[1:]:
            r = [*r, "", "", "", ""][:4]
            if not r[0].strip() or not (r[2].strip() or r[3].strip()):
                continue
            kind = template_kind(r[1])
            out.append({"name": r[0].strip(), "kind": kind, "subject": r[2].strip(), "body": r[3]})
        return out

    def add_template_rows(self, rows: list[list[str]]) -> None:
        for row in rows:
            self._append(self.templates_tab, row)
        self._cache.pop(self.templates_tab, None)

    def subjects(self) -> list[str]:
        """The Subjects tab's subjects, in sheet order, creating the tab (with SUBJECT_SEEDS) the first time."""
        if self.subjects_tab not in self._cache and self.subjects_tab not in self._titles():
            self._add_tab(self.subjects_tab, [SUBJECTS_HEADER, *([s] for s in SUBJECT_SEEDS)])
        seen, out = set(), []
        for r in self._read(self.subjects_tab, "A:A")[1:]:
            subject = (r[0] if r else "").strip()
            if subject and subject.lower() not in seen:
                seen.add(subject.lower())
                out.append(subject)
        return out

    def put_subject_stats(self, stats: dict[str, dict]) -> None:
        """Sent | Responded | Response rate (B-D) beside each subject, by its text, read fresh like the templates'."""
        if self.subjects_tab not in self._titles():
            return
        col = (
            self.api.values()
            .get(spreadsheetId=self.sid, range=self._a1(self.subjects_tab, "A:A"))
            .execute()
            .get("values", [])
        )
        rows = [SUBJECTS_HEADER[1:]]
        for r in col[1:]:
            subject = (r[0] if r else "").strip()
            st = stats.get(subject.lower()) if subject else None
            if not subject:
                rows.append(["", "", ""])
            elif not st:
                rows.append([0, 0, ""])
            else:
                rows.append(
                    [
                        st["sent"],
                        st["responded"],
                        f"{round(100 * st['responded'] / st['sent'])}%" if st["sent"] else "",
                    ]
                )
        self.api.values().update(
            spreadsheetId=self.sid,
            range=self._a1(self.subjects_tab, f"B1:D{len(rows)}"),
            valueInputOption="USER_ENTERED",
            body={"values": rows},
        ).execute()

    def put_leads(self, rows: list[list], tab: str = "Leads") -> None:
        """The startup leads (jobsearch/leads), read-only: the whole tab is rewritten each run.
        rows[0] is the header."""
        if tab not in self._titles():
            self._add_tab(tab, rows[:1])
        self.api.values().clear(spreadsheetId=self.sid, range=self._a1(tab, "A:Z")).execute(
            num_retries=SHEET_RETRIES
        )
        self.api.values().update(
            spreadsheetId=self.sid,
            range=self._a1(tab, "A1"),
            valueInputOption="USER_ENTERED",
            body={"values": rows},
        ).execute(num_retries=SHEET_RETRIES)
        self._cache.pop(tab, None)

    def outreach_companies(self) -> dict[str, str]:
        """Email -> Company as typed in the Cold Outreach tab (the user's fixes win over guesses)."""
        if self.outreach_tab not in self._titles():
            return {}
        rows = (
            self.api.values()
            .get(spreadsheetId=self.sid, range=self._a1(self.outreach_tab, "A:B"))
            .execute()
            .get("values", [])
        )
        return {
            r[1].strip().lower(): r[0].strip()
            for r in rows[1:]
            if len(r) > 1 and r[0].strip() and r[1].strip()
        }

    def put_template_stats(self, stats: dict[str, dict]) -> None:
        """The A/B counts (sent_emails.template_stats) in columns E-I of each Email Templates row, by
        Name. The Name column is read fresh, so rows you add, move or rename line up."""
        if self.templates_tab not in self._titles():
            return
        names = (
            self.api.values()
            .get(spreadsheetId=self.sid, range=self._a1(self.templates_tab, "A:A"))
            .execute()
            .get("values", [])
        )
        if BACKDOOR_TEMPLATE in stats and not any(
            r and r[0].strip() == BACKDOOR_TEMPLATE for r in names
        ):
            # its own row, so its counts sit beside yours
            self._append(self.templates_tab, BACKDOOR_ROW)
            names = [*names, [BACKDOOR_TEMPLATE]]
        rows = [STATS_HEADER]
        for r in names[1:]:
            st = stats.get(r[0].strip()) if r and r[0].strip() else None
            if not st:
                rows.append([0, 0, 0, 0, ""] if r and r[0].strip() else [""] * 5)
                continue
            rate = f"{round(100 * st['responded'] / st['sent'])}%" if st["sent"] else ""
            rows.append([st["sent"], st["companies"], st["responded"], st["ghosted"], rate])
        self.api.values().update(
            spreadsheetId=self.sid,
            range=self._a1(self.templates_tab, f"E1:I{len(rows)}"),
            valueInputOption="USER_ENTERED",
            body={"values": rows},
        ).execute()

    def outreach_layout_changed(self) -> bool:
        """Whether the Cold Outreach tab has an older header; if so it's cleared to the new header,
        and the caller writes every row again."""
        if self.outreach_tab not in self._titles():
            return False
        rng = self._a1(self.outreach_tab, "1:1")
        header = (
            self.api.values().get(spreadsheetId=self.sid, range=rng).execute().get("values") or [[]]
        )[0]
        if header == OUTREACH_HEADER:
            return False
        self.api.values().clear(
            spreadsheetId=self.sid, range=self._a1(self.outreach_tab, "A:ZZ"), body={}
        ).execute()
        self.api.values().update(
            spreadsheetId=self.sid,
            range=self._a1(self.outreach_tab, "A1"),
            valueInputOption="RAW",
            body={"values": [OUTREACH_HEADER]},
        ).execute()
        return True

    def put_outreach(self, address: str, cells: list, linkedin: str | None = None) -> None:
        """Write the Cold Outreach row for `address` (the Email column) as CellData (see
        sent_emails.outreach_row): over its row if there is one, else over the row of the `linkedin`
        profile (the LinkedIn column: a person messaged there first), else appended. The tab is made
        the first time.

        Cell writes rather than values, so the times are real date-times and the links are links.
        The Email column is read fresh each time, so rows you sort or move are still found."""
        ids = self._sheet_ids()
        if self.outreach_tab not in ids:
            self._add_tab(self.outreach_tab, [OUTREACH_HEADER])
            ids = self._sheet_ids()
        col = (
            self.api.values()
            .get(spreadsheetId=self.sid, range=self._a1(self.outreach_tab, "B:C"))
            .execute()
        )
        rows = col.get("values", [])
        cell = lambda r, j: r[j].strip().lower() if len(r) > j else ""
        found = next(
            (i for i, r in enumerate(rows) if i and address and cell(r, 0) == address), None
        )
        if found is None and linkedin:  # the LinkedIn column holds a link's text, the profile URL
            key = linkedin.strip().lower()
            found = next(
                (i for i, r in enumerate(rows) if i and not cell(r, 0) and key in cell(r, 1)),
                None,
            )
        fields = "userEnteredValue,userEnteredFormat.numberFormat,textFormatRuns"
        sheet = ids[self.outreach_tab]
        if found is None:
            req = {"appendCells": {"sheetId": sheet, "rows": [{"values": cells}], "fields": fields}}
        else:
            req = {
                "updateCells": {
                    "start": {"sheetId": sheet, "rowIndex": found, "columnIndex": 0},
                    "rows": [{"values": cells}],
                    "fields": fields,
                }
            }
        self.api.batchUpdate(spreadsheetId=self.sid, body={"requests": [req]}).execute()

    def drop_unsent_outreach(self, address: str, linkedin: str | None = None) -> None:
        """Delete the not-yet-sent rows (Status in UNSENT) for `address`, or, with no address, for
        the `linkedin` profile. A row that turned into a sent one (Status SENT) is kept."""
        ids = self._sheet_ids()
        if self.outreach_tab not in ids:
            return
        rows = (
            self.api.values()
            .get(spreadsheetId=self.sid, range=self._a1(self.outreach_tab, "B:D"))
            .execute()
            .get("values", [])
        )
        cell = lambda r, j: r[j].strip().lower() if len(r) > j else ""
        key = (linkedin or "").strip().lower()
        hits = [
            i
            for i, r in enumerate(rows)
            if i
            and cell(r, 2).upper() in UNSENT
            and (
                cell(r, 0) == address if address else (not cell(r, 0) and key and key in cell(r, 1))
            )
        ]
        sheet = ids[self.outreach_tab]
        reqs = [  # bottom up, so the indexes stay right
            {
                "deleteDimension": {
                    "range": {
                        "sheetId": sheet,
                        "dimension": "ROWS",
                        "startIndex": i,
                        "endIndex": i + 1,
                    }
                }
            }
            for i in reversed(hits)
        ]
        if reqs:
            self.api.batchUpdate(spreadsheetId=self.sid, body={"requests": reqs}).execute()
