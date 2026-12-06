#!/usr/bin/env python3
"""Run every Python suite in an isolated state directory; never deploy to NAS."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def run_suite(path, log_dir):
    with tempfile.TemporaryDirectory(prefix="fntools-test-state-") as state:
        test_env = {**os.environ, "TRIM_PKGVAR": state,
                    "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            result = subprocess.run([sys.executable, str(path)], cwd=ROOT,
                                    env=test_env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, timeout=120)
            output, code = result.stdout, result.returncode
        except subprocess.TimeoutExpired as exc:
            output = (exc.stdout or b"").decode(errors="replace") + "\nTimed out after 120s\n"
            code = 124
    (log_dir / (path.stem + ".log")).write_text(output, encoding="utf-8")
    counts = re.findall(r"Ran (\d+) tests?", output) or re.findall(r"(\d+) 通过", output)
    return {"suite": path.name, "exit_code": code,
            "tests": int(counts[-1]) if counts else None,
            "skipped": bool(re.search(r"skipped=\d+|\bskipped\b|跳过", output))}


def main():
    log_dir = Path(tempfile.mkdtemp(prefix="fntools-local-tests-"))
    results = []
    suites = sorted((ROOT / "tests").glob("test_*.py"))
    print(f"Logs: {log_dir}", flush=True)
    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
        pending = {pool.submit(run_suite, path, log_dir): path for path in suites}
        for future in as_completed(pending):
            result = future.result()
            results.append(result)
            label = "PASS" if result["exit_code"] == 0 else "FAIL"
            print(f"{label} {result['suite']}: {result['tests']} tests", flush=True)
    results.sort(key=lambda result: result["suite"])
    (log_dir / "summary.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    failed = [result for result in results if result["exit_code"] != 0]
    print(f"{len(results) - len(failed)}/{len(results)} suites passed; "
          f"{sum(result['tests'] or 0 for result in results)} tests/assertions; logs: {log_dir}")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
