"""The "Heavy tests run on" card on the CI tab: its data file and its markup."""

import json

import board
import ci_view
import pytest
from starlette.testclient import TestClient

GOOD = {
    "where": "GitHub", "minutes_left": 2100, "limit": 3000,
    "checked": "2030-01-05T12:00:00+00:00",
}
CHECKED = 1893844800.0
NOW = CHECKED + 3600


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(ci_view.registry, "home", lambda: tmp_path)
    return tmp_path


def _write(home, data):
    (home / "ci-minutes.json").write_text(data if isinstance(data, str) else json.dumps(data))


def test_reads_the_file(home):
    _write(home, GOOD)
    out = ci_view.heavy_tests(now=lambda: NOW)
    assert out == {
        "where": "GitHub", "left": 2100, "limit": 3000, "checked_ts": CHECKED, "old": False,
    }
    assert ci_view.heavy_tests(now=lambda: NOW + 40 * 3600)["old"] is True


@pytest.mark.parametrize("data", [
    "not json", "[]", {}, {**GOOD, "where": "<b>x</b>"}, {**GOOD, "minutes_left": "9"},
    {**GOOD, "minutes_left": -1}, {**GOOD, "limit": True}, {**GOOD, "checked": "soon"},
])
def test_bad_file_means_no_card(home, data):
    _write(home, data)
    assert ci_view.heavy_tests() is None


def test_no_file_means_no_card(home):
    assert ci_view.heavy_tests() is None


def test_api_adds_it_only_when_there(home, monkeypatch):
    monkeypatch.setattr(ci_view, "get_ci", lambda: {"repos": []})
    client = TestClient(board.app, base_url="http://localhost:8791")
    assert "heavy_tests" not in client.get("/api/ci").json()
    _write(home, GOOD)
    assert client.get("/api/ci").json()["heavy_tests"]["left"] == 2100
    assert "heavyTestsHtml(d.heavy_tests)" in client.get("/").text
