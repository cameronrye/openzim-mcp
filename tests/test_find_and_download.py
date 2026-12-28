"""``openzim-mcp find`` and ``download``: archives from the Kiwix catalogue."""

from __future__ import annotations

import errno
import hashlib
import io
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Union

import httpx2
import pytest

from openzim_mcp import catalog, main
from openzim_mcp.cli import library
from openzim_mcp.cli.library import download_main, find_main

_BYTES = bytes(range(256)) * 40


def _entry(name: str, flavour: str = "", **more: Any) -> str:
    stem = f"{name}_{flavour}" if flavour else name
    file = more.get("file", f"{stem}_2026-10.zim")
    return f"""<entry>
    <id>urn:uuid:1</id><title>{more.get("title", "Bash &amp; Docs")}</title>
    <summary>{more.get("summary", "Bash documentation")}</summary>
    <language>eng</language><name>{name}</name><flavour>{flavour}</flavour>
    <author><name>DevDocs</name></author>
    <link rel="http://opds-spec.org/image/thumbnail" href="/i" type="image/png"/>
    <link rel="http://opds-spec.org/acquisition/open-access"
          type="application/x-zim" length="{more.get("length", len(_BYTES))}"
          href="{more.get("url", "https://dl.example.org/zim/" + file)}" />
  </entry>"""


class Kiwix:
    """A catalogue and a download server. ``replies`` says how the next go."""

    def __init__(self) -> None:
        self.entries: List[str] = [_entry("devdocs_en_bash")]
        self.total: Optional[int] = None
        self.sha256: Optional[str] = hashlib.sha256(_BYTES).hexdigest()
        self.replies: List[Union[int, Exception, Callable[..., httpx2.Response]]] = []
        self.mirror = "https://mirror.example.org/x.zim"
        self.checksum_at = ""
        self.asked: List[httpx2.Request] = []
        self.ranges: List[Optional[str]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.asked.append(request)
        if request.url.path.endswith("/entries"):
            return self._catalogue(request)
        if request.url.path.endswith(".sha256"):
            if self.checksum_at and request.url.host != "mirror.example.org":
                return httpx2.Response(302, headers={"location": self.checksum_at})
            said = f"{self.sha256}  x.zim\n"
            return httpx2.Response(200 if self.sha256 else 404, text=said)
        if request.url.host != "mirror.example.org":
            return httpx2.Response(302, headers={"location": self.mirror})
        self.ranges.append(request.headers.get("range"))
        reply = self.replies.pop(0) if self.replies else "all"
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            begin = int(re.findall(r"\d+", self.ranges[-1] or "0")[0])
            return reply(begin)
        if isinstance(reply, int) and 400 <= reply < 600:
            return httpx2.Response(reply)
        begin = int(re.findall(r"\d+", self.ranges[-1] or "0")[0])
        if begin >= len(_BYTES):
            return httpx2.Response(416)
        rest = _BYTES[begin:]
        content = _cut(rest, reply) if isinstance(reply, int) else iter([rest])
        place = f"bytes {begin}-{len(_BYTES) - 1}/{len(_BYTES)}"
        headers = {"content-range": place} if begin else {}
        return httpx2.Response(206 if begin else 200, content=content, headers=headers)

    def _catalogue(self, request: httpx2.Request) -> httpx2.Response:
        named = request.url.params.get("name")
        rows = [
            e for e in self.entries if not named or f"</language><name>{named}<" in e
        ]
        rows = rows[: int(request.url.params["count"])]
        total = len(rows) if self.total is None or named else self.total
        return httpx2.Response(
            200,
            text='<?xml version="1.0" encoding="UTF-8"?>\n'
            '<feed xmlns="http://www.w3.org/2005/Atom"><title>All</title>'
            f"<totalResults>{total}</totalResults>{''.join(rows)}</feed>",
        )

    @property
    def query(self) -> Dict[str, str]:
        return dict(self.asked[0].url.params)


def _cut(rest: bytes, after: int) -> Any:
    yield rest[:after]
    raise httpx2.ReadError("connection reset")


def _reply(
    status: int, content: bytes, *, breaks: bool = False, **headers: str
) -> httpx2.Response:
    named = {key.replace("_", "-"): value for key, value in headers.items()}
    body = _cut(content, len(content)) if breaks else iter([content])
    return httpx2.Response(status, content=body, headers=named)


_SIZE = len(_BYTES)
# What mirrors, and what stands between, answer to "go on from 5000".
_ODD = {
    "a page to sign in": lambda begin: _reply(
        200, b"<html>Sign in", content_type="text/html", content_length="13"
    ),
    "a page of no length": lambda begin: _reply(
        200, b"<html>" * 2000, content_type="text/html; charset=utf-8"
    ),
    "another file": lambda begin: _reply(200, b"x" * 99, content_length="99"),
    "nothing": lambda begin: _reply(204, b""),
    "a piece of it": lambda begin: _reply(
        206,
        _BYTES[begin : begin + 100],
        content_range=f"bytes {begin}-{begin + 99}/{_SIZE}",
    ),
    "an early end": lambda begin: _reply(
        206, _BYTES[begin:][:100], content_range=f"bytes {begin}-{_SIZE - 1}/{_SIZE}"
    ),
    "all from the start": lambda begin: _reply(200, _BYTES),
    "all, bit by bit": lambda begin: httpx2.Response(
        200, content=(_BYTES[n : n + 700] for n in range(0, _SIZE, 700))
    ),
    "packed": lambda begin: _reply(200, b"x" * 99, content_encoding="gzip"),
    "an error that looks right": lambda begin: _reply(
        500, b"x" * 99, content_range=f"bytes {begin}-{_SIZE - 1}/{_SIZE}"
    ),
    "all, marked as a piece": lambda begin: _reply(
        206, _BYTES, content_range=f"bytes 0-{_SIZE - 1}/{_SIZE}"
    ),
    "all, and then it breaks": lambda begin: _reply(200, _BYTES[:3000], breaks=True),
    "a later piece": lambda begin: _reply(
        206, _BYTES[7000:], content_range=f"bytes 7000-{_SIZE - 1}/{_SIZE}"
    ),
    "a piece of what": lambda begin: _reply(206, _BYTES[7000:]),
    "a piece of another file": lambda begin: _reply(
        206, b"x" * 100, content_range=f"bytes {begin}-{begin + 99}/{begin + 100}"
    ),
    "a shorter file": lambda begin: _reply(416, b""),
}


@pytest.fixture
def kiwix(monkeypatch: pytest.MonkeyPatch) -> Kiwix:
    server, real = Kiwix(), catalog.connect
    monkeypatch.setattr(
        catalog, "connect", lambda: real(transport=httpx2.MockTransport(server))
    )
    monkeypatch.setattr(catalog.time, "sleep", lambda seconds: None)
    return server


Run = Callable[..., "tuple[int, str, str]"]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str]) -> Run:
    def _run(command: Callable[[List[str]], int], *args: str) -> "tuple[int, str, str]":
        code = command(list(args))
        said = capsys.readouterr()
        return code, said.out, said.err

    return _run


class TestFind:
    def test_what_there_is(self, kiwix: Kiwix, run: Run) -> None:
        kiwix.entries.append(
            _entry(
                "wikipedia_en_all", "maxi", length=123_000_000_000, title="Wikipedia"
            )
        )
        code, out, _ = run(find_main, "bash", "docs")
        assert code == 0
        assert kiwix.query["q"] == "bash docs"
        first, second = out.split("\n")[:2]
        assert first.split() == (
            "devdocs_en_bash 10.0 KB 2026-10 Bash & Docs: Bash documentation".split()
        )
        assert second.startswith("wikipedia_en_all_maxi  114.6 GB  2026-10  Wikipedia")
        assert "openzim-mcp download devdocs_en_bash" in out
        assert "These are" not in out

    def test_what_the_kinds_mean(self, kiwix: Kiwix, run: Run) -> None:
        assert "nopic" not in run(find_main, "bash")[1]
        kiwix.entries = [_entry("w_en_all", "nopic"), _entry("w_en_all", "mini")]
        out = run(find_main, "w")[1]
        assert "nopic: without pictures" in out
        assert "mini: only the start of each article" in out
        assert "maxi" not in out

    @pytest.mark.parametrize("code", ["en", "eng", "EN"])
    def test_a_language_of_two_letters_or_three(
        self, kiwix: Kiwix, run: Run, code: str
    ) -> None:
        run(find_main, "bash", "--language", code, "--category", "other")
        assert kiwix.query["lang"] == "eng"
        assert kiwix.query["category"] == "other"

    @pytest.mark.parametrize("code", ["english", "e1", "e", "ñu"])
    def test_what_is_no_language_code(self, kiwix: Kiwix, run: Run, code: str) -> None:
        with pytest.raises(SystemExit):
            run(find_main, "bash", "--language", code)
        assert not kiwix.asked

    def test_nothing_to_look_for(self, kiwix: Kiwix, run: Run) -> None:
        with pytest.raises(SystemExit):
            run(find_main)
        assert run(find_main, "--language", "fr")[0] == 0
        assert "q" not in kiwix.query

    def test_there_are_more(self, kiwix: Kiwix, run: Run) -> None:
        kiwix.total = 65
        out = run(find_main, "bash", "--limit", "1")[1]
        assert kiwix.query["count"] == "1"
        assert "1 of 65" in out
        kiwix.asked.clear()
        run(find_main, "bash", "--limit", "0")
        assert kiwix.query["count"] == "1"

    def test_none(self, kiwix: Kiwix, run: Run) -> None:
        kiwix.entries = []
        code, out, _ = run(find_main, "first", "aid")
        assert code == 0
        assert "Nothing" in out
        assert "fewer words" in out

    def test_a_name_cannot_steer_the_terminal(self, kiwix: Kiwix, run: Run) -> None:
        kiwix.entries = [_entry("a_en", title="Red \x9b31m\u202e", summary="one\n two")]
        out = run(find_main, "a")[1]
        assert "\x9b" not in out
        assert "\u202e" not in out
        assert "one two" in out

    @pytest.mark.parametrize(
        "broken",
        [
            {"file": "a b_2026-10.zim"},
            {"file": ".hidden_2026-10.zim"},
            {"url": "https://dl.example.org/zim/a%2Fb_2026-10.zim"},
            {"url": "http://dl.example.org/zim/a_2026-10.zim"},
            {"url": "file:///etc/a_2026-10.zim"},
            {"length": "many"},
            {"length": "0"},
        ],
    )
    def test_an_entry_that_is_no_archive(
        self, kiwix: Kiwix, run: Run, broken: Dict[str, str]
    ) -> None:
        kiwix.entries.insert(0, _entry("bad", **broken))
        out = run(find_main, "a")[1]
        assert out.startswith("devdocs_en_bash")

    def test_no_connection(
        self, monkeypatch: pytest.MonkeyPatch, kiwix: Kiwix, run: Run
    ) -> None:
        def down(self: Kiwix, request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("no route to host")

        monkeypatch.setattr(Kiwix, "__call__", down)
        code, out, err = run(find_main, "bash")
        assert code == 1
        assert out == ""
        assert "no route to host" in err

    def test_a_catalogue_that_is_down(
        self, monkeypatch: pytest.MonkeyPatch, kiwix: Kiwix, run: Run
    ) -> None:
        monkeypatch.setattr(
            Kiwix, "__call__", lambda self, request: httpx2.Response(503, text="<a/>")
        )
        assert "503" in run(find_main, "bash")[2]

    @pytest.mark.parametrize("text", ["", "<html>", "<feed></feed", "{}", "<feed/>"])
    def test_a_strange_answer(
        self, monkeypatch: pytest.MonkeyPatch, kiwix: Kiwix, run: Run, text: str
    ) -> None:
        monkeypatch.setattr(
            Kiwix, "__call__", lambda self, request: httpx2.Response(200, text=text)
        )
        code, _, err = run(find_main, "bash")
        assert code == 1
        assert "catalogue" in err


_FILE = "devdocs_en_bash_2026-10.zim"


class TestDownload:
    def test_a_file(self, kiwix: Kiwix, run: Run, tmp_path: Path) -> None:
        folder = tmp_path / "new" / "zim"
        code, out, err = run(download_main, "devdocs_en_bash", "--to", str(folder))
        assert code == 0, err
        assert (folder / _FILE).read_bytes() == _BYTES
        assert [p.name for p in folder.iterdir()] == [_FILE]
        assert "10.0 KB" in out
        assert "checksum matches" in out
        assert "older edition" not in out
        assert f"openzim-mcp {folder}" in out
        # What the mirror sends is counted, so it must not be packed.
        assert kiwix.asked[-1].headers["accept-encoding"] == "identity"
        assert re.match(r"openzim-mcp/\d", kiwix.asked[-1].headers["user-agent"])

    @pytest.mark.parametrize("name", [_FILE, _FILE[:-4], "devdocs_en_bash.zim"])
    def test_by_its_file_name(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, name: str
    ) -> None:
        assert run(download_main, name, "--to", str(tmp_path))[0] == 0
        assert (tmp_path / _FILE).exists()

    def test_an_edition_that_is_gone(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        old = "devdocs_en_bash_2026-07.zim"
        code, _, err = run(download_main, old, "--to", str(tmp_path))
        assert code == 1
        assert _FILE in err
        assert not list(tmp_path.iterdir())

    def test_one_of_several_kinds(self, kiwix: Kiwix, run: Run, tmp_path: Path) -> None:
        kiwix.entries = [_entry("w_en", "maxi"), _entry("w_en", "nopic")]
        code, _, err = run(download_main, "w_en", "--to", str(tmp_path))
        assert code == 1
        assert "w_en_maxi" in err
        assert "w_en_nopic" in err
        assert run(download_main, "w_en_nopic", "--to", str(tmp_path))[0] == 0
        assert [p.name for p in tmp_path.iterdir()] == ["w_en_nopic_2026-10.zim"]

    def test_the_only_kind(self, kiwix: Kiwix, run: Run, tmp_path: Path) -> None:
        kiwix.entries = [_entry("w_en", "maxi")]
        assert run(download_main, "w_en", "--to", str(tmp_path))[0] == 0

    def test_a_kind_there_is_not(self, kiwix: Kiwix, run: Run, tmp_path: Path) -> None:
        kiwix.entries = [_entry("w_en", "maxi")]
        code, _, err = run(download_main, "w_en_mini", "--to", str(tmp_path))
        assert code == 1
        assert "w_en_mini" in err
        assert not list(tmp_path.iterdir())

    def test_one_without_a_kind_beside_one_with(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        kiwix.entries = [_entry("w_en", "maxi"), _entry("w_en")]
        assert run(download_main, "w_en", "--to", str(tmp_path))[0] == 0
        assert [p.name for p in tmp_path.iterdir()] == ["w_en_2026-10.zim"]

    def test_the_home_folder(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        assert run(download_main, "devdocs_en_bash", "--to", "~/zim")[0] == 0
        assert (tmp_path / "zim" / _FILE).exists()

    def test_a_name_nobody_has(self, kiwix: Kiwix, run: Run, tmp_path: Path) -> None:
        code, _, err = run(download_main, "bash", "--to", str(tmp_path / "x"))
        assert code == 1
        assert "openzim-mcp find bash" in err
        assert not (tmp_path / "x").exists()

    def test_several_at_once(self, kiwix: Kiwix, run: Run, tmp_path: Path) -> None:
        kiwix.entries.append(_entry("b_en"))
        code, _, err = run(
            download_main, "nope", "b_en", "devdocs_en_bash", "--to", str(tmp_path)
        )
        # One that fails does not keep the others from coming.
        assert code == 1
        assert "nope" in err
        assert len(list(tmp_path.iterdir())) == 2

    def test_a_broken_connection_is_taken_up_again(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        kiwix.replies = [5000, 503, httpx2.ConnectTimeout("slow"), 100]
        assert run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0] == 0
        assert (tmp_path / _FILE).read_bytes() == _BYTES
        assert kiwix.ranges == [None, *["bytes=5000-"] * 3, "bytes=5100-"]

    def test_a_slow_start_each_time_is_no_dead_connection(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        kiwix.replies = [429, 503, 500, 502, 1000] * 4
        assert run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0] == 0
        assert (tmp_path / _FILE).read_bytes() == _BYTES

    def test_a_dead_connection_is_given_up(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        kiwix.replies = [5000, *[httpx2.ConnectError("no route")] * 50]
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert "no route" in err
        assert "same command" in err
        assert "trying again" in err.lower()
        assert len(kiwix.ranges) < 10
        # What came is kept, under a name the server does not take for an archive.
        assert [p.name for p in tmp_path.iterdir()] == [f"{_FILE}.part"]
        kiwix.replies = []
        assert run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0] == 0
        assert (tmp_path / _FILE).read_bytes() == _BYTES
        assert kiwix.ranges[-1] == "bytes=5000-"

    @pytest.mark.parametrize("odd", _ODD)
    @pytest.mark.parametrize("have", [0, 5000])
    def test_an_odd_answer_costs_nothing(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, odd: str, have: int
    ) -> None:
        part = tmp_path / f"{_FILE}.part"
        if have:
            part.write_bytes(_BYTES[:have])
        kiwix.replies = [_ODD[odd]]
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 0, err
        assert (tmp_path / _FILE).read_bytes() == _BYTES
        assert [p.name for p in tmp_path.iterdir()] == [_FILE]

    @pytest.mark.parametrize(
        "odd", ["a page to sign in", "another file", "nothing", "a shorter file"]
    )
    def test_odd_answers_without_end(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, odd: str
    ) -> None:
        part = tmp_path / f"{_FILE}.part"
        part.write_bytes(_BYTES[:5000])
        kiwix.replies = [_ODD[odd]] * 50
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert "checksum" not in err
        assert "same command" in err
        assert part.read_bytes() == _BYTES[:5000]
        assert len(kiwix.ranges) < 10

    def test_a_mirror_that_sends_too_much(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        sent = []

        def endless(begin: int) -> httpx2.Response:
            def body() -> Any:
                yield _BYTES + b"x"
                # Not really without end, or a mistake would fill the disk.
                for _ in range(100):
                    sent.append(1)
                    yield b"x" * 1000

            return httpx2.Response(200, content=body())

        kiwix.replies = [endless]
        assert run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0] == 0
        assert len(sent) < 3
        assert (tmp_path / _FILE).read_bytes() == _BYTES

    def test_more_than_there_should_be(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        (tmp_path / f"{_FILE}.part").write_bytes(_BYTES + b"x")
        assert run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0] == 0
        assert (tmp_path / _FILE).read_bytes() == _BYTES

    def test_twice_at_the_same_time(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        second: List["tuple[int, str, str]"] = []

        def meanwhile(begin: int) -> httpx2.Response:
            kiwix.replies = []
            second.append(run(download_main, "devdocs_en_bash", "--to", str(tmp_path)))
            return _reply(200, _BYTES)

        kiwix.replies = [meanwhile]
        code = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0]
        assert second[0][0] == 1
        assert "already being downloaded" in second[0][2]
        assert code == 0
        assert (tmp_path / _FILE).read_bytes() == _BYTES

    def test_somebody_else_was_faster(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def take(file: Any) -> None:
            (tmp_path / _FILE).write_bytes(_BYTES)

        monkeypatch.setattr(catalog, "_take", take)
        assert run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0] == 0
        assert not kiwix.ranges
        assert [p.name for p in tmp_path.iterdir()] == [_FILE]

    def test_a_folder_that_has_no_locks(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def unable(*_: Any) -> None:
            raise OSError(45, "Operation not supported")

        monkeypatch.setattr(catalog, "_take", unable)
        assert run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0] == 0

    def test_a_checksum_from_somewhere_else(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        kiwix.checksum_at = "https://mirror.example.org/x.sha256"
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert "checksum" in err
        assert not kiwix.ranges

    def test_stopped_just_before_the_end(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        (tmp_path / f"{_FILE}.part").write_bytes(_BYTES)
        assert run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0] == 0
        assert (tmp_path / _FILE).read_bytes() == _BYTES

    @pytest.mark.parametrize("status", [403, 404])
    def test_a_file_that_is_not_there(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, status: int
    ) -> None:
        kiwix.replies = [status] * 9
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert str(status) in err
        assert len(kiwix.ranges) == 1

    def test_a_wrong_checksum(self, kiwix: Kiwix, run: Run, tmp_path: Path) -> None:
        kiwix.sha256 = "0" * 64
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert "checksum" in err
        assert not list(tmp_path.iterdir())

    @pytest.mark.parametrize("sha256", [None, "<html>"])
    def test_without_a_checksum_nothing_is_fetched(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, sha256: Optional[str]
    ) -> None:
        kiwix.sha256 = sha256
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert "checksum" in err
        assert not kiwix.ranges

    def test_a_disk_that_is_too_small(
        self,
        kiwix: Kiwix,
        run: Run,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        free = len(_BYTES) - 1
        monkeypatch.setattr(
            catalog.shutil, "disk_usage", lambda path: SimpleNamespace(free=free)
        )
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert "free" in err
        assert not kiwix.ranges
        # Less is missing once a part of it is there.
        (tmp_path / f"{_FILE}.part").write_bytes(_BYTES[:1])
        assert run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[0] == 0

    def test_a_disk_that_fails(self, kiwix: Kiwix, run: Run, tmp_path: Path) -> None:
        (tmp_path / "file").write_text("x")
        target = str(tmp_path / "file")
        code, _, err = run(download_main, "devdocs_en_bash", "--to", target)
        assert code == 1
        assert err.startswith("error: ")

    def test_one_that_is_there_already(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        (tmp_path / _FILE).write_bytes(_BYTES)
        code, out, _ = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 0
        assert "already" in out
        assert not kiwix.ranges

    def test_another_file_of_that_name_is_left_alone(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        (tmp_path / _FILE).write_bytes(b"mine")
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert _FILE in err
        assert (tmp_path / _FILE).read_bytes() == b"mine"

    def test_an_older_edition_is_pointed_out(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        old = tmp_path / "devdocs_en_bash_2026-07b.zim"
        old.write_bytes(b"old")
        (tmp_path / "devdocs_en_bash_extra_2026-07.zim").write_bytes(b"other")
        out = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[1]
        assert old.name in out
        assert "extra" not in out
        assert old.exists()

    def test_a_redirect_out_of_https(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        kiwix.mirror = "http://plain.org/x.zim"
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert "https" in err
        assert "plain.org" not in {request.url.host for request in kiwix.asked}

    @pytest.mark.parametrize("mirror", ["https://loop.org/x.zim", "https://[/"])
    def test_a_redirect_to_nowhere(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, mirror: str
    ) -> None:
        kiwix.mirror = mirror
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 1
        assert err.startswith("error: ")

    def test_a_folder_with_a_space(
        self, kiwix: Kiwix, run: Run, tmp_path: Path
    ) -> None:
        folder = tmp_path / "my zims"
        out = run(download_main, "devdocs_en_bash", "--to", str(folder))[1]
        assert f'openzim-mcp "{folder}"' in out

    @pytest.mark.parametrize("name", ["", ".zim", "_2026-10"])
    def test_no_name_at_all(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, name: str
    ) -> None:
        code, _, err = run(download_main, name, "--to", str(tmp_path))
        assert code == 1
        assert "no archive called" in err
        assert not kiwix.asked

    @pytest.mark.skipif(os.name == "nt", reason="Windows takes any name for a home")
    def test_the_home_of_nobody(self, kiwix: Kiwix, run: Run) -> None:
        code, _, err = run(download_main, "devdocs_en_bash", "--to", "~no such user/x")
        assert code == 1
        assert err.startswith("error: ")

    def test_stopping_it(
        self, kiwix: Kiwix, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def stop(*_: Any) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(catalog, "fetch", stop)
        code, _, err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))
        assert code == 130
        assert "same command" in err

    def test_how_far_it_is(self, kiwix: Kiwix, run: Run, tmp_path: Path) -> None:
        err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[2]
        assert "100%" in err
        (tmp_path / _FILE).unlink()
        err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path), "--quiet")[2]
        assert err == ""
        # What was there before counts.
        (tmp_path / _FILE).unlink()
        (tmp_path / f"{_FILE}.part").write_bytes(_BYTES[:9000])
        err = run(download_main, "devdocs_en_bash", "--to", str(tmp_path))[2]
        assert "100%" in err

    @pytest.mark.parametrize(("live", "lines"), [(False, 11), (True, 5)])
    def test_it_is_not_said_too_often(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        live: bool,
        lines: int,
    ) -> None:
        clock = iter(range(1000))
        monkeypatch.setattr(library.time, "monotonic", lambda: next(clock) / 250)
        monkeypatch.setattr(library.sys.stderr, "isatty", lambda: live, raising=False)
        tell = library._teller(400, quiet=False)
        for have in [*range(401), 400, 400]:
            tell(have)
        said = capsys.readouterr().err
        assert said.count("%") == lines
        assert said.count("\r") == (lines - 1 if live else 0)
        assert said.endswith("\n")


class TestAnyTerminal:
    def test_one_that_cannot_show_the_letters(
        self, kiwix: Kiwix, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        kiwix.entries = [_entry("a_ru", title="Собаки", summary="犬")]
        shown = io.BytesIO()
        narrow = io.TextIOWrapper(shown, encoding="cp1252")
        monkeypatch.setattr(sys, "stdout", narrow)
        assert find_main(["a"]) == 0
        narrow.flush()
        assert b"a_ru" in shown.getvalue()

    def test_nobody_listens_any_more(self) -> None:
        # As in `openzim-mcp find | head`, with a real pipe that is closed.
        code = (
            "import sys; from openzim_mcp import catalog; "
            "from openzim_mcp.cli.library import find_main; "
            "catalog.search = lambda *a, **k: ([], 0); "
            "sys.stdin.read(); sys.exit(find_main(['x']))"
        )
        with subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            assert process.stdin and process.stdout and process.stderr
            process.stdout.close()
            process.stdin.close()
            said = process.stderr.read()
        assert process.returncode == 1
        assert said == b""

    @pytest.mark.parametrize("number", [errno.EPIPE, errno.EINVAL])
    def test_nor_on_windows(
        self, kiwix: Kiwix, monkeypatch: pytest.MonkeyPatch, number: int
    ) -> None:
        """Which calls it an invalid argument."""

        class Closed(io.StringIO):
            def flush(self) -> None:
                raise OSError(number, "closed")

        monkeypatch.setattr(sys, "stdout", Closed())
        assert find_main(["a"]) == 1

    def test_a_full_disk_is_not_a_closed_pipe(
        self, kiwix: Kiwix, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Full(io.StringIO):
            def flush(self) -> None:
                raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(sys, "stdout", Full())
        with pytest.raises(OSError, match="No space"):
            find_main(["a"])

    def test_stopping_a_search(
        self, kiwix: Kiwix, run: Run, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def stop(*_: Any, **__: Any) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(catalog, "search", stop)
        assert run(find_main, "bash")[0] == 130

    @pytest.mark.parametrize(
        ("variable", "value"),
        [
            ("ALL_PROXY", "socks5://localhost:1"),
            ("ALL_PROXY", "nonsense://[/"),
            ("SSL_CERT_FILE", "/no/such/file.pem"),
        ],
    )
    @pytest.mark.parametrize("command", [find_main, download_main])
    def test_settings_that_do_not_work(
        self,
        run: Run,
        monkeypatch: pytest.MonkeyPatch,
        variable: str,
        value: str,
        command: Callable[[List[str]], int],
    ) -> None:
        # The real connection. None of these gets as far as the network.
        monkeypatch.setenv(variable, value)
        code, _, err = run(command, "bash")
        assert code == 1
        assert err.startswith("error: ")
        assert "Traceback" not in err


@pytest.mark.parametrize("command", ["find", "download"])
def test_the_program_has_both(
    command: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["openzim-mcp", command, "--help"])
    with pytest.raises(SystemExit) as stopped:
        main.main()
    assert stopped.value.code == 0
    assert f"openzim-mcp {command}" in capsys.readouterr().out


def test_the_server_never_uses_the_catalogue() -> None:
    package = Path(catalog.__file__).parent
    users = {
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if re.search(r"import catalog|\.catalog import|httpx2", path.read_text("utf-8"))
    }
    assert users == {"catalog.py", "cli/library.py"}
