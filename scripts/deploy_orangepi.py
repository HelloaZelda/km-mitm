#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import posixpath
import sys
from pathlib import Path

import paramiko


def _norm_local(p: str) -> str:
    return str(Path(p).resolve())


def main() -> int:
    ap = argparse.ArgumentParser(description="Deploy km-mitm files to an Orange Pi over SSH (password auth).")
    ap.add_argument("--host", default=os.environ.get("KM_HOST", "192.168.1.189"))
    ap.add_argument("--user", default=os.environ.get("KM_USER", "orangepi"))
    ap.add_argument("--password", default=os.environ.get("KM_PASS", "orangepi"))
    ap.add_argument("--root", default=os.environ.get("KM_REMOTE_ROOT", "/opt/km-mitm"))
    ap.add_argument("--restart", action="store_true", help="restart km-mitm.service via sudo")
    ap.add_argument(
        "--files",
        nargs="*",
        default=[
            "src/control/static/dashboard.html",
        ],
        help="workspace-relative paths under repo root (km-mitm/...)",
    )
    args = ap.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    files: list[tuple[str, str]] = []
    for rel in args.files:
        lp = _norm_local(str(repo_root / rel))
        rp = posixpath.join(args.root, rel.replace("\\", "/"))
        files.append((lp, rp))

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(args.host, username=args.user, password=args.password, look_for_keys=False, allow_agent=False, timeout=10)
    sftp = ssh.open_sftp()

    try:
        for lp, rp in files:
            rdir = posixpath.dirname(rp)
            # Ensure remote directory exists
            _, stdout, _ = ssh.exec_command(f"mkdir -p {rdir!s}")
            stdout.channel.recv_exit_status()
            sftp.put(lp, rp)
            print(f"PUT {lp} -> {rp}")

        if args.restart:
            # Try systemctl without sudo first (in case user is already privileged).
            _, stdout, stderr = ssh.exec_command("systemctl restart km-mitm.service")
            rc = stdout.channel.recv_exit_status()
            out = stdout.read().decode("utf-8", "ignore")
            err = stderr.read().decode("utf-8", "ignore")
            if rc != 0:
                # Non-interactive sudo via stdin (avoid tty prompts).
                stdin, stdout, stderr = ssh.exec_command("sudo -S -p '' systemctl restart km-mitm.service")
                stdin.write(args.password + "\n")
                stdin.flush()
                rc = stdout.channel.recv_exit_status()
                out = stdout.read().decode("utf-8", "ignore")
                err = stderr.read().decode("utf-8", "ignore")

            print(f"restart rc={rc}")
            if out:
                print(out.rstrip())
            if err:
                print(err.rstrip(), file=sys.stderr)
    finally:
        try:
            sftp.close()
        except Exception:
            pass
        ssh.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
