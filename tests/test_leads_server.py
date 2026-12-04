"""Leads routes, the LinkedIn profile queue, and the /leads page in a real browser."""

import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from jobsearch import db
from jobsearch.config import Config
from jobsearch.leads import linkedin, store
from jobsearch.leads.sources import yc
from jobsearch.server import create_app
from jobsearch.service import Service


class Notes:
    def post(self, *a, **k):
        return None

    def retry_failed(self):
        return None


def make_svc(tmp_path, cap=2, x_cap=150, follow_cap=20, x=None):
    cfg = Config(
        {
            "timezone": "Asia/Kolkata",
            "leads": {
                "linkedin": {"daily_cap": cap, "follow_daily_cap": follow_cap},
                "x": {"daily_cap": x_cap, **(x or {})},
            },
        }
    )
    return Service(cfg, conn=db.connect(tmp_path / "t.db"), notifier=Notes())


def seed(conn, n=3):
    ids = []
    for i in range(n):
        rec = yc.record(
            {
                "slug": f"co{i}",
                "name": f"Co {i}",
                "website": f"https://co{i}.ai",
                "status": "Active",
                "isHiring": True,
                "batch": "Fall 2026",
                "one_liner": f"Thing {i} <script>x</script>",
                "url": f"https://www.ycombinator.com/companies/co{i}",
            }
        )
        lid, _ = store.upsert_company(conn, rec)
        store.upsert_person(
            conn, lid, f"Founder {i}", title="CEO", linkedin=f"https://www.linkedin.com/in/f{i}/"
        )
        conn.execute(
            "UPDATE leads SET final_score = ?, final_why = 'because', status = 'ranked' WHERE id = ?",
            (90 - i * 10, lid),
        )
        ids.append(lid)
    store.add_contact(
        conn,
        ids[0],
        "email",
        "founder0@co0.ai",
        "site",
        "https://co0.ai/about",
        "founder",
        None,
        0.95,
    )
    return ids


def test_data_and_hide_routes(tmp_path):
    svc = make_svc(tmp_path)
    ids = seed(svc.conn)
    c = TestClient(create_app(svc))
    d = c.get("/leads/data").json()
    assert [x["name"] for x in d["leads"]] == ["Co 0", "Co 1", "Co 2"]
    assert c.post(f"/leads/{ids[1]}/hide", json={"hidden": True}).json() == {"ok": True}
    assert [x["name"] for x in c.get("/leads/data").json()["leads"]] == ["Co 0", "Co 2"]
    c.post(f"/leads/{ids[1]}/hide", json={"hidden": False})
    assert len(c.get("/leads/data").json()["leads"]) == 3
    assert c.post("/leads/999/hide", json={}).status_code == 404
    assert c.get("/leads").status_code == 200 and c.get("/leads/static/leads.js").status_code == 200
    assert c.get("/leads/static/..%2Fserver.py").status_code == 404


def test_linkedin_queue_cap_order_and_result(tmp_path):
    svc = make_svc(tmp_path, cap=2)
    ids = seed(svc.conn)
    c = TestClient(create_app(svc))
    first = c.get("/leads/linkedin/next").json()
    assert first["company"] == "Co 1"  # Co 0 already has a founder email; then by score
    second = c.get("/leads/linkedin/next").json()
    assert second["company"] == "Co 2"
    assert c.get("/leads/linkedin/next").json() == {
        "person_id": None,
        "wait_s": None,
    }  # daily cap of 2
    r = c.post(
        "/leads/linkedin/result",
        json={
            "person_id": first["person_id"],
            "about": "Builds voice agents",
            "emails": ["founder1@co1.ai"],
            "phones": ["+1 415 555 0100"],
            "websites": ["https://founder1.dev", "https://github.com/f1", "https://x.com/f1"],
        },
    ).json()
    assert r == {"ok": True, "new": 2}
    co = store.lead(svc.conn, ids[1])
    p = co["people"][0]
    assert (p["linkedin_status"], p["site"], p["github"], p["twitter"], p["bio"]) == (
        "done",
        "https://founder1.dev",
        "https://github.com/f1",
        "https://x.com/f1",
        "Builds voice agents",
    )
    assert {(x["value"], x["label"], x["source"]) for x in co["contacts"]} == {
        ("founder1@co1.ai", "founder", "linkedin"),
        ("+14155550100", "founder", "linkedin"),
    }
    assert co["enriched_at"] is None  # the new site and GitHub get read on the next run


def test_stale_profile_goes_back_in_the_queue(tmp_path):
    svc = make_svc(tmp_path, cap=10)
    seed(svc.conn, 1)
    first = linkedin.next_profile(svc.conn, "Asia/Kolkata", 10)
    svc.conn.execute("UPDATE lead_people SET linkedin_at = '2000-01-01T00:00:00+00:00'")
    assert linkedin.next_profile(svc.conn, "Asia/Kolkata", 10)["person_id"] == first["person_id"]


@pytest.fixture
def served(tmp_path):
    import uvicorn

    svc = make_svc(tmp_path)
    ids = seed(svc.conn)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(
        uvicorn.Config(create_app(svc), host="127.0.0.1", port=port, log_level="warning")
    )
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", svc, ids
    server.should_exit = True
    t.join(5)


def test_leads_page_in_a_browser(served):
    playwright = pytest.importorskip("playwright.sync_api")
    base, svc, ids = served
    long_text = "Co 0 builds voice agents for clinics. " * 12
    svc.conn.execute("UPDATE leads SET description = ? WHERE id = ?", (long_text, ids[0]))
    svc.conn.execute("UPDATE leads SET description = 'Short and sweet.' WHERE id = ?", (ids[1],))
    import json as _json  # open source: Co 2 has repos and a score, Co 1 has no GitHub, Co 0 isn't checked

    repos = [
        {
            "name": f"repo{k}",
            "url": f"https://github.com/co2/repo{k}",
            "description": "SDK",
            "language": "Python",
            "stars": 10 - k,
            "forks": 0,
            "pushed": "2026-11-10",
            "open_issues": 1,
        }
        for k in range(3)
    ]
    svc.conn.execute(
        "UPDATE leads SET oss = ? WHERE id = ?",
        (
            _json.dumps(
                {
                    "login": "co2",
                    "url": "https://github.com/co2",
                    "kind": "orgs",
                    "repo_count": 3,
                    "repos": repos,
                    "starter_issues": 2,
                    "starter_url": "https://github.com/search?q=x",
                }
            ),
            ids[2],
        ),
    )
    svc.conn.execute(
        "UPDATE leads SET oss = ? WHERE id = ?", (_json.dumps({"login": None}), ids[1])
    )
    from jobsearch.leads.score import save_score

    save_score(svc.conn, ids[2], "oss", 9, "Core SDK is open.", "q", "h")
    svc.conn.execute(
        "INSERT INTO funding_rounds(source, url, name, name_key, deal, decision, lead_id, first_seen) "
        "VALUES('alleywatch', 'https://n/1', 'Co 1', 'co1', '{}', 'attached', ?, '2026-11-23')",
        (ids[1],),
    )
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception as e:
            pytest.skip(f"Chrome not available: {e}")
        page = browser.new_page()
        page.goto(base + "/leads")
        page.wait_for_selector("#leads > li")
        assert page.locator("h1").count() == 1
        rows = page.locator("#leads > li")
        assert rows.count() == 3
        # Scraped text is shown as text, never run as markup.
        assert "<script>x</script>" in rows.nth(0).locator(".one-liner").inner_text()
        assert page.locator("#leads article[aria-labelledby] h3").count() == 3
        assert page.get_by_role("article", name="#1 Co 0").count() == 1
        assert page.locator("#progress-text").inner_text().startswith("3 of 3")
        assert page.locator("#leads .ring .arc").count() == 3
        # What the company does: short ones in full, long ones cut at a sentence with the rest behind a toggle.
        first = rows.nth(0)
        assert (
            first.locator(".about").inner_text().startswith("Co 0 builds voice agents for clinics.")
        )
        assert len(first.locator(".about").inner_text()) < 330
        assert first.get_by_text("Full description").count() == 1
        assert rows.nth(1).locator(".about").inner_text() == "Short and sweet."
        assert rows.nth(1).get_by_text("Full description").count() == 0
        page.fill("#f-search", "clinics")
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 1")
        page.fill("#f-search", "")
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 3")
        # Open source: its own column, sort and filter.
        assert (
            rows.nth(0)
            .locator(".col", has_text="Open source")
            .get_by_text("Not checked yet")
            .count()
            == 1
        )
        assert rows.nth(1).get_by_text("No public GitHub found").count() == 1
        oss_col = rows.nth(2).locator(".col", has_text="Open source")
        assert "Open-source way in: 9/10" in oss_col.locator(".oss-chip").text_content()
        assert oss_col.get_by_role("link", name="2 starter issues").count() == 1
        assert oss_col.locator("> ul.plain > li").count() == 2 and "2026" in oss_col.inner_text()
        assert oss_col.get_by_text("1 more repos, and why this score").count() == 1
        page.check("#f-oss")
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 1")
        page.uncheck("#f-oss")
        page.select_option("#f-sort", "oss")
        page.wait_for_function(
            "document.querySelector('#leads > li h3').textContent.includes('Co 2')"
        )
        page.select_option("#f-sort", "score")
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 3")
        # Source: counts in the option text, and the filter.
        assert page.locator("#f-source option[value=alleywatch]").inner_text() == "AlleyWatch (1)"
        assert page.locator("#f-source option[value=yc]").inner_text() == "YC list (3)"
        page.get_by_label("Source").select_option("alleywatch")
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 1")
        page.get_by_label("Source").select_option("")
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 3")
        # Theme: the button flips it, says what the next press does, and it's remembered.
        start = page.evaluate(
            "document.documentElement.dataset.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light')"
        )
        other = "light" if start == "dark" else "dark"
        page.get_by_role("button", name=f"Switch to {other} theme").click()
        assert page.evaluate("document.documentElement.dataset.theme") == other
        assert page.get_by_role("button", name=f"Switch to {start} theme").count() == 1
        page.reload()
        page.wait_for_selector("#leads > li")
        assert page.evaluate("document.documentElement.dataset.theme") == other
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        # Accessible names carry the company, so repeated buttons and links are told apart.
        assert page.get_by_role("button", name="Hide Co 1").count() == 1
        assert (
            page.get_by_role(
                "link", name="LinkedIn profile of Founder 2 (opens in a new tab)"
            ).count()
            == 1
        )
        assert (
            page.get_by_role(
                "link", name="Open in Gmail to write to Co 0 (opens in a new tab)"
            ).count()
            == 1
        )
        # Hide by keyboard: focus moves to the next company, status says so, Undo brings it back.
        page.get_by_role("button", name="Hide Co 1").focus()
        page.keyboard.press("Enter")
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 2")
        assert page.evaluate("document.activeElement.textContent").startswith("Co 2")
        page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('Hid Co 1')"
        )
        assert store.lead(svc.conn, ids[1])["hidden_at"]
        page.get_by_role("button", name="Undo hiding Co 1").click()
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 3")
        assert store.lead(svc.conn, ids[1])["hidden_at"] is None
        assert page.evaluate("document.activeElement.textContent").startswith("Co 1")
        # Filters.
        page.get_by_label("Has an email").check()
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 1")
        page.get_by_label("Has an email").uncheck()
        page.get_by_label("Minimum score").fill("85")
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 1")
        page.wait_for_function(
            "document.getElementById('status').textContent === 'Showing 1 of 3 leads.'"
        )
        browser.close()


def test_x_first_with_its_own_cap_and_follows(tmp_path, monkeypatch):
    svc = make_svc(tmp_path, cap=2, x_cap=1, follow_cap=1)
    ids = seed(svc.conn)
    svc.conn.execute(
        "UPDATE lead_people SET twitter = 'https://twitter.com/f2/' WHERE lead_id = ?", (ids[2],)
    )
    svc.conn.execute(
        "UPDATE lead_people SET twitter = 'https://x.com/f1' WHERE lead_id = ?", (ids[1],)
    )
    svc.conn.execute(
        "UPDATE lead_people SET twitter = 'https://x.com/i/flow/login' WHERE lead_id = ?", (ids[0],)
    )
    c = TestClient(create_app(svc))
    first = c.get("/leads/linkedin/next").json()
    assert (first["site"], first["url"], first["company"], first["follow"]) == (
        "x",
        "https://x.com/f1",
        "Co 1",
        True,
    )
    monkeypatch.setattr(
        linkedin, "untco", lambda u, client=None: "https://asha.dev/" if "t.co" in u else u
    )
    r = c.post(
        "/leads/linkedin/result",
        json={
            "person_id": first["person_id"],
            "site": "x",
            "followed": "done",
            "about": "Building Co 1. Say hi: f1@co1.ai",
            "websites": ["https://t.co/abc", "https://github.com/f1"],
        },
    ).json()
    assert r == {"ok": True, "new": 1}
    p = store.lead(svc.conn, ids[1])["people"][0]
    assert (p["x_status"], p["x_follow"], p["site"], p["github"]) == (
        "done",
        "done",
        "https://asha.dev/",
        "https://github.com/f1",
    )
    assert p["linkedin_status"] == "todo"  # LinkedIn is still read later
    # X cap (1) reached: LinkedIn now. Co 1 has a founder email now (from X), so Co 2 goes first. The first
    # also follows (follow cap 1), the next doesn't.
    li1 = c.get("/leads/linkedin/next").json()
    assert (li1["site"], li1["company"], li1["mode"], li1["follow"]) == (
        "linkedin",
        "Co 2",
        "read",
        True,
    )
    li2 = c.get("/leads/linkedin/next").json()
    assert (li2["company"], li2["follow"]) == ("Co 0", False)  # both have founder emails: by rank
    assert c.get("/leads/linkedin/next").json() == {
        "person_id": None,
        "wait_s": None,
    }  # LinkedIn cap (2)
    c.post(
        "/leads/linkedin/result",
        json={"person_id": li1["person_id"], "about": "a", "followed": "done"},
    )
    c.post("/leads/linkedin/result", json={"person_id": li2["person_id"], "about": "b"})
    assert store.lead(svc.conn, ids[2])["people"][0]["li_follow"] == "done"
    assert store.lead(svc.conn, ids[0])["people"][0]["li_follow"] is None


def test_x_pause_follow_cap_and_backoff(tmp_path):
    """X asked "are you a bot?". X can be paused to a date, follows have their own cap, and
    3 failed X reads in a row stop X for 48 h (LinkedIn goes on)."""
    svc = make_svc(tmp_path, cap=5, x_cap=10, x={"pause_until": "2999-01-01"})
    ids = seed(svc.conn)
    for i in ids:
        svc.conn.execute(
            "UPDATE lead_people SET twitter = ? WHERE lead_id = ?", (f"https://x.com/f{i}", i)
        )
    c = TestClient(create_app(svc))
    assert c.get("/leads/linkedin/next").json()["site"] == "linkedin"  # paused
    assert linkedin.x_paused(svc.conn, "2999-01-01", "Asia/Kolkata") == "paused until 2999-01-01"

    svc.conn.execute("UPDATE lead_people SET linkedin_status = 'todo', linkedin_at = NULL")
    svc.cfg.raw["leads"]["x"] = {"daily_cap": 10, "follow_daily_cap": 1}
    first = c.get("/leads/linkedin/next").json()
    assert (first["site"], first["follow"]) == ("x", True)
    c.post(
        "/leads/linkedin/result",
        json={"person_id": first["person_id"], "site": "x", "followed": "done", "about": "hi"},
    )
    second = c.get("/leads/linkedin/next").json()
    assert (second["site"], second["follow"]) == ("x", False)  # follow cap (1) reached; reads go on

    now = datetime.now(UTC)
    for n, i in enumerate(ids):
        at = (now - timedelta(minutes=10 - n)).isoformat(timespec="seconds")
        svc.conn.execute(
            "UPDATE lead_people SET x_status = 'failed', x_at = ? WHERE lead_id = ?", (at, i)
        )
    assert "3 failed X reads in a row" in linkedin.x_paused(svc.conn)
    assert linkedin.x_paused(svc.conn, now=now + timedelta(hours=49)) is None
    svc.conn.execute(
        "INSERT INTO lead_people (lead_id, name, twitter) VALUES (?, 'New', 'https://x.com/new')",
        (ids[0],),
    )
    # an unread X profile waits out the back-off
    assert c.get("/leads/linkedin/next").json()["site"] == "linkedin"


def test_linkedin_profiles_read_earlier_are_revisited_only_to_follow(tmp_path):
    svc = make_svc(tmp_path, cap=5, follow_cap=5)
    ids = seed(svc.conn, 2)
    svc.conn.execute(
        "UPDATE lead_people SET linkedin_status = 'done', linkedin_at = '2026-11-01T00:00:00+00:00'"
    )
    c = TestClient(create_app(svc))
    job = c.get("/leads/linkedin/next").json()
    assert (job["mode"], job["follow"], job["company"]) == ("follow", True, "Co 1")
    assert c.post(
        "/leads/linkedin/result",
        json={"person_id": job["person_id"], "mode": "follow", "followed": "already"},
    ).json() == {"ok": True, "new": 0}
    p = store.lead(svc.conn, ids[1])["people"][0]
    assert (p["li_follow"], p["linkedin_status"], p["linkedin_at"]) == (
        "already",
        "done",
        "2026-11-01T00:00:00+00:00",
    )
    assert c.get("/leads/linkedin/next").json()["company"] == "Co 0"
    assert c.get("/leads/linkedin/next").json() == {
        "person_id": None,
        "wait_s": None,
    }  # everyone done
    assert linkedin.visits_today(svc.conn, "Asia/Kolkata") == {
        "x": 0,
        "x_follows": 0,
        "linkedin": 2,
        "follows": 2,
        "sends": 0,
    }


def test_each_lead_lists_every_feed_it_came_from(tmp_path):
    """A company in StrictlyVC and AlleyWatch showed only the feed written last (last_round)."""
    svc = make_svc(tmp_path)
    ids = seed(svc.conn)
    rows = [
        ("strictlyvc", ids[0], "add"),
        ("alleywatch", ids[0], "attached"),
        ("form_d", ids[1], "attached"),
        ("alleywatch", ids[2], "reject"),
    ]
    for i, (src, lid, dec) in enumerate(rows):
        svc.conn.execute(
            "INSERT INTO funding_rounds(source, url, name, name_key, deal, decision, lead_id, first_seen) "
            "VALUES(?, ?, 'x', ?, '{}', ?, ?, '2026-11-23')",
            (src, f"https://n/{i}", f"x{i}", dec, lid),
        )
    got = {
        x["name"]: x["sources"]
        for x in TestClient(create_app(svc)).get("/leads/data").json()["leads"]
    }
    assert got == {
        "Co 0": ["yc", "strictlyvc", "alleywatch"],
        "Co 1": ["yc", "form_d"],
        "Co 2": ["yc"],
    }


def test_leads_page_shows_50_at_a_time_and_reuses_cards(served):
    """702 cards were rebuilt on every keystroke. Now 50 at a time, and "Show more" moves focus on."""
    playwright = pytest.importorskip("playwright.sync_api")
    base, svc, ids = served
    for i in range(3, 60):
        rec = yc.record(
            {
                "slug": f"co{i}",
                "name": f"Co {i}",
                "website": f"https://co{i}.ai",
                "status": "Active",
                "isHiring": True,
                "batch": "Fall 2026",
                "one_liner": "Thing",
                "url": f"https://www.ycombinator.com/companies/co{i}",
            }
        )
        store.upsert_company(svc.conn, rec)
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception as e:
            pytest.skip(f"Chrome not available: {e}")
        page = browser.new_page()
        page.goto(base + "/leads")
        page.wait_for_selector("#leads > li")
        assert page.locator("#leads > li").count() == 50
        more = page.get_by_role("button", name="Show 10 more (10 not shown yet)")
        page.evaluate("document.querySelector('#leads > li').dataset.mark = 'kept'")
        more.click()
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 60")
        assert (
            page.evaluate("document.activeElement.closest('li').querySelector('.rank').textContent")
            == "#51"
        )
        assert page.locator("#more").is_hidden()
        # the same card, not rebuilt
        assert page.locator("#leads > li").first.get_attribute("data-mark") == "kept"
        page.fill("#f-search", "Co 59")
        page.wait_for_function("document.querySelectorAll('#leads > li').length === 1")
        assert page.locator("#leads > li .rank").inner_text() == "#1"
        browser.close()
