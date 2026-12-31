#!/usr/bin/env python3
"""Check that the offline guides in the release can resolve their local links."""

from functools import cache
import re
import sys
from urllib.parse import unquote, urlsplit

from package import ROOT, entries


@cache
def headings(path):
    titles = set()
    for title in re.findall(r"^#{1,6} +(.+)$", path.read_text(encoding="utf-8"), re.MULTILINE):
        slug = re.sub(r"[^\w -]", "", title.strip().lower()).replace(" ", "-")
        titles.add(slug)
    return titles


def main():
    files = {path for _, path, _ in entries("source", None, None)}
    guides = sorted(path for path in files if path.suffix == ".md")
    broken = 0
    links = 0
    for guide in guides:
        source = guide.read_text(encoding="utf-8")
        for match in re.finditer(r"\]\(([^ )]+)\)", source):
            link = urlsplit(match[1])
            if link.scheme or link.netloc:
                continue
            links += 1
            path = (guide.parent / unquote(link.path)).resolve() if link.path else guide
            if path not in files or (link.fragment and path.suffix == ".md"
                                     and unquote(link.fragment) not in headings(path)):
                line = source.count("\n", 0, match.start()) + 1
                print(f"{guide.relative_to(ROOT)}:{line}: broken link to {match[1]}", file=sys.stderr)
                broken += 1
    print(f"Checked {links} links in {len(guides)} offline guides, {broken} broken.")
    return bool(broken)


if __name__ == "__main__":
    sys.exit(main())
