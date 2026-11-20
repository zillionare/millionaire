"""Execute the model-combobox script against a small real DOM stub."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from quantide.web.pages.ai_config_views import _AI_MODELS_SCRIPT

_NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const script = fs.readFileSync(process.argv[2], 'utf8');

function assert(condition, message) {
  if (!condition) { console.error('ASSERT: ' + message); process.exit(1); }
}
function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

class ClassList {
  constructor() { this.values = new Set(); }
  toggle(name, enabled) {
    if (enabled) { this.values.add(name); } else { this.values.delete(name); }
  }
  contains(name) { return this.values.has(name); }
}

class El {
  constructor(tag, attrs) {
    this.tagName = tag.toUpperCase();
    this.attrs = Object.assign({}, attrs || {});
    this.dataset = {};
    this.children = [];
    this.parent = null;
    this.value = this.attrs.value || '';
    this.placeholder = '';
    this.textContent = '';
    this.innerHTML = '';
    this.classList = new ClassList();
  }
  appendChild(child) { child.parent = this; this.children.push(child); return child; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null; }
  addEventListener(type, callback) {
    this.listeners = this.listeners || {};
    (this.listeners[type] = this.listeners[type] || []).push(callback);
  }
  closest(selector) {
    let current = this;
    while (current) {
      if (matches(current, selector)) { return current; }
      current = current.parent;
    }
    return null;
  }
  contains(candidate) {
    let current = candidate;
    while (current) {
      if (current === this) { return true; }
      current = current.parent;
    }
    return false;
  }
  querySelector(selector) { return descendants(this).find((el) => matches(el, selector)) || null; }
  querySelectorAll(selector) { return descendants(this).filter((el) => matches(el, selector)); }
}

function descendants(root) {
  const out = [];
  const walk = (el) => {
    for (const child of el.children) { out.push(child); walk(child); }
  };
  walk(root);
  return out;
}
function matches(el, selector) {
  if (selector === 'form') { return el.tagName === 'FORM'; }
  const bare = selector.match(/^([a-z]+)\[([\w-]+)\]$/);
  if (bare) { return el.tagName === bare[1].toUpperCase() && Object.hasOwn(el.attrs, bare[2]); }
  const attr = selector.match(/^\[([\w-]+)(?:="([^"]*)")?\]$/);
  if (!attr) { return false; }
  if (!Object.hasOwn(el.attrs, attr[1])) { return false; }
  return attr[2] === undefined || String(el.attrs[attr[1]]) === attr[2];
}

function makeEnvironment(factory) {
  const form = new El('form');
  const base = new El('input', { name: 'base_url', value: '' });
  const key = new El('input', { name: 'api_key', value: '', 'data-has-saved-key': 'false' });
  const root = new El('div', { 'data-models-action': '/system/ai/models' });
  const model = new El('input', { 'data-ai-model-input': 'true' });
  const panel = new El('div', { 'data-ai-model-panel': 'true' });
  const status = new El('p', { 'data-ai-model-status': 'true' });
  root.appendChild(model); root.appendChild(panel); root.appendChild(status);
  form.appendChild(base); form.appendChild(key); form.appendChild(root);

  const calls = [];
  const fetch = (url, options) => {
    const index = calls.length;
    calls.push({ url: url, options: options });
    const payload = factory && index < factory.length
      ? factory[index]
      : { ok: true, models: ['model-' + index] };
    return Promise.resolve(payload).then((value) => ({ json: async () => value }));
  };
  const document = {
    addEventListener: () => {},
    querySelectorAll: (selector) => (matches(root, selector) ? [root] : []),
    createElement: (tag) => new El(tag),
  };
  const window = {};
  const context = {
    window, document, fetch, FormData: class { constructor(form) { this.form = form; } },
    AbortController, setTimeout, clearTimeout, console, Math, JSON, Promise,
  };
  vm.runInNewContext(script, context);
  return { window, root, base, key, model, panel, status, calls };
}

(async () => {
  const first = makeEnvironment();
  assert(first.window.aiModelComboReady, 'script did not initialize');
  assert(first.status.textContent.indexOf('填写 Base URL') >= 0, 'initial hint missing');

  first.base.value = 'https://api.example.com/v1';
  first.key.value = 'sk-plain-secret';
  first.window.aiModelMaybeFetch(first.base);
  await sleep(30);

  assert(first.calls.length === 1, 'base/key change did not trigger the fetch');
  assert(first.root.dataset.models.indexOf('m1') >= 0 || first.root.dataset.models.indexOf('model-0') >= 0,
    'models were not stored');
  assert(JSON.stringify(first.root.dataset).indexOf('sk-plain-secret') < 0,
    'plaintext key leaked into DOM dataset');

  first.key.value = 'sk-second-secret';
  first.window.aiModelKeyInput(first.key);
  assert(!first.root.dataset.models, 'old candidates survived a key switch');
  assert(!first.root.dataset.modelsKey, 'old candidate digest survived a key switch');
  await sleep(400);
  assert(first.calls.length === 2, 'debounced fetch did not run after key switch');
  assert(JSON.stringify(first.root.dataset).indexOf('sk-second-secret') < 0,
    'plaintext key leaked after key switch');

  const saved = makeEnvironment();
  saved.key.setAttribute('data-has-saved-key', 'true');
  saved.key.setAttribute('data-saved-base-url', 'https://old.example.com/v1');
  saved.base.value = 'https://old.example.com/v1';
  saved.window.aiModelMaybeFetch(saved.base);
  await sleep(30);
  assert(saved.calls.length === 1, 'same-address saved key was not reused');

  saved.base.value = 'https://new.example.com/v1';
  saved.window.aiModelMaybeFetch(saved.base);
  await sleep(30);
  assert(saved.calls.length === 1, 'saved key was sent to a different address');
  assert(saved.status.textContent.indexOf('重新输入 API Key') >= 0,
    'changed-address status did not ask for a new key');

  let resolveStale;
  const stale = makeEnvironment([
    { ok: true, models: ['old-model'] },
    new Promise((resolve) => { resolveStale = resolve; }),
  ]);
  stale.base.value = 'https://old.example.com/v1';
  stale.key.value = 'sk-old';
  stale.window.aiModelMaybeFetch(stale.base);
  await sleep(30);
  assert(stale.root.dataset.models.indexOf('old-model') >= 0, 'initial models missing');

  stale.base.value = 'https://new.example.com/v1';
  stale.key.value = 'sk-new';
  stale.window.aiModelConfigInput(stale.base);
  stale.window.aiModelMaybeFetch(stale.base);
  assert(stale.calls.length === 2, 'new address did not start a request');

  stale.key.value = 'sk-newer';
  stale.window.aiModelKeyInput(stale.key);
  resolveStale({ ok: true, models: ['stale-model'] });
  await sleep(50);
  assert(!stale.root.dataset.models || stale.root.dataset.models.indexOf('stale-model') < 0,
    'stale response repopulated candidates');
  assert(!JSON.stringify(stale.root.dataset).includes('sk-'),
    'plaintext key leaked from stale request');

  console.log('ok');
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
"""


def test_model_combobox_script_uses_config_fields_and_invalidates_stale_responses(
    tmp_path: Path,
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the combobox script")

    script_path = tmp_path / "ai_models.js"
    harness_path = tmp_path / "harness.js"
    script_path.write_text(_AI_MODELS_SCRIPT, encoding="utf-8")
    harness_path.write_text(_NODE_HARNESS, encoding="utf-8")

    result = subprocess.run(
        [node, str(harness_path), str(script_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok" in result.stdout
