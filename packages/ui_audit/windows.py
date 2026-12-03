"""Stock Windows UI Automation against an explicitly selected test process."""

import json
import os
from pathlib import Path
import subprocess


def driver_command(pid, timeout):
    system = Path(os.environ["SystemRoot"])
    shell = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
    driver = Path(__file__).with_name("windows_uia.ps1")
    return [str(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
            "-File", str(driver), "-ProcessId", str(pid), "-TimeoutMs", str(timeout)]


def discover(pid, control_limit):
    proc = subprocess.run(
        driver_command(pid, 5000), input=json.dumps({"discover": True, "control_limit": control_limit}).encode("ascii"),
        capture_output=True, timeout=25, check=True,
    )
    return json.loads(proc.stdout)


def scenario_request(surface, profile):
    request = {"window": surface["window"], "steps": surface["steps"], "viewport": profile["viewport"]}
    if "windows" in surface:
        request["windows"] = surface["windows"]
    return request


def run_batch(pid, plan, jobs, session):
    rows = [row for _, _, row in jobs]
    if "blocked" in session:
        for row in rows:
            row.update(status="BLOCKED", reason=session["blocked"])
        return
    cases = [scenario_request(surface, plan["profiles"][name]) for surface, name, _ in jobs]
    timeout = plan.get("timeout_ms", 5000)
    startup_budget = 25
    step_budget = sum(len(case["steps"]) + len(case.get("windows", {})) + 1 for case in cases) * timeout / 1000
    deadline = startup_budget + step_budget
    request = {"cases": cases, "expected_process": session.get("process")}
    session["launches"] = session.get("launches", 0) + 1
    stderr = b""
    try:
        proc = subprocess.run(driver_command(pid, timeout), input=json.dumps(request).encode("ascii"),
                              capture_output=True, timeout=deadline)
        output, stderr = proc.stdout, proc.stderr
        interrupted = None if proc.returncode == 0 else f"Windows UI driver exited with code {proc.returncode}"
    except subprocess.TimeoutExpired as error:
        # The last line may be incomplete. Only flushed, individually verified receipts can pass.
        output = error.stdout or b""
        stderr = error.stderr or b""
        interrupted = "Windows UI driver exceeded its batch deadline"
    except (OSError, KeyError) as error:
        output = b""
        interrupted = str(error)

    confirmed = 0
    *lines, tail = output.split(b"\n")
    if tail and not interrupted:
        interrupted = "Windows UI driver ended with an incomplete case receipt"
    for line in lines:
        try:
            receipt = json.loads(line)
            result = receipt["result"]
            process = result["process"]
            if (confirmed >= len(rows) or type(receipt["index"]) is not int or receipt["index"] != confirmed
                    or type(result["verified"]) is not bool
                    or (not result["verified"] and not isinstance(result.get("issue"), str))
                    or (result["verified"] and result.get("target_lost"))
                    or type(process["pid"]) is not int or process["pid"] != pid
                    or not all(isinstance(process[key], str) and process[key] for key in ("birth", "executable"))
                    or process != session.get("process", process)):
                raise ValueError("Invalid native case identity")
        except (KeyError, TypeError, ValueError):
            interrupted = "Windows UI driver produced an invalid case receipt"
            break
        session["process"] = process
        row = rows[confirmed]
        row.update(result)
        confirmed += 1
        if result.get("target_lost"):
            interrupted = result["issue"]
            row.update(status="BLOCKED", reason=interrupted)
            break
        if result["verified"]:
            row["status"] = "PASS"
        else:
            row.update(status="FAIL", reason=result["issue"], error_type="AssertionError")

    if interrupted or confirmed != len(rows):
        reason = interrupted or "Windows UI driver ended without all case receipts"
        session["blocked"] = reason
        if confirmed == len(rows) and rows[-1]["status"] == "PASS":
            rows[-1].update(status="BLOCKED", reason=reason)
        for row in rows[confirmed:]:
            row.update(status="BLOCKED", reason=reason)
        if stderr:
            rows[min(confirmed, len(rows) - 1)]["driver_stderr"] = stderr.decode("utf-8", errors="replace")[:1000]
