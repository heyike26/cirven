"""Exact approved boundaries and local measurements for workflow measurements."""
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import operator
import re
import unicodedata

_CLAUSE_LITERAL = r'(?<!`)``[^`]*``(?!`)|(?<!`)`[^`]*`(?!`)|“[^“”]*”|「[^「」]*」|"[^"\n]*"|'
_COORDINATION_LITERAL = _CLAUSE_LITERAL + r"『[^『』]*』|‘[^‘’]*’|(?<![A-Za-z0-9])'[^'\n]*'(?![A-Za-z0-9])|"


_LIMIT_FORMS = {
    "<=": ("<=", "≤", "不得超过", "不能超过", "不超过", "不大于", "小于或等于", "小于等于", "至多",
           "at most", "no more than", "no greater than", "not greater than"),
    ">=": (">=", "≥", "不得低于", "不能低于", "不低于", "不小于", "大于或等于", "大于等于", "至少",
           "at least", "no less than", "not less than"),
    "<": ("<", "小于", "低于", "less than"),
    ">": (">", "大于", "高于", "greater than"),
}
_LIMIT_OPERATORS = {form:comparison for comparison, forms in _LIMIT_FORMS.items() for form in forms}
_LIMIT_UNITS = {
    "μs": ("s", "0.000001"), "us": ("s", "0.000001"), "微秒": ("s", "0.000001"),
    "ms": ("s", "0.001"), "毫秒": ("s", "0.001"),
    "s": ("s", "1"), "秒": ("s", "1"), "seconds": ("s", "1"), "second": ("s", "1"),
    "min": ("s", "60"), "分钟": ("s", "60"), "minutes": ("s", "60"), "minute": ("s", "60"),
    "h": ("s", "3600"), "小时": ("s", "3600"), "hours": ("s", "3600"), "hour": ("s", "3600"),
    "%": ("%", "1"), "percent": ("%", "1"),
}
RULE_UNITS = ("s", "ms", "us", "min", "h", "%")
# Canonical symbols distinguish SI prefix case. Temperatures use separate scales
# until an action can explicitly distinguish temperature from temperature change.
_ENGINEERING_PREFIXES = {
    "n":"0.000000001", "u":"0.000001", "m":"0.001", "":"1",
    "k":"1000", "M":"1000000", "G":"1000000000",
}
_ENGINEERING_BASES = ("V","A","Hz","W","Ω","Pa")
_ENGINEERING_CANONICAL = {
    prefix+symbol:(symbol,scale)
    for symbol in _ENGINEERING_BASES for prefix,scale in _ENGINEERING_PREFIXES.items()
}
_ENGINEERING_CANONICAL.update({"°C":("°C","1"),"K":("K","1")})
ENGINEERING_RULE_UNITS = RULE_UNITS + tuple(_ENGINEERING_CANONICAL)
_ENGINEERING_ALIASES = {
    "伏":"V", "伏特":"V", "毫伏":"mV", "微伏":"uV", "千伏":"kV",
    "安培":"A", "毫安":"mA", "毫安培":"mA", "微安":"uA", "微安培":"uA",
    "赫兹":"Hz", "千赫兹":"kHz", "兆赫兹":"MHz", "吉赫兹":"GHz",
    "瓦":"W", "瓦特":"W", "毫瓦":"mW", "千瓦":"kW",
    "欧姆":"Ω", "千欧":"kΩ", "千欧姆":"kΩ", "兆欧姆":"MΩ",
    "帕":"Pa", "帕斯卡":"Pa", "千帕":"kPa", "兆帕":"MPa",
    "摄氏度":"°C", "摄氏":"°C", "Cel":"°C", "开尔文":"K",
    **{"μ"+symbol:"u"+symbol for symbol in _ENGINEERING_BASES},
}
_ENGINEERING_SYMBOLS = _ENGINEERING_CANONICAL | {
    label:_ENGINEERING_CANONICAL[symbol] for label,symbol in _ENGINEERING_ALIASES.items()
}
_ENGINEERING_CASE_KEYS = {symbol.casefold() for symbol in _ENGINEERING_SYMBOLS}
_ENGINEERING_LABELS = {
    "volt":"V","volts":"V","ampere":"A","amperes":"A","hertz":"Hz","watt":"W","watts":"W",
    "ohm":"Ω","ohms":"Ω","pascal":"Pa","pascals":"Pa","kelvin":"K","degrees Celsius":"°C",
}
_ENGINEERING_WORDS = {label.lower():_ENGINEERING_CANONICAL[symbol] for label,symbol in _ENGINEERING_LABELS.items()}

BOUND_NUMBER = r"[+-]?(?:[0-9]{1,12}(?:\.[0-9]{1,12})?|\.[0-9]{1,12})"
_READING_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[Ee][+-]?[0-9]{1,7})?")


def _limit_form_pattern(form):
    literal = re.escape(form).replace(r"\ ", r"[ \t]+")
    return r"(?<![A-Za-z])" + literal if form.isascii() and form[0].isalpha() else literal


_LIMIT_OPERATOR_PATTERN = "|".join(map(_limit_form_pattern, sorted(_LIMIT_OPERATORS, key=len, reverse=True)))
_LIMIT_UNIT_PATTERN = "|".join(map(re.escape, sorted(_LIMIT_UNITS, key=len, reverse=True)))
_QUANTITY_PATTERN = rf"(?P<number>{BOUND_NUMBER})[ \t]*(?P<unit>{_LIMIT_UNIT_PATTERN})"
_LIMIT_TOKEN = re.compile(
    _COORDINATION_LITERAL + rf"(?P<expression>(?P<operator>{_LIMIT_OPERATOR_PATTERN})[ \t]*"
    + _QUANTITY_PATTERN + r"(?![A-Za-z0-9μ])(?!(?:[ \t]*[/*+\-]|每)))", re.IGNORECASE,
)
_MEASUREMENT = re.compile(r"(?:(?:实测(?:值)?|measured)[ \t]*:[ \t]*)?"+_QUANTITY_PATTERN,re.IGNORECASE)
_ENGINEERING_UNIT_PATTERN = "|".join(
    map(re.escape,sorted(_LIMIT_UNITS.keys()|_ENGINEERING_SYMBOLS.keys()|_ENGINEERING_WORDS.keys(),
                         key=lambda unit:(-len(unit),unit))))
_ENGINEERING_QUANTITY = rf"(?P<number>{BOUND_NUMBER})[ \t]*(?P<unit>{_ENGINEERING_UNIT_PATTERN})"
_ENGINEERING_LIMIT_TOKEN = re.compile(
    _COORDINATION_LITERAL + rf"(?P<expression>(?P<operator>{_LIMIT_OPERATOR_PATTERN})[ \t]*"
    + _ENGINEERING_QUANTITY + r"(?![A-Za-z0-9μΩ°])(?!(?:[ \t]*[/*·×^+−-]|每)))",re.IGNORECASE,
)
_ENGINEERING_MEASUREMENT = re.compile(
    r"(?:(?:实测(?:值)?|measured)[ \t]*:[ \t]*)?"+_ENGINEERING_QUANTITY,re.IGNORECASE)
_INTERVAL_SEPARATOR = r"至|到|~|〜|–|(?<![A-Za-z])to(?![A-Za-z])"
_INTERVAL_LEFT = r"(?<![A-Za-z0-9.\-+])"
_INTERVAL_RIGHT = r"(?![A-Za-z0-9μΩ°])(?!(?:[ \t]*[/*·×^+±~〜–-]|每))"
_INTERVAL_TOKEN = re.compile(
    _COORDINATION_LITERAL + _INTERVAL_LEFT
    + rf"(?P<interval>(?P<left>{BOUND_NUMBER})(?:[ \t]*(?P<left_unit>{_ENGINEERING_UNIT_PATTERN}))?"
    + rf"[ \t]*(?P<join>{_INTERVAL_SEPARATOR}|±)[ \t]*(?P<right>{BOUND_NUMBER})[ \t]*"
    + rf"(?P<right_unit>{_ENGINEERING_UNIT_PATTERN}){_INTERVAL_RIGHT})|"
    + _INTERVAL_LEFT
    + rf"(?P<grouped>\([ \t]*(?P<start>{BOUND_NUMBER})[ \t]*(?P<separator>{_INTERVAL_SEPARATOR}|±)[ \t]*"
    + rf"(?P<end>{BOUND_NUMBER})[ \t]*\)[ \t]*(?P<shared>{_ENGINEERING_UNIT_PATTERN}){_INTERVAL_RIGHT})",
    re.IGNORECASE,
)
_COMPARE = {"<=":operator.le,"<":operator.lt,">=":operator.ge,">":operator.gt}


def _normalize(text):
    return unicodedata.normalize("NFKC", text).replace("−", "-")


def _unit_definition(unit, *, engineering):
    if engineering:
        if definition := _ENGINEERING_SYMBOLS.get(unit):
            return definition
        if definition := _ENGINEERING_WORDS.get(unit.lower()):
            return definition
    return _LIMIT_UNITS.get(unit.lower())


def _reading(value, unit):
    if (not isinstance(value,str) or len(value)>320 or not _READING_NUMBER.fullmatch(value) or
            not isinstance(unit,str) or len(unit)>16):
        return None
    definition = _unit_definition(_normalize(unit), engineering=True)
    if definition is None:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if number.is_zero():
        number = Decimal(0)
    if not -308<=number.adjusted()<=308:
        return None
    dimension, scale = definition
    return Fraction(number) * Fraction(scale), dimension


def numeric_rule_key(rule):
    if (rule.get("kind") != "numeric_bound" or rule.get("unit") not in ENGINEERING_RULE_UNITS or
            not isinstance(rule.get("comparison"), str) or rule["comparison"] not in _COMPARE or
            not isinstance(rule.get("bound"), str) or len(rule["bound"])>26 or
            not re.fullmatch(BOUND_NUMBER,rule["bound"])):
        return None
    return rule["comparison"], *_reading(rule["bound"],rule["unit"])


def valid_numeric_reading(value):
    return isinstance(value,dict) and set(value)=={"value","unit"} and _reading(value["value"],value["unit"]) is not None


def passes_numeric_rule(rule, measurement):
    reading = _reading(measurement["value"],measurement["unit"])
    comparison, boundary, dimension = numeric_rule_key(rule)
    return reading is not None and reading[1]==dimension and _COMPARE[comparison](reading[0],boundary)


def unclear_engineering_units(text):
    return tuple(dict.fromkeys(match["unit"] for match in _ENGINEERING_LIMIT_TOKEN.finditer(_normalize(text))
                 if match["expression"] is not None and match["unit"].casefold() in _ENGINEERING_CASE_KEYS
                 and _unit_definition(match["unit"],engineering=True) is None))


def numeric_limits(text, *, engineering=False):
    found = {}
    token = _ENGINEERING_LIMIT_TOKEN if engineering else _LIMIT_TOKEN
    for match in token.finditer(_normalize(text)):
        if match["expression"] is None:
            continue
        form = " ".join(match["operator"].lower().split())
        unit_definition = _unit_definition(match["unit"],engineering=engineering)
        if form not in _LIMIT_OPERATORS or unit_definition is None:
            continue
        unit, scale = unit_definition
        identity = (_LIMIT_OPERATORS[form], Fraction(match["number"]) * Fraction(scale), unit)
        found.setdefault(identity, match["expression"])
    return found


def _closed_interval(left, right, separator):
    if left is None or right is None:
        return None
    start, dimension = left
    end, right_dimension = right
    if separator == "±":
        if end < 0:
            return None
        if right_dimension == "%" and dimension != "%":
            if dimension in ("K", "°C"):
                return None
            end = abs(start) * end / 100
        elif dimension != right_dimension:
            return None
        start, end = start - end, start + end
    elif dimension != right_dimension or start > end:
        return None
    return (">=",start,dimension), ("<=",end,dimension)


def numeric_intervals(text):
    """Read explicit closed intervals, retaining invalid expressions for clarification."""
    intervals, invalid = {}, []
    for match in _INTERVAL_TOKEN.finditer(_normalize(text)):
        if expression := match["interval"]:
            left = _reading(match["left"], match["left_unit"] or match["right_unit"])
            right = _reading(match["right"], match["right_unit"])
            separator = match["join"]
            if separator == "±" and right and right[1] == "%" and (left is None or left[1] == "%"):
                invalid.append(expression)
                continue
        elif expression := match["grouped"]:
            left = _reading(match["start"], match["shared"])
            right = _reading(match["end"], match["shared"])
            separator = match["separator"]
        else:
            continue
        if bounds := _closed_interval(left, right, separator):
            intervals.setdefault(bounds, expression)
        else:
            invalid.append(expression)
    return intervals, invalid


def observed_measurement(bounds, observation):
    """Read one scalar from the first line while retaining subsequent notes verbatim."""
    lines = observation.splitlines() if isinstance(observation,str) else []
    engineering = any(dimension not in ("s","%") for _,_,dimension in bounds)
    pattern = _ENGINEERING_MEASUREMENT if engineering else _MEASUREMENT
    match = pattern.fullmatch(_normalize(lines[0]).strip()) if lines else None
    unit = match["unit"] if match else ""
    if not engineering:
        unit = unit.lower()
    definition = _unit_definition(unit,engineering=engineering)
    if definition is None:
        raise ValueError("请在实测观察首行填写一个数值及单位，例如 198 ms 或 3300 mV。可在下一行补充说明。")
    dimension, scale = definition
    if any(expected != dimension for _,_,expected in bounds):
        raise ValueError("实测单位与已审核的数值判据不属于同一量纲或温标。")
    value = Fraction(match["number"]) * Fraction(scale)
    passed = all(_COMPARE[comparison](value,bound) for comparison,bound,_ in bounds)
    return {"value":match["number"],"unit":unit}, "passed" if passed else "failed"
