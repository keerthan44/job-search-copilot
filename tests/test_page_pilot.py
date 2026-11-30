"""jobsearch/page_pilot.py: the prompt Claude gets for a job page, and its answer checked."""

import base64
from pathlib import Path

from fastapi.testclient import TestClient

from jobsearch import page_pilot


class FakeLLM:
    def __init__(self, answer):
        self.answer, self.prompts, self.shots = answer, [], []

    def structured(self, prompt, schema, add_dirs=(), timeout=0):
        self.prompts.append(prompt)
        self.shots += [p.read_bytes() for d in add_dirs for p in Path(d).iterdir()]
        self.dirs = list(add_dirs)
        return self.answer


PAGE = {
    "url": "https://acme.com/careers/42",
    "title": "Backend Engineer",
    "html": '<h1>Backend Engineer</h1><a href="/apply" data-js-pilot="0">Apply now</a>',
    "candidates": [
        {"i": 0, "tag": "a", "text": "Apply now", "href": "https://acme.com/apply"},
        {"i": 1, "tag": "button", "text": "Accept cookies"},
    ],
    "screenshot": "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8jpeg").decode(),
    "history": [{"text": "Accept cookies", "reason": "The banner covered the page."}],
}


def test_claude_gets_the_html_the_elements_and_a_screenshot_it_can_read():
    llm = FakeLLM({"action": "click", "index": 0, "reason": "Apply now opens the form."})
    assert page_pilot.step(llm, PAGE) == {
        "action": "click",
        "index": 0,
        "reason": "Apply now opens the form.",
    }
    (prompt,) = llm.prompts
    assert (
        'data-js-pilot="0">Apply now' in prompt
        and '0: <a> "Apply now" href=https://acme.com/apply' in prompt
    )
    assert (
        "clicked 'Accept cookies'" in prompt
        and "Never choose anything that sends or submits" in prompt
    )
    assert llm.shots == [b"\xff\xd8jpeg"] and str(llm.dirs[0]) in prompt
    assert not llm.dirs[0].exists()  # the screenshot is deleted straight after


def test_an_index_not_on_the_page_becomes_wait():
    assert (
        page_pilot.step(FakeLLM({"action": "click", "index": 9, "reason": "?"}), PAGE)["action"]
        == "wait"
    )
    assert page_pilot.step(
        FakeLLM({"action": "none", "reason": "The job is closed."}), {**PAGE, "screenshot": None}
    ) == {"action": "none", "reason": "The job is closed."}


def test_route_returns_the_step_and_502_when_claude_fails(tmp_path, monkeypatch):
    from jobsearch import db
    from jobsearch.config import Config
    from jobsearch.server import create_app
    from jobsearch.service import Service

    svc = Service(Config({}), conn=db.connect(tmp_path / "t.db"))
    llm = FakeLLM({"action": "wait", "reason": "Loading."})
    monkeypatch.setattr(Service, "pilot_llm", property(lambda self: llm))
    monkeypatch.setattr(page_pilot, "STEPS_DIR", tmp_path / "steps")
    client = TestClient(create_app(svc))
    assert client.post("/pilot/step", json=PAGE).json() == {"action": "wait", "reason": "Loading."}
    # Kept for testing local models: the page, its screenshot as a file, and what Claude chose.
    import json

    (log,) = (tmp_path / "steps").glob("*.jsonl")
    (row,) = [json.loads(x) for x in log.read_text().splitlines()]
    assert (
        row["decision"] == {"action": "wait", "reason": "Loading."}
        and row["candidates"] == PAGE["candidates"]
    )
    assert (
        "screenshot" not in row
        and (tmp_path / "steps" / row["screenshot_file"]).read_bytes() == b"\xff\xd8jpeg"
    )
    llm.structured = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("claude -p failed"))
    r = client.post("/pilot/step", json=PAGE)
    assert r.status_code == 502 and "claude -p failed" in r.json()["detail"]


# ---- the local model -----------------------------------------------------------------
class FakeLocal:
    def __init__(self, answer):
        self.answer, self.asked = answer, []

    def ask(self, prompt, image):
        self.asked.append((prompt, image))
        return self.answer


def test_local_prompt_matches_the_one_the_model_was_trained_on():
    import sys

    sys.path.insert(0, "experiments")
    import prompts as P

    from jobsearch.pilot_rules import prompt

    assert prompt(PAGE) == P.ft(PAGE, {})[0]


def test_local_step_applies_the_rules():
    # A click on something that isn't an Apply/cookie/Workday button goes to the first untried Apply.
    page = {
        **PAGE,
        "candidates": PAGE["candidates"] + [{"i": 2, "tag": "a", "text": "Blog"}],
        "history": [],
    }
    out = page_pilot.local_step(FakeLocal({"action": "click", "index": 2, "raw": "{}"}), page)
    assert (
        out["action"] == "click"
        and out["index"] == 0
        and out["model"] == {"action": "click", "index": 2}
    )
    assert 'Clicking "Apply now"' in out["reason"]
    # Sign in is never clicked; a repeat of an earlier click becomes wait; a garbled answer waits.
    signin = {**PAGE, "candidates": [{"i": 0, "tag": "button", "text": "Sign in"}], "history": []}
    assert (
        page_pilot.local_step(FakeLocal({"action": "click", "index": 0}), signin)["action"]
        == "none"
    )
    again = {**PAGE, "history": [{"text": "Apply now"}]}
    assert (
        page_pilot.local_step(FakeLocal({"action": "click", "index": 0}), again)["action"] == "wait"
    )
    assert page_pilot.local_step(FakeLocal({"action": None}), PAGE)["action"] == "wait"


def test_route_uses_the_local_model_records_its_steps_and_logs_failed_jobs(tmp_path, monkeypatch):
    import json

    from jobsearch import db
    from jobsearch.config import Config
    from jobsearch.server import create_app
    from jobsearch.service import Service

    svc = Service(Config({"pilot": {"backend": "local"}}), conn=db.connect(tmp_path / "t.db"))
    local = FakeLocal({"action": "click", "index": 0, "raw": '{"action": "click", "index": 0}'})
    monkeypatch.setattr(Service, "local_pilot", property(lambda self: local))
    monkeypatch.setattr(
        Service,
        "pilot_llm",
        property(lambda self: (_ for _ in ()).throw(AssertionError("Claude was asked"))),
    )
    monkeypatch.setattr(page_pilot, "LOCAL_STEPS_DIR", tmp_path / "local")
    monkeypatch.setattr(page_pilot, "FAILURES", tmp_path / "pilot_failures.jsonl")
    client = TestClient(create_app(svc))
    page = {**PAGE, "history": []}
    out = client.post("/pilot/step", json=page).json()
    assert (
        out["action"] == "click" and out["index"] == 0 and set(out) == {"action", "index", "reason"}
    )
    assert local.asked[0][1] == PAGE["screenshot"]
    (log,) = (tmp_path / "local").glob("*.jsonl")
    (row,) = [json.loads(x) for x in log.read_text().splitlines()]
    assert row["decision"]["model"] == {"action": "click", "index": 0} and row["screenshot_file"]
    # Outcomes: every one in pilot_outcomes.jsonl, the ones that didn't reach a form in the failures file.
    steps = [
        {
            "at": "2026-11-16T10:00:00Z",
            "url": PAGE["url"],
            "action": "click",
            "index": 0,
            "text": "Apply now",
            "local": False,
        }
    ]
    client.post(
        "/pilot/outcome",
        json={"job_id": "linkedin:1", "url": PAGE["url"], "reached_form": True, "steps": steps},
    )
    client.post(
        "/pilot/outcome",
        json={
            "job_id": "linkedin:2",
            "url": PAGE["url"],
            "reached_form": False,
            "reason": "The page didn't change",
            "steps": steps,
        },
    )
    fails = [json.loads(x) for x in (tmp_path / "pilot_failures.jsonl").read_text().splitlines()]
    assert (
        [f["job_id"] for f in fails] == ["linkedin:2"]
        and fails[0]["backend"] == "local"
        and fails[0]["steps"] == steps
    )
    assert len((tmp_path / "pilot_outcomes.jsonl").read_text().splitlines()) == 2
    local.ask = lambda *a: (_ for _ in ()).throw(RuntimeError("model down"))
    r = client.post("/pilot/step", json=page)
    assert r.status_code == 502 and "local model" in r.json()["detail"]


WWR = {
    "url": "https://weworkremotely.com/remote-jobs/stripe-backend-engineer",
    "title": "Backend Engineer at Stripe",
    "html": "<h1>Backend Engineer</h1>",
    "history": [],
}


def _wwr(cands):
    return {**WWR, "candidates": [{"i": i, "tag": "a", **c} for i, c in enumerate(cands)]}


def test_wwr_listing_clicks_its_own_apply_and_never_the_upsell():
    """On WWR the user's logged-in session is used; the AI auto-apply upsell is never clicked."""
    from jobsearch.pilot_rules import wwr_rule

    page = _wwr(
        [
            {"text": "Apply with Job Copilot", "href": "https://weworkremotely.com/job-copilot"},
            {"text": "Apply now", "href": "https://weworkremotely.com/job-copilot/ai-auto-apply"},
            {"text": "Apply for this position", "href": "https://stripe.com/jobs/123/apply"},
        ]
    )
    assert wwr_rule(page) == {
        "action": "click",
        "index": 2,
        "reason": "WWR's own Apply button (your logged-in session).",
    }
    assert wwr_rule(PAGE) is None  # not WWR
    # no Apply: the model decides
    assert wwr_rule(_wwr([{"text": "Remote jobs", "href": "/"}])) is None


def test_wwr_signed_out_stops_and_tells_slack_once_a_day(tmp_path, monkeypatch):
    from jobsearch import db
    from jobsearch.config import Config
    from jobsearch.server import create_app
    from jobsearch.service import Service

    svc = Service(Config({}), conn=db.connect(tmp_path / "t.db"))
    told = []
    monkeypatch.setattr(svc.notifier, "post", lambda text, *a, **k: told.append(text))
    llm = FakeLLM({"action": "click", "index": 0, "reason": "should not be asked"})
    monkeypatch.setattr(Service, "pilot_llm", property(lambda self: llm))
    client = TestClient(create_app(svc))
    page = _wwr(
        [
            {
                "text": "Apply for this position",
                "href": "https://weworkremotely.com/job-seekers/account/register",
            }
        ]
    )
    for _ in range(2):
        out = client.post("/pilot/step", json=page).json()
    assert out["action"] == "none" and "signed you out" in out["reason"] and "signed_out" not in out
    assert len(told) == 1 and "weworkremotely.com/job-seekers/sign_in" in told[0]
    assert llm.prompts == []  # decided by rule, no model call


def test_wwr_paywalled_apply_is_never_clicked():
    """Apply leads to /job-seekers/onboarding/step_3, a billing page."""
    from jobsearch.pilot_rules import blocked, wwr_rule

    page = _wwr(
        [
            {
                "text": "Apply now",
                "href": "https://weworkremotely.com/job-seekers/onboarding/step_3?x=1",
            },
            {"text": "AI Auto-Apply", "href": "/career-services/job-copilot"},
        ]
    )
    out = wwr_rule(page)
    assert out["action"] == "none" and out["paywall"] and "paid plan" in out["reason"]
    assert blocked("Unlock") and blocked("Upgrade to Pro") and blocked("Pay $59.95")


def test_himalayas_apply_dialog_goes_on_to_the_employer():
    """Apply now opens a dialog selling AI cover letters; the way on is
    "I'm ready to apply" (a himalayas.app/apply/<code> link that redirects to the employer). Close and the
    "Generate ... with AI" links are never pressed."""
    from jobsearch.pilot_rules import himalayas_rule

    url = "https://himalayas.app/companies/acme/jobs/backend-engineer?utm_source=api"
    job = {
        "url": url,
        "candidates": [
            {"i": 0, "text": "Save"},
            {"i": 1, "text": "Apply now"},
            {"i": 2, "text": "Apply now"},
        ],
    }
    assert himalayas_rule(job)["index"] == 1
    dialog = {
        "url": url,
        "history": [{"text": "Apply now"}],
        "candidates": job["candidates"]
        + [
            {"i": 3, "text": "Close"},
            {"i": 4, "text": "Generate cover letter with AI"},
            {
                "i": 5,
                "text": "I’m ready to apply".replace("’", "'"),
                "href": "https://himalayas.app/apply/cxroo",
            },
        ],
    }
    assert himalayas_rule(dialog)["index"] == 5
    # Apply pressed, no dialog yet: the model decides (wait), Apply isn't pressed again.
    assert (
        himalayas_rule(
            {"url": url, "history": [{"text": "Apply now"}], "candidates": job["candidates"]}
        )
        is None
    )
    assert himalayas_rule(PAGE) is None
