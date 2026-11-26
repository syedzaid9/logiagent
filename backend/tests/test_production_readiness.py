import io
import uuid
from fastapi.testclient import TestClient
from app.main import app
from app.core.config import Settings
from app.core.security import get_password_hash, verify_password, is_legacy_password_hash
from app.core.cache import cache_service
from app.core.rate_limiter import rate_limiter
from app.core.database import SessionLocal
from app.models.user import User
from app.agents import process_agent_query
from app.rag.document_loader import detect_document_access_policy
import pytest

client = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def _reset_rate_limiter_for_module():
    rate_limiter.reset()
    yield
    rate_limiter.reset()


def _login(email: str, password: str = "LogiAgent2026!") -> str:
    res = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, f"Login failed for {email}: {res.text}"
    return res.json()["access_token"]


# ==============================================================================
# 1. SECURITY HARDENING & JWT REVOCATION TESTS
# ==============================================================================

def test_production_config_blocks_weak_jwt_secret():
    with pytest.raises(Exception) as exc_info:
        Settings(ENVIRONMENT="production", SECRET_KEY="short-weak-secret")
    assert "JWT_SECRET" in str(exc_info.value)


def test_bcrypt_hashing_and_legacy_detection():
    hashed = get_password_hash("StrongPass2026!")
    assert hashed.startswith("$2")
    assert verify_password("StrongPass2026!", hashed) is True
    assert verify_password("WrongPass2026!", hashed) is False
    assert is_legacy_password_hash(hashed) is False


def test_self_registration_blocks_privileged_roles():
    for role in ["Admin", "Logistics Manager", "Fleet Manager", "Dispatcher"]:
        res = client.post("/api/v1/auth/register", json={
            "email": f"escalate_{uuid.uuid4().hex[:6]}@logiagent.io",
            "password": "StrongPassword2026!",
            "full_name": "Privilege Escalation Attempt",
            "role": role,
        })
        assert res.status_code == 403, f"Self-registration as {role} must be blocked"


def test_logout_revokes_jwt_token():
    token = _login("admin@logiagent.io")
    me_before = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_before.status_code == 200

    logout_res = client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"})
    assert logout_res.status_code == 200

    me_after = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_after.status_code == 401


def test_analytics_export_and_cost_scoping_by_role():
    driver_token = _login("driver@logiagent.io")
    dispatcher_token = _login("dispatcher@logiagent.io")
    analyst_token = _login("analyst@logiagent.io")

    # Export requires analytics:export (Driver and Dispatcher forbidden; Analyst permitted)
    assert client.get("/api/v1/analytics/export", headers={"Authorization": f"Bearer {driver_token}"}).status_code == 403
    assert client.get("/api/v1/analytics/export", headers={"Authorization": f"Bearer {dispatcher_token}"}).status_code == 403
    exp_ok = client.get("/api/v1/analytics/export", headers={"Authorization": f"Bearer {analyst_token}"})
    assert exp_ok.status_code == 200
    assert "LogiAgent Logistics Intelligence Export" in exp_ok.text

    # Financial cost totals are redacted for Dispatcher
    disp_dash = client.get("/api/v1/analytics/dashboard", headers={"Authorization": f"Bearer {dispatcher_token}"})
    assert disp_dash.status_code == 200
    assert disp_dash.json()["cost_breakdown"] == []
    assert disp_dash.json()["kpis"]["total_transportation_cost"] == 0.0


def test_rag_upload_rejects_bad_extension_and_empty_file():
    admin_token = _login("admin@logiagent.io")
    bad_res = client.post(
        "/api/v1/rag/upload",
        headers={"Authorization": f"Bearer {admin_token}"},
        files={"file": ("evil.exe", io.BytesIO(b"MZ"), "application/octet-stream")},
    )
    assert bad_res.status_code == 400

    empty_res = client.post(
        "/api/v1/rag/upload",
        headers={"Authorization": f"Bearer {admin_token}"},
        files={"file": ("empty.txt", io.BytesIO(b""), "text/plain")},
    )
    assert empty_res.status_code == 400


# ==============================================================================
# 2. BACKEND, CACHE FALLBACK, ML DIAGNOSTICS & USER MANAGEMENT TESTS
# ==============================================================================

def test_redis_or_memory_fallback_cache_roundtrip():
    key = f"logiagent:test:{uuid.uuid4().hex[:8]}"
    cache_service.set_json(key, {"ok": True, "count": 42}, ttl_seconds=15)
    val = cache_service.get_json(key)
    assert val == {"ok": True, "count": 42}
    cache_service.delete(key)
    assert cache_service.get_json(key) is None


def test_ml_model_diagnostics_endpoint():
    admin_token = _login("admin@logiagent.io")
    res = client.get("/api/v1/ml/model-info", headers={"Authorization": f"Bearer {admin_token}"})
    assert res.status_code == 200
    data = res.json()
    assert data["delay_predictor"]["sklearn_enabled"] is True
    assert "held_out_roc_auc" in data["delay_predictor"]
    assert data["eta_predictor"]["sklearn_enabled"] is True
    assert data["demand_forecaster"]["sklearn_enabled"] is True


def test_user_reject_and_update_endpoints():
    admin_token = _login("admin@logiagent.io")
    email = f"reject_test_{uuid.uuid4().hex[:6]}@logiagent.io"

    prov = client.post(
        "/api/v1/users/provision",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"email": email, "full_name": "Reject Test", "role": "Driver", "require_approval": True},
    )
    assert prov.status_code == 201
    uid = prov.json()["user"]["id"]

    upd = client.put(
        f"/api/v1/users/{uid}",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"full_name": "Reject Test Updated"},
    )
    assert upd.status_code == 200
    assert upd.json()["full_name"] == "Reject Test Updated"

    rej = client.post(
        f"/api/v1/users/{uid}/reject",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={"rejection_reason": "Incomplete credentials"},
    )
    assert rej.status_code == 200
    assert rej.json()["approval_status"] == "Rejected"
    assert rej.json()["is_active"] is False

    db = SessionLocal()
    try:
        db.query(User).filter(User.id == uid).delete()
        db.commit()
    finally:
        db.close()


def test_fleet_manager_rag_policy_access():
    scope, roles = detect_document_access_policy("vehicle_loading_policy.pdf", "Vehicle Guidelines", "axle weight limit")
    assert scope == "DISPATCHER"
    assert "Fleet Manager" in roles


# ==============================================================================
# 3. ALL 10 REQUIRED LANGGRAPH NL QUERIES & MULTI-TURN MEMORY
# ==============================================================================

@pytest.mark.parametrize("query,expected_tool,expected_substr", [
    ("Where is shipment SHP-1001?", "shipment_tracking_tool", "SHP-1001"),
    ("Show me all delayed shipments.", "delay_detection_tool", "Delay"),
    ("Which vehicle is available for a 1500 kg shipment?", "vehicle_availability_tool", "TRK"),
    ("Who is assigned to shipment SHP-1001?", "shipment_tracking_tool", "SHP-1001"),
    ("Calculate the estimated delivery time for SHP-1001.", "eta_calculation_tool", "SHP-1001"),
    ("What is the failed delivery policy?", "rag_policy_retriever", "SOP-LOG-02"),
    ("How is our fleet performing?", "logistics_analytics_tool", "Fleet"),
    ("Calculate the estimated transportation cost.", "cost_calculation_tool", "USD"),
    ("Which shipments require immediate attention?", "shipment_risk_tool", "Risk"),
    ("Show me the available vehicles.", "vehicle_availability_tool", "Available"),
])
def test_required_10_nl_queries(query, expected_tool, expected_substr):
    res = process_agent_query(
        user_query=query,
        user_role="Logistics Manager",
        conversation_id=f"conv-nl-{uuid.uuid4().hex[:6]}",
        user_context={"role": "LOGISTICS_MANAGER", "email": "manager@logiagent.io"},
    )
    assert expected_tool in res["tools_used"], f"Query '{query}' tools: {res['tools_used']}"
    assert expected_substr.lower() in res["response"].lower()


def test_agent_multi_turn_conversation_memory():
    conv_id = f"conv-mem-{uuid.uuid4().hex[:8]}"
    ctx = {"role": "LOGISTICS_MANAGER", "email": "manager@logiagent.io"}

    turn1 = process_agent_query("Where is shipment SHP-1001?", user_role="Logistics Manager", conversation_id=conv_id, user_context=ctx)
    assert "SHP-1001" in turn1["response"]

    turn2 = process_agent_query("Calculate the estimated delivery time for it.", user_role="Logistics Manager", conversation_id=conv_id, user_context=ctx)
    assert "eta_calculation_tool" in turn2["tools_used"]
    assert "SHP-1001" in turn2["response"]
