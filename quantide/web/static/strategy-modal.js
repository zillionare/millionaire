(function () {
            // The strategy pages include this script more than once (layout +
            // modal partial), so guard the document-level listeners.
            if (window.__qStrategyModalBound) {
                return;
            }
            window.__qStrategyModalBound = true;

            function modalContainer() {
                return document.getElementById('modal-container');
            }

            function modalElement(root) {
                if (!root) {
                    return null;
                }
                return root.querySelector('[data-uk-modal], .uk-modal');
            }

            function modalApi(element) {
                if (!element || !window.UIkit || typeof window.UIkit.modal !== 'function') {
                    return null;
                }
                return window.UIkit.modal(element);
            }

            function hideCurrentModal() {
                var container = modalContainer();
                var element = modalElement(container);
                var api = modalApi(element);
                if (api) {
                    api.hide();
                }
            }

            // Overlays that another script owns (the factor-combination wizard
            // keeps its own Escape/backdrop handling) must never be removed by
            // this global handler: removing the node loses the dialog until the
            // page is reloaded.
            function isSelfManaged(overlay) {
                if (!overlay || !overlay.hasAttribute) {
                    return false;
                }
                return (
                    overlay.hasAttribute('data-q-self-managed') ||
                    (overlay.closest && !!overlay.closest('[data-q-self-managed]'))
                );
            }

            function isVisible(overlay) {
                if (!overlay) {
                    return false;
                }
                if (overlay.hasAttribute && overlay.hasAttribute('hidden')) {
                    return false;
                }
                if (overlay.getClientRects && overlay.getClientRects().length === 0) {
                    return false;
                }
                var style = window.getComputedStyle ? window.getComputedStyle(overlay) : null;
                return !style || (style.display !== 'none' && style.visibility !== 'hidden');
            }

            function closeOverlay(overlay) {
                var container = modalContainer();
                if (overlay && container && container.contains(overlay)) {
                    hideCurrentModal();
                    container.innerHTML = '';
                    return;
                }
                if (overlay && overlay.parentNode) {
                    overlay.parentNode.removeChild(overlay);
                }
            }

            function clearModalContainer() {
                var container = modalContainer();
                if (!container) {
                    return;
                }
                hideCurrentModal();
                container.innerHTML = '';
            }

            function showInsertedModal(root) {
                var api = modalApi(modalElement(root));
                if (api) {
                    api.show();
                }
                requestAnimationFrame(function () {
                    if (window.__tradeKlineResize) window.__tradeKlineResize();
                });
            }

            window.closeStrategyModal = clearModalContainer;

            // Close on backdrop click and Escape. The overlay itself is the
            // outermost node, so a click on it (not on the dialog body) closes.
            document.addEventListener('click', function (event) {
                var target = event.target;
                if (
                    !target ||
                    !target.classList ||
                    (!target.classList.contains('q-modal-overlay') &&
                        !target.classList.contains('backtest-dialog-overlay'))
                ) {
                    return;
                }
                if (isSelfManaged(target) || !isVisible(target)) {
                    return;
                }
                closeOverlay(target);
            });

            document.addEventListener('keydown', function (event) {
                if (event.key !== 'Escape' && event.key !== 'Esc') {
                    return;
                }
                var overlays = document.querySelectorAll(
                    '.q-modal-overlay, .backtest-dialog-overlay'
                );
                for (var i = overlays.length - 1; i >= 0; i--) {
                    var overlay = overlays[i];
                    if (isSelfManaged(overlay) || !isVisible(overlay)) {
                        continue;
                    }
                    closeOverlay(overlay);
                    return;
                }
            });

            document.body.addEventListener('htmx:beforeSwap', function (event) {
                if (event.target && event.target.id === 'modal-container') {
                    hideCurrentModal();
                }
            });

            document.body.addEventListener('htmx:afterSwap', function (event) {
                if (event.target && event.target.id === 'modal-container') {
                    showInsertedModal(event.target);
                }
            });
        })();
