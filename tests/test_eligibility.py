"""US-only signs in a job: flagged with the sentence that says so, never skipped."""

import json

import pytest

from jobsearch import db
from jobsearch.eligibility import check, holds_submit
from jobsearch.form_record import save_eligibility, save_job_text


# Sentences from job texts saved in job_texts.
@pytest.mark.parametrize(
    "text",
    [
        "Our partner is looking for a Founding Engineer based in the United States.",
        "Work Authorization This role is open to U.S. Citizens (USC) and Green Card holders (Permanent Residents) only.",
        "U.S. citizenship is required for this role.",
        "NET Web Developer (Fully Remote) Citizenship: U.S. citizens only.",
        "Work Authorization: Applicants must be legally authorized to work in the United States.",
        "What we're looking for US-based candidates only Approximately 1–2 years of experience.",
        "Candidates must have an active TS/SCI clearance, with the ability to maintain it.",
        "This is a remote contract role open to candidates based in the US or Canada.",
        "You must reside in the United States to be considered.",
    ],
)
def test_strong_signs(text):
    flag = check("About the job. " + text + " We build voice agents.")
    assert flag["level"] == "strong" and flag["source"] == "description"
    assert len(flag["quote"]) <= 202 and flag["quote"].strip()


@pytest.mark.parametrize(
    "text",
    [
        "Software Engineer Company: Legacybox Location: Remote (US).",
        "We are unable to sponsor or take over sponsorship of employment Visas in the U.S.",
        "Are you able to work US Eastern hours?",
        "Location: Remote (EST Working Hours), 6 month contract.",
    ],
)
def test_weak_signs(text):
    assert check(text)["level"] == "weak"


@pytest.mark.parametrize(
    "text",
    [
        # Lines every US job carries.
        "We consider applicants without regard to race, national origin, citizenship status or age.",
        "Flexe participates in E-Verify to confirm you are authorized to work in the U.S.",
        "The base salary range for this role is currently for residents of the United States only.",
        # Not about where you live.
        "Communicate progress clearly in writing across time zones in an all-remote team.",
        "Engineered voice agents handling 200 US healthcare insurance calls a day.",
        # Your own answer, when the page text includes the filled form.
        "I've worked remotely with US and UK teams and can overlap with US hours.",
        "",
    ],
)
def test_no_sign(text):
    assert check(text) is None


def test_a_job_open_abroad_lowers_the_flag():
    strong = check("You must be based in the United States. We also hire contractors worldwide.")
    assert strong["level"] == "weak" and "outside the US" in strong["note"]
    assert (
        check("Remote (US). Our engineers work async across EMEA, AMER, and India timezones.")
        is None
    )


def test_form_questions_about_us_work_flag_the_job():
    labels = [
        "Name",
        "Are you legally authorized to work in the United States?",
        "Will you now or in the future require sponsorship to work in the U.S.?",
    ]
    flag = check("Senior Backend Engineer. Join our team.", labels)
    assert flag == {
        "level": "form",
        "quote": "Are you legally authorized to work in the United States?",
        "source": "form",
    }
    assert check("", ["Are you legally authorized to work in your country of residence?"]) is None
    # A plain sentence in the text wins over the form's question.
    assert (
        check("Applicants must be authorized to work in the US.", labels)["source"] == "description"
    )


def test_only_strong_and_form_flags_hold_an_easy_apply_submit():
    assert holds_submit({"level": "strong"}) and holds_submit({"level": "form"})
    assert not holds_submit({"level": "weak"}) and not holds_submit(None)


def test_the_clearest_flag_is_kept_per_job(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    url = "https://jobs.ashbyhq.com/acme/1"
    save_eligibility(
        conn, url, "Acme", "SWE", {"level": "weak", "quote": "Remote (US)", "source": "description"}
    )
    save_eligibility(
        conn,
        url,
        "Acme",
        "SWE",
        {"level": "strong", "quote": "US citizens only", "source": "description"},
    )
    save_eligibility(
        conn, url, "Acme", "SWE", {"level": "form", "quote": "Authorized?", "source": "form"}
    )
    save_eligibility(conn, url, "Acme", "SWE", None)
    save_job_text(conn, url, "Acme", "SWE", "A long job text.")
    row = conn.execute("SELECT description, eligibility FROM job_texts").fetchone()
    assert (
        json.loads(row["eligibility"])["quote"] == "US citizens only"
        and row["description"] == "A long job text."
    )


def test_other_jobs_listed_on_linkedins_page_dont_count():
    text = "Remote ACE Developer. Be an early applicant Forward Deployed Engineer (Secret Clearance Required) (Verified job)."
    assert check(text) is None
