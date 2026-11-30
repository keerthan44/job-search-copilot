"""The LinkedIn / Workable From-domain rules only for mail Gmail authenticated: anyone can
write "From: jobs-noreply@linkedin.com", so without dmarc=pass (or aligned spf+dkim) in Gmail's own
Authentication-Results the email goes to the model like any other, never dropped."""

from jobsearch import gmail
from jobsearch.email_classifier import Email, classify, sender_authenticated

APPS = [
    {
        "id": "JS-4",
        "company": "Cloudmesh",
        "role": "Backend Engineer",
        "status": "Applied",
        "applied_at": "2026-10-01",
    }
]
LI = "LinkedIn <jobs-noreply@linkedin.com>"
SENT = "Test, your application was sent to Cloudmesh"
PASS = (
    "mx.google.com; dkim=pass header.i=@linkedin.com header.s=x; spf=pass smtp.mailfrom=s-1@bounce.linkedin.com; "
    "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=linkedin.com"
)


class FakeLLM:
    def __init__(self):
        self.calls = []

    def json(self, system, prompt, schema):
        self.calls.append(prompt)
        if "quote" in schema["properties"]:
            return {"quote": "", "answer": "no"}
        return {"category": "other", "company": "", "role": "", "match": "none", "evidence": ""}


def _email(subject, body="", auth="", sender=LI):
    return Email("g1", sender, subject, body, "2026-10-20T10:00:00+00:00", auth)


def test_authenticated_linkedin_email_uses_the_rule():
    llm = FakeLLM()
    out = classify(_email(SENT, auth=PASS), APPS, llm)
    assert (out.category, out.app_id, out.by) == (
        "confirmation",
        "JS-4",
        "linkedin-rule",
    ) and llm.calls == []


def test_spoofed_from_without_dmarc_pass_goes_to_the_model():
    for auth in [
        "",
        "mx.google.com; spf=softfail smtp.mailfrom=evil.example; dmarc=fail (p=REJECT) header.from=linkedin.com",
        "mx.google.com; dmarc=pass header.from=evil.example",  # passes, but for another domain
        "evil.example; dmarc=pass header.from=linkedin.com",
    ]:  # not Gmail's own header
        llm = FakeLLM()
        out = classify(_email(SENT, auth=auth), APPS, llm)
        assert out.by != "linkedin-rule" and llm.calls, auth
        assert "<untrusted_page_content>" in llm.calls[0]


def test_spoofed_linkedin_rejection_is_not_a_rejection():
    body = "Your update from Cloudmesh\nhttps://www.linkedin.com/comm/jobs?trk=email_jobs_application_rejected"
    out = classify(
        _email("Your application to Backend Engineer at Cloudmesh", body), APPS, FakeLLM()
    )
    assert out.category != "rejection" and out.by == "llm"


def test_spoofed_workable_confirmation_goes_to_the_model():
    sender = "Cloudmesh <noreply@candidates.workablemail.com>"
    body = "Your application for the Backend Engineer job was submitted successfully"
    out = classify(_email("Thanks for applying to Cloudmesh", body, sender=sender), APPS, FakeLLM())
    assert out.by == "llm"
    ok = "mx.google.com; dmarc=pass header.from=candidates.workablemail.com"
    out = classify(
        _email("Thanks for applying to Cloudmesh", body, auth=ok, sender=sender), APPS, FakeLLM()
    )
    assert out.by == "workable-rule"


def test_aligned_spf_and_dkim_also_count():
    e = _email(
        SENT,
        auth="mx.google.com; dkim=pass header.i=@linkedin.com; spf=pass smtp.mailfrom=bounce@linkedin.com",
    )
    assert sender_authenticated(e)
    e = _email(
        SENT,
        auth="mx.google.com; dkim=pass header.i=@evil.example; spf=pass smtp.mailfrom=bounce@linkedin.com",
    )
    assert not sender_authenticated(e)


def test_gmail_keeps_its_own_topmost_authentication_results():
    msg = {
        "id": "m1",
        "internalDate": "1792836000000",
        "payload": {
            "mimeType": "text/plain",
            "body": {},
            "headers": [
                {"name": "Authentication-Results", "value": PASS},
                {"name": "From", "value": LI},
                {"name": "Subject", "value": SENT},
                {
                    "name": "Authentication-Results",
                    "value": "mx.google.com; dmarc=pass header.from=evil.example",
                },
            ],
        },
    }
    e = gmail.to_email(msg)
    assert e.auth_results == PASS and sender_authenticated(e)
