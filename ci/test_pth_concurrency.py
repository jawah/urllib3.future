from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
CLEANUP = (
    "_urllib3_future_cleanup.py",
    "urllib3_future_cleanup.start",
    "urllib3_future_cleanup.pth",
)
INACTIVE = tuple(name.replace(".", ".noop-") for name in CLEANUP)
_SITE_PACKAGES: tuple[Path, ...] | None = None
WORKER_CODE = """
import importlib.util
import os
from pathlib import Path
import urllib3
import urllib3_future

site = Path(urllib3_future.__file__).parent.parent
package = Path(urllib3.__file__).parent
if "URLLIB3_NO_OVERRIDE" in os.environ:
    assert package.parent.parent == site / ".u3f"
    assert urllib3.__version__ != urllib3_future.__version__
else:
    assert package == site / "urllib3"
    assert urllib3.__version__ == urllib3_future.__version__
assert Path(urllib3.__file__).parent.name == "urllib3"
assert Path(urllib3.exceptions.__file__).parent.name == "urllib3"
assert importlib.util.find_spec("urllib3.exceptions") is not None
"""


def run(*args: str) -> None:
    print("+", *args, flush=True)
    subprocess.run(args, check=True)


def remove(path: Path) -> None:
    for attempt in range(50):
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif path.exists() or path.is_symlink():
                path.unlink()
            return
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(0.01)


def site_packages() -> tuple[Path, ...]:
    global _SITE_PACKAGES
    if _SITE_PACKAGES is None:
        output = subprocess.check_output(
            [
                PYTHON,
                "-c",
                (
                    "import json, sysconfig; "
                    "print(json.dumps([sysconfig.get_path('purelib'), "
                    "sysconfig.get_path('platlib')]))"
                ),
            ],
            text=True,
        )
        _SITE_PACKAGES = tuple({Path(path).resolve() for path in json.loads(output)})
    return _SITE_PACKAGES


def clean() -> None:
    run(
        PYTHON,
        "-m",
        "pip",
        "uninstall",
        "--yes",
        "urllib3",
        "urllib3-future",
    )

    for root in site_packages():
        for name in (
            "urllib3",
            "urllib3_future",
            "urllib3_future.pth",
            "urllib3_future.start",
            "_urllib3_future_bootstrap.py",
            *CLEANUP,
            *INACTIVE,
            ".u3f",
        ):
            remove(root / name)
        for pattern in ("urllib3-*.dist-info", "urllib3_future-*.dist-info"):
            for path in root.glob(pattern):
                remove(path)

        leftovers = [
            path
            for pattern in (
                "urllib3",
                "urllib3_future",
                "urllib3_future.pth",
                "urllib3_future.start",
                "_urllib3_future_bootstrap.py",
                ".u3f",
                "urllib3-*.dist-info",
                "urllib3_future-*.dist-info",
            )
            for path in root.glob(pattern)
        ]
        assert not leftovers, f"incomplete cleanup: {leftovers}"


def install(requirement: Path) -> None:
    run(
        PYTHON,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        str(requirement),
    )


def burst(workers: int, timeout: float, code: str = WORKER_CODE) -> None:
    processes = [
        subprocess.Popen(
            [PYTHON, "-c", code],
            env=dict(os.environ, URLLIB3_NO_OVERRIDE="") if i % 2 else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(workers)
    ]
    deadline = time.monotonic() + timeout
    results = []
    try:
        for process in processes:
            stdout, stderr = process.communicate(
                timeout=max(deadline - time.monotonic(), 0.001)
            )
            results.append((stdout, stderr, process.returncode))
    except subprocess.TimeoutExpired:
        for process in processes:
            if process.poll() is None:
                process.kill()
        for process in processes:
            process.communicate()
        raise RuntimeError(
            f"concurrent startup exceeded the {timeout:g}s timeout"
        ) from None
    failures = [
        result
        for result in results
        if result[2]
        or "Error processing line" in result[1]
        or "Error resolving entry point" in result[1]
        or "Error in entry point" in result[1]
        or "Error in import line" in result[1]
    ]
    if failures:
        for stdout, stderr, returncode in failures:
            print(f"worker exited with {returncode}", file=sys.stderr)
            print(stdout, file=sys.stderr)
            print(stderr, file=sys.stderr)
        raise RuntimeError(f"{len(failures)}/{workers} workers failed")


def active_root() -> Path:
    matches = [root for root in site_packages() if (root / "urllib3_future").is_dir()]
    assert len(matches) == 1, f"expected one active site-packages root, got {matches}"
    return matches[0]


def verify_upstream(root: Path, wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.startswith("urllib3/") and not name.endswith("/"):
                assert (root / name).read_bytes() == archive.read(name), name


def check_incomplete_records(wheel: Path) -> None:
    root = active_root()
    for package, name in (
        ("urllib3", "_base_connection.py"),
        ("urllib3", "util/ssl_.py"),
        ("urllib3_future", "util/ssl_.py"),
    ):
        (record,) = root.glob(f"{package}-*.dist-info/RECORD")
        original = record.read_bytes()
        omitted = f"{package}/{name},".encode()
        partial = b"".join(
            row for row in original.splitlines(True) if not row.startswith(omitted)
        )
        assert partial != original
        try:
            record.write_bytes(partial)
            run(
                PYTHON,
                "-c",
                "import urllib3; assert not hasattr(urllib3, 'AsyncPoolManager')",
            )
            verify_upstream(root, wheel)
            assert not list((root / ".u3f").glob("*/urllib3"))
            assert all((root / name).is_file() for name in INACTIVE)
            assert not any((root / name).exists() for name in CLEANUP)
        finally:
            record.write_bytes(original)


def check_mixed_hashes(root: Path, wheel: Path) -> None:
    """Use different hashes for the same paths in the two installed wheels."""
    algorithms = {
        "urllib3/__init__.py": "sha384",
        "urllib3/_version.py": "sha512",
        "urllib3_future/__init__.py": "sha512",
        "urllib3_future/_version.py": "sha384",
        INACTIVE[0]: "sha512",
        INACTIVE[1]: "sha384",
    }
    for package in ("urllib3", "urllib3_future"):
        (record,) = root.glob(f"{package}-*.dist-info/RECORD")
        with record.open(encoding="utf-8", newline="") as file:
            rows = list(csv.reader(file))
        for row in rows:
            algorithm = algorithms.pop(row[0], None)
            if algorithm:
                digest = hashlib.new(algorithm, (root / row[0]).read_bytes()).digest()
                row[1] = (
                    algorithm
                    + "="
                    + base64.urlsafe_b64encode(digest).decode().rstrip("=")
                )
        with record.open("w", encoding="utf-8", newline="") as file:
            csv.writer(file).writerows(rows)
    assert not algorithms

    # An unsupported hash on just the cleanup module must block replacement.
    (record,) = root.glob("urllib3_future-*.dist-info/RECORD")
    valid = record.read_bytes()
    prefix = f"{INACTIVE[0]},sha512=".encode()
    assert prefix in valid
    try:
        record.write_bytes(valid.replace(prefix, f"{INACTIVE[0]},unknown=".encode()))
        run(
            PYTHON,
            "-c",
            "import urllib3; assert not hasattr(urllib3, 'AsyncPoolManager')",
        )
        verify_upstream(root, wheel)
        assert not (root / "urllib3" / ".u3f_sync").exists()
        assert not (root / ".u3f" / "pending").exists()
        assert not any((root / name).exists() for name in CLEANUP)
    finally:
        record.write_bytes(valid)


def verify(wheel: Path) -> None:
    root = active_root()
    source = root / "urllib3_future"
    destination = root / "urllib3"

    snapshots = list((root / ".u3f").glob("*/urllib3"))
    assert len(snapshots) == 1, snapshots
    verify_upstream(snapshots[0].parent, wheel)
    assert (destination / ".u3f_sync").is_file()
    assert all((root / name).is_file() for name in CLEANUP)
    assert not any((root / name).exists() for name in INACTIVE)
    assert not (root / ".u3f" / "stage").exists()
    assert not (root / ".u3f" / "pending").exists()
    mismatches = []
    for source_path in source.rglob("*"):
        if (
            not source_path.is_file()
            or "__pycache__" in source_path.parts
            or source_path.suffix in {".pyc", ".pyo"}
        ):
            continue
        destination_path = destination / source_path.relative_to(source)
        if (
            not destination_path.is_file()
            or source_path.read_bytes() != destination_path.read_bytes()
        ):
            mismatches.append(source_path.relative_to(source))
    assert not mismatches, f"source/destination mismatches: {mismatches}"


def build_wheel(directory: Path) -> Path:
    run(
        PYTHON,
        "-m",
        "pip",
        "wheel",
        "--disable-pip-version-check",
        "--no-deps",
        "--wheel-dir",
        str(directory),
        str(PROJECT_ROOT),
    )
    wheels = list(directory.glob("urllib3_future-*.whl"))
    assert len(wheels) == 1, f"expected one wheel, got {wheels}"
    return wheels[0]


def download_upstream_wheel(directory: Path, requirement: str = "urllib3") -> Path:
    run(
        PYTHON,
        "-m",
        "pip",
        "download",
        "--disable-pip-version-check",
        "--no-deps",
        "--dest",
        str(directory),
        requirement,
    )
    wheels = list(directory.glob("urllib3-*.whl"))
    assert len(wheels) == 1, f"expected one upstream wheel, got {wheels}"
    return wheels[0]


def exercise(
    label: str,
    requirements: tuple[Path, Path],
    workers: int,
    timeout: float,
    *,
    first_round: bool = False,
) -> None:
    print(f"\n--- {label} ---", flush=True)
    clean()
    for requirement in requirements:
        install(requirement)
        if requirement == requirements[0] and requirement.name.startswith(
            "urllib3_future-"
        ):
            run(PYTHON, "-c", "import urllib3, urllib3_future")
            assert not any((active_root() / name).exists() for name in CLEANUP)
    upstream = next(w for w in requirements if w.name.startswith("urllib3-"))
    if upstream == requirements[0]:
        check_incomplete_records(upstream)
        root = active_root()
        if first_round:
            check_mixed_hashes(root, upstream)
        subprocess.run(
            [
                PYTHON,
                "-c",
                "import urllib3; assert not hasattr(urllib3, 'AsyncPoolManager')",
            ],
            env=dict(os.environ, URLLIB3_NO_OVERRIDE="1"),
            check=True,
        )
        assert not any((root / name).exists() for name in CLEANUP)
        # Even the last file being in place is too early without the sync marker.
        check_interrupted_removal("__init__.py")
        assert not any((root / name).exists() for name in CLEANUP)
        if first_round:
            check_cleanup_retry(root)
    started = time.monotonic()
    burst(workers, timeout)
    verify(upstream)
    print(f"{label}: {workers} workers passed in {time.monotonic() - started:.2f}s")


def check_cleanup_retry(root: Path) -> None:
    """Fail each cleanup rename in turn. The next startup must resume it."""
    code = """
import os, sys
sys.path.insert(0, sys.argv[1])
import _urllib3_future_bootstrap as hook
replace = hook.replace
def interrupt(src, dst):
    if dst == os.path.join(sys.argv[1], sys.argv[2]):
        assert os.path.isfile(hook.SYNC_MARKER)
        raise PermissionError("temporary rename failure")
    replace(src, dst)
hook.replace = interrupt
hook.activate()
"""
    for index, name in enumerate(CLEANUP):
        run(PYTHON, "-S", "-c", code, str(root), name)
        assert (root / ".u3f" / "pending").is_file()
        assert (root / "urllib3" / ".u3f_sync").is_file()
        for i, active in enumerate(CLEANUP):
            assert (root / active).is_file() == (i < index)
            assert (root / INACTIVE[i]).is_file() == (i >= index)


def check_retired_modules() -> None:
    """Drop a fork-only module and one that upstream still ships."""
    package = active_root() / "urllib3"
    marker = package / ".u3f_sync"
    current = marker.read_bytes()
    module = package / "contrib" / "retired.py"
    shared = package / "_base_connection.py"
    original = shared.read_bytes()
    source = b"# retired module\n"
    digest = (
        base64.urlsafe_b64encode(hashlib.sha256(source).digest()).decode().rstrip("=")
    )
    previous = current + b"".join(
        f"urllib3_future/{name},sha256={digest},{len(source)}\n".encode()
        for name in ("contrib/retired.py", "_base_connection.py")
    )
    marker.write_bytes(previous)
    shared.write_bytes(source)
    module.write_bytes(b"# locally edited\n")
    run(PYTHON, "-c", "import urllib3")
    assert module.read_bytes() == b"# locally edited\n"
    assert shared.read_bytes() == source
    assert marker.read_bytes() == previous

    module.write_bytes(source)
    check_interrupted_removal("__init__.py")
    run(PYTHON, "-c", WORKER_CODE)
    assert not module.exists()
    assert shared.read_bytes() == original
    assert marker.read_bytes() == current


def check_interrupted_removal(after: str) -> None:
    root = active_root()
    (root / "urllib3" / "exceptions.py").unlink()
    code = """
import os, sys
sys.path.insert(0, sys.argv[1])
import _urllib3_future_bootstrap as hook
replace = hook.replace
def interrupt(src, dst):
    replace(src, dst)
    if dst == os.path.join(sys.argv[1], "urllib3", sys.argv[2]):
        os._exit(0)
hook.replace = interrupt
hook.activate()
raise AssertionError("repair never reached " + sys.argv[2])
"""
    run(PYTHON, "-S", "-c", code, str(root), after)
    assert (root / ".u3f" / "pending").exists()
    if after == "exceptions.py":
        assert (root / ".u3f" / "stage" / "fork" / "__init__.py").is_file()
    # An installer with cached interpreter information can remove the private
    # package without ever starting Python again.
    source = root / "urllib3_future"
    hidden = root / ".u3f" / "removed"
    source.rename(hidden)
    try:
        run(
            PYTHON,
            "-S",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import urllib3.exceptions, urllib3.poolmanager",
            str(root),
        )
    finally:
        hidden.rename(source)


def check_uninstall(
    wheel: Path, workers: int, timeout: float, *, pending_cleanup: bool = False
) -> None:
    """Race the first startups after removal and check the whole upstream tree."""
    root = active_root()
    (record,) = root.glob("urllib3-*.dist-info/RECORD")
    original = record.read_bytes()
    # pip can leave __pycache__ behind when it only knows about normal bytecode.
    run(PYTHON, "-O", "-c", "import urllib3_future")
    run(PYTHON, "-m", "pip", "uninstall", "--yes", "urllib3-future")
    pending = root / ".u3f" / "pending"
    if pending_cleanup:
        # Simulate removal between the last rename and clearing the marker.
        pending.write_bytes((root / "urllib3" / ".u3f_sync").read_bytes())
    burst(
        workers,
        timeout,
        "import urllib3.exceptions, urllib3.poolmanager; "
        "assert not hasattr(urllib3, 'AsyncPoolManager')",
    )
    assert not pending.exists()
    assert record.read_bytes() == original
    verify_upstream(root, wheel)
    with zipfile.ZipFile(wheel) as archive:
        expected = {
            p
            for p in archive.namelist()
            if p.startswith("urllib3/") and not p.endswith("/")
        }
    assert {
        p.relative_to(root).as_posix()
        for p in (root / "urllib3").rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    } == expected
    assert not list((root / "__pycache__").glob("_urllib3_future_cleanup.*.pyc"))
    for entry in (
        "urllib3_future.pth",
        "urllib3_future.start",
        "_urllib3_future_bootstrap.py",
        *CLEANUP,
        *INACTIVE,
    ):
        assert not (root / entry).exists(), entry


def main() -> None:
    if "site" in sys.modules:
        raise RuntimeError("run this harness with python -S")

    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--wheel", type=Path)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="urllib3-future-wheel-") as tmp:
        directory = Path(tmp)
        future_wheel = args.wheel.resolve() if args.wheel else build_wheel(directory)
        upstream_wheel = download_upstream_wheel(directory)
        with zipfile.ZipFile(future_wheel) as archive:
            assert not any(n.startswith("urllib3/") for n in archive.namelist())
            assert set(INACTIVE) <= set(archive.namelist())
            assert set(CLEANUP).isdisjoint(archive.namelist())
        v1 = directory / "v1"
        v1.mkdir()
        old_wheel = download_upstream_wheel(v1, "urllib3<2")
        clean()
        install(old_wheel)
        install(future_wheel)
        run(PYTHON, "-c", "import urllib3; assert urllib3.__version__.startswith('1.')")
        verify_upstream(active_root(), old_wheel)
        assert not (active_root() / ".u3f").exists()
        assert not any((active_root() / name).exists() for name in CLEANUP)
        assert future_wheel.is_file(), f"wheel does not exist: {future_wheel}"
        for round_number in range(1, args.rounds + 1):
            exercise(
                f"round {round_number}: upstream first",
                (upstream_wheel, future_wheel),
                args.workers,
                args.timeout,
                first_round=round_number == 1,
            )
            if round_number == 1:
                check_retired_modules()
                check_interrupted_removal("exceptions.py")
                check_interrupted_removal("__init__.py")
            check_uninstall(
                upstream_wheel,
                args.workers,
                args.timeout,
                pending_cleanup=round_number == 1,
            )
            exercise(
                f"round {round_number}: urllib3.future first",
                (future_wheel, upstream_wheel),
                args.workers,
                args.timeout,
            )


if __name__ == "__main__":
    main()
