"""Static assets shipped with the plugin."""

from __future__ import annotations

from pathlib import Path

_ASSETS = Path(__file__).resolve().parent

SEASONS = ("spring", "summer", "autumn", "winter")
PLACEHOLDER_SIZE = (1280, 720)
CITOFONO_PLACEHOLDER_PATH = _ASSETS / "citofono_placeholder.jpg"


def placeholder_path(season: str, *, night: bool) -> Path:
    """Return the path of a seasonal day/night Casa-tile JPEG."""
    key = season if season in SEASONS else "autumn"
    period = "night" if night else "day"
    return _ASSETS / f"placeholder_{key}_{period}.jpg"


def load_placeholder_jpeg(*, night: bool = False, season: str = "autumn") -> bytes:
    """Return a seasonal day/night Casa-tile JPEG (landscape 16:9)."""
    path = placeholder_path(season, night=night)
    for candidate in (path, CITOFONO_PLACEHOLDER_PATH):
        if candidate.is_file():
            return candidate.read_bytes()
    raise FileNotFoundError(f"Missing snapshot placeholder: {path}")


def load_citofono_placeholder() -> bytes:
    """Backward-compatible alias — prefers autumn day, then legacy."""
    for path in (
        placeholder_path("autumn", night=False),
        CITOFONO_PLACEHOLDER_PATH,
    ):
        if path.is_file():
            return path.read_bytes()
    raise FileNotFoundError("No snapshot placeholder assets found")
