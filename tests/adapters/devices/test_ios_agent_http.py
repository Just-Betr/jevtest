"""The iOS agent's request parser, compiled and run: it sees bytes from anyone who can reach the port."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

AGENT = Path(__file__).parents[3] / "jevtest/adapters/devices/ios_agent/AgentUITests/JevAgentUITests.swift"
SWIFTC = shutil.which("swiftc")
# A length that is missing, negative or far too big must never crash the agent.
HARNESS = """
for head in ["Content-Length:", "Content-Length: -1", "Content-Length: 9999999999999999999", "Content-Length: x"] {
    guard let request = parse(Data("POST /tap HTTP/1.1\\r\\n\\(head)\\r\\n\\r\\n{}".utf8)) else { continue }
    precondition(request.0 == "/tap" && request.2.isEmpty)
}
let good = parse(Data("POST /tree HTTP/1.1\\r\\nX-Jevtest-Token: abc\\r\\nContent-Length: 9\\r\\n\\r\\n{\\"x\\": 1}\\n".utf8))!
precondition(good.0 == "/tree" && good.1["x"] as? Int == 1 && good.2 == Data("abc".utf8))
let big = Data(repeating: 32, count: requestLimit)
let clamped = parse(Data("POST /tap HTTP/1.1\\r\\nContent-Length: \\(requestLimit * 2)\\r\\n\\r\\n".utf8) + big)
precondition(clamped != nil, "a length over the limit must be cut to it")
print("ok")
"""


@pytest.mark.skipif(SWIFTC is None, reason="needs the Swift compiler")
def test_a_malformed_request_does_not_crash_the_ios_agent(tmp_path: Path) -> None:
    assert SWIFTC
    source = AGENT.read_text(encoding="utf-8")
    limit = re.search(r"\n    private static let requestLimit.*\n", source)
    parse = re.search(r"\n    private static func parse\(.*?\n    }\n", source, re.DOTALL)
    assert parse
    code = (limit[0] if limit else "") + parse[0]
    program = tmp_path / "main.swift"
    program.write_text("import Foundation\n" + code.replace("private static ", "") + HARNESS, encoding="utf-8")
    subprocess.run([SWIFTC, str(program), "-o", str(tmp_path / "parse")], check=True)
    assert subprocess.run([str(tmp_path / "parse")], check=True, capture_output=True).stdout == b"ok\n"
