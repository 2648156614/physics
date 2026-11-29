"""Back up only incoming source paths before a fast-forward server checkout.

Run after `git fetch origin main`. This handles older ZIP-installed source files
without moving/deleting runtime directories, Docker mounts, .env or data files.
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess


def git(repo, *args, capture=True):
    return subprocess.run(['git', '-C', str(repo), *args], check=True,
                          stdout=subprocess.PIPE if capture else None)


def source_path(repo, relative):
    parts = Path(relative).parts
    if (Path(relative).is_absolute() or '..' in parts or
            any(part in ('.git', 'runtime', 'outputs', '.tmp-scientific-input', '.env') for part in parts)):
        raise RuntimeError('Refusing to modify a protected or non-source path: ' + relative)
    candidate = repo / relative
    if candidate.is_symlink():
        raise RuntimeError('Refusing to replace a symlink: ' + relative)
    resolved = candidate.resolve()
    if os.path.commonpath([str(repo), str(resolved)]) != str(repo):
        raise RuntimeError('Source path escapes the repository: ' + relative)
    if candidate.exists() and not candidate.is_file():
        raise RuntimeError('Source path is not a regular file: ' + relative)
    return candidate


def sync(repo):
    repo = repo.resolve()
    git(repo, 'merge-base', '--is-ancestor', 'HEAD', 'origin/main')
    incoming = [value.decode('utf-8') for value in git(repo, 'diff', '--name-only', '-z', 'HEAD', 'origin/main').stdout.split(b'\0') if value]
    # Validate the complete path set before touching a single file.
    paths = {relative: source_path(repo, relative) for relative in incoming}
    if not incoming:
        print('Repository already matches origin/main; no source files changed.')
        return
    tracked = {value.decode('utf-8') for value in git(repo, 'ls-files', '-z').stdout.split(b'\0') if value}
    backup = repo.parent / 'physics_source_backups' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup.mkdir(parents=True, mode=0o700)
    backup.parent.chmod(0o700)
    for label, arguments in (('worktree.patch', ('diff', '--binary')),
                             ('index.patch', ('diff', '--cached', '--binary'))):
        target = backup / label
        target.write_bytes(git(repo, *arguments).stdout)
        target.chmod(0o600)
    preserved = []
    for relative, path in paths.items():
        if not path.exists():
            continue
        target = backup / 'source' / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        target.chmod(0o600)
        preserved.append(relative)
    (backup / 'manifest.json').write_text(json.dumps(preserved, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Server source backup: ' + str(backup), flush=True)
    tracked_incoming = [relative for relative in incoming if relative in tracked]
    if tracked_incoming:
        git(repo, 'restore', '--source=HEAD', '--staged', '--worktree', '--', *tracked_incoming)
    for relative, path in paths.items():
        if relative not in tracked and path.exists():
            # Exact validated source file only; never recursively clean a directory.
            path.unlink()
    try:
        git(repo, 'merge', '--ff-only', 'origin/main', capture=False)
    except Exception:
        print('Fast-forward failed. Source copies and Git patches are preserved at: ' + str(backup))
        raise
    print('Source synchronized. Running containers and runtime files were not changed.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', type=Path, required=True)
    sync(parser.parse_args().repo)
