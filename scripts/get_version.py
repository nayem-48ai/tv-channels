#!/usr/bin/env python3
"""Extract version info from releases/manifest.json for GitHub release tagging."""
import argparse
import json
import sys


def get_version(field: str) -> str:
    try:
        with open('releases/manifest.json') as f:
            m = json.load(f)
        if m.get('apks'):
            val = m['apks'][0].get(field)
            if val is not None:
                return str(val)
    except Exception:
        pass
    return "0" if field == "version_code" else "unknown"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--code', action='store_true', help='Print version_code only')
    parser.add_argument('--name', action='store_true', help='Print version_name only')
    parser.add_argument('--export', action='store_true', help='Print export statements for shell')
    args = parser.parse_args()

    if args.code:
        print(get_version('version_code'))
    elif args.name:
        print(get_version('version_name'))
    elif args.export:
        code = get_version('version_code')
        name = get_version('version_name')
        print(f"VERSION_CODE={code}")
        print(f"VERSION_NAME={name}")
    else:
        code = get_version('version_code')
        name = get_version('version_name')
        print(f"VERSION_CODE={code}")
        print(f"VERSION_NAME={name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
