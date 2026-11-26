"""Static scan: a provider must not carry the answer key or read it by path."""

from __future__ import annotations

import textwrap

import pytest

from quantide.data.datasets.static_scan import (
    MAX_LITERAL_ELEMENTS,
    SCAN_VERSION,
    scan_file,
    scan_source,
)


def test_clean_provider_has_no_findings():
    source = textwrap.dedent(
        """
        from quantide.data.datasets.schema import empty_frame


        def read(request):
            return empty_frame(request.dataset)
        """
    )
    assert scan_source(source).ok


def test_sample_path_literal_is_rejected():
    result = scan_source('PATH = "assets/samples/v2/bars_1d.parquet"\n')
    assert not result.ok
    assert result.findings[0].code == "sample_path"


def test_sample_path_with_windows_separator_is_rejected():
    result = scan_source('PATH = "samples\\\\v2\\\\bars_1d.parquet"\n')
    assert not result.ok
    assert result.findings[0].code == "sample_path"


@pytest.mark.parametrize("wrapper", ["{{{}}}", "[{}]", "({})", "{{{}}}"])
def test_an_oversized_literal_collection_is_rejected(wrapper):
    elements = ", ".join(str(index) for index in range(MAX_LITERAL_ELEMENTS + 1))
    body = wrapper.format(elements) if wrapper != "{{{}}}" else "{" + elements + "}"
    result = scan_source(f"TABLE = {body}\n")
    assert not result.ok
    assert result.findings[0].code == "large_literal"
    assert str(MAX_LITERAL_ELEMENTS) in result.findings[0].message


def test_a_literal_at_the_limit_is_allowed():
    elements = ", ".join(str(index) for index in range(MAX_LITERAL_ELEMENTS))
    result = scan_source(f"FIELDS = ({elements})\n")
    assert result.ok


def test_a_syntax_error_is_a_finding_not_an_exception():
    result = scan_source("def broken(:\n")
    assert not result.ok
    assert result.findings[0].code == "syntax_error"


def test_scan_file_reads_disk(tmp_path):
    path = tmp_path / "provider.py"
    path.write_text('ROWS = "samples/v2"\n', encoding="utf-8")
    assert scan_file(path).findings[0].code == "sample_path"


def test_scan_file_reports_an_unreadable_target(tmp_path):
    result = scan_file(tmp_path / "missing.py")
    assert not result.ok
    assert result.findings[0].code == "unreadable"


def test_scan_version_is_stable_and_recorded():
    # R-03 bumped the scan: imports of the answer key and dynamic exec now fail.
    assert SCAN_VERSION == "1.1.0"


@pytest.mark.parametrize(
    "source",
    [
        "from quantide.data.datasets.samples import read_sample\n",
        "from quantide.data.datasets.wind_tunnel import compare\n",
        "from quantide.data.datasets import samples\n",
        "from quantide.data.datasets.registry import load_registry\n",
        "import quantide.data.datasets.compare\n",
        "import importlib\n",
    ],
)
def test_answer_key_imports_are_rejected(source):
    """R-03: a provider cannot import the sample/comparison modules."""
    result = scan_source(source)
    assert not result.ok
    assert result.findings[0].code == "answer_key_import"


@pytest.mark.parametrize(
    "source",
    [
        "value = __import__('quantide.data.datasets.samples')\n",
        "exec(compile('x = 1', '<s>', 'exec'))\n",
        "result = eval('1 + 1')\n",
        "import builtins\nresult = builtins.__import__('os')\n",
    ],
)
def test_dynamic_execution_is_rejected(source):
    """R-03: a provider cannot turn a string into code to dodge the import ban."""
    result = scan_source(source)
    assert not result.ok
    assert result.findings[0].code == "dynamic_exec"


def test_a_provider_that_copies_the_answer_is_fail() -> None:
    """R-03 acceptance: a provider that reads the sample API is a static FAIL."""
    source = textwrap.dedent(
        """
        from quantide.data.datasets.samples import read_sample


        def read(request):
            return read_sample(request.dataset)
        """
    )
    result = scan_source(source)
    assert not result.ok
    assert result.findings[0].code == "answer_key_import"
