#!/usr/bin/env python3
"""Run the test suite with several tests at a time: about a minute instead of seven.

    python3 tests/parallel.py            # everything
    python3 tests/parallel.py Frames     # only tests whose module.Class.method contains "Frames"
    python3 tests/parallel.py -j 4       # fewer at a time (default 12)

The tests mostly wait (for a mock runtime, a grace period, a retry), so more run at once than there
are cores. Each test gets its own process, mock server and temp folder. A test that fails is run once
more by itself before it counts, since a loaded machine can stretch a timing; those are listed at the
end as "retried", so a test that only sometimes passes does not go unnoticed. CI runs this too.
`python3 -m unittest discover -s tests` runs the same tests one by one, in about seven minutes.
"""
import argparse
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def tests():
    """Every test as module.Class.method, in file order."""
    found = []

    def walk(suite):
        for item in suite:
            if isinstance(item, unittest.TestSuite):
                walk(item)
            else:
                found.append(item.id())
    walk(unittest.defaultTestLoader.discover(str(TESTS)))
    return found


def run(name):
    started = time.time()
    p = subprocess.run([sys.executable, '-m', 'unittest', name], cwd=TESTS, capture_output=True, text=True)
    return name, p.returncode, time.time() - started, p.stderr + p.stdout


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('only', nargs='*', help='run only tests whose module.Class.method contains one of these')
    ap.add_argument('-j', type=int, default=12, help='tests at a time (default 12)')
    a = ap.parse_args()
    names = [n for n in tests() if not a.only or any(x in n for x in a.only)]
    if not names:
        print('no test matches', a.only)
        return 1
    started, failed, took, retried = time.time(), [], [], []
    with ThreadPoolExecutor(a.j) as pool:
        for name, code, seconds, output in pool.map(run, names):
            if code:
                retried.append(name)
                name, code, again, output = run(name)  # alone, on a quieter machine
                seconds += again
            took.append((seconds, name))
            if code:
                failed.append(name)
                print(f'\nFAIL {name}\n{output}', flush=True)
            else:
                print('.', end='', flush=True)
    print(f'\n{len(names)} tests in {time.time() - started:.0f} s: '
          + ('all passed' if not failed else f'{len(failed)} FAILED: {", ".join(failed)}'))
    if retried:
        print('retried: ' + ', '.join(retried))
    print('slowest: ' + ', '.join(f'{n.rsplit(".", 1)[-1]} {t:.0f}s' for t, n in sorted(took, reverse=True)[:5]))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
