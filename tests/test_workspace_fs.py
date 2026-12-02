"""Unit tests for the workspace file panel backend."""

import os

import pytest

from agentloom.worker.claude.policy import ToolPolicy
from agentloom.worker.fs import FSError, WorkspaceFS


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n", newline="\n")
    (root / "README.md").write_text("# demo\n", newline="\n")
    (root / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20)
    (root / "blob.bin").write_bytes(b"\x00\x01\x02" * 100)
    (root / "secrets").mkdir()
    (root / "secrets" / "key.txt").write_text("TOPSECRET")
    (tmp_path / "outside.txt").write_text("nope")
    try:
        os.symlink(tmp_path / "outside.txt", root / "escape.txt")
    except OSError:
        pass  # Windows without Developer Mode / SeCreateSymbolicLinkPrivilege
    policy = ToolPolicy(deny_paths=[str(root / "secrets")], protected_write=[str(root / "README.md")],
                        ask_paths=[str(root / "src" / "conf")])
    return WorkspaceFS(policy), [str(root)], root


def test_list_marks_blocked_and_sorts_dirs_first(ws):
    fs, roots, root = ws
    res = fs.list(roots, "")
    names = [e["name"] for e in res["entries"]]
    assert names[:2] == ["secrets", "src"]
    assert next(e for e in res["entries"] if e["name"] == "secrets")["blocked"] is True
    assert res["parent"] == ""
    sub = fs.list(roots, "src")
    assert sub["parent"] == str(root) and sub["entries"][0]["name"] == "app.py"


def test_read_text_image_binary(ws):
    fs, roots, root = ws
    r = fs.read(roots, "src/app.py")
    assert r["content"] == "print('hi')\n" and not r["binary"] and r["writable"]
    img = fs.read(roots, "img.png")
    assert img["encoding"] == "base64" and img["binary"]
    blob = fs.read(roots, "blob.bin")
    assert blob["binary"] and blob["content"] == ""
    assert fs.read(roots, "README.md")["writable"] is False


def test_confinement_and_policy(ws):
    fs, roots, root = ws
    bad_paths = ["../outside.txt", "/etc/passwd"] + (["escape.txt"] if (root / "escape.txt").is_symlink() else [])
    for bad in bad_paths:
        with pytest.raises(FSError):
            fs.read(roots, bad)
    with pytest.raises(FSError):
        fs.read(roots, "secrets/key.txt")
    with pytest.raises(FSError):
        fs.list(roots, "secrets")


def test_write_conflict_and_protection(ws):
    fs, roots, root = ws
    cur = fs.read(roots, "src/app.py")
    out = fs.write(roots, "src/app.py", "print('new')\n", cur["mtime"])
    assert (root / "src" / "app.py").read_text() == "print('new')\n"
    with pytest.raises(FSError, match="已被修改"):
        fs.write(roots, "src/app.py", "stale", cur["mtime"] - 100)
    with pytest.raises(FSError):
        fs.write(roots, "README.md", "x", None)
    (root / "src" / "conf").mkdir()
    with pytest.raises(FSError, match="文件面板不能修改"):
        fs.write(roots, "src/conf/a.ini", "x", None)
    new = fs.write(roots, "src/new.txt", "created", None)
    assert new["size"] == 7
    assert out["mtime"] > 0
