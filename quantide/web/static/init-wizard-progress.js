(function() {
                const progressBar = document.getElementById('sync-progress-bar');
                const stageText = document.getElementById('sync-stage');
                const statusText = document.getElementById('sync-status');
                const returnButton = document.getElementById('sync-return-button');
                const enterButton = document.getElementById('sync-enter-button');
                const minute30Text = document.getElementById('sync-minute30');
                const usageText = document.getElementById('sync-usage');

                function renderWizardError(message) {
                    const headerRegion = document.getElementById('wizard-header-region');
                    if (!headerRegion) {
                        return;
                    }
                    let errorNode = document.getElementById('wizard-download-error');
                    if (!errorNode) {
                        errorNode = document.createElement('div');
                        errorNode.id = 'wizard-download-error';
                        errorNode.className = 'mt-4 rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700';
                        headerRegion.appendChild(errorNode);
                    }
                    errorNode.textContent = message;
                }

                function showReturnButton() {
                    if (!returnButton) {
                        return;
                    }
                    returnButton.style.display = 'inline-flex';
                    returnButton.onclick = function() {
                        document.querySelector('.sync-dialog-container')?.remove();
                    };
                }

                function showEnterButton() {
                    if (!enterButton) {
                        return;
                    }
                    enterButton.style.display = 'inline-flex';
                    enterButton.onclick = function() {
                        window.location.href = '/init-wizard/complete';
                    };
                }

                function renderMinute30(payload) {
                    if (!payload || !payload.mode || payload.mode === 'none') {
                        return;
                    }
                    if (minute30Text) {
                        minute30Text.textContent = payload.message || '30 分钟线状态未知';
                    }
                    if (usageText) {
                        if (payload.usage) {
                            usageText.textContent = payload.usage;
                            usageText.classList.remove('hidden');
                        } else {
                            usageText.textContent = '';
                            usageText.classList.add('hidden');
                        }
                    }
                }

                // 创建 EventSource 连接
                const evtSource = new EventSource('/init-wizard/sync-progress');

                evtSource.onmessage = function(event) {
                    try {
                        const data = JSON.parse(event.data);

                        // 更新进度条
                        progressBar.style.width = data.progress + '%';
                        statusText.textContent = data.message || '等待同步进度...';
                        stageText.textContent = data.stage || '正在同步数据...';
                        renderMinute30(data.minute30);

                        const backgroundRunning = Boolean(
                            data.minute30 && data.minute30.running
                        );

                        // 主初始化完成；30 分钟线后台下载仍在进行时不谎报为已完成
                        if (data.completed) {
                            if (backgroundRunning) {
                                if (stageText) {
                                    stageText.textContent = '主初始化完成，30 分钟线仍在后台下载';
                                }
                                if (minute30Text) {
                                    minute30Text.textContent =
                                        '主初始化完成不代表 30 分钟线后台下载已完成，可继续使用系统或稍后查看。';
                                }
                                showEnterButton();
                            } else {
                                evtSource.close();
                                setTimeout(function() {
                                    window.location.href = '/init-wizard/complete';
                                }, 1000);
                            }
                        }

                        // 检查是否有错误
                        if (data.error) {
                            statusText.textContent = '同步失败: ' + data.error;
                            statusText.classList.add('text-red-500');
                            stageText.textContent = '同步失败';
                            renderWizardError('下载失败：' + data.error);
                            showReturnButton();
                            evtSource.close();
                        }
                    } catch (e) {
                        console.error('解析进度数据失败:', e);
                    }
                };

                evtSource.onerror = function(err) {
                    console.error('SSE 连接错误:', err);
                    statusText.textContent = '同步连接异常，请稍后重试';
                    statusText.classList.add('text-red-500');
                    stageText.textContent = '同步连接异常';
                    renderWizardError('下载失败：同步连接异常，请稍后重试');
                    showReturnButton();
                };
            })();
