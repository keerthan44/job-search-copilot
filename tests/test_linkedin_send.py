"""extension/linkedin_send.js on stand-in LinkedIn profile pages: free message first, then a
connection note if the text fits, then InMail; suggested people's buttons are never touched."""

from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
JS = (Path(__file__).parent.parent / "extension" / "linkedin_send.js").read_text()

# The page's own top card, plus a "People also viewed" card with its own Message/Connect buttons.
PAGE = """<!doctype html><title>{title}</title><h2>0 notifications</h2><main>
<section><h2>Ana Lopez</h2><a href="/in/ana/overlay/contact-info/">Contact info</a>{top}</section>
<aside><button aria-label="Message Bo Ray" onclick="window.wrong=1">Message</button>
<button aria-label="Invite Bo Ray to connect" onclick="window.wrong=1">Connect</button></aside>
</main>
<script>
window.sent = []; window.wrong = 0; window.noteMax = {note_max};
function composer(inmail, credits) {{
  const d = document.createElement('div'); d.setAttribute('role', 'dialog');
  d.innerHTML = (inmail ? '<p>' + credits + ' InMail credits</p>' : '') +
    '<div role="textbox" contenteditable="true"></div><button>Send</button><button aria-label="Close your conversation">x</button>';
  const box = d.querySelector('[role=textbox]');
  d.querySelector('button').onclick = () => {{ window.sent.push({{via: inmail ? 'inmail' : 'message', text: box.innerText}}); box.innerText = ''; }};
  d.querySelector('[aria-label^=Close]').onclick = () => d.remove();
  document.body.append(d);
}}
function invite() {{
  const d = document.createElement('div'); d.setAttribute('role', 'dialog');
  // LinkedIn's invite window also has "Send without a note": pressing it would be a bare invitation
  d.innerHTML = '<button>Add a note</button><button id="bare">Send without a note</button><button aria-label="Dismiss">x</button>';
  d.querySelector('#bare').onclick = () => {{ window.sent.push({{via: 'bare invitation'}}); d.remove(); }};
  d.querySelector('button').onclick = () => {{
    d.innerHTML = '<textarea maxlength="' + window.noteMax + '"></textarea><button>Send</button>';
    const t = d.querySelector('textarea');
    d.querySelector('button').onclick = () => {{ window.sent.push({{via: 'note', text: t.value}}); d.remove(); }};
  }};
  d.querySelector('[aria-label=Dismiss]').onclick = () => d.remove();
  document.body.append(d);
}}
</script>"""

FREE = '<button aria-label="Message Ana Lopez" onclick="composer(false)">Message</button>'
PREMIUM = (
    '<button aria-label="Message Ana Lopez" onclick="composer(true, {credits})">Message</button>'
    '<button aria-label="Invite Ana Lopez to connect" onclick="invite()">Connect</button>'
)
# Connect under "More" (when Message or Follow is the main button)
UNDER_MORE = (
    '<button aria-label="Message Ana Lopez" onclick="composer(true, 5)">Message</button>'
    '<button aria-label="More actions" onclick="openMore()">More</button>'
    "<script>function openMore() { const m = document.createElement('div'); m.setAttribute('role', 'menu');"
    " m.innerHTML = '<div role=\\'button\\' aria-label=\\'Invite Ana Lopez to connect\\' tabindex=0>Connect</div>';"
    " m.firstChild.onclick = () => { m.remove(); invite(); }; document.body.append(m); }</script>"
)


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as p:
        try:
            b = p.chromium.launch(headless=True)
        except Exception as e:
            pytest.skip(f"Chromium not available: {e}")
        yield b
        b.close()


def run(browser, top, text, note_max=300, title="Ana Lopez | LinkedIn"):
    page = browser.new_page()
    page.set_content(PAGE.format(top=top, note_max=note_max, title=title))
    page.add_script_tag(content=JS)
    out = page.evaluate("([t]) => sendLinkedInPage(t, 300)", [text])
    sent, wrong = page.evaluate("[window.sent, window.wrong]")
    page.close()
    assert not wrong  # a suggested person's button was never pressed
    return out, sent


def test_a_free_message_goes_first(browser):
    out, sent = run(browser, FREE, "Hi Ana")
    assert out["ok"] and out["via"] == "message" and sent == [{"via": "message", "text": "Hi Ana"}]


# Live, 2-Dec: an open message window made the title "(5) Messaging | LinkedIn", and the profile's own
# Message is a plain link with no aria-label (only suggested people's carry a name).
REAL_TOP = '<a href="/messaging/compose/?profileUrn=x" onclick="composer(false); return false;">Message</a><button aria-label="More">More</button>'


def test_the_real_top_card_is_found_when_the_title_says_messaging(browser):
    out, sent = run(browser, REAL_TOP, "Hi Ana", title="(5) Messaging | LinkedIn")
    assert out["ok"] and sent == [{"via": "message", "text": "Hi Ana"}]


# The message window inside LinkedIn's same-site "interop" iframe (seen live, 2-Dec)
IFRAME_TOP = (
    '<a href="/messaging/compose/?profileUrn=x" onclick="inFrame(); return false;">Message</a>'
    "<script>function inFrame() { const f = document.createElement('iframe'); f.style.width = '400px';"
    " f.style.height = '300px'; document.body.append(f); const d = f.contentDocument;"
    " d.body.innerHTML = '<div role=\\'dialog\\'><div contenteditable=\\'true\\' style=\\'min-height:20px\\'></div><button>Send</button></div>';"
    " const box = d.querySelector('[contenteditable]');"
    " d.querySelector('button').onclick = () => { window.sent.push({via: 'message', text: box.innerText}); box.innerText = ''; }; }</script>"
)


def test_a_message_window_inside_an_iframe_is_used(browser):
    out, sent = run(browser, IFRAME_TOP, "Hi Ana", title="(5) Messaging | LinkedIn")
    assert out["ok"] and sent == [{"via": "message", "text": "Hi Ana"}]


def test_no_top_card_means_nothing_is_sent(browser):
    page = browser.new_page()
    page.set_content(
        "<title>Messaging | LinkedIn</title><main><section><h2>Someone else</h2>"
        '<a aria-label="Message Bo Ray" href="#" onclick="window.wrong=1">Message</a></section></main>'
    )
    page.add_script_tag(content=JS)
    out = page.evaluate("() => sendLinkedInPage('Hi', 300)")
    assert not out["ok"] and "top card" in out["error"] and not page.evaluate("window.wrong")
    page.close()


def test_inmail_is_skipped_for_a_note_when_the_text_fits(browser):
    out, sent = run(browser, PREMIUM.format(credits=5), "Hi Ana")
    assert out["ok"] and out["via"] == "note" and sent == [{"via": "note", "text": "Hi Ana"}]


def test_too_long_for_a_note_goes_as_inmail_without_a_bare_invitation(browser):
    long = "x" * 301
    out, sent = run(browser, PREMIUM.format(credits=5), long)
    assert out["ok"] and out["via"] == "inmail" and sent == [{"via": "inmail", "text": long}]


def test_the_pages_own_note_limit_wins(browser):
    """Free accounts get 200 characters: a 250-character text goes as InMail, not a cut-off note."""
    text = "y" * 250
    out, sent = run(browser, PREMIUM.format(credits=5), text, note_max=200)
    assert out["via"] == "inmail" and sent == [{"via": "inmail", "text": text}]


def test_connect_under_the_more_menu_is_found(browser):
    out, sent = run(browser, UNDER_MORE, "Hi Ana")
    assert out["ok"] and sent == [{"via": "note", "text": "Hi Ana"}]


@pytest.mark.parametrize("credits", [10, 20])
def test_ten_or_more_credits_isnt_read_as_none(browser, credits):
    out, sent = run(browser, PREMIUM.format(credits=credits), "x" * 301)
    assert out["ok"] and [s["via"] for s in sent] == ["inmail"]


def test_no_credits_left_sends_nothing(browser):
    out, sent = run(browser, PREMIUM.format(credits=0), "x" * 301)
    assert not out["ok"] and out["error"] == "No InMail credits left" and sent == []
