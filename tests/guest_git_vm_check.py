"""Run in a disposable microVM fixture, never in a user's checkout."""
import errno
import json
import os
from pathlib import Path
import subprocess


def main():
    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    head = os.environ["GUEST_TEST_HEAD"]
    assert git("rev-parse", "HEAD") == head
    assert git("log", "--format=%H") == head
    assert not git("status", "--porcelain")
    assert not git("remote", "-v")
    assert not Path(os.environ["GUEST_TEST_HOST_GIT_DIR"]).exists()
    old = subprocess.run(["git", "cat-file", "-e", os.environ["GUEST_TEST_OLD_BLOB"]],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert old.returncode != 0
    baseline = Path(os.environ["GIT_DIR"])
    try:
        (baseline / "write-probe").write_text("must fail")
    except OSError as exc:
        assert exc.errno == errno.EROFS, str(exc)
    else:
        raise AssertionError("Git metadata mount was writable")
    tracked = Path("tracked.txt")
    assert tracked.read_text() == "baseline\n"
    try:
        tracked.write_text("candidate\n")
        patch = git("diff", "HEAD", "--", "tracked.txt")
        assert "-baseline" in patch and "+candidate" in patch
        git("diff", "--check")
    finally:
        tracked.write_text("baseline\n")
    assert not git("status", "--porcelain")
    result = dict(head=head, read_only=True, diff_verified=True, host_git_absent=True,
                  old_blob_absent=True, remotes_absent=True)
    Path("guest-git-check.json").write_text(json.dumps(result) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
