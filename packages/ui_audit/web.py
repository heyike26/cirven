"""Playwright driver for standalone browser applications and shared renderers."""

import json
from urllib.parse import urlsplit
from uuid import uuid4

from .browser_dialogs import BrowserDialogs
from .browser_frames import FrameCoverage, IDENTITY


LAYOUT = """(root, targets) => {
    const view = [innerWidth, innerHeight];
    const rect = node => {
        const r = node.getBoundingClientRect();
        return [r.left, r.top, r.right, r.bottom];
    };
    const frame = rect(root);
    const contains = (outer, inner) => inner[2] - inner[0] > 0 && inner[3] - inner[1] > 0 &&
        inner[0] >= outer[0] - 1 && inner[1] >= outer[1] - 1 &&
        inner[2] <= outer[2] + 1 && inner[3] <= outer[3] + 1;
    const issues = [];
    if (!contains([0, 0, ...view], frame)) issues.push("surface-outside-viewport");
    if (root.scrollWidth > root.clientWidth + 1) issues.push("surface-horizontal-overflow");
    const controls = targets.map(target => {
        const nodes = [...root.querySelectorAll(target)];
        if (nodes.length !== 1) {
            issues.push("control-count:" + target + ":" + nodes.length);
            return null;
        }
        const node = nodes[0], bounds = rect(node);
        const [l,t,r,b] = bounds;
        const hit = document.elementFromPoint((l+r)/2, (t+b)/2);
        let clipped = !contains(frame, bounds);
        for (let parent = node.parentElement; parent && parent !== root; parent = parent.parentElement) {
            const style = getComputedStyle(parent), clip = rect(parent);
            if (style.overflowX !== "visible" && (l < clip[0]-1 || r > clip[2]+1) ||
                style.overflowY !== "visible" && (t < clip[1]-1 || b > clip[3]+1)) clipped = true;
        }
        if (clipped) issues.push("control-clipped:" + target);
        if (!node.contains(hit)) issues.push("control-covered:" + target);
        return {target, bounds, clipped};
    }).filter(Boolean);
    for (let i = 0; i < controls.length; i++) for (let j = i + 1; j < controls.length; j++) {
        const a = controls[i], b = controls[j], x = a.bounds, y = b.bounds;
        if (Math.min(x[2],y[2])-Math.max(x[0],y[0]) > 1 &&
            Math.min(x[3],y[3])-Math.max(x[1],y[1]) > 1)
            issues.push("control-overlap:" + a.target + ":" + b.target);
    }
    return {frame, view, controls, issues};
}"""

MOTION = """async (element, {key, finish}) => {
    const id = Symbol.for('cirven.ui-audit.motion');
    const watch = window[id] ??= new Map();
    const geometry = () => {
        if (!element.isConnected) return null;
        const bounds = element.getBoundingClientRect();
        const result = [bounds.x, bounds.y, bounds.width, bounds.height, Number(getComputedStyle(element).opacity)];
        for (let node = element; node; node = node.parentElement) {
            result.push(node.scrollLeft, node.scrollTop);
        }
        return result;
    };
    if (!finish) {
        if (watch.has(key)) throw new Error('Duplicate motion checkpoint');
        const start = geometry();
        const record = {element, samples: 0, moved: 0, frame: 0};
        const sample = () => {
            const next = geometry();
            record.samples++;
            if (!next || next.length !== start.length || next.some((value, index) =>
                Math.abs(value - start[index]) > (index === 4 ? 0.01 : 0.5))) record.moved++;
            record.frame = requestAnimationFrame(sample);
        };
        watch.set(key, record);
        record.frame = requestAnimationFrame(sample);
        return null;
    }
    const record = watch.get(key);
    if (!record) throw new Error('Missing motion checkpoint');
    await Promise.race([
        new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))),
        new Promise(resolve => setTimeout(resolve, 300)),
    ]);
    cancelAnimationFrame(record.frame);
    watch.delete(key);
    return {samples: record.samples, moved: record.moved, replaced: record.element !== element};
}"""

DIALOG_SELECTOR = 'dialog[open], [role=dialog], [role=alertdialog]'
DISCOVERY = r"""(target = null) => {
    const selector = <SELECTOR>;
    const visible = node => node && node.getClientRects().length &&
        node.checkVisibility({opacityProperty: true, visibilityProperty: true});
    const symbol = Symbol.for('cirven.ui-audit.dialogs');
    const state = window[symbol] ??= {document: Math.random().toString(36), next: 0, open: new Map()};
    const open = new Map();
    const normalize = text => text.trim().replace(/\s+/g, ' ');
    const dialogs = [...document.querySelectorAll(selector)].filter(visible).map(node => {
        const id = state.open.get(node) ?? state.document + ':' + ++state.next;
        open.set(node, id);
        const ids = normalize(node.getAttribute('aria-labelledby') || '').split(' ');
        const referenced = normalize(ids.map(key => document.getElementById(key)?.textContent ?? '').join(' '));
        const heading = [...node.querySelectorAll('h1,h2,h3')].find(child =>
            child.closest(selector) === node && visible(child));
        const label = referenced || normalize(node.getAttribute('aria-label') || '') ||
            normalize(heading?.innerText || '');
        return {id, label};
    });
    state.open = open;
    return {dialogs, checked: visible(target) ? open.get(target.closest(selector)) ?? null : null,
            document: (<IDENTITY>)(), url: location.href};
}"""

PAINTED = """element => {
    const hasArea = rect => rect.width > 0 && rect.height > 0;
    const painted = node => {
        const style = getComputedStyle(node);
        if (style.display !== 'contents') {
            return hasArea(node.getBoundingClientRect()) &&
                node.checkVisibility({opacityProperty: true, visibilityProperty: true});
        }
        // Semantic containers such as a responsive nav can have no box of their own.
        if ([...node.children].some(painted)) return true;
        if (style.visibility !== 'visible') return false;
        for (let parent = node.parentElement; parent; parent = parent.parentElement) {
            const ancestor = getComputedStyle(parent);
            if (ancestor.display !== 'contents' && Number(ancestor.opacity) === 0) return false;
        }
        const range = node.ownerDocument.createRange();
        return [...node.childNodes].some(child => {
            if (child.nodeType !== Node.TEXT_NODE || !child.textContent.trim()) return false;
            range.selectNodeContents(child);
            return [...range.getClientRects()].some(hasArea);
        });
    };
    return painted(element);
}"""

POSITIVE_CHECKS = {"text", "value", "visible", "focused", "layout", "stable"}
ACTIONS = {"click", "press", "fill", "select", "reload", "stroke", "attach"}
WINDOW_OBSERVATION_MS = 200


def locator(page, target):
    if "within" in target:
        page = locator(page, target["within"])
    if "css" in target:
        return page.locator(target["css"])
    if "label" in target:
        return page.get_by_label(target["label"], exact=True)
    if "test_id" in target:
        return page.get_by_test_id(target["test_id"])
    return page.get_by_role(target["role"], name=target.get("name"), exact=True)


def stroke(page, control, points, timeout):
    control.scroll_into_view_if_needed(timeout=timeout)
    box = control.bounding_box(timeout=timeout)
    if not box or box["width"] <= 1 or box["height"] <= 1:
        raise AssertionError("The stroke target has no visible area")
    position = {"x": box["width"] * points[0][0], "y": box["height"] * points[0][1]}
    control.click(position=position, trial=True, timeout=timeout)
    box = control.bounding_box(timeout=timeout)
    if not box:
        raise AssertionError("The stroke target is no longer visible")
    absolute = [(box["x"] + box["width"] * x, box["y"] + box["height"] * y) for x, y in points]
    view_width, view_height = page.evaluate("() => [innerWidth, innerHeight]")
    if not all(0 <= x < view_width and 0 <= y < view_height for x, y in absolute):
        raise AssertionError("The stroke extends outside the visible browser window")
    page.mouse.move(*absolute[0])
    page.mouse.down()
    try:
        for point in absolute[1:]:
            page.mouse.move(*point)
    finally:
        page.mouse.up()


def same_origin(left, right):
    a, b = urlsplit(left), urlsplit(right)
    default = {"https": 443, "http": 80}
    return (a.scheme, a.hostname, a.port or default.get(a.scheme)) == (
        b.scheme, b.hostname, b.port or default.get(b.scheme))


def attached_page(browser, window):
    pages = [page for context in browser.contexts for page in context.pages if not page.is_closed()]
    matches = []
    for page in pages:
        if "title" in window and page.title() != window["title"]:
            continue
        if "css" in window and page.locator(window["css"]).count() != 1:
            continue
        if "path" in window and urlsplit(page.url).path != window["path"]:
            continue
        if page.evaluate("document.visibilityState") == "visible":
            matches.append(page)
    if len(matches) != 1:
        raise AssertionError(f"Expected one visible window matching the registered identity, got {len(matches)}")
    return matches[0]


def run(browser, origin, plan, surface, profile, destination, evidence, snapshot, runtime_storage=None, attached=False,
        *, session_storage=None):
    from playwright.sync_api import expect

    expected_viewport = profile["viewport"]
    timeout = plan.get("timeout_ms", 5000)
    storage = {**plan.get("storage", {}), **profile.get("storage", {}), **(runtime_storage or {})}
    if attached:
        page = attached_page(browser, surface["window"])
        context = page.context
        initial_url = page.url
    else:
        width, height = expected_viewport
        context = browser.new_context(
            viewport={"width": width, "height": height}, locale=profile.get("locale", "zh-CN"),
            color_scheme=profile.get("theme", "light"), reduced_motion=profile.get("motion", "reduce"),
        )
        if storage:
            context.add_init_script(
                script="(() => {const [site, values] = " + json.dumps([origin, storage]) +
                "; if (location.origin === new URL(site).origin) "
                "for (const [key, value] of Object.entries(values)) localStorage.setItem(key, value);})();"
            )
        context.set_default_timeout(timeout)
        page = context.new_page()
        initial_url = origin
    pages = {"main": page}
    errors, observations, discoveries = [], [], {}
    dialog_instances, verified_dialogs, verified_windows = {}, {}, {}
    window_documents, window_document_issues = {}, set()
    strict_dialogs = surface.get("verify_dialogs", False)
    strict_main = surface.get("verify_documents", False)
    selector = ", ".join([DIALOG_SELECTOR, *surface.get("floating_regions", ())])
    discovery = DISCOVERY.replace("<IDENTITY>", IDENTITY).replace("<SELECTOR>", json.dumps(selector))
    marks = set()
    evidence.update(observations=observations, javascript_errors=errors)
    def on_error(error):
        errors.append(str(error))

    def scope_url(url):
        return (url == initial_url if urlsplit(initial_url).scheme in ("data", "file")
                else same_origin(initial_url, url))

    def scope(opened):
        return scope_url(opened.url)

    encountered = []
    def on_page(opened):
        encountered.append(opened)
        opened.on("pageerror", on_error)

    frames = FrameCoverage(surface["frames"], scope) if "frames" in surface else None
    browser_dialogs = BrowserDialogs(context, pages, evidence) if surface.get("verify_browser_dialogs") else None

    def observe_document(document, site, index, checked_control):
        result = (checked_control.evaluate(discovery, timeout=timeout)
                  if strict_dialogs and checked_control is not None else document.evaluate(discovery))
        for dialog in result["dialogs"]:
            instance = (site, dialog["id"])
            dialog_instances.setdefault(instance, len(dialog_instances) + 1)
            view = (*instance, dialog["label"])
            discoveries.setdefault(view, index)
            if strict_dialogs and checked_control is not None and result["checked"] == dialog["id"]:
                verified_dialogs.setdefault(view, index)
        return result

    def observe(index, checked_alias=None, checked_control=None, checked_frame=None, checked_document=None,
                *, settled=False):
        frame_checked = False
        document_checked = False
        for alias, opened in pages.items():
            if opened.is_closed():
                continue
            track_document = strict_main or alias != "main"
            if not scope(opened):
                if track_document and (opened.url not in {"", "about:blank"} or settled):
                    window_document_issues.add(f"{alias}: document is outside the configured origin")
                continue
            top_control = checked_control if alias == checked_alias and checked_frame is None else None
            result = observe_document(opened, (alias, None), index, top_control)
            if track_document:
                if not scope_url(result["url"]):
                    window_document_issues.add(f"{alias}: document is outside the configured origin")
                    continue
                key = (alias, result["document"])
                row = window_documents.setdefault(key, {
                    "page": alias, "instance": len(window_documents) + 1,
                    "path": urlsplit(result["url"]).path, "first_step": index, "assertion_step": None,
                })
                if alias == checked_alias and result["document"] == checked_document:
                    row["assertion_step"] = row["assertion_step"] or index
                    document_checked = True
            if frames is not None:
                for frame_alias, frame, key in frames.observe(opened, alias, index, settled=settled):
                    checked = alias == checked_alias and key == checked_frame
                    if checked:
                        frames.confirm(key, index)
                        frame_checked = True
                    if strict_dialogs:
                        observe_document(frame, (alias, frame_alias), index, checked_control if checked else None)
        if checked_document is not None and not document_checked:
            raise AssertionError("Window document changed during its assertion")
        return frame_checked

    context.on("page", on_page)
    page.on("pageerror", on_error)
    if browser_dialogs is not None:
        browser_dialogs.listen()
    try:
        if attached:
            actual = page.evaluate("() => [innerWidth, innerHeight]")
            evidence["observed_viewport"] = actual
            if not all(type(axis) is int and 1 <= axis <= 8192 for axis in actual):
                raise AssertionError(f"Attached viewport {actual} is outside the supported range")
            if expected_viewport != "attached" and actual != list(expected_viewport):
                raise AssertionError(f"Attached viewport {actual} differs from the test profile {expected_viewport}")
        else:
            if session_storage:
                # The disposable same-origin document seeds only this tab.
                # Later reloads must reflect storage changes made by the app.
                seed = origin.rstrip("/") + "/cirven-ui-audit-session-" + uuid4().hex
                page.route(seed, lambda route: route.fulfill(content_type="text/html", body="<!doctype html>"))
                try:
                    page.goto(seed, wait_until="domcontentloaded", timeout=timeout)
                    page.evaluate("""values => {
                        for (const [key, value] of Object.entries(values)) sessionStorage.setItem(key, value);
                    }""", session_storage)
                finally:
                    page.unroute(seed)
            page.goto(origin.rstrip("/") + surface.get("path", plan.get("path", "/")), wait_until="domcontentloaded")
        if strict_dialogs or frames is not None or strict_main:
            observe(0)
        for index, step in enumerate(surface["steps"], 1):
            evidence["steps_run"] = index
            use = step.get("page", "main")
            page = pages[use]
            if not scope(page):
                raise AssertionError("Scenario reached a page outside the configured origin")
            op = step["op"]
            positive = op in POSITIVE_CHECKS
            document, frame_key = page, None
            if "frame" in step:
                alias = step["frame"]
                document = frames.resolve(page, alias, timeout)
                frame_key = (use, alias, document, document.evaluate(IDENTITY))
            checked_document = (page.evaluate(IDENTITY) if positive and frame_key is None
                                and (strict_main or use != "main") else None)
            control = locator(document, step["target"]) if "target" in step else None
            if browser_dialogs is not None:
                browser_dialogs.start(index, page, step.get("browser_dialogs"))
            if op == "click" and "popup" in step:
                with page.expect_popup(timeout=timeout) as pending:
                    control.click(timeout=timeout)
                popup = pending.value
                popup.wait_for_load_state("domcontentloaded", timeout=timeout)
                pages[step["popup"]] = popup
            elif op == "click":
                control.click(timeout=timeout)
            elif op == "attach":
                with page.expect_file_chooser(timeout=timeout) as pending:
                    control.click(timeout=timeout)
                pending.value.set_files([
                    {"name": file["name"], "mimeType": file["mime"], "buffer": file["text"].encode("utf-8")}
                    for file in step["value"]
                ], timeout=timeout)
            elif op == "stroke":
                stroke(page, control, step["value"], timeout)
            elif op == "reload":
                page.reload(wait_until="domcontentloaded", timeout=timeout)
                if not scope(page):
                    raise AssertionError("Scenario reloaded a page outside the configured origin")
            elif op == "press":
                if control is None:
                    page.keyboard.press(step["value"])
                else:
                    control.press(step["value"], timeout=timeout)
            elif op == "fill":
                control.fill(step["value"], timeout=timeout)
            elif op == "select":
                control.select_option(value=step["value"], timeout=timeout)
            elif op in {"text", "value"}:
                control = control.and_(document.locator(":visible"))
                if op == "text":
                    expect(control).to_have_text(step["value"], use_inner_text=True, timeout=timeout)
                else:
                    expect(control).to_have_value(step["value"], timeout=timeout)
            elif op in {"visible", "hidden", "focused"}:
                assertion = getattr(expect(control), "to_be_" + op)
                assertion(timeout=timeout)
            elif op == "layout":
                document.evaluate("document.fonts.ready.then(() => true)")
                control.wait_for(state="visible", timeout=timeout)
                result = control.evaluate(LAYOUT, step.get("controls", []))
                observations.append({"step": index, "layout": result})
                if result["issues"]:
                    raise AssertionError(", ".join(result["issues"]))
                if snapshot:
                    capture(page, destination, evidence, checkpoint=observations[-1])
            elif op == "mark":
                document.evaluate("document.fonts.ready.then(() => true)")
                control.evaluate(MOTION, {"key": step["value"], "finish": False})
                marks.add((document, step["value"], frame_key[3] if frame_key else None))
            elif op == "stable":
                motion = control.evaluate(MOTION, {"key": step["value"], "finish": True})
                marks.discard((document, step["value"], frame_key[3] if frame_key else None))
                observations.append({"step": index, "motion": motion})
                if motion["samples"] < 2 or motion["moved"] or motion["replaced"]:
                    raise AssertionError("Motion checkpoint changed or did not capture enough frames")
            else:
                raise ValueError(f"Unsupported browser step '{op}'")
            if browser_dialogs is not None:
                browser_dialogs.finish(timeout)
            if positive:
                if not control.evaluate(PAINTED, timeout=timeout):
                    raise AssertionError("The asserted result is not rendered visibly")
                if frame_key is not None and document.evaluate(IDENTITY) != frame_key[3]:
                    raise AssertionError("Embedded document changed during its assertion")
            frame_checked = observe(index, use if positive else None, control, frame_key, checked_document)
            if positive and frame_key is not None and not frame_checked:
                raise AssertionError("Asserted embedded document was not observed in its owning window")
            if positive and use != "main":
                verified_windows.setdefault(use, index)
        # The new-page event can arrive after the final immediate assertion.
        if browser_dialogs is not None or any(step["op"] in ACTIONS for step in surface["steps"]):
            active = next((opened for opened in pages.values() if not opened.is_closed()), None)
            if active is not None:
                active.wait_for_timeout(plan.get("window_observation_ms", WINDOW_OBSERVATION_MS))
                if strict_dialogs or frames is not None or strict_main or len(pages) > 1:
                    observe(len(surface["steps"]) + 1, settled=True)
        elif frames is not None or strict_main:
            observe(len(surface["steps"]) + 1, settled=True)
        if errors:
            raise AssertionError("Uncaught JavaScript errors")
        if set(encountered) - set(pages.values()):
            raise AssertionError("A window opened without a registered observation step")
        unchecked = [alias for alias in pages if alias != "main" and alias not in verified_windows]
        if unchecked:
            page = pages[unchecked[0]]
            raise AssertionError("Opened windows without a positive assertion: " + ", ".join(unchecked))
        if window_document_issues:
            raise AssertionError("Window document coverage: " + "; ".join(sorted(window_document_issues)))
        missing = [f"{row['page']} {row['path']} (instance {row['instance']}, step {row['first_step']})"
                   for row in window_documents.values() if row["assertion_step"] is None]
        if missing:
            page = pages[next(row["page"] for row in window_documents.values() if row["assertion_step"] is None)]
            raise AssertionError("Window documents without a positive assertion: " + ", ".join(missing))
        if frames is not None:
            missing = frames.missing()
            if missing:
                raise AssertionError("Embedded frame coverage: " + "; ".join(missing))
        if strict_dialogs:
            missing = [f"{'/'.join(filter(None, site))}: {label or '<unnamed>'} "
                       f"(instance {dialog_instances[site, key]}, step {first})"
                       for (site, key, label), first in discoveries.items()
                       if (site, key, label) not in verified_dialogs]
            if missing:
                raise AssertionError("Dialogs without a positive assertion: " + ", ".join(missing))
        if snapshot:
            capture(page, destination, evidence)
        if browser_dialogs is not None:
            browser_dialogs.check()
    except Exception:
        capture(page, destination, evidence, optional=True)
        raise
    finally:
        if browser_dialogs is not None:
            browser_dialogs.close()
        labels = {(site[0], site[1] or "", label) for site, _, label in discoveries}
        evidence["observed_dialogs"] = [{"page": alias, "label": label, **({"frame": frame} if frame else {})}
                                        for alias, frame, label in sorted(labels)]
        if strict_dialogs:
            evidence["dialog_coverage"] = [
                {"page": site[0], "instance": dialog_instances[site, key], "label": label, "first_step": first,
                 "assertion_step": verified_dialogs.get((site, key, label)), **({"frame": site[1]} if site[1] else {})}
                for (site, key, label), first in discoveries.items()
            ]
        if frames is not None:
            evidence["frame_coverage"] = list(frames.rows.values())
            evidence["frame_issues"] = frames.missing()
        evidence["pages"] = list(pages)
        evidence["window_assertions"] = verified_windows
        evidence["untracked_windows"] = len(set(encountered) - set(pages.values()))
        if strict_main or len(pages) > 1:
            evidence["window_documents"] = list(window_documents.values())
            evidence["window_document_issues"] = sorted(window_document_issues)
        context.remove_listener("page", on_page)
        for opened in [pages["main"], *encountered]:
            opened.remove_listener("pageerror", on_error)
        if attached:
            for marked, key, identity in marks:
                if not scope(marked) and not (identity is not None and marked.url == "about:srcdoc"):
                    continue
                try:
                    marked.evaluate("""({key, identity}) => {
                        if (identity !== null && window[Symbol.for('cirven.ui-audit.document')] !== identity) return;
                        const watch = window[Symbol.for('cirven.ui-audit.motion')];
                        if (watch?.has(key)) {
                            cancelAnimationFrame(watch.get(key).frame);
                            watch.delete(key);
                        }
                    }""", {"key": key, "identity": identity})
                except Exception:
                    pass  # The page may have detached during a failed observation.
        if not attached:
            context.close()


def capture(page, destination, evidence, optional=False, checkpoint=None):
    from hashlib import sha256

    try:
        target = evidence if checkpoint is None else checkpoint
        step = "" if checkpoint is None else f".step-{checkpoint['step']}"
        filename = evidence["surface"] + "." + evidence["profile"] + step + ".png"
        path = destination / evidence.get("artifact_directory", "") / filename
        data = page.screenshot(path=path, animations="disabled", timeout=4000)
        target["screenshot"] = {"path": path.relative_to(destination).as_posix(), "sha256": sha256(data).hexdigest()}
    except Exception as error:
        if not optional:
            raise
        evidence["capture_error"] = str(error)
