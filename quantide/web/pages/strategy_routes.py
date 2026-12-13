"""Strategy routes."""

from fasthtml.common import *
from monsterui.all import *

from quantide.web.application import fast_app
from quantide.web.theme import AppTheme

strategy_app, rt = fast_app(hdrs=AppTheme.headers())


BENCHMARK_ASSET = "000300.SH"


TRADE_PAIRS_PAGE_SIZE = 50


#: One "每日持仓" page holds this many trading days; a day is never split.
POSITION_DAYS_PAGE_SIZE = 10


TRADE_SORT_BUY_TIME = "buy_time"


TRADE_SORT_RETURN = "return"


TRADE_SORT_DIRECTIONS = ("asc", "desc")


BACKTEST_REPORT_TABS = {
    "overview": "收益概述",
    "trades": "交易详情",
    "positions": "每日持仓",
    "logs": "日志输出",
}


STRATEGY_MODAL_CLOSE_JS = "closeStrategyModal()"


_MODAL_MAX_HEIGHTS = {
    "max-w-md": "max-h-[17.3rem]",
    "max-w-lg": "max-h-[19.8rem]",
    "max-w-xl": "max-h-[22.3rem]",
    "max-w-2xl": "max-h-[26rem]",
}


TRADE_PARAM_KEYS = (
    "fill_mode",
    "slippage",
    "horizon",
    "use_alpha_exit",
)

#: Legacy execution keys replaced by ``fill_mode``/``slippage`` in the wizard.
#: They stay readable by the runtime resolvers, so they must not be rendered as
#: ordinary strategy parameters where a user could edit them into conflict.
LEGACY_TRADE_KEYS = (
    "cheat_on_close",
    "fill_timing",
    "slippage_pct",
    "auction_epsilon",
)


TRADE_PARAM_LABELS = {
    "fill_mode": "成交模式",
    "slippage": "滑点",
    "horizon": "持有交易日",
    "use_alpha_exit": "启用 alpha 排名卖出",
    "commission": "佣金率(单边)",
    "stamp_duty": "印花税率(卖出)",
    "transfer_fee": "过户费率(双边)",
    "min_commission": "单笔最低佣金",
}


BROKER_FEE_PARAM_DEFAULTS = {
    "fill_mode": "next_open",
    "slippage": 0.001,
    "commission": 1e-4,
    "stamp_duty": 5e-4,
    "transfer_fee": 1e-5,
    "min_commission": 5.0,
}


BACKTEST_WIZARD_SCRIPT = """
(function () {
    function picker() {
        return document.querySelector('#strategy-modal [data-factor-picker]');
    }
    function syncUniverseParams() {
        var modal = document.querySelector('#strategy-modal');
        if (!modal) { return; }
        var select = modal.querySelector('select[name="param_universe_mode"]');
        if (!select) { return; }
        var mode = select.value;
        var groups = modal.querySelectorAll('[data-universe-only]');
        for (var i = 0; i < groups.length; i++) {
            var allowed = (groups[i].getAttribute('data-universe-only') || '').split(/\\s+/);
            var visible = allowed.indexOf(mode) !== -1;
            groups[i].hidden = !visible;
            var fields = groups[i].querySelectorAll('input, select, textarea');
            for (var j = 0; j < fields.length; j++) {
                fields[j].disabled = !visible;
            }
        }
    }
    window.syncUniverseParams = syncUniverseParams;
    function factorStepNumber() {
        var el = picker();
        var host = el ? el.closest('[data-bt-step]') : null;
        return host ? Number(host.getAttribute('data-bt-step')) : 0;
    }
    function factorDefaultsAllowed() {
        var el = picker();
        return Boolean(el && el.closest('[data-bt-features-optional="1"]'));
    }
    function showStep(step) {
        var fStep = factorStepNumber();
        if (
            fStep > 0 &&
            Number(step) > fStep &&
            picker() &&
            !factorDefaultsAllowed() &&
            !window.qFactorPickerValidate(picker())
        ) {
            return;
        }
        var steps = document.querySelectorAll('[data-bt-step]');
        for (var i = 0; i < steps.length; i++) {
            steps[i].classList.toggle(
                'hidden', steps[i].getAttribute('data-bt-step') !== String(step)
            );
        }
        var buttons = document.querySelectorAll('[data-bt-show]');
        for (var j = 0; j < buttons.length; j++) {
            buttons[j].classList.toggle(
                'hidden', buttons[j].getAttribute('data-bt-show') !== String(step)
            );
        }
        var indicator = document.getElementById('backtest-step-indicator');
        if (indicator) {
            var total = document.querySelectorAll('[data-bt-step]').length;
            indicator.textContent = '第 ' + step + ' / ' + total + ' 步';
        }
        var body = document.querySelector('.backtest-dialog__body');
        if (body) { body.scrollTop = 0; }
        syncUniverseParams();
    }
    window.backtestSubmit = function (button) {
        if (picker() && !factorDefaultsAllowed() && !window.qFactorPickerValidate(picker())) {
            return false;
        }
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
        button.textContent = '启动中...';
        return true;
    };
    window.showBacktestStep = showStep;
    if (!window.__qBacktestSubmitBound) {
        window.__qBacktestSubmitBound = true;
        document.addEventListener('htmx:beforeRequest', function (event) {
            var elt = event.detail && event.detail.elt;
            if (!elt || !elt.hasAttribute('data-bt-submit')) { return; }
            if (!window.backtestSubmit(elt)) { event.preventDefault(); }
        });
    }
    showStep(1);
})();
"""
