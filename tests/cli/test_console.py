import io

from jevtest.cli.console import Printer, printable, summary
from jevtest.domain.results import RunResult


def test_parallel_output_is_tagged_and_printed_whole():
    out = io.StringIO()
    Printer(parallel=True, out=out).block("android · Pixel", ["\n▶ T", "  PASS T (1.0s)"])
    assert out.getvalue() == "\n[android · Pixel] ▶ T\n[android · Pixel]   PASS T (1.0s)\n"


def test_summary_with_no_time(tmp_path):
    text = "\n".join(summary(RunResult(()), [], tmp_path))
    assert "0/0 passed in 0s" in text and "of run time" not in text


def test_text_from_an_app_cant_control_the_terminal():
    out = io.StringIO()
    Printer(parallel=False, out=out).block("a", ["\x1b]0;title\x07 ok\r\x9b2J\tdone\nnext é"])
    assert out.getvalue() == "\ufffd]0;title\ufffd ok\ufffd\ufffd2J\tdone\nnext é\n"


def test_printable_leaves_ordinary_text_alone():
    assert printable("▶ a test\n\t✓ 1") == "▶ a test\n\t✓ 1"


def test_windows_line_ends_are_line_ends():
    assert printable("a\r\nb") == "a\nb"
