from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

from fastapi.testclient import TestClient

from conftest import body_for
from paper.api import create_app


def bearer(keys, index=1):
    key = next(k for k in keys if k["email"] == f"student{index}@example.test")
    return {"Authorization": "Bearer " + key["key"]}


def limited(response, code, delay):
    assert response.status_code == 429
    assert response.json()["code"] == code
    assert response.headers["Retry-After"] == str(delay)


def test_hourly_receipts(env):
    service, clock, keys, users = env
    student = users["student1@example.test"]
    with TestClient(create_app(service), headers=bearer(keys)) as client:
        def post(body):
            return client.post("/api/v3/signals", json=body)

        for seq in range(1, 61):
            body = body_for(service, clock, student, seq)
            if seq == 1:
                body.update(status="not_generated", targets=[], reason_code="missing_data",
                            reason="test", data_snapshot_id=None, data_cutoff_at=None)
            assert post(body).status_code == (201 if seq == 1 else 202)
            if seq == 1:
                limited(post(body_for(service, clock, student, 2)), "MIN_SIGNAL_INTERVAL", 10)
            if seq == 60:
                assert post(body).status_code == 200
                denied = post(body_for(service, clock, student, 61))
                limited(denied, "SIGNAL_HOURLY_LIMIT", 3010)
                assert denied.json()["next_allowed_at"] == service.contract(student, "DEV001")["next_allowed_at"]
            clock.advance(10_000)
        assert post(body).status_code == 200
        denied = post(body_for(service, clock, student, 61))
        limited(denied, "SIGNAL_HOURLY_LIMIT", 3000)
        assert denied.json()["next_allowed_at"] == service.contract(student, "DEV001")["next_allowed_at"]
        other = body_for(service, clock, users["student2@example.test"])
        assert client.post("/api/v3/signals", json=other, headers=bearer(keys, 2)).status_code == 202
        clock.advance(2_999_999)
        limited(post(body_for(service, clock, student, 61)), "SIGNAL_HOURLY_LIMIT", 1)
        clock.advance(1)
        assert post(body_for(service, clock, student, 61)).status_code == 202


def test_shared_read_window(env):
    service, clock, keys, _ = env
    with TestClient(create_app(service)) as client:
        for _ in range(30):
            for _ in range(6):
                assert client.get("/api/v3/me", headers=bearer(keys)).status_code == 200
            clock.advance(2000)
        assert client.get("/api/v3/me", headers=bearer(keys)).status_code == 200
        cred = next(k for k in keys if k["email"] == "student1@example.test")
        login = dict(email=cred["email"], key=cred["key"])
        assert client.post("/api/v3/login", json=login).status_code == 200
        for _ in range(5):
            assert client.get("/api/v3/me").status_code == 200
        limited(client.get("/api/v3/data/summary"), "READ_RATE_LIMIT", 2)
        assert client.get("/health/live").status_code == 200
        assert client.get("/api/v3/me", headers=bearer(keys, 2)).status_code == 200
        assert client.post("/api/v3/login", json=login).status_code == 200
        clock.advance(2000)
        assert client.get("/api/v3/me").status_code == 200


def test_concurrent_reads(env, monkeypatch):
    service, _, keys, _ = env
    entered, finish = Barrier(9, timeout=10), Event()

    def blocked(*args):
        entered.wait()
        assert finish.wait(15)
        return {}

    monkeypatch.setattr(service, "summary", blocked)
    with TestClient(create_app(service), headers=bearer(keys)) as client, ThreadPoolExecutor(8) as pool:
        pending = [pool.submit(client.get, "/api/v3/accounts/DEV001/summary") for _ in range(8)]
        try:
            entered.wait()
            limited(client.get("/api/v3/data/summary"), "READ_CONCURRENCY_LIMIT", 1)
            assert client.get("/api/v3/me", headers=bearer(keys, 2)).status_code == 200
        finally:
            finish.set()
        assert all(f.result().status_code == 200 for f in pending)
        assert client.get("/api/v3/me").status_code == 200


def test_accounts_fetch_separate_books(env, monkeypatch):
    from conftest import submit

    service, clock, _, users = env
    original = service.market.book
    calls = []

    def tracked(product):
        calls.append(product["id"])
        return original(product)

    monkeypatch.setattr(service.market, "book", tracked)
    for index in (1, 2):
        submit(service, clock, users[f"student{index}@example.test"])
        service.run_once()
        if index == 1:
            first = calls.copy()
            assert first
            calls.clear()
    assert calls == first
