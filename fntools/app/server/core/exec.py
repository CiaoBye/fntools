"""受管命令执行（dry-run、超时保护与完整审计）。"""
from __future__ import annotations

import shlex
import shutil
import subprocess
from dataclasses import dataclass

from . import log as _log


@dataclass
class ExecResult:
    cmd: str
    rc: int
    stdout: str
    stderr: str
    dry_run: bool = False

    @property
    def ok(self) -> bool: return self.rc == 0

    def to_dict(self) -> dict:
        return {"cmd": self.cmd, "rc": self.rc, "stdout": self.stdout, "stderr": self.stderr, "dry_run": self.dry_run, "ok": self.ok}


class Runner:
    def __init__(self, *, dry_run: bool = False, patch: str = "-", timeout: int = 60):
        self.dry_run, self.patch, self.timeout = dry_run, patch, timeout

    def run(self, cmd: str | list[str], *, check: bool = False, timeout: int | None = None, shell: bool = False) -> ExecResult:
        if isinstance(cmd, list):
            display, argv, use_shell = " ".join(shlex.quote(c) for c in cmd), cmd, False
        elif shell:
            display, argv, use_shell = cmd, cmd, True
        else:
            display, use_shell = cmd, False
            try:
                argv = shlex.split(cmd)
            except ValueError as exc:
                if check and not self.dry_run:
                    raise RuntimeError(f"命令解析失败（rc=2）: {display}\n{exc}") from exc
                return ExecResult(cmd=display, rc=2, stdout="", stderr=f"命令解析失败：{exc}", dry_run=self.dry_run)

        if self.dry_run:
            _log.audit("exec.dry-run", patch=self.patch, detail=display)
            return ExecResult(cmd=display, rc=0, stdout="", stderr="", dry_run=True)

        eff_t = timeout or self.timeout
        try:
            proc = subprocess.run(argv, shell=use_shell, capture_output=True, text=True, timeout=eff_t)
            res = ExecResult(cmd=display, rc=proc.returncode, stdout=proc.stdout or "", stderr=proc.stderr or "")
        except subprocess.TimeoutExpired:
            res = ExecResult(cmd=display, rc=124, stdout="", stderr=f"命令超时（{eff_t}s）")
        except OSError as exc:
            res = ExecResult(cmd=display, rc=127, stdout="", stderr=str(exc))

        _log.audit("exec", patch=self.patch, result="ok" if res.ok else "fail", detail=f"rc={res.rc} cmd={display}")
        if not res.ok:
            _log.warn(f"命令失败 rc={res.rc}: {display} | {res.stderr.strip()[:200]}", tag=self.patch)
            if check:
                raise RuntimeError(f"命令执行失败（rc={res.rc}）: {display}\n{res.stderr.strip()}")
        return res

    def which(self, name: str) -> str | None: return shutil.which(name)
