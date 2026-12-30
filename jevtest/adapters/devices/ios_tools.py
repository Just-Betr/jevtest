"""iOS tooling: simulators and connected iPhones, Xcode signing, app bundles, and building and calling the agent.

Everything here runs on the Mac. `ios.IOSDevice` uses it.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import socket
import tempfile
import threading
import urllib.request
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from jevtest.adapters.shapes import replace_text
from jevtest.domain.failures import DeviceError

from . import tool_says as says
from .cache import AgentBuilds, cache_dir
from .common import Progress, ToolFailed, call_agent, run, run_bytes
from .tool_output import Object, as_list, as_object, as_text, dig, parse_json, parse_plist, text_at, texts

AGENT_SRC = Path(__file__).resolve().parent / "ios_agent"
"""The XCUITest agent's Xcode project, built the first time a version is needed."""


def _xcrun(args: list[str], *, timeout: float, check: bool = True) -> str:
    """Run one of Xcode's tools through xcrun: every iOS command goes through here first.

    Raises:
        DeviceError: This isn't a Mac with Xcode, or Xcode isn't the selected developer folder.
        ToolFailed: With `check`, the tool failed for another reason.
    """
    if shutil.which("xcrun") is None:
        raise DeviceError("iOS needs a Mac with Xcode: xcrun isn't on the PATH")
    try:
        return run(["xcrun", *args], timeout=timeout, check=check)
    except ToolFailed as e:
        if says.XCODE_TOOL_MISSING not in e.output:
            raise
        raise DeviceError(
            f"iOS needs Xcode, not only its Command Line Tools: xcrun can't find {args[0]}. Install Xcode and its iOS "
            "platform, then select it: sudo xcode-select -s /Applications/Xcode.app"
        ) from None


SIMCTL_TIMEOUT = 300
"""Seconds a simctl command may take. On a fresh CI Mac the first one is slow while the simulator service starts
(measured on GitHub's macos-15: `simctl list` took 132 s after the simulator had booted)."""


def simctl(*args: str, timeout: float = SIMCTL_TIMEOUT, check: bool = True) -> str:
    """Run ``xcrun simctl ...``."""
    return _xcrun(["simctl", *args], timeout=timeout, check=check)


def devicectl(*args: str, timeout: float = 300) -> Object:
    """Run ``xcrun devicectl ...`` and return its JSON result."""
    what = f"devicectl {' '.join(args[:3])}"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.json"
        _xcrun(["devicectl", *args, "--json-output", str(out)], timeout=timeout)
        return as_object(dig(parse_json(out.read_text(), what), "result") or {}, what)


_IOS_RUNTIME = re.compile(r"com\.apple\.CoreSimulator\.SimRuntime\.iOS-(\d+(?:-\d+)*)")
"""A simctl runtime identifier for iOS, and its version: ``com.apple.CoreSimulator.SimRuntime.iOS-26-5``."""


def _ios_version(runtime: str) -> tuple[int, ...] | None:
    """The iOS version a simctl runtime identifier names, e.g. (26, 5); None for another OS (watchOS, ...)."""
    found = _IOS_RUNTIME.fullmatch(runtime)
    return tuple(int(n) for n in found[1].split("-")) if found else None


@dataclass(frozen=True)
class Simulator:
    """An available iOS simulator, as simctl lists it."""

    udid: str
    name: str
    booted: bool
    version: tuple[int, ...]
    """The iOS version it runs, e.g. (26, 5)."""

    @property
    def runs(self) -> str:
        """What it runs, in words: ``iOS 26.5``."""
        return "iOS " + ".".join(map(str, self.version))


@dataclass(frozen=True)
class Phone:
    """A real iPhone paired with this Mac, as devicectl lists it."""

    udid: str
    name: str
    connected: bool
    """Plugged in with USB, or with a live connection over the network.

    A plugged-in iPhone left idle is listed with its connection down (measured: ``tunnelState`` ``disconnected``,
    ``transportType`` ``wired``, seconds after a run, on an unlocked iPhone 17 with iOS 27): starting the agent brings
    it back up. A locked one is found too, and starting the agent says it's locked.
    """


def simulators() -> list[Simulator]:
    """Available iOS simulators (not watchOS, tvOS, ...), newest iOS first, then by name."""
    what = "simctl list devices"
    by_runtime = as_object(dig(parse_json(simctl("list", "devices", "available", "-j"), what), "devices"), what)
    sims = [
        _simulator(raw, version)
        for runtime, listed in by_runtime.items()
        if (version := _ios_version(runtime)) is not None
        for raw in as_list(listed, what)
    ]
    by_name = sorted(sims, key=lambda s: (s.name, s.udid))
    return sorted(by_name, key=lambda s: s.version, reverse=True)  # a stable sort: by name within a version


def _simulator(raw: object, version: tuple[int, ...]) -> Simulator:
    d = as_object(raw, "a simctl device")
    return Simulator(
        udid=as_text(d.get("udid"), "a simulator's udid"),
        name=as_text(d.get("name"), "a simulator's name"),
        booted=as_text(d.get("state"), "a simulator's state") == "Booted",
        version=version,
    )


def phones() -> list[Phone]:
    """Real iPhones paired with this Mac, connected or not."""
    listed = as_list(devicectl("list", "devices").get("devices", []), "devicectl's device list")
    return [
        Phone(
            udid=text_at(d, "hardwareProperties", "udid"),
            name=text_at(d, "deviceProperties", "name"),
            connected=text_at(d, "connectionProperties", "tunnelState") == "connected"
            or text_at(d, "connectionProperties", "transportType") == "wired",
        )
        for d in listed
        if _iphone(d)
    ]


def _iphone(d: object) -> bool:
    return (text_at(d, "hardwareProperties", "reality"), text_at(d, "hardwareProperties", "platform")) == (
        "physical",
        "iOS",
    )


@dataclass(frozen=True)
class Target:
    """A booted simulator or a connected iPhone."""

    udid: str
    name: str
    physical: bool
    runs: str = ""
    """What it runs, to tell devices with the same name apart: ``iOS 26.5`` for a simulator."""


def find_target(wanted: str) -> Target:
    """The one booted simulator or connected iPhone with exactly this name or UDID.

    jevtest never boots, opens or unlocks a device.
    """
    sims, iphones = simulators(), phones()
    running = [Target(s.udid, s.name, physical=False, runs=s.runs) for s in sims if s.booted] + [
        Target(p.udid, p.name, physical=True) for p in iphones if p.connected
    ]
    matches = [t for t in running if wanted in (t.udid, t.name)]
    if not matches:
        # the name is right, but the device isn't ready: say what's wrong, rather than that there's no such device
        if any(wanted in (p.udid, p.name) for p in iphones):
            raise DeviceError(
                f"The iPhone '{wanted}' is paired but not connected: plug it in with USB, unlock it and keep it awake"
            )
        if any(wanted in (s.udid, s.name) for s in sims):
            raise DeviceError(
                f"The simulator '{wanted}' isn't booted: boot it (xcrun simctl boot \"{wanted}\"); jevtest never "
                "boots devices"
            )
        listed = ", ".join(f"{t.name} ({t.udid})" for t in running) or "none"
        raise DeviceError(
            f"No booted simulator or connected iPhone called '{wanted}' (names are exact). Running: {listed}"
        )
    if len(matches) > 1:
        listed = ", ".join(f"{t.udid} ({t.runs or 'an iPhone'})" for t in matches)
        raise DeviceError(f"Several devices are called '{wanted}' ({listed}): name one by its UDID")
    return matches[0]


def xcode_team(team: str) -> str:
    """Check the app's team is signed into Xcode (Settings > Accounts), so jevtest can sign its agent."""
    raw = run(["defaults", "export", "com.apple.dt.Xcode", "-"], check=False)
    what = "Xcode's signed-in teams"
    prefs: Object = parse_plist(raw.encode(), what) if raw.strip() else {}
    accounts = as_object(prefs.get("IDEProvisioningTeamByIdentifier", {}), what)
    ids = sorted({text_at(t, "teamID") for account in accounts.values() for t in as_list(account, what)} - {""})
    apple_ids = as_object(prefs.get("DVTDeveloperAccountManagerAppleIDLists", {}), what).values()
    # Xcode 27 can leave the team list empty for a signed-in account (measured, 27.3): xcodebuild judges then.
    unlisted = not ids and any(as_list(listed, what) for listed in apple_ids)
    if team not in ids and not unlisted:
        signed_in = ", ".join(ids) or "none"
        raise DeviceError(
            f"The app is signed by team {team}, which is not signed into Xcode (signed in: "
            f"{signed_in}). jevtest signs its agent with the app's team: in Xcode, Settings > "
            "Accounts, add the Apple Account for that team."
        )
    return team


def profile(app: Path) -> Object | None:
    """An app's embedded provisioning profile, decoded; None for a simulator build (it has none)."""
    path = app / "embedded.mobileprovision"
    if not path.exists():
        return None
    raw = run_bytes(["security", "cms", "-D", "-i", str(path)], check=False)
    return parse_plist(raw, f"{app.name}'s embedded.mobileprovision")


def provisioned_devices(app: Path) -> set[str]:
    """The device UDIDs an app's embedded provisioning profile allows."""
    prof = profile(app) or {}
    return set(texts(prof.get("ProvisionedDevices", []), f"{app.name}'s provisioned devices"))


def app_team(app: Path) -> str:
    """The Apple team that signed a device build: jevtest signs its agent with the same team."""
    prof = profile(app)
    if prof is None:
        raise DeviceError(
            f"{app.name} is not signed for a real iPhone (it has no provisioning profile). "
            "Build it for the device, signed with your team."
        )
    teams = texts(prof.get("TeamIdentifier", []), f"{app.name}'s team")
    if len(teams) != 1:
        raise DeviceError(
            f"{app.name}'s provisioning profile names {len(teams)} teams ({', '.join(teams)}); expected one"
        )
    return teams[0]


# Devices tested at the same time share the agent build: one builds and starts it at a time.
AGENT_LOCK = threading.Lock()


AGENT_BUILDS = "ios-agent-"
"""How the agent's cached build folders start: part of the path xcodebuild runs it from."""


def agent_builds(team: str) -> AgentBuilds:
    """The agent's cached builds: for simulators (`team` empty), or signed by `team` for its iPhones."""
    return AgentBuilds(AGENT_BUILDS, f"-{team}" if team else "")


def orphaned_agents(processes: str, udid: str) -> list[int]:
    """The agents a killed run left running on the device `udid`, from `ps -axo pid=,ppid=,command=`.

    Killed outright (`kill -9`), a run can't stop the `xcodebuild` that runs its agent: it goes on running, the
    agent with it (measured: parent then pid 1, still running a minute later). One of those is running jevtest's
    agent build on that device, with no run left to own it.
    """
    found: list[int] = []
    for line in processes.splitlines():
        pid, ppid, command = ([*line.split(None, 2), "", ""])[:3]
        if (
            ppid == "1"
            and "xcodebuild test-without-building" in command
            and f"/{AGENT_BUILDS}" in command
            and f"-destination id={udid}" in command
        ):
            found.append(int(pid))
    return found


def remove_port_logs() -> None:
    """Remove the agent logs jevtest 0.9.1 left, one per run, named by port (``ios-agent-8123.log``).

    Since 0.9.2 there is one log per device. Remove this in 1.0, when no 0.9.1 cache is left.
    """
    for log in cache_dir().glob("ios-agent-*.log"):
        if re.fullmatch(r"ios-agent-\d+\.log", log.name):
            log.unlink(missing_ok=True)


UNSCRUBBED = re.compile("Type '(?!\N{HORIZONTAL ELLIPSIS})")
"""Where an agent log still holds what was typed."""


def remove_typed_text(progress: Progress) -> None:
    """Take typed text, passwords included, out of what jevtest 0.10.2 and older left on this computer.

    Their agent logs hold it, and so do the result bundles Xcode kept in DerivedData for the agent (``JevAgent``,
    jevtest's own project). Since 0.10.3 neither is written. Remove this in 1.0, when nothing older is left.
    """
    cleaned = 0
    for log in cache_dir().glob("ios-agent-*.log"):
        scrub = says.TypedText()
        with contextlib.suppress(OSError):  # not ours to change, or gone meanwhile
            old = log.read_text(encoding="utf-8", errors="replace")
            new = "".join(scrub(line) for line in old.splitlines(keepends=True))
            # a clean log is left alone: it may be one another device's agent is writing now
            if new != old and UNSCRUBBED.search(old):
                replace_text(log, new)
                cleaned += 1
    for results in Path.home().glob("Library/Developer/Xcode/DerivedData/JevAgent-*/Logs/Test/*.xcresult"):
        shutil.rmtree(results, ignore_errors=True)
        cleaned += 1
    if cleaned:
        progress(f"removed typed text an older jevtest left in {cleaned} iOS logs and Xcode results")


def free_port() -> int:
    """A free local port for the agent to listen on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
    return port


def check_build(app: Path, info: Object, *, physical: bool, device: str) -> None:
    """Raise `DeviceError` unless the build (its Info.plist `info`) runs on this kind of device."""
    platforms = texts(info.get("CFBundleSupportedPlatforms", []), f"{app.name}'s supported platforms")
    needed = "iPhoneOS" if physical else "iPhoneSimulator"
    if platforms and needed not in platforms:
        where = f"a real iPhone ({device})" if physical else "the iOS Simulator"
        how = "a device build signed with your team" if physical else "a build with `-sdk iphonesimulator`"
        raise DeviceError(f"{app.name} is built for {', '.join(platforms)}, not {where}. Use {how}.")


def info_plist(app: Path) -> Object:
    """A build's Info.plist: from an .app, or read from inside a .zip / .ipa without unpacking it.

    Raises:
        DeviceError: It isn't an iOS build, or has no readable Info.plist.
    """
    try:
        if _is_archive(app):
            with zipfile.ZipFile(app) as z:
                raw = z.read(f"{_app_in_archive(app, z.namelist())}/Info.plist")
        else:
            raw = (_app_dir(app) / "Info.plist").read_bytes()
    except (KeyError, *UNREADABLE) as e:
        raise DeviceError(f"{app.name} has no readable Info.plist ({e})") from None
    return parse_plist(raw, f"{app.name}'s Info.plist")


def app_bundle(app: Path, workdir: Path) -> Path:
    """The build's .app: itself, or unpacked into `workdir` from a .zip / .ipa.

    Raises:
        DeviceError: It isn't an iOS build, or can't be unpacked.
    """
    if not _is_archive(app):
        return _app_dir(app)
    try:
        with zipfile.ZipFile(app) as z:
            inside = _app_in_archive(app, z.namelist())
            z.extractall(workdir)
    except UNREADABLE as e:
        raise DeviceError(f"{app.name} can't be unpacked ({e})") from None
    return workdir / inside


UNREADABLE = (OSError, zipfile.BadZipFile, zlib.error, RuntimeError)
"""What reading a damaged .zip / .ipa raises, or one that's encrypted or packed in a way Python can't read."""


NOT_A_BUILD = "iOS needs an .app (or a .zip/.ipa containing one), got {name}"


def _is_archive(app: Path) -> bool:
    return app.suffix.lower() in (".zip", ".ipa") and zipfile.is_zipfile(app)


def _app_dir(app: Path) -> Path:
    if app.suffix.lower() != ".app" or not app.is_dir():
        raise DeviceError(NOT_A_BUILD.format(name=app.name))
    return app


def _app_in_archive(app: Path, names: list[str]) -> PurePosixPath:
    """The .app a .zip / .ipa holds: the outermost (an .ipa's `Payload/X.app`, not an extension's .app inside it)."""
    apps = {
        PurePosixPath(*parts[: i + 1])
        for parts in (PurePosixPath(n).parts for n in names)
        for i, part in enumerate(parts)
        if part.endswith(".app")
    }
    if not apps:
        raise DeviceError(NOT_A_BUILD.format(name=app.name))
    return min(apps, key=lambda p: (len(p.parts), str(p)))


def http_post(url: str, body: Mapping[str, object], timeout: float, token: str) -> Object:
    """A POST to the agent, carrying the run's token (the agent refuses a request without it); its JSON reply."""
    headers = {"Content-Type": "application/json", "X-Jevtest-Token": token}
    req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode(), headers=headers)
    return as_object(parse_json(call_agent(req, timeout), "the iOS agent's reply"), "the iOS agent's reply")


def build_agent_with_xcodebuild(out: Path, destination: str, signing: list[str]) -> None:
    """Build the agent for `destination` into `out`, signed as `signing` says (nothing for a simulator)."""
    run(
        [
            "xcodebuild",
            "build-for-testing",
            "-project",
            str(AGENT_SRC / "JevAgent.xcodeproj"),
            "-scheme",
            "JevAgent",
            "-destination",
            destination,
            "-derivedDataPath",
            str(out),
            "-quiet",
            *signing,
        ],
        timeout=900,
    )
