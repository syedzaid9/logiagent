from typing import Dict, Any, List
import numpy as np
from app.core.logging_config import logger

try:
    from sklearn.ensemble import GradientBoostingRegressor, GradientBoostingClassifier
    from sklearn.metrics import mean_absolute_error, roc_auc_score, accuracy_score
    from sklearn.model_selection import train_test_split
    SKLEARN_AVAILABLE = True
except ImportError:
    SKLEARN_AVAILABLE = False

TRAFFIC_MAP = {"Light": 0.0, "Moderate": 1.0, "Heavy": 2.0, "Severe Congestion": 3.0}
WEATHER_MAP = {"Clear": 0.0, "Rain": 1.0, "Fog": 1.5, "Snow": 2.5, "Storm": 3.5}


class DelayPredictor:
    """
    ML Delay Prediction Model for LogiAgent.
    Trains GradientBoosting models (risk score regression + delay probability classification)
    with a held-out 80/20 evaluation split and falls back to bounded domain scoring if sklearn is unavailable.
    """

    def __init__(self) -> None:
        self._reg = None
        self._clf = None
        self.model_metrics: Dict[str, Any] = {
            "algorithm": "heuristic_fallback",
            "sklearn_enabled": False,
            "limitations": "sklearn unavailable; running rule-based domain heuristic.",
        }
        if SKLEARN_AVAILABLE:
            self._train_models()

    def _encode_features(
        self,
        distance_km: float,
        current_delay_min: int,
        traffic_condition: str,
        weather_condition: str,
        driver_hos_remaining: float,
        historical_route_delay_avg: float,
    ) -> np.ndarray:
        t_lvl = TRAFFIC_MAP.get(traffic_condition, 1.0)
        w_lvl = WEATHER_MAP.get(weather_condition, 0.0)
        est_drive_hours = max(0.0, distance_km) / 65.0
        hos_deficit = max(0.0, est_drive_hours - max(0.0, driver_hos_remaining))
        return np.array([[
            max(0.0, float(distance_km)),
            max(0.0, float(current_delay_min)),
            t_lvl,
            w_lvl,
            max(0.0, float(driver_hos_remaining)),
            hos_deficit,
            max(0.0, float(historical_route_delay_avg)),
        ]], dtype=float)

    def _train_models(self) -> None:
        """Train supervised models on synthetic operational logistics telemetry with honest held-out split."""
        rng = np.random.default_rng(42)
        n_samples = 600
        distances = rng.uniform(40.0, 1400.0, n_samples)
        delays = rng.choice([0, 0, 0, 10, 20, 35, 50, 75, 110], size=n_samples) + rng.normal(0, 4, n_samples)
        delays = np.clip(delays, 0.0, 180.0)
        traffic_idx = rng.choice([0.0, 1.0, 2.0, 3.0], size=n_samples, p=[0.25, 0.40, 0.25, 0.10])
        weather_idx = rng.choice([0.0, 1.0, 1.5, 2.5, 3.5], size=n_samples, p=[0.45, 0.25, 0.12, 0.10, 0.08])
        hos = rng.uniform(1.0, 11.0, n_samples)
        hist_avg = rng.uniform(0.0, 45.0, n_samples)

        drive_hrs = distances / 65.0
        hos_deficit = np.maximum(0.0, drive_hrs - hos)

        X = np.column_stack([distances, delays, traffic_idx, weather_idx, hos, hos_deficit, hist_avg])

        # Target structural signal + realistic observational noise
        signal = (
            10.0
            + np.minimum(40.0, delays * 0.78)
            + traffic_idx * 12.5
            + weather_idx * 9.5
            + np.where(hos_deficit > 0.0, 24.0 + np.minimum(10.0, hos_deficit * 2.0), 0.0)
            + np.where(hist_avg > 25.0, 9.0, hist_avg * 0.15)
            + rng.normal(0.0, 3.5, n_samples)
        )
        y_score = np.clip(signal, 5.0, 100.0)
        y_delayed = (y_score >= 55.0).astype(int)

        X_train, X_test, y_s_train, y_s_test, y_c_train, y_c_test = train_test_split(
            X, y_score, y_delayed, test_size=0.2, random_state=42
        )

        reg = GradientBoostingRegressor(n_estimators=80, max_depth=3, learning_rate=0.08, random_state=42)
        reg.fit(X_train, y_s_train)
        s_pred = np.clip(reg.predict(X_test), 5.0, 100.0)

        clf = GradientBoostingClassifier(n_estimators=80, max_depth=3, learning_rate=0.08, random_state=42)
        clf.fit(X_train, y_c_train)
        c_proba = clf.predict_proba(X_test)[:, 1]
        c_pred = (c_proba >= 0.5).astype(int)

        self._reg = reg
        self._clf = clf
        self.model_metrics = {
            "algorithm": "GradientBoostingRegressor + GradientBoostingClassifier",
            "sklearn_enabled": True,
            "training_samples": int(len(X_train)),
            "validation_samples": int(len(X_test)),
            "data_source": "domain-calibrated synthetic telemetry (due to limited real historical rows)",
            "held_out_mae_score_points": round(float(mean_absolute_error(y_s_test, s_pred)), 2),
            "held_out_accuracy": round(float(accuracy_score(y_c_test, c_pred)), 3),
            "held_out_roc_auc": round(float(roc_auc_score(y_c_test, c_proba)), 3),
            "features": [
                "distance_km",
                "current_delay_min",
                "traffic_level",
                "weather_severity",
                "driver_hos_remaining",
                "hos_deficit_hours",
                "historical_route_delay_avg",
            ],
            "limitations": (
                "Trained on synthetic telemetry calibrated to operational corridor rules because live DB contains <100 "
                "completed historical trips; requires retraining on real closed-shipment outcomes once accumulated."
            ),
        }
        logger.info(
            f"[DelayPredictor] Trained sklearn models (test MAE={self.model_metrics['held_out_mae_score_points']}, "
            f"ROC-AUC={self.model_metrics['held_out_roc_auc']})"
        )

    def _build_explanations(
        self,
        distance_km: float,
        current_delay_min: int,
        traffic_condition: str,
        weather_condition: str,
        driver_hos_remaining: float,
        historical_route_delay_avg: float,
    ) -> List[Dict[str, Any]]:
        factors: List[Dict[str, Any]] = []
        if current_delay_min > 0:
            factors.append({
                "factor": "Current Delay Accumulation",
                "impact": "High" if current_delay_min > 30 else "Moderate",
                "detail": f"Shipment is already delayed by {current_delay_min} minutes.",
            })
        if TRAFFIC_MAP.get(traffic_condition, 1.0) >= 2.0:
            factors.append({
                "factor": "Traffic Congestion",
                "impact": "High",
                "detail": f"Route experiencing {traffic_condition} along primary corridors.",
            })
        if WEATHER_MAP.get(weather_condition, 0.0) > 0:
            factors.append({
                "factor": "Adverse Weather",
                "impact": "High" if WEATHER_MAP.get(weather_condition, 0.0) >= 2.0 else "Moderate",
                "detail": f"Precipitation condition '{weather_condition}' slowing transit speeds.",
            })
        est_drive = max(0.0, distance_km) / 65.0
        if est_drive > driver_hos_remaining:
            factors.append({
                "factor": "Driver Hours of Service (HOS) Exhaustion",
                "impact": "Critical",
                "detail": (
                    f"Driver has {driver_hos_remaining:.1f}h remaining; route requires "
                    f"~{est_drive:.1f}h driving, triggering mandatory 10h rest."
                ),
            })
        if historical_route_delay_avg > 25.0:
            factors.append({
                "factor": "Historical Route Bottlenecks",
                "impact": "Low",
                "detail": f"Historical data shows average {historical_route_delay_avg:.0f} min delay on this route.",
            })
        if not factors:
            factors.append({
                "factor": "Optimal Route Conditions",
                "impact": "Positive",
                "detail": "No adverse traffic, weather, or driver constraints detected.",
            })
        return factors

    def predict_delay_risk(
        self,
        distance_km: float,
        current_delay_min: int,
        traffic_condition: str,
        weather_condition: str = "Clear",
        driver_hos_remaining: float = 11.0,
        historical_route_delay_avg: float = 15.0,
    ) -> Dict[str, Any]:
        safe_dist = max(0.0, float(distance_km or 0.0))
        safe_delay = max(0, int(current_delay_min or 0))
        safe_hos = max(0.0, min(14.0, float(driver_hos_remaining if driver_hos_remaining is not None else 11.0)))
        safe_hist = max(0.0, float(historical_route_delay_avg or 0.0))

        if self._reg is not None and self._clf is not None:
            feats = self._encode_features(
                safe_dist, safe_delay, traffic_condition, weather_condition, safe_hos, safe_hist
            )
            raw_score = float(self._reg.predict(feats)[0])
            delay_prob = float(self._clf.predict_proba(feats)[0][1])
            risk_score = round(min(100.0, max(5.0, raw_score)), 1)
            engine = "sklearn_gradient_boosting"
        else:
            t_imp = {"Light": 0.0, "Moderate": 10.0, "Heavy": 25.0, "Severe Congestion": 40.0}.get(traffic_condition, 10.0)
            w_imp = {"Clear": 0.0, "Rain": 10.0, "Fog": 15.0, "Snow": 25.0, "Storm": 35.0}.get(weather_condition, 0.0)
            hos_pen = 25.0 if (safe_dist / 65.0) > safe_hos else 0.0
            hist_pen = 10.0 if safe_hist > 25.0 else 0.0
            raw_score = 10.0 + min(40.0, safe_delay * 0.8) + t_imp + w_imp + hos_pen + hist_pen
            risk_score = round(min(100.0, max(5.0, raw_score)), 1)
            delay_prob = round(risk_score / 100.0, 3)
            engine = "heuristic_fallback"

        if risk_score < 30.0:
            risk_level = "Low"
        elif risk_score < 60.0:
            risk_level = "Medium"
        elif risk_score < 80.0:
            risk_level = "High"
        else:
            risk_level = "Critical"

        factors = self._build_explanations(
            safe_dist, safe_delay, traffic_condition, weather_condition, safe_hos, safe_hist
        )

        return {
            "risk_score": risk_score,
            "risk_level": risk_level,
            "delay_probability": round(min(1.0, max(0.0, delay_prob)), 3),
            "model_engine": engine,
            "important_factors": factors,
            "mitigation_recommendation": (
                "Re-route around congestion bottlenecks and alert receiver."
                if risk_score >= 60.0
                else "Maintain current schedule and monitor checkpoints."
            ),
        }


delay_predictor = DelayPredictor()
