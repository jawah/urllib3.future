"""urllib3-future is an enhanced, backward-compatible fork of urllib3 that
adds HTTP/2 and HTTP/3 support.

Python packaging has no native concept of package replacement, so this
mechanism resolves conflicts that arise when package managers install both
concurrently. When installed alongside urllib3 2.x, urllib3-future takes
precedence by default to ensure a consistent environment. We leave urllib3
1.x and packages from other locations alone.

The wheel ships the package under urllib3_future/. We copy it into urllib3/
so static tools see the same modules as Python. We never edit either RECORD.

Before replacing urllib3 2.x, we save a verified copy under .u3f/ when
possible. Set URLLIB3_NO_OVERRIDE before starting Python to skip replacement
and use that copy for this process if available.

After a successful replacement with a verified backup, rename the three
cleanup files. Their active names are outside the wheel's RECORD so that
the next Python startup can restore upstream after the installer removes
this module and the fork. The cleanup hook then removes its own files.

To keep both packages separate, see
https://github.com/jawah/urllib3.future#cohabitation-mode
"""

# This runs in every interpreter. Quote annotations for older Python versions
# and keep imports for verification and repair local.
import os
import sys
from os.path import dirname, isdir, isfile, join

SITE_PACKAGES = dirname(__file__)
EXTENDED_PACKAGE = join(SITE_PACKAGES, "urllib3_future")
# After replacement this directory contains the extended package.
UPSTREAM_PACKAGE = join(SITE_PACKAGES, "urllib3")

STATE_DIR = join(SITE_PACKAGES, ".u3f")
STAGE_DIR = join(STATE_DIR, "stage")
PENDING = join(STATE_DIR, "pending")
SYNC_MARKER = join(UPSTREAM_PACKAGE, ".u3f_sync")

METADATA_SUFFIXES = (".dist-info", ".egg-info")
REQUIRED_FILES = {"__init__.py", "exceptions.py", "_version.py", "poolmanager.py"}
CLEANUP_FILES = (
    "_urllib3_future_cleanup.noop-py",
    "urllib3_future_cleanup.noop-start",
    "urllib3_future_cleanup.noop-pth",
)
is_junction = getattr(os.path, "isjunction", None)


def activate() -> None:
    """Entry point for urllib3_future.pth and urllib3_future.start."""
    if "urllib3" in sys.modules or SITE_PACKAGES not in sys.path:
        return

    try:
        index = sys.path.index(SITE_PACKAGES)
        snapshot = select_package(index, "URLLIB3_NO_OVERRIDE" in os.environ)
        if snapshot:
            # Preserve the priority of every earlier entry on sys.path.
            sys.path.insert(index, snapshot)
    except (OSError, ValueError, ImportError):
        # A read-only or incomplete installation must not prevent Python startup.
        return


def select_package(index: int, prefer_upstream: bool) -> "str | None":
    """Return a path only when this process needs a separate copy of upstream."""
    for directory in sys.path[:index]:
        if directory and (
            isfile(join(directory, "urllib3", "__init__.py"))
            or isfile(join(directory, "urllib3.py"))
        ):
            return None

    for path in (
        EXTENDED_PACKAGE,
        UPSTREAM_PACKAGE,
        STATE_DIR,
        STAGE_DIR,
        PENDING,
        SYNC_MARKER,
    ):
        reject_link(path)

    upstream, extended = installed_distributions()
    if not extended or isfile(join(SITE_PACKAGES, "urllib3.py")):
        return None

    if not upstream:
        if prefer_upstream or has_other_installation(index):
            return None
        # A directory without metadata or one of our markers may be a checkout.
        if isdir(UPSTREAM_PACKAGE) and not (isfile(SYNC_MARKER) or isfile(PENDING)):
            return None
    elif prefer_upstream:
        # A previous startup may already have saved this version of upstream.
        snapshot = upstream_snapshot(read_record(upstream, "urllib3"))
        if snapshot:
            return snapshot

    record = read(record_path(SITE_PACKAGES, extended + "/RECORD"))
    files = parse_record(record, "urllib3_future")
    # Cleanup needs the original hashes after the installer removes our RECORD.
    stamp = upstream.encode() + b"\n" + record
    if not prefer_upstream and not isfile(PENDING) and is_current(stamp, files):
        return None

    os.makedirs(STATE_DIR, exist_ok=True)
    with open(reject_link(join(STATE_DIR, "lock")), "a+b") as lock:
        acquire_lock(lock.fileno())
        return repair((upstream, extended), files, stamp, prefer_upstream)


def has_other_installation(index: int) -> bool:
    """Check whether creating urllib3 here could shadow another installation."""
    import site

    # A virtual environment may still be adding site directories at this point.
    if sys.prefix != sys.base_prefix and site.ENABLE_USER_SITE is None:
        return True
    paths = sys.path[index + 1 :] + site.getsitepackages()
    return any(
        path != SITE_PACKAGES and isfile(join(path, "urllib3", "__init__.py"))
        for path in paths
    )


def installed_distributions() -> "tuple[str, str]":
    """Return the upstream and extended metadata directory names, or '' if absent."""
    entries = os.listdir(SITE_PACKAGES)

    def find(prefix: str) -> str:
        """Find a distribution by prefix, rejecting multiple matches."""
        matches = [
            name
            for name in entries
            if name.startswith(prefix) and name.endswith(METADATA_SUFFIXES)
        ]
        if len(matches) > 1:
            raise ValueError("Ambiguous installation")
        return matches[0] if matches else ""

    upstream = find("urllib3-")
    if upstream and not upstream.startswith("urllib3-2."):
        raise ValueError("Only urllib3 v2 can be replaced")
    return upstream, find("urllib3_future-")


def read_record(distribution: str, package: str) -> "dict[str, tuple[str, int]]":
    """Read the inventory of an installed distribution."""
    if not distribution:
        return {}
    return parse_record(
        read(record_path(SITE_PACKAGES, distribution + "/RECORD")), package
    )


def parse_record(record: bytes, package: str) -> "dict[str, tuple[str, int]]":
    """Return hashes and sizes for a package or the three root cleanup files."""
    contents = record.decode()
    # Most wheels have no quoted paths. Avoid importing csv and re at every startup.
    if '"' in contents:
        import csv

        try:
            rows = list(csv.reader(contents.splitlines(keepends=True), strict=True))
        except csv.Error as exc:
            raise ValueError("Invalid RECORD") from exc
    else:
        rows = [line.split(",") for line in contents.splitlines() if line]

    files = {}
    for path, digest, size in rows:
        if package:
            directory, _, name = path.partition("/")
            if directory != package or name.endswith((".pyc", ".pyo")):
                continue
        elif path in CLEANUP_FILES:
            name = path
        else:
            continue
        if name in files or not digest.startswith(("sha256=", "sha384=", "sha512=")):
            raise ValueError("Invalid RECORD")
        files[name] = digest, int(size)

    if not (REQUIRED_FILES if package else set(CLEANUP_FILES)) <= files.keys():
        raise ValueError("Incomplete RECORD")
    return files


def is_current(stamp: bytes, files: "dict[str, tuple[str, int]]") -> bool:
    """Check for interrupted repairs and reinstalls without hashing every file."""
    try:
        if isdir(STAGE_DIR) or read(SYNC_MARKER) != stamp:
            return False

        completed = os.stat(SYNC_MARKER).st_mtime_ns
        for name, (_, size) in files.items():
            stat = os.stat(join(UPSTREAM_PACKAGE, name))
            if stat.st_size != size or stat.st_mtime_ns > completed:
                return False

        # Installers can preserve timestamps. Compare the package identity too.
        return all(
            read(join(UPSTREAM_PACKAGE, name)) == read(join(EXTENDED_PACKAGE, name))
            for name in ("__init__.py", "_version.py")
        )
    except FileNotFoundError:
        return False


def repair(
    distributions: "tuple[str, str]",
    files: "dict[str, tuple[str, int]]",
    stamp: bytes,
    prefer_upstream: bool,
) -> "str | None":
    """Recheck under the lock in case another interpreter finished the repair."""
    if distributions != installed_distributions():
        return None
    if isdir(STAGE_DIR):
        clear_stage()
    current = not prefer_upstream and is_current(stamp, files)
    if current and not isfile(PENDING):
        return None

    check_sources(EXTENDED_PACKAGE, set(files))
    upstream, _ = distributions
    upstream_files = read_record(upstream, "urllib3")
    previous = previous_stamp()
    old_files = {}
    if previous and previous != stamp and not current:
        old_files = parse_record(previous.partition(b"\n")[2], "urllib3_future")

    os.mkdir(STAGE_DIR, 0o700)
    try:
        write(STAGE_DIR, ".u3f_stage", b"")
        snapshot = prepare_upstream(
            upstream, upstream_files, files.keys() | old_files.keys(), prefer_upstream
        )
        if prefer_upstream:
            return snapshot

        # Check the cleanup files before replacing upstream. Activate them only
        # after the completed copy has its sync marker.
        cleanup = prepare_cleanup(stamp, previous) if snapshot else []
        if not current:
            try:
                targets, retired = stage_package(
                    files, old_files, upstream_files, snapshot
                )
                if not publish(distributions, targets, stamp, previous, retired):
                    return None
            except OSError:
                # If a write fails, import from the verified copy when available.
                return snapshot
        for source, destination in cleanup:
            replace(source, destination)
        os.unlink(PENDING)
    finally:
        clear_stage()
    return None


def previous_stamp() -> "bytes | None":
    """Keep the previous wheel's hashes until all cleanup renames succeed."""
    for path in (PENDING, SYNC_MARKER):
        if isfile(path):
            stamp = read(path)
            # Older wheels stored just the contents of _version.py.
            if stamp.startswith((b"urllib3-2.", b"\n")):
                return stamp
    return None


def prepare_upstream(
    distribution: str,
    upstream_files: "dict[str, tuple[str, int]]",
    extended_files: "set[str]",
    prefer_upstream: bool,
) -> "str | None":
    """Save upstream before replacement, allowing for upgrades from older wheels."""
    if not upstream_files:
        return None

    # Reinstalling upstream can leave modules unique to urllib3-future in place.
    known = set(upstream_files)
    if isfile(SYNC_MARKER) or isfile(PENDING):
        known.update(extended_files)
    check_sources(UPSTREAM_PACKAGE, known)

    try:
        return upstream_snapshot(upstream_files, create=True)
    except (ValueError, FileNotFoundError):
        if prefer_upstream:
            raise

        # A previous repair may already have replaced this version of upstream.
        for marker in (PENDING, SYNC_MARKER):
            if (
                isfile(marker)
                and read(marker).partition(b"\n")[0] == distribution.encode()
            ):
                return None

        # Older wheels owned urllib3/ too. Upgrading can remove all shared files
        # before this hook first runs. Only repair if the remaining files match.
        shared = upstream_files.keys() & extended_files
        if any(os.path.lexists(join(UPSTREAM_PACKAGE, name)) for name in shared):
            raise
        remaining = {
            name: entry for name, entry in upstream_files.items() if name not in shared
        }
        if not remaining:
            raise
        verify_files(UPSTREAM_PACKAGE, remaining)
        return None


def upstream_snapshot(
    files: "dict[str, tuple[str, int]]", *, create: bool = False
) -> "str | None":
    """Find a verified copy of upstream, optionally creating it under the lock."""
    from base64 import urlsafe_b64decode
    from hashlib import sha256

    # Keep the existing snapshot key format regardless of the per-file hash.
    hashes = sorted(
        (name, urlsafe_b64decode(digest.partition("=")[2] + "==").hex())
        for name, (digest, _) in files.items()
    )
    key = sha256(repr(hashes).encode()).hexdigest()
    snapshot = reject_link(join(STATE_DIR, key))

    if isdir(snapshot):
        if os.listdir(snapshot) != ["urllib3"]:
            raise ValueError("Unexpected snapshot contents")
        verify_files(reject_link(join(snapshot, "urllib3")), files)
    elif create:
        staged = join(STAGE_DIR, "upstream")
        verify_files(UPSTREAM_PACKAGE, files, copy_to=join(staged, "urllib3"))
        os.rename(staged, snapshot)
    else:
        return None
    return snapshot


def stage_package(
    files: "dict[str, tuple[str, int]]",
    old_files: "dict[str, tuple[str, int]]",
    upstream_files: "dict[str, tuple[str, int]]",
    snapshot: "str | None",
) -> "tuple[set[str], set[str]]":
    """Stage the new wheel and check any modules dropped since the last repair."""
    staged = join(STAGE_DIR, "fork")
    verify_files(EXTENDED_PACKAGE, files, copy_to=staged)
    targets = set(files)
    retired = set()
    for name in old_files.keys() - files.keys():
        if not (name.endswith(".py") or os.path.basename(name) == "py.typed"):
            raise ValueError("Unexpected file")
        path = record_path(UPSTREAM_PACKAGE, name)
        if name in upstream_files:
            # Upstream still owns this path. An installer or a previous attempt
            # may already have restored it.
            if not snapshot:
                continue
            verify_files(
                join(snapshot, "urllib3"), {name: upstream_files[name]}, copy_to=staged
            )
            if isfile(path) and read(path) == read(join(staged, name)):
                continue
            targets.add(name)
        elif isfile(path):
            retired.add(name)
        if os.path.lexists(path):
            verify_files(UPSTREAM_PACKAGE, {name: old_files[name]})
    return targets, retired


def publish(
    distributions: "tuple[str, str]",
    files: "set[str]",
    stamp: bytes,
    previous: "bytes | None",
    retired: "set[str]",
) -> bool:
    """Install a verified copy and report whether it replaced an existing package."""
    staged = join(STAGE_DIR, "fork")
    existing = set()
    for name in files:
        current = record_path(UPSTREAM_PACKAGE, name)
        if isdir(current):
            return False
        if isfile(current):
            existing.add(name)
            # A same-size rewrite in the same second can reuse stale bytecode.
            path = join(staged, name)
            second = int(os.stat(path).st_mtime)
            if int(os.stat(current).st_mtime) == second:
                os.utime(path, (second - 1, second - 1))

    write(staged, ".u3f_sync", stamp)
    # Package installers do not take our lock. Check again before publishing.
    if distributions != installed_distributions():
        return False
    if not isdir(UPSTREAM_PACKAGE):
        os.rename(staged, UPSTREAM_PACKAGE)
        return False

    # Keep the old inventory through publication and cleanup activation. If only
    # a cleanup rename failed, the new sync marker lets us skip copying again.
    write(staged, ".pending", previous or stamp)
    replace(join(staged, ".pending"), PENDING)
    if isfile(SYNC_MARKER):
        os.unlink(SYNC_MARKER)

    # Fill gaps first. Publish the initializer only after its imports are in place.
    for name in sorted(
        files, key=lambda name: (name == "__init__.py", name in existing)
    ):
        destination = join(UPSTREAM_PACKAGE, name)
        if name not in existing:
            os.makedirs(dirname(destination), exist_ok=True)
        replace(join(staged, name), destination)

    for name in retired:
        os.unlink(record_path(UPSTREAM_PACKAGE, name))
    replace(join(staged, ".u3f_sync"), SYNC_MARKER)
    return True


def prepare_cleanup(stamp: bytes, previous: "bytes | None") -> "list[tuple[str, str]]":
    """Verify all three files and schedule the module before either hook."""
    files = parse_record(stamp.partition(b"\n")[2], "")
    pending = []
    for name in CLEANUP_FILES:
        target = name.replace(".noop-", ".")
        source = record_path(SITE_PACKAGES, name)
        destination = record_path(SITE_PACKAGES, target)
        if isdir(destination):
            raise ValueError("Unexpected cleanup directory")
        if isfile(destination):
            try:
                verify_files(SITE_PACKAGES, {target: files[name]})
            except ValueError:
                # Only replace an older hook if its own saved RECORD matches.
                if not previous or not isfile(source):
                    raise
                old = parse_record(previous.partition(b"\n")[2], "")
                verify_files(SITE_PACKAGES, {target: old[name]})
        if isfile(source):
            verify_files(SITE_PACKAGES, {name: files[name]})
            pending.append((source, destination))
        elif not isfile(destination):
            raise ValueError("Missing cleanup file")
    return pending


def check_sources(root: str, known: "set[str]") -> None:
    """Refuse to copy a package if its RECORD would omit any source files."""
    for directory, _, names in os.walk(root):
        for name in names:
            if name.endswith((".py", ".typed")):
                path = os.path.relpath(join(directory, name), root)
                if path.replace(os.sep, "/") not in known:
                    raise ValueError("Unrecorded source")


def verify_files(
    root: str, files: "dict[str, tuple[str, int]]", *, copy_to: "str | None" = None
) -> None:
    """Read each file once so we copy the exact bytes we verified."""
    import hashlib
    from base64 import urlsafe_b64encode

    for name, (digest, size) in files.items():
        algorithm, _, expected = digest.partition("=")
        data = read(record_path(root, name))
        actual = hashlib.new(algorithm, data).digest()
        if (
            len(data) != size
            or urlsafe_b64encode(actual).decode().rstrip("=") != expected
        ):
            raise ValueError("Modified package")
        if copy_to:
            write(copy_to, name, data)


def record_path(root: str, name: str) -> str:
    """Keep every component of a RECORD path within the package directory."""
    for part in name.split("/"):
        if part in ("", ".", "..") or "\\" in part or ":" in part:
            raise ValueError("Invalid RECORD path")
        root = reject_link(join(root, part))
    return root


def reject_link(path: str) -> str:
    """Return the path unless it is a symbolic link or a Windows junction."""
    if os.path.islink(path) or (is_junction and is_junction(path)):
        raise ValueError("Unexpected link")
    return path


def read(path: str) -> bytes:
    """Read the file as bytes, preserving its original line endings."""
    with open(path, "rb") as file:
        return file.read()


def write(root: str, name: str, data: bytes) -> None:
    """Create a staged file, failing if it already exists."""
    path = join(root, name)
    os.makedirs(dirname(path), exist_ok=True)
    with open(path, "xb") as file:
        file.write(data)


def acquire_lock(fd: int) -> None:
    """Hold the repair lock until the caller closes the file."""
    if sys.platform == "win32":
        import msvcrt
        import time

        os.lseek(fd, 0, os.SEEK_SET)
        # LK_LOCK retries only once per second.
        deadline = time.monotonic() + 10
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def replace(source: str, destination: str) -> None:
    """Replace a file atomically, retrying on Windows while it is in use."""
    import time

    for attempt in range(100):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == 99:
                raise
            time.sleep(min(0.002 * (attempt + 1), 0.05))


def clear_stage() -> None:
    """Remove staged copies only when the marker identifies them as ours."""
    import shutil

    marker = join(STAGE_DIR, ".u3f_stage")
    if isfile(marker):
        for name in ("fork", "upstream"):
            path = reject_link(join(STAGE_DIR, name))
            if isdir(path):
                shutil.rmtree(path)
        os.unlink(marker)
    os.rmdir(STAGE_DIR)
