"""Validate a fork tag against the source major and published release tags on stdin."""

import re
import sys
from collections.abc import Iterable
from pathlib import Path

TAG = re.compile(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}')
FIRST_RELEASE = '5.4.0'


def allowed_tags(major: int, published: Iterable[str]) -> set[str]:
    if major != int(FIRST_RELEASE.split('.')[0]):
        raise SystemExit('Official major changed: review the first release number for this series.')
    versions = (tuple(map(int, tag.split('.'))) for tag in published if TAG.fullmatch(tag))
    previous = max(versions, default=None)
    if previous is None:
        return {FIRST_RELEASE}
    old_major, feature, patch = previous
    if old_major != major:
        raise SystemExit('Unexpected fork release series.')
    return {f'{old_major}.{feature}.{patch + 1}', f'{old_major}.{feature + 1}.0'}


if __name__ == '__main__':
    header = Path('src/base/version.h.in').read_text(encoding='utf-8')
    match = re.search(r'^#define QBT_VERSION_MAJOR (\d+)', header, re.MULTILINE)
    if match is None:
        raise SystemExit('Missing QBT_VERSION_MAJOR in the version header.')
    major = int(match[1])
    allowed = allowed_tags(major, map(str.strip, sys.stdin))
    if sys.argv[1] not in allowed:
        raise SystemExit(f'Invalid release tag: {sys.argv[1]}. Expected: {sorted(allowed)}')
