import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from conftest import ROOT, client_for, sample, scripts_with
from termplan.app import _RateLimiter, create_app
from termplan.config import Settings
from termplan.ics import parse_ics_events
from termplan.pdfmini import make_pdf
from termplan.service import PlanRequest, run_pipeline
from termplan.stub import create_stub_app


def settings(**kw):
    base = dict(api_key="", base_url="https://api.tokenfactory.nebius.com/v1/",
                model="nvidia/Nemotron-3_5-Lightning", coach_model="nvidia/Nemotron-3_5-Lightning",
                stub=True, max_attempts=3, request_timeout=10)
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def api():
    return TestClient(create_app(settings()))


PLAN_ARGS = {"term_start": "2026-08-31", "term_end": "2026-12-18", "today": "2026-10-28", "weekly_hours": 25}


def test_health_reports_model_and_mode(api):
    h = api.get("/api/health").json()
    assert h["mode"] == "stub" and h["model"] == "nvidia/Nemotron-3_5-Lightning"
    assert h["base_url_host"] == "api.tokenfactory.nebius.com" and h["key_configured"] is False


def test_index_and_samples(api):
    assert "Termplan" in api.get("/").text
    names = [s["name"] for s in api.get("/api/samples").json()]
    assert len(names) == 3


def test_full_plan_from_three_samples(api):
    syllabi = api.get("/api/samples").json()
    r = api.post("/api/plan", json={"syllabi": syllabi, **PLAN_ARGS})
    assert r.status_code == 200, r.text
    d = r.json()
    assert len(d["courses"]) == 3 and len(d["items"]) == 36
    assert d["model_calls"] == 6  # STAT 1 + BIO 3 (two repairs) + HIST 1, plus one coach call
    assert all(i["verified"] for i in d["items"])
    kinds = {c["kind"] for c in d["conflicts"]}
    assert {"crunch_week", "back_to_back_exams", "deadline_pileup"} <= kinds
    nov2 = next(w for w in d["plan"]["weeks"] if w["week_start"] == "2026-11-02")
    assert nov2["is_crunch"]
    assert d["next7"]["from"] == "2026-10-28" and len(d["next7"]["due"]) >= 5
    assert d["coach"]["tips"]


def test_upload_mixes_pdf_and_text(api):
    files = [("files", ("stat.pdf", make_pdf(sample("stat3120")), "application/pdf"))]
    data = {"texts": json.dumps([{"name": "hist.txt", "text": sample("hist2290")}]), **PLAN_ARGS}
    r = api.post("/api/plan/upload", files=files, data={k: str(v) for k, v in data.items()})
    assert r.status_code == 200, r.text
    codes = {c["course_code"] for c in r.json()["courses"]}
    assert codes == {"STAT 3120", "HIST 2290"}
    assert all(i["verified"] for i in r.json()["items"])


def test_upload_rejects_empty_and_scans(api):
    assert api.post("/api/plan/upload", data={"texts": "[]"}).status_code == 422
    files = [("files", ("scan.pdf", make_pdf(""), "application/pdf"))]
    r = api.post("/api/plan/upload", files=files, data={"texts": "[]"})
    assert r.status_code == 422 and "no text layer" in r.json()["detail"]


def test_ics_endpoint_round_trip(api):
    d = api.post("/api/plan", json={"syllabi": api.get("/api/samples").json(), **PLAN_ARGS}).json()
    r = api.post("/api/ics", json={"items": d["items"], "plan": d["plan"], "include_study_blocks": True})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    events = parse_ics_events(r.text)
    assert len(events) == len(d["items"]) + len(d["plan"]["days"])


def test_unconfigured_server_says_how_to_fix():
    api = TestClient(create_app(settings(stub=False)))
    assert api.get("/api/health").json()["mode"] == "unconfigured"
    r = api.post("/api/plan", json={"syllabi": [{"name": "x", "text": "y"}]})
    assert r.status_code == 503 and "NEBIUS_API_KEY" in r.json()["detail"]


def test_rate_limit(monkeypatch):
    monkeypatch.setenv("TERMPLAN_RATE_LIMIT", "1")
    api = TestClient(create_app(settings()))
    body = {"syllabi": [{"name": "s", "text": sample("stat3120")}], **PLAN_ARGS, "coach": False}
    assert api.post("/api/plan", json=body).status_code == 200
    assert api.post("/api/plan", json=body).status_code == 429


ONE_PLAN = {"syllabi": [{"name": "s", "text": "CHEM 1010\nQuiz 1 -- September 15\n"}], **PLAN_ARGS, "coach": False}


def test_total_limit_holds_when_every_request_claims_another_address(monkeypatch):
    monkeypatch.setenv("TERMPLAN_TOTAL_RATE_LIMIT", "3")
    api = TestClient(ProxyHeadersMiddleware(create_app(settings()), trusted_hosts="*"))
    codes = [api.post("/api/plan", json=ONE_PLAN, headers={"X-Forwarded-For": f"203.0.113.{n}"}).status_code
             for n in range(5)]
    assert codes == [200, 200, 200, 429, 429]


def test_made_up_forwarded_address_does_not_give_a_new_allowance(monkeypatch):
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--forwarded-allow-ips" not in dockerfile  # a flag on the command line would win over the list below
    trusted = re.search(r"FORWARDED_ALLOW_IPS=(\S+)", dockerfile)[1]
    monkeypatch.setenv("TERMPLAN_RATE_LIMIT", "1")
    for proxy in ("10.0.0.7", "169.254.1.1", "fd00::7"):  # the kinds of address hosting platforms use inside
        api = TestClient(ProxyHeadersMiddleware(create_app(settings()), trusted_hosts=trusted), client=(proxy, 5000))

        def post(made_up, visitor):  # the proxy adds the visitor's real address last
            return api.post("/api/plan", json=ONE_PLAN, headers={"X-Forwarded-For": f"{made_up}, {visitor}"}).status_code

        assert post("203.0.113.1", "198.51.100.9") == 200
        assert post("203.0.113.2", "198.51.100.9") == 429
        assert post("203.0.113.2", "198.51.100.10") == 200


def test_limiter_forgets_addresses_after_the_window(monkeypatch):
    now = [0.0]
    monkeypatch.setattr("termplan.app.time.monotonic", lambda: now[0])
    limiter = _RateLimiter(1, 0, window_s=10)
    assert [limiter.refusal(f"client {n}") for n in range(50)] == [None] * 50
    assert "this address" in limiter.refusal("client 0")
    now[0] = 11.0
    assert limiter.refusal("client 0") is None
    assert dict(limiter.per_client) == {"client 0": 1} and len(limiter.hits) == 1


def test_failed_course_is_reported_and_the_rest_is_planned():
    app = create_stub_app(scripts=scripts_with("STAT 3120", ["not_json"]))
    api = TestClient(create_app(settings(), client=client_for(app)))
    syllabi = [{"name": n, "text": sample(n)} for n in ("stat3120", "hist2290")]
    courses = api.post("/api/plan", json={"syllabi": syllabi, **PLAN_ARGS}).json()["courses"]
    assert [(bool(c["error"]), len(c["items"])) for c in courses] == [(True, 0), (False, 11)]


def test_plans_made_at_the_same_time_count_only_their_own_calls():
    client = client_for(create_stub_app())
    both_running = threading.Barrier(2, timeout=30)
    real = client.complete
    first = threading.local()

    def complete(**kwargs):
        if not getattr(first, "done", False):  # each plan reads one syllabus, on its own thread
            first.done = True
            both_running.wait()
        return real(**kwargs)

    client.complete = complete

    def plan(name):
        req = PlanRequest(syllabi=[{"name": name, "text": sample(name)}], **PLAN_ARGS, coach=False)
        return run_pipeline(req, client, model="m", coach_model="m", mode="stub")

    with ThreadPoolExecutor(2) as pool:
        stat, bio = pool.map(plan, ["stat3120", "bio2450"])
    assert (stat.model_calls, bio.model_calls) == (1, 3)
    assert client.calls == 4
