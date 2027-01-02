"""Declarative container image builder and Dockerfile build client (``Image``).

Provides Modal-style immutable chaining backed by ``POST /v3/sandboxes/builds``:

    image = (
        Image.debian_slim("3.12")
        .apt_install("git", "curl")
        .uv_pip_install("torch", "transformers")
        .workdir("/workspace")
    )
    image_ref = await image.build(client)
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import functools
import gzip
import hashlib
import importlib.util
import io
import json
import os
import posixpath
import re
import shlex
import tarfile
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from ._http import _api_request, _generated_sandboxes_client, _to_dict
from .errors import SandboxBuildError, SandboxStreamError, SandboxUnreachableError

if TYPE_CHECKING:
    from ..client import AsyncHedra

_PYTHON_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$", re.ASCII)
_APT_PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+:~=_-]*$", re.ASCII)
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$", re.ASCII)
_WORKDIR_RE = re.compile(r"^/[A-Za-z0-9._/@:+-]*$", re.ASCII)
_OCI_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@:+-]*$", re.ASCII)
_BUILD_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", re.ASCII)
_SECRET_MOUNT_RE = re.compile(r"--mount\s*=\s*[^\s]*type=(?:secret|ssh)\b", re.IGNORECASE)
_RUN_FLAG_RE = re.compile(r"^--?(?:mount|network|security|chmod|chown|link)(?:$|=)", re.IGNORECASE)
_URL_CREDENTIAL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/@\s]*:[^/@\s]*@")
_CONTROL_OR_LINE_BREAK_RE = re.compile(r"[\x00-\x1f\x7f\u0085\u2028\u2029]")
_SUPPORTED_PLATFORMS = frozenset({"linux/amd64", "linux/arm64"})
_STAGING_ROOT = ".hedra_ctx"
_PYTHON_SOURCE_DEFAULT_IGNORES = (
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".git",
    ".pytest_cache",
)


def _check_no_url_credentials(value: str, what: str) -> None:
    if _URL_CREDENTIAL_RE.search(value):
        raise ValueError(
            f"{what} appears to embed URL credentials (user:password@host); "
            "pass secrets at runtime via sandbox env refs instead of baking them into images"
        )


def _check_text(value: Any, what: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise ValueError(f"{what} must be a {'string' if allow_empty else 'non-empty string'}")
    if _CONTROL_OR_LINE_BREAK_RE.search(value):
        raise ValueError(f"{what} cannot contain control or newline characters")
    return value


def _check_stripped_text(value: Any, what: str) -> str:
    cleaned = _check_text(value, what).strip()
    if not cleaned:
        raise ValueError(f"{what} must be a non-empty string")
    return cleaned


def _check_base_ref(value: Any, what: str) -> str:
    cleaned = _check_stripped_text(value, what)
    if any(ch.isspace() for ch in cleaned) or not _OCI_REF_RE.fullmatch(cleaned):
        raise ValueError(f"{what} must be a valid single-line OCI image reference")
    return cleaned


def _check_command(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("each command must be a non-empty string")
    if _CONTROL_OR_LINE_BREAK_RE.search(value):
        raise ValueError("command cannot contain control or newline characters")
    stripped = value.lstrip()
    if stripped.startswith("-") or _RUN_FLAG_RE.match(stripped):
        raise ValueError("command cannot start with a Dockerfile RUN flag ('-')")
    if _SECRET_MOUNT_RE.search(value):
        raise ValueError("build secret mounts (--mount=type=secret|ssh) are not supported")
    _check_no_url_credentials(value, "command")
    return value


def _check_extra_options(extra_options: Any) -> tuple[str, ...]:
    if not isinstance(extra_options, str):
        raise ValueError("extra_options must be a string")
    opts = extra_options.strip()
    if not opts:
        return ()
    _check_text(opts, "extra_options")
    _check_no_url_credentials(opts, "extra_options")
    if _SECRET_MOUNT_RE.search(opts):
        raise ValueError("build secret mounts (--mount=type=secret|ssh) are not supported")
    tokens = tuple(shlex.split(opts))
    for tok in tokens:
        if not tok.strip():
            raise ValueError("extra_options must not contain empty tokens")
        if _SECRET_MOUNT_RE.search(tok) or _RUN_FLAG_RE.match(tok):
            raise ValueError(f"unsupported build flag in extra_options: {tok!r}")
        _check_no_url_credentials(tok, "extra_options")
    return tokens


def _check_platform(platform: str) -> str:
    cleaned = _check_stripped_text(platform, "platform")
    if cleaned not in _SUPPORTED_PLATFORMS:
        raise ValueError(f"platform {platform!r} is not supported; expected one of {sorted(_SUPPORTED_PLATFORMS)}")
    return cleaned


def _check_build_args(build_args: Mapping[str, str] | None) -> tuple[tuple[str, str], ...]:
    if not build_args:
        return ()
    pairs: list[tuple[str, str]] = []
    for key, val in sorted(build_args.items()):
        _check_text(key, "build_args key")
        if not _ENV_KEY_RE.fullmatch(key):
            raise ValueError(f"invalid build_args key {key!r}")
        _check_text(val, f"build_args[{key!r}]", allow_empty=True)
        pairs.append((key, val))
    return tuple(pairs)


def _check_target(target: str | None) -> str | None:
    if target is None:
        return None
    cleaned = _check_stripped_text(target, "target")
    if not _BUILD_TARGET_RE.fullmatch(cleaned):
        raise ValueError(f"invalid build target {target!r}")
    return cleaned


def _check_remote_path(remote_path: Any) -> str:
    cleaned = _check_text(remote_path, "remote_path").strip()
    if not cleaned:
        raise ValueError("remote_path must be a non-empty string")
    if "$" in cleaned:
        raise ValueError(
            f"remote_path must not contain '$' (Dockerfile COPY expands environment variables): {remote_path!r}"
        )
    return cleaned


def _check_local_path(local_path: str | os.PathLike[str], what: str) -> str:
    raw = os.fspath(local_path)
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{what} must be a non-empty path")
    if "\x00" in raw:
        raise ValueError(f"{what} must not contain NUL bytes")
    return raw


# BuildKit (moby/patternmatcher) fails a build with "syntax error in pattern" when a cleaned
# `.dockerignore` pattern either makes Go's `filepath.Match(pattern, ".")` return an error, or
# turns into a regular expression Go's regexp package refuses once a path is checked against it.
# Both are ported below, so this refuses exactly what BuildKit refuses: a stricter check would
# reject `.dockerignore` files that build fine.


def _go_get_esc(chunk: str, i: int) -> tuple[str, int] | None:
    n = len(chunk)
    if i >= n or chunk[i] in "-]":
        return None
    if chunk[i] == "\\":
        i += 1
        if i >= n:
            return None
    r = chunk[i]
    i += 1
    if i >= n:
        return None
    return r, i


def _go_scan_chunk(pattern: str) -> tuple[bool, str, str]:
    star = False
    while pattern.startswith("*"):
        pattern = pattern[1:]
        star = True
    in_range = False
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            if i + 1 < len(pattern):
                i += 1
        elif c == "[":
            in_range = True
        elif c == "]":
            in_range = False
        elif c == "*" and not in_range:
            return star, pattern[:i], pattern[i:]
        i += 1
    return star, pattern, ""


def _go_match_chunk(chunk: str, s: str) -> tuple[str, bool] | None:
    """``(rest, ok)``, or ``None`` for Go's ``ErrBadPattern``."""
    failed = False
    i = 0
    n = len(chunk)
    while i < n:
        failed = failed or not s
        c = chunk[i]
        if c == "[":
            r = "\0"
            if not failed:
                r, s = s[0], s[1:]
            i += 1
            negated = False
            if i < n and chunk[i] == "^":
                negated = True
                i += 1
            match = False
            ranges = 0
            while True:
                if i < n and chunk[i] == "]" and ranges:
                    i += 1
                    break
                esc = _go_get_esc(chunk, i)
                if esc is None:
                    return None
                lo, i = esc
                hi = lo
                if chunk[i] == "-":
                    esc = _go_get_esc(chunk, i + 1)
                    if esc is None:
                        return None
                    hi, i = esc
                match = match or lo <= r <= hi
                ranges += 1
            failed = failed or match == negated
        elif c == "?":
            if not failed:
                failed = s[0] == "/"
                s = s[1:]
            i += 1
        else:
            if c == "\\":
                i += 1
                if i >= n:
                    return None
            if not failed:
                failed = chunk[i] != s[0]
                s = s[1:]
            i += 1
    return ("", False) if failed else (s, True)


def _go_match_dot_ok(pattern: str) -> bool:
    """Whether Go's ``filepath.Match(pattern, ".")`` returns no error."""
    name = "."
    while pattern:
        star, chunk, pattern = _go_scan_chunk(pattern)
        if star and not chunk:
            return True
        res = _go_match_chunk(chunk, name)
        if res is None:
            return False
        rest, ok = res
        if ok and (not rest or pattern):
            name = rest
            continue
        if not star:
            return True
        matched = False
        i = 0
        while i < len(name) and name[i] != "/":
            res = _go_match_chunk(chunk, name[i + 1 :])
            if res is None:
                return False
            rest, ok = res
            if ok and not (not pattern and rest):
                name = rest
                matched = True
                break
            i += 1
        if not matched:
            return True
    return True


def _buildkit_regex(pattern: str) -> str | None:
    """The regular expression patternmatcher builds for ``pattern``, or ``None`` if it needs none."""
    out = ["^"]
    kind = "exact"
    i = 0
    n = len(pattern)
    first = True
    while i < n:
        ch = pattern[i]
        i += 1
        if ch == "*":
            if i < n and pattern[i] == "*":
                i += 1
                if i < n and pattern[i] == "/":
                    i += 1
                if i >= n:
                    if kind == "exact":
                        kind = "prefix"
                    else:
                        out.append(".*")
                        kind = "regexp"
                else:
                    out.append("(.*/)?")
                    kind = "regexp"
                if first:
                    kind = "suffix"
            else:
                out.append("[^/]*")
                kind = "regexp"
        elif ch == "?":
            out.append("[^/]")
            kind = "regexp"
        elif ch in ".+()$":
            # patternmatcher means to escape `{`, `|` and `}` too, but its byte table drops them.
            out.append("\\" + ch)
        elif ch == "\\":
            if i < n:
                out.append("\\" + pattern[i])
                i += 1
                kind = "regexp"
            else:
                out.append("\\")
        elif ch in "[]":
            out.append(ch)
            kind = "regexp"
        else:
            out.append(ch)
        first = False
    return "".join(out) + "$" if kind == "regexp" else None


_RE2_POSIX_CLASSES = frozenset(
    ("alnum", "alpha", "ascii", "blank", "cntrl", "digit", "graph", "lower", "print", "punct", "space", "upper")
    + ("word", "xdigit")
)


def _re2_escape_end(regex: str, i: int, *, in_class: bool) -> int | None:
    """Index past the escape starting at ``regex[i] == "\\"`` as Go's regexp reads it, or ``None``."""
    n = len(regex)
    if i + 1 >= n:
        return None  # trailing backslash
    c = regex[i + 1]
    j = i + 2
    if c < "\x80" and not c.isalnum():
        return j  # an escaped punctuation character is itself (``\\_`` included)
    if c in "dDsSwW" or c in "afnrtv":
        return j
    if not in_class and c in "AbBz":
        return j
    if c in "pP":
        if j < n and regex[j] == "{":
            # A Unicode category or script name; the name itself is not checked against Go's tables.
            close = regex.find("}", j)
            name = regex[j + 1 : close].lstrip("^") if close > j else ""
            return close + 1 if name.replace("_", "").isalpha() else None
        return j + 1 if j < n and regex[j] in "CLMNPSZclmnpsz" else None
    if c == "Q" and not in_class:
        end = regex.find("\\E", j)
        return n if end < 0 else end + 2
    if c in "1234567" and not (j < n and "0" <= regex[j] <= "7"):
        return None  # a backreference
    if c in "01234567":
        k = j
        while k < n and k < j + 2 and "0" <= regex[k] <= "7":
            k += 1
        return k
    if c == "x":
        if j < n and regex[j] == "{":
            close = regex.find("}", j)
            digits = regex[j + 1 : close] if close > j else ""
            if not digits or not all(d in "0123456789abcdefABCDEF" for d in digits):
                return None
            significant = digits.lstrip("0") or "0"
            return close + 1 if len(significant) <= 6 and int(significant, 16) <= 0x10FFFF else None
        hexes = regex[j : j + 2]
        return j + 2 if len(hexes) == 2 and all(d in "0123456789abcdefABCDEF" for d in hexes) else None
    return None


_RE2_CONTROL_ESCAPES = {"a": "\a", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def _re2_class_char(regex: str, i: int) -> tuple[str | None, int] | None:
    """One class member: ``(char, next)`` (``char`` is ``None`` for a class like ``\\d``), or ``None``."""
    if i >= len(regex):
        return None
    if regex[i] != "\\":
        return regex[i], i + 1
    end = _re2_escape_end(regex, i, in_class=True)
    if end is None:
        return None
    c = regex[i + 1]
    if c in "dDsSwWpP":
        return None, end
    if c in _RE2_CONTROL_ESCAPES:
        return _RE2_CONTROL_ESCAPES[c], end
    if c in "01234567":
        return chr(int(regex[i + 1 : end], 8)), end
    if c == "x":
        return chr(int(regex[i + 2 : end].strip("{}"), 16)), end
    return c, end


_RE2_REPEAT = re.compile(r"\{(0|[1-9][0-9]*)(,(0|[1-9][0-9]*)?)?\}")


def _re2_class_end(regex: str, i: int) -> int | None:
    """Index past the class opening at ``regex[i] == "["``, or ``None`` if Go's regexp refuses it."""
    n = len(regex)
    i += 1
    if i < n and regex[i] == "^":
        i += 1
    first = True
    while True:
        if i >= n:
            return None  # missing closing ]
        if regex[i] == "]" and not first:
            return i + 1
        first = False
        if regex.startswith("[:", i):
            close = regex.find(":]", i + 2)
            if close >= 0:
                if regex[i + 2 : close].lstrip("^") not in _RE2_POSIX_CLASSES:
                    return None
                i = close + 2
                continue
        member = _re2_class_char(regex, i)
        if member is None:
            return None
        lo, i = member
        if lo is not None and i + 1 < n and regex[i] == "-" and regex[i + 1] != "]":
            high = _re2_class_char(regex, i + 1)
            if high is None:
                return None
            hi, i = high
            if hi is None or hi < lo:
                return None  # invalid character class range


def _re2_accepts(regex: str) -> bool:
    """Whether Go's ``regexp.Compile`` accepts ``regex`` (the subset patternmatcher generates).

    patternmatcher escapes only ``.+()$``, so a ``{n}``, ``|`` or class from the
    pattern reaches the regexp as written.
    """
    i = 0
    n = len(regex)
    # What a repetition would apply to: nothing (start of an alternative or group), an atom, or
    # another repetition (`lazy_ok` while a single `?` may still make that one non-greedy).
    prev = "none"
    lazy_ok = False
    while i < n:
        ch = regex[i]
        repeat_end: int | None = None
        if ch in "*+?":
            repeat_end = i + 1
        elif ch == "{":
            m = _RE2_REPEAT.match(regex, i)
            if m is not None:
                lo_count = int(m.group(1))
                hi_count = lo_count if m.group(2) is None else (int(m.group(3)) if m.group(3) else -1)
                if lo_count > 1000 or hi_count > 1000 or (hi_count >= 0 and lo_count > hi_count):
                    return False  # invalid repeat count
                repeat_end = m.end()
        if repeat_end is not None:
            if prev == "repeat" and ch == "?" and lazy_ok:
                lazy_ok = False
            elif prev == "none":
                return False  # missing argument to repetition operator
            elif prev == "repeat":
                return False  # invalid nested repetition operator
            else:
                prev = "repeat"
                lazy_ok = True
            i = repeat_end
            continue
        if ch in "(|":
            prev = "none"
            i += 1
            continue
        if ch == "\\":
            end = _re2_escape_end(regex, i, in_class=False)
        elif ch == "[":
            end = _re2_class_end(regex, i)
        else:
            end = i + 1
        if end is None:
            return False
        prev = "atom"
        i = end
    return True


def _buildkit_accepts_pattern(pattern: str) -> bool:
    """Whether BuildKit accepts the cleaned ``.dockerignore`` pattern ``pattern``.

    It refuses an unclosed or empty class (``x/[``, ``w[a/``, ``q[]]z``,
    ``logs/*.[ch``), a trailing ``\\``, a range without an end, an escape Go's
    regexp rejects (``\\q``) and a repeat it rejects (``a*{2}``). Checked
    against moby/patternmatcher v0.6.1 built with Go 1.27.
    """
    if not _go_match_dot_ok(pattern):
        return False
    regex = _buildkit_regex(pattern)
    return regex is None or _re2_accepts(regex)


def _parse_ignore_patterns(patterns: Sequence[str], *, dockerignore: str | None = None) -> list[tuple[bool, str]]:
    """Parse ignore lines into ``(negated, pattern)`` rules.

    With ``dockerignore`` (the file's path, for the message), a pattern BuildKit
    would reject raises ``ValueError`` here instead of failing the remote build.
    """
    rules: list[tuple[bool, str]] = []
    for idx, raw_line in enumerate(patterns):
        if idx == 0:
            raw_line = raw_line.lstrip("\ufeff")
        # BuildKit treats only lines starting with '#' at column 0 as comments.
        if raw_line.startswith("#"):
            continue
        line = raw_line.strip()
        if dockerignore is not None and posixpath.normpath(line).lstrip("/") == "!":
            raise ValueError(f"{dockerignore}: illegal exclusion pattern {line!r}")
        if not line:
            continue
        negated = line.startswith("!")
        pattern = line[1:].strip() if negated else line
        if dockerignore is not None and negated and not posixpath.normpath(pattern or "/").lstrip("/"):
            raise ValueError(f"{dockerignore}: illegal exclusion pattern {line!r}")
        if not pattern:
            continue
        # BuildKit cleans the pattern before it strips the leading "/", so "/../x" means "x".
        normed = posixpath.normpath(pattern).lstrip("/")
        if dockerignore is not None and not _buildkit_accepts_pattern(normed):
            raise ValueError(
                f"{dockerignore}: syntax error in pattern {line!r}; BuildKit fails the build on it "
                "(escape a literal '[', '{' or '\\' with a backslash)"
            )
        if normed in ("", ".", "..") or normed.startswith("../"):
            continue
        rules.append((negated, normed))
    return rules


# ------------------------------------------------------------------ .dockerignore & context tar


def _parse_dockerignore(root: Path) -> list[tuple[bool, str]]:
    ignore_path = root / ".dockerignore"
    if not ignore_path.is_file():
        return []
    return _parse_ignore_patterns(
        ignore_path.read_text(encoding="utf-8", errors="replace").splitlines(), dockerignore=str(ignore_path)
    )


def _glob_segment_to_regex(seg: str) -> str:
    out: list[str] = []
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if ch == "\\":
            if i + 1 < n:
                out.append(re.escape(seg[i + 1]))
                i += 2
            else:
                out.append(re.escape(ch))
                i += 1
        elif ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            negated = False
            if j < n and seg[j] == "^":
                negated = True
                j += 1
            parts: list[str] = []
            closed = False
            while j < n:
                c = seg[j]
                if c == "]" and parts:
                    closed = True
                    j += 1
                    break
                if c == "\\" and j + 1 < n:
                    lit = seg[j + 1]
                    j += 2
                    if lit in ("\\", "]", "-", "^"):
                        parts.append("\\" + lit)
                    else:
                        parts.append(lit)
                    continue
                if c == "\\":
                    parts.append("\\\\")
                elif c == "]":
                    parts.append("\\]")
                elif c == "^" and not parts:
                    parts.append("\\^")
                else:
                    parts.append(c)
                j += 1
            if not closed or not parts:
                out.append(re.escape(ch))
                i += 1
            else:
                body = "".join(parts)
                # BuildKit passes classes to its regexp unchanged, so like there a class can match "/".
                if negated:
                    out.append(f"[^{body}]")
                else:
                    out.append(f"[{body}]")
                i = j
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


def _class_end(pattern: str, start: int) -> int | None:
    """Index just past the ``]`` closing the class that opens at ``pattern[start]``, if it closes."""
    j = start + 1
    n = len(pattern)
    if j < n and pattern[j] == "^":
        j += 1
    members = 0
    while j < n:
        c = pattern[j]
        if c == "]" and members:
            return j + 1
        j += 2 if c == "\\" and j + 1 < n else 1
        members += 1
    return None


def _split_dockerignore_segments(pattern: str) -> list[str]:
    """Split on ``/`` outside character classes: like BuildKit, ``k[a-z/]y`` matches ``k/y``."""
    segs: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            cur.append(pattern[i : i + 2])
            i += 2
            continue
        if ch == "[":
            end = _class_end(pattern, i)
            if end is not None:
                cur.append(pattern[i:end])
                i = end
                continue
        if ch == "/":
            segs.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    segs.append("".join(cur))
    return [seg for seg in segs if seg]


@functools.lru_cache(maxsize=512)
def _compile_dockerignore_pattern(pattern: str) -> re.Pattern[str]:
    raw_segs = _split_dockerignore_segments(pattern)
    segs: list[str] = []
    for s in raw_segs:
        if s == "**" and segs and segs[-1] == "**":
            continue
        segs.append(s)
    if not segs:
        return re.compile(r"^$")
    parts: list[str] = ["^"]
    for idx, seg in enumerate(segs):
        if seg == "**":
            if idx == 0 and len(segs) == 1:
                parts.append(".*")
            elif idx == 0:
                parts.append("(?:.+/)?")
            elif idx == len(segs) - 1:
                parts.append("/.*")
            else:
                parts.append("(?:/|/.+/)")
        else:
            if idx > 0 and segs[idx - 1] != "**":
                parts.append("/")
            parts.append(_glob_segment_to_regex(seg))
    parts.append("$")
    return re.compile("".join(parts))


def _dockerignore_pattern_matches(rel_posix: str, pattern: str) -> bool:
    """Match ``rel_posix`` using Docker/BuildKit ``.dockerignore`` semantics.

    Patterns are anchored to the build context root, ``*``/``?`` do not cross ``/``,
    ``**`` spans zero or more directories, and matching an ancestor directory
    also excludes its descendants. Matching uses shell globs. Go regexp
    constructs such as repetitions, alternation, anchors, POSIX classes
    and letter escapes may select different files than BuildKit.
    """
    regex = _compile_dockerignore_pattern(pattern)
    if regex.match(rel_posix):
        return True
    parts = rel_posix.split("/")
    for idx in range(1, len(parts)):
        if regex.match("/".join(parts[:idx])):
            return True
    return False


def _pattern_matches(rel_posix: str, pattern: str) -> bool:
    """Match a relative POSIX path against a single ``add_local_dir(ignore=...)`` pattern."""
    parts = rel_posix.split("/")
    # Exact or prefix match for directory patterns (e.g. "node_modules" matches "node_modules/a/b").
    if fnmatch.fnmatchcase(rel_posix, pattern):
        return True
    if "/" not in pattern:
        # Unanchored pattern matches the file name or any ancestor directory name.
        if any(fnmatch.fnmatchcase(part, pattern) for part in parts):
            return True
    else:
        # Anchored or multi-segment pattern also ignores descendants of matched directories.
        if pattern.endswith("/**"):
            base = pattern[:-3].rstrip("/")
            if rel_posix == base or rel_posix.startswith(base + "/"):
                return True
        for idx in range(1, len(parts)):
            prefix = "/".join(parts[:idx])
            if fnmatch.fnmatchcase(prefix, pattern):
                return True
    return False


def _is_ignored(
    rel_posix: str,
    rules: list[tuple[bool, str]],
    *,
    has_dockerignore: bool,
    dockerignore_semantics: bool = False,
) -> bool:
    if not has_dockerignore:
        first = rel_posix.split("/", 1)[0]
        return first == ".git"
    matcher = _dockerignore_pattern_matches if dockerignore_semantics else _pattern_matches
    ignored = False
    for negated, pattern in rules:
        if matcher(rel_posix, pattern):
            ignored = not negated
    return ignored


def _walk_directory_entries(
    root: Path,
    rules: list[tuple[bool, str]],
    *,
    has_rules: bool,
    arc_prefix: str = "",
    dockerignore_semantics: bool = False,
) -> list[tuple[str, Path]]:
    entries: list[tuple[str, Path]] = []
    has_negation = any(neg for neg, _ in rules)

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root)
        rel_dir_posix = "" if rel_dir == Path(".") else rel_dir.as_posix()

        kept_dirs: list[str] = []
        for d in dirnames:
            rel_posix = f"{rel_dir_posix}/{d}" if rel_dir_posix else d
            if not has_rules and d == ".git":
                continue
            if (
                has_rules
                and not has_negation
                and _is_ignored(
                    rel_posix,
                    rules,
                    has_dockerignore=True,
                    dockerignore_semantics=dockerignore_semantics,
                )
            ):
                continue
            kept_dirs.append(d)
            if not _is_ignored(
                rel_posix,
                rules,
                has_dockerignore=has_rules,
                dockerignore_semantics=dockerignore_semantics,
            ):
                arcname = f"{arc_prefix}/{rel_posix}" if arc_prefix else rel_posix
                entries.append((arcname, Path(dirpath) / d))
        dirnames[:] = kept_dirs

        for f in filenames:
            rel_posix = f"{rel_dir_posix}/{f}" if rel_dir_posix else f
            if _is_ignored(
                rel_posix,
                rules,
                has_dockerignore=has_rules,
                dockerignore_semantics=dockerignore_semantics,
            ):
                continue
            arcname = f"{arc_prefix}/{rel_posix}" if arc_prefix else rel_posix
            entries.append((arcname, Path(dirpath) / f))

    return entries


def _pack_build_context(
    context_dir: str | None,
    staged_sources: Sequence[tuple[str, str, str, tuple[str, ...]]] = (),
) -> tuple[bytes, str]:
    """Pack ``context_dir`` and any staged ``add_local_file``/``add_local_dir`` entries
    into one deterministic gzipped tar archive and return ``(tar_bytes, sha256_hex)``.
    """
    # Each entry is (arcname, full_path_or_None_for_synthetic_dir).
    entries: list[tuple[str, Path | None]] = []

    if context_dir is not None:
        root = Path(context_dir).resolve()
        if not root.is_dir():
            raise ValueError(f"context_dir {context_dir!r} is not an existing directory")
        has_dockerignore = (root / ".dockerignore").is_file()
        rules = _parse_dockerignore(root)
        ctx_entries = _walk_directory_entries(
            root,
            rules,
            has_rules=has_dockerignore,
            dockerignore_semantics=True,
        )
        if staged_sources:
            for arcname, _ in ctx_entries:
                if arcname == _STAGING_ROOT or arcname.startswith(f"{_STAGING_ROOT}/"):
                    raise ValueError(
                        f"context_dir {context_dir!r} must not contain '{_STAGING_ROOT}' "
                        "when using add_local_file() or add_local_dir()"
                    )
        entries.extend(ctx_entries)

    for kind, stage_prefix, local_path, ignore_patterns in staged_sources:
        src = Path(local_path).resolve()
        if kind == "file":
            if not src.exists():
                raise FileNotFoundError(f"add_local_file: {local_path!r} does not exist")
            if not src.is_file():
                raise ValueError(f"add_local_file: {local_path!r} is not a regular file")
            entries.append((stage_prefix, src))
        elif kind == "dir":
            if not src.exists():
                raise FileNotFoundError(f"add_local_dir: {local_path!r} does not exist")
            if not src.is_dir():
                raise ValueError(f"add_local_dir: {local_path!r} is not a directory")
            prefix_clean = stage_prefix.rstrip("/")
            # Include synthetic staging directory entry so even empty directories COPY cleanly.
            entries.append((prefix_clean, None))
            dir_rules = [(False, ".git"), *_parse_ignore_patterns(ignore_patterns)]
            entries.extend(_walk_directory_entries(src, dir_rules, has_rules=True, arc_prefix=prefix_clean))
        else:  # pragma: no cover - defensive
            raise ValueError(f"unknown staged source kind {kind!r}")

    entries.sort(key=lambda item: item[0])

    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT, dereference=False) as tf:
            for rel_posix, full_path in entries:
                arcname = posixpath.normpath(rel_posix)
                if full_path is None:
                    ti = tarfile.TarInfo(name=arcname)
                    ti.type = tarfile.DIRTYPE
                    ti.mode = 0o755
                    ti.uid = 0
                    ti.gid = 0
                    ti.uname = ""
                    ti.gname = ""
                    ti.mtime = 0
                    tf.addfile(ti)
                    continue
                ti = tf.gettarinfo(str(full_path), arcname=arcname)
                if not (ti.isfile() or ti.isdir() or ti.issym() or ti.islnk()):
                    continue
                ti.uid = 0
                ti.gid = 0
                ti.uname = ""
                ti.gname = ""
                ti.mtime = 0
                if ti.isfile():
                    with open(full_path, "rb") as fh:
                        tf.addfile(ti, fh)
                else:
                    tf.addfile(ti)

    tar_bytes = buf.getvalue()
    digest = hashlib.sha256(tar_bytes).hexdigest()
    return tar_bytes, digest


# ------------------------------------------------------------------ Image class


class Image:
    """Immutable declarative container image specification and Dockerfile builder."""

    def __init__(
        self,
        *,
        base: str | None = None,
        dockerfile: str | None = None,
        steps: tuple[tuple[str, Any], ...] = (),
        context_dir: str | None = None,
        build_args: tuple[tuple[str, str], ...] = (),
        target: str | None = None,
        platform: str = "linux/amd64",
    ) -> None:
        if (base is None) == (dockerfile is None):
            raise ValueError("Image requires exactly one of base or dockerfile")
        self._base = base
        self._dockerfile = dockerfile
        self._steps = tuple(steps)
        self._context_dir = context_dir
        self._build_args = tuple(build_args)
        self._target = target
        self._platform = _check_platform(platform)

    # ------------------------------------------------------------ constructors

    @classmethod
    def from_registry(cls, image: str) -> Image:
        """Reference an existing OCI image (no build required unless steps are chained)."""
        return cls(base=_check_base_ref(image, "image"))

    @classmethod
    def debian_slim(cls, python_version: str = "3.12") -> Image:
        """Start from official ``python:<python_version>-slim``."""
        version = _check_stripped_text(python_version, "python_version")
        if not _PYTHON_VERSION_RE.fullmatch(version):
            raise ValueError(f"python_version {python_version!r} must look like '3.11' or '3.12'")
        return cls(base=f"python:{version}-slim")

    @classmethod
    def from_dockerfile(
        cls,
        path: str | os.PathLike[str],
        *,
        context_dir: str | os.PathLike[str] | None = None,
        build_args: Mapping[str, str] | None = None,
        target: str | None = None,
        platform: str = "linux/amd64",
    ) -> Image:
        """Build an image from a local Dockerfile path."""
        dockerfile_text = Path(path).read_text(encoding="utf-8")
        return cls.from_dockerfile_text(
            dockerfile_text,
            context_dir=context_dir,
            build_args=build_args,
            target=target,
            platform=platform,
        )

    @classmethod
    def from_dockerfile_text(
        cls,
        dockerfile: str,
        *,
        context_dir: str | os.PathLike[str] | None = None,
        build_args: Mapping[str, str] | None = None,
        target: str | None = None,
        platform: str = "linux/amd64",
    ) -> Image:
        """Build an image from raw Dockerfile text."""
        if not isinstance(dockerfile, str) or not dockerfile.strip():
            raise ValueError("dockerfile must be a non-empty string")
        if "\x00" in dockerfile:
            raise ValueError("dockerfile must not contain NUL bytes")
        return cls(
            dockerfile=dockerfile,
            context_dir=os.fspath(context_dir) if context_dir is not None else None,
            build_args=_check_build_args(build_args),
            target=_check_target(target),
            platform=platform,
        )

    # ---------------------------------------------------------- chainable steps

    def _append(self, kind: str, payload: Any) -> Image:
        return Image(
            base=self._base,
            dockerfile=self._dockerfile,
            steps=(*self._steps, (kind, payload)),
            context_dir=self._context_dir,
            build_args=self._build_args,
            target=self._target,
            platform=self._platform,
        )

    def apt_install(self, *packages: str) -> Image:
        """Install Debian packages with ``apt-get`` and clean apt lists."""
        if not packages:
            raise ValueError("apt_install requires at least one package")
        cleaned: list[str] = []
        for pkg in packages:
            p = _check_stripped_text(pkg, "package")
            if not _APT_PKG_RE.fullmatch(p):
                raise ValueError(f"invalid apt package name {pkg!r}")
            cleaned.append(p)
        return self._append("apt_install", tuple(sorted(dict.fromkeys(cleaned))))

    def pip_install(self, *packages: str, extra_options: str = "") -> Image:
        """Install Python packages with ``python3 -m pip install --no-cache-dir``."""
        if not packages:
            raise ValueError("pip_install requires at least one package")
        cleaned = tuple(_check_stripped_text(pkg, "package") for pkg in packages)
        for pkg in cleaned:
            if _SECRET_MOUNT_RE.search(pkg) or _RUN_FLAG_RE.match(pkg):
                raise ValueError(f"unsupported build flag in pip package {pkg!r}")
            _check_no_url_credentials(pkg, "pip package")
        opt_tokens = _check_extra_options(extra_options)
        return self._append("pip_install", (cleaned, opt_tokens))

    def uv_pip_install(self, *packages: str, extra_options: str = "") -> Image:
        """Install Python packages with ``uv pip install --system --no-cache``."""
        if not packages:
            raise ValueError("uv_pip_install requires at least one package")
        cleaned = tuple(_check_stripped_text(pkg, "package") for pkg in packages)
        for pkg in cleaned:
            if _SECRET_MOUNT_RE.search(pkg) or _RUN_FLAG_RE.match(pkg):
                raise ValueError(f"unsupported build flag in pip package {pkg!r}")
            _check_no_url_credentials(pkg, "pip package")
        opt_tokens = _check_extra_options(extra_options)
        return self._append("uv_pip_install", (cleaned, opt_tokens))

    def run_commands(self, *commands: str) -> Image:
        """Run one or more shell commands as ``RUN`` layers."""
        if not commands:
            raise ValueError("run_commands requires at least one command")
        cleaned = tuple(_check_command(cmd) for cmd in commands)
        return self._append("run_commands", cleaned)

    def env(self, vars: Mapping[str, str] | None = None, **kwargs: str) -> Image:
        """Set image-level environment variables (``ENV``)."""
        merged: dict[str, str] = {}
        if vars is not None:
            if not isinstance(vars, Mapping):
                raise ValueError("env requires a mapping of strings")
            merged.update(vars)
        merged.update(kwargs)
        if not merged:
            raise ValueError("env requires at least one key/value pair")
        pairs: list[tuple[str, str]] = []
        for key, value in sorted(merged.items()):
            _check_text(key, "env key")
            if not _ENV_KEY_RE.fullmatch(key):
                raise ValueError(f"invalid env key {key!r}")
            if key.startswith("SANDBOX_"):
                raise ValueError(f"{key!r} is reserved for the sandbox supervisor")
            _check_text(value, f"env[{key!r}]", allow_empty=True)
            _check_no_url_credentials(value, f"env[{key!r}]")
            pairs.append((key, value))
        return self._append("env", tuple(pairs))

    def workdir(self, path: str) -> Image:
        """Set the image's working directory (``WORKDIR``)."""
        cleaned = _check_stripped_text(path, "workdir")
        if not _WORKDIR_RE.fullmatch(cleaned):
            raise ValueError("workdir must be an absolute path without whitespace or special characters")
        return self._append("workdir", cleaned)

    def entrypoint(self, *args: str) -> Image:
        """Set the image's JSON-form ``ENTRYPOINT``."""
        if not args:
            raise ValueError("entrypoint requires at least one argument")
        cleaned = tuple(_check_text(arg, "entrypoint arg") for arg in args)
        for arg in cleaned:
            _check_no_url_credentials(arg, "entrypoint arg")
        return self._append("entrypoint", cleaned)

    def cmd(self, *args: str) -> Image:
        """Set the image's JSON-form ``CMD``."""
        if not args:
            raise ValueError("cmd requires at least one argument")
        cleaned = tuple(_check_text(arg, "cmd arg") for arg in args)
        for arg in cleaned:
            _check_no_url_credentials(arg, "cmd arg")
        return self._append("cmd", cleaned)

    def add_local_file(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
    ) -> Image:
        """Stage a local file into the build context and ``COPY`` it to ``remote_path``."""
        local_str = _check_local_path(local_path, "local_path")
        remote_clean = _check_remote_path(remote_path)
        basename = os.path.basename(os.path.abspath(local_str))
        if not basename or basename in (".", ".."):
            raise ValueError(f"local_path {local_str!r} must name a file")
        _check_text(basename, "local_path filename")
        return self._append("add_local_file", (local_str, remote_clean, basename))

    def add_local_dir(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        ignore: Sequence[str] | None = None,
    ) -> Image:
        """Stage a local directory into the build context and ``COPY`` its contents to ``remote_path``."""
        local_str = _check_local_path(local_path, "local_path")
        remote_clean = _check_remote_path(remote_path)
        ignore_tuple = tuple(
            _check_text(pat, "ignore pattern").strip() for pat in (ignore or ()) if isinstance(pat, str) and pat.strip()
        )
        if ignore is not None:
            for pat in ignore:
                if not isinstance(pat, str):
                    raise ValueError("ignore patterns must be strings")
        return self._append("add_local_dir", (local_str, remote_clean, ignore_tuple))

    def add_local_python_source(
        self,
        *modules: str,
        remote_dir: str = "/root",
        ignore: Sequence[str] | None = None,
    ) -> Image:
        """Copy local Python modules or packages into ``remote_dir`` and configure ``PYTHONPATH``.

        Resolves each module via ``importlib.util.find_spec`` (rejecting built-in,
        frozen, non-``.py``, or unresolvable modules), stages package directories
        with ``add_local_dir`` (ignoring ``__pycache__``, ``*.pyc``, ``*.pyo``,
        ``.git``, ``.pytest_cache`` plus any user ``ignore`` patterns) or
        single-file ``.py`` modules with ``add_local_file``, and appends
        ``ENV PYTHONPATH=<remote_dir>:${PYTHONPATH:-}`` once per ``remote_dir``.
        """
        if not modules:
            raise ValueError("add_local_python_source requires at least one module name")

        clean_remote = _check_stripped_text(remote_dir, "remote_dir")
        clean_remote = posixpath.normpath(clean_remote)
        if clean_remote.startswith("//"):
            clean_remote = "/" + clean_remote.lstrip("/")
        if not _WORKDIR_RE.fullmatch(clean_remote):
            raise ValueError("remote_dir must be an absolute path without whitespace or special characters")

        extra_ignores: list[str] = []
        if ignore is not None:
            if isinstance(ignore, (str, bytes)):
                raise TypeError("ignore must be a sequence of patterns, not str/bytes")
            for pat in ignore:
                if not isinstance(pat, str):
                    raise ValueError("ignore patterns must be strings")
                cleaned_pat = _check_text(pat, "ignore pattern").strip()
                if cleaned_pat:
                    extra_ignores.append(cleaned_pat)

        merged_ignores = tuple(dict.fromkeys((*_PYTHON_SOURCE_DEFAULT_IGNORES, *extra_ignores)))

        img = self
        for mod in modules:
            if not isinstance(mod, str) or not mod.strip():
                raise ValueError(f"module name must be a non-empty string, got {mod!r}")
            mod_name = mod.strip()
            parts = mod_name.split(".")
            if not all(part.isidentifier() for part in parts):
                raise ValueError(f"invalid Python module name {mod!r}")

            spec = importlib.util.find_spec(mod_name)
            if spec is None:
                raise ModuleNotFoundError(f"No module named {mod_name!r}", name=mod_name)

            origin = spec.origin
            if spec.submodule_search_locations is not None:
                locations = list(spec.submodule_search_locations)
                if not locations:
                    raise ValueError(f"cannot add module {mod_name!r}: package has no filesystem locations")
                pkg_dir = locations[0]
                if not os.path.isdir(pkg_dir):
                    raise ValueError(f"cannot add module {mod_name!r}: package location {pkg_dir!r} is not a directory")
                target_dir = posixpath.join(clean_remote, *parts)
                img = img.add_local_dir(pkg_dir, target_dir, ignore=merged_ignores)
            else:
                if origin in (None, "built-in", "frozen") or not isinstance(origin, str) or not origin.endswith(".py"):
                    raise ValueError(
                        f"cannot add module {mod_name!r}: built-in, frozen, or non-.py module (origin={origin!r})"
                    )
                if not os.path.isfile(origin):
                    raise ValueError(f"cannot add module {mod_name!r}: source file {origin!r} does not exist")
                target_file = posixpath.join(clean_remote, *parts[:-1], f"{parts[-1]}.py")
                img = img.add_local_file(origin, target_file)

        if ("pythonpath", clean_remote) not in img._steps:
            img = img._append("pythonpath", clean_remote)
        return img

    def _collect_staged_sources(self) -> list[tuple[str, str, str, tuple[str, ...]]]:
        staged: list[tuple[str, str, str, tuple[str, ...]]] = []
        stage_idx = 0
        for kind, payload in self._steps:
            if kind == "add_local_file":
                local_str, _remote, basename = payload
                staged.append(("file", f"{_STAGING_ROOT}/f{stage_idx}/{basename}", local_str, ()))
                stage_idx += 1
            elif kind == "add_local_dir":
                local_str, _remote, ignore_tuple = payload
                staged.append(("dir", f"{_STAGING_ROOT}/d{stage_idx}/", local_str, ignore_tuple))
                stage_idx += 1
        return staged

    # --------------------------------------------------------------- render & build

    @property
    def needs_build(self) -> bool:
        """``False`` for a bare registry image with no chained steps; ``True`` otherwise."""
        return self._dockerfile is not None or bool(self._steps)

    @property
    def base_image(self) -> str | None:
        return self._base

    @property
    def context_dir(self) -> str | None:
        return self._context_dir

    @property
    def platform(self) -> str:
        return self._platform

    def to_dockerfile(self) -> str:
        """Render this image specification as a Dockerfile string."""
        lines: list[str] = []
        if self._dockerfile is not None:
            lines.append(self._dockerfile.rstrip("\n"))
        else:
            assert self._base is not None
            lines.append(f"FROM {self._base}")

        stage_idx = 0
        for kind, payload in self._steps:
            if kind == "apt_install":
                pkgs = " ".join(payload)
                lines.append(
                    "RUN apt-get update && "
                    f"DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {pkgs} && "
                    "rm -rf /var/lib/apt/lists/*"
                )
            elif kind == "pip_install":
                pkgs_tuple, opt_tokens = payload
                args = " ".join(shlex.quote(tok) for tok in (*opt_tokens, *pkgs_tuple))
                lines.append(f"RUN python3 -m pip install --no-cache-dir {args}")
            elif kind == "uv_pip_install":
                pkgs_tuple, opt_tokens = payload
                args = " ".join(shlex.quote(tok) for tok in (*opt_tokens, *pkgs_tuple))
                lines.append(
                    "RUN (command -v uv >/dev/null 2>&1 || python3 -m pip install --no-cache-dir uv) && "
                    f"uv pip install --system --no-cache {args}"
                )
            elif kind == "run_commands":
                for command in payload:
                    lines.append(f"RUN {command}")
            elif kind == "env":
                assignments = " ".join(
                    k + "=" + json.dumps(v, ensure_ascii=False).replace("$", "\\$") for k, v in payload
                )
                lines.append(f"ENV {assignments}")
            elif kind == "workdir":
                lines.append(f"WORKDIR {payload}")
            elif kind == "entrypoint":
                lines.append(f"ENTRYPOINT {json.dumps(list(payload))}")
            elif kind == "cmd":
                lines.append(f"CMD {json.dumps(list(payload))}")
            elif kind == "add_local_file":
                _local_str, remote_path, basename = payload
                stage_src = f"{_STAGING_ROOT}/f{stage_idx}/{basename}"
                stage_idx += 1
                lines.append(f"COPY {json.dumps([stage_src, remote_path])}")
            elif kind == "add_local_dir":
                _local_str, remote_path, _ignore = payload
                stage_src = f"{_STAGING_ROOT}/d{stage_idx}/"
                stage_idx += 1
                lines.append(f"COPY {json.dumps([stage_src, remote_path])}")
            elif kind == "pythonpath":
                lines.append(f"ENV PYTHONPATH={payload}:${{PYTHONPATH:-}}")

        return "\n".join(lines) + "\n"

    async def build(
        self,
        client: AsyncHedra | None = None,
        *,
        force: bool = False,
        poll_interval: float = 1.0,
        timeout: float | None = 1800.0,
    ) -> str:
        """Build this image via ``/v3/sandboxes/builds`` and return its OCI reference.

        Returns the OCI reference directly without making any network calls when
        ``self.needs_build`` is ``False``. When ``client`` is omitted, a default
        ``AsyncHedra()`` client is created reading ``HEDRA_API_KEY`` from the
        environment.
        """
        if not self.needs_build:
            assert self._base is not None
            return self._base

        if client is None:
            from ..client import AsyncHedra

            client = AsyncHedra()

        context_uri: str | None = None
        staged_sources = self._collect_staged_sources()
        if self._context_dir is not None or staged_sources:
            tar_bytes, sha256_hex = await asyncio.to_thread(_pack_build_context, self._context_dir, staged_sources)
            ctx_data = await _create_build_context(client, sha256=sha256_hex, size_bytes=len(tar_bytes))
            context_uri = str(ctx_data["context_uri"])
            reused = bool(ctx_data.get("reused", False))
            upload_url = ctx_data.get("upload_url")
            upload_headers = ctx_data.get("upload_headers") or {}
            if not reused and upload_url:
                await _upload_context_archive(str(upload_url), tar_bytes, dict(upload_headers))

        dockerfile = self.to_dockerfile()
        build_data = await _create_build(
            client,
            dockerfile=dockerfile,
            context_uri=context_uri,
            build_args=dict(self._build_args) if self._build_args else None,
            target=self._target,
            platform=self._platform,
            force=force,
        )
        build_id = str(build_data["id"])
        deadline = (time.monotonic() + timeout) if timeout is not None else None

        def _is_transient_poll_error(exc: BaseException) -> bool:
            if isinstance(exc, SandboxUnreachableError):
                return True
            if isinstance(exc, SandboxStreamError):
                status_code = exc.details.get("http_status")
                if exc.code == "unimplemented" or status_code == 501:
                    return False
                if exc.code in ("unreachable", "unavailable", "timeout"):
                    return True
                if isinstance(status_code, int) and (status_code == 429 or status_code >= 500):
                    return True
            return False

        consecutive_poll_errors = 0
        poll_retry_backoff = 0.25

        try:
            while True:
                status = str(build_data.get("status") or "")
                if status == "succeeded":
                    image_ref = build_data.get("image")
                    if not isinstance(image_ref, str) or not image_ref:
                        raise SandboxBuildError(
                            "internal",
                            f"image build {build_id} succeeded without an image reference",
                            build_id=build_id,
                        )
                    return image_ref

                if status in ("failed", "cancelled"):
                    failure = build_data.get("failure")
                    failure_dict = _to_dict(failure) if failure is not None else {}
                    err_code = str(
                        failure_dict.get("code") or ("cancelled" if status == "cancelled" else "build_failed")
                    )
                    err_message = str(failure_dict.get("message") or f"image build {build_id} {status}")
                    log_tail_raw = failure_dict.get("log_tail")
                    log_tail = str(log_tail_raw) if log_tail_raw is not None else None
                    raise SandboxBuildError(
                        err_code,
                        err_message,
                        build_id=build_id,
                        log_tail=log_tail,
                    )

                if status not in ("queued", "building"):
                    raise SandboxBuildError(
                        "internal",
                        f"unexpected status {status!r} for image build {build_id}",
                        build_id=build_id,
                    )

                if deadline is not None and time.monotonic() >= deadline:
                    with contextlib.suppress(Exception):
                        await _cancel_build(client, build_id)
                    raise SandboxBuildError(
                        "timeout",
                        f"image build {build_id} timed out after {timeout}s",
                        build_id=build_id,
                    )

                sleep_for = poll_interval
                if deadline is not None:
                    sleep_for = max(0.0, min(poll_interval, deadline - time.monotonic()))
                await asyncio.sleep(sleep_for)

                if deadline is not None and time.monotonic() >= deadline:
                    with contextlib.suppress(Exception):
                        await _cancel_build(client, build_id)
                    raise SandboxBuildError(
                        "timeout",
                        f"image build {build_id} timed out after {timeout}s",
                        build_id=build_id,
                    )

                poll_timeout = (
                    min(60.0, max(0.1, deadline - time.monotonic())) if deadline is not None else None
                )
                try:
                    build_data = await _get_build(client, build_id, timeout=poll_timeout)
                    consecutive_poll_errors = 0
                    poll_retry_backoff = 0.25
                except SandboxStreamError as poll_exc:
                    if _is_transient_poll_error(poll_exc):
                        consecutive_poll_errors += 1
                        retry_after = poll_exc.details.get("retry_after")
                        delay = poll_retry_backoff
                        if isinstance(retry_after, (int, float)) and retry_after >= 0:
                            delay = max(delay, float(retry_after))
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                with contextlib.suppress(Exception):
                                    await _cancel_build(client, build_id)
                                raise SandboxBuildError(
                                    "timeout",
                                    f"image build {build_id} timed out after {timeout}s",
                                    build_id=build_id,
                                ) from poll_exc
                            await asyncio.sleep(min(delay, remaining))
                            poll_retry_backoff = min(poll_retry_backoff * 2.0, 2.0)
                            continue
                        if consecutive_poll_errors < 5:
                            await asyncio.sleep(delay)
                            poll_retry_backoff = min(poll_retry_backoff * 2.0, 2.0)
                            continue
                        with contextlib.suppress(Exception):
                            await _cancel_build(client, build_id)
                    poll_exc.details.setdefault("build_id", build_id)
                    raise
        except asyncio.CancelledError:
            with contextlib.suppress(BaseException):
                await asyncio.shield(_cancel_build(client, build_id))
            raise

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Image)
            and self._base == other._base
            and self._dockerfile == other._dockerfile
            and self._steps == other._steps
            and self._context_dir == other._context_dir
            and self._build_args == other._build_args
            and self._target == other._target
            and self._platform == other._platform
        )

    def __hash__(self) -> int:
        return hash(
            (
                "Image",
                self._base,
                self._dockerfile,
                self._steps,
                self._context_dir,
                self._build_args,
                self._target,
                self._platform,
            )
        )

    def __repr__(self) -> str:
        if self._dockerfile is not None:
            return f"Image(dockerfile=<{len(self._dockerfile)} chars>, steps={len(self._steps)}, platform={self._platform!r})"
        return f"Image(base={self._base!r}, steps={len(self._steps)}, platform={self._platform!r})"


# ------------------------------------------------------------------ REST wrappers


async def _create_build_context(
    client: Any,
    *,
    sha256: str,
    size_bytes: int,
) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "create_build_context", None)
    if callable(fn):
        return _to_dict(await fn(sha256=sha256, size_bytes=size_bytes))
    _, data = await _api_request(
        client,
        "POST",
        "sandboxes/builds/contexts",
        json={"sha256": sha256, "size_bytes": size_bytes},
    )
    return _to_dict(data)


async def _upload_context_archive(
    upload_url: str,
    tar_bytes: bytes,
    upload_headers: dict[str, str],
) -> None:
    """PUT the context archive directly to presigned object storage with a fresh client."""
    try:
        async with httpx.AsyncClient(timeout=300.0) as upload_client:
            resp = await upload_client.put(upload_url, content=tar_bytes, headers=upload_headers)
    except httpx.HTTPError as exc:
        raise SandboxUnreachableError(f"failed to upload build context: {exc}") from exc
    if resp.status_code >= 300:
        raise SandboxBuildError(
            "upload_failed",
            f"build context upload refused: HTTP {resp.status_code}",
            details={"http_status": resp.status_code},
        )


async def _create_build(
    client: Any,
    *,
    dockerfile: str,
    context_uri: str | None,
    build_args: dict[str, str] | None,
    target: str | None,
    platform: str,
    force: bool,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "dockerfile": dockerfile,
        "platform": platform,
        "force": force,
    }
    if context_uri is not None:
        payload["context_uri"] = context_uri
    if build_args:
        payload["build_args"] = build_args
    if target is not None:
        payload["target"] = target

    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "create_build", None)
    if callable(fn):
        return _to_dict(await fn(**payload))
    _, data = await _api_request(client, "POST", "sandboxes/builds", json=payload)
    return _to_dict(data)


async def _get_build(client: Any, build_id: str, *, timeout: float | None = None) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "get_build", None)
    if callable(fn):
        return _to_dict(await fn(build_id))
    quoted = urllib.parse.quote(build_id, safe="")
    _, data = await _api_request(client, "GET", f"sandboxes/builds/{quoted}", timeout=timeout)
    return _to_dict(data)


async def _cancel_build(client: Any, build_id: str) -> dict[str, Any]:
    sandboxes = _generated_sandboxes_client(client)
    fn = getattr(sandboxes, "cancel_build", None)
    if callable(fn):
        return _to_dict(await fn(build_id))
    quoted = urllib.parse.quote(build_id, safe="")
    _, data = await _api_request(client, "POST", f"sandboxes/builds/{quoted}/cancel")
    return _to_dict(data)


__all__ = ["Image"]
