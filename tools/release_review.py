"""Check a release tree for recognizable credentials without printing matched values."""
from pathlib import Path
import argparse
import io
import json
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
RULES = {
    "private key": rb"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----",
    "GitHub token": rb"(?:gh[pousr]_[A-Za-z0-9]{32,}|github_pat_[A-Za-z0-9_]{48,})",
    "OpenAI key": rb"sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{40,}",
    "AWS access key identifier": rb"(?:AKIA|ASIA)[0-9A-Z]{16}",
    "URL with login credentials": rb"https?://[^/\s:@\"<>]{1,90}:[^/\s@\"<>]{3,120}@",
    "AWS URL signature": rb"(?i)[?&]X-Amz-Signature=[a-f0-9]{64}",
}
PATTERNS = {key: re.compile(pattern) for key, pattern in RULES.items()}


def review(files):
    findings = []
    count = 0
    def visit(label, data, nested=False):
        nonlocal count
        count += 1
        for name, pattern in PATTERNS.items():
            if pattern.search(data):
                findings.append({"file": label, "pattern": name})
        if not nested and label.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for entry in archive.infolist():
                    if not entry.is_dir():
                        visit(label + "!" + entry.filename, archive.read(entry), True)
    for label, data in files:
        visit(label, data)
    return {"files_and_nested_members_examined": count, "patterns": list(RULES),
            "findings": findings,
            "scope": "Byte scan of included files and supplemental ZIP members. Includes stored database bytes and retained logs. A clean scan only covers the listed credential patterns."}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("archive", type=Path)
    a = p.parse_args()
    with zipfile.ZipFile(a.archive) as z:
        result = review((n, z.read(n)) for n in z.namelist() if not n.endswith("/"))
    print(json.dumps(result, indent=2))
    return bool(result["findings"])


if __name__ == "__main__":
    raise SystemExit(main())
