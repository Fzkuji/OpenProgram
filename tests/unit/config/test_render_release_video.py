"""Unit tests for scripts.publishing.render_release_video."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.publishing.render_release_video import (
    REPO_ROOT,
    _rewrite_media_urls,
    build_default_plan,
    scene_midpoints,
    validate_plan,
)


def test_build_default_plan_v1_15_0_is_bounded_and_valid() -> None:
    plan = build_default_plan("v1.15.0", repo_root=REPO_ROOT)
    validate_plan(plan)

    scenes = plan["scenes"]
    assert scenes[0]["type"] == "intro"
    assert scenes[-1]["type"] == "outro"
    assert 3 <= len(scenes) - 2 <= 4

    total_duration = sum(float(s["duration"]) for s in scenes)
    assert 15.0 <= total_duration <= 30.0
    assert plan["tag"] == "v1.15.0"
    assert "commits" in plan["velocity"]


def test_validate_plan_rejects_bad_scene_type_and_non_positive_duration() -> None:
    with pytest.raises(ValueError, match="invalid type"):
        validate_plan({"tag": "v1.15.0", "scenes": [{"type": "bogus", "duration": 3.0}]})

    with pytest.raises(ValueError, match="duration must be > 0"):
        validate_plan({"tag": "v1.15.0", "scenes": [{"type": "intro", "duration": 0}]})


def test_validate_plan_accepts_existing_media_and_rejects_missing_media(tmp_path: Path) -> None:
    img = tmp_path / "shot.png"
    img.write_bytes(b"fake-png")

    good = {
        "tag": "v1.15.0",
        "scenes": [
            {"type": "intro", "duration": 3.5},
            {"type": "window", "duration": 4.5, "media": str(img), "camera": [[0.0, 1.0, 0, 0], [1.0, 1.1, -20, 5]]},
            {"type": "outro", "duration": 3.5},
        ],
    }
    validate_plan(good)
    assert scene_midpoints(good) == [1.75, 5.75, 9.75]

    bad = {
        "tag": "v1.15.0",
        "scenes": [{"type": "window", "duration": 4.0, "media": str(tmp_path / "missing.png")}],
    }
    with pytest.raises(FileNotFoundError, match="media file not found"):
        validate_plan(bad)


def test_directory_media_expansion_and_camera_validation(tmp_path: Path) -> None:
    frames_dir = tmp_path / "wb_frames"
    frames_dir.mkdir()
    for i in (2, 1):
        (frames_dir / f"{i:04d}.jpg").write_bytes(b"jpg")

    plan = {
        "tag": "v1.15.0",
        "scenes": [
            {"type": "window", "duration": 5.0, "media": str(frames_dir)},
        ],
    }
    validate_plan(plan)
    rewritten, media_map = _rewrite_media_urls(plan)
    assert rewritten["scenes"][0]["media"] == ["/media/0.jpg", "/media/1.jpg"]
    assert media_map["/media/0.jpg"].name == "0001.jpg"
    assert media_map["/media/1.jpg"].name == "0002.jpg"

    with pytest.raises(ValueError, match="camera\\[0\\] must be"):
        validate_plan({
            "tag": "v1.15.0",
            "scenes": [{"type": "window", "duration": 4.0, "camera": [[0.0, 1.0]]}],
        })
