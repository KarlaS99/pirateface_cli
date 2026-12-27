"""Shared path checks: whether a path is a regular file of a given size, and whether it is a link."""

import sys


def size_matches(path, size):
    """True when path is a regular file whose size equals size. An unreadable or missing path is never a match."""
    if path is None:
        return False
    try:
        return path.is_file() and path.stat().st_size == size
    except OSError:
        return False


def skip_line(source):
    """The "Skipping ...: unreadable or wrong size" line for a source that did not match the expected size."""
    return f"Skipping {source}: unreadable or wrong size"


def warn_skip(source):
    """Print the skip line for a source that exists but does not match the expected size.

    Missing sources stay silent: in from_cache a blob that is not in the cache is an expected skip,
    not a warning."""
    if source is not None and (source.is_file() or source.exists()):
        print(skip_line(source), file=sys.stderr)


def is_link(path):
    """A symlink, or a Windows directory junction. A junction is not a symlink to is_symlink(), and it needs no
    administrator rights to create, so both have to be checked."""
    return path.is_symlink() or path.is_junction()
