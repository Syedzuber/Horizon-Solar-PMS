"""Run the test suite in parallel, with a progress bar and an estimated time left.

    python run_tests.py                                    the whole projects suite
    python run_tests.py projects.tests_a projects.tests_b  only these modules
    python run_tests.py --workers 4                        gentler on the computer

For one class or one test, use manage.py test directly.

HOW. The test modules are dealt into parts, and a few parts run at a time, each as an
ordinary `manage.py test --settings=solarpms.test_settings` process with its own in-memory
database. Each process reports every finished test, so the bar moves test by test.

WHY NOT `manage.py test --parallel`. It has to pickle a failure to send it between
processes, and crashes with "cannot pickle 'traceback' object" when a subtest fails. Here
each part writes its own log, so nothing is pickled.

A run passes only if every part exits cleanly AND every discovered test ran, checked by
name, so a part that dies early cannot look like a pass. Names, not a count: a test class
imported into a second module runs in both parts, which would hide a missing test.

Module timings are kept in .scratch/test_runs/ (git-ignored) to balance the parts and
steady the estimate, beside the logs of the last few failed runs. Deleting them is harmless: the next run measures them again.
"""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from collections import Counter
from pathlib import Path

# Assigned, not setdefault: a shell that exports solarpms.settings must not point the
# suite at the real database, storage or message keys.
SETTINGS = 'solarpms.test_settings'
os.environ['DJANGO_SETTINGS_MODULE'] = SETTINGS

import django  # noqa: E402
from django.test.runner import DiscoverRunner  # noqa: E402

ROOT = Path(__file__).resolve().parent
RUNS = ROOT / '.scratch' / 'test_runs'
TIMINGS = RUNS / 'timings.json'
KEEP_FAILED_RUNS = 5
EVENTS_ENV = 'RUN_TESTS_EVENTS'  # tells a part's process which file to report into


# -- inside each part's process ----------------------------------------------------

class ProgressResult(unittest.TextTestResult):
    """The normal result, which also writes one JSON line per event for the parent."""

    def startTestRun(self):
        super().startTestRun()
        # Line-buffered, so the parent sees each test as it finishes.
        self._events = open(os.environ[EVENTS_ENV], 'a', encoding='utf-8', buffering=1)
        self._last = time.monotonic()

    def stopTestRun(self):
        super().stopTestRun()
        self._events.close()

    def _emit(self, kind, *values):
        self._events.write(json.dumps([kind, *values]) + '\n')

    def stopTest(self, test):
        super().stopTest(test)
        # Measured from the previous test's end, not this one's start, so that class
        # fixtures (setUpTestData), often the slowest part, count towards the module.
        now = time.monotonic()
        self._emit('done', test.id(), type(test).__module__, now - self._last)
        self._last = now

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._emit('bad', 'FAIL', test.id())

    def addError(self, test, err):
        super().addError(test, err)
        self._emit('bad', 'ERROR', test.id())

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            kind = 'FAIL' if issubclass(err[0], test.failureException) else 'ERROR'
            self._emit('bad', kind, subtest.id())

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._emit('bad', 'UNEXPECTED SUCCESS', test.id())

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._emit('note', 'skipped')

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._emit('note', 'expected failures')


class ProgressRunner(DiscoverRunner):
    def get_resultclass(self):
        return ProgressResult


# -- the parent --------------------------------------------------------------------

def each_test(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from each_test(item)
        else:
            yield item


def discover(labels):
    """{test id: module}, or exit if a module cannot be imported."""
    django.setup()  # first: looking up a label may import a module that uses models
    for label in labels:
        try:
            found = importlib.util.find_spec(label)
        except ImportError:
            found = None
        if not found:
            sys.exit(f'{label} is not a test module. For one class or one test, use:\n'
                     f'  python manage.py test {label} --settings={SETTINGS}')
    tests = list(each_test(DiscoverRunner(verbosity=0).build_suite(labels)))
    # unittest turns a module that fails to import into a stand-in test.
    broken = [t for t in tests if type(t).__name__ == '_FailedTest']
    if broken:
        for test in broken:
            print(getattr(test, '_exception', test.id()))
        sys.exit('Fix the import errors above first; no tests were run.')
    return {t.id(): type(t).__module__ for t in tests}


def load_timings():
    """Average seconds per test, by module, from earlier runs."""
    try:
        return json.loads(TIMINGS.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def save_timings(timings):
    # Written aside and swapped in, so a second session never reads half a file.
    aside = TIMINGS.with_suffix(f'.{os.getpid()}')
    aside.write_text(json.dumps(timings, indent=1, sort_keys=True), encoding='utf-8')
    os.replace(aside, TIMINGS)


def deal(modules, weight, count):
    """Split modules into parts of similar expected time, longest part first."""
    parts = [[0, []] for _ in range(min(count, len(modules)))]
    for module in sorted(modules, key=lambda m: -weight[m] * modules[m]):
        lightest = min(parts, key=lambda p: p[0])
        lightest[0] += weight[module] * modules[module]
        lightest[1].append(module)
    parts.sort(key=lambda p: -p[0])
    return [names for _, names in parts]


def clock(seconds):
    return f'{int(seconds) // 60:02}:{int(seconds) % 60:02}'


class Part:
    """One running `manage.py test` process and the events read from it so far."""

    def __init__(self, number, modules, folder, weight):
        self.weight = weight or 1  # expected work, for its own bar
        self.number = number
        self.log = folder / f'part{number}.log'
        self.events = folder / f'part{number}.jsonl'
        self.events.touch()
        self.weight_done = 0
        self.module = 'starting'  # the module it reported from last
        self._offset = 0
        with open(self.log, 'wb') as log:
            self.process = subprocess.Popen(
                [sys.executable, 'manage.py', 'test', *modules,
                 f'--settings={SETTINGS}', '--testrunner=run_tests.ProgressRunner'],
                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                env={**os.environ, EVENTS_ENV: str(self.events), 'PYTHONIOENCODING': 'utf-8'})

    def new_events(self):
        with open(self.events, 'rb') as handle:
            handle.seek(self._offset)
            data = handle.read()
        # Only whole lines: the last one may still be being written.
        whole = data[:data.rfind(b'\n') + 1]
        self._offset += len(whole)
        return [json.loads(line) for line in whole.splitlines()]


GREEN, RED, YELLOW, CYAN, BOLD, DIM = '32', '31', '33', '36', '1', '2'


def meter(share, width):
    """A bar drawn in eighths of a character, so it moves smoothly: (filled, empty)."""
    # The small addition keeps a rounding error from leaving a full bar one step short.
    eighths = int(max(0, min(share, 1)) * width * 8 + 1e-6)
    filled = '█' * (eighths // 8) + ' ▏▎▍▌▋▊▉'[eighths % 8].strip()
    return filled, '░' * (width - len(filled))


class Screen:
    """A live coloured panel in a terminal; a plain line every 30 s when output is a file.

    A panel line is a list of (text, colour) pieces, so it can be cut to the window width
    by its visible length: a line that wrapped could not be redrawn in place.
    """

    def __init__(self):
        self.live = sys.stdout.isatty()
        self._printed_at = 0
        self._height = 0  # panel lines on screen now
        if self.live:
            if os.name == 'nt':
                os.system('')  # switches on colour codes in the older Windows console
            sys.stdout.write('\x1b[?25l')  # hide the cursor; close() brings it back

    def close(self):
        if self.live:
            sys.stdout.write('\x1b[?25h')
            sys.stdout.flush()

    def _wipe(self):
        """Codes that go back to the panel's first line and clear from there down."""
        return (f'\x1b[{self._height}F' if self._height else '') + '\x1b[J'

    def settle(self):
        """Leave the panel where it is; whatever is printed next goes below it."""
        self._height = 0

    def message(self, text, colour=RED):
        """A line that stays, above the panel. The next panel() redraws below it."""
        if self.live:
            sys.stdout.write(f'{self._wipe()}\x1b[{colour}m{text}\x1b[0m\n')
            self._height = 0
        else:
            # An output file may use an encoding that has no tick or cross.
            print(text.lstrip('✔✘ '))
        sys.stdout.flush()

    def panel(self, lines, plain, final=False):
        if not self.live:
            if final or time.monotonic() - self._printed_at >= 30:
                self._printed_at = time.monotonic()
                print(plain, flush=True)
            return
        size = shutil.get_terminal_size()
        lines = lines[:max(size.lines - 2, 1)]
        out = [self._wipe()]
        for line in lines:
            room = size.columns - 1
            for text, colour in line:
                text = text[:room]
                room -= len(text)
                out.append(f'\x1b[{colour}m{text}\x1b[0m' if colour else text)
            out.append('\n')
        self._height = len(lines)
        # One write, so the panel does not flicker between wiping and drawing.
        sys.stdout.write(''.join(out))
        sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(
        description='Run the tests in parallel with a progress bar and time left.')
    parser.add_argument('modules', nargs='*', default=['projects'],
                        help='test modules (default: the whole projects suite)')
    parser.add_argument('--workers', type=int, default=7, help='parts at a time (default 7)')
    parser.add_argument('--parts', type=int, default=32, help='parts in total (default 32)')
    args = parser.parse_args()
    if args.workers < 1 or args.parts < 1:
        parser.error('--workers and --parts must be at least 1')
    # Failure text can hold characters an old Windows console cannot show.
    sys.stdout.reconfigure(errors='replace')
    os.chdir(ROOT)

    print('Finding tests...', flush=True)
    expected = discover(args.modules)
    modules = Counter(expected.values())
    total = len(expected)
    if not total:
        sys.exit('No tests found.')

    timings = load_timings()
    known = [timings[m] for m in modules if m in timings]
    usual = sum(known) / len(known) if known else 1
    weight = {m: timings.get(m, usual) for m in modules}
    total_weight = sum(weight[m] * n for m, n in modules.items()) or 1

    waiting = list(enumerate(deal(modules, weight, args.parts), start=1))
    part_count = len(waiting)
    # One folder per run, so two sessions testing at once keep separate logs.
    folder = RUNS / f'{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    folder.mkdir(parents=True)
    print(f'{total} tests in {len(modules)} modules: {part_count} parts, '
          f'{min(args.workers, part_count)} at a time', flush=True)

    screen = Screen()
    began = time.monotonic()
    running, broken_parts, bad, notes = [], [], [], Counter()
    ran = set()  # test ids, so a test that runs in two parts counts once
    runs, seconds = Counter(), Counter()  # per module, repeats included, for the timings
    weight_done = 0
    finished = 0

    def show(final=False):
        share = min(weight_done / total_weight, 1)
        elapsed = time.monotonic() - began
        # Below 3% the start-up time of the first parts would dominate the estimate.
        left = clock(elapsed * (1 - share) / share) if share >= 0.03 else '--:--'
        failed = f'{len(bad)} failed'
        plain = (f'{share:4.0%} | ETA {left} | {failed} | {len(ran)}/{total} tests | '
                 f'{finished}/{part_count} parts | {clock(elapsed)} gone')
        colour = RED if bad or broken_parts else GREEN
        filled, empty = meter(share, 40)
        lines = [
            [],
            [('  ', ''), (filled, colour), (empty, DIM), (f' {share:4.0%}', BOLD)],
            [('  ETA ', DIM), (left, f'{BOLD};{CYAN}'), ('   elapsed ', DIM),
             (clock(elapsed), ''), ('   parts ', DIM), (f'{finished}/{part_count}', '')],
            [('  ', ''), (f'{len(ran):,}', BOLD), (f' of {total:,} tests', DIM), ('   ', ''),
             (f'✘ {failed}' if bad else f'✔ {failed}', colour),
             (f'   {notes["skipped"]} skipped', YELLOW if notes['skipped'] else DIM)],
            [],
        ]
        for part in running:
            filled, empty = meter(part.weight_done / part.weight, 12)
            lines.append([(f'  part {part.number:>2} ', DIM), (filled, CYAN), (empty, DIM),
                          (f' {part.module.removeprefix("projects.")}', '')])
        screen.panel(lines, plain, final)

    try:
        while waiting or running:
            while waiting and len(running) < args.workers:
                number, names = waiting.pop(0)
                running.append(Part(number, names, folder, sum(weight[m] * modules[m] for m in names)))
            time.sleep(0.5)
            for part in list(running):
                # Checked before reading, so events written just before exit are not lost.
                code = part.process.poll()
                for kind, *values in part.new_events():
                    if kind == 'done':
                        test_id, module, took = values
                        runs[module] += 1
                        part.module = module
                        part.weight_done += weight.get(module, usual)
                        seconds[module] += took
                        if test_id in expected and test_id not in ran:
                            ran.add(test_id)
                            weight_done += weight[module]
                    elif kind == 'note':
                        notes[values[0]] += 1
                    else:
                        bad.append((*values, part))
                        screen.message(f'{values[0]}: {values[1]}')
                if code is not None:
                    running.remove(part)
                    finished += 1
                    if code and not any(owner is part for *_, owner in bad):
                        broken_parts.append(part)
                        screen.message(f'PART {part.number} STOPPED EARLY: see {part.log}')
            show()
    except KeyboardInterrupt:
        print('\nStopped.')
        sys.exit(130)
    finally:
        for part in running:
            part.process.kill()
            part.process.wait()
        screen.close()

    show(final=True)
    screen.settle()
    # Only complete modules: a half-run one would record a misleading average.
    missing = [t for t in expected if t not in ran]
    partial = {expected[t] for t in missing}
    timings.update({m: seconds[m] / n for m, n in runs.items() if m not in partial})
    save_timings(timings)

    extra = ''.join(f', {n} {name}' for name, n in sorted(notes.items()))
    print(f'\nRan {len(ran)} of {total} tests in {clock(time.monotonic() - began)}{extra}')
    if not missing and not bad and not broken_parts:
        shutil.rmtree(folder, ignore_errors=True)  # this run's own logs; nothing to read
        screen.message('✔ ALL PASSED', f'{BOLD};{GREEN}')
        return 0
    if missing:
        print(f'{len(missing)} tests did not run, in: {", ".join(sorted(partial))}')
    for kind, name, part in bad:
        print(f'{kind}: {name}\n    details: {part.log}')
    for part in broken_parts:
        print(f'STOPPED EARLY: part {part.number}\n    details: {part.log}')
    screen.message('✘ FAILED', f'{BOLD};{RED}')
    # Names start with the date, so sorting puts the oldest first.
    for old in sorted(p for p in RUNS.iterdir() if p.is_dir())[:-KEEP_FAILED_RUNS]:
        shutil.rmtree(old, ignore_errors=True)
    return 1


if __name__ == '__main__':
    sys.exit(main())
