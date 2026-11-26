from datetime import datetime, timedelta
from typing import List, Dict, Any
import numpy as np
from app.core.logging_config import logger

try:
    from sklearn.linear_model import Ridge
    from sklearn.metrics import mean_absolute_error, root_mean_squared_error
    SKLEARN_AVAILABLE = True
except ImportError:
    SKLEARN_AVAILABLE = False

DOW_MULTIPLIERS = [1.15, 1.10, 1.05, 1.12, 1.25, 0.70, 0.40]


class DemandForecaster:
    """
    Time-series demand forecasting module using Ridge regression with day-of-week
    seasonality encoding and chronological train/validation split (no future leakage).
    """

    def __init__(self) -> None:
        self._model = None
        self._residual_std: float = 0.08
        self.model_metrics: Dict[str, Any] = {
            "algorithm": "seasonal_multiplier_fallback",
            "sklearn_enabled": False,
            "limitations": "sklearn unavailable; running day-of-week seasonal multiplier.",
        }
        if SKLEARN_AVAILABLE:
            self._train_model()

    def _build_features(self, dow: int, day_index: float, base_ratio: float = 1.0) -> np.ndarray:
        one_hot = [1.0 if i == dow else 0.0 for i in range(7)]
        return np.array(one_hot + [day_index / 180.0, base_ratio], dtype=float)

    def _train_model(self) -> None:
        rng = np.random.default_rng(99)
        n_days = 180
        X_rows = []
        y_ratios = []
        for idx in range(n_days):
            dow = idx % 7
            # Subtle upward volume trend + weekday seasonality + observational noise
            ratio = DOW_MULTIPLIERS[dow] * (1.0 + (idx / 180.0) * 0.08) + rng.normal(0.0, 0.045)
            X_rows.append(self._build_features(dow, float(idx), 1.0))
            y_ratios.append(max(0.25, ratio))

        X = np.vstack(X_rows)
        y = np.array(y_ratios, dtype=float)

        # Chronological split: first 80% past days train, last 20% future days test (zero leakage)
        split_idx = int(n_days * 0.8)
        X_train, X_test = X[:split_idx], X[split_idx:]
        y_train, y_test = y[:split_idx], y[split_idx:]

        model = Ridge(alpha=1.0)
        model.fit(X_train, y_train)
        preds = np.clip(model.predict(X_test), 0.25, 2.0)

        self._model = model
        self._residual_std = max(0.06, float(np.std(y_test - preds)))
        self.model_metrics = {
            "algorithm": "RidgeRegression (chronological seasonal + trend encoder)",
            "sklearn_enabled": True,
            "training_days": int(split_idx),
            "validation_days": int(n_days - split_idx),
            "data_source": "synthetic 180-day weekday-seasonal logistics series",
            "held_out_mae_normalized_ratio": round(float(mean_absolute_error(y_test, preds)), 4),
            "held_out_rmse_normalized_ratio": round(float(root_mean_squared_error(y_test, preds)), 4),
            "features": ["dow_mon..dow_sun_onehot", "normalized_trend_index"],
            "limitations": "Normalized demand multiplier scaled by active baseline shipment volume; requires >=30 historical days in DB for live calibration.",
        }
        logger.info(
            f"[DemandForecaster] Trained chronological Ridge model (val MAE={self.model_metrics['held_out_mae_normalized_ratio']})"
        )

    def forecast_demand(self, base_volume: int = 42, days_ahead: int = 7) -> List[Dict[str, Any]]:
        safe_base = max(5, int(base_volume or 36))
        safe_days = max(1, min(30, int(days_ahead or 7)))
        forecasts = []
        now = datetime.utcnow()

        for i in range(1, safe_days + 1):
            target_date = now + timedelta(days=i)
            dow = target_date.weekday()

            if self._model is not None:
                feats = self._build_features(dow, float(180 + i), 1.0).reshape(1, -1)
                multiplier = float(np.clip(self._model.predict(feats)[0], 0.30, 1.80))
                margin_ratio = max(0.10, min(0.25, 1.5 * self._residual_std))
            else:
                multiplier = DOW_MULTIPLIERS[dow] * (1.0 + (i * 0.01))
                margin_ratio = 0.12

            predicted = max(1, int(round(safe_base * multiplier)))
            margin = max(1, int(round(predicted * margin_ratio)))

            forecasts.append({
                "date": target_date.strftime("%Y-%m-%d"),
                "day_name": target_date.strftime("%a"),
                "predicted_shipments": predicted,
                "lower_bound": max(1, predicted - margin),
                "upper_bound": predicted + margin,
                "expected_fleet_required": max(1, int(round(predicted * 0.75))),
                "model_engine": "sklearn_ridge" if self._model is not None else "seasonal_fallback",
            })

        return forecasts


demand_forecaster = DemandForecaster()
