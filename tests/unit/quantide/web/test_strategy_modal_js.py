"""Executable contract for the shared strategy modal script.

The strategy pages include ``strategy-modal.js`` from both the layout and the
modal partial, and hx-boost navigation re-executes it on every visit.  The
document-level Escape/backdrop handlers must therefore bind once, ignore
overlays owned by another script, and never remove a node outside
``#modal-container``.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[4] / "quantide/web/static/strategy-modal.js"

_NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const script = fs.readFileSync(process.argv[2], 'utf8');

function assert(condition, message) {
  if (!condition) { console.error('ASSERT: ' + message); process.exit(1); }
}

class El {
  constructor(tag, attrs) {
    this.tagName = tag.toUpperCase();
    this.attrs = Object.assign({}, attrs || {});
    this.children = [];
    this.parent = null;
    this.innerHTML = '';
  }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  }
  hasAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); }
  getClientRects() { return [{}]; }
  contains(other) {
    let current = other;
    while (current) {
      if (current === this) { return true; }
      current = current.parent;
    }
    return false;
  }
  closest(selector) {
    let current = this;
    while (current) {
      if (current.hasAttribute && current.hasAttribute(selector.replace(/[\[\]]/g, ''))) {
        return current;
      }
      current = current.parent;
    }
    return null;
  }
  appendChild(child) {
    child.parent = this;
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  addEventListener(type, handler) { this.events = this.events || {}; this.events[type] = handler; }
  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) { this.children.splice(index, 1); }
    child.parent = null;
    child.parentNode = null;
    return child;
  }
}

const listeners = {};
const overlays = [];

const modalContainer = new El('div', { id: 'modal-container' });
const document = {
  body: new El('body', {}),
  getElementById: (id) => (id === 'modal-container' ? modalContainer : null),
  querySelectorAll: (selector) =>
    selector === '.q-modal-overlay, .backtest-dialog-overlay' ? overlays.slice() : [],
  addEventListener: (type, handler) => { listeners[type] = handler; },
};
const window = {};
const context = {
  window, document, console, JSON, Set, Array, String, Boolean, requestAnimationFrame: () => {},
};

vm.runInNewContext(script, context);
vm.runInNewContext(script, context);
assert(Object.keys(listeners).sort().join(',') === 'click,keydown', 'listeners bound more than once');

// A self-managed overlay (the factor-combination dialog) must survive Escape.
const ownDialog = new El('div', { class: 'q-modal-overlay', 'data-q-self-managed': '1' });
document.body.appendChild(ownDialog);
overlays.push(ownDialog);
listeners.keydown({ key: 'Escape' });
assert(document.body.children.includes(ownDialog), 'self-managed overlay was removed');

// A hidden overlay must not be closed either.
const hidden = new El('div', { class: 'q-modal-overlay', hidden: '' });
hidden.getClientRects = () => [];
document.body.appendChild(hidden);
overlays.push(hidden);
listeners.keydown({ key: 'Escape' });
assert(document.body.children.includes(hidden), 'hidden overlay was removed');

// A normal overlay outside the modal container is removed once.
const plain = new El('div', { class: 'q-modal-overlay' });
document.body.appendChild(plain);
overlays.push(plain);
listeners.keydown({ key: 'Escape' });
assert(!document.body.children.includes(plain), 'normal overlay was not closed');
listeners.keydown({ key: 'Escape' });
assert(document.body.children.includes(ownDialog), 'second Escape reached the owned dialog');

// A backdrop click on a self-managed overlay is ignored as well.
listeners.click({ target: ownDialog });
assert(document.body.children.includes(ownDialog), 'backdrop click removed the owned dialog');

console.log('ok');
"""


def test_strategy_modal_binds_once_and_keeps_owned_dialogs(tmp_path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the strategy modal script")

    script_path = tmp_path / "strategy-modal.js"
    harness_path = tmp_path / "harness.js"
    script_path.write_text(_SCRIPT_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    harness_path.write_text(_NODE_HARNESS, encoding="utf-8")

    result = subprocess.run(
        [node, str(harness_path), str(script_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok" in result.stdout
