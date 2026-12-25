"""Cross-platform secret, PII, absolute-path, and artifact leak gate for Subiculum OSS."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

_BUILTIN_RULES: dict[str, re.Pattern[str]] = {
    "WindowsAbsPath": re.compile(
        r"(?i)(?<![A-Za-z0-9_])[C-Z]:(?:\\{1,2}|/)(?:Users|Documents and Settings|Workspaces?|Projects?|Home|Code)(?:\\{1,2}|/)"
    ),
    "WindowsDrivePath": re.compile(r"(?i)(?<![A-Za-z0-9_])[D-Z]:(?:\\{1,2}|/)[A-Za-z0-9_.-]+(?:\\{1,2}|/)"),
    "UnixHomeAbsPath": re.compile(r"(?i)(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]+/"),
    "NonExampleTailnet": re.compile(
        r"\b100\.(?!64\.0\.0/10\b)(?!64\.0\.(?:10|20)\b)(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"
    ),
    "PrivateKeyHeader": re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    "ProviderToken": re.compile(
        r"\b(?:ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|ghs_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}"
        r"|xox[baprs]-[A-Za-z0-9-]{10,}|glpat-[A-Za-z0-9_-]{20,})\b"
    ),
    "HighEntropyHex": re.compile(
        r"""(?i)(?:secret|token|api[_-]?key|password)\s*[:=]\s*["'][0-9a-f]{32,}["']"""
    ),
    "ChinaMobile": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "ChinaNationalId": re.compile(
        r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
    ),
}

_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".worktrees",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        "dist",
        "build",
        "node_modules",
        "model-cache",
        "data",
        "logs",
    }
)
_EXCLUDED_EXTS = frozenset(
    {
        ".pyc",
        ".pyo",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".woff",
        ".woff2",
        ".onnx",
        ".db",
        ".db-wal",
        ".db-shm",
        ".zip",
        ".whl",
        ".gz",
    }
)
_SELF_RELS = frozenset({"scripts/security_gate.py", "scripts/security_gate.ps1"})
# Synthetic refusal tests in commit history/tests deliberately embed harmless fake absolute paths.
_HISTORY_SKIP_PATH_PATTERNS = (re.compile(r"tests/test_git_bridge_bare\.py$"),)


def _load_denylist(denylist_file: str | None) -> list[str]:
    if not denylist_file:
        return []
    path = Path(denylist_file)
    if not path.is_file():
        raise FileNotFoundError(f"Denylist file does not exist: {path}")
    terms: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        item = raw.strip()
        if item and not item.startswith("#"):
            terms.append(item)
    return terms


def _scan_text(label: str, text: str, deny_terms: list[str], *, skip_builtin: bool = False) -> list[str]:
    issues: list[str] = []
    if not skip_builtin:
        for rule_name, rx in _BUILTIN_RULES.items():
            m = rx.search(text)
            if m is not None:
                line_num = text.count("\n", 0, m.start()) + 1
                issues.append(f"[{rule_name}] {label}:{line_num}")
    low_text = text.lower()
    for term in deny_terms:
        if term.lower() in low_text:
            issues.append(f"[ExternalDenylist] Matched restricted term in {label}")
    return issues


def _iter_worktree_files(repo_root: Path) -> tuple[list[Path], list[str]]:
    found: list[Path] = []
    errors: list[str] = []

    def _on_walk_err(exc: OSError) -> None:
        errors.append(f"[WalkError] {type(exc).__name__}: {exc}")

    for cur_root, dirnames, filenames in os.walk(repo_root, followlinks=False, onerror=_on_walk_err):
        cur_path = Path(cur_root)
        next_dirs: list[str] = []
        for d in dirnames:
            if d in _EXCLUDED_DIRS or d.endswith(".egg-info") or (cur_path.name == "bench" and d in ("work", "public-work")):
                continue
            if (cur_path / d).is_symlink():
                errors.append(f"[SymlinkSkipped] {(cur_path / d).relative_to(repo_root).as_posix()}")
                continue
            next_dirs.append(d)
        dirnames[:] = next_dirs
        for fname in filenames:
            if fname == ".git":
                continue
            fpath = cur_path / fname
            if fpath.is_symlink():
                errors.append(f"[SymlinkSkipped] {fpath.relative_to(repo_root).as_posix()}")
                continue
            if fpath.suffix.lower() in _EXCLUDED_EXTS:
                continue
            found.append(fpath)
    return found, errors


def _scan_worktree(repo_root: Path, deny_terms: list[str]) -> tuple[int, int, list[str]]:
    issues: list[str] = []
    files, walk_errors = _iter_worktree_files(repo_root)
    issues.extend(walk_errors)
    skipped_binary = 0
    for fpath in files:
        rel = fpath.relative_to(repo_root).as_posix()
        try:
            text = fpath.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            skipped_binary += 1
            try:
                text = fpath.read_bytes().decode("latin-1")
            except OSError as exc:
                issues.append(f"[ReadError] {rel}: {type(exc).__name__}")
                continue
        except OSError as exc:
            issues.append(f"[ReadError] {rel}: {type(exc).__name__}")
            continue
        issues.extend(_scan_text(rel, text, deny_terms, skip_builtin=rel in _SELF_RELS))
    return len(files), skipped_binary, issues


def _scan_git_history(repo_root: Path, deny_terms: list[str]) -> tuple[int, int, list[str]]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-list", "--objects", "--all"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    blobs: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2:
            blobs.append((parts[0], parts[1]))
    issues: list[str] = []
    scanned = 0
    skipped_binary = 0
    for oid, obj_path in blobs:
        if any(obj_path.lower().endswith(ext) for ext in _EXCLUDED_EXTS):
            continue
        cat_type = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "-t", oid],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()
        if cat_type != "blob":
            continue
        raw = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "blob", oid],
            capture_output=True,
            check=True,
        ).stdout
        scanned += 1
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            skipped_binary += 1
            text = raw.decode("latin-1")
        skip_builtin = obj_path in _SELF_RELS or any(rx.search(obj_path) for rx in _HISTORY_SKIP_PATH_PATTERNS)
        issues.extend(_scan_text(f"git:{oid[:8]}:{obj_path}", text, deny_terms, skip_builtin=skip_builtin))

    msg_proc = subprocess.run(
        ["git", "-C", str(repo_root), "log", "--all", "--format=%H%n%an <%ae> | %cn <%ce>%n%B%n---END-COMMIT---"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    issues.extend(_scan_text("git:commit-messages", msg_proc.stdout, deny_terms))

    email_proc = subprocess.run(
        ["git", "-C", str(repo_root), "log", "--all", "--format=%ae%n%ce"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    personal_emails = sorted(
        {
            em.strip()
            for em in email_proc.stdout.splitlines()
            if em.strip()
            and not em.strip().endswith("@users.noreply.github.com")
            and not em.strip().endswith("@example.com")
        }
    )
    if personal_emails:
        print(
            f"WARN: non-noreply commit email(s) found in Git history: {personal_emails}",
            file=sys.stderr,
        )

    tag_proc = subprocess.run(
        ["git", "-C", str(repo_root), "for-each-ref", "refs/tags", "--format=%(refname)%0a%(contents)"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    if tag_proc.stdout.strip():
        issues.extend(_scan_text("git:tag-messages", tag_proc.stdout, deny_terms))
    return scanned, skipped_binary, issues


def _is_unsafe_archive_path(name: str) -> bool:
    norm = name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return True
    parts = [p for p in norm.split("/") if p != ""]
    return any(p == ".." for p in parts)


def _scan_dist(dist_dir: Path, deny_terms: list[str]) -> tuple[int, int, list[str]]:
    if not dist_dir.is_dir():
        return 0, 0, [f"[DistError] Missing dist directory: {dist_dir}"]
    issues: list[str] = []
    entries = 0
    skipped_binary = 0
    wheels = 0
    sdists = 0
    for art in sorted(dist_dir.iterdir()):
        if art.suffix == ".whl":
            wheels += 1
            seen_names: set[str] = set()
            with zipfile.ZipFile(art, "r") as zf:
                for info in zf.infolist():
                    if info.filename in seen_names:
                        issues.append(f"[DistDuplicate] {art.name}!{info.filename}")
                    seen_names.add(info.filename)
                    if _is_unsafe_archive_path(info.filename):
                        issues.append(f"[DistUnsafePath] {art.name}!{info.filename}")
                        continue
                    if info.is_dir():
                        continue
                    entries += 1
                    raw = zf.read(info)
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        skipped_binary += 1
                        text = raw.decode("latin-1")
                    issues.extend(_scan_text(f"{art.name}!{info.filename}", text, deny_terms))
        elif art.name.endswith(".tar.gz"):
            sdists += 1
            with tarfile.open(art, "r:gz") as tf:
                for member in tf.getmembers():
                    if _is_unsafe_archive_path(member.name):
                        issues.append(f"[DistUnsafePath] {art.name}!{member.name}")
                        continue
                    if member.issym() or member.islnk() or member.isdev():
                        issues.append(f"[DistUnsafeMember] {art.name}!{member.name}")
                        continue
                    if not member.isfile():
                        continue
                    fh = tf.extractfile(member)
                    if fh is None:
                        issues.append(f"[DistReadError] {art.name}!{member.name}")
                        continue
                    entries += 1
                    raw = fh.read()
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        skipped_binary += 1
                        text = raw.decode("latin-1")
                    skip = any(member.name.endswith(s) for s in _SELF_RELS)
                    issues.extend(_scan_text(f"{art.name}!{member.name}", text, deny_terms, skip_builtin=skip))
    if wheels == 0 or sdists == 0:
        issues.append(f"[DistMissing] Expected at least one .whl and one .tar.gz in {dist_dir} (got wheels={wheels}, sdists={sdists})")
    return entries, skipped_binary, issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--denylist", type=str, default=os.environ.get("SUBICULUM_DENYLIST_FILE"))
    parser.add_argument("--check-history", action="store_true", help="Scan all git blobs across all refs")
    parser.add_argument("--dist", type=Path, default=None, help="Scan built wheel/sdist archives in directory")
    parser.add_argument("--require-gitleaks", action="store_true")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    deny_terms = _load_denylist(args.denylist)
    issues: list[str] = []

    require_gl = args.require_gitleaks or os.environ.get("SUBICULUM_REQUIRE_GITLEAKS") == "1"
    gl_exe = shutil.which("gitleaks")
    if gl_exe:
        gl_args = [gl_exe, "detect", "--source", str(repo_root), "--redact", "--exit-code", "1"]
        if not args.check_history:
            gl_args.append("--no-git")
        if subprocess.run(gl_args).returncode != 0:
            issues.append("[Gitleaks] Suspected credential or secret detected")
    elif require_gl:
        issues.append("[Gitleaks] gitleaks CLI not found while --require-gitleaks is active")

    wt_count, wt_bin, wt_issues = _scan_worktree(repo_root, deny_terms)
    issues.extend(wt_issues)

    hist_count = 0
    hist_bin = 0
    if args.check_history:
        hist_count, hist_bin, hist_issues = _scan_git_history(repo_root, deny_terms)
        issues.extend(hist_issues)

    dist_count = 0
    dist_bin = 0
    if args.dist is not None:
        dist_count, dist_bin, dist_issues = _scan_dist(args.dist.resolve(), deny_terms)
        issues.extend(dist_issues)

    if issues:
        print(f"FAIL: Security gate blocked with {len(issues)} violation(s):", file=sys.stderr)
        for item in issues:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(
        f"PASS: Security gate passed (worktree_files={wt_count} [latin1={wt_bin}], "
        f"history_blobs={hist_count} [latin1={hist_bin}], dist_entries={dist_count} [latin1={dist_bin}], "
        f"external_terms={len(deny_terms)})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
