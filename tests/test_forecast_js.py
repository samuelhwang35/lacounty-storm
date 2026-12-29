"""Runs the parsing functions of web/forecast.js in headless Chrome or Edge (skipped if neither is installed)."""
import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from larain import config

CANDIDATES = [shutil.which(n) for n in ("google-chrome", "chromium", "chrome", "msedge")] + [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"]
BROWSER = next((c for c in CANDIDATES if c and Path(c).exists()), None)

SAMPLE = """FXUS66 KLOX 291716
AFDLOX

Area Forecast Discussion...UPDATED
National Weather Service Los Angeles/Oxnard CA
916 AM PST Tue Dec 29 2026

UPDATED AVIATION SECTION

.SYNOPSIS...29/230 AM.

A significant storm system will arrive as early as late tonight,
continuing through <b>New Years</b> Day.

&&

.SHORT TERM (TDY-THU)...29/914 AM.

***UPDATE***

New words here.

*** From previous discussion***

Old words here.

&&

.LONG TERM (FRI-MON)...29/221 AM.

Dry.

&&

.AVIATION...29/1207Z.

KLAX...Good.
KBUR...Good.

&&

$$

PUBLIC...Smith
"""

CHECKS = """
const d = parseAfd(S), h = afdHTML(S);
R.sections = d.sections.map((s) => [s.name, s.period, s.stamp]);
R.ok = d.ok; R.notices = d.notices;
R.update = /<div class="afd-update"><b>\\*\\*\\*UPDATE\\*\\*\\*<\\/b><p>New words here\\.<\\/p><\\/div>/.test(h);
R.oldPlain = h.includes("</p><p>Old words here.</p>");
R.noEnd = afdBody(["***UPDATE***", "", "Only new."]);
R.escaped = !h.includes("<b>New Years") && h.includes("&lt;b&gt;New Years");
R.rejoined = h.includes("late tonight, continuing"); R.kept = h.includes("KLAX...Good.<br>KBUR...Good.");
R.synFirst = h.indexOf("Synopsis") < h.indexOf('data-k="SHORT TERM"'); R.folded = !/<details[^>]* open/.test(h);
R.items = afdBody(["CA...High Wind Watch in effect for zones 342-344-345. (See LAXNPWLOX).", "     Flood Watch in effect."]);
R.tail = h.includes("PUBLIC...Smith");
const odd = S.replace(".SHORT TERM (TDY-THU)...", "Short term:"), oh = afdHTML(odd);
R.fullText = !oh.includes("<details") && oh.includes("New words here.") && oh.includes("PUBLIC...Smith");
R.id = [afdId(S, "2026-12-29T17:16:00+00:00"), afdId(S.replace("291716", "291716 AAA"), "2026-12-29T17:16:00+00:00")];
R.clean = afdClean("\\n000\\n" + S.replace(/\\n/g, " \\r\\n")) === S; R.junk = afdClean("<html>oops</html>");
const v = ["2026-11-27T09:59:00Z", "2026-11-27T10:00:00Z", "2026-12-01T06:00:00Z", "2026-12-01T06:01:00Z", "2026-12-01T09:00:00Z"].map((t) => ({ t }));
const win = (live) => afdForStorm(v, "2026-11-30T02:00:00-08:00", "2026-11-30T22:00:00-08:00", live, Date.parse("2026-12-01T08:00:00Z")).map((x) => x.t);
R.window = win(false); R.liveWindow = win(true);
const now = Date.parse("2026-12-29T20:00:00Z");
R.times = [afdTime("2026-12-29T17:16:00Z", now), afdTime("2026-12-29T05:00:00Z", now), afdTime("2026-07-01T17:00:00Z", now)];
"""


@pytest.fixture(scope="module")
def r(tmp_path_factory):
    if not BROWSER:
        pytest.skip("no Chrome or Edge")
    d = tmp_path_factory.mktemp("js")
    app = (config.ROOT / "web/app.js").read_text(encoding="utf-8")
    helpers = "\n".join(re.search(p, app, re.M | re.S)[0] for p in (r"^const esc = .*?$", r"^function note\(.*?^}"))
    page = ("<!doctype html><meta charset=utf-8><script>const $ = () => null, TZ = 'America/Los_Angeles';\n" + helpers + "</script><script>"
            + (config.ROOT / "web/forecast.js").read_text(encoding="utf-8") + "</script><pre id=out>no result</pre><script>const R = {}, S = "
            + json.dumps(SAMPLE).replace("</", "<\\/") + ";try {" + CHECKS + "} catch (e) { R.error = String(e.stack); }"
            "document.getElementById('out').textContent = JSON.stringify(R);</script>")
    (d / "t.html").write_text(page, encoding="utf-8")
    p = subprocess.run([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={d / 'profile'}", "--dump-dom", (d / "t.html").as_uri()],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    m = re.search(r'<pre id="out">(.*?)</pre>', p.stdout, re.S)
    assert m, p.stderr[-800:]
    out = json.loads(html.unescape(m[1]))
    assert "error" not in out, out["error"]
    return out


def test_sections_and_notices(r):
    assert r["sections"] == [["SYNOPSIS", "", "29/230 AM"], ["SHORT TERM", "TDY-THU", "29/914 AM"], ["LONG TERM", "FRI-MON", "29/221 AM"], ["AVIATION", "", "29/1207Z"]]
    assert r["ok"] and r["notices"] == ["UPDATED AVIATION SECTION"]


def test_update_highlight(r):
    assert r["update"] and r["oldPlain"]
    assert r["noEnd"] == '<div class="afd-update"><b>***UPDATE***</b><p>Only new.</p></div>'


def test_text_is_escaped_complete_and_folded(r):
    assert all(r[k] for k in ("escaped", "rejoined", "kept", "synFirst", "folded", "tail"))


def test_each_advisory_starts_a_line(r):
    assert r["items"].count("<br>Flood Watch") == 1


def test_unrecognized_headings_show_full_text(r):
    assert r["fullText"]


def test_ids_match_the_collector(r):
    assert r["id"] == ["202612291716", "202612291716-AAA"] and r["clean"] and r["junk"] == ""


def test_storm_window(r):
    assert r["window"] == ["2026-11-27T10:00:00Z", "2026-12-01T06:00:00Z"]
    assert r["liveWindow"] == ["2026-11-27T10:00:00Z", "2026-12-01T06:00:00Z", "2026-12-01T06:01:00Z"]


def test_pacific_times(r):
    assert [t.replace("\u202f", " ") for t in r["times"]] == ["9:16 AM PST", "Dec 28, 9:00 PM PST", "Jul 1, 10:00 AM PDT"]
