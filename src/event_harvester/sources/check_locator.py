"""Find the box a bot check wants pressed, by looking at the browser's window.

The alternative to a position measured by hand (a source's
``bot_check_click``). The SAM locator service (``services/locator``) is asked
where the things a source names are on a picture of the window; which of its
answers is the box to press is decided **here**, by a rule the source states
in ``bot_check_find``::

    {"box": "checkbox", "beside": "logo"}

``box`` is what to press. ``beside`` narrows it: only a ``box`` with a
``beside`` to its right in the same row counts. That is the shape of the
widget the checks seen so far use (a square box, the words, the vendor's logo)
and it is what tells that box from every other checkbox on the screen.

**Measured 2026-12-08** on a picture of ``erobay``'s check: "checkbox" came
back three times (the check's box, 0.85; a checkbox in a bubble of Chrome's
own, 0.83; a window button, 0.64). Only the first has a "logo" to its right in
its row, and its centre was 49,424 against the 48,423 measured by hand. The
logo itself scored 0.56, which is why the two things have different floors.

The answer has to be one box. None, or more than one, is a failure with the
reason (:class:`LocateFailed`): a press aimed at a guess is worse than no
press. The model does not read, so nothing here can ask for "the box that says
verify"; see the service's docstring for what it was measured not to do.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from pathlib import Path

#: The least score a ``box`` may have, and the least a ``beside``.
BOX_MIN_SCORE = 0.5
BESIDE_MIN_SCORE = 0.3
#: A box to press is small. Anything with a side over this is something else.
BOX_MAX_SIDE_PX = 64
#: How far to the right of the box its ``beside`` may start.
BESIDE_MAX_GAP_PX = 400
#: Seconds one look may take. On the CPU it is about 40.
TIMEOUT_S = 180


class LocateFailed(RuntimeError):
    """The box was not found. The message is the reason."""


def _spec(find) -> tuple[str, str | None]:
    if (not isinstance(find, dict) or not isinstance(find.get("box"), str)
            or not find["box"].strip()
            or not isinstance(find.get("beside", ""), str)):
        raise LocateFailed(
            f"bot_check_find must be {{\"box\": phrase}} with an optional \"beside\": {find!r}"
        )
    return find["box"].strip(), (find.get("beside") or "").strip() or None


def choose(found: dict, find) -> tuple[tuple[int, int], str]:
    """The one box ``find`` describes among the locator's answers.

    ``found`` maps each phrase to ``[{"score", "box": [x1, y1, x2, y2]}, ...]``.
    Returns its centre and a description of what was chosen. Raises
    :class:`LocateFailed` when there is not exactly one.
    """
    box_phrase, beside_phrase = _spec(find)
    boxes = [
        hit for hit in found.get(box_phrase) or []
        if hit["score"] >= BOX_MIN_SCORE
        and hit["box"][2] - hit["box"][0] <= BOX_MAX_SIDE_PX
        and hit["box"][3] - hit["box"][1] <= BOX_MAX_SIDE_PX
    ]
    seen = f"{len(boxes)} {box_phrase}(es)"
    chosen = [(hit, None) for hit in boxes]
    if beside_phrase:
        anchors = [hit for hit in found.get(beside_phrase) or []
                   if hit["score"] >= BESIDE_MIN_SCORE]
        chosen = []
        for hit in boxes:
            x1, y1, x2, y2 = hit["box"]
            for anchor in anchors:
                ax1, ay1, _ax2, ay2 = anchor["box"]
                in_row = max(y1, ay1) < min(y2, ay2)
                if in_row and 0 <= ax1 - x2 <= BESIDE_MAX_GAP_PX:
                    chosen.append((hit, anchor))
                    break
        seen += f" and {len(anchors)} {beside_phrase}(s)"
    if len(chosen) != 1:
        wanted = box_phrase + (f" with a {beside_phrase} to its right" if beside_phrase else "")
        raise LocateFailed(f"{len(chosen)} {wanted} on the window ({seen} seen)")
    hit, anchor = chosen[0]
    x1, y1, x2, y2 = hit["box"]
    what = f"{box_phrase} {hit['score']:.2f}"
    if anchor is not None:
        what += f" beside {beside_phrase} {anchor['score']:.2f}"
    return (round((x1 + x2) / 2), round((y1 + y2) / 2)), what


def locate(image_path: str, find, url: str | None = None) -> tuple[tuple[int, int], str]:
    """Where in the picture at ``image_path`` the box ``find`` describes is.

    ``(point, description)``; the point is in the picture's pixels. ``url``
    defaults to event_tool's config (``EH_LOCATOR_URL``). Raises
    :class:`LocateFailed` for a locator that is not configured, not reachable
    or failed, and for an answer that is not exactly one box.
    """
    box_phrase, beside_phrase = _spec(find)
    if url is None:
        from event_harvester.config import load_config

        url = load_config().web.locator
    if not url:
        raise LocateFailed("no locator is configured (EH_LOCATOR_URL)")
    body = json.dumps({
        "image": base64.b64encode(Path(image_path).read_bytes()).decode(),
        "prompts": [phrase for phrase in (box_phrase, beside_phrase) if phrase],
        "threshold": min(BOX_MIN_SCORE, BESIDE_MIN_SCORE),
    }).encode()
    request = urllib.request.Request(
        f"{url.rstrip('/')}/locate", body, {"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # noqa: S310 — the configured local service
            answer = json.load(response)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("detail", "")
        except ValueError:
            detail = ""
        raise LocateFailed(f"the locator answered {e.code}: {detail}"[:200]) from None
    except (OSError, ValueError) as e:
        raise LocateFailed(f"the locator at {url} did not answer: {e}"[:200]) from None
    point, what = choose(answer.get("found") or {}, find)
    took = sum((answer.get("seconds") or {}).values())
    return point, f"{what}, {took:.0f}s on {answer.get('device')}"
