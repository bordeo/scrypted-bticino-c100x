"""Seasonal day/night placeholders, crop math, and snapshot sizing."""

from __future__ import annotations

import io
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from c100x.assets import (
    CITOFONO_PLACEHOLDER_PATH,
    PLACEHOLDER_SIZE,
    SEASONS,
    load_placeholder_jpeg,
    placeholder_path,
)
from c100x.snapshot import (
    choose_placeholder_jpeg,
    cover_crop_box,
    fit_within_long_side,
    meteorological_season,
    parse_picture_size,
    render_snapshot_jpeg,
    resize_jpeg_cover,
)
from c100x.sun import DEFAULT_TIMEZONE, is_daylight, solar_events

_SEASONAL_FILES = [
    placeholder_path(season, night=night)
    for season in SEASONS
    for night in (False, True)
]


def test_placeholder_seasonal_assets_exist() -> None:
    for path in _SEASONAL_FILES:
        assert path.is_file(), path
        blob = path.read_bytes()
        assert blob.startswith(b"\xff\xd8\xff") and blob.endswith(b"\xff\xd9")
        assert 20_000 < len(blob) < 400_000
        with Image.open(path) as img:
            assert img.size == PLACEHOLDER_SIZE == (1280, 720)
    # Old single day/night pair must not ship.
    assets = CITOFONO_PLACEHOLDER_PATH.parent
    assert not (assets / "placeholder_day.jpg").exists()
    assert not (assets / "placeholder_night.jpg").exists()


def test_meteorological_season_examples() -> None:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    assert meteorological_season(date(2026, 11, 20), tz_name=DEFAULT_TIMEZONE) == "autumn"
    assert meteorological_season(datetime(2026, 11, 20, 16, 0, tzinfo=tz)) == "autumn"
    assert meteorological_season(date(2026, 1, 10), tz_name=DEFAULT_TIMEZONE) == "winter"
    assert meteorological_season(datetime(2026, 1, 10, 12, 0, tzinfo=tz)) == "winter"


def test_meteorological_season_boundaries() -> None:
    assert meteorological_season(date(2026, 3, 1)) == "spring"
    assert meteorological_season(date(2026, 5, 31)) == "spring"
    assert meteorological_season(date(2026, 6, 1)) == "summer"
    assert meteorological_season(date(2026, 8, 31)) == "summer"
    assert meteorological_season(date(2026, 9, 1)) == "autumn"
    assert meteorological_season(date(2026, 11, 30)) == "autumn"
    assert meteorological_season(date(2026, 12, 1)) == "winter"
    assert meteorological_season(date(2026, 2, 28)) == "winter"


def test_cover_crop_box_wider_source() -> None:
    left, top, right, bottom = cover_crop_box(1920, 1080, 800, 800)
    assert top == 0 and bottom == 1080
    assert right - left == 1080
    assert left == (1920 - 1080) // 2


def test_cover_crop_box_taller_source() -> None:
    # Landscape 16:9 into portrait → crop sides.
    left, top, right, bottom = cover_crop_box(1280, 720, 720, 1280)
    assert top == 0 and bottom == 720
    crop_w = right - left
    assert abs(crop_w / 720 - 720 / 1280) < 0.02


def test_cover_crop_box_landscape_to_self_is_identity() -> None:
    assert cover_crop_box(1280, 720, 1280, 720) == (0, 0, 1280, 720)


def test_fit_within_long_side_caps_1280() -> None:
    assert fit_within_long_side(640, 480) == (640, 480)
    w, h = fit_within_long_side(2560, 1440)
    assert max(w, h) == 1280
    assert abs(w / h - 2560 / 1440) < 0.02


def test_parse_picture_size() -> None:
    assert parse_picture_size(None) is None
    assert parse_picture_size({"picture": {"width": 320, "height": 240}}) == (320, 240)
    assert parse_picture_size({"width": 100, "height": 0}) is None


def test_resize_jpeg_cover_matches_requested_size() -> None:
    raw = load_placeholder_jpeg(night=False, season="autumn")
    out = resize_jpeg_cover(raw, 320, 240)
    with Image.open(io.BytesIO(out)) as img:
        assert img.size == (320, 240)
        assert img.format == "JPEG"


def test_render_1280x720_is_landscape_no_crop() -> None:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    out = render_snapshot_jpeg(
        when=datetime(2026, 11, 20, 12, 0, tzinfo=tz),
        options={"picture": {"width": 1280, "height": 720}},
    )
    with Image.open(io.BytesIO(out)) as img:
        assert img.size == (1280, 720)
        assert img.format == "JPEG"
    assert cover_crop_box(1280, 720, 1280, 720) == (0, 0, 1280, 720)


def test_render_720x1280_cover_crops_landscape() -> None:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    out = render_snapshot_jpeg(
        when=datetime(2026, 11, 20, 12, 0, tzinfo=tz),
        options={"picture": {"width": 720, "height": 1280}},
    )
    with Image.open(io.BytesIO(out)) as img:
        assert img.size == (720, 1280)
        assert img.format == "JPEG"


def test_render_default_returns_seasonal_landscape() -> None:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    # 21 June is meteorological summer; noon is daylight in Peraga.
    when = datetime(2024, 6, 21, 12, 0, tzinfo=tz)
    out = render_snapshot_jpeg(when=when)
    assert out == load_placeholder_jpeg(night=False, season="summer")
    with Image.open(io.BytesIO(out)) as img:
        assert img.size == (1280, 720)


def test_solar_events_peraga_summer_winter() -> None:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    rise, set_ = solar_events(datetime(2024, 6, 21).date())
    assert rise.astimezone(tz).hour <= 6
    assert set_.astimezone(tz).hour >= 20
    rise_w, set_w = solar_events(datetime(2024, 12, 21).date())
    assert rise_w.astimezone(tz).hour >= 7
    assert set_w.astimezone(tz).hour <= 17


def test_is_daylight_noon_vs_midnight() -> None:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    noon = datetime(2024, 6, 21, 12, 0, tzinfo=tz)
    midnight = datetime(2024, 6, 21, 0, 30, tzinfo=tz)
    assert is_daylight(noon) is True
    assert is_daylight(midnight) is False


def test_choose_placeholder_switches_day_night() -> None:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    day = choose_placeholder_jpeg(when=datetime(2024, 6, 21, 12, 0, tzinfo=tz))
    night = choose_placeholder_jpeg(when=datetime(2024, 6, 21, 0, 30, tzinfo=tz))
    assert day == load_placeholder_jpeg(night=False, season="summer")
    assert night == load_placeholder_jpeg(night=True, season="summer")


def test_choose_placeholder_uses_season() -> None:
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    autumn = choose_placeholder_jpeg(when=datetime(2026, 11, 20, 12, 0, tzinfo=tz))
    winter = choose_placeholder_jpeg(when=datetime(2026, 1, 10, 12, 0, tzinfo=tz))
    assert autumn == load_placeholder_jpeg(night=False, season="autumn")
    assert winter == load_placeholder_jpeg(night=False, season="winter")
    assert autumn != winter


@pytest.mark.asyncio
async def test_take_picture_honors_requested_size() -> None:
    from sdk_stub import install as install_sdk

    install_sdk()
    import main as plugin_main

    class FakeStorage:
        def getItem(self, key):
            return None

        def setItem(self, key, value):
            pass

    plugin = plugin_main.C100XPlugin.__new__(plugin_main.C100XPlugin)
    plugin.storage = FakeStorage()
    device = plugin_main.C100XDoorbell("doorbell", plugin)
    device._last_jpeg = None
    jpeg = await device.takePicture({"picture": {"width": 200, "height": 100}})
    with Image.open(io.BytesIO(jpeg)) as img:
        assert img.size == (200, 100)


@pytest.mark.asyncio
async def test_get_picture_options_advertise_wide() -> None:
    from sdk_stub import install as install_sdk

    install_sdk()
    import main as plugin_main

    class FakeStorage:
        def getItem(self, key):
            return None

        def setItem(self, key, value):
            pass

    plugin = plugin_main.C100XPlugin.__new__(plugin_main.C100XPlugin)
    plugin.storage = FakeStorage()
    device = plugin_main.C100XDoorbell("doorbell", plugin)
    opts = await device.getPictureOptions()
    assert opts[0]["picture"] == {"width": 1280, "height": 720}
    assert opts[0]["canResize"] is True


@pytest.mark.asyncio
async def test_take_picture_default_is_wide_16x9() -> None:
    from sdk_stub import install as install_sdk

    install_sdk()
    import main as plugin_main

    class FakeStorage:
        def getItem(self, key):
            return None

        def setItem(self, key, value):
            pass

    plugin = plugin_main.C100XPlugin.__new__(plugin_main.C100XPlugin)
    plugin.storage = FakeStorage()
    device = plugin_main.C100XDoorbell("doorbell", plugin)
    device._last_jpeg = None
    jpeg = await device.takePicture(None)
    with Image.open(io.BytesIO(jpeg)) as img:
        assert img.size == (1280, 720)
