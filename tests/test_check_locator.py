"""Choosing the box to press from what the locator saw, and asking it."""

import io
import json
import urllib.error

import pytest

from event_harvester.sources import check_locator
from event_harvester.sources.check_locator import LocateFailed, choose

FIND = {"box": "checkbox", "beside": "logo"}

#: What the locator answered for a picture of erobay's check, 2026-12-08: the
#: check's own box, a checkbox in a bubble of Chrome's, a window button; the
#: vendor's logo in the widget and a tab's icon.
SEEN = {
    "checkbox": [
        {"score": 0.848, "box": [36.6, 411.7, 60.9, 435.8]},
        {"score": 0.83, "box": [635.2, 171.4, 651.5, 187.8]},
        {"score": 0.642, "box": [887.4, 13.7, 898.5, 25.6]},
    ],
    "logo": [
        {"score": 0.557, "box": [245.4, 402.1, 319.5, 429.2]},
        {"score": 0.555, "box": [52.2, 11.6, 66.6, 26.0]},
        {"score": 0.45, "box": [527.0, 12.0, 544.0, 28.0]},
    ],
}


def test_the_checks_own_box_is_the_one_with_the_logo_to_its_right():
    point, what = choose(SEEN, FIND)

    assert point == (49, 424)  # measured by hand: 48, 423
    assert "checkbox 0.85" in what and "logo 0.56" in what


def test_without_the_logo_rule_three_checkboxes_are_not_a_choice():
    with pytest.raises(LocateFailed, match="3 checkbox"):
        choose(SEEN, {"box": "checkbox"})


def test_a_logo_to_the_left_does_not_count():
    """The window button has a tab's icon in its row, 343 px to its left. Read
    either way round, the rule would have picked two boxes."""
    only_the_button = {"checkbox": SEEN["checkbox"][2:], "logo": SEEN["logo"]}

    with pytest.raises(LocateFailed, match="0 checkbox with a logo to its right"):
        choose(only_the_button, FIND)


def test_two_boxes_that_fit_are_refused_not_ranked():
    twice = {
        "checkbox": SEEN["checkbox"][:1] + [{"score": 0.9, "box": [36.0, 611.0, 60.0, 635.0]}],
        "logo": SEEN["logo"][:1] + [{"score": 0.5, "box": [245.0, 602.0, 320.0, 629.0]}],
    }

    with pytest.raises(LocateFailed, match="2 checkbox"):
        choose(twice, FIND)


def test_something_large_or_faint_is_not_a_box_to_press():
    large = {"checkbox": [{"score": 0.9, "box": [30.0, 390.0, 330.0, 455.0]}], "logo": SEEN["logo"]}
    faint = {"checkbox": [{"score": 0.4, "box": [36.6, 411.7, 60.9, 435.8]}], "logo": SEEN["logo"]}

    for found in (large, faint):
        with pytest.raises(LocateFailed, match="0 checkbox"):
            choose(found, FIND)


@pytest.mark.parametrize("find", ["checkbox", {}, {"box": ""}, {"box": "checkbox", "beside": 3}])
def test_a_source_that_does_not_say_what_to_find_is_told(find):
    with pytest.raises(LocateFailed, match="bot_check_find"):
        choose(SEEN, find)


class _Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_locating_sends_the_picture_and_both_phrases(tmp_path, monkeypatch):
    picture = tmp_path / "window.png"
    picture.write_bytes(b"not really a png")
    sent = {}

    def urlopen(request, timeout):
        sent.update(url=request.full_url, body=json.loads(request.data), timeout=timeout)
        return _Answer(json.dumps({
            "found": SEEN, "device": "cpu",
            "seconds": {"load": 10.3, "encode": 24.0, "prompts": 5.3},
        }).encode())

    monkeypatch.setattr(check_locator.urllib.request, "urlopen", urlopen)

    point, what = check_locator.locate(str(picture), FIND, "http://127.0.0.1:4012/")

    assert point == (49, 424)
    assert what.endswith("40s on cpu")
    assert sent["url"] == "http://127.0.0.1:4012/locate"
    assert sent["body"]["prompts"] == ["checkbox", "logo"]
    assert sent["body"]["threshold"] == 0.3  # the fainter of the two floors


def test_no_locator_configured_is_a_reason_not_a_crash(tmp_path):
    with pytest.raises(LocateFailed, match="EH_LOCATOR_URL"):
        check_locator.locate(str(tmp_path / "window.png"), FIND)


def test_a_locator_that_is_down_or_fails_is_a_reason(tmp_path, monkeypatch):
    picture = tmp_path / "window.png"
    picture.write_bytes(b"x")

    def refused(request, timeout):
        raise urllib.error.URLError("Connection refused")

    monkeypatch.setattr(check_locator.urllib.request, "urlopen", refused)
    with pytest.raises(LocateFailed, match="did not answer"):
        check_locator.locate(str(picture), FIND, "http://127.0.0.1:4012")

    def failed(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 500, "x", {},
            io.BytesIO(b'{"error": "locate_failed", "detail": "RuntimeError: out of memory"}'),
        )

    monkeypatch.setattr(check_locator.urllib.request, "urlopen", failed)
    with pytest.raises(LocateFailed, match="answered 500: RuntimeError: out of memory"):
        check_locator.locate(str(picture), FIND, "http://127.0.0.1:4012")
