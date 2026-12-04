"""Unpack the training data of the four frozen surrogate versions and check that each one opens.

    python experiments/setup_data.py

The tarball holds the training rows and the observation/plan files that `paper/versions/v*/version.json`
reference, at their original `results/recovery-v3/...` paths. Opening a version re-checks every file hash.
"""
import os
import sys
import tarfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARBALL = os.path.join(ROOT, "paper", "versions", "training_closure.tar.gz")


def main():
    if not os.path.isfile(TARBALL):
        sys.exit("missing %s" % TARBALL)
    with tarfile.open(TARBALL) as tf:
        for m in tf.getmembers():
            if not m.isfile() or m.name.startswith("/") or ".." in m.name.split("/") or not m.name.startswith("results/"):
                sys.exit("refusing tar member %r" % m.name)
            dst = os.path.join(ROOT, m.name)
            data = tf.extractfile(m).read()
            if os.path.exists(dst):
                if open(dst, "rb").read() != data:
                    sys.exit("%s exists with different content; move it away first" % dst)
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(data)
    os.environ.setdefault("CB_ROOT", ROOT)
    sys.path[:0] = [os.path.join(ROOT, "tools"), os.path.join(ROOT, "tools", "recovery")]
    import v3_version
    for v in ("v0", "v1", "v2", "v3"):
        v3_version.open_version(os.path.join(ROOT, "paper", "versions", v, "version.json"))
    print("v0..v3 OK")


if __name__ == "__main__":
    main()
