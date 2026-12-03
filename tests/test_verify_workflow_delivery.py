from hashlib import sha256
from io import BytesIO
import json
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from scripts import verify_workflow_delivery as verifier


def archive(entries, *, comment=b""):
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as bundle:
        for path, value in entries:
            bundle.writestr(path, value)
        bundle.comment = comment
    return output.getvalue()


def file(path, raw, **extra):
    return {"path":path,"sha256":sha256(raw).hexdigest(),"bytes":len(raw),**extra}


def receipt_bytes(files):
    return json.dumps({"schema":verifier.SCHEMA,"run_id":"run","delivery_approval_sha256":"a"*64,
                       "files":files}, sort_keys=True).encode()


@pytest.fixture
def delivery(tmp_path):
    source = b"test-output"
    nested = archive([("docs/", b""), ("docs/结果.txt", source)])
    files = [file("产物.zip", nested, members=[file("docs/结果.txt", source)]), file("notes.txt", b"first")]
    raw = receipt_bytes(files)
    detached = tmp_path/"可信凭证.json"
    detached.write_bytes(raw)
    return detached, [("receipt.json", raw), ("files/产物.zip", nested), ("files/notes.txt", b"first")]


def test_verifies_detached_receipt_and_real_nested_members(tmp_path, delivery):
    receipt, entries = delivery
    bundle = tmp_path/"结果.zip"
    original = archive(entries)
    bundle.write_bytes(original)
    actual = verifier.verify(bundle, receipt, archive_sha256=sha256(original).hexdigest().upper())
    assert actual["status"] == "EXACT_ARCHIVE_MATCH"
    assert (actual["payload_files"],actual["nested_files"]) == (2,1)
    assert actual["receipt_sha256"] == sha256(receipt.read_bytes()).hexdigest()
    bundle.write_bytes(archive(entries, comment=b"different ZIP metadata"))
    assert verifier.verify(bundle, receipt)["status"] == "RECEIPT_AND_FILES_MATCH"
    with pytest.raises(verifier.VerificationError, match="ARCHIVE_MISMATCH"):
        verifier.verify(bundle, receipt, archive_sha256=sha256(original).hexdigest())


@pytest.mark.parametrize(("change","code","location"), [
    ("changed", "FILE_CONTENT_MISMATCH", "files/notes.txt"),
    ("missing", "MISSING_FILE", "files/notes.txt"),
    ("extra", "UNLISTED_FILE", "files/undocumented.txt"),
    ("casefold", "UNSAFE_OR_DUPLICATE_MEMBER", "files/NOTES.TXT"),
    ("rewritten", "RECEIPT_MISMATCH", "receipt.json"),
])
def test_rejects_inconsistent_bundle_against_original_receipt(tmp_path, delivery, change, code, location):
    receipt, entries = delivery
    if change == "changed":
        entries[-1] = ("files/notes.txt", b"other")
    elif change == "missing":
        entries.pop()
    elif change in ("extra","casefold"):
        entries.append((location, b"extra"))
    else:
        revised = json.loads(receipt.read_bytes())
        revised["files"][-1] = file("notes.txt", b"other")
        entries[0] = ("receipt.json", receipt_bytes(revised["files"]))
        entries[-1] = ("files/notes.txt", b"other")
    bundle = tmp_path/"result.zip"
    bundle.write_bytes(archive(entries))
    with pytest.raises(verifier.VerificationError) as error:
        verifier.verify(bundle, receipt)
    assert (error.value.code,error.value.location) == (code,location)


def test_rejects_a_nested_list_inconsistent_with_its_trusted_parent(tmp_path):
    nested = archive([("panel.bin", b"new")])
    raw = receipt_bytes([file("hmi.zip", nested, members=[file("panel.bin", b"old")])])
    receipt, bundle = tmp_path/"receipt.json", tmp_path/"result.zip"
    receipt.write_bytes(raw)
    bundle.write_bytes(archive([("receipt.json",raw),("files/hmi.zip",nested)]))
    with pytest.raises(verifier.VerificationError) as error:
        verifier.verify(bundle, receipt)
    assert (error.value.code,error.value.location) == ("FILE_CONTENT_MISMATCH","files/hmi.zip!/panel.bin")


def test_legacy_unlisted_nested_inventory_still_hashes_the_container(tmp_path):
    raw_container = archive([("panel.bin", b"evidence")])
    raw = receipt_bytes([file("legacy.zip", raw_container)])
    receipt, bundle = tmp_path/"receipt.json", tmp_path/"result.zip"
    receipt.write_bytes(raw)
    bundle.write_bytes(archive([("receipt.json",raw),("files/legacy.zip",raw_container)]))
    assert verifier.verify(bundle,receipt)["nested_files"] == 0
