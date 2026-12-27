import os
import subprocess
import tarfile


PINNED_PRIVATE_BASELINE = "e19aa92b565a74d2a83d9db208e02ed9d6b0e067"
# Move this commit only when private behaviour is changed on purpose.


def materialize_private_baseline(tmp_path, name="private-baseline"):
    if subprocess.run(
        ["git", "cat-file", "-e", f"{PINNED_PRIVATE_BASELINE}^{{commit}}"],
        capture_output=True,
        cwd=os.getcwd(),
    ).returncode:
        raise AssertionError(
            f"missing private-behaviour baseline {PINNED_PRIVATE_BASELINE}; "
            "CI must checkout with fetch-depth: 0"
        )
    archive = subprocess.run(
        ["git", "archive", "--format=tar", PINNED_PRIVATE_BASELINE],
        check=True,
        capture_output=True,
        cwd=os.getcwd(),
    ).stdout
    root = tmp_path / name
    root.mkdir()
    tar_path = tmp_path / f"{name}.tar"
    tar_path.write_bytes(archive)
    with tarfile.open(tar_path) as tar:
        tar.extractall(root, filter="data")
    return root
