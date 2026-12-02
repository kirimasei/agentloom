"""Build a fake agent CLI executable that runs a Python script with the test interpreter."""

import json
import os
import shutil
import sys

import pytest


def make_fake_cli(directory, name: str, script: str) -> str:
    """POSIX: an ``exec python script`` sh wrapper. Windows: an npm-style ``.cmd`` shim whose ``.js`` target
    re-spawns Python, so the code under test takes the same node-unwrapping path as a real ``claude.cmd``
    (cmd.exe would mangle multi-line arguments)."""
    directory = str(directory)
    if not sys.platform.startswith("win"):
        path = os.path.join(directory, name)
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
            os.chmod(path, 0o755)
        return path
    if not shutil.which("node"):
        pytest.skip("node is required for fake CLI shims on Windows")
    # a venv's python.exe is a redirector that spawns the base interpreter as a child; fake CLIs are
    # stdlib-only, so run the base interpreter and keep the process tree node -> python
    python = getattr(sys, "_base_executable", "") or sys.executable
    js = os.path.join(directory, f"{name}-shim.js")
    cmd = os.path.join(directory, f"{name}.cmd")
    if not os.path.exists(cmd):
        with open(js, "w", encoding="utf-8") as f:
            f.write(
                "const {spawn}=require('child_process');\n"
                f"const p=spawn({json.dumps(python)},[{json.dumps(script)},...process.argv.slice(2)],"
                "{stdio:'inherit',windowsHide:true,env:{...process.env,PYTHONUTF8:'1',AGENTLOOM_FAKE_VIA_SHIM:'1'}});\n"
                "p.on('exit',(c)=>process.exit(c===null?1:c));\n"
            )
        with open(cmd, "w", encoding="utf-8", newline="\r\n") as f:
            f.write(f'@ECHO off\n"node" "%~dp0\\{name}-shim.js" %*\n')
    return cmd
