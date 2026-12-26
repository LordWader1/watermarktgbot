"""Unit tests for filename renaming helpers and pending rename state."""

import asyncio
import time
from types import SimpleNamespace

from bot.handlers import video as video_handler
from bot.utils.helpers import (
    MAX_FILENAME_STEM_LENGTH,
    build_default_output_names,
    build_renamed_filenames,
)


def test_build_renamed_filenames_without_extension() -> None:
    names, err = build_renamed_filenames("My Episode 01", "raw_vid.mkv")
    assert err is None
    assert names is not None
    assert names.display_name == "My Episode 01.mp4"
    assert names.disk_input_name == "in_My_Episode_01.mkv"
    assert names.disk_output_name == "out_My_Episode_01.mp4"


def test_build_renamed_filenames_strips_video_extension() -> None:
    names, err = build_renamed_filenames("My.Video.MKV", "clip.avi")
    assert err is None
    assert names is not None
    assert names.display_name == "My.Video.mp4"
    assert names.disk_input_name == "in_My.Video.avi"
    assert names.disk_output_name == "out_My.Video.mp4"


def test_build_renamed_filenames_keeps_non_extension_dots() -> None:
    names, err = build_renamed_filenames("Dr. Strange 2", "movie.mp4")
    assert err is None
    assert names is not None
    assert names.display_name == "Dr. Strange 2.mp4"
    assert names.disk_input_name == "in_Dr._Strange_2.mp4"
    assert names.disk_output_name == "out_Dr._Strange_2.mp4"


def test_build_renamed_filenames_cleans_illegal_chars_and_paths() -> None:
    names, err = build_renamed_filenames('Ep 1: The "Start" / Part 2?', "vid.mp4")
    assert err is None
    assert names is not None
    assert names.display_name == "Ep 1 The Start Part 2.mp4"
    assert "/" not in names.disk_input_name
    assert "\\" not in names.disk_input_name
    assert names.disk_input_name != names.disk_output_name


def test_build_renamed_filenames_non_ascii_safe_disk_names() -> None:
    names, err = build_renamed_filenames("मेरा वीडियो", "clip.mkv")
    assert err is None
    assert names is not None
    assert names.display_name == "मेरा वीडियो.mp4"
    assert names.disk_input_name == "in_video.mkv"
    assert names.disk_output_name == "out_video.mp4"


def test_build_renamed_filenames_rejects_invalid_and_too_long() -> None:
    for bad in ("", "   ", "///", "...", ".mp4", "   .mkv", "..mp4", "... .mkv"):
        names, err = build_renamed_filenames(bad, "clip.mp4")
        assert names is None
        assert err is not None

    too_long = "a" * (MAX_FILENAME_STEM_LENGTH + 1)
    names, err = build_renamed_filenames(too_long, "clip.mp4")
    assert names is None
    assert err is not None


def test_build_default_output_names() -> None:
    names = build_default_output_names("sample_clip.mkv")
    assert names.display_name == "sample_clip.mp4"
    assert names.disk_input_name == "in_sample_clip.mkv"
    assert names.disk_output_name == "out_sample_clip.mp4"


def test_pending_rename_cancel_and_ttl_expiry() -> None:
    class FakeMsg:
        def __init__(self) -> None:
            self.edited_text: str | None = None

        async def edit_text(self, text: str) -> None:
            self.edited_text = text

    async def scenario() -> None:
        video_handler._pending_renames.clear()
        try:
            prompt = FakeMsg()
            video_handler._pending_renames[42] = video_handler.PendingRename(
                user_id=42,
                chat_id=42,
                source_message=SimpleNamespace(id=1),
                prompt_message=prompt,
                original_name="old.mp4",
                file_size=1024,
            )
            assert video_handler.get_pending_rename(42) is not None
            assert await video_handler.cancel_pending_rename(42) is True
            assert prompt.edited_text is not None
            assert video_handler.get_pending_rename(42) is None
            assert await video_handler.cancel_pending_rename(42) is False

            # Expired entry is pruned automatically
            video_handler._pending_renames[99] = video_handler.PendingRename(
                user_id=99,
                chat_id=99,
                source_message=SimpleNamespace(id=2),
                prompt_message=FakeMsg(),
                original_name="stale.mp4",
                file_size=1024,
                created_at=time.monotonic() - (video_handler.PENDING_RENAME_TTL_SECONDS + 10),
            )
            assert video_handler.get_pending_rename(99) is None
        finally:
            video_handler._pending_renames.clear()

    asyncio.run(scenario())
