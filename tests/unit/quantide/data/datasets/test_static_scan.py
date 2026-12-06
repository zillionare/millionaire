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
    # R-03 bumped the scan: strict quantide.* allowlist and bypass bans invalidate old PASSes.
    from quantide.data.datasets.wind_tunnel import CHECKER_VERSION

    assert SCAN_VERSION == "1.2.0"
    assert SCAN_VERSION in CHECKER_VERSION
    assert CHECKER_VERSION != "1.0.0"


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


@pytest.mark.parametrize(
    "source",
    [
        "from quantide.service.strategy_market import sample_root, read_sample_frame\n",
        "import quantide\nx = quantide.service.strategy_market.read_sample_frame\n",
        "import quantide as q\n",
        "from quantide import service\n",
        "import quantide.data.datasets.ports\nx = quantide.data.datasets.samples.read_sample\n",
        "import quantide.data.datasets.ports\npkg = quantide.data.datasets\n",
        "import quantide.data.datasets.ports\ngetattr(quantide, 'service')\n",
        "from . import samples\n",
        "import sys\nx = sys.modules['quantide.data.datasets.samples']\n",
        "import sys as s\nx = s.modules['quantide.data.datasets.samples']\n",
        "from sys import modules\n",
        "import sys\nx = getattr(sys, 'modules', {})\n",
        "getattr(__builtins__, '__import__')('quantide')\n",
        "__builtins__['__import__']('quantide')\n",
        "import builtins as b\nb.__import__('quantide')\n",
        "from builtins import eval as e\n",
        "from builtins import getattr as g\n",
        "import importlib.util as iu\n",
        "from importlib.util import spec_from_file_location as s\n",
        "from importlib import util as u\n",
        "compile('x = 1', '<s>', 'exec')\n",
    ],
)
def test_allowlist_and_bypass_vectors_are_rejected(source: str) -> None:
    """R-03: non-allowlisted quantide.* imports and bypass tricks are rejected."""
    result = scan_source(source)
    assert not result.ok


@pytest.mark.parametrize(
    "source",
    [
        "from quantide.data.datasets.ports import DatasetCapability, ProviderPlugin\n",
        "from quantide.data.datasets.schema import empty_frame\n",
        "from quantide.data.datasets.errors import EmptyResponseError, NotSupportedError\n",
        "import quantide.data.datasets.ports\nx = quantide.data.datasets.ports.DatasetCapability\n",
        "import quantide.data.datasets.ports as ports\n",
        "import re\np = re.compile(r'abc')\n",
        "import sys\nplat = sys.platform\n",
    ],
)
def test_allowlisted_sdk_imports_and_safe_stdlib_are_allowed(source: str) -> None:
    """R-03: allowlisted SDK modules and benign stdlib patterns pass."""
    result = scan_source(source)
    assert result.ok


def test_provider_template_and_doc_example_pass_static_scan() -> None:
    """R-03: the generated provider template and docs example pass static scan."""
    from pathlib import Path
    import re

    from quantide.service.provider_cli import _TEMPLATE

    template_source = _TEMPLATE.format(
        provider_id="demo_st",
        capabilities='        DatasetCapability(dataset="st_status", markets=("SH", "SZ")),',
    )
    assert scan_source(template_source).ok

    doc_path = Path(__file__).resolve().parents[5] / "docs" / "data-providers.md"
    doc_text = doc_path.read_text(encoding="utf-8")
    match = re.search(r"```python\n(.*?)\n```", doc_text, re.DOTALL)
    assert match is not None
    assert scan_source(match.group(1)).ok
