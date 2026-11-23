"""执行共享因子选择器脚本，验证第 3 步红字错误会被及时清除。"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from quantide.web.components.factor_picker import PICKER_SCRIPT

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
    this.dataset = {};
    this.children = [];
    this.parent = null;
    this.value = this.attrs.value || '';
    this.textContent = '';
    this.hidden = Object.prototype.hasOwnProperty.call(this.attrs, 'hidden');
    this.checked = false;
    this.disabled = false;
  }
  appendChild(child) { child.parent = this; this.children.push(child); return child; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
  }
  closest(selector) {
    let current = this;
    while (current) {
      if (matches(current, selector)) { return current; }
      current = current.parent;
    }
    return null;
  }
  querySelector(selector) {
    return descendants(this).find((el) => matches(el, selector)) || null;
  }
  querySelectorAll(selector) {
    return descendants(this).filter((el) => matches(el, selector));
  }
  scrollIntoView() {}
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
  let rest = selector;
  let checked = false;
  if (rest.endsWith(':checked')) {
    checked = true;
    rest = rest.slice(0, -':checked'.length);
  }
  if (checked && !el.checked) { return false; }
  const tag = rest.match(/^([a-zA-Z]+)/);
  if (tag) {
    if (el.tagName !== tag[1].toUpperCase()) { return false; }
    rest = rest.slice(tag[1].length);
  }
  const attrRe = /\[([\w-]+)(?:="([^"]*)")?\]/g;
  let consumed = 0;
  let found;
  while ((found = attrRe.exec(rest)) !== null) {
    consumed += found[0].length;
    if (!Object.prototype.hasOwnProperty.call(el.attrs, found[1])) { return false; }
    if (found[2] !== undefined && String(el.attrs[found[1]]) !== found[2]) { return false; }
  }
  return consumed === rest.length;
}

function makePicker() {
  const picker = new El('div', { 'data-factor-picker': '1' });
  const preset = new El('select', { 'data-factor-preset': '1' });
  const box = new El('input', { type: 'checkbox', value: 'ma20' });
  const hint = new El('p', { 'data-factor-locked-hint': '1', hidden: '' });
  const error = new El('p', { 'data-factor-error': '1', hidden: '' });
  picker.appendChild(preset);
  picker.appendChild(box);
  picker.appendChild(hint);
  picker.appendChild(error);
  return { picker, preset, box, hint, error };
}

const document = { querySelectorAll: () => [] };
const window = {};
vm.runInNewContext(script, {
  window, document, console, JSON, Set, Array, String, Boolean,
});

const message = '请选择一个因子组合，或至少勾选一个因子。';

// 未选择时校验失败并显示中文红字。
let env = makePicker();
assert(window.qFactorPickerValidate(env.picker, message) === false, 'empty picker passed');
assert(env.error.hidden === false, 'error stayed hidden');
assert(env.error.textContent === message, 'wrong validation message');

// 勾选合法因子后，旧红字必须立即消失，不需要再触发校验。
env.box.checked = true;
window.qFactorPickerChanged(env.box);
assert(env.error.hidden === true, 'stale error not hidden on change');
assert(env.error.textContent === '', 'stale error text not cleared on change');

// 通过校验的分支同样清除红字。
assert(window.qFactorPickerValidate(env.picker, message) === true, 'selection rejected');

// 选择因子组合后，旧红字也要消失，并且手选框被禁用。
env = makePicker();
assert(window.qFactorPickerValidate(env.picker, message) === false, 'empty picker passed');
env.preset.value = 'combo_1';
window.qFactorPickerPreset(env.preset);
assert(env.error.hidden === true, 'stale error not hidden after preset selection');
assert(env.box.disabled === true, 'manual checkbox not locked by preset');
assert(env.hint.hidden === false, 'locked hint not shown');
assert(window.qFactorPickerValidate(env.picker, message) === true, 'preset rejected');

// 切回“不使用组合”后，手选框恢复可用。
env.preset.value = '';
window.qFactorPickerPreset(env.preset);
assert(env.box.disabled === false, 'manual checkbox stayed disabled');
assert(env.hint.hidden === true, 'locked hint stayed visible');

console.log('ok');
"""


def test_factor_picker_clears_stale_error_when_selection_becomes_valid(tmp_path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the factor-picker script")

    script_path = tmp_path / "factor_picker.js"
    harness_path = tmp_path / "harness.js"
    script_path.write_text(PICKER_SCRIPT, encoding="utf-8")
    harness_path.write_text(_NODE_HARNESS, encoding="utf-8")

    result = subprocess.run(
        [node, str(harness_path), str(script_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok" in result.stdout
