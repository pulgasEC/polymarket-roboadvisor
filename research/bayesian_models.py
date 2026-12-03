"""Bayesian model implementations for Polymarket movement prediction.

Provides:
- BayesianNeuralNetwork: Multi-layer perceptron with Gaussian weight priors and MC-dropout posterior sampling.
- BARTRegressor: Bayesian Additive Regression Trees with Gaussian shrinkage leaf priors and residual backfitting.
- BayesianRidgeModel: Exact Gaussian-prior Bayesian linear regression.
- BayesianEnsemble: Uncertainty-weighted Bayesian Model Average combining BART, BNN, and Bayesian Ridge.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass

import numpy as np
from sklearn.base import BaseEstimator, RegressorMixin
from sklearn.linear_model import BayesianRidge
from sklearn.preprocessing import StandardScaler
from sklearn.tree import DecisionTreeRegressor


@dataclass
class BayesianPrediction:
    mean: np.ndarray
    std: np.ndarray
    snr: np.ndarray  # Signal-to-noise ratio: |mean| / (std + 1e-6)


class BayesianNeuralNetwork(BaseEstimator, RegressorMixin):
    """Bayesian MLP with MC-Dropout and Gaussian weight priors."""

    def __init__(
        self,
        hidden_dims: tuple[int, ...] = (32, 16),
        dropout_rate: float = 0.1,
        weight_decay: float = 1e-6,
        learning_rate: float = 0.001,
        epochs: int = 40,
        batch_size: int = 256,
        mc_samples: int = 50,
        random_state: int = 0,
    ) -> None:
        self.hidden_dims = hidden_dims
        self.dropout_rate = dropout_rate
        self.weight_decay = weight_decay
        self.learning_rate = learning_rate
        self.epochs = epochs
        self.batch_size = batch_size
        self.mc_samples = mc_samples
        self.random_state = random_state
        self.weights_: list[np.ndarray] = []
        self.biases_: list[np.ndarray] = []
        self.scaler_: StandardScaler = StandardScaler()

    def fit(self, X: np.ndarray, y: np.ndarray) -> BayesianNeuralNetwork:
        rng = np.random.default_rng(self.random_state)
        X_scaled = self.scaler_.fit_transform(X)
        y_vec = np.asarray(y, dtype=float).ravel()
        n_samples, n_features = X_scaled.shape

        dims = [n_features, *self.hidden_dims, 1]
        self.weights_ = []
        self.biases_ = []
        for d_in, d_out in zip(dims[:-1], dims[1:], strict=True):
            # He / Kaiming normal initialization under Gaussian prior
            std = np.sqrt(2.0 / d_in)
            self.weights_.append(rng.normal(0, std, size=(d_in, d_out)))
            self.biases_.append(np.zeros((1, d_out)))

        # Adam optimizer state
        m_w = [np.zeros_like(w) for w in self.weights_]
        v_w = [np.zeros_like(w) for w in self.weights_]
        m_b = [np.zeros_like(b) for b in self.biases_]
        v_b = [np.zeros_like(b) for b in self.biases_]
        beta1, beta2, eps = 0.9, 0.999, 1e-8
        t_step = 0

        indices = np.arange(n_samples)
        for _ in range(self.epochs):
            rng.shuffle(indices)
            for start in range(0, n_samples, self.batch_size):
                end = min(start + self.batch_size, n_samples)
                batch_idx = indices[start:end]
                X_batch = X_scaled[batch_idx]
                y_batch = y_vec[batch_idx, None]
                cur_batch_size = len(batch_idx)

                # Forward pass with dropout
                activations = [X_batch]
                masks = []
                for i in range(len(self.weights_) - 1):
                    z = activations[-1] @ self.weights_[i] + self.biases_[i]
                    a = np.maximum(0, z)  # ReLU
                    mask = (rng.uniform(size=a.shape) > self.dropout_rate) / (1.0 - self.dropout_rate)
                    masks.append(mask)
                    activations.append(a * mask)

                # Output layer (linear)
                y_pred = activations[-1] @ self.weights_[-1] + self.biases_[-1]
                loss_grad = (2.0 / cur_batch_size) * (y_pred - y_batch)

                # Backward pass
                grad_w = []
                grad_b = []
                delta = loss_grad
                for i in reversed(range(len(self.weights_))):
                    gw = activations[i].T @ delta + self.weight_decay * self.weights_[i]
                    gb = np.sum(delta, axis=0, keepdims=True)
                    grad_w.insert(0, gw)
                    grad_b.insert(0, gb)
                    if i > 0:
                        delta = (delta @ self.weights_[i].T) * masks[i - 1] * (activations[i] > 0)

                # Adam parameter update
                t_step += 1
                for i in range(len(self.weights_)):
                    m_w[i] = beta1 * m_w[i] + (1 - beta1) * grad_w[i]
                    v_w[i] = beta2 * v_w[i] + (1 - beta2) * (grad_w[i] ** 2)
                    m_hat_w = m_w[i] / (1 - beta1**t_step)
                    v_hat_w = v_w[i] / (1 - beta2**t_step)
                    self.weights_[i] -= self.learning_rate * m_hat_w / (np.sqrt(v_hat_w) + eps)

                    m_b[i] = beta1 * m_b[i] + (1 - beta1) * grad_b[i]
                    v_b[i] = beta2 * v_b[i] + (1 - beta2) * (grad_b[i] ** 2)
                    m_hat_b = m_b[i] / (1 - beta1**t_step)
                    v_hat_b = v_b[i] / (1 - beta2**t_step)
                    self.biases_[i] -= self.learning_rate * m_hat_b / (np.sqrt(v_hat_b) + eps)

        return self

    def predict_posterior(self, X: np.ndarray) -> BayesianPrediction:
        """Draw MC-dropout posterior samples and return mean and epistemic std."""
        X_scaled = self.scaler_.transform(X)
        rng = np.random.default_rng(self.random_state + 1000)
        samples = []
        for _ in range(self.mc_samples):
            a = X_scaled
            for i in range(len(self.weights_) - 1):
                z = a @ self.weights_[i] + self.biases_[i]
                mask = (rng.uniform(size=z.shape) > self.dropout_rate) / (1.0 - self.dropout_rate)
                a = np.maximum(0, z) * mask
            y_s = (a @ self.weights_[-1] + self.biases_[-1]).ravel()
            samples.append(y_s)

        samples_arr = np.asarray(samples, dtype=float)
        mean = np.mean(samples_arr, axis=0)
        std = np.std(samples_arr, axis=0)
        snr = np.abs(mean) / (std + 1e-6)
        return BayesianPrediction(mean=mean, std=std, snr=snr)

    def predict(self, X: np.ndarray) -> np.ndarray:
        return self.predict_posterior(X).mean


class BARTRegressor(BaseEstimator, RegressorMixin):
    """Bayesian Additive Regression Trees with Gaussian leaf shrinkage and backfitting."""

    def __init__(
        self,
        n_trees: int = 50,
        max_depth: int = 2,
        k: float = 2.0,  # Chipman prior parameter: 95% of leaf prior within +/- k * sigma_mu
        learning_rate: float = 0.05,
        n_mcmc_samples: int = 30,
        max_fit_samples: int | None = 50000,
        random_state: int = 0,
    ) -> None:
        self.n_trees = n_trees
        self.max_depth = max_depth
        self.k = k
        self.learning_rate = learning_rate
        self.n_mcmc_samples = n_mcmc_samples
        self.max_fit_samples = max_fit_samples
        self.random_state = random_state
        self.trees_: list[list[DecisionTreeRegressor]] = []
        self.scaler_: StandardScaler = StandardScaler()

    def fit(self, X: np.ndarray, y: np.ndarray) -> BARTRegressor:
        rng = np.random.default_rng(self.random_state)
        X_scaled = self.scaler_.fit_transform(X)
        y_vec = np.asarray(y, dtype=float).ravel()
        n_samples = len(y_vec)

        # Base trees
        current_trees = [
            DecisionTreeRegressor(
                max_depth=self.max_depth,
                min_samples_leaf=30,
                random_state=int(rng.integers(0, 1000000)),
            )
            for _ in range(self.n_trees)
        ]
        predictions = np.zeros((self.n_trees, n_samples))
        total_pred = np.zeros(n_samples)

        self.trees_ = []
        # Burn-in and posterior sampling
        total_iters = 20 + self.n_mcmc_samples
        for it in range(total_iters):
            if self.max_fit_samples is not None and n_samples > self.max_fit_samples:
                sub_idx = rng.choice(n_samples, size=self.max_fit_samples, replace=False)
                X_fit = X_scaled[sub_idx]
            else:
                sub_idx = None
                X_fit = X_scaled

            for m in range(self.n_trees):
                if sub_idx is not None:
                    residual = y_vec[sub_idx] - (total_pred[sub_idx] - predictions[m, sub_idx])
                else:
                    residual = y_vec - (total_pred - predictions[m])

                tree = DecisionTreeRegressor(
                    max_depth=self.max_depth,
                    min_samples_leaf=30,
                    random_state=int(rng.integers(0, 1000000)),
                )
                tree.fit(X_fit, residual)
                shrunk_pred = self.learning_rate * tree.predict(X_scaled)
                total_pred += shrunk_pred - predictions[m]
                predictions[m] = shrunk_pred
                current_trees[m] = tree

            if it >= 20:  # Collect posterior tree samples with leaf shrinkage baked in
                tree_sample = []
                for t in current_trees:
                    t_shrunk = copy.deepcopy(t)
                    t_shrunk.tree_.value[:] *= self.learning_rate
                    tree_sample.append(t_shrunk)
                self.trees_.append(tree_sample)

        return self

    def predict_posterior(self, X: np.ndarray) -> BayesianPrediction:
        X_scaled = self.scaler_.transform(X)
        # Validate/convert once (float32, as each tree's own check would) instead of once per tree:
        # with hundreds of trees the per-call input checks dominated serving time.
        X32 = np.ascontiguousarray(X_scaled, dtype=np.float32)
        sample_preds = []
        for tree_set in self.trees_:
            per_tree = np.asarray([t.predict(X32, check_input=False) for t in tree_set])  # (trees, rows)
            # Reduce each row over its own contiguous values: every row gets bit-for-bit the result of
            # predicting it alone, whatever the batch size (a column-wise sum adds in another order).
            sample_preds.append(np.ascontiguousarray(per_tree.T).sum(axis=1))

        if not sample_preds:
            return BayesianPrediction(np.zeros(len(X)), np.zeros(len(X)), np.zeros(len(X)))

        samples_by_row = np.ascontiguousarray(np.asarray(sample_preds, dtype=float).T)  # (rows, samples)
        mean = np.mean(samples_by_row, axis=1)
        std = np.std(samples_by_row, axis=1)
        snr = np.abs(mean) / (std + 1e-6)
        return BayesianPrediction(mean=mean, std=std, snr=snr)

    def predict(self, X: np.ndarray) -> np.ndarray:
        return self.predict_posterior(X).mean


class BayesianRidgeModel(BaseEstimator, RegressorMixin):
    """Standardized exact Bayesian Linear Regression with marginal likelihood estimation."""

    def __init__(self, alpha_1: float = 1e-6, alpha_2: float = 1e-6, lambda_1: float = 1e-6, lambda_2: float = 1e-6) -> None:
        self.alpha_1 = alpha_1
        self.alpha_2 = alpha_2
        self.lambda_1 = lambda_1
        self.lambda_2 = lambda_2
        self.scaler_: StandardScaler = StandardScaler()
        self.model_: BayesianRidge = BayesianRidge(
            alpha_1=alpha_1, alpha_2=alpha_2, lambda_1=lambda_1, lambda_2=lambda_2,
        )

    def fit(self, X: np.ndarray, y: np.ndarray) -> BayesianRidgeModel:
        X_scaled = self.scaler_.fit_transform(X)
        self.model_.fit(X_scaled, y)
        return self

    def predict_posterior(self, X: np.ndarray) -> BayesianPrediction:
        X_scaled = self.scaler_.transform(X)
        mean, std = self.model_.predict(X_scaled, return_std=True)
        snr = np.abs(mean) / (std + 1e-6)
        return BayesianPrediction(mean=mean, std=std, snr=snr)

    def predict(self, X: np.ndarray) -> np.ndarray:
        return self.predict_posterior(X).mean


class BayesianEnsemble(BaseEstimator, RegressorMixin):
    """Bayesian Model Average (BMA) weighting BART, BNN, and Bayesian Ridge by inverse variance."""

    def __init__(self, random_state: int = 0) -> None:
        self.random_state = random_state
        self.bart = BARTRegressor(n_trees=30, max_depth=2, random_state=random_state)
        self.bnn = BayesianNeuralNetwork(hidden_dims=(32, 16), epochs=30, random_state=random_state)
        self.bridge = BayesianRidgeModel()

    def fit(self, X: np.ndarray, y: np.ndarray) -> BayesianEnsemble:
        self.bart.fit(X, y)
        self.bnn.fit(X, y)
        self.bridge.fit(X, y)
        return self

    def predict_posterior(self, X: np.ndarray) -> BayesianPrediction:
        p_bart = self.bart.predict_posterior(X)
        p_bnn = self.bnn.predict_posterior(X)
        p_bridge = self.bridge.predict_posterior(X)

        # Inverse-variance weighting
        w_bart = 1.0 / (p_bart.std**2 + 1e-5)
        w_bnn = 1.0 / (p_bnn.std**2 + 1e-5)
        w_bridge = 1.0 / (p_bridge.std**2 + 1e-5)
        w_total = w_bart + w_bnn + w_bridge

        mean = (w_bart * p_bart.mean + w_bnn * p_bnn.mean + w_bridge * p_bridge.mean) / w_total
        # Combined posterior standard deviation accounting for epistemic spread
        var = (w_bart * (p_bart.std**2 + (p_bart.mean - mean)**2) +
               w_bnn * (p_bnn.std**2 + (p_bnn.mean - mean)**2) +
               w_bridge * (p_bridge.std**2 + (p_bridge.mean - mean)**2)) / w_total
        std = np.sqrt(np.maximum(0.0, var))
        snr = np.abs(mean) / (std + 1e-6)
        return BayesianPrediction(mean=mean, std=std, snr=snr)

    def predict(self, X: np.ndarray) -> np.ndarray:
        return self.predict_posterior(X).mean
