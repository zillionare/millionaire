"""Daily attribution must retain the full cross-section for scoring and ranking."""

from unittest.mock import Mock

import numpy as np
import pytest

from quantide.strategies.example._ml_explanation import _model_attribution


def test_single_asset_attribution_matches_full_treeshap() -> None:
    lgb = pytest.importorskip("lightgbm")
    x = np.random.default_rng(42).normal(size=(96, 4))
    model = lgb.LGBMRegressor(n_estimators=12, n_jobs=1, verbosity=-1)
    model.fit(x, 2 * x[:, 0] - x[:, 1] ** 2)
    raw = model.predict(x)
    index = 57
    reference = model.predict(x, pred_contrib=True)[index]
    scale = raw.std() + 1e-6

    monitored = Mock(wraps=model)
    result = _model_attribution(monitored, "LightGBM", x, index)

    assert result is not None
    np.testing.assert_allclose(result.scores, (raw - raw.mean()) / scale)
    np.testing.assert_allclose(result.contributions, reference[:-1] / scale)
    assert result.baseline == pytest.approx((reference[-1] - raw.mean()) / scale)
    assert result.baseline + result.contributions.sum() == pytest.approx(result.scores[index])
    calls = [c for c in monitored.predict.call_args_list if c.kwargs.get("pred_contrib")]
    assert len(calls) == 1
    np.testing.assert_array_equal(calls[0].args[0], x[[index]])
