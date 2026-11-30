"""Bounded assertions over actual JSON bytes collected from a running test."""

from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re

if __package__:
    from packages.dynamic_workflow.stage_numeric_limits import numeric_rule_key, passes_numeric_rule, valid_numeric_reading
else:
    from stage_numeric_limits import numeric_rule_key, passes_numeric_rule, valid_numeric_reading

MAX_JSON_FILE = 1024**2
MAX_CHECKS = 16
MAX_POINTER = 256
JSON_TYPES = {"null","boolean","integer","number","string","array","object"}
RULE_KINDS = {"equals","range","type","during_run","numeric_bound"}
RULE_STATES = {"passed","missing","mismatch"}
TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", re.ASCII)
HEX = re.compile(r"[a-f0-9]{64}", re.ASCII)


def rule_identity(rule):
    canonical = json.dumps(rule,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)
    return sha256(canonical.encode()).hexdigest()


def valid_digest(value):
    return isinstance(value,str) and bool(HEX.fullmatch(value))


def valid_pointer(pointer):
    return (isinstance(pointer,str) and len(pointer)<=MAX_POINTER
            and (not pointer or pointer.startswith("/"))
            and not re.search(r"~(?![01])|[\x00-\x1f\x7f]",pointer)
            and not any(0xD800<=ord(char)<=0xDFFF for char in pointer))


def _number(value):
    if type(value) not in (int,float,Decimal):
        return None
    value = Decimal(str(value))
    if value.is_finite() and (value.is_zero() or -308<=value.adjusted()<=308):
        return value
    return None


def _number_from_json(text):
    if len(text)>320:
        raise ValueError("Oversize JSON number")
    number = _number(Decimal(text))
    if number is None:
        raise ValueError("Non-finite or out-of-range JSON number")
    return number


def _value_type(value):
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if isinstance(value,str):
        return "string"
    if isinstance(value,list):
        return "array"
    if isinstance(value,dict):
        return "object"
    if (number := _number(value)) is not None:
        return "integer" if number==number.to_integral_value() else "number"
    raise ValueError("Invalid JSON value")


def _equal(left,right):
    if (number := _number(left)) is not None:
        return number==_number(right)
    return type(left) is type(right) and left==right


def valid_rules(rules):
    if not isinstance(rules,list) or not 1<=len(rules)<=MAX_CHECKS:
        return False
    seen = set()
    for rule in rules:
        if not isinstance(rule,dict) or not valid_pointer(rule.get("pointer")):
            return False
        kind = rule.get("kind")
        if not isinstance(kind,str) or kind not in RULE_KINDS:
            return False
        expected_fields = {
            "equals":{"value"}, "range":{"min","max"}, "type":{"type"}, "during_run":set(),
            "numeric_bound":{"comparison","bound","unit"},
        }[kind]
        identity = (rule["pointer"],kind)
        if kind=="numeric_bound":
            if not (boundary := numeric_rule_key(rule)):
                return False
            identity += (boundary[0][0],)
        if set(rule)!={"pointer","kind"}|expected_fields or identity in seen:
            return False
        seen.add(identity)
        if kind=="equals":
            value = rule["value"]
            if isinstance(value,str):
                if len(value)>1024 or any(0xD800<=ord(char)<=0xDFFF for char in value):
                    return False
            elif value is not None and type(value) is not bool and _number(value) is None:
                return False
        elif kind=="range":
            low,high = _number(rule["min"]),_number(rule["max"])
            if low is None or high is None or low>high:
                return False
        elif kind=="type" and (not isinstance(rule["type"],str) or rule["type"] not in JSON_TYPES):
            return False
    return True


def distinct_rules(normal, control):
    """Only count constraints whose matching sets cannot overlap."""
    if control is None:
        return True
    opposing = {(rule["pointer"],rule["kind"]):rule for rule in control}
    for rule in normal:
        kind = rule["kind"]
        if kind=="numeric_bound":
            if any(other["pointer"]==rule["pointer"] and other["kind"]==kind and _disjoint_bounds(rule,other)
                   for other in control):
                return True
            continue
        other = opposing.get((rule["pointer"],kind))
        if other is None:
            continue
        if kind=="equals" and not _equal(rule["value"],other["value"]):
            return True
        if kind=="range" and (rule["max"]<other["min"] or other["max"]<rule["min"]):
            return True
        if kind=="type" and rule["type"]!=other["type"] and {rule["type"],other["type"]}!={"integer","number"}:
            return True
    return False


def _disjoint_bounds(first, second):
    a, b = numeric_rule_key(first), numeric_rule_key(second)
    if not a or not b or a[2]!=b[2] or a[0][0]==b[0][0]:
        return False
    upper, lower = (a,b) if a[0][0]=="<" else (b,a)
    return upper[1]<lower[1] or upper[1]==lower[1] and (upper[0]=="<" or lower[0]==">")


def _object_pairs(pairs):
    result = dict(pairs)
    if len(result)!=len(pairs):
        raise ValueError("Duplicate JSON member")
    return result


def _ensure_unicode(document):
    if isinstance(document,dict):
        for key,value in document.items():
            _ensure_unicode(key)
            _ensure_unicode(value)
    elif isinstance(document,list):
        for value in document:
            _ensure_unicode(value)
    elif isinstance(document,str) and re.search(r"[\ud800-\udfff]",document):
        raise ValueError("Unpaired surrogate in JSON")


def _resolve(document, pointer):
    if pointer:
        for raw in pointer[1:].split("/"):
            token = raw.replace("~1","/").replace("~0","~")
            if isinstance(document,dict):
                document = document[token]
            elif isinstance(document,list) and re.fullmatch("0|[1-9][0-9]*",token):
                document = document[int(token)]
            else:
                raise KeyError(token)
    return document


def _during_run(value, started, finished):
    match = TIMESTAMP.fullmatch(value) if isinstance(value,str) and len(value)<=32 else None
    if not match or started>finished:
        return False
    try:
        observed = datetime.fromisoformat(value.replace("Z","+00:00"))
    except ValueError:
        return False
    precision = len(match.group(1))-1 if match.group(1) else 0
    resolution = 10**(6-precision)
    lower = started.replace(microsecond=started.microsecond//resolution*resolution)
    return lower<=observed<=finished


def _rule_matches(rule, value, started, finished):
    kind = rule["kind"]
    if kind=="equals":
        return _equal(value,rule["value"])
    if kind=="type":
        observed = _value_type(value)
        return observed==rule["type"] or (rule["type"]=="number" and observed=="integer")
    if kind=="range":
        actual = _number(value)
        return actual is not None and _number(rule["min"])<=actual<=_number(rule["max"])
    return _during_run(value,started,finished)


def _measurement(value):
    if not isinstance(value,dict) or set(value)!={"value","unit"}:
        return None
    actual = _number(value["value"])
    if actual is None:
        return None
    recorded = {"value":"0" if actual.is_zero() else str(actual),"unit":value["unit"]}
    return recorded if valid_numeric_reading(recorded) else None


def _threshold(rule):
    return {field:rule[field] for field in ("comparison","bound","unit")}


def numeric_result(rule, reading, *, found):
    matched = reading is not None and passes_numeric_rule(rule,reading)
    return {"pointer":rule["pointer"],"kind":"numeric_bound","rule_sha256":rule_identity(rule),
            "result": ("passed" if matched else "mismatch") if found else "missing",
            "threshold":_threshold(rule),"measurement":reading if found else None}


def evaluate(raw, rules, started, finished):
    try:
        if not valid_rules(rules):
            raise ValueError("Invalid JSON rule")
        document = json.loads(raw.decode("utf-8"),object_pairs_hook=_object_pairs,
                              parse_int=_number_from_json,parse_float=_number_from_json,
                              parse_constant=_number_from_json)
        _ensure_unicode(document)
    except (ValueError,InvalidOperation,RecursionError):
        return {"json_issue":"invalid_json","json_checks":[]}
    results = []
    for rule in rules:
        result = {"pointer":rule["pointer"],"kind":rule["kind"],"rule_sha256":rule_identity(rule),"result":"missing"}
        try:
            value = _resolve(document,rule["pointer"])
        except (KeyError,IndexError):
            if rule["kind"]=="numeric_bound":
                result = numeric_result(rule,None,found=False)
        else:
            if rule["kind"]=="numeric_bound":
                result = numeric_result(rule,_measurement(value),found=True)
            else:
                matched = _rule_matches(rule,value,started,finished)
                result["result"] = "passed" if matched else "mismatch"
        results.append(result)
    return {"json_checks":results}


def valid_results(records):
    if not isinstance(records,list) or len(records)>MAX_CHECKS:
        return False
    for row in records:
        if not isinstance(row,dict):
            return False
        fields = {"pointer","kind","rule_sha256","result"}
        if row.get("kind")=="numeric_bound":
            fields.update(("measurement","threshold"))
            threshold = row.get("threshold")
            if (not isinstance(threshold,dict) or set(threshold)!={"comparison","bound","unit"}
                    or not numeric_rule_key({**threshold,"kind":"numeric_bound"})):
                return False
            if row.get("measurement") is not None:
                if row.get("result")=="missing" or not valid_numeric_reading(row["measurement"]):
                    return False
            elif row.get("result")=="passed":
                return False
        if (set(row)!=fields or not valid_pointer(row["pointer"]) or not isinstance(row["kind"],str)
                or row["kind"] not in RULE_KINDS or not isinstance(row["result"],str) or row["result"] not in RULE_STATES
                or not valid_digest(row["rule_sha256"])):
            return False
    return True


def results_match(rules, records):
    return valid_rules(rules) and valid_results(records) and len(records)==len(rules) and all(
        row["pointer"]==rule["pointer"] and row["kind"]==rule["kind"] and row["rule_sha256"]==rule_identity(rule)
        and row["result"]=="passed" and (rule["kind"]!="numeric_bound" or
            row["threshold"]==_threshold(rule) and passes_numeric_rule(rule,row["measurement"]))
        for rule,row in zip(rules,records))
