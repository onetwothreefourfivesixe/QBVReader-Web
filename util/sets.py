"""The catalog of question sets and how many packets each has.

Scrimmages need a set name and a packet number before anything is fetched, so
the list lives in data/sets.json ({"2025 ACF Fall": 15, ...}) and is served to
the room page. qbreader adds sets, and packets to recent sets, over time;
`refresh` brings the file up to date:

    incremental (default)  new sets, plus every set from this year and last,
                           whose packets are often uploaded late
    full                   every set's packet count again

`python -m scripts.update_sets` runs it by hand, and the server runs the
incremental refresh in the background when the file is more than a week old.
"""

import json
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Callable, Dict, Iterable, Optional

logger = logging.getLogger(__name__)

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'sets.json')
STALE_AFTER_SECONDS = 7 * 24 * 60 * 60
# Requests to qbreader at once while counting packets; it is a free service
WORKERS = 4

_YEAR_RE = re.compile(r'^(\d{4})\b')


def set_year(name: str) -> int:
    match = _YEAR_RE.match(name or '')
    return int(match.group(1)) if match else 0


def sort_sets(sets: Dict[str, int]) -> Dict[str, int]:
    """Newest year first, then by name, the order qbreader lists them in."""
    return dict(sorted(sets.items(), key=lambda kv: (-set_year(kv[0]), kv[0].lower())))


class SetCatalog:

    def __init__(self, path: str = DEFAULT_PATH):
        self.path = path
        self.sets: Dict[str, int] = {}
        self.loaded_at: Optional[float] = None
        self._lock = threading.Lock()
        self.load()

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def load(self):
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
            self.sets = {str(k): int(v) for k, v in data.items() if int(v) > 0}
            self.loaded_at = os.path.getmtime(self.path)
        except FileNotFoundError:
            logger.warning('No set catalog at %s; scrimmages will ask qbreader directly', self.path)
            self.sets = {}
        except (OSError, ValueError, TypeError) as e:
            logger.error('Could not read set catalog %s: %s', self.path, e)
            self.sets = {}

    def packets(self, name: str) -> Optional[int]:
        return self.sets.get(name)

    def as_list(self) -> list:
        return [{'name': name, 'packets': count} for name, count in self.sets.items()]

    @property
    def stale(self) -> bool:
        return self.loaded_at is None or time.time() - self.loaded_at > STALE_AFTER_SECONDS

    # ------------------------------------------------------------------
    # Updating
    # ------------------------------------------------------------------

    def refresh(self, set_list: Callable[[], Iterable[str]], num_packets: Callable[[str], int],
                full: bool = False, write: bool = True) -> dict:
        """Bring the catalog up to date from qbreader. Blocking.

        Returns a summary: {'added': [...], 'changed': {...}, 'removed': [...]}.
        Sets that qbreader no longer lists are dropped; a set whose count
        cannot be fetched keeps its old count.
        """
        with self._lock:
            names = list(set_list())
            if not names:
                raise RuntimeError('qbreader returned an empty set list')

            this_year = datetime.now().year
            to_count = [n for n in names
                        if full or n not in self.sets or set_year(n) >= this_year - 1]

            def count(name):
                try:
                    return name, int(num_packets(name))
                except Exception as e:  # noqa: BLE001 - one bad set must not stop the rest
                    logger.warning('Could not count packets for %s: %s', name, e)
                    return name, None

            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                counts = dict(pool.map(count, to_count))

            updated: Dict[str, int] = {}
            added, changed = [], {}
            for name in names:
                new = counts.get(name)
                old = self.sets.get(name)
                value = new if new is not None else old
                if not value:
                    continue
                updated[name] = value
                if old is None:
                    added.append(name)
                elif value != old:
                    changed[name] = [old, value]
            removed = [n for n in self.sets if n not in updated]

            self.sets = sort_sets(updated)
            self.loaded_at = time.time()
            if write:
                self.save()
            return {'added': added, 'changed': changed, 'removed': removed}

    def save(self):
        """Write atomically, so a reader never sees half a file."""
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix='.sets-', suffix='.json')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(self.sets, f, indent=4, ensure_ascii=False)
                f.write('\n')
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
