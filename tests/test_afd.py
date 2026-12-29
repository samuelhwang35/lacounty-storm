import json

import pandas as pd
import pytest

from larain import afd, archive, static_build, sweep

BODY = """Area Forecast Discussion
National Weather Service Los Angeles/Oxnard CA
{local}

.SYNOPSIS...30/247 PM.

{words}

&&

$$
"""


def doc(wmo="302248", local="248 PM PST Mon Nov 30 2026", words="Rain tonight.", head="000"):
    return f"\n{head}\nFXUS66 KLOX {wmo}\nAFDLOX\n\n" + BODY.format(local=local, words=words)


class Resp:
    def __init__(self, js=None, text=""):
        self.js, self.text = js, text

    def raise_for_status(self):
        pass

    def json(self):
        return self.js


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(archive, "DATA", tmp_path)
    monkeypatch.setattr(afd.time, "sleep", lambda s: None)
    return tmp_path


def ids():
    return [v["id"] for v in afd.versions()]


def test_issue_time_uses_utc_header_across_midnight_and_year():
    assert afd.issued(afd.clean(doc("010524", "924 PM PST Mon Nov 30 2026"))) == pd.Timestamp("2026-12-01 05:24", tz="UTC")
    assert afd.issued(afd.clean(doc("010524", "924 PM PST Thu Dec 31 2026"))) == pd.Timestamp("2027-01-01 05:24", tz="UTC")


def test_same_version_from_both_sources_is_saved_once(repo):
    assert afd.save(doc(), "2026-11-30T22:48:00+00:00")
    assert not afd.save("\x01" + doc(head="386 ").replace("\n", "\r\r\n") + "\x03")
    assert ids() == ["202611302248"]


def test_corrections_and_same_minute_versions_are_kept(repo):
    afd.save(doc())
    afd.save(doc("302248 AAA", words="Rain tonight, corrected."))
    afd.save(doc(words="Different text, same header."))
    assert set(ids()) == {"202611302248", "202611302248-AAA", "202611302248-2"}


def test_unusable_text_is_refused(repo):
    with pytest.raises(ValueError):
        afd.save("<html>Service unavailable</html>")
    assert ids() == []


def test_collect_saves_unseen_and_retries_failures(repo, monkeypatch):
    sent, bad = [], {"b"}

    def get(url, headers=None, **kw):
        sent.append(headers)
        if url == afd.NWS_LIST:
            return Resp({"@graph": [{"id": "b", "issuanceTime": "2026-12-01T05:24:00+00:00"}, {"id": "a", "issuanceTime": "2026-11-30T22:48:00+00:00"}]})
        if url.endswith("/b") and bad:
            raise ConnectionError("down")
        return Resp({"productText": doc() if url.endswith("/a") else doc("010524", "924 PM PST Mon Nov 30 2026")})

    monkeypatch.setattr(afd.net, "get", get)
    st = {}
    assert afd.collect(st) == {"afd_new": 1, "afd_errors": 1}
    bad.clear()
    assert afd.collect(st) == {"afd_new": 1, "afd_errors": 0}
    assert afd.collect(st) == {"afd_new": 0, "afd_errors": 0}
    assert ids() == ["202612010524", "202611302248"]
    assert all("github" not in h["User-Agent"].lower() and "samuel" not in h["User-Agent"].lower() for h in sent)


def test_nws_failure_never_affects_rain_or_streams(repo, monkeypatch):
    monkeypatch.setattr(sweep, "fetch_main_full", lambda: None)
    monkeypatch.setattr(sweep, "fill_static_inputs", lambda g: None)
    monkeypatch.setattr(sweep.streams, "collect", lambda st, now: {"stream_rows": 3})

    def down(st):
        raise ConnectionError("NWS down")
    monkeypatch.setattr(sweep.afd, "collect", down)
    r = sweep.run()
    assert r["stream_rows"] == 3 and r["afd_errors"] == 1 and r["publish"]
    st = archive.state()
    assert st["last_run_utc"] and "NWS down" in st["afd"]["last_error"]


def test_backfill_covers_72h_before_to_end_and_retries(repo, monkeypatch):
    calls = []

    def get(url, params=None, **kw):
        calls.append(params)
        if len(calls) == 1:
            raise ConnectionError("dropped")
        return Resp(text="\x01" + doc() + "\x03\n\x01" + doc("010524", "924 PM PST Mon Nov 30 2026") + "\x03")
    monkeypatch.setattr(afd.net, "get", get)
    T = lambda s: pd.Timestamp(s, tz="UTC")
    r = afd.backfill([{"start": T("2026-11-30 10:00"), "end": T("2026-12-01 06:00")}, {"start": T("2026-12-02 10:00"), "end": T("2026-12-02 12:00")}])
    assert (r["windows"], r["new"], r["failed"]) == (1, 2, [])          # overlapping windows are asked for once
    assert calls[-1]["sdate"] == "2026-11-27T10:00Z" and calls[-1]["edate"] == "2026-12-02T12:01Z"


def test_publish_writes_index_newest_first(repo, tmp_path):
    afd.save(doc())
    afd.save(doc("010524", "924 PM PST Mon Nov 30 2026"))
    assert afd.publish(tmp_path / "api") == 2
    ix = json.loads((tmp_path / "api/afd/index.json").read_text())
    assert ix[0] == {"id": "202612010524", "t": "2026-12-01T05:24:00Z"}
    assert "Rain tonight." in (tmp_path / "api/afd/202612010524.txt").read_text()
