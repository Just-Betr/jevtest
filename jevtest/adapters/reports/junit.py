"""JUnit XML: the result format CI systems (GitHub Actions, GitLab, Jenkins, ...) display."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

from jevtest.domain.kinds import Status
from jevtest.domain.results import RunResult


@dataclass(frozen=True)
class Suite:
    """One device's run of one test file.

    Attributes:
        name: The suite's name, e.g. ``jevtest.checkout.android.Pixel 8``.
        result: What happened.
        logs: Each test's console log, by test name.
    """

    name: str
    result: RunResult
    logs: Mapping[str, Sequence[str]]


NOT_IN_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
"""What XML can't hold: a tool's terminal colours, an app's odd character. One would make the whole file unreadable."""


def _xml(text: str) -> str:
    return NOT_IN_XML.sub("\N{REPLACEMENT CHARACTER}", text)


def write_junit(path: Path, suites: Sequence[Suite]) -> None:
    """Write one ``<testsuite>`` per suite, one ``<testcase>`` per test, with each test's log."""
    root = ET.Element("testsuites")
    for suite in suites:
        tests = suite.result.tests
        ts = ET.SubElement(
            root,
            "testsuite",
            name=_xml(suite.name),
            tests=str(len(tests)),
            failures=str(suite.result.failed),
            errors="0",
            time=f"{suite.result.seconds:.1f}",
        )
        for t in tests:
            tc = ET.SubElement(ts, "testcase", classname=_xml(suite.name), name=_xml(t.name), time=f"{t.seconds:.1f}")
            log = _xml("\n".join(suite.logs.get(t.name, ())))
            if t.status is Status.FAIL:
                ET.SubElement(tc, "failure", message=_xml(t.failure or "failed")).text = log
            ET.SubElement(tc, "system-out").text = log
    ET.indent(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
