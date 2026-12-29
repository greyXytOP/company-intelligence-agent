"""House rule: no pictographs, no double hyphens and no long dashes in any project file."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
FORBIDDEN = re.compile(
    "-{2}|[\u2012-\u2015\u2212]|[\U0001f000-\U0001fbff\u2600-\u27bf\u2b00-\u2bff\u2300-\u23ff\ufe0f\u200d\u20e3]"
)


def test_no_forbidden_characters():
    listing = subprocess.run(["git", "ls-files", "-co", "-X", ".gitignore"], cwd=ROOT, check=True,
                             capture_output=True, text=True).stdout.splitlines()
    assert "README.md" in listing
    problems = []
    for name in listing:
        path = ROOT / name
        if FORBIDDEN.search(name):
            problems.append(name)
        if path.is_file() and path.suffix not in {".png", ".gif", ".mp4"}:
            for number, line in enumerate(path.read_text("utf-8").splitlines(), start=1):
                if FORBIDDEN.search(line):
                    problems.append(f"{name}:{number}: {line.strip()[:80]}")
    assert not problems, "\n".join(problems)
