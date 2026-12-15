import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import jev_policy
import prompts
from auth import CurrentUser, get_current_user
from errors import AppError, app_error_handler
from routers import qa
from tests.test_lite_routing import source


@pytest.mark.parametrize("provider", ["gemini", "jev", "malformed"])
def test_verification_outage_is_retryable_without_web_fallback(monkeypatch, provider):
    app = FastAPI()
    app.add_exception_handler(AppError, app_error_handler)
    app.include_router(qa.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser("u", "test@example.org", "viewer")
    monkeypatch.setenv("RAG_AUDIT_POLICY", "independent-v1")
    monkeypatch.setenv("JEV_VERIFICATION_MODE", "active" if provider == "jev" else "off")
    monkeypatch.setenv("JEV_ACTIVE_FAILURE_POLICY", "closed")
    monkeypatch.setenv("RAG_EVIDENCE_PLANNING", "false")
    monkeypatch.setenv("RAG_ANSWER_CACHE", "false")
    monkeypatch.setattr(qa, "retrieve", lambda *a: [dict(source(), chunk_index=0)])
    monkeypatch.setattr(qa, "apply_web_fallback", lambda *a, **kw: pytest.fail("Unexpected fallback"))
    monkeypatch.setattr(prompts, "generate_with_gemini", lambda *a, **kw: "Submit Form A [1].")
    monkeypatch.setattr(jev_policy, "evaluate", lambda *a, **kw: None)

    def audit(*args, **kwargs):
        assert provider != "jev"
        if provider == "malformed":
            return {"supported": "yes"}
        raise AppError("private provider details", code="upstream_error")

    monkeypatch.setattr(prompts, "generate_structured_with_gemini", audit)
    response = TestClient(app).post("/ask", json={"question": "List the application steps."})
    assert response.status_code == 503
    assert response.json() == {"error": {
        "code": "verification_unavailable",
        "message": "Answer verification is temporarily unavailable. Please try again.",
        "details": {},
    }}
