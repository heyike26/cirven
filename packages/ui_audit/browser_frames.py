"""Resolve and independently account for embedded browser documents."""

from urllib.parse import urlsplit


IDENTITY = """() => window[Symbol.for('cirven.ui-audit.document')] ??= Math.random().toString(36)"""
OWNER = """(element, selectors) => {
    if (!element.checkVisibility({opacityProperty: true, visibilityProperty: true}) ||
        element.getClientRects().length === 0) return null;
    return {
        matches: selectors.filter(selector => element.matches(selector)),
        srcdoc: element.hasAttribute('srcdoc'),
    };
}"""


class FrameCoverage:
    def __init__(self, specs, scope):
        self.specs = specs
        self.scope = scope
        self.rows = {}
        self.issues = set()

    def location_matches(self, frame, spec, *, srcdoc=False):
        if spec["path"] == "about:srcdoc":
            return srcdoc and frame.url == "about:srcdoc"
        location = urlsplit(frame.url)
        return (location.scheme in {"http", "https"} and self.scope(frame)
                and location.path == spec["path"])

    def resolve(self, page, alias, timeout):
        spec = self.specs[alias]
        parent = self.resolve(page, spec["parent"], timeout) if spec.get("parent") else page.main_frame
        control = parent.locator(spec["css"])
        control.wait_for(state="visible", timeout=timeout)
        owner = control.element_handle(timeout=timeout)
        try:
            attributes = owner.evaluate(OWNER, [spec["css"]])
            if attributes is None or attributes["matches"] != [spec["css"]]:
                raise AssertionError(f"Embedded frame '{alias}' is not rendered visibly")
            frame = owner.content_frame()
        finally:
            owner.dispose()
        if frame is None:
            raise AssertionError(f"Registered embedded frame '{alias}' does not select an iframe")

        def matches(_=None):
            return self.location_matches(frame, spec, srcdoc=attributes["srcdoc"])

        frame.wait_for_url(matches, timeout=timeout, wait_until="domcontentloaded")
        if not matches():
            raise AssertionError(f"Embedded frame '{alias}' reached an unexpected location")
        return frame

    def observe(self, page, page_alias, index, *, settled=False):
        """Yield only uniquely matched visible documents at an approved location."""
        stack = [(page.main_frame, None)]
        while stack:
            parent, parent_alias = stack.pop()
            candidates = {alias: spec for alias, spec in self.specs.items() if spec.get("parent") == parent_alias}
            matches = []
            for frame in parent.child_frames:
                if frame.is_detached():
                    continue
                owner = frame.frame_element()
                try:
                    attributes = owner.evaluate(OWNER, [spec["css"] for spec in candidates.values()])
                finally:
                    owner.dispose()
                if attributes is None:
                    continue
                aliases = [alias for alias, spec in candidates.items() if spec["css"] in attributes["matches"]]
                if len(aliases) != 1:
                    self.issues.add(f"{page_alias}/{parent_alias or 'main'}: visible frame is unregistered or ambiguous")
                    continue
                alias, = aliases
                if not self.location_matches(frame, candidates[alias], srcdoc=attributes["srcdoc"]):
                    if frame.url not in {"", "about:blank"} or settled:
                        self.issues.add(f"{page_alias}/{alias}: frame reached an unexpected location")
                    continue
                matches.append((alias, frame))
            for alias, frame in matches:
                document = frame.evaluate(IDENTITY)
                key = (page_alias, alias, frame, document)
                self.rows.setdefault(key, {"page": page_alias, "frame": alias,
                                          "instance": len(self.rows) + 1, "path": self.specs[alias]["path"],
                                          "first_step": index, "assertion_step": None})
                stack.append((frame, alias))
                yield alias, frame, key

    def confirm(self, key, index):
        row = self.rows[key]
        if row["assertion_step"] is None:
            row["assertion_step"] = index

    def missing(self):
        unseen = sorted(set(self.specs) - {row["frame"] for row in self.rows.values()})
        issues = sorted(self.issues)
        issues.extend(f"{alias}: registered frame did not appear" for alias in unseen)
        issues.extend(f"{row['page']}/{row['frame']} (instance {row['instance']}): no positive assertion"
                      for row in self.rows.values() if row["assertion_step"] is None)
        return issues
