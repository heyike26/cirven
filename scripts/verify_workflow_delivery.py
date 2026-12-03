"""Verify a Cirven workflow delivery ZIP against a separately obtained receipt.

The verifier uses only the Python standard library. It reads archives in place
and does not extract or execute their contents.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
from struct import error as StructError
from tempfile import TemporaryFile
from unicodedata import normalize
from zipfile import BadZipFile, ZIP_BZIP2, ZIP_DEFLATED, ZIP_STORED, ZipFile
from zlib import error as DeflateError


SCHEMA = "cirven.workflow.delivery-receipt.v1"
CHUNK_BYTES = 1024**2
MAX_RECEIPT_BYTES = 64 * CHUNK_BYTES
# Match the release review's nested ZIP limits. Outer payload is streamed.
MAX_NESTED_BYTES = 256 * CHUNK_BYTES
MAX_NESTED_ENTRIES = 8192
MAX_NESTED_DEPTH = 8


class VerificationError(ValueError):
    def __init__(self, code, location=None):
        super().__init__(code)
        self.code = code
        self.location = location


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _path(name):
    if not isinstance(name, str):
        return False
    path = PurePosixPath(name)
    return (0 < len(name) <= 200 and str(path) == name and not path.is_absolute() and bool(path.parts)
            and not any(c in name for c in '\\:*?<>|"') and not any(ord(c) < 32 for c in name)
            and all(part not in (".", "..") and not PureWindowsPath(part).is_reserved()
                    and not part.endswith((".", " ")) for part in path.parts))


def _unique_json(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise VerificationError("DUPLICATE_RECEIPT_FIELD", "receipt.json")
    return result


def _invalid_number(_):
    raise VerificationError("INVALID_RECEIPT", "receipt.json")


def _receipt(raw):
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json, parse_constant=_invalid_number)
    except VerificationError:
        raise
    except (ValueError, RecursionError) as exc:
        raise VerificationError("INVALID_RECEIPT", "receipt.json") from exc
    if (not isinstance(value, dict) or value.get("schema") != SCHEMA or not _digest(value.get("delivery_approval_sha256"))
            or not isinstance(value.get("run_id"), str) or not value["run_id"] or not value.get("files")):
        raise VerificationError("INVALID_RECEIPT", "receipt.json")
    return value


def _inventory(archive, location, *, nested):
    entries, files, folders, seen = {}, set(), set(), set()
    for info in archive.infolist():
        directory = info.is_dir()
        name = info.filename.removesuffix("/") if directory else info.filename
        path = name.removeprefix("files/") if not nested and name.startswith("files/") else name
        key = PurePosixPath(normalize("NFC", name.casefold()))
        parents = set(key.parents)
        if (info.orig_filename != info.filename or not _path(path) or key in seen
                or parents & files or not directory and key in folders):
            raise VerificationError("UNSAFE_OR_DUPLICATE_MEMBER", location + name)
        mode = stat.S_IFMT(info.external_attr >> 16) if info.create_system == 3 else 0
        if (mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                or info.flag_bits & 1 or not directory and info.external_attr & 0x10):
            raise VerificationError("UNSUPPORTED_MEMBER", location + name)
        seen.add(key)
        folders.update(parents)
        if directory:
            if not nested or info.file_size or info.CRC:
                raise VerificationError("UNEXPECTED_DIRECTORY", location + name)
            folders.add(key)
        else:
            if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED, ZIP_BZIP2):
                raise VerificationError("UNSUPPORTED_COMPRESSION", location + name)
            files.add(key)
            entries[name] = info
    return entries


def _declared(rows, prefix, location):
    if not isinstance(rows, list):
        raise VerificationError("INVALID_FILE_LIST", location)
    files = {}
    for row in rows:
        if (not isinstance(row, dict) or not _path(row.get("path")) or not _digest(row.get("sha256"))
                or type(row.get("bytes")) is not int or row["bytes"] < 0):
            raise VerificationError("INVALID_FILE_DECLARATION", location)
        name = prefix + row["path"]
        if name in files or ("members" in row and not row["path"].casefold().endswith(".zip")):
            raise VerificationError("INVALID_FILE_DECLARATION", location + name)
        files[name] = row
    return files


def _stream_hash(source, sink=None):
    checksum, size = sha256(), 0
    for block in iter(lambda: source.read(CHUNK_BYTES), b""):
        checksum.update(block)
        size += len(block)
        if sink is not None:
            sink.write(block)
    return checksum.hexdigest(), size


class _Verifier:
    def __init__(self):
        self.entries = MAX_NESTED_ENTRIES
        self.expanded = MAX_NESTED_BYTES
        self.top_files = 0
        self.nested_files = 0

    def verify_files(self, archive, entries, expected, location="", depth=0):
        if missing := expected.keys() - entries.keys():
            raise VerificationError("MISSING_FILE", location + min(missing))
        if extra := entries.keys() - expected.keys():
            raise VerificationError("UNLISTED_FILE", location + min(extra))
        for name, row in expected.items():
            member = location + name
            info = entries[name]
            if info.file_size != row["bytes"]:
                raise VerificationError("FILE_SIZE_MISMATCH", member)
            if depth:
                self.expanded -= info.file_size
                if self.expanded < 0:
                    raise VerificationError("NESTED_ZIP_SIZE_LIMIT", member)
                self.nested_files += 1
            else:
                self.top_files += 1
            try:
                with archive.open(info) as source:
                    if "members" in row:
                        with TemporaryFile() as nested:
                            self._verify_content(source, row, member, nested)
                            self.verify_nested(nested, row["members"], member, depth + 1)
                    else:
                        self._verify_content(source, row, member)
            except (BadZipFile, RuntimeError, NotImplementedError, EOFError, DeflateError, OSError, UnicodeError, StructError) as exc:
                raise VerificationError("UNREADABLE_MEMBER", member) from exc

    @staticmethod
    def _verify_content(source, row, member, sink=None):
        digest, size = _stream_hash(source, sink)
        if size != row["bytes"] or digest != row["sha256"]:
            raise VerificationError("FILE_CONTENT_MISMATCH", member)

    def verify_nested(self, handle, rows, member, depth):
        if depth > MAX_NESTED_DEPTH:
            raise VerificationError("NESTED_ZIP_DEPTH_LIMIT", member)
        with ZipFile(handle) as archive:
            self.entries -= len(archive.infolist())
            if self.entries < 0:
                raise VerificationError("NESTED_ZIP_MEMBER_LIMIT", member)
            location = member + "!/"
            entries = _inventory(archive, location, nested=True)
            self.verify_files(archive, entries, _declared(rows, "", location), location, depth)


def _open_file(path):
    if not path.is_file():
        raise VerificationError("INPUT_FILE_UNAVAILABLE", str(path))
    return path.open("rb")


def verify(bundle, receipt, *, archive_sha256=None):
    if archive_sha256 is not None:
        if not isinstance(archive_sha256, str) or not _digest(archive_sha256.lower()):
            raise VerificationError("INVALID_ARCHIVE_SHA256")
        archive_sha256 = archive_sha256.lower()
    with _open_file(receipt) as reference:
        raw = reference.read(MAX_RECEIPT_BYTES + 1)
    if len(raw) > MAX_RECEIPT_BYTES:
        raise VerificationError("RECEIPT_SIZE_LIMIT", str(receipt))
    approved = _receipt(raw)
    expected = _declared(approved["files"], "files/", "receipt.json")
    verifier = _Verifier()
    with _open_file(bundle) as handle:
        before = os.fstat(handle.fileno())
        with ZipFile(handle) as archive:
            entries = _inventory(archive, "", nested=False)
            embedded = entries.pop("receipt.json", None)
            if embedded is None or embedded.file_size != len(raw) or archive.read(embedded) != raw:
                raise VerificationError("RECEIPT_MISMATCH", "receipt.json")
            verifier.verify_files(archive, entries, expected)
        if archive_sha256 is not None:
            handle.seek(0)
            if _stream_hash(handle)[0] != archive_sha256:
                raise VerificationError("ARCHIVE_MISMATCH", str(bundle))
        after = os.fstat(handle.fileno())
        if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
            raise VerificationError("INPUT_CHANGED", str(bundle))
    return {"status":"EXACT_ARCHIVE_MATCH" if archive_sha256 else "RECEIPT_AND_FILES_MATCH",
            "run_id":approved["run_id"],"delivery_approval_sha256":approved["delivery_approval_sha256"],
            "receipt_sha256":sha256(raw).hexdigest(),"payload_files":verifier.top_files,
            "nested_files":verifier.nested_files,"archive_sha256":archive_sha256}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("bundle", type=Path, help="Cirven delivery ZIP")
    parser.add_argument("--receipt", type=Path, required=True, help="Trusted receipt JSON obtained separately")
    parser.add_argument("--archive-sha256", help="Optional trusted SHA-256 of the entire ZIP")
    args = parser.parse_args(argv)
    try:
        result = verify(args.bundle, args.receipt, archive_sha256=args.archive_sha256)
    except VerificationError as exc:
        print(json.dumps({"status":"REJECTED","reason":exc.code,"location":exc.location}))
        return 1
    except (OSError, BadZipFile, RuntimeError, NotImplementedError, EOFError, DeflateError, UnicodeError, StructError):
        print(json.dumps({"status":"REJECTED","reason":"UNREADABLE_INPUT_OR_ZIP"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
