from __future__ import annotations

import numpy as np

from research.bayesian_models import (
    BARTRegressor,
    BayesianEnsemble,
    BayesianNeuralNetwork,
    BayesianRidgeModel,
)


def _synthetic_data(n_samples: int = 100, n_features: int = 11):
    rng = np.random.default_rng(42)
    X = rng.normal(size=(n_samples, n_features))
    true_w = rng.normal(size=n_features)
    y = X @ true_w + rng.normal(scale=0.1, size=n_samples)
    return X, y


def test_bayesian_neural_network_fit_and_posterior() -> None:
    X, y = _synthetic_data(80, 11)
    bnn = BayesianNeuralNetwork(hidden_dims=(16, 8), epochs=10, mc_samples=15, random_state=42)
    bnn.fit(X, y)

    pred = bnn.predict_posterior(X[:10])
    assert len(pred.mean) == 10
    assert len(pred.std) == 10
    assert np.all(pred.std >= 0)
    assert np.all(np.isfinite(pred.mean))
    assert np.all(np.isfinite(pred.std))


def test_bart_regressor_fit_and_posterior() -> None:
    X, y = _synthetic_data(80, 11)
    bart = BARTRegressor(n_trees=10, max_depth=2, n_mcmc_samples=10, random_state=42)
    bart.fit(X, y)

    pred = bart.predict_posterior(X[:10])
    assert len(pred.mean) == 10
    assert len(pred.std) == 10
    assert np.all(np.isfinite(pred.mean))


def test_bayesian_ridge_fit_and_posterior() -> None:
    X, y = _synthetic_data(80, 11)
    bridge = BayesianRidgeModel()
    bridge.fit(X, y)

    pred = bridge.predict_posterior(X[:10])
    assert len(pred.mean) == 10
    assert len(pred.std) == 10
    assert np.all(pred.std >= 0)
    assert np.all(np.isfinite(pred.mean))


def test_bayesian_ensemble_fit_and_posterior() -> None:
    X, y = _synthetic_data(60, 11)
    ensemble = BayesianEnsemble(random_state=42)
    ensemble.bart.n_trees = 5
    ensemble.bart.n_mcmc_samples = 5
    ensemble.bnn.epochs = 5
    ensemble.bnn.mc_samples = 10
    ensemble.fit(X, y)

    pred = ensemble.predict_posterior(X[:10])
    assert len(pred.mean) == 10
    assert len(pred.std) == 10
    assert np.all(pred.std >= 0)
    assert np.all(np.isfinite(pred.mean))
