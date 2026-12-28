"""Subtitles become paragraphs that can be read and found again in the video."""

from __future__ import annotations

import pytest

from openzim_mcp.transcripts import as_text, clock, paragraphs


def _vtt(*cues: tuple[int, str]) -> str:
    def at(second: int) -> str:
        return f"{second // 3600:02}:{second // 60 % 60:02}:{second % 60:02}.000"

    return "WEBVTT\n\n" + "\n\n".join(
        f"{at(second)} --> {at(second + 2)}\n{text}" for second, text in cues
    )


@pytest.mark.parametrize(
    ("seconds", "shown"), [(0, "0:00"), (65, "1:05"), (600, "10:00"), (3700, "1:01:40")]
)
def test_a_time_is_written_as_a_player_shows_it(seconds: int, shown: str) -> None:
    assert clock(seconds) == shown


def test_a_paragraph_ends_at_the_first_sentence_after_a_minute() -> None:
    cues = [(n * 10, f"Part {n}" + ("." if n in (3, 7) else "")) for n in range(9)]
    said = paragraphs(_vtt(*cues))
    assert [start for start, _ in said] == [0, 80]
    assert said[0][1].endswith("Part 7.")


def test_speech_without_punctuation_still_breaks() -> None:
    said = paragraphs(_vtt(*((n * 10, f"word{n}") for n in range(30))))
    assert [start for start, _ in said] == [0, 120, 240]


def test_a_pause_starts_a_new_paragraph() -> None:
    """So does each title in a chapter list, which has minutes between lines."""
    said = paragraphs(_vtt((0, "Intro"), (14, "Still intro"), (29, "The idea")))
    assert said == [(0, "Intro Still intro"), (29, "The idea")]


def test_rolling_captions_are_not_read_twice() -> None:
    text = _vtt(
        (0, "so today we"), (2, "so today we\nwill look at"), (4, "will look at")
    )
    assert paragraphs(text) == [(0, "so today we will look at")]


def test_only_speech_is_read() -> None:
    text = (
        "WEBVTT - Talk\nKind: captions\n\nSTYLE\n::cue { color: red }\n\n"
        "NOTE 00:00 is the start\n\nintro-1\n00:01.500 --> 00:03.000 line:0\n"
        "<v Ann>Hello&nbsp;<00:00:02.000><c>there</c>\n<c></c>\n"
        "\nNot timed, so not speech\n"
    )
    assert paragraphs(text) == [(1, "Hello there")]


def test_hours_and_windows_line_ends() -> None:
    text = "WEBVTT\r\n\r\n01:00:01.000 --> 01:00:02.000\r\nLate.\r\n"
    assert as_text(paragraphs(text)) == "1:00:01 Late."


@pytest.mark.parametrize("text", ["", "WEBVTT", "not subtitles", "00:00 --> 00:01"])
def test_a_file_with_no_speech_has_no_paragraphs(text: str) -> None:
    assert paragraphs(text) == []


def test_unclosed_tags_do_not_slow_it_down() -> None:
    assert paragraphs("WEBVTT\n\n00:01.000 --> 00:02.000\n" + "<" * 300_000)
