"""Case-bound simulator evidence and the optional local MCP connector."""

import hashlib
import json
import os
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import zlib

TOOL = "cirven_hmi_simulate"
POINTER = "/observation"
_FRAMEWORKS = ("lvgl", "qt")
_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_SHA = re.compile(r"[a-f0-9]{64}")
_FRAME_KEYS = {"before_sha256", "after_sha256"}
_MAX_FRAME = 1024
_MAX_JSON = 16384
_MAX_ENCODED_SAMPLE = 192 * 1024
_MAP_SIZE = 16


def _scenario(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _viewport(value):
    return isinstance(value, list) and len(value) == 2 and all(
        type(size) is int and 1 <= size <= _MAX_FRAME for size in value)


def _reading(value):
    return (isinstance(value, dict) and 0 < len(value) <= 32
            and all(_scenario(key) and (type(item) in (bool, int) and abs(item) <= 2**53-1
                       or isinstance(item, str) and len(item.encode("utf-8")) <= 240)
                    for key, item in value.items()))


def _states(before, after):
    return _reading(before) and _reading(after) and before.keys() == after.keys()


def _pairs(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return value


def _parse(raw):
    if len(raw) > _MAX_JSON:
        raise ValueError("Simulator JSON exceeds its size limit")
    return json.loads(raw, object_pairs_hook=_pairs)


def _valid_observation(result):
    return (isinstance(result, dict) and result.keys() == {
        "environment", "framework", "scenario", "viewport", "before", "after", "frame_changed"}
        and result["environment"] == "simulator" and result["framework"] in _FRAMEWORKS
        and _scenario(result["scenario"]) and _viewport(result["viewport"])
        and _states(result["before"], result["after"]) and type(result["frame_changed"]) is bool)


def _frame_digests(frames):
    return (isinstance(frames, dict) and bool(frames) and frames.keys() <= _FRAME_KEYS
            and all(isinstance(value, str) and _SHA.fullmatch(value) for value in frames.values()))


def approved_simulation(action):
    """Return the expected observation for an exact, simulator-only action."""
    args = action.get("arguments")
    if (action.get("method") != "mcp_response" or action.get("tool") != TOOL
            or "hardware_readback" in action or action.get("pointer") != POINTER
            or not isinstance(args, dict) or args.keys() != {"scenario"}):
        return None
    try:
        expected = _parse(action["expected_json"].encode("utf-8"))
        if not isinstance(expected, dict):
            return None
        observation = {key: value for key, value in expected.items() if key != "reference_frames"}
        if not _valid_observation(observation) or observation["scenario"] != args["scenario"]:
            return None
        if "reference_frames" in expected:
            frames = expected["reference_frames"]
            if not _frame_digests(frames):
                return None
            if frames.keys() == _FRAME_KEYS and (
                    (frames["before_sha256"] != frames["after_sha256"]) is not observation["frame_changed"]):
                return None
        return expected
    except (AttributeError, TypeError, KeyError, ValueError, RecursionError):
        pass
    return None


def simulation_observation(expected, result):
    """Project verified connector fields onto the exact approved observation."""
    if (not isinstance(result, dict) or result.keys() != {"observation", "frames"}
            or not _valid_observation(result["observation"])):
        return None
    observed = result["observation"]
    frames = result["frames"]
    if (not _frame_digests(frames) or frames.keys() != _FRAME_KEYS
            or (frames["before_sha256"] != frames["after_sha256"]) is not observed["frame_changed"]):
        return None
    if "reference_frames" in expected:
        return {**observed, "reference_frames": {key: frames[key] for key in expected["reference_frames"]}}
    return observed


def _verified_sample(encoded, size, expected_sha256):
    if not isinstance(encoded, str) or len(encoded) > _MAX_ENCODED_SAMPLE:
        return None
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(b64decode(encoded, validate=True), size + 1)
    except (Base64Error, ValueError, zlib.error):
        return None
    if (len(raw) != size or not decoder.eof or decoder.unused_data
            or hashlib.sha256(raw).hexdigest() != expected_sha256):
        return None
    return raw


def _pixel_difference(reference, observed, width, height):
    columns, rows = min(_MAP_SIZE, width), min(_MAP_SIZE, height)
    tiles = [0] * rows
    left, top, right, bottom = width, height, 0, 0
    count = 0
    for y in range(height):
        start = y * width * 3
        end = start + width * 3
        if reference[start:end] == observed[start:end]:
            continue
        for x, index in enumerate(range(start, end, 3)):
            if reference[index:index + 3] == observed[index:index + 3]:
                continue
            count += 1
            left, top = min(left, x), min(top, y)
            right, bottom = max(right, x + 1), max(bottom, y + 1)
            tiles[y * rows // height] |= 1 << (x * columns // width)
    return {"changed_pixels": count, "bounds": [left, top, right - left, bottom - top], "tiles": tiles}


def simulator_differences(expected, result, samples):
    """Only locate pixels after authenticating both full RGB buffers against their own digest."""
    if not isinstance(samples, dict):
        return {}
    viewport = result["observation"]["viewport"]
    if viewport != expected["viewport"] or any(
            result["observation"][key] != expected[key] for key in ("framework", "scenario")):
        return {}
    width, height = viewport
    size = width * height * 3
    differences = {}
    for key, reference_sha in expected.get("reference_frames", {}).items():
        observed_sha = result["frames"][key]
        pair = samples.get(key)
        if observed_sha == reference_sha or not isinstance(pair, dict) or pair.keys() != {"reference", "observed"}:
            continue
        reference = _verified_sample(pair["reference"], size, reference_sha)
        observed = _verified_sample(pair["observed"], size, observed_sha)
        if reference is not None and observed is not None:
            differences[key] = _pixel_difference(reference, observed, width, height)
    return differences


def _difference_samples(paths, work_frames, size):
    samples = {}
    for phase, name in paths.items():
        observed = work_frames[phase]
        try:
            reference = _bounded_file(Path(name), size, exact=True)
        except (OSError, ValueError):
            continue
        if reference == observed:
            continue
        pair = {key: b64encode(zlib.compress(data, 1)).decode("ascii")
                for key, data in (("reference", reference), ("observed", observed))}
        if all(len(value) <= _MAX_ENCODED_SAMPLE for value in pair.values()):
            samples[phase + "_sha256"] = pair
    return samples


def _bounded_file(path, limit, exact=False):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
        raise ValueError("Invalid simulator output file")
    with path.open("rb") as file:
        opened = os.fstat(file.fileno())
        if not os.path.samestat(before, opened):
            raise ValueError("Simulator output changed while opening")
        raw = file.read(limit + 1)
    if len(raw) > limit or exact and len(raw) != limit:
        raise ValueError("Invalid simulator output size")
    return raw


def _hash_file(path):
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Choose an ordinary absolute local simulator file")
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _configuration(job):
    if not isinstance(job, dict) or job.keys() - {"reference_rgb"} != {
            "framework", "viewport", "argv", "files_sha256", "timeout_seconds"}:
        raise ValueError("Invalid simulator registry entry")
    argv, files, limit = job["argv"], job["files_sha256"], job["timeout_seconds"]
    if (job["framework"] not in _FRAMEWORKS or not _viewport(job["viewport"]) or type(limit) is not int
            or not 1 <= limit <= 12 or not isinstance(argv, list) or not 1 <= len(argv) <= 16
            or not all(isinstance(arg, str) and 0 < len(arg) <= 1024 and arg.isprintable() for arg in argv)
            or not isinstance(files, dict) or not 1 <= len(files) <= 16 or argv[0] not in files):
        raise ValueError("Invalid simulator registry values")
    references = job.get("reference_rgb", {})
    if (not isinstance(references, dict) or references.keys() - {"before", "after"}
            or not all(isinstance(path, str) and path in files for path in references.values())):
        raise ValueError("Simulator references must be pinned local RGB888 files")
    for arg in argv:
        path = Path(arg)
        if path.is_absolute() and path.is_file() and arg not in files:
            raise ValueError("Absolute input files must be pinned")
    for path, digest in files.items():
        if not isinstance(digest, str) or not _SHA.fullmatch(digest) or _hash_file(Path(path)) != digest:
            raise ValueError("Pinned simulator file changed")
    return argv, limit


def run_simulation(registry, scenario, *, include_samples=False):
    if not _scenario(scenario) or scenario not in registry:
        raise ValueError("Unknown simulator scenario")
    job = registry[scenario]
    argv, limit = _configuration(job)
    with tempfile.TemporaryDirectory(prefix="cirven-hmi-") as directory:
        work = Path(directory)
        env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if name in os.environ}
        env.update({name: directory for name in ("HOME", "USERPROFILE", "TMP", "TEMP", "TMPDIR", "XDG_RUNTIME_DIR")})
        env.update(QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1")
        subprocess.run(argv, cwd=work, env=env, timeout=limit, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # A child cannot produce a passing result after replacing a pinned input.
        _configuration(job)
        states = _parse(_bounded_file(work / "result.json", _MAX_JSON))
        if (not isinstance(states, dict) or states.keys() != {"before", "after"}
                or not _states(states["before"], states["after"])):
            raise ValueError("Simulator must return matching before/after state fields")
        width, height = job["viewport"]
        frames = [_bounded_file(work / name, width * height * 3, exact=True)
                  for name in ("before.rgb", "after.rgb")]
        observation = {"environment": "simulator", "framework": job["framework"], "scenario": scenario,
                       "viewport": job["viewport"], **states, "frame_changed": frames[0] != frames[1]}
        result = {"observation": observation, "frames": {
            "before_sha256": hashlib.sha256(frames[0]).hexdigest(), "after_sha256": hashlib.sha256(frames[1]).hexdigest()}}
        if include_samples and job.get("reference_rgb"):
            samples = _difference_samples(job["reference_rgb"], dict(zip(("before", "after"), frames)), width * height * 3)
            if samples:
                result["frame_samples"] = samples
        return result


def main():
    import argparse
    from mcp.server import MCPServer
    from mcp.types import CallToolResult

    parser = argparse.ArgumentParser(description="Serve project-owned HMI simulator scenarios over MCP stdio")
    parser.add_argument("registry", type=Path)
    registry = _parse(_bounded_file(parser.parse_args().registry, _MAX_JSON))
    if not isinstance(registry, dict) or not 1 <= len(registry) <= 32 or not all(map(_scenario, registry)):
        raise ValueError("Simulator registry requires bounded scenario identifiers")

    server = MCPServer("cirven-hmi")

    @server.tool()
    def cirven_hmi_simulate(scenario: str) -> CallToolResult:
        """Run one registered simulator scenario and return its state and frame evidence."""
        try:
            return CallToolResult(content=[], structured_content=run_simulation(registry, scenario, include_samples=True))
        except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
            raise ValueError("模拟器未返回完整证据，请检查已登记的场景和运行环境。") from None

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
