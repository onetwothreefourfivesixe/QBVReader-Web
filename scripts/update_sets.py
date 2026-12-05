"""Update data/sets.json from qbreader.

    python -m scripts.update_sets          new sets, and recount this year's and last year's
    python -m scripts.update_sets --full   recount every set (several hundred requests)
"""

import argparse
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from util import questions  # noqa: E402
from util.sets import DEFAULT_PATH, SetCatalog  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--full', action='store_true', help='recount every set, not just new and recent ones')
    parser.add_argument('--path', default=DEFAULT_PATH, help='catalog file (default: data/sets.json)')
    parser.add_argument('--dry-run', action='store_true', help='report changes without writing the file')
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING)
    catalog = SetCatalog(args.path)
    before = len(catalog.sets)
    summary = catalog.refresh(questions.set_list, questions.num_packets,
                              full=args.full, write=not args.dry_run)

    print(f'{before} sets before, {len(catalog.sets)} after')
    for name in summary['added']:
        print(f'  + {name}: {catalog.sets[name]} packets')
    for name, (old, new) in summary['changed'].items():
        print(f'  ~ {name}: {old} -> {new} packets')
    for name in summary['removed']:
        print(f'  - {name}')
    if args.dry_run:
        print('(dry run, nothing written)')


if __name__ == '__main__':
    main()
