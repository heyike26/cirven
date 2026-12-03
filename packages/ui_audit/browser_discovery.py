"""Read the current UI of explicitly scoped test pages without activating controls."""

from urllib.parse import urlsplit

from .web import DIALOG_SELECTOR, same_origin


PAGE_LIMIT = 16
DOCUMENT_LIMIT = 48

FRAME_HOST = """element => {
    const id = element.id;
    const css = id && '#' + CSS.escape(id);
    const {x, y, width, height} = element.getBoundingClientRect();
    return {label: (element.title || element.getAttribute('aria-label') || '').slice(0, 160),
        bounds: [x, y, width, height],
        painted: width > 0 && height > 0 && element.checkVisibility({
            opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true
        }), target: css && css.length <= 256 && element.matches(css) ? {css} : null};
}"""

OBSERVE = r"""({origin, limit, dialogSelector}) => {
    if (self.origin !== origin) return null;
    const roots = [document];
    for (const root of roots) {
        for (const element of root.querySelectorAll('*')) {
            if (element.shadowRoot) roots.push(element.shadowRoot);
        }
    }
    const all = selector => roots.flatMap(root => Array.from(root.querySelectorAll(selector)));
    const clean = text => (text || '').trim().replace(/\s+/g, ' ').slice(0, 160);
    const box = node => {
        const {x, y, width, height} = node.getBoundingClientRect();
        if (!width || !height || !node.checkVisibility({
            opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true
        })) return null;
        return [x, y, width, height].map(value => Math.round(value * 10) / 10);
    };
    const label = node => {
        const ids = (node.getAttribute('aria-labelledby') || '').trim().split(/\s+/);
        const root = node.getRootNode();
        const referenced = clean(ids.map(id => root.getElementById(id)?.innerText || '').join(' '));
        return referenced || clean(node.getAttribute('aria-label')) ||
            clean(Array.from(node.labels || [], item => item.innerText).join(' '));
    };
    const counts = new Map();
    for (const node of all('[id],[data-testid]')) {
        for (const [attribute, prefix] of [['id', '#'], ['data-testid', 'test:']]) {
            const value = node.getAttribute(attribute);
            if (!value || value.length > 256) continue;
            const key = prefix + value;
            counts.set(key, (counts.get(key) || 0) + 1);
        }
    }
    const locator = node => {
        const testId = node.getAttribute('data-testid');
        const selectors = [
            counts.get('test:' + testId) === 1 && testId && '[data-testid=' + CSS.escape(testId) + ']',
            counts.get('#' + node.id) === 1 && node.id && '#' + CSS.escape(node.id),
        ].filter(Boolean);
        const css = selectors.find(selector => selector.length <= 256 && node.matches(selector));
        return css ? {css} : null;
    };
    const dialogs = [];
    let dialogs_truncated = false;
    for (const node of all(dialogSelector)) {
        const bounds = box(node);
        if (!bounds) continue;
        if (dialogs.length >= 32) { dialogs_truncated = true; break; }
        const heading = [...node.querySelectorAll('h1,h2,h3')].find(item =>
            item.closest(dialogSelector) === node && box(item));
        dialogs.push({label: label(node) || clean(heading?.innerText), bounds, target: locator(node)});
    }
    const controls = [];
    let controls_truncated = false;
    if (limit) {
        const readout = 'output,meter,progress,[role=status],[role=alert],[role=progressbar],[role=meter]';
        const visual = 'canvas,video,[role=img]';
        const selector = 'button,a[href],input:not([type=hidden]),select,textarea,summary,' +
            '[contenteditable=true],[tabindex],[role=button],[role=link],[role=checkbox],' +
            '[role=tab],[role=menuitem],[role=radio],[role=switch],[role=slider],[role=combobox],' +
            readout + ',' + visual;
        for (const node of all(selector)) {
            const bounds = box(node);
            if (!bounds) continue;
            if (controls.length >= limit) { controls_truncated = true; break; }
            const tag = node.localName;
            const role = clean(node.getAttribute('role'));
            const textControl = ['button', 'a', 'summary'].includes(tag) ||
                ['button', 'link', 'tab', 'menuitem'].includes(role);
            const kind = node.matches(readout) ? 'readout' : node.matches(visual) ? 'visual' : 'interaction';
            controls.push({kind, tag, role, label: label(node) || (textControl ? clean(node.innerText) : ''),
                bounds, target: locator(node), disabled: node.matches(':disabled') ||
                    !!node.closest('[aria-disabled=true],[inert]')});
        }
    }
    return {title:clean(document.title), path:location.href === 'about:srcdoc' ? 'about:srcdoc' : location.pathname,
        ready_state:document.readyState,
        visibility:document.visibilityState, viewport:[innerWidth,innerHeight],
        dialogs, dialogs_truncated, controls, controls_truncated};
}"""


def in_scope(url, origin):
    parts = urlsplit(url)
    return not (parts.username or parts.password) and same_origin(origin, url)


def observe_page(page, origin, limit, document_budget):
    root = page.main_frame
    pending = [(root, None)]
    documents = []
    skipped_frames = 0
    while pending and len(documents) < document_budget:
        frame, parent = pending.pop()
        is_srcdoc = parent is not None and frame.url == "about:srcdoc"
        if not is_srcdoc and not in_scope(frame.url, origin):
            skipped_frames += 1
            continue
        doc = frame.evaluate(OBSERVE, {
            "origin": origin, "limit": limit, "dialogSelector": DIALOG_SELECTOR,
        })
        if doc is None:
            skipped_frames += 1
            continue
        number = len(documents) + 1
        row = {"document": number, "parent": parent, **doc}
        if parent is not None:
            host = frame.frame_element()
            try:
                placement = host.evaluate(FRAME_HOST)
                target = placement["target"]
                container = frame.parent_frame
                if target and (container is None or container.locator(target["css"]).count() != 1):
                    placement["target"] = None
            finally:
                host.dispose()
            placement["ancestor_painted"] = (
                documents[parent - 1].get("frame_host", {}).get("ancestor_painted", True)
                and placement["painted"]
            )
            row["frame_host"] = placement
        documents.append(row)
        pending.extend((child, number) for child in reversed(frame.child_frames))
    return {"documents": documents, "skipped_frames": skipped_frames, "documents_truncated": bool(pending)}


def discover(origin, *, entries=(), cdp=None, control_limit=128, ready_css=None):
    from playwright.sync_api import Error, TimeoutError, sync_playwright

    # Chromium returns a normalized origin, even if the input includes a default port.
    parts = urlsplit(origin)
    port = parts.port
    authority = parts.hostname.encode("idna").decode("ascii")
    if ":" in authority:
        authority = "[" + authority + "]"
    if port is not None and port != {"http": 80, "https": 443}[parts.scheme]:
        authority += f":{port}"
    origin = f"{parts.scheme}://{authority}"
    windows, issues = [], []
    skipped_windows = 0
    remaining = DOCUMENT_LIMIT

    def observe(page):
        nonlocal remaining
        result = observe_page(page, origin, control_limit, remaining)
        if not result["documents"]:
            issues.append("Window left the configured origin during observation")
            return
        remaining -= len(result["documents"])
        windows.append({"window": len(windows) + 1, **result})

    with sync_playwright() as playwright:
        if cdp:
            browser = playwright.chromium.connect_over_cdp(cdp, timeout=5000)
            pages = [page for context in browser.contexts for page in context.pages if not page.is_closed()]
            candidates = [page for page in pages if in_scope(page.url, origin)]
            skipped_windows = len(pages) - len(candidates)
            if len(candidates) > PAGE_LIMIT:
                issues.append("Attached window limit reached")
            for page in candidates[:PAGE_LIMIT]:
                if not remaining:
                    issues.append("Document limit reached before observing remaining windows")
                    break
                try:
                    observe(page)
                except Error:
                    issues.append("Could not read an attached window")
            # Stopping Playwright disconnects our client and leaves the test instance running.
        else:
            browser = playwright.chromium.launch()
            try:
                for index, path in enumerate(entries or ("/",), 1):
                    if not remaining:
                        issues.append("Document limit reached before observing remaining entries")
                        break
                    context = browser.new_context()
                    context.set_default_timeout(5000)
                    try:
                        page = context.new_page()
                        response = page.goto(origin + path, wait_until="domcontentloaded", timeout=5000)
                        if not in_scope(page.url, origin) or response is None or not response.ok:
                            issues.append(f"Entry {index} did not load an HTTP success page within the configured origin")
                            continue
                        if ready_css is not None:
                            page.locator(ready_css).wait_for(state="visible", timeout=5000)
                        try:
                            page.wait_for_load_state("load", timeout=2000)
                        except TimeoutError:
                            issues.append(f"Entry {index} was still loading embedded documents at the observation deadline")
                        observe(page)
                    except Error:
                        issues.append(f"Could not read entry {index}")
                    finally:
                        context.close()
            finally:
                browser.close()

    if not windows:
        issues.append("No window from the configured origin was observed")
    limited = any(window["documents_truncated"] or any(
        doc["controls_truncated"] or doc["dialogs_truncated"] for doc in window["documents"]
    ) for window in windows)
    if limited:
        issues.append("Observation was truncated by a document, dialog, or control limit")
    return {"status": "PARTIAL" if windows and (issues or limited) else ("OBSERVED" if windows else "BLOCKED"),
            "issues": issues, "windows": windows, "skipped_windows": skipped_windows}
