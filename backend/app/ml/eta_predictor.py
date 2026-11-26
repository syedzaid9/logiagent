from datetime import datetime, timedelta
from typing import Dict, Any
import numpy as np
from app.core.logging_config import logger

try:
    from sklearn.ensemble import RandomForestRegressor
    from sklearn.metrics import mean_absolute_error, r2_score
    from sklearn.model_selection import train_test_split
    SKLEARN_AVAILABLE = True
except ImportError:
    SKLEARN_AVAILABLE = False

TRAFFIC_SPEED_FACTORS = {"Light": 1.1, "Moderate": 0.95, "Heavy": 0.70, "Severe Congestion": 0.45}
WEATHER_SPEED_FACTORS = {"Clear": 1.0, "Rain": 0.90, "Fog": 0.85, "Snow": 0.70, "Storm": 0.55}
TRAFFIC_ORDINAL = {"Light": 0.0, "Moderate": 1.0, "Heavy": 2.0, "Severe Congestion": 3.0}
WEATHER_ORDINAL = {"Clear": 0.0, "Rain": 1.0, "Fog": 1.5, "Snow": 2.5, "Storm": 3.5}


class ETAPredictor:
    """
    ML-assisted ETA prediction engine combining RandomForest speed estimation
    with deterministic FMCSA rest-stop compliance and safe physical speed bounds.
    """

    def __init__(self) -> None:
        self._speed_model = None
        self.model_metrics: Dict[str, Any] = {
            "algorithm": "heuristic_fallback",
            "sklearn_enabled": False,
            "limitations": "sklearn unavailable; running physics-based speed heuristic.",
        }
        if SKLEARN_AVAILABLE:
            self._train_model()

    def _train_model(self) -> None:
        rng = np.random.default_rng(7)
        n = 500
        dists = rng.uniform(25.0, 1500.0, n)
        t_ord = rng.choice([0.0, 1.0, 2.0, 3.0], size=n, p=[0.25, 0.40, 0.25, 0.10])
        w_ord = rng.choice([0.0, 1.0, 1.5, 2.5, 3.5], size=n, p=[0.45, 0.25, 0.12, 0.10, 0.08])
        delays = rng.uniform(0.0, 90.0, n)

        t_fac = np.select([t_ord == 0.0, t_ord == 1.0, t_ord == 2.0, t_ord == 3.0], [1.1, 0.95, 0.70, 0.45], 0.95)
        w_fac = np.select([w_ord == 0.0, w_ord == 1.0, w_ord == 1.5, w_ord == 2.5, w_ord == 3.5], [1.0, 0.90, 0.85, 0.70, 0.55], 1.0)
        # Longer corridors sustain marginally faster interstate cruise speeds when congestion is low
        cruise_bonus = np.where(t_ord <= 1.0, np.minimum(5.0, dists / 250.0), 0.0)
        y_speed = np.clip(70.0 * t_fac * w_fac + cruise_bonus + rng.normal(0.0, 1.8, n), 20.0, 95.0)

        X = np.column_stack([dists, t_ord, w_ord, delays])
        X_train, X_test, y_train, y_test = train_test_split(X, y_speed, test_size=0.2, random_state=7)

        rf = RandomForestRegressor(n_estimators=60, max_depth=8, random_state=7)
        rf.fit(X_train, y_train)
        preds = np.clip(rf.predict(X_test), 20.0, 95.0)

        self._speed_model = rf
        self.model_metrics = {
            "algorithm": "RandomForestRegressor (effective speed km/h) + FMCSA rest-stop schedule",
            "sklearn_enabled": True,
            "training_samples": int(len(X_train)),
            "validation_samples": int(len(X_test)),
            "data_source": "domain-calibrated synthetic corridor speed profile",
            "held_out_mae_kmh": round(float(mean_absolute_error(y_test, preds)), 2),
            "held_out_r2": round(float(r2_score(y_test, preds)), 3),
            "features": ["remaining_distance_km", "traffic_ordinal", "weather_ordinal", "current_delay_min"],
            "limitations": "Effective highway speed calibrated to synthetic profiles; lacks live GPS probe speed history.",
        }
        logger.info(
            f"[ETAPredictor] Trained RandomForestRegressor (test MAE={self.model_metrics['held_out_mae_kmh']} km/h, "
            f"R2={self.model_metrics['held_out_r2']})"
        )

    def predict_eta(
        self,
        current_time: datetime,
        remaining_distance_km: float,
        traffic_condition: str = "Moderate",
        weather_condition: str = "Clear",
        current_delay_min: int = 0,
    ) -> Dict[str, Any]:
        safe_dist = max(0.0, float(remaining_distance_km or 0.0))
        safe_delay = max(0, int(current_delay_min or 0))

        if self._speed_model is not None:
            t_ord = TRAFFIC_ORDINAL.get(traffic_condition, 1.0)
            w_ord = WEATHER_ORDINAL.get(weather_condition, 0.0)
            feats = np.array([[safe_dist, t_ord, w_ord, float(safe_delay)]], dtype=float)
            raw_speed = float(self._speed_model.predict(feats)[0])
            effective_speed = min(95.0, max(20.0, raw_speed))
            engine = "sklearn_random_forest"
        else:
            speed_factor = TRAFFIC_SPEED_FACTORS.get(traffic_condition, 0.95) * WEATHER_SPEED_FACTORS.get(weather_condition, 1.0)
            effective_speed = min(95.0, max(20.0, 70.0 * speed_factor))
            engine = "heuristic_fallback"

        driving_hours = safe_dist / effective_speed if effective_speed > 0 else 0.0
        driving_minutes = max(1, int(round(driving_hours * 60))) if safe_dist > 0 else 0

        # Mandatory FMCSA rest stops (30 min every 4.5 hours of driving)
        rest_stop_minutes = int((driving_hours // 4.5) * 30)
        total_duration_minutes = driving_minutes + rest_stop_minutes + safe_delay
        calculated_eta = current_time + timedelta(minutes=total_duration_minutes)

        return {
            "effective_speed_kmh": round(effective_speed, 1),
            "driving_minutes": driving_minutes,
            "rest_stop_minutes": rest_stop_minutes,
            "delay_minutes": safe_delay,
            "total_duration_minutes": total_duration_minutes,
            "predicted_eta": calculated_eta.isoformat(),
            "formatted_eta": calculated_eta.strftime("%Y-%m-%d %H:%M UTC"),
            "model_engine": engine,
        }


eta_predictor = ETAPredictor()
