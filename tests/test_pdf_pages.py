"""A PDF is read like any other page: whole, by section, or as a summary."""

from __future__ import annotations

import ast
import json
import tracemalloc
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from libzim.writer import Creator, Hint, Item, StringProvider
from pypdf import PageObject
from pypdf.errors import LimitReachedError

from openzim_mcp import app_pages, pdf_text
from openzim_mcp.app_pages import full_page, served_as
from openzim_mcp.simple_tools import SimpleToolsHandler
from tests._pdf_files import make_pdf
from tests.conftest_v2_fixtures import make_zim_ops

_WATER = make_pdf(
    ["Purifying Water", "Boil for one minute."],
    [],
    ["1 gallon 1/4 teaspoon", "5 gallons 1 teaspoon"],
)
_SCAN = make_pdf([], [])

# As the nautilus scraper writes it: Python literals in a script.
_DATABASE = """var DATABASE = [
{'_id': '00000', 'ti': 'Water in an Emergency', 'dsc': 'Only removes bacteria', \
'aut': 'Dept of Health', 'fp': ['Water (1).pdf']},
{'_id': '00001', 'ti': "Potter's Notes", 'dsc': '', 'aut': '', 'fp': ['Scan.pdf']},
{'_id': '00002', 'ti': 'No file', 'dsc': '', 'aut': '', 'fp': []},
];
"""
_HOME = (
    "<html><head><title>Water Library</title></head><body><div id='app'></div>"
    '<script src="nautilus.js"></script></body></html>'
)


class _File(Item):
    def __init__(self, path: str, title: str, mime: str, content: bytes) -> None:
        super().__init__()
        self._all = (path, title, mime, content)

    def get_path(self) -> str:
        return self._all[0]

    def get_title(self) -> str:
        return self._all[1]

    def get_mimetype(self) -> str:
        return self._all[2]

    def get_contentprovider(self) -> StringProvider:
        return StringProvider(self._all[3])

    def get_hints(self) -> Dict[Hint, int]:
        return {Hint.FRONT_ARTICLE: self._all[2] != "application/javascript"}


@pytest.fixture(scope="module")
def zim(tmp_path_factory: pytest.TempPathFactory) -> str:
    path = tmp_path_factory.mktemp("pdf") / "water.zim"
    with Creator(str(path)).config_indexing(True, "eng").set_mainpath("home") as made:
        for file in (
            _File("home", "home", "text/html", _HOME.encode()),
            _File("database.js", "", "application/javascript", _DATABASE.encode()),
            _File("files/Water (1).pdf", "", "application/pdf", _WATER),
            _File("files/Scan.pdf", "Scan", "application/pdf", _SCAN),
            _File("files/Bad.pdf", "Bad", "application/pdf", b"%PDF-1.4 cut short"),
        ):
            made.add_item(file)
    return str(path)


@pytest.fixture(scope="module")
def ops(zim: str) -> Any:
    return make_zim_ops(str(Path(zim).parent))


class TestReading:
    def test_the_whole_text_with_page_numbers(self, ops: Any, zim: str) -> None:
        entry = ops.get_zim_entry_data(zim, "files/Water (1).pdf")
        text = entry["content"]
        assert text.startswith("# Water in an Emergency")
        assert "Dept of Health" in text and "Only removes bacteria" in text
        assert "PDF, 3 pages" in text
        assert "## Page 1" in text and "Boil for one minute." in text
        assert "## Page 3" in text
        assert entry["content_type"] == "application/pdf"

    def test_a_page_without_text_is_left_out(self, ops: Any, zim: str) -> None:
        text = ops.get_zim_entry_data(zim, "files/Water (1).pdf")["content"]
        assert "Page 2" not in text

    def test_lines_stay_lines(self, ops: Any, zim: str) -> None:
        """A table is read by its rows."""
        text = ops.get_zim_entry_data(zim, "files/Water (1).pdf")["content"]
        rows = [line.strip() for line in text.splitlines()]
        assert "1 gallon 1/4 teaspoon" in rows and "5 gallons 1 teaspoon" in rows

    def test_a_scan_says_there_is_no_text(self, ops: Any, zim: str) -> None:
        text = ops.get_zim_entry_data(zim, "files/Scan.pdf")["content"]
        assert text.startswith("# Potter's Notes")
        assert "PDF, 2 pages. They are images, so there is no text to read." in text

    def test_a_damaged_file_says_so(self, ops: Any, zim: str) -> None:
        text = ops.get_zim_entry_data(zim, "files/Bad.pdf")["content"]
        assert text.startswith("# Bad") and "This PDF could not be read." in text

    def test_one_page_as_a_section(self, ops: Any, zim: str) -> None:
        got = json.dumps(ops.get_section_data(zim, "files/Water (1).pdf", "Page 3"))
        assert "5 gallons 1 teaspoon" in got and "Boil" not in got

    def test_the_contents_list(self, ops: Any, zim: str) -> None:
        toc = json.dumps(ops.get_table_of_contents_data(zim, "files/Water (1).pdf"))
        assert "Page 1" in toc and "Page 3" in toc
        assert "requires HTML" not in toc

    def test_a_summary(self, ops: Any, zim: str) -> None:
        got = json.dumps(ops.get_entry_summary_data(zim, "files/Water (1).pdf"))
        assert "Only removes bacteria" in got

    def test_a_browse_preview(self, ops: Any, zim: str) -> None:
        rows = json.dumps(ops.browse_namespace_data(zim, "C", limit=50))
        assert "Dept of Health" in rows
        assert "application/pdf content" not in rows

    def test_a_search_snippet(self, ops: Any, zim: str) -> None:
        page = ops.search_zim_file_data(zim, "scan")
        found = {row["path"]: row["snippet"] for row in page["results"]}
        assert "Unsupported" not in found.get("files/Scan.pdf", "")

    def test_a_question_in_simple_mode(self, ops: Any, zim: str) -> None:
        text = SimpleToolsHandler(ops).handle_zim_query(
            "get article files/Water (1).pdf", zim, {}
        )
        assert "Boil for one minute." in text

    def test_the_file_itself_is_still_there(self, ops: Any, zim: str) -> None:
        got = ops.get_binary_entry_data(zim, "files/Water (1).pdf")
        assert got["mime_type"] == "application/pdf" and got["size"] == len(_WATER)


class TestTheLibrary:
    def test_the_front_page_lists_the_documents(self, ops: Any, zim: str) -> None:
        text = ops.get_main_page_data(zim)["content"]
        assert text.startswith("# Water Library") and "Documents: 2" in text
        assert "[Water in an Emergency](files/Water%20%281%29.pdf" in text
        assert "Dept of Health" in text and "Only removes bacteria" in text
        assert "No file" not in text


class _Files:
    def __init__(self, files: Dict[str, bytes], title: str = "A title") -> None:
        self._files = files
        self._title = title

    def get_entry_by_path(self, path: str) -> Any:
        content = self._files[path]
        item = SimpleNamespace(size=len(content), content=content)
        return SimpleNamespace(path=path, title=self._title, get_item=lambda: item)

    def has_entry_by_path(self, path: str) -> bool:
        return path in self._files


def _page(raw: bytes, **how: Any) -> str:
    return full_page(_Files({"a.pdf": raw}), "a.pdf", "application/pdf", raw, **how)


def _whole(title: str, *parts: str) -> str:
    return (
        f"<html><head><title>{title}</title></head><body><h1>{title}</h1>"
        f"{''.join(parts)}</body></html>"
    )


class TestTheWholePage:
    def test_a_pdf_in_an_ordinary_archive(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        page = _page(make_pdf(["One.", "Two."])).decode()
        body = '<h2 id="page-1">Page 1</h2><p>One.<br/>Two.</p>'
        assert page == _whole("A title", "<p>PDF, 1 page.</p>", body)
        assert not caplog.records

    def test_a_pdf_without_a_title_goes_by_its_file_name(self) -> None:
        """An entry that was given no title has its path for one."""
        files = _Files({"docs/a.pdf": b""}, title="docs/a.pdf")
        page = full_page(files, "docs/a.pdf", "application/pdf", make_pdf(["x"]))
        assert "<h1>a.pdf</h1>" in page.decode()

    def test_a_damaged_list_of_documents_is_not_needed(self) -> None:
        files = _Files({"files/a.pdf": b"", "database.js": b"var DATABASE = [{"})
        page = full_page(files, "files/a.pdf", "application/pdf", make_pdf(["x"]))
        assert "<h1>A title</h1>" in page.decode() and "<p>x</p>" in page.decode()

    def test_only_pdfs_are_read_as_pdfs(self) -> None:
        raw = make_pdf(["One."])
        files = _Files({"a.bin": raw})
        assert full_page(files, "a.bin", "application/octet-stream", raw) is raw
        assert served_as("application/octet-stream") == "application/octet-stream"
        assert served_as("application/pdf") == "text/html"

    def test_a_library_with_odd_records(self) -> None:
        rows = [
            "junk",
            {"fp": ["untitled.pdf"]},
            {"ti": "Files is not a list", "fp": "x.pdf"},
            {"ti": "Bare", "fp": ["b.pdf"]},
            {"ti": "Full", "aut": "Ann", "dsc": "A <guide>", "fp": ["f.pdf", "g.pdf"]},
        ]
        home = b"<script src='nautilus.js'></script>"
        script = "".join(f"{row!r},\n" for row in rows)
        files = _Files({"lib/database.js": f"var DATABASE = [\n{script}];".encode()})
        page = full_page(files, "lib/home", "text/html", home).decode()
        assert page == _whole(
            "Documents",
            "<p>Documents: 2</p>",
            '<ul><li><a href="files/b.pdf">Bare</a></li>',
            '<li><a href="files/f.pdf">Full</a>, Ann: A &lt;guide&gt;</li></ul>',
        )

    def test_a_damaged_record_does_not_lose_the_others(self) -> None:
        script = (
            b"var DATABASE = [\n{'ti': 'Cut off', 'fp': ['x\n{'a set'},\n"
            b"{'ti': 'Too long', 'fp': ['" + b"x" * 70_000 + b"']},\n"
            b"{'ti': 'Half \\ud83d', 'fp': ['b.pdf']},\n];\n"
        )
        files = _Files({"database.js": script, "files/b.pdf": b""})
        home = full_page(files, "home", "text/html", b"<script src='nautilus.js'>")
        assert b"Documents: 1<" in home and b">Half ?</a>" in home
        page = full_page(files, "files/b.pdf", "application/pdf", make_pdf(["x"]))
        assert b"<h1>Half ?</h1>" in page

    def test_a_list_that_is_not_one_of_documents_costs_little(self) -> None:
        """Parsed whole, a megabyte of ``1,`` takes half a gigabyte."""
        script = b"var DATABASE = [" + b"1," * 500_000 + b"]"
        files = _Files({"database.js": script, "files/a.pdf": b""})
        raw = make_pdf(["x"])
        tracemalloc.start()
        try:
            full_page(files, "files/a.pdf", "application/pdf", raw)
            assert tracemalloc.get_traced_memory()[1] < 20_000_000
        finally:
            tracemalloc.stop()

    def test_the_list_is_parsed_once_for_all_its_documents(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parsed: List[str] = []

        def literal_eval(row: str) -> Any:
            parsed.append(row)
            return ast.literal_eval(row)

        fake = SimpleNamespace(literal_eval=literal_eval)
        monkeypatch.setattr(app_pages, "ast", fake)
        rows = "".join(f"{{'ti': 'T{n}', 'fp': ['{n}.pdf']}},\n" for n in range(30))
        files = {f"files/{n}.pdf": b"" for n in range(30)}
        archive = _Files(
            {"database.js": f"var DATABASE = [\n{rows}];".encode(), **files}
        )
        raw = make_pdf(["x"])
        for n, path in enumerate(list(files)[:10]):
            page = full_page(archive, path, "application/pdf", raw)
            assert f"<h1>T{n}</h1>".encode() in page
        assert len(parsed) == 30

    @pytest.mark.parametrize("database", [None, b"var DATABASE = [];", b"var x"])
    def test_a_library_without_records_keeps_its_page(
        self, database: Optional[bytes]
    ) -> None:
        home = b"<script src='nautilus.js'></script>"
        files = _Files({"database.js": database} if database else {})
        assert full_page(files, "home", "text/html", home) is home


class TestDamage:
    def test_one_bad_page_does_not_lose_the_rest(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = PageObject.extract_text

        def extract(page: PageObject, **how: Any) -> str:
            text = real(page, **how)
            if "bad" in text:
                raise TypeError("odd font")
            return text

        monkeypatch.setattr(PageObject, "extract_text", extract)
        page = _page(make_pdf(["good"], ["bad"], ["better"])).decode()
        assert "good" in page and "better" in page and "Page 2<" not in page
        assert "PDF, 3 pages. Pages that could not be read: 2." in page

    def test_a_file_with_only_bad_pages_could_not_be_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def extract(_page: PageObject, **_how: Any) -> str:
            raise TypeError("odd font")

        monkeypatch.setattr(PageObject, "extract_text", extract)
        page = _page(make_pdf(["one"], ["two"])).decode()
        assert "This PDF could not be read." in page and "images" not in page


class TestLimits:
    def test_a_long_document_stops_when_time_is_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real, clock = PageObject.extract_text, [0]

        def extract(page: PageObject, **how: Any) -> str:
            clock[0] += 8  # 20 seconds is over on the third page
            return real(page, **how)

        monkeypatch.setattr(pdf_text, "monotonic", lambda: clock[0])
        monkeypatch.setattr(PageObject, "extract_text", extract)
        page = _page(make_pdf(*(["word"] for _ in range(9)))).decode()
        assert "Page 2<" in page and "Page 3<" not in page
        assert "Only the first 2 of 9 pages could be read in time." in page

    def test_a_page_that_never_ends_is_left_half_way(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A tiny file can draw the same large block thousands of times."""
        assert "Page 1<" in _page(_repeating(1)).decode()
        monkeypatch.setattr(pdf_text, "_MOST_SECONDS", 0.3)
        began = monotonic()
        page = _page(_repeating(4_900)).decode()
        assert monotonic() - began < 5
        assert "PDF, 1 page. Reading the first one took too long." in page
        assert "Page 1<" not in page

    def test_a_preview_reads_only_the_first_pages(self) -> None:
        page = _page(make_pdf(["one"], ["two"], ["three"]), pages=2).decode()
        assert "one" in page and "two" in page and "three" not in page
        assert "PDF, 3 pages." in page

    def test_a_preview_of_blank_first_pages_does_not_call_it_a_scan(self) -> None:
        page = _page(make_pdf([], ["two"]), pages=1).decode()
        assert "PDF, 2 pages." in page and "images" not in page

    def test_a_document_without_pages(self) -> None:
        assert "<p>PDF, 0 pages.</p>" in _page(make_pdf()).decode()

    def test_what_a_document_says_is_never_markup(self) -> None:
        page = _page(make_pdf(["<script>1</script> & <b>"])).decode()
        assert "&lt;script&gt;" in page and "<script" not in page

    def test_dots_that_lead_to_a_page_number_are_shortened(self) -> None:
        page = _page(make_pdf(["Knots ................ 12", "Wait... what"])).decode()
        assert "Knots … 12" in page and "Wait... what" in page

    def test_half_a_character_does_not_lose_the_document(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A font may map a glyph to one half of an emoji, or to both in turn."""
        texts = iter(["a \ud83d b", "c \ud83d\ude00 d"])
        monkeypatch.setattr(PageObject, "extract_text", lambda *_, **__: next(texts))
        page = _page(make_pdf(["1"], ["2"])).decode()
        assert "<p>a \ufffd b</p>" in page and "<p>c \U0001f600 d</p>" in page

    def test_a_locked_file_says_so(self) -> None:
        lock = (
            "/Encrypt << /Filter /Standard /V 1 /R 2 /P -4 "
            f"/O <{'41' * 32}> /U <{'42' * 32}> >> /ID [<41> <41>] "
        )
        page = _page(make_pdf(["secret"], extra_trailer=lock)).decode()
        assert "This PDF needs a password" in page and "secret" not in page

    def test_a_deep_page_tree_is_read(self) -> None:
        """Some old programs chain the pages instead of listing them."""
        assert pdf_text.read(_chain(160)).total == 160

    def test_a_page_tree_too_deep_to_read_is_an_error(self) -> None:
        with pytest.raises(LimitReachedError):
            pdf_text.read(_chain(450))


def _repeating(times: int) -> bytes:
    """A PDF with one page that draws the same form this many times."""
    form = f"BT /F1 12 Tf {'(x) Tj ' * 5_000}ET"
    draw = "/X Do " * times
    fonts = "/Font << /F1 5 0 R >>"
    return _pdf(
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 9 9] /Contents 4 0 R "
        f"/Resources << {fonts} /XObject << /X 6 0 R >> >> >>",
        f"<< /Length {len(draw)} >>\nstream\n{draw}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Type /XObject /Subtype /Form /BBox [0 0 9 9] /Length {len(form)} "
        f"/Resources << {fonts} >> >>\nstream\n{form}\nendstream",
    )


def _chain(depth: int) -> bytes:
    """A PDF whose every page hangs one level below the page before it."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>"]
    for n in range(depth):
        me, page, after = 2 + 2 * n, 3 + 2 * n, 4 + 2 * n
        parent = f"/Parent {me - 2} 0 R " if n else ""
        more = f" {after} 0 R" if n < depth - 1 else ""
        objects.append(
            f"<< /Type /Pages {parent}/Kids [{page} 0 R{more}] /Count {depth - n} >>"
        )
        objects.append(
            f"<< /Type /Page /Parent {me} 0 R /MediaBox [0 0 9 9] /Resources << >> >>"
        )
    return _pdf(*objects)


def _pdf(*objects: str) -> bytes:
    out, places = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        places.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(b"%010d 00000 n \n" % place for place in places)
    size = len(objects) + 1
    return out + (
        f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()
    )
