from tests.helpers import KEYS, auth_headers, deal_body


def test_health_and_ready_do_not_require_a_key(client):
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["service"] == "ipolens"
    ready = client.get("/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "ready"
    assert body["database"] == "ok"
    assert "queued" in body["queue"]


def test_missing_key_is_rejected_and_the_key_is_not_echoed(client):
    response = client.post("/v1/deals", json=deal_body(), headers={"X-API-Key": KEYS["analyst"] + "-nope"})
    assert response.status_code == 401
    assert KEYS["analyst"] not in response.text
    assert response.json()["error"]["code"] == "unauthorized"


def test_bearer_and_header_must_agree(client):
    response = client.post(
        "/v1/deals",
        json=deal_body(),
        headers={
            "Authorization": f"Bearer {KEYS['analyst']}",
            "X-API-Key": KEYS["reviewer"],
        },
    )
    assert response.status_code == 401


def test_reviewer_can_read_but_cannot_upload(client):
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    assert created.status_code == 201
    deal_id = created.json()["id"]
    listed = client.get("/v1/deals", headers=auth_headers("reviewer"))
    assert listed.status_code == 200
    assert any(item["id"] == deal_id for item in listed.json())
    denied = client.post(
        f"/v1/deals/{deal_id}/documents",
        headers=auth_headers("reviewer"),
        files={"file": ("rhp.pdf", b"%PDF-1.4\n", "application/pdf")},
        data={"document_type": "rhp"},
    )
    assert denied.status_code == 403


def test_request_id_is_returned(client):
    response = client.get("/health", headers={"X-Request-ID": "trace-123"})
    assert response.headers["x-request-id"] == "trace-123"
