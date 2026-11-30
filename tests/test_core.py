import pytest

from jobsearch import db, status
from jobsearch.config import DEFAULT_COLUMNS
from jobsearch.email_classifier import Email, classify, company_from_sender, evidence_ok
from jobsearch.matcher import best_match, norm_company, shortlist
from jobsearch.sheets import col_letter, plan_columns
from jobsearch.timeutil import to_local
from jobsearch.tracker import apply_email, record_application
from jobsearch.urls import company_from_url, detect_ats, normalize_url


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


# -- urls ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        (
            "https://jobs.lever.co/acme/1234-abcd/apply?lever-source=LinkedIn",
            "https://jobs.lever.co/acme/1234-abcd",
        ),
        ("https://jobs.lever.co/acme/1234-abcd/thanks", "https://jobs.lever.co/acme/1234-abcd"),
        (
            "https://boards.greenhouse.io/acme/jobs/555?gh_src=x#app",
            "https://boards.greenhouse.io/acme/jobs/555",
        ),
        (
            "https://acme.com/careers?gh_jid=555&utm_source=li",
            "https://acme.com/careers?gh_jid=555",
        ),
        (
            "https://jobs.ashbyhq.com/Acme/uuid-1/application",
            "https://jobs.ashbyhq.com/Acme/uuid-1",
        ),
        (
            "https://www.linkedin.com/jobs/view/senior-engineer-at-acme-4012345678/?trk=x",
            "https://linkedin.com/jobs/view/4012345678",
        ),
        (
            "https://www.linkedin.com/jobs/search/?currentJobId=4012345678&keywords=voice",
            "https://linkedin.com/jobs/view/4012345678",
        ),
    ],
)
def test_normalize_url(raw, expected):
    assert normalize_url(raw) == expected


def test_company_and_ats_from_url():
    assert company_from_url("https://jobs.lever.co/soundwave/abc") == "Soundwave"
    assert company_from_url("https://boards.greenhouse.io/eleven-labs/jobs/1") == "Eleven Labs"
    assert (
        company_from_url("https://boards.greenhouse.io/embed/job_app?for=retell&token=9")
        == "Retell"
    )
    assert company_from_url("https://apply.workable.com/vapi/j/ABC/") == "Vapi"
    assert detect_ats("https://job-boards.greenhouse.io/x/jobs/1") == "greenhouse"
    assert detect_ats("https://example.com/careers") is None


# -- status -------------------------------------------------------------------


def test_status_only_moves_forward():
    assert status.advance("Applied", status.CONFIRMED) == status.CONFIRMED
    assert status.advance("Interview", status.CONFIRMED) is None
    assert status.advance("Interview", status.REJECTED) == status.REJECTED
    assert status.advance("Rejected", status.CONFIRMED) is None
    assert status.advance("Rejected", status.INTERVIEW) == status.INTERVIEW
    assert status.advance("ghosted?", status.CONFIRMED) == status.CONFIRMED
    assert status.advance("applied", status.APPLIED) is None
    assert status.normalize("FILLED") == status.APPLIED


# -- matcher ------------------------------------------------------------------


def test_matcher_fuzzy_company_and_role_tiebreak():
    apps = [
        {
            "id": "1",
            "company": "Soundwave Inc.",
            "role": "Backend Engineer",
            "status": "Applied",
            "applied_at": "2026-10-01",
        },
        {
            "id": "2",
            "company": "Soundwave",
            "role": "Voice AI Engineer",
            "status": "Applied",
            "applied_at": "2026-10-02",
        },
        {
            "id": "3",
            "company": "Retell AI",
            "role": "SWE",
            "status": "Applied",
            "applied_at": "2026-10-03",
        },
    ]
    assert best_match("Soundwave Hiring Team", "Voice AI Engineer", apps)["id"] == "2"
    assert best_match("Retell", None, apps)["id"] == "3"
    assert best_match(None, None, apps, sender_domain="retellai.com") is None
    assert best_match(None, None, apps, sender_domain="soundwave.com")["id"] in {"1", "2"}
    assert best_match("Totally Different Co", None, apps) is None
    assert norm_company("Acme Labs, Inc.") == "acme"


# -- classifier rules -----------------------------------------------------------


def _email(sender, subject, body="", auth=None):
    """`auth`: the Authentication-Results header; by default Gmail's dmarc=pass for the From domain."""
    if auth is None:
        auth = f"mx.google.com; dmarc=pass (p=REJECT) header.from={sender.rpartition('@')[2].strip('>')}"
    return Email("g1", sender, subject, body, "2026-10-20T10:00:00+00:00", auth)


# -- tracker --------------------------------------------------------------------


def test_record_application_is_idempotent(conn):
    a, created = record_application(conn, "https://jobs.lever.co/acme/123/apply", role="SWE")
    b, created2 = record_application(conn, "https://jobs.lever.co/acme/123?lever-source=x")
    assert created and not created2 and a["id"] == b["id"]
    assert a["company"] == "Acme" and a["status"] == "Applied" and a["last_updated"]


def test_email_updates_status_and_creates_rows(conn):
    app, _ = record_application(
        conn, "https://jobs.ashbyhq.com/soundwave/x", role="Voice AI Engineer"
    )
    conn.execute("UPDATE applications SET dirty = 0, last_updated = '2000-01-01T00:00:00+00:00'")

    out = apply_email(
        conn,
        "m1",
        "interview",
        "Soundwave",
        None,
        "x",
        "Interview",
        "2026-10-20T00:00:00+00:00",
        app_id=app["id"],
    )
    assert out.changed and out.app["status"] == "Interview" and out.app["dirty"] == 1
    assert out.app["last_updated"] > "2000"

    again = apply_email(
        conn,
        "m2",
        "confirmation",
        "Soundwave",
        None,
        "x",
        "Thanks",
        "2026-10-21T00:00:00+00:00",
        app_id=app["id"],
    )
    assert not again.changed and again.app["status"] == "Interview"

    new = apply_email(
        conn, "m3", "confirmation", "Cartesia", "SWE", "x", "Thanks", "2026-10-21T00:00:00+00:00"
    )
    assert new.created and new.app["source"] == "email" and new.app["status"] == "Confirmed"

    lost = apply_email(
        conn, "m4", "rejection", "Nobody Corp", None, "x", "No", "2026-10-21T00:00:00+00:00"
    )
    assert lost.app is None and not lost.changed

    # All mail is read: an unmatched interview/assessment (job board, gig platform) is reported, never a new row.
    for kind in ("other", "outreach", "interview", "assessment", "offer"):
        none = apply_email(
            conn,
            f"m-{kind}",
            kind,
            "Acme AI",
            None,
            "x",
            "Interview Request",
            "2026-10-21T00:00:00+00:00",
        )
        assert none.app is None and not none.created


# -- sheets ---------------------------------------------------------------------


def test_plan_columns_maps_existing_and_appends_missing():
    header = ["Date", "Company", "Role", "Platform", "Status", "Link"]
    cmap = {**DEFAULT_COLUMNS, "applied_at": "Date", "job_url": "Link"}
    index, append = plan_columns(header, cmap)
    assert (index["applied_at"], index["platform"], index["job_url"]) == (0, 3, 5)
    assert append == ["Last Updated", "Tracker ID", "Easy Apply", "LinkedIn Post"] + [
        f"{k} {w}"
        for k in ("Confirmation", "Assessment", "Interview", "Offer", "Rejection")
        for w in ("Date", "Email")
    ]
    assert index["last_updated"] == 6 and index["tracker_id"] == 7

    index, append = plan_columns(header, {**cmap, "platform": None})
    assert "platform" not in index


def test_col_letter_and_local_time():
    assert [col_letter(i) for i in (0, 25, 26, 27)] == ["A", "Z", "AA", "AB"]
    assert to_local("2026-10-26T08:30:00+00:00", "Asia/Kolkata") == "2026-10-26 14:00 IST"
    assert to_local("2026-10-26T20:00:00+00:00", "Asia/Kolkata", date_only=True) == "2026-10-27"
    assert (
        to_local("2026-10-26T08:30:00+00:00", "Asia/Kolkata", date_format="%d-%b-%Y")
        == "26-Oct-2026 14:00 IST"
    )
    assert to_local("12 Oct", "Asia/Kolkata") == "12 Oct"


def test_ollama_falls_back_to_plain_json_on_old_server():
    import ollama

    from jobsearch.llm import OllamaLLM

    llm = OllamaLLM.__new__(OllamaLLM)
    llm.model, llm.schema_format, calls = "m", True, []

    def chat(system, prompt, fmt):
        calls.append(fmt)
        if isinstance(fmt, dict):
            raise ollama.ResponseError(
                "json: cannot unmarshal object into Go struct field ChatRequest.format", 400
            )
        return '{"category": "rejection", "company": "Acme", "role": ""}'

    llm._chat = chat
    assert llm.json("sys", "p", {"type": "object"})["company"] == "Acme"
    assert llm.json("sys", "p", {"type": "object"})["category"] == "rejection"
    assert calls == [{"type": "object"}, "json", "json"]  # schema tried once, then remembered


@pytest.mark.parametrize(
    "subject, company",
    [
        ("Thanks from Roadie!", "Roadie"),
        ("Thank you for applying to Swing Education", "Swing Education"),
        ("Keerthan , your application was sent to SWAKIO™", "SWAKIO"),
        ("Bicycle Health - Thanks for Your Application!", "Bicycle Health"),
        ("Thank you for applying at Luciq!", "Luciq"),
        ("Thank you for your application to Virtualitics, Inc.", "Virtualitics"),
        ("Thyme Care | Application Received", "Thyme Care"),
        ("MasteryPrep Application Received", "MasteryPrep"),
        ("Thank You For Your Application", None),
        ("Thank you for your job application with us!", None),
        ("Job Application Confirmation: Future Software Engineer", None),
        ("Thank You for Your Application to R1 for Software Engineer", "R1"),
    ],
)
def test_company_from_subject(subject, company):
    from jobsearch.email_classifier import company_from_subject

    assert company_from_subject(subject) == company


# -- LLM classification ------------------------------------------------------------

GREENHOUSE_CONFIRM = (
    "Thank you for your interest in Brightpath! Our team will review your application and will be in touch "
    "if your qualifications match our needs for the role. If you are not selected for this position, keep an "
    "eye on our jobs page as we're growing and adding openings. Best, The Brightpath Team"
)
APPS = [
    {
        "id": "JS-1",
        "company": "Brightpath",
        "role": "Backend Engineer",
        "status": "Applied",
        "applied_at": "2026-10-24",
    },
    {
        "id": "JS-2",
        "company": "Blue river health",
        "role": "Software Engineer",
        "status": "Applied",
        "applied_at": "2026-10-25",
    },
    {
        "id": "JS-3",
        "company": "Blue river health",
        "role": "Member of Technical Staff",
        "status": "Applied",
        "applied_at": "2026-10-26",
    },
    {
        "id": "JS-4",
        "company": "Cloudmesh",
        "role": "Backend Engineer (AI)",
        "status": "Applied",
        "applied_at": "2026-10-25",
    },
]


class FakeLLM:
    def __init__(self, answer, second_check="yes"):
        self.answer, self.second_check, self.prompts = answer, second_check, []

    def json(self, system, prompt, schema):
        if "answer" in schema["properties"]:  # the second check for strong categories
            return {"quote": "", "answer": self.second_check}
        self.prompts.append(prompt)
        return self.answer


def test_strong_category_needs_the_second_check():
    e = _email(
        "Brightpath <no-reply@us.greenhouse-mail.io>",
        "Update on your application",
        "Hi, we decided not to move forward. Thanks",
    )
    answer = {
        "category": "rejection",
        "company": "Brightpath",
        "role": "",
        "match": "JS-1",
        "evidence": "we decided not to move forward.",
    }
    assert classify(e, APPS, FakeLLM(answer)).category == "rejection"
    out = classify(e, APPS, FakeLLM(answer, second_check="no"))
    assert (out.category, out.app_id, out.by) == ("confirmation", "JS-1", "llm-downgraded")
    # A job alert read as an assessment, for no tracked application: other.
    alert = _email(
        '"hirist.tech" <info@hirist.tech>',
        "Data Analyst at Incanus - Apply Now",
        "Apply now. This involves a test.",
    )
    out = classify(
        alert,
        APPS,
        FakeLLM(
            {
                "category": "assessment",
                "company": "Incanus",
                "role": "",
                "match": "none",
                "evidence": "This involves a test.",
            },
            second_check="no",
        ),
    )
    assert (out.category, out.app_id) == ("other", None)


def test_rejection_needs_real_unconditional_evidence():
    e = _email(
        "Brightpath <no-reply@us.greenhouse-mail.io>",
        "Thank you for your application to Brightpath",
        GREENHOUSE_CONFIRM,
    )
    # The model is fooled by the template, but quotes the conditional sentence: downgraded to confirmation.
    llm = FakeLLM(
        {
            "category": "rejection",
            "company": "Brightpath",
            "role": "",
            "match": "JS-1",
            "evidence": "If you are not selected for this position, keep an eye on our jobs page",
        }
    )
    out = classify(e, APPS, llm)
    assert (out.category, out.app_id, out.by) == ("confirmation", "JS-1", "llm-downgraded")
    # Invented evidence: downgraded to other, so nothing changes.
    llm.answer = {
        **llm.answer,
        "evidence": "We have decided not to move forward with your application.",
    }
    assert classify(e, APPS, llm).category == "other"


def test_shortlist_is_shown_to_llm_and_unknown_ids_are_ignored():
    e = _email(
        "Blueriver <no-reply@ashbyhq.com>",
        "Thank you for applying to Blueriver Health",
        "Member of Technical Staff role.",
    )
    llm = FakeLLM(
        {
            "category": "confirmation",
            "company": "Blueriver Health",
            "role": "Member of Technical Staff",
            "match": "JS-3",
            "evidence": "",
        }
    )
    out = classify(e, APPS, llm)
    assert out.app_id == "JS-3"
    assert (
        "JS-2: Blue river health, Software Engineer" in llm.prompts[0]
        and "JS-4" not in llm.prompts[0]
    )
    llm.answer = {**llm.answer, "match": "JS-999"}  # hallucinated id
    assert classify(e, APPS, llm).app_id in (None, "JS-2", "JS-3")  # never JS-999


def test_outreach_and_platform_company_names():
    e = _email(
        "Priya <priya@talentco.example>",
        "Interview Request: AI Research Engineer at Acme AI",
        "You have been shortlisted by the hiring manager at Acme AI for the role of AI Research Engineer.",
    )
    out = classify(
        e,
        APPS,
        FakeLLM(
            {
                "category": "outreach",
                "company": "Acme AI",
                "role": "AI Research Engineer",
                "match": "none",
                "evidence": "You have been shortlisted by the hiring manager",
            }
        ),
    )
    assert (out.category, out.app_id) == ("outreach", None)

    paper = _email("Rippling <no-reply@ats.rippling.com>", "Thank you for applying to Paper")
    out = classify(
        paper,
        APPS,
        FakeLLM(
            {
                "category": "confirmation",
                "company": "Rippling",
                "role": "",
                "match": "none",
                "evidence": "",
            }
        ),
    )
    assert out.company == "Paper"  # platform name replaced by the subject's company


def test_linkedin_sent_rule_skips_llm():
    e = _email(
        "LinkedIn <jobs-noreply@linkedin.com>", "Keerthan , your application was sent to Cloudmesh"
    )

    class NoLLM:
        def json(self, *a):
            raise AssertionError("LLM should not be called")

    out = classify(e, APPS, NoLLM())
    assert (out.category, out.company, out.app_id, out.by) == (
        "confirmation",
        "Cloudmesh",
        "JS-4",
        "linkedin-rule",
    )


def test_linkedin_rejection_template_rule_skips_llm():
    """LinkedIn rejections only say so in the link URLs (the LLM read them as other/confirmation)."""

    class NoLLM:
        def json(self, *a):
            raise AssertionError("LLM should not be called")

    url = "https://www.linkedin.com/help/?lipi=urn%3Ali%3Apage%3Aemail_email_jobs_application_rejected_01%3BA2k"
    e = _email(
        "LinkedIn <jobs-noreply@linkedin.com>",
        "Your application to Backend Engineer (AI) at Cloudmesh",
        f"Your update from Cloudmesh\n----------------------------------------\nUnsubscribe: {url}",
    )
    out = classify(e, APPS, NoLLM())
    assert (out.category, out.company, out.role, out.app_id, out.by) == (
        "rejection",
        "Cloudmesh",
        "Backend Engineer (AI)",
        "JS-4",
        "linkedin-rule",
    )
    assert out.evidence == "Your update from Cloudmesh"

    # A role with " at " in it and a ™ company; untracked, so no row.
    e = _email(
        "LinkedIn <jobs-noreply@linkedin.com>",
        "Your application to Engineer at Scale | Remote at Owen Thomas | B Corp™",
        f"Your update from Owen Thomas | B Corp™\n------\n{url}",
    )
    out = classify(e, APPS, NoLLM())
    assert (out.category, out.company, out.role, out.app_id) == (
        "rejection",
        "Owen Thomas | B Corp",
        "Engineer at Scale | Remote",
        None,
    )

    # Same subject without the template (e.g. "viewed") still goes to the LLM.
    e = _email(
        "LinkedIn <jobs-noreply@linkedin.com>",
        "Your application to Backend Engineer (AI) at Cloudmesh",
        "Your update from Cloudmesh",
    )
    llm = FakeLLM(
        {"category": "other", "company": "Cloudmesh", "role": "", "match": "none", "evidence": ""}
    )
    assert classify(e, APPS, llm).by == "llm"


def test_sender_company_and_evidence_check():
    assert (
        company_from_sender(_email("Acme Recruiting <no-reply@us.greenhouse-mail.io>", "x"))
        == "Acme"
    )
    assert company_from_sender(_email("Rippling <no-reply@ats.rippling.com>", "x")) is None
    assert company_from_sender(_email("LinkedIn <jobs-noreply@linkedin.com>", "x")) is None
    e = _email("a@b.com", "Hi", "We would love to schedule an interview with you next week.")
    assert evidence_ok("we would love to schedule an  interview", e)
    assert not evidence_ok("short", e)
    assert [a["id"] for a in shortlist("Thanks for applying to Cloudmesh!", APPS)] == ["JS-4"]


def test_match_to_a_company_not_in_the_email_is_rejected():
    apps = APPS + [
        {
            "id": "JS-5",
            "company": "stedi",
            "role": "Software Engineer",
            "status": "Applied",
            "applied_at": "x",
        },
        {
            "id": "JS-6",
            "company": "voxly",
            "role": "Software Engineer",
            "status": "Applied",
            "applied_at": "x",
        },
    ]
    e = _email(
        "Voxly <no-reply@ashbyhq.com>",
        "Thank you for applying to Voxly",
        "We got your application.",
    )
    out = classify(
        e,
        apps,
        FakeLLM(
            {
                "category": "confirmation",
                "company": "Voxly",
                "role": "",
                "match": "JS-5",
                "evidence": "",
            }
        ),
    )
    assert out.app_id == "JS-6"  # the wrong pick (stedi) is dropped; the fallback finds voxly


ASHBY_REJECTION = (
    "Hi Alex, We wanted to thank you for taking the time to apply for the Backend Engineer role at Qix. "
    "We are so grateful that you would consider us for your next workplace.\n\nOur recruiting team carefully reviewed "
    "your background and experience and, unfortunately, we won’t be moving forward with your application at this time."
)


def test_evidence_may_join_or_trim_real_sentences():
    """Qix and Tensorly rejections were lost because Qwen joined two sentences from different spots,
    or dropped a few words, so the exact-substring check called the evidence invented."""
    qix = _email(
        "Qix Hiring Team <no-reply@ashbyhq.com>", "An update on your application", ASHBY_REJECTION
    )
    assert evidence_ok(
        "We are so grateful that you would consider us for your next workplace. "
        "Unfortunately, we won’t be moving forward with your application at this time.",
        qix,
    )
    tensorly = _email(
        "Tensorly Recruiting <no-reply@appreview.gem.com>",
        "Thank you for your interest",
        "Thank you for taking the time to apply. We have reviewed your information and have decided not "
        "to move forward with your application at this time.",
    )
    assert evidence_ok(
        "We have decided not to move forward with your application at this time", tensorly
    )
    # Still refused: a sentence the email doesn't have.
    assert not evidence_ok(
        "We have decided not to move forward with your application.",
        _email("a@b.com", "x", GREENHOUSE_CONFIRM),
    )
    assert not evidence_ok("We are so grateful. We have decided to offer you the job.", qix)


def test_the_role_picks_between_rows_of_one_company():
    """Ledgerline's Sr. Software Engineer rejection went to the Sr AI Engineer row (already rejected)."""
    apps = [
        {
            "id": "JS-A",
            "company": "Ledgerline",
            "role": "Sr AI Engineer - Product",
            "status": "Rejected",
            "applied_at": "2026-11-02",
        },
        {
            "id": "JS-B",
            "company": "Ledgerline",
            "role": "Sr. Software Engineer",
            "status": "Applied",
            "applied_at": "2026-11-12",
        },
    ]
    body = "After careful consideration, we’ve decided to move forward with other candidates for the Sr. Software Engineer position."
    e = _email(
        "Ledgerline Hiring Team <no-reply@ashbyhq.com>",
        "Update on Your Application for the Sr. Software Engineer role",
        body,
    )
    out = classify(
        e,
        apps,
        FakeLLM(
            {
                "category": "rejection",
                "company": "Ledgerline",
                "role": "",
                "match": "JS-A",
                "evidence": "we’ve decided to move forward with other candidates",
            }
        ),
    )
    assert (out.category, out.app_id) == ("rejection", "JS-B")
    # No role in the email: the model's pick stays.
    e = _email(
        "Ledgerline Hiring Team <no-reply@ashbyhq.com>",
        "Thanks for applying to Ledgerline",
        "We got it.",
    )
    out = classify(
        e,
        apps,
        FakeLLM(
            {
                "category": "confirmation",
                "company": "Ledgerline",
                "role": "",
                "match": "JS-A",
                "evidence": "",
            }
        ),
    )
    assert out.app_id == "JS-A"


def test_an_ats_domain_is_not_a_company():
    """Campusly's and an unnamed "Talent Team" confirmation (both from ashbyhq.com) went to the row
    for Ashby the company: ashbyhq -> "ashby" after the suffix strip."""
    apps = APPS + [
        {
            "id": "JS-ASH",
            "company": "Ashby",
            "role": "QA Engineer",
            "status": "Rejected",
            "applied_at": "x",
        },
        {
            "id": "JS-HS",
            "company": "Campusly",
            "role": "Senior Software Engineer - AI Data (USA)",
            "status": "Applied",
            "applied_at": "x",
        },
    ]
    assert best_match(None, None, apps, sender_domain="ashbyhq.com") is None
    e = _email(
        "Talent Team <no-reply@ashbyhq.com>",
        "We’ve Received Your Application",
        "We're glad to have received your application.",
    )
    out = classify(
        e,
        apps,
        FakeLLM(
            {
                "category": "confirmation",
                "company": "",
                "role": "",
                "match": "JS-ASH",
                "evidence": "",
            }
        ),
    )
    assert out.app_id is None
    e = _email(
        "Campusly Recruiting Team <no-reply@ashbyhq.com>",
        "Thank you for applying to Campusly | Senior Software Engineer - AI Data (USA)",
        "We have received your application.",
    )
    out = classify(
        e,
        apps,
        FakeLLM(
            {
                "category": "confirmation",
                "company": "Campusly",
                "role": "",
                "match": "JS-ASH",
                "evidence": "",
            }
        ),
    )
    assert out.app_id == "JS-HS"


def test_workable_confirmation_rule_skips_llm():
    """Qwen read 5 of Workable's "Thanks for applying to X" copies of the application as other."""

    class NoLLM:
        def json(self, *a):
            raise AssertionError("LLM should not be called")

    body = (
        "Cloudmesh\n------\nYour application for the Backend Engineer (AI) job was submitted successfully. "
        "Here's a copy of your application data for safekeeping.\n** DETAILS ** Answers ... we decided ..."
    )
    e = _email(
        "Workable <noreply@candidates.workablemail.com>", "Thanks for applying to Cloudmesh", body
    )
    out = classify(e, APPS, NoLLM())
    assert (out.category, out.company, out.role, out.app_id, out.by) == (
        "confirmation",
        "Cloudmesh",
        "Backend Engineer (AI)",
        "JS-4",
        "workable-rule",
    )


def test_himalayas_match_digest_skips_llm():
    """A "You've got new matches on Himalayas" timed Qwen out 43 times and held back the Gmail cursor."""

    class NoLLM:
        def json(self, *a):
            raise AssertionError("LLM should not be called")

    for subject in ("You've got new matches on Himalayas ⛰️", "86 remote jobs match your profile"):
        out = classify(
            _email("Himalayas <hi@himalayas.app>", subject, "Backend Engineer at Acme ... " * 500),
            APPS,
            NoLLM(),
        )
        assert (out.category, out.company, out.app_id, out.by) == (
            "other",
            None,
            None,
            "himalayas-rule",
        )


def test_himalayas_other_emails_still_go_to_llm():
    class Other:
        called = False

        def json(self, *a):
            Other.called = True
            return {"category": "other"}

    classify(
        _email("Himalayas <hi@himalayas.app>", "Did you hear back from Tilda Research?"),
        APPS,
        Other(),
    )
    assert Other.called


def test_digest_one_line_per_change_with_links():
    from jobsearch.digest import Event, slack_messages, text_lines

    events = [
        Event("confirmation", "Cloudmesh", "Backend Engineer (AI)", "a1"),
        Event("outreach", "Acme AI", "AI Research Engineer", "o1"),
        Event("outreach", "Acme AI", "AI Research Engineer", "o2"),
        Event("assessment", "Voxly", None, "s1"),
    ]
    [msg] = slack_messages(events)
    lines = msg.split("\n")
    assert lines[0].startswith(":inbox_tray: *Email sync* · 4 updates")
    assert (
        lines[1]
        == ":keyboard: *Assessment* · Voxly · <https://mail.google.com/mail/u/0/#all/s1|email>"
    )
    assert "Outreach* · Acme AI · AI Research Engineer (×2)" in lines[2] and "#all/o2" in lines[2]
    assert lines[3].startswith(":white_check_mark: *Confirmed* · Cloudmesh · Backend Engineer (AI)")
    assert len(lines) == 4
    assert text_lines(events)[0].startswith("Assessment")
    assert slack_messages([]) == []


def test_platforms_from_urls_and_email_senders(conn):
    from jobsearch.urls import ats_from_email_domain

    assert detect_ats("https://ats.rippling.com/en-GB/accelerant/jobs/bc2d") == "rippling"
    assert detect_ats("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/123") == "workday"
    assert ats_from_email_domain("us.greenhouse-mail.io") == "greenhouse"
    assert ats_from_email_domain("ats.rippling.com") == "rippling"
    assert ats_from_email_domain("app.bamboohr.com") == "bamboohr"
    assert ats_from_email_domain("linkedin.com") == "linkedin"
    assert ats_from_email_domain("retellai.com") is None
    app, _ = record_application(
        conn, "https://careers.acme.com/jobs/42", company="Acme", role="SWE"
    )
    assert app["ats"] == "careers"  # shown as "Careers Page"


def test_issue_log_auto_and_user(_issue_log):
    from jobsearch.issues import log_issue, parse_ref, read_issues

    e = _email(
        "Brightpath <no-reply@us.greenhouse-mail.io>",
        "Thank you for your application to Brightpath",
        GREENHOUSE_CONFIRM,
    )
    classify(
        e,
        APPS,
        FakeLLM(
            {
                "category": "rejection",
                "company": "Brightpath",
                "role": "",
                "match": "JS-1",
                "evidence": "If you are not selected for this position, keep an eye on our jobs page",
            }
        ),
    )
    [auto] = read_issues()
    assert (auto["area"], auto["kind"], auto["actual"], auto["expected"]) == (
        "tracking",
        "llm_conditional_rejection",
        "rejection",
        "confirmation",
    )
    assert auto["ref"] == {"gmail_id": "g1"} and auto["source"] == "auto"

    assert parse_ref("https://mail.google.com/mail/u/0/#all/1a15334a1a3bda94") == {
        "gmail_id": "1a15334a1a3bda94"
    }
    assert parse_ref("js-23150c") == {"tracker_id": "JS-23150C"}
    assert parse_ref("https://jobs.lever.co/x/1") == {"url": "https://jobs.lever.co/x/1"}
    log_issue(
        "applying",
        "user_report",
        source="user",
        note="cover letter question skipped",
        url="https://jobs.lever.co/x/1",
    )
    assert [i["area"] for i in read_issues()] == ["tracking", "applying"]
    assert [i["kind"] for i in read_issues("applying")] == ["user_report"]


def test_extension_version_changes_with_files(tmp_path, monkeypatch):
    from jobsearch import server

    monkeypatch.setattr(server, "EXTENSION_DIR", tmp_path)
    (tmp_path / "a.js").write_text("one")
    v1 = server.extension_version()
    assert server.extension_version() == v1
    (tmp_path / "a.js").write_text("two")
    assert server.extension_version() != v1


def test_outreach_extension_has_its_own_version(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from jobsearch import server

    jobs, outreach = tmp_path / "extension", tmp_path / "email-extension"
    jobs.mkdir(), outreach.mkdir()
    (jobs / "a.js").write_text("jobs")
    (outreach / "a.js").write_text("outreach")
    monkeypatch.setattr(server, "EXTENSION_DIR", jobs)
    monkeypatch.setattr(server, "EMAIL_EXTENSION_DIR", outreach)
    client = TestClient(server.create_app(service=None))
    v1 = client.get("/email-extension/version").json()["version"]
    assert (
        v1
        == server.extension_version(outreach)
        != client.get("/extension/version").json()["version"]
    )
    (outreach / "a.js").write_text("changed")
    assert client.get("/email-extension/version").json()["version"] != v1


def test_snapshots_older_than_a_week_are_deleted():
    import os
    import time
    from pathlib import Path

    from jobsearch import issues

    old = Path(issues.save_snapshot("JS-AAAAAA", "<html>old</html>"))
    new = Path(issues.save_snapshot("JS-BBBBBB", "<html>new</html>"))
    week_ago = time.time() - 8 * 86400
    os.utime(old, (week_ago, week_ago))
    assert issues.prune_snapshots() == 1
    assert not old.exists() and new.exists()


def test_review_only_takes_issues_since_last_review(tmp_path, monkeypatch):
    from jobsearch import issues, review

    monkeypatch.setattr(review, "CURSOR", tmp_path / "cursor")
    monkeypatch.setattr(review, "REVIEWS", tmp_path / "reviews")
    monkeypatch.setattr(review, "ROOT", tmp_path)
    issues.log_issue("capture", "user_report")
    prompt, n = review.prepare()
    assert n == 1 and "Don't edit any files" in prompt
    review.CURSOR.write_text("9999")  # reviewed "after" everything logged
    assert review.prepare() is None


def test_action_emails_go_in_thread_in_full():
    from jobsearch.digest import Event, slack_lines, thread_replies

    events = [
        Event("confirmation", "Cloudmesh", None, "a1", body="Thanks for applying"),
        Event(
            "assessment",
            "Voxly",
            None,
            "s1",
            sender="hiring@voxly.com",
            subject="Your Voxly test",
            body="Take the test within a week.",
        ),
    ]
    [reply] = thread_replies(events)
    assert "Your Voxly test" in reply and "within a week" in reply and "hiring@voxly.com" in reply
    assert "full text in thread" in slack_lines(events)[0]  # assessment sorts first
    long = thread_replies([Event("interview", "X", None, "i1", body="a" * 5000)])[0]
    assert len(long) < 3700 and "cut" in long


def test_rich_links_link_each_line_separately():
    from jobsearch.sheets import Links, rich_links

    cell = rich_links(Links([("Open email", "https://a"), ("Open email", "https://b")]))
    assert cell["userEnteredValue"]["stringValue"] == "Open email\nOpen email"
    runs = cell["textFormatRuns"]
    assert [(r["startIndex"], r["format"].get("link", {}).get("uri")) for r in runs] == [
        (0, "https://a"),
        (10, None),
        (11, "https://b"),
    ]
    assert (
        "textFormatRuns" not in rich_links(Links())
        and rich_links(Links())["userEnteredValue"]["stringValue"] == ""
    )


class FakeDecider:
    """Stands in for tev1:0.8b: likes the application whose company is in the email."""

    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def ask(self, state, questions):
        if self.fail:
            raise OSError("404: no /v1/systemone (Ollama too old)")
        crit = questions["app"]["criteria"]
        self.calls.append(list(crit))
        probs = {
            k: (0.9 if k != "none" and v.split(",")[0].lower() in state.lower() else 0.01)
            for k, v in crit.items()
        }
        return {
            "app": {
                "type": "choice",
                "choice": max(probs, key=probs.get),
                "probabilities": probs,
                "confidence": 0.5,
            }
        }


def test_decision_model_builds_the_shortlist_in_batches_and_falls_back_to_fuzzy():
    from jobsearch.matcher import decide_shortlist

    apps = [
        {"id": f"JS-{i}", "company": f"Company{i:02d}", "role": "Engineer"} for i in range(60)
    ] + [{"id": "JS-SM", "company": "Brightpath", "role": "Backend"}]
    d = FakeDecider()
    picked = decide_shortlist("Thanks for applying to Brightpath!", apps, d)
    assert [a["id"] for a in picked] == ["JS-SM"]
    # 25 + none per batch
    assert [len(c) for c in d.calls] == [26, 26, 12] and all(c[-1] == "none" for c in d.calls)

    e = _email(
        "Brightpath <no-reply@us.greenhouse-mail.io>",
        "Thank you for your application to Brightpath",
        GREENHOUSE_CONFIRM,
    )
    llm = FakeLLM(
        {
            "category": "confirmation",
            "company": "Brightpath",
            "role": "",
            "match": "JS-1",
            "evidence": "",
        }
    )
    assert (
        classify(e, APPS, llm, lambda t, a: decide_shortlist(t, a, FakeDecider())).app_id == "JS-1"
    )
    assert "JS-1: Brightpath" in llm.prompts[-1]
    # Model unreachable (old Ollama, not pulled): the fuzzy shortlist still finds it.
    assert (
        classify(e, APPS, llm, lambda t, a: decide_shortlist(t, a, FakeDecider(fail=True))).app_id
        == "JS-1"
    )


def test_llm_shortlist_asks_in_batches_and_ignores_unknown_ids():
    from jobsearch.matcher import llm_shortlist

    apps = [{"id": f"JS-{i}", "company": f"Company{i:02d}", "role": "Engineer"} for i in range(90)]

    class Lister:
        calls = 0

        def json(self, system, prompt, schema):
            self.calls += 1
            return {"ids": ["JS-41", "JS-41", "JS-999"] if "JS-41:" in prompt else []}

    llm = Lister()
    assert [a["id"] for a in llm_shortlist("Thanks for applying to Company41", apps, llm)] == [
        "JS-41"
    ]
    assert llm.calls == 5  # 20 at a time


def test_a_popup_log_corrects_the_company_an_earlier_log_saved(conn):
    url = "https://himalayas.app/companies/hivex/jobs/python-developer-1783009587"
    a, _ = record_application(conn, url, company="Himalayas", role="Python developer")
    b, created = record_application(
        conn, url, company="Hivex", role="Python developer", correct=True
    )
    assert (
        not created
        and b["id"] == a["id"]
        and b["company"] == "Hivex"
        and b["corrected"]
        and b["dirty"] == 1
    )
    # A detected (not typed) log never overwrites, and the same values change nothing.
    c, _ = record_application(conn, url, company="Himalayas")
    d, _ = record_application(conn, url, company="Hivex", correct=True)
    assert c["company"] == "Hivex" and not c["corrected"] and not d["corrected"]


def test_the_linkedin_post_is_kept_and_shown_in_the_sheet(conn):
    from jobsearch.sheets import cell_values

    url = "https://careers.newco.example/apply/7"
    a, _ = record_application(
        conn,
        url,
        company="NewCo",
        linkedin_url="https://in.linkedin.com/jobs/view/4012345678?trk=x",
    )
    assert a["linkedin_url"] == "https://www.linkedin.com/jobs/view/4012345678/"
    assert cell_values(a, "UTC")["linkedin_url"] == a["linkedin_url"]
    b, _ = record_application(
        conn, "https://other.example/job", linkedin_url="https://evil.example/jobs/view/1"
    )
    assert b["linkedin_url"] is None
    c, _ = record_application(conn, "https://www.linkedin.com/jobs/view/555/", easy_apply=True)
    assert c["linkedin_url"] == "https://www.linkedin.com/jobs/view/555/"
