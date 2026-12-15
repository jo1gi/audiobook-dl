import os
import shutil
import subprocess

import pytest

from audiobookdl import AudiobookMetadata
from audiobookdl.exceptions import FailedCombining
from audiobookdl.output.output import combine_audiofiles, gen_output_location
from audiobookdl.output.download import get_output_audio_format

TEST_DATA = [
    {
        "template": "{author} - {title}",
        "metadata": AudiobookMetadata("The Way of Kings", authors = ["Brandon Sanderson"]),
        "remove_chars": "",
        "output": "Brandon Sanderson - The Way of Kings"
    },
    {
        "template": "{title}",
        "metadata": AudiobookMetadata("The Deal of a Lifetime: A Novella"),
        "remove_chars": ":,.",
        "output": "The Deal of a Lifetime A Novella",
    }
]

def test_gen_output_location():
    for test in TEST_DATA:
        assert gen_output_location(test["template"], test["metadata"], test["remove_chars"]) == test["output"]


def test_gen_output_audio_format_with_option():
    assert get_output_audio_format("m4b", ["file1.mp3","file2.mp3","file3.mp3"]) == ("mp3","m4b")


def test_gen_output_audio_format_without_option():
    assert get_output_audio_format(None, ["file1.mp3","file2.mp3","file3.mp3"]) == ("mp3", "mp3")


def _make_adts(path, freq, seconds=2):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=f={freq}:d={seconds}",
         "-c:a", "aac", "-b:a", "64k", "-f", "adts", str(path)],
        check=True,
    )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_combine_skips_empty_stub_part(tmp_path):
    book = tmp_path / "Book"
    book.mkdir()
    parts = []
    for i, freq in enumerate((300, 400, 500)):
        part = book / f"Part {i}.aac"
        _make_adts(part, freq)
        parts.append(str(part))
    stub = book / "Part 3.aac"
    stub.write_bytes(os.urandom(254))
    parts.append(str(stub))
    out = tmp_path / "Book.aac"
    combine_audiofiles(parts, str(book), str(out))
    assert out.exists() and out.stat().st_size > 0


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_combine_fails_on_large_unreadable_part(tmp_path):
    book = tmp_path / "Book"
    book.mkdir()
    good = book / "Part 0.aac"
    _make_adts(good, 300)
    bad = book / "Part 1.aac"
    bad.write_bytes(os.urandom(20000))
    with pytest.raises(FailedCombining):
        combine_audiofiles([str(good), str(bad)], str(book), str(tmp_path / "Book.aac"))
