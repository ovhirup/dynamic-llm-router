"""A disposable job clone keeps the source repo's hooks, including husky layouts (#459, #490)."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401  (puts this checkout's src first on sys.path)
from llm_router import job_dispatch as jd

SH = shutil.which('dash') or '/bin/sh'  # run fixture hooks under dash where it exists
# A synthetic husky-style layout: the shim in `_` resolves its script relative to its parent directory.
HELPER = 'n=$(basename "$0")\ns=$(dirname "$(dirname "$0")")/$n\n[ -f "$s" ] || exit 0\nsh -e "$s" "$@"\n'
SHIM = f'#!{SH}\n. "$(dirname "$0")/h"\n'
PRE_COMMIT_SHIM = f'#!{SH}\nsh "$(dirname "$(dirname "$0")")/pre-commit"\n'


def git(cwd, *args):
    done = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(f'git {args} failed: {done.stderr}')
    return done.stdout.strip()


def write(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


class JobCloneHookTests(unittest.TestCase):
    def setUp(self):
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in list(os.environ):
            if name.startswith('GIT_'):
                os.environ.pop(name)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.repo = self.base / 'source'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        git(self.repo, 'config', 'user.name', 't')
        git(self.repo, 'config', 'user.email', 't@example.invalid')
        (self.repo / 'README.md').write_text('synthetic\n')
        git(self.repo, 'add', 'README.md')
        git(self.repo, '-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'init')
        self.marks = self.base / 'marks'
        self.marks.mkdir()

    def husky(self, root):
        """Lay out `root/_` shims, parent scripts in `root`, a `root/lib` helper and decoy siblings."""
        write(root / '_' / 'h', HELPER)
        write(root / '_' / 'post-commit', SHIM, 0o755)
        write(root / '_' / 'pre-commit', PRE_COMMIT_SHIM, 0o755)
        write(root / 'lib' / 'mark.sh', f'mark() {{ echo "$1" >> "{self.marks}/$1"; }}\n')
        write(root / 'post-commit', '. "$(dirname "$0")/lib/mark.sh"\nmark post-commit\n')
        # Non-executable parent invoked through `sh` by the pre-commit shim.
        write(root / 'pre-commit', '. "$(dirname "$0")/lib/mark.sh"\nmark pre-commit\n')
        for decoy in ('_.source', '_.router-preserved-hooks', 'hooks.router-preserved-hooks'):
            write(root / decoy / 'post-commit', f'#!{SH}\ntouch "{self.marks}/decoy"\n', 0o755)
            write(root / decoy / 'keep.txt', 'legitimate helper\n')
        return self.husky_files(root)

    def start_job(self, job='job-1'):
        home = self.base / 'jobs' / job
        worktree = self.base / 'wt' / job
        base = git(self.repo, 'rev-parse', 'HEAD')
        jd._create_job_clone(self.repo, home, worktree, f'router/{job}', base)
        return worktree

    def commit(self, worktree):
        (worktree / 'out.txt').write_text('hi\n')
        git(worktree, 'add', 'out.txt')
        git(worktree, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '-m', 'job')
        return git(worktree, 'rev-parse', 'HEAD')

    def marked(self):
        return sorted(p.name for p in self.marks.iterdir())

    def assert_husky_job(self, root):
        before = self.husky(root)
        worktree = self.start_job()
        head = self.commit(worktree)
        self.assertEqual(self.marked(), ['post-commit', 'pre-commit'])
        self.assertEqual(git(self.repo, 'rev-parse', 'router/job-1'), head, 'the job branch was not published')
        # The copied layout keeps the parent relationship, nested helpers and every sibling helper.
        active = Path(git(worktree, 'config', 'core.hooksPath'))
        copied = active.parent
        for rel, data in before:
            self.assertEqual((copied / rel).read_bytes(), data, rel)
        self.assertEqual((copied / 'pre-commit').stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.husky_files(root), before, 'the source hooks changed')
        return worktree

    def husky_files(self, root):
        return sorted((p.relative_to(root).as_posix(), p.read_bytes()) for p in root.rglob('*') if p.is_file())

    def test_relative_husky_hooks_path_runs_shims_and_still_publishes(self):
        git(self.repo, 'config', 'core.hooksPath', '.husky/_')
        self.assert_husky_job(self.repo / '.husky')

    def test_absolute_external_nested_hooks_path_keeps_parent_scripts_and_helpers(self):
        outside = self.base / 'outside' / '.husky'
        git(self.repo, 'config', 'core.hooksPath', str(outside / '_'))
        self.assert_husky_job(outside)

    def test_default_hooks_dir_post_commit_still_runs(self):
        hooks = Path(git(self.repo, 'rev-parse', '--path-format=absolute', '--git-common-dir')) / 'hooks'
        write(hooks / 'post-commit', f'#!{SH}\ntouch "{self.marks}/post-commit"\n', 0o755)
        write(hooks.parent / 'hooks.router-preserved-hooks' / 'post-commit',
              f'#!{SH}\ntouch "{self.marks}/decoy"\n', 0o755)
        worktree = self.start_job()
        head = self.commit(worktree)
        self.assertEqual(self.marked(), ['post-commit'])
        self.assertEqual(git(self.repo, 'rev-parse', 'router/job-1'), head)

    def test_non_directory_hooks_path_never_copies_parent_siblings(self):
        # A regular file (like /dev/null) or a missing path: its parent's other files are unrelated to hooks.
        parent = self.base / 'outside' / 'config'
        write(parent / 'hookfile', 'not a hooks directory\n')
        write(parent / 'unrelated.txt', 'unrelated sibling\n')
        write(parent / 'nested' / 'unrelated-too.txt', 'unrelated sibling\n')
        for name in ('hookfile', 'missing'):
            with self.subTest(hooks_path=name):
                git(self.repo, 'config', 'core.hooksPath', str(parent / name))
                worktree = self.start_job(f'job-{name}')
                home = self.base / 'jobs' / f'job-{name}'
                leaked = sorted(p.name for p in home.rglob('*')
                                if p.name in ('unrelated.txt', 'unrelated-too.txt', 'hookfile', 'nested'))
                self.assertEqual(leaked, [], 'unrelated parent files were copied into the job clone')
                head = self.commit(worktree)
                self.assertEqual(git(self.repo, 'rev-parse', f'router/job-{name}'), head)
                self.assertEqual(self.marked(), [])

    def test_generated_post_commit_is_portable_to_dash(self):
        git(self.repo, 'config', 'core.hooksPath', '.husky/_')
        self.husky(self.repo / '.husky')
        worktree = self.start_job()
        hook = Path(git(worktree, 'config', 'core.hooksPath')) / 'post-commit'
        checked = subprocess.run([SH, '-n', str(hook)], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        git(worktree, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'core.hooksPath=/dev/null',
            'commit', '-q', '--allow-empty', '-m', 'no hooks')
        ran = subprocess.run([SH, str(hook)], cwd=worktree, capture_output=True, text=True)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(self.marked(), ['post-commit'])
        self.assertEqual(git(self.repo, 'rev-parse', 'router/job-1'), git(worktree, 'rev-parse', 'HEAD'))


if __name__ == '__main__':
    unittest.main()
