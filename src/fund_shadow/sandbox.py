from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


class SandboxError(RuntimeError):
    """沙盒进程启动、协议或脚本执行失败。"""


class SandboxTimeoutError(SandboxError, TimeoutError):
    """沙盒执行超过截止时间。"""


_RUNNER = r'''
import contextlib
import io
import json
import sys
import traceback

request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
namespace = {"__name__": "__sandbox_script__"}
try:
    with contextlib.redirect_stdout(sys.stderr):
        exec(compile(request["script"], "<sandbox>", "exec"), namespace)
        entry = namespace.get("run") or namespace.get("main")
        if not callable(entry):
            raise ValueError("脚本必须定义 run(input_data) 或 main(input_data)")
        result = entry(request["input_data"])
    payload = json.dumps(
        {"ok": True, "result": result},
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
except BaseException as exc:
    traceback.print_exc()
    payload = json.dumps(
        {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
        ensure_ascii=False,
        separators=(",", ":"),
    )
sys.stdout.buffer.write(payload.encode("utf-8"))
sys.stdout.buffer.write(b"\n")
'''


class SubprocessSandbox:
    def __init__(self, work_dir: Path, timeout_seconds: float = 20):
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0")
        self.work_dir = Path(work_dir).resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        if not self.work_dir.is_dir():
            raise NotADirectoryError(str(self.work_dir))
        self.timeout_seconds = float(timeout_seconds)

    def execute(
        self,
        script: str,
        input_data: dict[str, Any],
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        timeout = self.timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        if timeout <= 0:
            raise ValueError("timeout_seconds 必须大于 0")
        request = json.dumps(
            {"script": script, "input_data": input_data},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        environment = self._clean_environment()
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        try:
            process = subprocess.Popen(
                [sys.executable, "-c", _RUNNER],
                cwd=str(self.work_dir),
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            raise SandboxError(f"无法启动 Python 子进程: {exc}") from exc
        try:
            stdout, stderr = process.communicate(request, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            process.kill()
            process.communicate()
            raise SandboxTimeoutError(f"Python 沙盒执行超过 {timeout:g} 秒") from exc
        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace")[-2000:].strip()
            raise SandboxError(f"Python 子进程异常退出({process.returncode}): {detail}")
        try:
            response = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            detail = stderr.decode("utf-8", errors="replace")[-2000:].strip()
            raise SandboxError(f"沙盒未返回有效 JSON 协议: {detail}") from exc
        if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
            raise SandboxError("沙盒响应缺少有效 ok 字段")
        if not response["ok"]:
            detail = stderr.decode("utf-8", errors="replace")[-2000:].strip()
            message = response.get("error", "未知脚本错误")
            raise SandboxError(f"沙盒脚本失败: {message}; {detail}")
        result = response.get("result")
        if not isinstance(result, dict):
            raise SandboxError("沙盒脚本必须返回 JSON 对象")
        return result

    def _clean_environment(self) -> dict[str, str]:
        allowed = {
            "COMSPEC",
            "NUMBER_OF_PROCESSORS",
            "PATH",
            "PATHEXT",
            "PROCESSOR_ARCHITECTURE",
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "TEMP",
            "TMP",
            "WINDIR",
        }
        sensitive_parts = (
            "API_KEY",
            "APIKEY",
            "TOKEN",
            "SECRET",
            "PASSWORD",
            "PASSWD",
            "CREDENTIAL",
            "PRIVATE_KEY",
            "ACCESS_KEY",
            "AUTH",
            "COOKIE",
            "SESSION",
        )
        environment: dict[str, str] = {}
        for key, value in os.environ.items():
            upper = key.upper()
            if upper in allowed and not any(part in upper for part in sensitive_parts):
                environment[key] = value
        environment.update({
            "HOME": str(self.work_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONHASHSEED": "0",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONNOUSERSITE": "0",
            "TEMP": str(self.work_dir),
            "TMP": str(self.work_dir),
            "TMPDIR": str(self.work_dir),
        })
        environment.pop("PYTHONPATH", None)
        environment.pop("PYTHONHOME", None)
        return environment
