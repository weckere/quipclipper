"""How burned-in subtitles look and what they say (M20): a size, a place, and lines edited
for one export.

The drawing itself is :func:`quipclipper.clip.render_clip_ass`. Edited lines stand in for the
source's own: they are the lines to draw, whole, in the source's seconds, and the subtitle
file is never written to.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

from quipclipper.models import Cue

# Why the options below are refused on their own.
BURN_ALONE = "The burned-in lines' size, position and text go with burned-in subtitles."
# What --burn-size / `burn_size` takes -> how much larger than the usual size it is.
BURN_SIZES = {"small": 0.75, "normal": 1.0, "large": 1.4}
# What --burn-position / `burn_position` takes -> the ASS alignment (centred, both).
BURN_POSITIONS = {"bottom": 2, "top": 8}


@dataclass(frozen=True)
class BurnStyle:
    """The look of burned-in lines; as it stands, the one they have unless asked otherwise."""

    size: str = "normal"
    position: str = "bottom"

    def __post_init__(self) -> None:
        for name, value, known in (("size", self.size, BURN_SIZES),
                                   ("position", self.position, BURN_POSITIONS)):
            if value not in known:
                raise ValueError(f"The burned-in lines' {name} must be one of "
                                 f"{', '.join(known)}, got {value!r}.")

    @property
    def scale(self) -> float:
        return BURN_SIZES[self.size]

    @property
    def alignment(self) -> int:
        return BURN_POSITIONS[self.position]


def burn_style(size: str | None = None, position: str | None = None) -> BurnStyle | None:
    """The style two options ask for; None when neither is given."""
    if not size and not position:
        return None
    return BurnStyle(size or BurnStyle.size, position or BurnStyle.position)


def _json_rows(path: Path) -> list[tuple[float, float, str]]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
        got = [(float(r["start"]), float(r["end"]), r["text"]) for r in rows]
    except (ValueError, KeyError, TypeError):
        got = None
    if got is None or not all(isinstance(text, str) and math.isfinite(s) and math.isfinite(e)
                              for s, e, text in got):
        raise ValueError(f"{path.name} must be a JSON list of lines: "
                         '[{"start": 61.2, "end": 63, "text": "…"}, …], in seconds.')
    return got


def load_burn_lines(path: str | Path) -> list[Cue]:
    """The lines to burn in from ``path``: a subtitle file (SRT, VTT, ASS), or a JSON list
    of ``{start, end, text}``. Line breaks are kept, since they are drawn. ValueError says
    what is wrong with the file."""
    from quipclipper.subtitles import _load_text_subs  # pysubs2, only when asked for

    path = Path(path).expanduser()
    if not path.is_file():
        raise ValueError(f"No file of lines to burn in: {path}")
    try:
        if path.suffix.lower() == ".json":
            rows = _json_rows(path)
        else:
            rows = [(x.start / 1000, x.end / 1000, x.plaintext)
                    for x in _load_text_subs(path, None) if not x.is_comment]
    except OSError as exc:
        raise ValueError(f"Can't read {path}: {exc.strerror or exc}") from None
    cues = [Cue(i, s, e, text.strip()) for i, (s, e, text) in enumerate(rows)]
    if not cues:
        raise ValueError(f"{path.name} holds no lines to burn in.")
    return cues
