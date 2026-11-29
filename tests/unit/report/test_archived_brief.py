"""The brief that actually ran (PR #104 review): ``report.archived.previous_brief`` reads the
latest archived brief before a report, which the morning job and the dashboard both anchor "new
since the previous brief" to.

SYNTHETIC FIXTURE: the archived ``model.json`` files below are invented and hold only a report
time; no market value appears anywhere.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from brief_synth import MON, World, _ctx, daily, et, monday_rows
from deskbrief.query import PreviousBrief
from deskbrief.report.archived import previous_brief
from deskbrief.report.html import render_html
from deskbrief.report.model import BriefModel
from deskbrief.report.notify import NullNotifier, report_steps
from deskbrief.store.backend import StorageBackend, report_key
from deskbrief.store.local import LocalBackend

TUE, WED, THU, FRI = (date(2026, 11, d) for d in (24, 25, 26, 27))


def _archive(store: StorageBackend, d: date, version: int, report_time: str) -> None:
    body = json.dumps({"report_time": report_time}).encode()
    store.put_bytes(report_key(d, version, "model.json"), body)


def test_the_latest_brief_archived_for_an_earlier_date_is_the_previous_one(
    tmp_path: Path,
) -> None:
    store = LocalBackend(tmp_path / "data")
    assert previous_brief(store, FRI, et(FRI, "06:15")) is None  # nothing archived
    _archive(store, TUE, 1, "2026-11-24T11:15:00+00:00")
    _archive(store, WED, 1, "2026-11-25T11:15:00+00:00")
    assert previous_brief(store, FRI, et(FRI, "06:15")) == PreviousBrief(WED, et(WED, "06:15"))
    # a manual Thanksgiving run, re-run once: the newest version is the brief that ran last
    _archive(store, THU, 1, "2026-11-26T15:00:00+00:00")
    _archive(store, THU, 2, "2026-11-26T19:05:00+00:00")
    assert previous_brief(store, FRI, et(FRI, "06:15")) == PreviousBrief(THU, et(THU, "14:05"))
    # this report's own date (an earlier run today) is never its previous brief
    _archive(store, FRI, 1, "2026-11-27T11:15:00+00:00")
    assert previous_brief(store, FRI, et(FRI, "09:00")) == PreviousBrief(THU, et(THU, "14:05"))


def test_a_brief_written_after_this_one_is_skipped(tmp_path: Path) -> None:
    # a manual Thursday run made on Friday at 10:00 came after Friday's 06:15 brief; a brief for
    # an earlier day counts only if written before Friday began (round-3 review), so a Friday
    # re-run at 11:00 reproduces the original Friday brief's ranking
    store = LocalBackend(tmp_path / "data")
    _archive(store, WED, 1, "2026-11-25T11:15:00+00:00")
    _archive(store, THU, 1, "2026-11-27T15:00:00+00:00")
    assert previous_brief(store, FRI, et(FRI, "06:15")) == PreviousBrief(WED, et(WED, "06:15"))
    assert previous_brief(store, FRI, et(FRI, "11:00")) == PreviousBrief(WED, et(WED, "06:15"))


def test_only_the_lookback_window_is_read(tmp_path: Path) -> None:
    store = LocalBackend(tmp_path / "data")
    _archive(store, date(2026, 11, 20), 1, "2026-11-20T11:15:00+00:00")
    # a month boundary inside the window (two listings) and a brief outside it
    assert previous_brief(store, date(2026, 12, 1), et(date(2026, 12, 1))) is None
    assert previous_brief(store, TUE, et(TUE)) == PreviousBrief(
        date(2026, 11, 20), et(date(2026, 11, 20), "06:15")
    )


class FailingGet(LocalBackend):
    """A store whose read of one key fails (a single-object GET failure); listing works."""

    def __init__(self, root: Path, bad: str) -> None:
        super().__init__(root)
        self.bad = bad

    def get_bytes(self, key: str) -> bytes:
        if key == self.bad:
            raise OSError("synthetic read failure")
        return super().get_bytes(key)


def test_an_unreadable_latest_brief_falls_back_and_never_uses_an_older_one(
    tmp_path: Path,
) -> None:
    # round-2 review B1: the most recent day with an archived brief decides. If its brief
    # cannot be used, the caller falls back to the scheduled previous session; walking back to
    # an older brief would rank everything since then a second time
    root = tmp_path / "data"
    store = LocalBackend(root)
    _archive(store, WED, 1, "2026-11-25T11:15:00+00:00")
    _archive(store, THU, 1, "2026-11-26T11:15:00+00:00")
    assert previous_brief(store, FRI, et(FRI, "06:15")) == PreviousBrief(THU, et(THU, "06:15"))
    failing = FailingGet(root, report_key(THU, 1, "model.json"))
    assert previous_brief(failing, FRI, et(FRI, "06:15")) is None  # a read that fails once
    store.put_bytes(report_key(THU, 2, "model.json"), b"{not json")
    assert previous_brief(store, FRI, et(FRI, "06:15")) is None  # malformed JSON
    store.put_bytes(report_key(THU, 3, "model.json"), json.dumps({"note": None}).encode())
    assert previous_brief(store, FRI, et(FRI, "06:15")) is None  # no report time

    class Broken(LocalBackend):
        def list(self, prefix: str) -> list[str]:
            raise OSError("synthetic listing failure")

    assert previous_brief(Broken(root), FRI, et(FRI, "06:15")) is None


def test_a_read_failure_never_ranks_a_print_a_second_time(tmp_path: Path) -> None:
    # the reviewer's scenario: briefs archived Fri 13 and Mon 16 Nov at 06:19; a Friday par print
    # stored Fri 18:30 was ranked in Monday's email. On Tuesday the read of Monday's brief fails:
    # Tuesday falls back to Monday at its own clock time, never to Friday's brief
    fri, mon, tue = date(2026, 11, 13), date(2026, 11, 16), date(2026, 11, 17)
    w = World(tmp_path / "w")
    tsy = {"source": "treasury", "dataset": "par_curve", "field": "yield", "unit": "pct"}
    w.observations(
        [
            daily("UST_10Y", date(2026, 11, 12), 4.05, **tsy),
            daily("UST_10Y", fri, 4.20, ingested_at=et(fri, "18:30"), **tsy),
        ]
    )
    for d in (fri, mon):
        _archive(w.store, d, 1, et(d, "06:19").isoformat())
    failing = FailingGet(w.store.root, report_key(mon, 1, "model.json"))
    previous = previous_brief(failing, tue, et(tue, "06:19"))
    assert previous is None
    model = BriefModel.from_store(
        w.connect(), w.config, tue, et(tue, "06:19"), previous_brief=previous
    )
    assert model.previous_brief == et(mon, "06:19")
    ust = next(r for r in model.rows() if r.instrument_id == "UST_10Y")
    assert ust.change is not None
    assert not ust.change.rankable


def test_a_late_rerun_of_an_earlier_day_never_hides_that_days_brief(tmp_path: Path) -> None:
    # round-2 review N1: per day, the newest version written by the cut, not the newest overall.
    # Thursday ran at 06:15 and was re-run on Friday at 10:00
    store = LocalBackend(tmp_path / "data")
    _archive(store, WED, 1, "2026-11-25T11:15:00+00:00")
    _archive(store, THU, 1, "2026-11-26T11:15:00+00:00")
    _archive(store, THU, 2, "2026-11-27T15:00:00+00:00")
    assert previous_brief(store, FRI, et(FRI, "06:15")) == PreviousBrief(THU, et(THU, "06:15"))
    assert previous_brief(store, FRI, et(FRI, "11:00")) == PreviousBrief(THU, et(THU, "06:15"))


def test_after_a_late_rerun_the_email_and_the_dashboard_agree(tmp_path: Path) -> None:
    from app.components import data

    store = LocalBackend(tmp_path / "data")
    w = World(tmp_path / "w")
    config = w.config.model_copy(
        update={"storage": w.config.storage.model_copy(update={"local_root": str(store.root)})}
    )
    _archive(store, WED, 1, "2026-11-25T11:15:00+00:00")
    _archive(store, THU, 1, "2026-11-26T11:15:00+00:00")
    _archive(store, FRI, 1, "2026-11-27T11:15:00+00:00")
    _archive(store, THU, 2, "2026-11-27T15:00:00+00:00")  # Thursday re-run, Friday 10:00
    at = et(FRI, "06:15")
    email = BriefModel.from_store(
        w.connect(), w.config, FRI, at, previous_brief=previous_brief(store, FRI, at)
    )
    assert email.previous_brief == et(THU, "06:15")
    assert "since the Thu 06:15 brief" in render_html(email)
    snap = data.build_snapshot(config, {}, et(FRI, "12:00"))
    assert snap.brief_time == at
    assert snap.model.previous_brief == email.previous_brief
    # a Friday re-run after the late Thursday re-run reproduces the original Friday ranking
    late = et(FRI, "11:00")
    rerun = BriefModel.from_store(
        w.connect(), w.config, FRI, late, previous_brief=previous_brief(store, FRI, late)
    )
    assert rerun.previous_brief == et(THU, "06:15")
    assert "since the Thu 06:15 brief" in render_html(rerun)


def test_the_dashboard_heading_never_names_an_older_brief_past_an_unreadable_one(
    tmp_path: Path,
) -> None:
    # round-3 review nit: the most recent day decides for the heading too. Saturday's page with
    # Friday's brief unreadable names no brief (not Thursday's), and falls back to the schedule
    from app.components import data

    store = LocalBackend(tmp_path / "data")
    config = World(tmp_path).config
    config = config.model_copy(
        update={"storage": config.storage.model_copy(update={"local_root": str(store.root)})}
    )
    sat = date(2026, 11, 28)
    _archive(store, THU, 1, "2026-11-26T11:20:00+00:00")
    store.put_bytes(report_key(FRI, 1, "model.json"), b"{not json")
    snap = data.build_snapshot(config, {}, et(sat, "12:00"))
    assert snap.archived is None
    assert snap.brief_time == et(sat, "06:15")
    assert snap.model.previous_brief == et(FRI, "06:15")


def test_the_dashboard_falls_back_when_the_latest_brief_is_unreadable(tmp_path: Path) -> None:
    from app.components import data

    store = LocalBackend(tmp_path / "data")
    config = World(tmp_path).config
    config = config.model_copy(
        update={"storage": config.storage.model_copy(update={"local_root": str(store.root)})}
    )
    _archive(store, TUE, 1, "2026-11-24T11:15:00+00:00")
    store.put_bytes(report_key(WED, 1, "model.json"), b"{not json")
    _archive(store, THU, 1, "2026-11-26T11:20:00+00:00")
    snap = data.build_snapshot(config, {}, et(THU, "12:00"))
    assert snap.brief_time == et(THU, "06:20")
    # the scheduled previous session at the page's clock time, never Tuesday's 06:15 brief
    assert snap.model.previous_brief == et(WED, "06:20")


def test_the_morning_job_anchors_to_the_brief_that_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # never a live call here
    w = World(tmp_path / "w")
    w.observations(monday_rows())
    ctx = _ctx(w.config, w.store, "RUNPREV", MON)
    build, _ = report_steps(NullNotifier())
    prefix = "reports/date=2026-11-16"
    # no brief archived: the previous session at the scheduled time (Friday 07:00 here)
    build(ctx)
    first = BriefModel.from_json(w.store.get_bytes(f"{prefix}/v1/model.json").decode())
    assert first.previous_brief == et(date(2026, 11, 13), "07:00")
    # Friday's brief ran at 06:40 and was archived: that is the brief Monday's follows, and a
    # re-run on Monday never follows Monday's own first run
    _archive(w.store, date(2026, 11, 13), 1, "2026-11-13T11:40:00+00:00")
    build(ctx)
    again = BriefModel.from_json(w.store.get_bytes(f"{prefix}/v2/model.json").decode())
    assert again.previous_brief == et(date(2026, 11, 13), "06:40")


def test_the_dashboard_follows_the_brief_that_ran(tmp_path: Path) -> None:
    from app.components import data

    store = LocalBackend(tmp_path / "data")
    config = World(tmp_path).config
    config = config.model_copy(
        update={"storage": config.storage.model_copy(update={"local_root": str(store.root)})}
    )
    _archive(store, WED, 1, "2026-11-25T11:15:00+00:00")
    _archive(store, FRI, 1, "2026-11-27T11:20:00+00:00")
    # no Thanksgiving brief ran: Friday's page follows Wednesday's, as Friday's email did
    snap = data.build_snapshot(config, {}, et(FRI, "12:00"))
    assert snap.brief_time == et(FRI, "06:20")
    assert snap.model.previous_brief == et(WED, "06:15")
    _archive(store, THU, 1, "2026-11-26T11:15:00+00:00")
    snap = data.build_snapshot(config, {}, et(FRI, "12:00"))
    assert snap.model.previous_brief == et(THU, "06:15")
