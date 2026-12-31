"""Validate a fork tag against the source major and published release tags on stdin."""

import re
import sys
from collections.abc import Iterable
from pathlib import Path

TAG = re.compile(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}')
LEGACY_RELEASE = '5.4.0'
FIRST_RELEASE = '5.1.1'


def allowed_tags(major: int, published: Iterable[str]) -> set[str]:
    if major != int(FIRST_RELEASE.split('.')[0]):
        raise SystemExit('Official major changed: review the first release number for this series.')
    versions = (tuple(map(int, tag.split('.'))) for tag in published if TAG.fullmatch(tag) and tag != LEGACY_RELEASE)
    previous = max(versions, default=None)
    if previous is None:
        return {FIRST_RELEASE}
    old_major, feature, patch = previous
    if old_major != major:
        raise SystemExit('Unexpected fork release series.')
    next_feature = f'{old_major}.{feature + 1}.0'
    # The original tag stays immutable when the new series catches up.
    if next_feature == LEGACY_RELEASE:
        next_feature = f'{old_major}.{feature + 1}.1'
    return {f'{old_major}.{feature}.{patch + 1}', next_feature}


if __name__ == '__main__':
    header = Path('src/base/version.h.in').read_text(encoding='utf-8')
    parts: list[str] = []
    for key in ('QBT_VERSION_MAJOR', 'QBT_CHINA_FEATURE', 'QBT_CHINA_PATCH'):
        match = re.search(rf'^#define {key} ([0-9]+)$', header, re.MULTILINE)
        if match is None:
            raise SystemExit(f'Missing or invalid {key} in the version header.')
        parts.append(match[1])
    version = '.'.join(parts)
    if not TAG.fullmatch(version) or version == LEGACY_RELEASE:
        raise SystemExit(f'Invalid China version: {version}')
    if sys.argv[1] != '--build':
        allowed = allowed_tags(int(parts[0]), map(str.strip, sys.stdin))
        if sys.argv[1] != version or version not in allowed:
            raise SystemExit(f'Invalid tag: {sys.argv[1]}. Source: {version}. Allowed: {sorted(allowed)}')
    print(version)
