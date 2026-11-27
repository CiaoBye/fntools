"""受管命令执行。

补丁需要调系统命令（systemctl、chattr 等）时统一走这里：
* dry-run 支持：预演模式只记录不执行
* 超时保护：避免卡死
* 完整审计：命令行与返回码都进日志
"""

from __future__ import annotations

import shlex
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
    def ok(self) -> bool:
        return self.rc == 0

    def to_dict(self) -> dict:
        return {
            "cmd": self.cmd,
            "rc": self.rc,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "dry_run": self.dry_run,
            "ok": self.ok,
        }


class Runner:
    """一次补丁执行上下文中的命令运行器。"""

    def __init__(self, *, dry_run: bool = False, patch: str = "-", timeout: int = 60):
        self.dry_run = dry_run
        self.patch = patch
        self.timeout = timeout

    def run(self, cmd: str | list[str], *, check: bool = False,
            timeout: int | None = None, shell: bool = False) -> ExecResult:
        if isinstance(cmd, list):
            display = " ".join(shlex.quote(c) for c in cmd)
            argv: str | list[str] = cmd
            use_shell = False
        elif shell:
            display = cmd
            argv = cmd
            use_shell = True
        else:
            display = cmd
            try:
                argv = shlex.split(cmd)
            except ValueError as exc:
                res = ExecResult(cmd=display, rc=2, stdout="", stderr=f"命令解析失败：{exc}",
                                 dry_run=self.dry_run)
                if check and not self.dry_run:
                    raise RuntimeError(f"命令解析失败（rc=2）: {display}\n{exc}") from exc
                return res
            use_shell = False

        if self.dry_run:
            _log.audit("exec.dry-run", patch=self.patch, detail=display)
            return ExecResult(cmd=display, rc=0, stdout="", stderr="", dry_run=True)

        try:
            proc = subprocess.run(
                argv,
                shell=use_shell,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
            )
            res = ExecResult(cmd=display, rc=proc.returncode,
                             stdout=proc.stdout or "", stderr=proc.stderr or "")
        except subprocess.TimeoutExpired:
            res = ExecResult(cmd=display, rc=124, stdout="",
                             stderr=f"命令超时（{timeout or self.timeout}s）")
        except OSError as exc:
            res = ExecResult(cmd=display, rc=127, stdout="", stderr=str(exc))

        level = "ok" if res.ok else "fail"
        _log.audit("exec", patch=self.patch, result=level,
                   detail=f"rc={res.rc} cmd={display}")
        if not res.ok:
            _log.warn(f"命令失败 rc={res.rc}: {display} | {res.stderr.strip()[:200]}", tag=self.patch)

        if check and not res.ok:
            raise RuntimeError(f"命令执行失败（rc={res.rc}）: {display}\n{res.stderr.strip()}")
        return res

    def which(self, name: str) -> str | None:
        import shutil
        return shutil.which(name)
