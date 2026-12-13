"""Executable contract for the studio Markdown renderer.

The renderer runs in the browser, so its security properties are pinned with a
Node harness that loads the real script plus the vendored Markdown engine.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[4]
_SCRIPT_PATH = _ROOT / "quantide/web/static/studio-markdown.js"
_ENGINE_PATH = _ROOT / "quantide/web/static/vendor/markdown-it-14.1.0.min.js"

_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

function assert(cond, msg) { if (!cond) { console.error('ASSERT: ' + msg); process.exit(1); } }

function El(tag) {
  this.tagName = String(tag || '').toUpperCase();
  this.children = [];
  this.attributes = {};
  this.style = {};
  this.listeners = {};
  this._text = '';
}
El.prototype.setAttribute = function (name, value) { this.attributes[name] = String(value); };
El.prototype.getAttribute = function (name) {
  return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
};
El.prototype.hasAttribute = function (name) { return Object.prototype.hasOwnProperty.call(this.attributes, name); };
El.prototype.removeAttribute = function (name) { delete this.attributes[name]; };
El.prototype.appendChild = function (child) { this.children.push(child); child.parentNode = this; return child; };
El.prototype.addEventListener = function () {};
Object.defineProperty(El.prototype, 'textContent', {
  get() { return this._text; },
  set(value) { this._text = String(value); },
});

const document = {
  readyState: 'complete',
  head: new El('head'),
  body: new El('body'),
  createElement: (tag) => new El(tag),
  addEventListener() {},
  querySelectorAll() { return []; },
};
const window = { document, console, Promise, Date, setTimeout, clearTimeout };
window.window = window;
const sandbox = window;
sandbox.self = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox, { filename: 'studio-markdown.js' });
vm.runInContext(fs.readFileSync(process.argv[3], 'utf8'), sandbox, { filename: 'markdown-it.min.js' });

const studio = window.StudioMarkdown;
assert(studio && typeof studio.render === 'function', 'render exposed');
const internals = studio._internals;

let html = studio.render('# 标题\n\n| a | b |\n|---|---|\n| 1 | 2 |\n');
assert(html.indexOf('<h1>标题</h1>') !== -1, 'heading rendered');
assert(html.indexOf('<table>') !== -1, 'table rendered');

html = studio.render('<script>alert(1)</script>');
assert(html.indexOf('<script>') === -1, 'raw html not emitted');
assert(html.indexOf('&lt;script&gt;') !== -1, 'raw html escaped');

html = studio.render('[x](javascript:alert(1))');
assert(html.indexOf('href="javascript') === -1, 'javascript link blocked');
assert(html.indexOf('<a ') === -1, 'javascript link not clickable');

html = studio.render('[x](ftp://example.com/a)');
assert(html.indexOf('data-blocked-link') !== -1, 'unsafe scheme flagged');
assert(html.indexOf('href="ftp:') === -1, 'unsafe scheme link removed');

html = studio.render('[ok](https://example.com/a)');
assert(html.indexOf('href="https://example.com/a"') !== -1, 'safe link kept');
assert(html.indexOf('rel="noopener noreferrer"') !== -1, 'safe link noopener');
assert(html.indexOf('target="_blank"') !== -1, 'safe link new tab');

html = studio.render('![pic](https://evil.example/x.png)');
assert(html.indexOf('<img') === -1, 'images not fetched');
assert(html.indexOf('studio-image-blocked') !== -1, 'image placeholder');

html = studio.render('```mermaid\ngraph TD; A-->B\n```');
assert(html.indexOf('studio-diagram') !== -1, 'mermaid placeholder');
assert(html.indexOf('graph TD') !== -1, 'mermaid source kept');
assert(html.indexOf('<svg') === -1, 'mermaid not rendered on the server');

html = studio.render('```python\nx = 1\n```');
assert(html.indexOf('language-python') !== -1, 'code language kept');
assert(html.indexOf('x = 1') !== -1, 'code content kept');

assert(internals.safeUrl('https://a.b/c') === 'https://a.b/c', 'https allowed');
assert(internals.safeUrl('mailto:a@b.c') === 'mailto:a@b.c', 'mailto allowed');
assert(internals.safeUrl('javascript:alert(1)') === null, 'javascript blocked');
assert(internals.safeUrl('data:text/html,<script>') === null, 'data blocked');
assert(internals.safeUrl('//evil.example/x') === null, 'protocol-relative blocked');
assert(internals.safeUrl('/factors/studio/') === '/factors/studio/', 'relative allowed');

const frame = internals.diagramFrame('<svg viewBox="0 0 20 10"><text>A</text></svg>');
assert(frame.tagName === 'IFRAME', 'diagram frame is an iframe');
assert(frame.getAttribute('sandbox') === '', 'diagram frame sandbox is empty');
assert(frame.getAttribute('referrerpolicy') === 'no-referrer', 'no referrer');
const srcdoc = frame.srcdoc || '';
assert(srcdoc.indexOf("default-src 'none'") !== -1, 'diagram CSP default-src none');
assert(srcdoc.indexOf("script-src 'none'") !== -1, 'diagram CSP blocks script');
assert(srcdoc.indexOf("connect-src 'none'") !== -1, 'diagram CSP blocks network');
assert(srcdoc.indexOf('http://') === -1 && srcdoc.indexOf('https://') === -1, 'diagram document offline');
assert(srcdoc.indexOf('<text>A</text>') !== -1, 'diagram svg retained');
assert(internals.viewBoxSize('<svg viewBox="0 0 10 20"></svg>').height === 20, 'viewBox height');

// Mermaid itself must parse the untrusted source only inside the sandbox.
const renderer = internals.rendererFrame();
assert(renderer.tagName === 'IFRAME', 'renderer frame is an iframe');
assert(renderer.getAttribute('sandbox') === 'allow-scripts', 'renderer is an opaque origin');
assert(renderer.getAttribute('sandbox').indexOf('allow-same-origin') === -1, 'renderer cannot touch app origin');
assert(renderer.getAttribute('referrerpolicy') === 'no-referrer', 'renderer sends no referrer');
const rendererDoc = internals.rendererDocument('window.__bundle = 1;', [
  { id: 'job-1', nonce: 'nonce-1', source: 'graph TD; A-->B </script><img src=x onerror=alert(1)>' },
]);
assert(rendererDoc.indexOf('window.__bundle = 1;') !== -1, 'trusted bundle inlined in renderer');
assert(rendererDoc.indexOf("default-src 'none'") !== -1, 'renderer CSP default-src none');
assert(rendererDoc.indexOf("connect-src 'none'") !== -1, 'renderer CSP blocks network');
assert(rendererDoc.indexOf("frame-src 'none'") !== -1, 'renderer CSP blocks frames');
assert(rendererDoc.indexOf('parent.postMessage') !== -1, 'renderer reports back by postMessage');
// The job payload is JSON with markup characters escaped: the untrusted source
// can never terminate the script element or become live markup.
assert(rendererDoc.indexOf('</script><img') === -1, 'untrusted source cannot close the script');
assert(rendererDoc.indexOf('<img') === -1, 'untrusted source is not markup');
assert(rendererDoc.indexOf('\\u003c/script\\u003e') !== -1, 'source is JSON-escaped data');
assert(rendererDoc.indexOf('job-1') !== -1, 'diagram job travels in the renderer payload');
assert(rendererDoc.indexOf('graph TD; A--\\u003eB') !== -1, 'diagram source is JSON data, not markup');
// A bundle that could break out of its script element is refused outright.
let refused = false;
try { internals.rendererDocument('x</script><script>alert(1)</script>'); } catch (error) { refused = true; }
assert(refused, 'an inline-unsafe bundle is rejected');
// Rendered SVG is stripped of script and handlers before it is displayed.
const dirty = internals.sanitizeSvg('<svg><script>alert(1)<\/script><a onclick="x()">A</a></svg>');
assert(dirty.indexOf('<script') === -1, 'svg script removed');
assert(dirty.indexOf('onclick') === -1, 'svg event handler removed');
assert(dirty.indexOf('<a>A</a>') !== -1, 'svg content retained');

console.log('ok');
"""


def test_studio_markdown_renderer_is_safe_and_offline(tmp_path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the studio Markdown renderer")

    harness = tmp_path / "studio-markdown-harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    result = subprocess.run(
        [node, str(harness), str(_SCRIPT_PATH), str(_ENGINE_PATH)],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok" in result.stdout
