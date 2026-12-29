"""The ``jevtest run`` command: find and load test files, run them on their devices, write the results.

Files run one after another; a file's devices run at the same time, one thread each.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import re
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from jevtest import __version__
from jevtest.adapters.devices.android_tools import bundletool_path
from jevtest.adapters.jev.client import KEY_HELP
from jevtest.adapters.jev.lockfile import JevAsker, LockedModel, LockMode
from jevtest.adapters.reports.json_report import write_report
from jevtest.adapters.reports.junit import Suite as JunitSuite
from jevtest.adapters.reports.junit import write_junit
from jevtest.adapters.reports.screen_notes import ScreenNotesFiles
from jevtest.adapters.testfile.discovery import find_test_files
from jevtest.adapters.testfile.env import read_env
from jevtest.adapters.testfile.loader import load
from jevtest.application.brain import Brain
from jevtest.application.planning import shard
from jevtest.application.runner import TestRunner
from jevtest.domain.failures import DeviceError, JevtestError, TestFileError
from jevtest.domain.kinds import Platform
from jevtest.domain.ports import Clock, Device
from jevtest.domain.results import RunResult
from jevtest.domain.steps import Do, Expect, Grant, Suite, Test, Use
from jevtest.domain.words import plural

from .console import ConsoleListener, Printer, summary

API_KEY = "TYPESAFE_API_KEY"

MakeDevice = Callable[[Platform, str, Path, Callable[[str], None]], Device]
"""Makes the device for a platform: (platform, device name, app build, progress) -> device."""

FindDevice = Callable[[Platform, str, Path], bool]
"""Claims the named device, and says whether it's a real iPhone. Raises `DeviceError` unless it's running and the
build (the path) suits it."""

MakeClient = Callable[[str, str | None], JevAsker]
"""Makes the Jev client from the model and the API key (None when it isn't set)."""


@dataclass(frozen=True)
class RunOptions:
    """What the command line asked for.

    Attributes:
        paths: Test files and folders.
        lock: How the lockfile is used.
        out: The results folder.
        tests: Only these tests (empty: all of them).
        platforms: Only each file's part on these platforms (empty: every platform it has).
        prune_lock: After a fully passing run, drop saved steps and recorded answers it didn't use.
        verbose: Print every model question and answer.
    """

    paths: tuple[str, ...]
    lock: LockMode
    out: Path
    tests: tuple[str, ...] = ()
    platforms: tuple[Platform, ...] = ()
    prune_lock: bool = False
    verbose: bool = False


@dataclass(frozen=True)
class Job:
    """Some of a file's tests, on one device.

    Attributes:
        suite: The file, with only this device's tests.
        platform: The device's platform.
        device: The device's name.
        out: Where this device's results go.
        tag: How output names the device, e.g. ``checkout · android · Pixel 8``.
    """

    suite: Suite
    platform: Platform
    device: str
    out: Path
    tag: str

    @property
    def app(self) -> Path:
        """The build this job installs."""
        return self.suite.apps[self.platform]


@dataclass(frozen=True)
class JobResult:
    """What one device's run produced, for the reports."""

    job: Job
    result: RunResult
    logs: dict[str, list[str]]


def tag(*parts: str) -> str:
    """How output names a device: ``checkout · android · Pixel 8``, leaving out empty parts (a single file's name)."""
    return " · ".join(filter(None, parts))


def junit_name(job: Job) -> str:
    """A device run's JUnit suite name, e.g. ``jevtest.checkout.pay.android.Pixel 8``.

    Dots go between the file's folders, the file, the platform and the device, as JUnit separates a package's parts.
    """
    return "jevtest." + job.tag.replace(" · ", ".").replace("/", ".")


def slug(text: str) -> str:
    """`text` as a safe folder name: letters of any script, and never `.` or `..`."""
    return re.sub(r"[^\w.-]+", "_", text).strip("._") or "device"


def _folders(devices: Sequence[str]) -> list[str]:
    """A results folder name for each device, all different, also on a disk that ignores case."""
    names: list[str] = []
    taken: set[str] = set()
    for name in map(slug, devices):
        free = next(n for i in itertools.count(1) if (n := name if i == 1 else f"{name}-{i}").casefold() not in taken)
        taken.add(free.casefold())
        names.append(free)
    return names


def plan(suite: Suite, out: Path, label: str, printer: Printer) -> list[Job]:
    """One job per device, each with its share of the file's tests."""
    jobs: list[Job] = []
    for platform in suite.apps:
        devices = suite.devices[platform]
        for device, folder, tests in zip(devices, _folders(devices), shard(suite.tests, len(devices)), strict=True):
            named = tag(label, platform.value, device)
            if not tests:
                printer.block(named, [f"no tests left for this device ({len(devices)} devices, fewer groups of tests)"])
                continue
            jobs.append(Job(replace(suite, tests=tests), platform, device, out / platform.value / folder, named))
    return jobs


class Runs:
    """Runs jobs on their devices.

    Args:
        make_device: Makes each job's device.
        clock: Time, for the runner.
        verbose: Print every model question and answer.
    """

    def __init__(self, make_device: MakeDevice, clock: Clock, *, verbose: bool) -> None:
        self.make_device = make_device
        self.clock = clock
        self.verbose = verbose
        self._open: list[Device] = []  # devices not closed yet: closed on Ctrl-C too
        self._open_lock = threading.Lock()

    def _close(self, device: Device) -> None:
        """Close a device once: whichever comes first, its own job ending or an interrupted run."""
        with self._open_lock:
            if device not in self._open:
                return
            self._open.remove(device)
        device.close()

    def close_all(self) -> None:
        """Close every device still open: put back what steps changed and stop the agents (on Ctrl-C)."""
        with self._open_lock:
            left = list(self._open)
        for device in left:
            with contextlib.suppress(DeviceError):
                self._close(device)

    def one(self, job: Job, model: LockedModel, printer: Printer) -> JobResult:
        """Run a job's tests on its device and write its report."""
        job.out.mkdir(parents=True, exist_ok=True)
        device = self.make_device(
            job.platform, job.device, job.app, lambda message: printer.block(job.tag, [f"  {message}..."])
        )
        with self._open_lock:
            self._open.append(device)
        listener = ConsoleListener(printer, job.tag, verbose=self.verbose)
        try:
            app_id = device.install(job.app)
            header = (
                f"jevtest {__version__} · {job.tag} · {app_id} · {job.suite.settings.model} · "
                f"lockfile: {model.mode.value}"
            )
            printer.block(job.tag, [header])
            result = TestRunner(
                job.suite,
                device,
                Brain(model, job.suite.variables),
                job.out,
                platform=job.platform,
                clock=self.clock,
                listener=listener,
                notes=ScreenNotesFiles(),
            ).run()
        finally:
            self._close(device)
        write_report(
            job.out / "report.json",
            {
                "file": str(job.suite.path),
                "platform": job.platform.value,
                "device": job.device,
                "app": str(job.app),
                "app_id": app_id,
                "model": job.suite.settings.model,
            },
            result,
            listener.logs,
            model.calls,
        )
        printer.block(job.tag, summary(result, model.calls, job.out))
        return JobResult(job, result, listener.logs)

    def all(self, jobs: Sequence[Job], model: LockedModel, printer: Printer) -> list[JobResult]:
        """Run the jobs at the same time, one thread per device.

        A device that fails to start doesn't stop the others; its error is raised once they have all finished.
        """
        if len(jobs) == 1:
            return [self.one(jobs[0], model.fork(), printer)]
        outcomes: dict[int, JobResult | Exception] = {}

        def work(i: int, job: Job, fork: LockedModel) -> None:
            try:
                outcomes[i] = self.one(job, fork, printer)
            except Exception as e:  # noqa: BLE001 - handed to the main thread, which raises it
                outcomes[i] = e

        # Daemon threads, so Ctrl-C ends the run at once instead of waiting for every device. A daemon thread
        # never runs its cleanup, so on Ctrl-C this thread closes the devices before the run ends.
        threads = [
            threading.Thread(target=work, args=(i, job, model.fork()), daemon=True) for i, job in enumerate(jobs)
        ]
        for t in threads:
            t.start()
        try:
            for t in threads:
                t.join()
        except KeyboardInterrupt:
            self.close_all()
            raise
        return [_result(job, outcomes[i]) for i, job in enumerate(jobs)]


def _result(job: Job, outcome: JobResult | Exception) -> JobResult:
    """A job's result, or its error raised, naming the device (a jevtest error) or as it was (a bug)."""
    if isinstance(outcome, JevtestError):
        raise JevtestError(f"{job.tag}: {outcome}") from outcome
    if isinstance(outcome, Exception):
        raise outcome
    return outcome


def run_command(
    options: RunOptions, make_device: MakeDevice, make_client: MakeClient, clock: Clock, find_device: FindDevice
) -> int:
    """``jevtest run``: 0 if every test passed, 1 if any failed.

    Raises:
        JevtestError: Something needs fixing before tests can run (the message says what).
    """
    files, others = find_test_files(options.paths)
    loaded = _load(files, others, options.platforms)
    if options.platforms:
        loaded = _on_platforms(loaded, options.platforms)
    if options.tests:
        loaded = _only(loaded, options.tests)
    _check_builds(loaded)
    _check_options(loaded, options)
    _check_iphone_grants(loaded, _find_devices(loaded, find_device))
    root = Path(os.path.commonpath([f.parent for f in files]))
    out = results_folder(options.out, time.strftime("%Y%m%d-%H%M%S"))
    runs = Runs(make_device, clock, verbose=options.verbose)
    suites: list[JunitSuite] = []
    for suite, env in loaded:  # one file at a time; its devices at the same time
        label = suite.path.relative_to(root).with_suffix("").as_posix() if len(loaded) > 1 else ""
        try:
            done = _run_file(
                suite,
                env,
                label=label,
                out=out / label if label else out,
                runs=runs,
                options=options,
                make_client=make_client,
            )
        except JevtestError:
            if suites:  # the files that did run keep their report
                write_junit(out / "junit.xml", suites)
            raise
        suites += [JunitSuite(junit_name(r.job), r.result, r.logs) for r in done]
    write_junit(out / "junit.xml", suites)
    return _report_all(suites, files=len(loaded), junit=out / "junit.xml")


Loaded = list[tuple[Suite, dict[str, str]]]


def _check_builds(loaded: Loaded) -> None:
    """Every app build exists, and an Android App Bundle has bundletool to install it.

    Raises:
        TestFileError: A build isn't there.
        DeviceError: bundletool isn't.
    """
    missing = [app for suite, _ in loaded for app in suite.apps.values() if not app.exists()]
    if missing:
        tilde = " (a test file doesn't expand ~: write the path relative to the test file, or in full)"
        raise TestFileError(f"App not found: {missing[0]}{tilde if '~' in missing[0].parts else ''}")
    bundles = [app for suite, _ in loaded for app in suite.apps.values() if app.suffix.lower() == ".aab"]
    if bundles:
        try:
            bundletool_path()
        except DeviceError as e:
            raise DeviceError(f"{bundles[0].name}: {e}") from None


def _check_options(loaded: Loaded, options: RunOptions) -> None:
    """--prune-lock has a whole run and a lockfile to prune; a --lock that asks Jev has the API key to."""
    if options.prune_lock and (options.tests or options.platforms or options.lock is LockMode.OFF):
        raise TestFileError(
            "--prune-lock needs every test to run on every platform (no --test or --platform) and a lockfile "
            "(not --lock off): what a run skipped isn't unused"
        )
    if options.lock in (LockMode.REFRESH, LockMode.OFF):
        keyless = [suite.path.name for suite, env in loaded if not env.get(API_KEY) and _asks_jev(suite)]
        if keyless:
            raise TestFileError(
                f"--lock {options.lock} asks Jev about every do: and expect:, and {keyless[0]} has them, but "
                f"{API_KEY} is not set: put it in the .env next to the test file, or in the environment. {KEY_HELP}"
            )


def results_folder(parent: Path, stamp: str) -> Path:
    """A new folder for this run's results, made before any device is touched.

    One that can't be made would lose the whole run. Another run that started in the same second has `stamp`, so
    this one gets `stamp-2`, and so on.

    Raises:
        TestFileError: It can't be made.
    """
    for n in itertools.count(1):
        out = parent / (stamp if n == 1 else f"{stamp}-{n}")
        try:
            out.mkdir(parents=True)
        except FileExistsError:
            continue
        except OSError as e:
            raise TestFileError(f"--out {parent}: can't make the results folder {out} ({e.strerror})") from None
        return out
    raise AssertionError  # pragma: no cover - itertools.count never ends


def _find_devices(loaded: Loaded, find_device: FindDevice) -> set[str]:
    """Claim every device the files name, and say which are real iPhones.

    All are found before any test starts, so a missing device is reported now, not once other files have run.

    Raises:
        DeviceError: A device isn't running, another run has it, or the build doesn't suit it.
    """
    named = dict.fromkeys((p, d, suite.apps[p]) for suite, _ in loaded for p in suite.apps for d in suite.devices[p])
    iphones: set[str] = set()
    for platform, device, app in named:
        try:
            if find_device(platform, device, app):
                iphones.add(device)
        except DeviceError as e:
            raise DeviceError(f"{tag(platform.value, device)}: {e}") from None
    return iphones


def _check_iphone_grants(loaded: Loaded, iphones: set[str]) -> None:
    """A file that runs on a real iPhone has no `grant:` in its tests: Apple doesn't let anything pre-grant there."""
    for suite, _ in loaded:
        iphone = next((d for d in suite.devices.get(Platform.IOS, ()) if d in iphones), None)
        granting = next((name for name, step in suite.steps() if isinstance(step.action, Grant)), None)
        if iphone is not None and granting is not None:
            raise TestFileError(
                f"{suite.path.name} runs on the iPhone {iphone}, where jevtest can't pre-grant permissions (Apple "
                f"doesn't allow it), and test '{granting}' has a grant: step. Run it on a simulator, or tap the "
                "permission prompt instead"
            )


def _asks_jev(suite: Suite) -> bool:
    """Whether a test that runs (or one it uses) has a `do:` or an `expect:`."""
    return any(
        isinstance(step.action, Do) or any(isinstance(c, Expect) for c in step.checks) for _, step in suite.steps()
    )


def _report_all(suites: Sequence[JunitSuite], *, files: int, junit: Path) -> int:
    """The exit code; with several device runs, a line totalling them all."""
    passed = sum(s.result.passed for s in suites)
    failed = sum(s.result.failed for s in suites)
    if len(suites) > 1:
        runs = f"{plural(files, 'file')}, {len(suites)} device runs"
        print(f"\nAll: {passed}/{passed + failed} passed ({runs}). JUnit: {junit}")
    return 0 if failed == 0 else 1


def _load(files: Sequence[Path], others: Sequence[Path], platforms: Sequence[Platform]) -> Loaded:
    """Each test file, with the environment its ``${NAME}`` values came from.

    With `platforms`, each file is loaded with only its part on them. Every other YAML file found in a folder must
    be a library one of the test files includes, whether or not that file has a build for `platforms`.
    """
    loaded: Loaded = []
    for f in files:
        env = read_env(f.parent)
        loaded.append((load(f, env, platforms), env))
    included = {lib for suite, _ in loaded for lib in suite.includes}
    stray = [f for f in others if f not in included]
    if stray:
        raise TestFileError(
            f"{', '.join(str(f) for f in stray)}: no `app:` and not included by any test file. "
            "Add `app:` to run it, include it from a test file, or move it out of the folder"
        )
    return loaded


def _only(loaded: Loaded, names: Sequence[str]) -> Loaded:
    """Only the named tests, from whichever files have them."""
    known = {t.name for suite, _ in loaded for t in suite.tests}
    missing = [n for n in names if n not in known]
    for name in missing:
        users = [
            t.name
            for suite, _ in loaded
            if name in suite.library
            for t in suite.tests
            if any(isinstance(s.action, Use) and s.action.test == name for _, s in replace(suite, tests=(t,)).steps())
        ]
        if any(name in suite.library for suite, _ in loaded):
            runs_in = f"--test one that does: {', '.join(users)}" if users else "and no test does"
            raise TestFileError(f"'{name}' is a library test: it runs only where a test uses it; {runs_in}")
    if missing:
        raise TestFileError(f"No test named: {', '.join(missing)}")
    kept = [(replace(s, tests=_named(s.tests, names)), env) for s, env in loaded]
    return [(s, env) for s, env in kept if s.tests]


def _on_platforms(loaded: Loaded, platforms: Sequence[Platform]) -> Loaded:
    """The files with a build for `platforms` (loaded with only those): one without doesn't run, and says so.

    Raises:
        TestFileError: No file has a build for any of them.
    """
    wanted = " or ".join(platforms)
    for suite, _ in loaded:
        if not suite.apps:
            print(f"{suite.path.name}: no {wanted} build, so it doesn't run (--platform)", flush=True)
    kept = [(suite, env) for suite, env in loaded if suite.apps]
    if not kept:
        raise TestFileError(f"No test file has an {wanted} build: --platform {wanted} leaves nothing to run")
    return kept


def _named(tests: Sequence[Test], names: Sequence[str]) -> tuple[Test, ...]:
    return tuple(t for t in tests if t.name in names)


def _run_file(
    suite: Suite,
    env: dict[str, str],
    *,
    label: str,
    out: Path,
    runs: Runs,
    options: RunOptions,
    make_client: MakeClient,
) -> list[JobResult]:
    """Run one file on its devices, with its lockfile; prune the lockfile if asked."""
    printer = Printer(parallel=sum(len(suite.devices[p]) for p in suite.apps) > 1)
    if label:
        print(f"\n=== {label}{suite.path.suffix} ===", flush=True)
    jobs = plan(suite, out, label, printer)

    def connect() -> JevAsker:
        return make_client(suite.settings.model, env.get(API_KEY))

    model = LockedModel(suite.settings.model, suite.path.with_suffix(".lock.json"), options.lock, connect)
    try:
        done = runs.all(jobs, model, printer)
        if options.prune_lock:
            if any(r.result.failed for r in done):
                print(f"{model.path.name}: not pruned, because a test failed", flush=True)
            else:
                pruned = model.prune()
                print(f"{model.path.name}: pruned {plural(pruned, 'unused entry', 'unused entries')}", flush=True)
    finally:
        model.save()
    return done
