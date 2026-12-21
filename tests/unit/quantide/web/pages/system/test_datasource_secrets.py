"""Web data-source page: generic custom credential card and admin-only mutations."""

from __future__ import annotations

import json

import lxml.html

from quantide.data.datasets import provider_secrets as secrets
from tests.e2e.support.auth_fixture import ensure_test_admin
from tests.e2e.support.system_settings_session import system_settings_e2e_session


def _seed_secret(name: str, value: str) -> None:
    secrets.save_secret(name, value)


def _page(client, query: str = "") -> lxml.html.HtmlElement:
    response = client.get("/system/datasource/" + query)
    assert response.status_code == 200
    return lxml.html.fromstring(response.text)


def test_datasource_page_renders_provider_secrets_card():
    with system_settings_e2e_session() as session:
        page = _page(session.client)
        assert page.get_element_by_id("provider-secrets") is not None
        text = page.text_content()
        assert "自定义数据源凭证" in text
        assert "env_requirements" in text
        assert "最小权限" in text
        assert 'action="/system/datasource/secrets/save"' in lxml.html.tostring(page, encoding="unicode")


def test_prefill_query_renders_empty_password_inputs_without_plaintext():
    with system_settings_e2e_session() as session:
        _seed_secret("MY_KEY", "super-secret-1111")
        page = _page(session.client, "?secret_names=MY_KEY,MY_SECRET,MY_KEY,bad-name#provider-secrets")
        text = page.text_content()
        assert "super-secret-1111" not in text and "super-secret-1111" not in lxml.html.tostring(
            page, encoding="unicode"
        )
        assert "AI 工坊正在等待以下凭证" in text
        key_input = page.get_element_by_id("provider-secret-MY_KEY")
        secret_input = page.get_element_by_id("provider-secret-MY_SECRET")
        assert key_input.get("type") == "password"
        assert secret_input.get("type") == "password"
        assert key_input.get("autocomplete") == "new-password"
        assert key_input.get("value") in (None, "")
        assert secret_input.get("value") in (None, "")
        assert not page.xpath('.//*[@id="provider-secret-bad-name"]')
        notice = page.xpath('.//*[@data-secret-prefill-form="1"]')[0]
        hidden = notice.xpath('.//input[@name="prefill_names"]/@value')[0]
        assert hidden == "MY_KEY,MY_SECRET"


def test_admin_batch_single_save_and_delete_without_echo():
    with system_settings_e2e_session() as session:
        client = session.client
        _seed_secret("OLD_KEY", "old-secret-value-0001")
        page = _page(client, "?secret_names=MY_KEY,MY_SECRET#provider-secrets")
        assert page.get_element_by_id("provider-secret-MY_KEY") is not None
        saved = client.post(
            "/system/datasource/secrets/save",
            data={
                "prefill_names": "MY_KEY,MY_SECRET",
                "secret_MY_KEY": "batch-secret-aaa111",
                "secret_MY_SECRET": "batch-secret-bbb222",
            },
        )
        assert saved.status_code == 200
        text = saved.text
        assert "已保存凭证" in text
        for plaintext in ("batch-secret-aaa111", "batch-secret-bbb222", "old-secret-value-0001"):
            assert plaintext not in text
        stored = secrets.load_secrets()
        assert stored["MY_KEY"] == "batch-secret-aaa111"
        assert stored["MY_SECRET"] == "batch-secret-bbb222"

        single = client.post(
            "/system/datasource/secrets/save",
            data={"secret_name": "SINGLE_KEY", "secret_value": "single-secret-ccc333"},
        )
        assert single.status_code == 200
        assert "single-secret-ccc333" not in single.text
        assert secrets.load_secrets()["SINGLE_KEY"] == "single-secret-ccc333"
        listing = lxml.html.fromstring(single.text)
        rows_text = listing.get_element_by_id("provider-secrets").text_content()
        assert "MY_KEY" in rows_text and "SINGLE_KEY" in rows_text
        # Masked only — the plaintext never appears.
        assert "batch-secret-aaa111" not in rows_text and "single-secret-ccc333" not in rows_text

        delete_buttons = listing.xpath(
            './/form[@action="/system/datasource/secrets/delete"]//button'
        )
        assert delete_buttons
        assert all(
            button.get("class") == "q-btn q-btn--sm q-btn--ghost" for button in delete_buttons
        )
        deleted = client.post(
            "/system/datasource/secrets/delete", data={"secret_name": "OLD_KEY"}
        )
        assert deleted.status_code == 200
        assert "已删除凭证：OLD_KEY" in deleted.text
        assert "OLD_KEY" not in secrets.load_secrets()


def test_invalid_or_empty_submission_reports_friendly_error():
    with system_settings_e2e_session() as session:
        client = session.client
        empty = client.post("/system/datasource/secrets/save", data={})
        assert empty.status_code == 200 and "请至少填写" in empty.text
        bad = client.post(
            "/system/datasource/secrets/save",
            data={"secret_name": "bad-name", "secret_value": "value-1234"},
        )
        assert bad.status_code == 200 and "凭证变量名" in bad.text
        assert secrets.load_secrets() == {}
        missing = client.post(
            "/system/datasource/secrets/delete", data={"secret_name": "UNKNOWN_KEY"}
        )
        assert missing.status_code == 200 and "未找到" in missing.text


def test_non_admin_sees_masked_only_and_mutations_are_forbidden():
    with system_settings_e2e_session() as session:
        _seed_secret("ADMIN_ONLY_KEY", "admin-secret-xyz789")
        ensure_test_admin(
            username="viewer", password="viewer123", email="viewer@example.com", role="user"
        )
        login = session.client.post(
            "/auth/login",
            data={"username": "viewer", "password": "viewer123", "redirect_to": "/system/datasource/"},
            follow_redirects=False,
        )
        assert login.status_code == 303
        page = lxml.html.fromstring(session.client.get("/system/datasource/").text)
        text = page.text_content()
        assert "ADMIN_ONLY_KEY" in text
        assert "admin-secret-xyz789" not in text
        assert not page.xpath('.//form[@action="/system/datasource/secrets/delete"]')
        assert not page.xpath('.//*[@data-secret-form="1"]')
        # A prefill link renders no editable batch form for a non-admin.
        pre = session.client.get("/system/datasource/?secret_names=MY_KEY#provider-secrets")
        assert "admin-secret-xyz789" not in pre.text
        assert not lxml.html.fromstring(pre.text).xpath('.//*[@data-secret-prefill-form="1"]')
        refused_save = session.client.post(
            "/system/datasource/secrets/save",
            data={"secret_name": "VIEWER_KEY", "secret_value": "viewer-secret-4444"},
        )
        assert refused_save.status_code == 403
        refused_delete = session.client.post(
            "/system/datasource/secrets/delete", data={"secret_name": "ADMIN_ONLY_KEY"}
        )
        assert refused_delete.status_code == 403
        assert "VIEWER_KEY" not in secrets.load_secrets()
        assert secrets.load_secrets()["ADMIN_ONLY_KEY"] == "admin-secret-xyz789"


def test_secret_file_is_atomic_0600_and_never_logged(caplog):
    import os
    import stat

    with system_settings_e2e_session() as session:
        saved = session.client.post(
            "/system/datasource/secrets/save",
            data={"secret_name": "LOG_CHECK_KEY", "secret_value": "log-check-secret-5555"},
        )
        assert saved.status_code == 200
        path = secrets.secrets_path()
        assert json.loads(path.read_text(encoding="utf-8"))["LOG_CHECK_KEY"] == "log-check-secret-5555"
        if os.name != "nt":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert "log-check-secret-5555" not in caplog.text
        assert "log-check-secret-5555" not in saved.text
