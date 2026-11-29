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

from brief_synth import MON, World, _ctx, et, monday_rows
from deskbrief.query import PreviousBrief
from deskbrief.report.archived import previous_brief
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
    # a manual Thursday run made on Friday at 10:00 came after Friday's 06:15 brief
    store = LocalBackend(tmp_path / "data")
    _archive(store, WED, 1, "2026-11-25T11:15:00+00:00")
    _archive(store, THU, 1, "2026-11-27T15:00:00+00:00")
    assert previous_brief(store, FRI, et(FRI, "06:15")) == PreviousBrief(WED, et(WED, "06:15"))
    assert previous_brief(store, FRI, et(FRI, "11:00")) == PreviousBrief(THU, et(FRI, "10:00"))


def test_only_the_lookback_window_is_read(tmp_path: Path) -> None:
    store = LocalBackend(tmp_path / "data")
    _archive(store, date(2026, 11, 20), 1, "2026-11-20T11:15:00+00:00")
    # a month boundary inside the window (two listings) and a brief outside it
    assert previous_brief(store, date(2026, 12, 1), et(date(2026, 12, 1))) is None
    assert previous_brief(store, TUE, et(TUE)) == PreviousBrief(
        date(2026, 11, 20), et(date(2026, 11, 20), "06:15")
    )


def test_an_unreadable_archive_falls_back_and_never_raises(tmp_path: Path) -> None:
    store = LocalBackend(tmp_path / "data")
    _archive(store, WED, 1, "2026-11-25T11:15:00+00:00")
    store.put_bytes(report_key(THU, 1, "model.json"), b"{not json")
    assert previous_brief(store, FRI, et(FRI, "06:15")) == PreviousBrief(WED, et(WED, "06:15"))
    store.put_bytes(report_key(TUE, 1, "model.json"), json.dumps({"note": None}).encode())
    assert previous_brief(store, WED, et(WED, "06:15")) is None  # no report time: skipped

    class Broken(LocalBackend):
        def list(self, prefix: str) -> list[str]:
            raise OSError("synthetic listing failure")

    assert previous_brief(Broken(tmp_path / "data"), FRI, et(FRI, "06:15")) is None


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
