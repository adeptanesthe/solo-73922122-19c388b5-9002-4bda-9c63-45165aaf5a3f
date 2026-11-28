"""End-to-end API tests against a temporary SQLite database."""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    # Import after the environment is set so ``db.DEFAULT`` lookups use the
    # temporary path.
    import app.db as db_module
    import app.main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)
    with TestClient(main_module.app) as test_client:
        yield test_client


def setup_book(client, **kwargs):
    response = client.put(
        "/api/book",
        json={"symbol": "600000", "on_hand_shares": kwargs.get("on_hand_shares", 0)},
    )
    assert response.status_code == 200, response.text


def add_batch(client, borrower, shares, arrival, fee):
    response = client.post(
        "/api/batches",
        json={
            "borrower": borrower,
            "shares": shares,
            "expected_arrival": arrival,
            "recall_fee": fee,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def add_obligation(client, due, shares):
    response = client.post(
        "/api/obligations", json={"due_date": due, "shares": shares}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_book_required_before_data(client):
    response = client.post(
        "/api/obligations", json={"due_date": "2026-12-10", "shares": 10}
    )
    assert response.status_code == 404
    response = client.get("/api/plan")
    assert response.status_code == 404


def test_plan_before_any_obligation_is_feasible_without_letters(client):
    setup_book(client)
    response = client.get("/api/plan")
    assert response.status_code == 200
    body = response.json()
    assert body["feasible"] is True
    assert body["new_recalls"] == []


def test_limits_are_enforced(client):
    setup_book(client)
    for index in range(12):
        add_obligation(client, "2026-12-10", 1)
    response = client.post(
        "/api/obligations", json={"due_date": "2026-12-10", "shares": 1}
    )
    assert response.status_code == 409
    for index in range(18):
        add_batch(client, "A", 1, "2026-12-01", 0)
    response = client.post(
        "/api/batches",
        json={
            "borrower": "A",
            "shares": 1,
            "expected_arrival": "2026-12-01",
            "recall_fee": 0,
        },
    )
    assert response.status_code == 409


def test_negative_fee_and_zero_shares_rejected(client):
    setup_book(client)
    response = client.post(
        "/api/batches",
        json={
            "borrower": "A",
            "shares": 10,
            "expected_arrival": "2026-12-01",
            "recall_fee": -1,
        },
    )
    assert response.status_code == 422
    response = client.post(
        "/api/obligations", json={"due_date": "2026-12-10", "shares": 0}
    )
    assert response.status_code == 422


def test_full_recall_lifecycle(client):
    setup_book(client, on_hand_shares=20)
    first = add_batch(client, "A", 100, "2026-12-02", 5)
    second = add_batch(client, "B", 80, "2026-12-03", 7)
    third = add_batch(client, "C", 80, "2026-12-04", 7)
    obligation = add_obligation(client, "2026-12-10", 150)

    plan = client.get("/api/plan").json()
    assert plan["feasible"] is True
    assert plan["new_recalls"] == [first, second, third]
    assert plan["new_fee_total"] == 19

    # Send the letters.
    recalled = client.post(
        "/api/recalls", json={"batch_ids": [first, second, third]}
    )
    assert recalled.status_code == 200, recalled.text
    body = recalled.json()
    assert body["new_recalls"] == []
    assert body["new_fee_total"] == 0
    assert sorted(body["already_recalled"]) == [first, second, third]

    # Re-sending a committed letter is a no-op and never double-charges.
    again = client.post("/api/recalls", json={"batch_ids": [first]})
    assert again.status_code == 200
    state = client.get("/api/state").json()
    assert {batch["status"] for batch in state["batches"]} == {"recalled"}

    # Change the expected date of the second batch.
    patched = client.patch(
        f"/api/batches/{second}/expected-arrival",
        json={"expected_arrival": "2026-12-05"},
    )
    assert patched.status_code == 200
    assert patched.json()["expected_arrival"] == "2026-12-05"

    # Settle before arrival: only 20 on hand, 150 needed -> unchanged.
    blocked = client.post(f"/api/obligations/{obligation}/settle")
    assert blocked.status_code == 409
    assert client.get("/api/state").json()["book"]["available_shares"] == 20

    # Confirm the first batch, then a retry must not credit it twice.
    arrived = client.post(f"/api/batches/{first}/arrive")
    assert arrived.status_code == 200
    retry = client.post(f"/api/batches/{first}/arrive")
    assert retry.status_code == 200
    assert client.get("/api/state").json()["book"]["available_shares"] == 120

    # 120 < 150 still cannot settle.
    assert client.post(f"/api/obligations/{obligation}/settle").status_code == 409

    # Confirm the second batch: 200 available, settle 150, leaving 50.
    assert client.post(f"/api/batches/{second}/arrive").status_code == 200
    settled = client.post(f"/api/obligations/{obligation}/settle")
    assert settled.status_code == 200, settled.text
    assert settled.json()["available_shares_before"] == 200
    assert settled.json()["available_shares_after"] == 50
    assert settled.json()["obligation"]["status"] == "settled"

    # Double settlement is rejected and does not move the book.
    assert client.post(f"/api/obligations/{obligation}/settle").status_code == 409
    assert client.get("/api/state").json()["book"]["available_shares"] == 50


def test_arrival_requires_a_letter(client):
    setup_book(client)
    batch_id = add_batch(client, "A", 10, "2026-12-02", 0)
    response = client.post(f"/api/batches/{batch_id}/arrive")
    assert response.status_code == 409


def test_expected_arrival_cannot_change_after_arrival(client):
    setup_book(client)
    batch_id = add_batch(client, "A", 10, "2026-12-02", 0)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    response = client.patch(
        f"/api/batches/{batch_id}/expected-arrival",
        json={"expected_arrival": "2026-12-09"},
    )
    assert response.status_code == 409


def test_arrived_batch_cannot_be_recalled(client):
    setup_book(client)
    batch_id = add_batch(client, "A", 10, "2026-12-02", 0)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    response = client.post("/api/recalls", json={"batch_ids": [batch_id]})
    assert response.status_code == 409


def test_infeasible_plan_lists_worst_gaps(client):
    setup_book(client, on_hand_shares=10)
    add_batch(client, "A", 50, "2026-12-02", 1)
    add_batch(client, "B", 60, "2026-12-03", 1)
    add_obligation(client, "2026-12-02", 100)
    response = client.get("/api/plan")
    assert response.status_code == 200
    body = response.json()
    assert body["feasible"] is False
    assert body["new_recalls"] == []
    dates = body["no_solution"]["dates"]
    assert dates[0]["due_date"] == "2026-12-02"
    assert dates[0]["gap"] > 0


def test_book_correction_rederives_available(client):
    setup_book(client, on_hand_shares=0)
    batch_id = add_batch(client, "A", 100, "2026-12-02", 0)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    add_obligation(client, "2026-12-10", 40)
    response = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 5}
    )
    assert response.status_code == 200
    assert response.json()["available_shares"] == 105
    # Still-open obligations are not deducted; only settled ones are.
    again = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 0}
    )
    assert again.status_code == 200
    assert again.json()["available_shares"] == 100


def test_book_available_matches_ledger_after_full_lifecycle(client):
    setup_book(client, on_hand_shares=10)
    first = add_batch(client, "A", 100, "2026-12-02", 0)
    second = add_batch(client, "B", 100, "2026-12-02", 0)
    obligation = add_obligation(client, "2026-12-10", 150)
    client.post("/api/recalls", json={"batch_ids": [first, second]})
    client.post(f"/api/batches/{first}/arrive")
    client.post(f"/api/batches/{second}/arrive")
    assert client.post(f"/api/obligations/{obligation}/settle").status_code == 200
    # on hand 10 + arrived 200 - settled 150 = 60
    assert client.get("/api/state").json()["book"]["available_shares"] == 60


def test_correction_cannot_make_the_book_negative(client):
    setup_book(client, on_hand_shares=100)
    obligation = add_obligation(client, "2026-12-10", 80)
    assert client.post(f"/api/obligations/{obligation}/settle").status_code == 200
    response = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 10}
    )
    assert response.status_code == 409
    assert client.get("/api/state").json()["book"]["available_shares"] == 20


def test_unknown_ids_return_404(client):
    setup_book(client)
    assert client.post("/api/recalls", json={"batch_ids": [999]}).status_code == 404
    assert client.post("/api/batches/999/arrive").status_code == 404
    assert client.post("/api/obligations/999/settle").status_code == 404
    assert (
        client.patch(
            "/api/batches/999/expected-arrival",
            json={"expected_arrival": "2026-12-01"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/batches/999/reverse",
            json={"new_expected_arrival": "2026-12-01"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/batches/999/supplement", json={"receipt_no": "R-1"}
        ).status_code
        == 404
    )


def reverse(client, batch_id, new_arrival="2026-12-20"):
    return client.post(
        f"/api/batches/{batch_id}/reverse",
        json={"new_expected_arrival": new_arrival},
    )


def test_reversal_restores_recalled_batch_and_keeps_letter_and_settlements(client):
    setup_book(client, on_hand_shares=0)
    batch_id = add_batch(client, "A", 100, "2026-12-02", 5)
    obligation = add_obligation(client, "2026-12-10", 100)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    assert client.post(f"/api/obligations/{obligation}/settle").status_code == 200
    assert client.get("/api/state").json()["book"]["available_shares"] == 0

    response = reverse(client, batch_id, "2026-12-20")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "recalled"
    assert body["expected_arrival"] == "2026-12-20"
    assert body["arrived_at"] is None
    assert body["reversed_at"] is not None
    assert body["recalled_at"] is not None  # original letter is preserved

    state = client.get("/api/state").json()
    assert state["book"]["available_shares"] == 0
    assert state["book"]["owed_shares"] == 100
    assert state["book"]["net_shares"] == -100
    # The settled return stays settled; no second deduction happens.
    assert [item["status"] for item in state["obligations"]] == ["settled"]

    # The batch is back to recalled: no new fee and projected on the new date.
    plan = client.get("/api/plan").json()
    assert plan["already_recalled"] == [batch_id]
    assert plan["new_recalls"] == []
    assert plan["current_owed_shares"] == 100
    assert plan["net_available_shares"] == -100


def test_reversal_is_allowed_only_once_and_blocks_old_paths(client):
    setup_book(client, on_hand_shares=0)
    batch_id = add_batch(client, "A", 100, "2026-12-02", 5)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    assert reverse(client, batch_id, "2026-12-20").status_code == 200

    # A second reversal is rejected: no date change and no second deduction.
    second = reverse(client, batch_id, "2026-12-25")
    assert second.status_code == 409
    state = client.get("/api/state").json()
    batch = state["batches"][0]
    assert batch["expected_arrival"] == "2026-12-20"
    # Nothing was settled against this credit, so there is no shortfall: the
    # reversal simply removes the 100 shares from the available side.
    assert state["book"]["available_shares"] == 0
    assert state["book"]["owed_shares"] == 0

    # Re-reporting the letter is an idempotent no-op, not a re-charge.
    again = client.post("/api/recalls", json={"batch_ids": [batch_id]})
    assert again.status_code == 200
    assert again.json()["already_recalled"] == [batch_id]

    # Re-reporting cannot change the date.
    patched = client.patch(
        f"/api/batches/{batch_id}/expected-arrival",
        json={"expected_arrival": "2026-12-28"},
    )
    assert patched.status_code == 409

    # The old arrival endpoint cannot restore the reversed batch.
    old = client.post(f"/api/batches/{batch_id}/arrive")
    assert old.status_code == 409
    assert client.get("/api/state").json()["book"]["available_shares"] == 0


def test_reversal_requires_an_arrived_batch(client):
    setup_book(client)
    pending = add_batch(client, "A", 10, "2026-12-02", 0)
    assert reverse(client, pending).status_code == 409
    client.post("/api/recalls", json={"batch_ids": [pending]})
    assert reverse(client, pending).status_code == 409


def test_supplement_offsets_owed_first_then_becomes_available(client):
    setup_book(client, on_hand_shares=0)
    reversed_batch = add_batch(client, "A", 300, "2026-12-02", 0)
    other = add_batch(client, "B", 200, "2026-12-03", 0)
    obligation = add_obligation(client, "2026-12-10", 400)
    client.post("/api/recalls", json={"batch_ids": [reversed_batch, other]})
    client.post(f"/api/batches/{reversed_batch}/arrive")
    client.post(f"/api/batches/{other}/arrive")
    assert client.post(f"/api/obligations/{obligation}/settle").status_code == 200
    assert client.get("/api/state").json()["book"]["available_shares"] == 100

    # Reversing the 300-share batch removes the 100 available shares and
    # leaves a 200-share shortfall.
    assert reverse(client, reversed_batch, "2026-12-20").status_code == 200
    state = client.get("/api/state").json()
    assert state["book"]["available_shares"] == 0
    assert state["book"]["owed_shares"] == 200
    assert state["book"]["net_shares"] == -200

    # A new return is still blocked while shares are owed.
    new_obligation = add_obligation(client, "2026-12-30", 10)
    blocked = client.post(f"/api/obligations/{new_obligation}/settle")
    assert blocked.status_code == 409
    assert "欠券" in blocked.json()["detail"]

    # The 300-share make-good fills the 200 owed first; the 100 surplus
    # becomes available.
    confirmed = client.post(
        f"/api/batches/{reversed_batch}/supplement", json={"receipt_no": "R-1"}
    )
    assert confirmed.status_code == 200, confirmed.text
    state = client.get("/api/state").json()
    assert state["book"]["owed_shares"] == 0
    assert state["book"]["available_shares"] == 100
    assert state["book"]["net_shares"] == 100

    # The small return can now settle, leaving 90 available.
    settled = client.post(f"/api/obligations/{new_obligation}/settle")
    assert settled.status_code == 200
    assert settled.json()["available_shares_after"] == 90


def test_supplement_needs_a_reversed_batch_and_is_once_only(client):
    setup_book(client, on_hand_shares=0)
    batch_id = add_batch(client, "A", 300, "2026-12-02", 0)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    # Not reversed yet: supplement is rejected.
    assert (
        client.post(
            f"/api/batches/{batch_id}/supplement", json={"receipt_no": "R-1"}
        ).status_code
        == 409
    )
    client.post(f"/api/batches/{batch_id}/arrive")
    assert reverse(client, batch_id, "2026-12-20").status_code == 200

    first = client.post(
        f"/api/batches/{batch_id}/supplement", json={"receipt_no": "R-1"}
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["status"] == "arrived"
    assert body["supplement_receipt_no"] == "R-1"
    state = client.get("/api/state").json()
    assert state["book"]["owed_shares"] == 0
    assert state["book"]["available_shares"] == 300

    # A retry, even with a fresh receipt, must not credit twice.
    second = client.post(
        f"/api/batches/{batch_id}/supplement", json={"receipt_no": "R-2"}
    )
    assert second.status_code == 409
    assert client.get("/api/state").json()["book"]["available_shares"] == 300

    # Nor can the batch be reversed a second time after the make-good.
    assert reverse(client, batch_id).status_code == 409

    # The old arrival endpoint still refuses a reversed batch even after the
    # make-good, and does not credit it again.
    retry = client.post(f"/api/batches/{batch_id}/arrive")
    assert retry.status_code == 409
    assert client.get("/api/state").json()["book"]["available_shares"] == 300


def test_supplement_receipt_must_be_unique(client):
    setup_book(client, on_hand_shares=0)
    first = add_batch(client, "A", 100, "2026-12-02", 0)
    second = add_batch(client, "B", 100, "2026-12-02", 0)
    client.post("/api/recalls", json={"batch_ids": [first, second]})
    client.post(f"/api/batches/{first}/arrive")
    client.post(f"/api/batches/{second}/arrive")
    client.post("/api/obligations", json={"due_date": "2026-12-10", "shares": 200})
    assert reverse(client, first, "2026-12-20").status_code == 200
    assert reverse(client, second, "2026-12-21").status_code == 200
    assert (
        client.post(
            f"/api/batches/{first}/supplement", json={"receipt_no": "R-9"}
        ).status_code
        == 200
    )
    duplicate = client.post(
        f"/api/batches/{second}/supplement", json={"receipt_no": "R-9"}
    )
    assert duplicate.status_code == 409
    assert "回单号" in duplicate.json()["detail"]


def test_correction_must_keep_net_non_negative_after_reversal(client):
    setup_book(client, on_hand_shares=0)
    batch_id = add_batch(client, "A", 100, "2026-12-02", 0)
    obligation = add_obligation(client, "2026-12-10", 100)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    client.post(f"/api/obligations/{obligation}/settle")
    assert reverse(client, batch_id, "2026-12-20").status_code == 200

    # Net is -100; any correction must not leave it negative.
    rejected = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 0}
    )
    assert rejected.status_code == 409
    assert client.get("/api/state").json()["book"]["owed_shares"] == 100
    # Raising on-hand to cover the shortfall is allowed and clears owed.
    accepted = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 100}
    )
    assert accepted.status_code == 200
    assert accepted.json()["net_shares"] == 0
    assert accepted.json()["owed_shares"] == 0


def test_state_survives_restart_with_owed_balance(client):
    setup_book(client, on_hand_shares=0)
    batch_id = add_batch(client, "A", 100, "2026-12-02", 0)
    obligation = add_obligation(client, "2026-12-10", 100)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    client.post(f"/api/obligations/{obligation}/settle")
    assert reverse(client, batch_id, "2026-12-20").status_code == 200
    # Re-open the same database: the split is re-derived from the ledger.
    from fastapi.testclient import TestClient as FreshClient

    import app.main as main_module

    with FreshClient(main_module.app) as fresh:
        state = fresh.get("/api/state").json()
        assert state["book"]["available_shares"] == 0
        assert state["book"]["owed_shares"] == 100
        assert state["batches"][0]["reversed_at"] is not None
        plan = fresh.get("/api/plan").json()
        assert plan["net_available_shares"] == -100
        # The rules still hold after restart.
        assert fresh.post(f"/api/batches/{batch_id}/arrive").status_code == 409
        assert (
            fresh.post(
                f"/api/batches/{batch_id}/supplement", json={"receipt_no": "R-2"}
            ).status_code
            == 200
        )
        after = fresh.get("/api/state").json()["book"]
        assert after["available_shares"] == 0
        assert after["owed_shares"] == 0


def test_old_schema_database_is_migrated(tmp_path, monkeypatch):
    import sqlite3

    legacy = tmp_path / "legacy.db"
    connection = sqlite3.connect(legacy)
    connection.executescript(
        """
        CREATE TABLE book (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            symbol TEXT NOT NULL,
            on_hand_shares INTEGER NOT NULL CHECK (on_hand_shares >= 0),
            available_shares INTEGER NOT NULL CHECK (available_shares >= 0),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE obligations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            due_date TEXT NOT NULL,
            shares INTEGER NOT NULL CHECK (shares > 0),
            status TEXT NOT NULL CHECK (status IN ('open', 'settled')),
            created_at TEXT NOT NULL,
            settled_at TEXT
        );
        CREATE TABLE batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            borrower TEXT NOT NULL,
            shares INTEGER NOT NULL CHECK (shares > 0),
            expected_arrival TEXT NOT NULL,
            recall_fee INTEGER NOT NULL CHECK (recall_fee >= 0),
            status TEXT NOT NULL CHECK (status IN ('pending', 'recalled', 'arrived')),
            created_at TEXT NOT NULL,
            recalled_at TEXT,
            arrived_at TEXT
        );
        INSERT INTO book VALUES
            (1, '600000', 50, 50, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO batches
            (borrower, shares, expected_arrival, recall_fee, status, created_at, recalled_at)
        VALUES ('A', 100, '2026-12-02', 5, 'recalled', '2026-01-01T00:00:00+00:00',
                '2026-01-01T00:00:00+00:00');
        """
    )
    connection.commit()
    connection.close()

    monkeypatch.setenv("DATABASE_PATH", str(legacy))
    import importlib

    import app.db as db_module
    import app.main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)
    from fastapi.testclient import TestClient as FreshClient

    with FreshClient(main_module.app) as fresh:
        state = fresh.get("/api/state").json()
        assert state["book"]["available_shares"] == 50
        assert state["book"]["owed_shares"] == 0
        assert state["batches"][0]["expected_arrival"] == "2026-12-02"
        assert state["batches"][0]["reversed_at"] is None
        assert fresh.get("/api/plan").status_code == 200
        assert fresh.post("/api/batches/1/arrive").status_code == 200
        assert fresh.get("/api/state").json()["book"]["available_shares"] == 150

