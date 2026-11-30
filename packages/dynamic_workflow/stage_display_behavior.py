"""Recognize direct assertions about text displayed on a named page."""
from dataclasses import dataclass
import re
import unicodedata

from packages.dynamic_workflow.stage_browser_observation import METHOD
from packages.dynamic_workflow.stage_numeric_limits import _COORDINATION_LITERAL


_PAGES = {"状态":"status", "详情":"detail", "设置":"settings", "列表":"list",
          "登录":"login", "工作流":"workflow"}
_ZH_PAGE = rf"(?P<name>{'|'.join(_PAGES)})\s*页(?:面)?"
_ZH_TARGET = rf'[「“"]?{_ZH_PAGE}[」”"]?'
_EN_PAGE = rf"(?P<name>{'|'.join(_PAGES.values())})\s+(?:pages?|screens?)\b"
_ZH_ACTION = r"(?:(?:应当|必须|应该|应|须|需|可以|可|能)\s*)?(?P<negative>不得|不应|禁止|不能|不)?\s*(?:显示|展示|呈现)"
_EN_ACTION = r"(?:(?:shall|must|should|can|does|do)\s+)?(?:(?P<negative>not|never)\s+)?(?:shows?|displays?|presents?|renders?)\s+"
_SENTENCES = (
    (re.compile(rf"(?P<page>(?:在\s*)?{_ZH_TARGET}(?:\s*[上内中])?)\s*{_ZH_ACTION}\s*(?P<value>.+)"), _PAGES),
    (re.compile(rf"(?P<page>(?:the\s+)?{_EN_PAGE})\s+{_EN_ACTION}(?P<value>.+)", re.I), {}),
)
_ACTIONS = (re.compile(rf"{_ZH_ACTION}\s*(?P<value>.+)"), re.compile(rf"{_EN_ACTION}(?P<value>.+)", re.I))
_PAGE_MENTIONS = (re.compile(_ZH_PAGE), re.compile(rf"\b{_EN_PAGE}", re.I))
_OPEN_PAGE = re.compile(
    rf"(?:打开|进入|查看|观察|检查|核对)\s*{_ZH_TARGET}|"
    rf"\b(?:open|visit|navigate to|view|observe|inspect|check)\s+(?:the\s+)?{_EN_PAGE.replace('(?P<name>', '(?P<english>')}",
    re.I,
)
_LIST_PREFIX = re.compile(r"^(?:[-*+]\s+|\d+[.、)]\s*|[（(]\d+[）)]\s*)")
_OUTSIDE_QUOTATION = re.compile(r"[，,；;。！？!?]|\b(?:and|or|when|unless|if|otherwise)\b|以及|否则", re.I)
_QUOTES = {'"':'"', '“':'”', '「':'」', '『':'』', "'":"'", '‘':'’', '`':'`'}
_SINGLE_LITERAL = re.compile(_COORDINATION_LITERAL.rstrip("|"))
_BRACKETS = dict(zip("（([{【｛", "）)]}】｝"))
_DISPLAY_LINKS = re.compile(
    _COORDINATION_LITERAL
    + r"(?P<bracket>[（）()\[\]{}【】｛｝])|"
    + r'''(?P<unbalanced>[“”「」『』‘’"`]|(?<![A-Za-z0-9])')|'''
    + r"(?P<break>[，,]?[ \t]*(?:并且|并同时|同时|以及|并|且|和|\band(?:[ \t]+also)?\b|\bas[ \t]+well[ \t]+as\b)[ \t]*"
    + r"|[，,、；][ \t]*|;[ \t]+|(?<!e\.g)(?<!i\.e)\.[ \t]+(?=(?-i:[A-Z])))|"
    + r"(?P<choice>或者?|否则|\b(?:or|otherwise|else|when|if|unless|while)\b)",
    re.IGNORECASE,
)
_CONDITION_LEAD = re.compile(r"^(?:当|若|如果|仅在|\b(?:when|if|while|where|only when)\b)", re.I)
_OTHER_TRIGGER_LEAD = re.compile(r"^(?:除非|只有|\b(?:after|unless|only if|only after)\b)", re.I)
_ADDITIONAL_RESPONSE = re.compile(r"^(?:也|亦|also\b)\s*", re.I)
_TRIGGER_HEADS = (
    ("event", re.compile(r"^(?:when|if)\s+(?P<body>.+)$", re.I)),
    ("state", re.compile(r"^while\s+(?P<body>.+)$", re.I)),
    ("after", re.compile(r"^after\s+(?P<body>.+)$", re.I)),
    ("event", re.compile(r"^当(?P<body>.+?)时?$|^(?:如果|若)(?P<alternative>.+)$")),
    ("state", re.compile(r"^在(?P<body>.+?)期间$")),
    ("after", re.compile(r"^(?P<body>[\w .·/-]+?)(?:之后|后)$")),
)
_TRIGGER_SEPARATOR = re.compile(
    _COORDINATION_LITERAL + r"(?P<bracket>[（）()\[\]{}【】｛｝])|(?P<comma>[，,])|"
    + r'''(?P<unbalanced>[“”「」『』‘’"`]|(?<![A-Za-z0-9])')'''
)
_NESTED_TRIGGER = re.compile(
    _COORDINATION_LITERAL + r"(?P<scope>否则|除非|仅在|如果|[；;。]|\b(?:otherwise|unless|only if|only when|if|when)\b)",
    re.I,
)
_TRIGGER_SPACING = re.compile(_COORDINATION_LITERAL + r"(?P<space>[ \t]+)")
_BROWSER_TRANSITIONS = {
    "浏览器离线": "browser_offline", "浏览器恢复在线": "browser_online",
    "the browser goes offline": "browser_offline", "the browser comes back online": "browser_online",
}
_THEN = re.compile(r"^(?:则|then\b)\s*", re.I)
_SAVED_STATE = re.compile(
    r"(?:上次|上一次|最后一次)(?:保存|记录|保留)的(?:工作|运行)?状态|"
    r"(?:the )?(?:last|previously|most recently) saved (?:work |operating |runtime )?(?:state|status)", re.I)
_IGNORABLE = dict.fromkeys(map(ord, "\u00ad\u200b\u200c\u200d\u2060\ufeff"))


@dataclass(frozen=True)
class DisplayBehavior:
    page: str
    value: str
    visible: bool
    literal: bool


@dataclass(frozen=True)
class DisplayTrigger:
    phase: str
    situation: str


def _clean(text):
    return _LIST_PREFIX.sub("", text.strip().translate(_IGNORABLE)).rstrip(".。").strip()


def _value(text):
    normalized = " ".join(unicodedata.normalize("NFKC", text).split())
    if _SAVED_STATE.fullmatch(normalized):
        return "last_saved_state"
    return normalized.casefold()


def _matched_behavior(match, page):
    value = match["value"].strip()
    literal = len(value) > 2 and bool(_SINGLE_LITERAL.fullmatch(value))
    if literal:
        value = value[1:-1]
    elif _OUTSIDE_QUOTATION.search(value) or any(mark in value for mark in _QUOTES):
        return None
    return DisplayBehavior(page, value if literal else _value(value), not match["negative"], literal)


def _display_match(text):
    return next(((match,names) for pattern,names in _SENTENCES if (match := pattern.fullmatch(text))), (None,{}))


def display_behavior(text):
    sentence = _clean(text)
    match,names = _display_match(sentence)
    if match:
        name = match["name"].casefold()
        return _matched_behavior(match, names.get(name, name))


def _display_trigger(heading):
    for phase, pattern in _TRIGGER_HEADS:
        if match := pattern.fullmatch(heading):
            value = match["body"] or match.groupdict().get("alternative")
            if value and not any(token["scope"] for token in _NESTED_TRIGGER.finditer(value)):
                return DisplayTrigger(phase, _TRIGGER_SPACING.sub(
                    lambda token: " " if token["space"] else token[0], value.strip()))


def _condition_boundary(text):
    sentence = _LIST_PREFIX.sub("", text.strip()).rstrip(".。").strip()
    brackets = []
    for token in _TRIGGER_SEPARATOR.finditer(sentence):
        if token["unbalanced"]:
            return None
        if bracket := token["bracket"]:
            if bracket in _BRACKETS:
                brackets.append(_BRACKETS[bracket])
            elif not brackets or brackets.pop() != bracket:
                return None
        elif token["comma"] and not brackets:
            heading = sentence[:token.start()].strip()
            return heading, token[0], _THEN.sub("", sentence[token.end():].lstrip(), count=1)


def _triggered_body(text):
    if (parts := _condition_boundary(text)) and (trigger := _display_trigger(parts[0])):
        return trigger, *parts


def display_assertion(text):
    if scoped := _triggered_body(text):
        if behavior := display_behavior(scoped[3]):
            return scoped[0], behavior
        return None
    if behavior := display_behavior(text):
        return None, behavior


def conditioned_display_parts(text, independent):
    parts = _condition_boundary(text)
    if not parts or not _display_match(parts[2])[0]:
        return None
    heading, comma, body = parts
    if not _display_trigger(heading):
        return ([], True) if _CONDITION_LEAD.match(heading) or _OTHER_TRIGGER_LEAD.match(heading) else None
    if display_behavior(body):
        return [text], False
    parts, ambiguous = compound_display(body, independent)
    join = comma if comma == "，" else ", "
    return [heading + join + part for part in parts], ambiguous or not parts


def _split_display_links(text):
    brackets = []
    start = 0
    sections = []
    separators = []
    for token in _DISPLAY_LINKS.finditer(text):
        if token["unbalanced"]:
            return [], []
        if bracket := token["bracket"]:
            if bracket in _BRACKETS:
                brackets.append(_BRACKETS[bracket])
            elif not brackets or brackets.pop() != bracket:
                return [], []
        elif not brackets and (token["break"] or token["choice"]):
            sections.append(text[start:token.start()].strip())
            separators.append(token.lastgroup)
            start = token.end()
    return ([], []) if brackets else ([*sections,text[start:].strip()], separators)


def compound_display(text, independent):
    """Expand direct commitments while keeping ambiguous scope open for review."""
    sentence = _clean(text)
    match, _ = _display_match(sentence)
    conditional = not match and _CONDITION_LEAD.match(sentence)
    if not match and not conditional:
        return [], False
    parts, joins = _split_display_links(sentence)
    if not match:
        return [], len(parts) >= 3 and any(_display_match(part)[0] for part in parts[1:])
    if not joins:
        return [], not parts
    first = parts[0]
    # 'both' is safe to consume only in a positive, explicit two-value list.
    heading, _ = _display_match(first)
    if (heading and len(parts) == 2 and not heading["negative"] and heading["value"].lower().startswith("both ")
            and _SINGLE_LITERAL.fullmatch(heading["value"][5:]) and _SINGLE_LITERAL.fullmatch(parts[1])):
        first = first[:heading.start("value")] + heading["value"][5:]
    if "choice" in joins or not (active := display_behavior(first)):
        return [], True
    result = [first]
    origin, _ = _display_match(first)
    for part in parts[1:]:
        part = _ADDITIONAL_RESPONSE.sub("",part,count=1)
        if explicit := display_behavior(part):
            active = explicit
            origin, _ = _display_match(part)
        elif active and any(pattern.fullmatch(part) for pattern in _ACTIONS):
            part = origin["page"] + (" " if origin["name"].isascii() else "") + part
            active = display_behavior(part)
            if not active:
                return [], True
        elif active and _SINGLE_LITERAL.fullmatch(part) and active.visible:
            head, _ = _display_match(result[-1])
            part = result[-1][:head.start("value")] + part
        elif independent(part):
            active = None
        else:
            return [], True
        result.append(part)
    return result, False


def display_network_transition(trigger):
    if trigger and trigger.phase in ("event","after"):
        return _BROWSER_TRANSITIONS.get(trigger.situation.casefold())


def _manual_display_target(action):
    scoped = _triggered_body(action["instruction"])
    instruction = _clean(scoped[3] if scoped else action["instruction"])
    visit = _OPEN_PAGE.fullmatch(instruction) if scoped else _OPEN_PAGE.match(instruction)
    if not visit:
        return None
    name = visit["name"] or visit["english"]
    page = _PAGES.get(name.casefold(), name.casefold())
    mentioned = {_PAGES.get(match["name"].casefold(), match["name"].casefold())
                 for pattern in _PAGE_MENTIONS for match in pattern.finditer(instruction)}
    if mentioned != {page}:
        return None
    sentence = _clean(action["expected"])
    expected = display_behavior(sentence)
    if expected is None:
        expected = next((_matched_behavior(match, page) for pattern in _ACTIONS
                         if (match := pattern.fullmatch(sentence))), None)
    if expected is not None:
        return (scoped[0] if scoped else None), expected, page


def observes_display(action, expected, trigger=None):
    if action["method"] == "manual_observation":
        return _manual_display_target(action) == (trigger, expected, expected.page)
    if action["method"] == METHOD:
        transition = display_network_transition(trigger)
        if (trigger and not transition) or action.get("transition") != transition:
            return False
        observed = action["expected"] if expected.literal else _value(action["expected"])
        return (action["page"] == expected.page and action["expected_visible"] == expected.visible
                and observed == expected.value)
    return False


def manual_display_observation_matches(action, observation):
    """Compare the actual statement with the approved page, value, visibility and trigger."""
    if not (target := _manual_display_target(action)):
        return True
    trigger, expected, page = target
    return (expected.page == page and isinstance(observation, str)
            and display_assertion(observation) == (trigger, expected))
