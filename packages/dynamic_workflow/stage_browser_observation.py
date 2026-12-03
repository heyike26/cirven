"""Observe painted text in Chromium from an immutable, self-contained HTML file."""
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from packages.extensions.schema import safe_member

METHOD = "browser_display"
_SOURCE = "host_chromium_paint"
_NETWORK_SOURCE = "host_chromium_network_paint"
_NETWORK_POLICY = "chromium_connection_allowlist"
# Windows x64 Electron 44.11.6. Upgrade only after running the native transport controls.
NETWORK_BROWSER_SHA256 = "f85deacab8fbe16c0d23c535b7f8117f840c658065c30585bc47b2b840b14f03"
_NETWORK_CHROMIUM_VERSION = "152.0.7977.169"
NETWORK_TRANSITIONS = ("browser_offline", "browser_online")
MAX_HTML = 256 * 1024
_VIEWPORT = [1024, 640]
_BROWSER_COMMANDS = {"electron", "electron.exe"}
_PAGE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_FRAME_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
_NETWORK_CSP = _FRAME_CSP + "; script-src 'unsafe-inline'; frame-src 'none'"
_DYNAMIC_TAGS = {"script", "iframe", "frame", "object", "embed", "svg", "link", "base", "img", "video", "audio",
                 "canvas", "input", "select", "textarea", "noscript"}
_EXTERNAL_STYLE = re.compile(r"@import\b|\burl\s*\(", re.I)



class _StaticDocument(HTMLParser):
    def handle_starttag(self, tag, attrs):
        if tag in _DYNAMIC_TAGS or any(
                name.startswith("on") or tag == "meta" and name == "http-equiv" and (value or "").strip().lower() == "refresh"
                for name, value in attrs):
            raise ValueError("此自动观察仅支持没有脚本、跳转和外部资源的静态 HTML")


def _check_static(document):
    if _EXTERNAL_STYLE.search(document):
        raise ValueError("此自动观察不加载外部样式和资源")
    _StaticDocument().feed(document)


def browser_action_valid(action):
    path = action["path"]
    return (safe_member(path) and not any(part.startswith(".") for part in path.split("/"))
            and Path(path).suffix.lower() in {".html", ".htm"}
            and bool(_PAGE.fullmatch(action["page"]))
            and 0 < len(action["expected"]) <= 512 and bool(action["expected"].strip())
            and type(action["expected_visible"]) is bool
            and ("transition" not in action or action["transition"] in NETWORK_TRANSITIONS))


def _valid_observation(expected, value):
    if not isinstance(value, dict) or value.keys() != {
            "page", "text", "visible", "viewport", "frames", "changed_pixels", "distinct_pixels", "complete_runs"}:
        return False
    if (not isinstance(value["page"], str) or not _PAGE.fullmatch(value["page"])
            or value["text"] != expected or value["viewport"] != _VIEWPORT or type(value["visible"]) is not bool):
        return False
    frames, changed, distinct = value["frames"], value["changed_pixels"], value["distinct_pixels"]
    complete = value["complete_runs"]
    if (not isinstance(frames, list) or len(frames) != 3
            or not all(isinstance(digest, str) and _SHA256.fullmatch(digest) for digest in frames)
            or frames[0] != frames[2] or type(changed) is not int or type(distinct) is not int
            or not 0 <= distinct <= changed <= _VIEWPORT[0] * _VIEWPORT[1]
            or type(complete) is not int or not 0 <= complete <= 32):
        return False
    if value["visible"]:
        return frames[0] != frames[1] and distinct >= 3 and complete > 0
    return frames[0] == frames[1] and changed == 0 and complete == 0


def _valid_browser_result(expected, value, transition):
    if not transition:
        return _valid_observation(expected, value)
    if (transition not in NETWORK_TRANSITIONS or not isinstance(value, dict)
            or not isinstance(network := value.get("network"), dict)):
        return False
    if (network.keys() != {"before_online", "after_online", "event", "trusted", "before", "policy", "sample_ms", "control"}
            or network["policy"] != _NETWORK_POLICY
            or network["trusted"] is not True or type(network["before_online"]) is not bool
            or type(network["after_online"]) is not bool):
        return False
    online = transition == "browser_online"
    if (network["after_online"] is not online or network["before_online"] is online
            or network["event"] != ("online" if online else "offline")):
        return False
    control = network["control"]
    if (not isinstance(control, dict) or control.keys() != {"online", "trusted_events", "sample_ms", "before", "after"}
            or type(control["online"]) is not bool or type(control["trusted_events"]) is not int
            or not 0 <= control["trusted_events"] <= 16 or type(network["sample_ms"]) is not int
            or type(control["sample_ms"]) is not int or not 0 < network["sample_ms"] <= control["sample_ms"]):
        return False
    after = {key:item for key,item in value.items() if key != "network"}
    return all(_valid_observation(expected, frame) for frame in (network["before"], after, control["before"], control["after"]))


def observation_matches(action, value):
    transition = action.get("transition")
    if (not _valid_browser_result(action["expected"], value, transition) or value["page"] != action["page"]
            or value["visible"] is not action["expected_visible"]):
        return False
    if transition:
        network = value["network"]
        before, control = network["before"], network["control"]
        return (before["page"] == value["page"] and before["visible"] is not value["visible"]
                and before["frames"][0] != value["frames"][0]
                and control["online"] is network["before_online"] and control["trusted_events"] == 0
                and all(frame["page"] == value["page"] and frame["visible"] is before["visible"]
                        for frame in (control["before"], control["after"])))
    return True


def browser_receipt_matches(action, receipt):
    proof = receipt.get("browser_observation")
    subject = receipt.get("browser_subject")
    digest = proof.get("browser_sha256") if isinstance(proof, dict) else None
    transition = action.get("transition")
    expected_source = _NETWORK_SOURCE if transition else _SOURCE
    return (
        receipt.get("method") == METHOD and isinstance(digest, str) and bool(_SHA256.fullmatch(digest))
        and (not transition or digest == NETWORK_BROWSER_SHA256)
        and proof.get("source") == expected_source and receipt.get("path") == action["path"]
        and isinstance(subject, dict) and subject.get("path") == action["path"]
        and subject.get("sha256") == receipt.get("sha256") and observation_matches(action, proof.get("result"))
    )


# The iframe allows host DOM reads and denies page scripts. All URI schemes and
# secondary resources are outside the supplied single-file observation.
_PREPARE = r"""
const normalize = text => text.replace(/\s+/gu, ' ').trim();
const prepareObservation = (doc, expected, highlightName) => {
    const roots = doc.querySelectorAll('main[data-cirven-page]');
    if (roots.length !== 1 || doc.getAnimations().length) return;
    const root = roots[0];
    const page = root.dataset.cirvenPage;
    if (!root.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})) return;
    const viewport = doc.defaultView;
    const rootBounds = root.getBoundingClientRect();
    if (rootBounds.right <= 0 || rootBounds.bottom <= 0 ||
        rootBounds.left >= viewport.innerWidth || rootBounds.top >= viewport.innerHeight) return;
    const elements = doc.querySelectorAll('*');
    if (elements.length > 4096) return;
    for (const element of elements) {
      for (const pseudo of ['::before', '::after', '::marker']) {
        const value = viewport.getComputedStyle(element, pseudo).content;
        if (value !== 'normal' && value !== 'none' && value !== '""') return;
      }
    }
    // Match one complete text run. A phrase only reproduced across DOM runs or
    // contained in a larger string needs a more specific acceptance observation.
    const wanted = normalize(expected);
    const walker = doc.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const ranges = [];
    const runs = [];
    const segmenter = new Intl.Segmenter(undefined, {granularity:'grapheme'});
    const chunks = [];
    let exact = 0;
    let node;
    while (node = walker.nextNode()) {
      const parent = node.parentElement;
      if (['SCRIPT', 'STYLE', 'TEMPLATE'].includes(parent.tagName)) continue;
      const text = normalize(node.data);
      if (!text) {
        chunks.push(node.data);
        continue;
      }
      chunks.push(node.data);
      const style = viewport.getComputedStyle(parent);
      if (style.textTransform !== 'none') return;
      if (text !== wanted) {
        if (text.includes(wanted)) return;
        continue;
      }
      exact++;
      if (!parent.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})) continue;
      if (style.webkitTextFillColor !== style.color || style.webkitTextStrokeWidth !== '0px' ||
          style.textShadow !== 'none' || style.backgroundClip.includes('text') ||
          style.fontFamily.split(',').some(name => /icon|symbol|wingding|webding/i.test(name))) return;
      const range = doc.createRange();
      range.selectNodeContents(node);
      if ([...range.getClientRects()].some(box => box.width > 0 && box.height > 0 &&
          box.right > 0 && box.bottom > 0 && box.left < viewport.innerWidth && box.top < viewport.innerHeight)) {
        ranges.push(range);
        const boxes = [];
        for (const {segment, index} of segmenter.segment(node.data)) {
          if (!segment.trim()) continue;
          const glyph = doc.createRange();
          glyph.setStart(node, index);
          glyph.setEnd(node, index + segment.length);
          const [box, extra] = glyph.getClientRects();
          if (!box || extra || box.width < 2 || box.height < 2 ||
              box.left < 0 || box.top < 0 || box.right > viewport.innerWidth || box.bottom > viewport.innerHeight) {
            boxes.length = 0;
            break;
          }
          // Exclude the outer horizontal edges where neighbouring glyphs can overlap.
          boxes.push([Math.floor(box.left + box.width * 0.15), Math.floor(box.top),
            Math.ceil(box.right - box.width * 0.15), Math.ceil(box.bottom)]);
        }
        if (boxes.length) runs.push(boxes);
      }
    }
    const joined = normalize(chunks.join(''));
    if (joined.split(wanted).length - 1 !== exact || ranges.length > 32) return;
    const sheet = doc.createElement('style');
    sheet.textContent = '::highlight(' + highlightName + ') { color: transparent !important; }';
    doc.head.appendChild(sheet);
    // Check the computed effect before treating equal screenshots as absence.
    if (viewport.getComputedStyle(root, '::highlight(' + highlightName + ')').color !== 'rgba(0, 0, 0, 0)') return;
    const paint = masked => {
      if (masked && ranges.length) viewport.CSS.highlights.set(highlightName, new viewport.Highlight(...ranges));
      if (!masked) viewport.CSS.highlights.delete(highlightName);
    };
    return {page, runs, paint, release:() => sheet.remove()};
};
"""


_OBSERVER = _PREPARE + r"""
const frame = document.querySelector('iframe');
const swatch = document.querySelector('#swatch');
frame.addEventListener('load', () => {
  const doc = frame.contentDocument;
  if (!doc || doc.URL !== 'about:srcdoc') return;
  window.prepareObservation = (expected, highlightName) => {
    const prepared = prepareObservation(doc, expected, highlightName);
    if (!prepared) return;
    window.paintObservation = (masked, shade) => {
      prepared.paint(masked);
      swatch.style.backgroundColor = 'rgb(' + [shade, shade, shade].join(',') + ')';
    };
    return {page:prepared.page,runs:prepared.runs};
  };
}, {once:true});
frame.srcdoc = %%DOCUMENT%%;
"""


def _wrapper(html):
    document = '<meta http-equiv="Content-Security-Policy" content="' + _FRAME_CSP + '">' + html
    source = json.dumps(document, ensure_ascii=True).replace("<", r"\u003c")
    return ('<!doctype html><meta charset="utf-8"><style>body{margin:0}iframe{display:block;border:0}'
            '#swatch{width:16px;height:16px;background:black}</style>'
            '<iframe sandbox="allow-same-origin" width="1024" height="640"></iframe><div id="swatch"></div><script>'
            + _OBSERVER.replace("%%DOCUMENT%%", source) + '</script>')


_VIEWER = "cirven-observe://viewer.qa.cirven.test/wrapper.html"
_SUBJECT = "cirven-observe://subject.qa.cirven.test/index.html"


def _network_wrapper():
    return ('<!doctype html><meta charset="utf-8"><style>body{margin:0}iframe{display:block;border:0}'
            '#swatch{width:16px;height:16px;background:black}</style>'
            '<div id="viewport"></div><div id="swatch"></div>')


_ELECTRON = r"""
const {app, BrowserWindow, session, protocol} = require('electron');
const fs = require('node:fs');
const {createHash, randomBytes} = require('node:crypto');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const root = __dirname;
const width = 1024, height = 640, swatchHeight = 16;
const expected = JSON.parse(fs.readFileSync(path.join(root, 'expected.json'), 'utf8'));
const network = typeof expected === 'object';
if (network && process.versions.chrome !== expected.chromium) app.exit(3);
if (network) {
  protocol.registerSchemesAsPrivileged([{scheme:'cirven-observe',privileges:{standard:true,secure:true}}]);
}
app.setPath('userData', path.join(root, 'profile'));
app.disableHardwareAcceleration();
app.commandLine.appendSwitch('disable-background-networking');
app.commandLine.appendSwitch('disable-extensions');
app.commandLine.appendSwitch('force-device-scale-factor', '1');
app.on('window-all-closed', () => {});

const digest = pixels => createHash('sha256').update(pixels).digest('hex');
async function capture(contents, paint, masked, shade) {
  await paint(masked, shade);
  const offset = (width * (height + 8) + 8) * 4;
  return new Promise((resolve, reject) => {
    let previous;
    const done = () => {
      contents.removeListener('paint', onPaint);
      clearInterval(invalidate);
      clearTimeout(deadline);
    };
    const onPaint = (_event, _dirty, image) => {
      const bitmap = image.toBitmap();
      if (bitmap.length !== width * (height + swatchHeight) * 4 ||
          ![0, 1, 2].every(channel => bitmap[offset + channel] === shade) || bitmap[offset + 3] !== 255) return;
      const pixels = bitmap.subarray(0, width * height * 4);
      if (previous?.equals(pixels)) {
        done();
        resolve(pixels);
      } else {
        previous = pixels;
      }
    };
    const invalidate = setInterval(() => contents.invalidate(), 60);
    const deadline = setTimeout(() => {
      done();
      reject(new Error('No stable capture'));
    }, 3500);
    contents.on('paint', onPaint);
    contents.invalidate();
  });
}

function compare(original, masked, runs) {
  let changed = 0, distinct = 0;
  const stride = width + 1;
  const summed = new Uint32Array(stride * (height + 1));
  for (let y = 1; y <= height; y++) {
    let count = 0;
    for (let x = 1; x <= width; x++) {
      const i = ((y - 1) * width + x - 1) * 4;
      const delta = Math.max(
        Math.abs(original[i] - masked[i]),
        Math.abs(original[i + 1] - masked[i + 1]),
        Math.abs(original[i + 2] - masked[i + 2])
      );
      if (delta > 0) changed++;
      if (delta >= 32) count++;
      summed[y * stride + x] = summed[(y - 1) * stride + x] + count;
    }
    distinct += count;
  }
  const complete = runs.filter(boxes => boxes.every(([left, top, right, bottom]) =>
    summed[bottom * stride + right] - summed[top * stride + right] -
    summed[bottom * stride + left] + summed[top * stride + left] >= 2)).length;
  if ((!complete || distinct < 3) && (changed || !original.equals(masked))) {
    throw new Error('Indeterminate text visibility');
  }
  return {visible:complete > 0, changed_pixels:changed, distinct_pixels:distinct, complete_runs:complete};
}

async function paintProof(contents, text, prepare, paint) {
  const prepared = await prepare(text, 'cirven-' + randomBytes(8).toString('hex'));
  if (!prepared) throw new Error('Unsupported text rendering');
  const original = await capture(contents, paint, false, 48);
  const masked = await capture(contents, paint, true, 224);
  const restored = await capture(contents, paint, false, 112);
  if (!original.equals(restored)) throw new Error('Unstable observation');
  const originalDigest = digest(original);
  const unchanged = original.equals(masked);
  // Verified byte equality lets both unchanged captures share the original digest.
  const frames = [originalDigest, unchanged ? originalDigest : digest(masked), originalDigest];
  const observation = unchanged
    ? {visible:false, changed_pixels:0, distinct_pixels:0, complete_runs:0}
    : compare(original, masked, prepared.runs);
  return {page:prepared.page, text, viewport:[width, height],
    frames, ...observation};
}

const setNetworkState = (debuggerApi, online) => debuggerApi.sendCommand('Network.overrideNetworkState',{
  offline:!online, latency:0, downloadThroughput:-1, uploadThroughput:-1,
});
const sleep = delay => new Promise(resolve => setTimeout(resolve, delay));

async function observeNetwork(contents, options, controlAge) {
  const devtools = contents.debugger;
  const send = (method, parameters) => devtools.sendCommand(method, parameters);
  const {frameTree} = await send('Page.getFrameTree');
  const children = frameTree.childFrames || [];
  if (children.length !== 1 || children[0].frame.url !== options.subject) throw new Error('Unexpected subject frame');
  const {executionContextId:contextId} = await send('Page.createIsolatedWorld',{
    frameId:children[0].frame.id, worldName:'cirven-workflow-observer',
  });
  const evaluate = async expression => {
    const evaluation = await send('Runtime.evaluate',{expression,contextId,returnByValue:true});
    if (evaluation.exceptionDetails) throw new Error('Cannot read isolated subject');
    return evaluation.result.value;
  };
  await evaluate(fs.readFileSync(path.join(root,'prepare.js'),'utf8') + `
    globalThis.observer = {
      prepared:null, events:[],
      prepare(text,name) {
        this.prepared?.release();
        this.prepared=prepareObservation(document,text,name);
        if (this.prepared) return {page:this.prepared.page,runs:this.prepared.runs};
      },
      read() { return {url:document.URL, online:navigator.onLine, events:this.events.slice(),
                       sample_ms:Math.ceil(performance.now())}; },
    };
    for (const name of ['online','offline']) addEventListener(name,event => {
      if (event.isTrusted && observer.events.length < 16) observer.events.push(event.type);
    });
  `);
  const prepare = (text,name) => evaluate('observer.prepare(' + JSON.stringify(text) + ',' + JSON.stringify(name) + ')');
  const paint = async (masked,shade) => {
    await evaluate('observer.prepared.paint(' + masked + ')');
    await contents.executeJavaScript('document.querySelector("#swatch").style.backgroundColor = '
      + JSON.stringify('rgb(' + [shade,shade,shade].join(',') + ')'));
  };
  const read = async () => {
    const current = await evaluate('observer.read()');
    if (current.url !== options.subject) throw new Error('Subject navigation invalidated observation');
    return current;
  };
  const online = options.transition === 'browser_online';
  const event = online ? 'online' : 'offline';
  const start = await read();
  if (start.online === online || start.events.length) throw new Error('Unexpected starting network state');
  const before = await paintProof(contents, options.text, prepare, paint);
  const initial = await read();
  if (initial.online === online || initial.events.length) throw new Error('Baseline network state changed');
  if (controlAge !== null) {
    let age = initial.sample_ms;
    while (age < controlAge) {
      await sleep(Math.min(100, controlAge - age));
      age = (await read()).sample_ms;
    }
    const after = await paintProof(contents, options.text, prepare, paint);
    const final = await read();
    return {online:final.online, trusted_events:final.events.length, sample_ms:final.sample_ms, before, after};
  }
  await setNetworkState(devtools, online);
  const stateDeadline = performance.now() + 3000;
  for (;;) {
    const state = await read();
    if (state.online === online && state.events.length === 1 && state.events[0] === event) break;
    if (performance.now() >= stateDeadline) throw new Error('No matching trusted Chromium state change');
    await sleep(50);
  }
  const deadline = performance.now() + 1800;
  let after;
  do {
    try {
      after = await paintProof(contents, options.text, prepare, paint);
    } catch (error) {
      if (error.message !== 'Unstable observation' || performance.now() >= deadline) throw error;
      after = undefined;
    }
    if (after && after.visible !== before.visible) break;
    await sleep(100);
  } while (performance.now() < deadline);
  if (!after) throw new Error('No settled page response to the network event');
  const final = await read();
  if (final.online !== online || final.events.length !== 1 ||
      final.events[0] !== event) throw new Error('Final network state changed');
  return {...after,network:{before_online:initial.online,after_online:final.online,event,trusted:true,before,
                            policy:options.policy,sample_ms:final.sample_ms}};
}

async function observeWindow(partition, controlAge = null) {
  const context = session.fromPartition(partition);
  const document = path.join(root, 'observe.html');
  const local = pathToFileURL(document).href;
  if (network) {
    context.protocol.handle('cirven-observe', ({url}) => {
      const name = url === expected.viewer ? 'observe.html' : url === expected.subject ? 'subject.html' : null;
      const subject = name === 'subject.html';
      return new Response(name && fs.readFileSync(path.join(root,name)), {
        status:name ? 200 : 404,headers:{
          'Content-Type':'text/html; charset=utf-8',
          'Content-Security-Policy':subject ? expected.csp :
            "default-src 'none'; style-src 'unsafe-inline'; frame-src " + expected.subject,
          ...(subject ? {'Connection-Allowlist':'(); webrtc=block'} : {}),
        },
      });
    });
    const remaining = new Map([[expected.viewer,'mainFrame'],[expected.subject,'subFrame']]);
    context.webRequest.onBeforeRequest((request, callback) => {
      const permitted = request.method === 'GET' && remaining.has(request.url) &&
        remaining.get(request.url) === request.resourceType;
      if (permitted) remaining.delete(request.url);
      callback({cancel:!permitted});
    });
  } else {
    context.webRequest.onBeforeRequest((request, callback) => {
      callback({cancel: request.url !== local && request.url !== 'about:srcdoc'});
    });
  }
  context.setPermissionRequestHandler((_contents, _name, reply) => reply(false));
  context.setPermissionCheckHandler(() => false);
  context.on('will-download', event => event.preventDefault());
  const view = new BrowserWindow({show:false, frame:false, useContentSize:true, width, height:height + swatchHeight,
    webPreferences:{
    session:context, sandbox:true, contextIsolation:true, nodeIntegration:false, webSecurity:true, disableDialogs:true,
    offscreen:true, backgroundThrottling:false,
  }});
  view.webContents.setWindowOpenHandler(() => ({action:'deny'}));
  view.webContents.on('will-navigate', event => event.preventDefault());
  try {
    const contents = view.webContents;
    if (network) {
      await view.loadURL(expected.viewer);
      contents.debugger.attach('1.3');
      await setNetworkState(contents.debugger, expected.transition !== 'browser_online');
      const subject = JSON.stringify(expected.subject);
      await contents.executeJavaScript(`new Promise((resolve,reject) => {
        const frame = document.createElement('iframe');
        frame.setAttribute('sandbox','allow-scripts allow-same-origin');
        frame.width = 1024;
        frame.height = 640;
        frame.onload = () => resolve(true);
        frame.src = ${subject};
        document.getElementById('viewport').append(frame);
        setTimeout(() => reject(new Error('Subject document did not load')), 5000);
      })`);
      contents.on('will-frame-navigate', event => event.preventDefault());
      return await observeNetwork(contents, expected, controlAge);
    }
    await view.loadFile(document);
    return await paintProof(contents, expected,
      (text,name) => contents.executeJavaScript(
        'window.prepareObservation?.(' + JSON.stringify(text) + ', ' + JSON.stringify(name) + ')'),
      (masked, shade) => contents.executeJavaScript('window.paintObservation(' + masked + ', ' + shade + ')'));
  } finally {
    if (!view.isDestroyed()) view.destroy();
  }
}

app.whenReady().then(async () => {
  const value = await observeWindow('cirven-observer');
  if (network) value.network.control = await observeWindow('cirven-observer-control', value.network.sample_ms);
  fs.writeFileSync(path.join(root, 'browser-output.txt'), JSON.stringify(value), {flag:'wx'});
  app.exit(0);
}).catch(() => app.exit(1));
"""


def configured_browser(transition=None):
    key = "CIRVEN_WORKFLOW_NETWORK_BROWSER_EXE" if transition else "CIRVEN_WORKFLOW_BROWSER_EXE"
    candidate = os.environ.get(key)
    if candidate:
        browser = Path(candidate)
    else:
        name = "electron.exe" if os.name == "nt" else "electron"
        runtime = "workflow-browser" if transition else "electron"
        browser = Path(__file__).resolve().parents[2] / "runtime" / runtime / name
    return browser if browser.is_absolute() and browser.is_file() and browser.name.lower() in _BROWSER_COMMANDS else None


def network_browser_available():
    from packages.dynamic_workflow.kernel_settings import executable_digest

    browser = configured_browser("browser_offline")
    return browser is not None and executable_digest(browser) == NETWORK_BROWSER_SHA256


def _browser_session(browser, work):
    from packages.dynamic_workflow.stage_kernel import _stop

    script, output = work / "observer.cjs", work / "browser-output.txt"
    script.write_text(_ELECTRON, encoding="utf-8")
    keys = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "LANG", "LD_LIBRARY_PATH")
    env = {key:os.environ[key] for key in keys if key in os.environ}
    env.update(TMP=str(work), TEMP=str(work), TMPDIR=str(work), XDG_CONFIG_HOME=str(work),
               USERPROFILE=str(work), APPDATA=str(work), LOCALAPPDATA=str(work))
    process = subprocess.Popen([str(browser), str(script)], cwd=work.parent, env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if process.wait(timeout=35) != 0:
            raise ValueError("浏览器未返回完整的当次页面观察")
    finally:
        if process.poll() is None:
            _stop(process)
    data = output.read_bytes().strip()
    if not data or len(data) > MAX_HTML:
        raise ValueError("浏览器回执超出限制或为空")
    return json.loads(data)


def _observe_once(browser, scratch, document, expected, transition=None):
    directory = Path(tempfile.mkdtemp(dir=scratch, prefix="browser-observe-"))
    try:
        setup = expected
        if transition:
            (directory / "observe.html").write_text(_network_wrapper(), encoding="utf-8")
            (directory / "subject.html").write_text(document, encoding="utf-8")
            (directory / "prepare.js").write_text(_PREPARE, encoding="utf-8")
            setup = {"text":expected,"transition":transition,"viewer":_VIEWER,"subject":_SUBJECT,"csp":_NETWORK_CSP,
                     "chromium":_NETWORK_CHROMIUM_VERSION,"policy":_NETWORK_POLICY}
        else:
            (directory / "observe.html").write_text(_wrapper(document), encoding="utf-8")
        (directory / "expected.json").write_text(json.dumps(setup), encoding="utf-8")
        return _browser_session(browser, directory)
    finally:
        for attempt in range(20):
            try:
                shutil.rmtree(directory)
                break
            except OSError as error:
                if attempt == 19:
                    raise ValueError("浏览器临时上下文未完全退出") from error
                time.sleep(0.25)


def _read_browser(root, document, expected, transition=None):
    from packages.dynamic_workflow.kernel_settings import executable_digest

    browser = configured_browser(transition)
    if not browser:
        if transition:
            raise ValueError("缺少已验证的动态浏览器观察环境，请改用与工况匹配的人工观察")
        raise ValueError("未找到 Cirven 的受信任 Chromium 运行环境")
    approved_binary = executable_digest(browser)
    if transition and approved_binary != NETWORK_BROWSER_SHA256:
        raise ValueError("浏览器版本没有当前出站隔离凭证，请改用与工况匹配的人工观察")
    scratch = os.environ.get("CIRVEN_WORKFLOW_BROWSER_SCRATCH") or root
    try:
        try:
            observed = _observe_once(browser, scratch, document, expected, transition)
        except subprocess.TimeoutExpired:
            # Retry only after the read-only worker exited and its directory was removed.
            observed = _observe_once(browser, scratch, document, expected, transition)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as error:
        raise ValueError("无法取得受信任浏览器观察，请检查浏览器和已审 HTML") from error
    if not approved_binary or executable_digest(browser) != approved_binary:
        raise ValueError("浏览器执行文件版本改变，请重新执行观察")
    if not _valid_browser_result(expected, observed, transition):
        raise ValueError("浏览器未能确认当次页面的稳定文字绘制")
    return {"source":_NETWORK_SOURCE if transition else _SOURCE,"browser_sha256":approved_binary,"result":observed}


def run_browser_display(ctx, case_id, action_id):
    from packages.dynamic_workflow.kernel_settings import home
    from packages.dynamic_workflow.stage_assertions import action_digest
    from packages.dynamic_workflow.stage_suite import _reserve
    from packages.dynamic_workflow.stage_workspace import _file, _record, ledger

    if ctx.get("kind") != "testing" or "run_check" not in ctx.get("capabilities", {}).get("tools", []):
        raise ValueError("仅已授权测试节点可执行浏览器观察")
    cases = ctx.get("approved_by_kind", {}).get("cases", {}).get("items", [])
    rows = [case for case in cases if case["id"] == case_id]
    matches = [action for action in rows[0].get("actions", []) if action["id"] == action_id] if len(rows) == 1 else []
    if len(matches) != 1 or matches[0]["method"] != METHOD or not browser_action_valid(matches[0]):
        raise ValueError("仅可运行本节点已审浏览器动作")
    action = matches[0]
    target = ctx.get("approved_subjects", {}).get(action["path"])
    with ledger(ctx["_data_dir"]) as db:
        name, digest, raw = _file(db,ctx,action["path"])
    if not target or (target.get("path"),target.get("sha256")) != (name,digest) or name != action["path"]:
        raise ValueError("浏览器观察必须使用唯一已审 HTML 原件")
    binding = dict(case_id=case_id, method=METHOD, action_id=action_id,
                   action_sha256=action_digest(action), path=name, sha256=digest, browser_subject=target)
    dispatch = _reserve(ctx, dispatch=dict(**binding, exit_code=None, status="unconfirmed",
                                          detail="浏览器观察已开始，尚未取得可信回执"))
    if len(raw) > MAX_HTML:
        raise ValueError("待测单文件 HTML 超出浏览器观察限制")
    try:
        document = raw.decode("utf-8")
    except UnicodeError as error:
        raise ValueError("待测单文件 HTML 须使用 UTF-8") from error
    if transition := action.get("transition"):
        proof = _read_browser(home(ctx["_data_dir"]), document, action["expected"], transition)
    else:
        _check_static(document)
        proof = _read_browser(home(ctx["_data_dir"]), document, action["expected"])
    passed = observation_matches(action, proof["result"])
    with ledger(ctx["_data_dir"]) as db:
        db.execute("BEGIN IMMEDIATE")
        current_name, current_digest, _ = _file(db,ctx,action["path"])
        if (current_name,current_digest) != (name,digest):
            raise ValueError("浏览器观察期间待测文件已变化，请按原审批复测")
        return _record(db, ctx, "check", **binding, browser_dispatch_id=dispatch["id"],
                       browser_observation=proof, exit_code=int(not passed), status="passed" if passed else "failed")
