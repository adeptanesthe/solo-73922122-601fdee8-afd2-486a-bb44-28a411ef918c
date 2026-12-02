from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from wallet.app import create_app


@pytest.fixture()
def client(tmp_path):
    db = tmp_path / "wallet.db"
    app = create_app(db)
    with TestClient(app) as c:
        yield c


def add_utxo(c: TestClient, txid_byte: str, vout: int, amount: int,
             address: str = "bcrt1qwallet") -> dict:
    r = c.post("/api/utxos", json={
        "txid": txid_byte * 32, "vout": vout, "amount_sats": amount,
        "address": address,
    })
    assert r.status_code == 201, r.text
    return r.json()


def withdraw(c: TestClient, inputs: list[int], to_amount: int, fee: int,
             change_address: str | None = "bcrt1qchange",
             to_address: str = "bcrt1qrecipient", fold_dust: bool = False):
    body = {
        "to_address": to_address,
        "to_amount_sats": to_amount,
        "fee_sats": fee,
        "input_utxo_ids": inputs,
        "fold_dust": fold_dust,
    }
    if change_address is not None:
        body["change_address"] = change_address
    return c.post("/api/withdrawals", json=body)


def bump(c: TestClient, wid: str, fee: int, floor: int = 0,
         topup: int | None = None, **extra):
    body = {"fee_sats": fee, "fee_floor_sats": floor, **extra}
    if topup is not None:
        body["topup_utxo_id"] = topup
    return c.post(f"/api/withdrawals/{wid}/bump", json=body)


# ---------------------------------------------------------------------------
# UTXO + validation
# ---------------------------------------------------------------------------
def test_utxo_registration_and_duplicate(client):
    u = add_utxo(client, "aa", 0, 10_000)
    assert u["status"] == "available" and u["amount_sats"] == 10_000
    dup = client.post("/api/utxos", json={
        "txid": "aa" * 32, "vout": 0, "amount_sats": 1, "address": "x"})
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "utxo_exists"


@pytest.mark.parametrize("amount", [0, -1])
def test_non_positive_amounts_rejected(client, amount):
    r = client.post("/api/utxos", json={
        "txid": "aa" * 32, "vout": 0, "amount_sats": amount, "address": "x"})
    assert r.status_code == 422


def test_fractional_sats_rejected(client):
    r = client.post("/api/utxos", json={
        "txid": "aa" * 32, "vout": 0, "amount_sats": 1.5, "address": "x"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


class TestChangeRules:
    def test_change_zero_allowed_without_address(self, client):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 9_000, 1_000, change_address=None)
        assert r.status_code == 201
        assert r.json()["change_sats"] == 0
        assert r.json()["change_address"] is None

    def test_change_three_sats_allowed(self, client):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 6_997, 3_000)
        assert r.status_code == 201
        assert r.json()["change_sats"] == 3

    @pytest.mark.parametrize("dust", [1, 2])
    def test_dust_rejected_without_fold(self, client, dust):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 10_000 - 1_000 - dust, 1_000)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "dust_change"

    @pytest.mark.parametrize("dust", [1, 2])
    def test_dust_folded_into_fee(self, client, dust):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 10_000 - 1_000 - dust, 1_000, fold_dust=True)
        assert r.status_code == 201
        body = r.json()
        assert body["change_sats"] == 0
        assert body["merged_dust_sats"] == dust
        assert body["fee_sats"] == 1_000 + dust

    def test_insufficient_inputs(self, client):
        add_utxo(client, "aa", 0, 1_000)
        r = withdraw(client, [1], 900, 200)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "insufficient_inputs"

    def test_change_address_required(self, client):
        add_utxo(client, "aa", 0, 10_000)
        r = withdraw(client, [1], 5_000, 1_000, change_address=None)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "change_address_required"

    def test_ledger_unchanged_on_failure(self, client):
        add_utxo(client, "aa", 0, 1_000)
        before = client.get("/api/ledger").json()
        withdraw(client, [1], 900, 200)  # insufficient
        after = client.get("/api/ledger").json()
        assert [e["seq"] for e in before] == [e["seq"] for e in after]
        assert client.get("/api/utxos/1").json()["status"] == "available"


# ---------------------------------------------------------------------------
# bump rules
# ---------------------------------------------------------------------------
class TestBumpRules:
    def setup_chain(self, client):
        add_utxo(client, "aa", 0, 10_000)
        add_utxo(client, "bb", 1, 5_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        return v1

    def test_bump_keeps_recipient_and_inputs_and_raises_fee(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 2_000)
        assert r.status_code == 200, r.text
        v2 = r.json()
        assert v2["version"] == 2
        assert v2["to_address"] == v1["to_address"]
        assert v2["to_amount_sats"] == v1["to_amount_sats"]
        assert [i["utxo_id"] for i in v2["inputs"]] == [1]
        assert v2["fee_sats"] == 2_000
        assert v2["change_sats"] == 10_000 - 7_000 - 2_000
        assert v2["prev_withdrawal_id"] == v1["id"]
        assert client.get(f"/api/withdrawals/{v1['id']}").json()["status"] == "superseded"

    def test_fee_must_exceed_previous(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 1_000)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "fee_not_above_previous"

    def test_fee_must_reach_floor(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 1_500, floor=2_000)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "fee_below_floor"

    def test_recipient_is_locked(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 2_000, to_address="bcrt1qattacker")
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "recipient_locked"
        r = bump(client, v1["id"], 2_000, to_amount_sats=1_000)
        assert r.status_code == 400

    def test_topup_adds_exactly_one_available_utxo(self, client):
        v1 = self.setup_chain(client)
        v2 = bump(client, v1["id"], 2_500, floor=2_000, topup=2).json()
        assert v2["total_input_sats"] == 15_000
        assert [i["role"] for i in v2["inputs"]] == ["topup", "base"]
        assert v2["change_sats"] == 15_000 - 7_000 - 2_500
        assert client.get("/api/utxos/2").json()["status"] == "reserved"

    def test_topup_cannot_repeat_base_input(self, client):
        v1 = self.setup_chain(client)
        r = bump(client, v1["id"], 2_000, topup=1)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "topup_already_used"

    def test_topup_cannot_steal_reserved_utxo(self, client):
        add_utxo(client, "aa", 0, 10_000)
        add_utxo(client, "bb", 1, 5_000)
        add_utxo(client, "cc", 2, 5_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        other = withdraw(client, [2], 3_000, 1_000).json()
        r = bump(client, v1["id"], 2_000, topup=2)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "utxo_unavailable"
        assert other["change_sats"] == 1_000  # untouched

    def test_only_latest_version_can_be_bumped(self, client):
        v1 = self.setup_chain(client)
        v2 = bump(client, v1["id"], 2_000).json()
        r = bump(client, v1["id"], 3_000)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "version_superseded"
        r = bump(client, v2["id"], 3_000)
        assert r.status_code == 200
        assert r.json()["version"] == 3

    def test_bump_dust_can_be_folded(self, client):
        add_utxo(client, "aa", 0, 10_000)
        # v1: 10 000 - 8 000 - 1 000 = 2 000 change.
        v1 = withdraw(client, [1], 8_000, 1_000).json()
        # v2 fee 1 999 -> raw change is 1 sat, folded into the fee.
        r = bump(client, v1["id"], 1_999, fold_dust=True)
        assert r.status_code == 200, r.text
        v2 = r.json()
        assert v2["change_sats"] == 0
        assert v2["merged_dust_sats"] == 1
        assert v2["fee_sats"] == 2_000
        assert v2["change_address"] is None

    def test_bump_dust_rejected_without_fold(self, client):
        add_utxo(client, "aa", 0, 10_000)
        v1 = withdraw(client, [1], 8_000, 1_000).json()
        r = bump(client, v1["id"], 1_999)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "dust_change"

    def test_bump_rejected_when_root_confirmed(self, client):
        v1 = self.setup_chain(client)
        client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "dd" * 32})
        r = bump(client, v1["id"], 2_000)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "root_already_confirmed"

    def test_failed_bump_changes_nothing(self, client):
        v1 = self.setup_chain(client)
        before = client.get(f"/api/roots/{v1['root_id']}").json()
        r = bump(client, v1["id"], 2_000, topup=2, to_address="evil")
        assert r.status_code == 400
        after = client.get(f"/api/roots/{v1['root_id']}").json()
        assert len(after["versions"]) == len(before["versions"]) == 1
        assert after["reserved_utxo_ids"] == [1]
        assert client.get("/api/utxos/2").json()["status"] == "available"


# ---------------------------------------------------------------------------
# confirmation semantics
# ---------------------------------------------------------------------------
class TestConfirmation:
    def setup_v1_v2(self, client):
        add_utxo(client, "aa", 0, 10_000)
        add_utxo(client, "bb", 1, 5_000)
        v1 = withdraw(client, [1], 7_000, 1_000).json()
        v2 = bump(client, v1["id"], 2_500, floor=2_000, topup=2).json()
        return v1, v2

    def test_both_versions_reserve_inputs_before_confirm(self, client):
        v1, _ = self.setup_v1_v2(client)
        assert client.get("/api/utxos/1").json()["status"] == "reserved"
        assert client.get("/api/utxos/2").json()["status"] == "reserved"
        root = client.get(f"/api/roots/{v1['root_id']}").json()
        assert root["reserved_utxo_ids"] == [1, 2]

    def test_old_version_confirms_first(self, client):
        v1, v2 = self.setup_v1_v2(client)
        r = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 200, r.text
        res = r.json()
        # Only v1's input is spent.
        assert res["confirmation"]["spent_utxo_ids"] == [1]
        assert res["confirmation"]["released_utxo_ids"] == [2]
        assert res["confirmation"]["change_utxo"]["amount_sats"] == 2_000
        assert res["confirmation"]["change_utxo"]["address"] == "bcrt1qchange"
        # v2 is no longer settleable.
        assert client.get(f"/api/withdrawals/{v2['id']}").json()["status"] == "superseded"
        late = client.post(f"/api/withdrawals/{v2['id']}/confirm", json={"txid": "dd" * 32})
        assert late.status_code == 409
        assert late.json()["error"]["code"] == "root_already_confirmed"
        # No spend/change was recorded for v2.
        assert client.get("/api/utxos/1").json()["status"] == "spent"
        assert client.get("/api/utxos/2").json()["status"] == "available"

    def test_old_version_first_then_reuse_released_coin(self, client):
        """The requested self-check: confirm old version, release the top-up,
        then spend that freed coin in a fresh withdrawal."""
        v1, _ = self.setup_v1_v2(client)
        client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        freed = client.get("/api/utxos/2").json()
        assert freed["status"] == "available" and freed["reserved_by_root_id"] is None

        # The change output created by v1 is also available.
        change = client.get("/api/utxos", params={"status": "available"}).json()
        change_ids = [u["id"] for u in change]
        assert 2 in change_ids and 3 in change_ids

        r = withdraw(client, [2], 4_000, 900)
        assert r.status_code == 201, r.text
        w = r.json()
        assert w["change_sats"] == 100
        # Freed coin is now reserved by the new root, not the old one.
        u2 = client.get("/api/utxos/2").json()
        assert u2["status"] == "reserved"
        assert u2["reserved_by_root_id"] == w["root_id"]

        ok = client.post(f"/api/withdrawals/{w['id']}/confirm", json={"txid": "ee" * 32})
        assert ok.status_code == 200
        assert client.get("/api/utxos/2").json()["status"] == "spent"

    def test_new_version_confirms_first(self, client):
        v1, v2 = self.setup_v1_v2(client)
        r = client.post(f"/api/withdrawals/{v2['id']}/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["confirmation"]["spent_utxo_ids"] == [1, 2]
        assert res["confirmation"]["released_utxo_ids"] == []
        assert res["confirmation"]["change_utxo"]["amount_sats"] == 5_500
        # v1 cannot settle afterwards.
        late = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "dd" * 32})
        assert late.status_code == 409

    def test_same_version_replay_is_identical(self, client):
        v1, _ = self.setup_v1_v2(client)
        first = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        second = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        assert second.status_code == 200
        assert second.json() == first.json()
        # Replay does not create a second change UTXO.
        utxos = client.get("/api/utxos").json()
        assert len([u for u in utxos if u["origin"] == "change"]) == 1

    def test_replay_with_different_txid_rejected(self, client):
        v1, _ = self.setup_v1_v2(client)
        client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        r = client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "dd" * 32})
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "confirmation_txid_mismatch"

    def test_confirm_txid_collision_rejected_and_rolled_back(self, client):
        v1, _ = self.setup_v1_v2(client)
        client.post(f"/api/withdrawals/{v1['id']}/confirm", json={"txid": "cc" * 32})
        add_utxo(client, "ff", 0, 9_000)
        w = withdraw(client, [4], 5_000, 1_000).json()
        r = client.post(f"/api/withdrawals/{w['id']}/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "txid_already_used"
        assert client.get(f"/api/withdrawals/{w['id']}").json()["status"] == "pending"
        assert client.get("/api/utxos/4").json()["status"] == "reserved"

    def test_confirm_unknown_withdrawal(self, client):
        r = client.post("/api/withdrawals/nope/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 404

    def test_zero_change_confirmation_has_no_change_utxo(self, client):
        add_utxo(client, "aa", 0, 10_000)
        w = withdraw(client, [1], 9_000, 1_000, change_address=None).json()
        r = client.post(f"/api/withdrawals/{w['id']}/confirm", json={"txid": "cc" * 32})
        assert r.status_code == 200
        assert r.json()["confirmation"]["change_utxo"] is None


# ---------------------------------------------------------------------------
# ordering, concurrency, durability
# ---------------------------------------------------------------------------
def test_operations_are_serialised_in_arrival_order(client):
    add_utxo(client, "aa", 0, 10_000)
    v1 = withdraw(client, [1], 7_000, 1_000).json()
    results: list[tuple[str, int]] = []
    lock = threading.Lock()

    def bump_worker(fee: int) -> None:
        r = bump(client, v1["id"], fee)
        with lock:
            results.append((f"bump{fee}", r.status_code))

    def confirm_worker() -> None:
        r = client.post(f"/api/withdrawals/{v1['id']}/confirm",
                        json={"txid": "cc" * 32})
        with lock:
            results.append(("confirm", r.status_code))

    threads = [threading.Thread(target=confirm_worker)]
    threads += [threading.Thread(target=bump_worker, args=(f,))
                for f in (2_000, 3_000, 4_000)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    statuses = [code for _, code in results]
    # Exactly one confirmation can win; every bump either succeeds before it
    # (200) or is refused after it (409) -- never a 500 or partial state.
    assert statuses.count(200) >= 1
    assert all(code in (200, 409) for code in statuses)
    root = client.get(f"/api/roots/{v1['root_id']}").json()
    assert root["status"] == "confirmed"
    assert len([v for v in root["versions"] if v["status"] == "confirmed"]) == 1
    ledger_ops = [e["op"] for e in client.get("/api/ledger").json()]
    assert ledger_ops.count("withdrawal_confirmed") == 1


def test_timeout_like_failure_rolls_back_whole_operation(client, monkeypatch):
    """Simulate the DB failing midway through a bump and assert nothing stuck."""
    add_utxo(client, "aa", 0, 10_000)
    add_utxo(client, "bb", 1, 5_000)
    v1 = withdraw(client, [1], 7_000, 1_000).json()
    before_root = client.get(f"/api/roots/{v1['root_id']}").json()

    import wallet.service as service_mod

    original = service_mod.WalletService._ledger

    def explode(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(service_mod.WalletService, "_ledger", staticmethod(explode))
    with pytest.raises(sqlite3.OperationalError):
        bump(client, v1["id"], 2_000, topup=2)
    monkeypatch.setattr(service_mod.WalletService, "_ledger",
                        staticmethod(original))

    after_root = client.get(f"/api/roots/{v1['root_id']}").json()
    assert after_root["versions"] == before_root["versions"]
    assert after_root["reserved_utxo_ids"] == [1]
    assert client.get("/api/utxos/2").json()["status"] == "available"


def test_state_survives_restart(tmp_path):
    db = tmp_path / "wallet.db"
    app1 = create_app(db)
    with TestClient(app1) as c1:
        c1.post("/api/utxos", json={"txid": "aa" * 32, "vout": 0,
                                    "amount_sats": 10_000, "address": "w"})
        v1 = c1.post("/api/withdrawals", json={
            "to_address": "r", "to_amount_sats": 7_000, "fee_sats": 1_000,
            "input_utxo_ids": [1], "change_address": "ch"}).json()
        v2 = c1.post(f"/api/withdrawals/{v1['id']}/bump",
                     json={"fee_sats": 2_000}).json()

    app2 = create_app(db)
    with TestClient(app2) as c2:
        root = c2.get(f"/api/roots/{v1['root_id']}").json()
        assert [v["version"] for v in root["versions"]] == [1, 2]
        assert root["reserved_utxo_ids"] == [1]
        # A pending version can still be bumped after restart.
        v3 = c2.post(f"/api/withdrawals/{v2['id']}/bump",
                     json={"fee_sats": 3_000})
        assert v3.status_code == 200
        assert v3.json()["version"] == 3
        # And confirmation still works.
        r = c2.post(f"/api/withdrawals/{v3.json()['id']}/confirm",
                    json={"txid": "cc" * 32})
        assert r.status_code == 200
        assert r.json()["confirmation"]["spent_utxo_ids"] == [1]
        assert c2.get("/api/utxos/1").json()["status"] == "spent"


def test_openapi_and_docs_available(client):
    assert client.get("/openapi.json").status_code == 200
    docs = client.get("/docs")
    assert docs.status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/api/withdrawals/{withdrawal_id}/bump" in spec["paths"]
    # Examples are embedded for Swagger "Try it out".
    schema = spec["components"]["schemas"]["WithdrawalCreate"]
    assert "examples" in schema


# ---------------------------------------------------------------------------
# consolidation arrivals
# ---------------------------------------------------------------------------
CONSOL_ADDR = "bcrt1qconsolidation"


@pytest.fixture()
def cclient(tmp_path):
    """Client with a consolidation address configured at startup."""
    db = tmp_path / "wallet.db"
    app = create_app(db, consolidation_address=CONSOL_ADDR)
    with TestClient(app) as c:
        yield c


def confirm(c: TestClient, wid: str, txid: str):
    return c.post(f"/api/withdrawals/{wid}/confirm", json={"txid": txid})


def consolidate(c: TestClient, inputs: list[int], to_amount: int, fee: int,
                txid: str = "dd" * 32,
                change_address: str | None = "bcrt1qchange") -> dict:
    """Withdraw to the consolidation address and confirm it."""
    w = withdraw(c, inputs, to_amount, fee, change_address=change_address,
                 to_address=CONSOL_ADDR)
    assert w.status_code == 201, w.text
    wid = w.json()["id"]
    r = confirm(c, wid, txid)
    assert r.status_code == 200, r.text
    return r.json()


def arrival_body(txid: str, recipient_vout: int, recipient_amount: int,
                 change: dict | None = None,
                 recipient_address: str = CONSOL_ADDR) -> dict:
    body = {
        "txid": txid,
        "recipient": {
            "vout": recipient_vout,
            "address": recipient_address,
            "amount_sats": recipient_amount,
        },
    }
    if change is not None:
        body["change"] = change
    return body


class TestConsolidationArrival:
    def test_arrival_books_recipient_and_rebooks_change(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        res = consolidate(cclient, [1], 7_000, 1_000)
        change_coin = res["confirmation"]["change_utxo"]
        assert change_coin["vout"] == 1  # tentative index assigned at confirm

        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 2, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 201, r.text
        out = r.json()
        # Recipient is a fresh, available UTXO; its coin id is returned.
        recipient = out["recipient"]
        assert recipient["txid"] == "dd" * 32
        assert recipient["vout"] == 0
        assert recipient["amount_sats"] == 7_000
        coin = cclient.get(f"/api/utxos/{recipient['utxo_id']}").json()
        assert coin["status"] == "available"
        assert coin["origin"] == "consolidation"
        assert coin["consolidation_from_withdrawal_id"] == out["withdrawal_id"]
        # Change keeps its original coin id and is re-booked to the real vout.
        assert out["change"]["utxo_id"] == change_coin["utxo_id"]
        assert out["change"]["vout"] == 2
        moved = cclient.get(f"/api/utxos/{change_coin['utxo_id']}").json()
        assert moved["vout"] == 2
        assert moved["origin"] == "change"
        assert moved["status"] == "available"

    def test_recipient_reuses_tentative_change_index(self, cclient):
        """收款复用暂记编号：找零改记到实际编号 0，收款落在找零腾出的 1。"""
        add_utxo(cclient, "aa", 0, 10_000)
        res = consolidate(cclient, [1], 7_000, 1_000)
        change_id = res["confirmation"]["change_utxo"]["utxo_id"]
        assert res["confirmation"]["change_utxo"]["vout"] == 1

        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 1, 7_000,  # recipient takes the index freed by change
            change={"vout": 0, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["change"]["utxo_id"] == change_id
        assert out["change"]["vout"] == 0
        assert out["recipient"]["vout"] == 1
        coins = {u["id"]: u for u in cclient.get("/api/utxos").json()}
        assert coins[change_id]["vout"] == 0
        assert coins[out["recipient"]["utxo_id"]]["vout"] == 1

    def test_arrival_without_change(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 9_000, 1_000, change_address=None)
        r = cclient.post("/api/consolidation-arrivals",
                         json=arrival_body("dd" * 32, 0, 9_000))
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["change"] is None
        assert out["recipient"]["amount_sats"] == 9_000

    def test_only_consolidation_withdrawals_accepted(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        w = withdraw(cclient, [1], 7_000, 1_000,
                     to_address="bcrt1qsomeoneelse").json()
        confirm(cclient, w["id"], "dd" * 32)
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 7_000, recipient_address="bcrt1qsomeoneelse",
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "not_consolidation_withdrawal"

    def test_unknown_txid_rejected(self, cclient):
        r = cclient.post("/api/consolidation-arrivals",
                         json=arrival_body("ee" * 32, 0, 7_000))
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "confirmation_not_found"

    def test_pending_withdrawal_txid_rejected(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        withdraw(cclient, [1], 7_000, 1_000, to_address=CONSOL_ADDR)
        r = cclient.post("/api/consolidation-arrivals",
                         json=arrival_body("ee" * 32, 0, 7_000))
        assert r.status_code == 404

    def test_not_configured(self, client):
        """Without a startup consolidation address nothing is accepted."""
        add_utxo(client, "aa", 0, 10_000)
        w = withdraw(client, [1], 7_000, 1_000, to_address=CONSOL_ADDR).json()
        confirm(client, w["id"], "dd" * 32)
        r = client.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "consolidation_not_configured"

    @pytest.mark.parametrize("field,value", [
        ("amount_sats", 6_999),
        ("address", "bcrt1qwrong"),
    ])
    def test_recipient_mismatch_rolls_back(self, cclient, field, value):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 7_000, 1_000)
        body = arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 2_000})
        body["recipient"][field] = value
        before_utxos = cclient.get("/api/utxos").json()
        before_ledger = cclient.get("/api/ledger").json()
        r = cclient.post("/api/consolidation-arrivals", json=body)
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "recipient_mismatch"
        # 整笔退回：无新币、找零编号不变、无流水。
        assert cclient.get("/api/utxos").json() == before_utxos
        assert cclient.get("/api/ledger").json() == before_ledger

    def test_change_mismatch_rolls_back(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 7_000, 1_000)
        before_utxos = cclient.get("/api/utxos").json()
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 1_999},
        ))
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "change_mismatch"
        assert cclient.get("/api/utxos").json() == before_utxos

    def test_change_required_when_confirmed_version_had_change(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 7_000, 1_000)
        r = cclient.post("/api/consolidation-arrivals",
                         json=arrival_body("dd" * 32, 0, 7_000))
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "change_required"

    def test_unexpected_change_rejected(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 9_000, 1_000, change_address=None)
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 9_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 3},
        ))
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "unexpected_change"

    def test_duplicate_vout_within_report_rejected(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 7_000, 1_000)
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 1, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "duplicate_vout"

    def test_recipient_vout_conflicting_other_coin_rolls_back(self, cclient):
        """编号与其他币冲突时整笔退回。"""
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 7_000, 1_000)
        # Someone registers a synthetic coin on the confirmation txid.
        squat = add_utxo(cclient, "dd", 5, 100)
        before_utxos = cclient.get("/api/utxos").json()
        before_ledger = cclient.get("/api/ledger").json()
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 5, 7_000,
            change={"vout": 0, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "vout_conflict"
        assert cclient.get("/api/utxos").json() == before_utxos
        assert cclient.get("/api/ledger").json() == before_ledger
        coin = cclient.get(f"/api/utxos/{squat['id']}").json()
        assert coin["status"] == "available"

    def test_change_target_vout_conflict_rolls_back(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        res = consolidate(cclient, [1], 7_000, 1_000)
        change_id = res["confirmation"]["change_utxo"]["utxo_id"]
        add_utxo(cclient, "dd", 5, 100)
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 5, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "vout_conflict"
        # The change coin was not moved and no recipient was booked.
        assert cclient.get(f"/api/utxos/{change_id}").json()["vout"] == 1
        assert len(cclient.get("/api/utxos").json()) == 3

    def test_change_coin_keeps_id_and_spend_records(self, cclient):
        """归账保留原币号与花费记录，即使找零币已被花掉。"""
        add_utxo(cclient, "aa", 0, 10_000)
        res = consolidate(cclient, [1], 7_000, 1_000)
        change_id = res["confirmation"]["change_utxo"]["utxo_id"]
        # The change coin is spent by another withdrawal before the arrival.
        w2 = withdraw(cclient, [change_id], 1_500, 400).json()
        confirm(cclient, w2["id"], "ee" * 32)
        spent = cclient.get(f"/api/utxos/{change_id}").json()
        assert spent["status"] == "spent"
        assert spent["spent_by_withdrawal_id"] == w2["id"]

        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 3, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 201, r.text
        coin = cclient.get(f"/api/utxos/{change_id}").json()
        assert coin["vout"] == 3                      # re-booked to real index
        assert coin["status"] == "spent"              # spend record preserved
        assert coin["spent_by_withdrawal_id"] == w2["id"]

    def test_change_coin_reservation_preserved(self, cclient):
        """归账保留原币号与占用记录，即使找零币正被占用。"""
        add_utxo(cclient, "aa", 0, 10_000)
        res = consolidate(cclient, [1], 7_000, 1_000)
        change_id = res["confirmation"]["change_utxo"]["utxo_id"]
        w2 = withdraw(cclient, [change_id], 1_500, 400).json()
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 1, 7_000,
            change={"vout": 0, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 201, r.text
        coin = cclient.get(f"/api/utxos/{change_id}").json()
        assert coin["vout"] == 0
        assert coin["status"] == "reserved"
        assert coin["reserved_by_root_id"] == w2["root_id"]

    def test_identical_replay_returns_original_coin_id(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 7_000, 1_000)
        body = arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 2_000})
        first = cclient.post("/api/consolidation-arrivals", json=body)
        assert first.status_code == 201
        replay = cclient.post("/api/consolidation-arrivals", json=body)
        assert replay.status_code == 201
        assert replay.json() == first.json()
        assert (replay.json()["recipient"]["utxo_id"]
                == first.json()["recipient"]["utxo_id"])
        # No second coin was created by the replay.
        assert len(cclient.get("/api/utxos").json()) == 3

    @pytest.mark.parametrize("mutate", [
        lambda b: b["recipient"].update(vout=3),
        lambda b: b["recipient"].update(amount_sats=7_001),
        lambda b: b["change"].update(vout=4),
        lambda b: b.update(change=None),
    ])
    def test_modified_replay_rejected(self, cclient, mutate):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 7_000, 1_000)
        body = arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 2_000})
        first = cclient.post("/api/consolidation-arrivals", json=body)
        assert first.status_code == 201
        mutate(body)
        r = cclient.post("/api/consolidation-arrivals", json=body)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "arrival_mismatch"

    def test_confirm_replay_returns_first_receipt_after_arrival(self, cclient):
        """原确认接口重报按首次回执返回，即使找零编号已被归账改写。"""
        add_utxo(cclient, "aa", 0, 10_000)
        w = withdraw(cclient, [1], 7_000, 1_000, to_address=CONSOL_ADDR).json()
        first = confirm(cclient, w["id"], "dd" * 32)
        assert first.json()["confirmation"]["change_utxo"]["vout"] == 1
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 1, 7_000,
            change={"vout": 0, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 201
        replay = confirm(cclient, w["id"], "dd" * 32)
        assert replay.status_code == 200
        assert replay.json() == first.json()
        assert replay.json()["confirmation"]["change_utxo"]["vout"] == 1

    def test_fractional_amounts_rejected(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 7_000, 1_000)
        body = arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 2_000})
        body["recipient"]["amount_sats"] = 7000.5
        r = cclient.post("/api/consolidation-arrivals", json=body)
        assert r.status_code == 422

    def test_arrival_visible_in_ledger(self, cclient):
        add_utxo(cclient, "aa", 0, 10_000)
        consolidate(cclient, [1], 7_000, 1_000)
        cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        ops = [e["op"] for e in cclient.get("/api/ledger").json()]
        assert ops[-1] == "consolidation_arrived"

    def test_details_checked_against_confirmed_version(self, cclient):
        """按实际确认的版本核对：v2 确认后，v1 的找零额不被接受。"""
        add_utxo(cclient, "aa", 0, 10_000)
        add_utxo(cclient, "bb", 1, 5_000)
        v1 = withdraw(cclient, [1], 7_000, 1_000, to_address=CONSOL_ADDR).json()
        v2 = bump(cclient, v1["id"], 2_500, floor=2_000, topup=2,
                  change_address="bcrt1qchange").json()
        assert v2["change_sats"] == 5_500  # v1 had 2 000
        confirm(cclient, v2["id"], "dd" * 32)
        # v1's change amount does not match the confirmed version.
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "change_mismatch"
        # The confirmed version's actual change is booked.
        r = cclient.post("/api/consolidation-arrivals", json=arrival_body(
            "dd" * 32, 0, 7_000,
            change={"vout": 1, "address": "bcrt1qchange", "amount_sats": 5_500},
        ))
        assert r.status_code == 201
        assert r.json()["change"]["amount_sats"] == 5_500


def test_arrival_replay_survives_restart(tmp_path):
    """重启后仍可重报：归集重报返回原币号，确认重报按首次回执返回。"""
    db = tmp_path / "wallet.db"
    app1 = create_app(db, consolidation_address=CONSOL_ADDR)
    with TestClient(app1) as c1:
        c1.post("/api/utxos", json={"txid": "aa" * 32, "vout": 0,
                                    "amount_sats": 10_000, "address": "w"})
        w = c1.post("/api/withdrawals", json={
            "to_address": CONSOL_ADDR, "to_amount_sats": 7_000,
            "fee_sats": 1_000, "input_utxo_ids": [1],
            "change_address": "bcrt1qchange"}).json()
        first_confirm = c1.post(
            f"/api/withdrawals/{w['id']}/confirm",
            json={"txid": "dd" * 32}).json()
        body = arrival_body(
            "dd" * 32, 1, 7_000,
            change={"vout": 0, "address": "bcrt1qchange", "amount_sats": 2_000})
        first_arrival = c1.post("/api/consolidation-arrivals", json=body)
        assert first_arrival.status_code == 201

    app2 = create_app(db, consolidation_address=CONSOL_ADDR)
    with TestClient(app2) as c2:
        replay = c2.post("/api/consolidation-arrivals", json=body)
        assert replay.status_code == 201
        assert replay.json() == first_arrival.json()
        assert (replay.json()["recipient"]["utxo_id"]
                == first_arrival.json()["recipient"]["utxo_id"])
        # 确认重报仍按首次回执返回（找零为暂记编号 1）。
        confirm_replay = c2.post(f"/api/withdrawals/{w['id']}/confirm",
                                 json={"txid": "dd" * 32})
        assert confirm_replay.json() == first_confirm
        assert (confirm_replay.json()["confirmation"]["change_utxo"]["vout"]
                == 1)
        # 改报仍被拒绝。
        changed = arrival_body(
            "dd" * 32, 2, 7_000,
            change={"vout": 0, "address": "bcrt1qchange", "amount_sats": 2_000})
        r = c2.post("/api/consolidation-arrivals", json=changed)
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "arrival_mismatch"


# Schema of the previous release, before consolidation arrivals existed.
OLD_SCHEMA = """
CREATE TABLE utxos (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    txid          TEXT    NOT NULL,
    vout          INTEGER NOT NULL,
    amount_sats   INTEGER NOT NULL CHECK (amount_sats > 0),
    address       TEXT    NOT NULL,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (txid, vout)
);
CREATE TABLE withdrawals (
    seq                  INTEGER PRIMARY KEY AUTOINCREMENT,
    id                   TEXT    NOT NULL UNIQUE,
    root_id              TEXT    NOT NULL,
    version              INTEGER NOT NULL,
    to_address           TEXT    NOT NULL,
    to_amount_sats       INTEGER NOT NULL CHECK (to_amount_sats > 0),
    fee_sats             INTEGER NOT NULL CHECK (fee_sats > 0),
    change_sats          INTEGER NOT NULL CHECK (change_sats >= 0),
    change_address       TEXT,
    prev_withdrawal_id   TEXT    REFERENCES withdrawals(id),
    fee_floor_sats       INTEGER NOT NULL DEFAULT 0,
    merged_dust_sats     INTEGER NOT NULL DEFAULT 0,
    status               TEXT    NOT NULL CHECK (status IN ('pending', 'confirmed', 'superseded')),
    confirm_txid         TEXT,
    confirmed_at         TEXT,
    released_utxo_ids    TEXT    NOT NULL DEFAULT '[]',
    created_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (root_id, version),
    CHECK (change_sats = 0 OR change_sats >= 3)
);
CREATE UNIQUE INDEX idx_withdrawals_confirm_txid
    ON withdrawals (confirm_txid) WHERE confirm_txid IS NOT NULL;
CREATE TABLE withdrawal_inputs (
    withdrawal_id  TEXT    NOT NULL REFERENCES withdrawals(id),
    utxo_id        INTEGER NOT NULL REFERENCES utxos(id),
    role           TEXT    NOT NULL CHECK (role IN ('base', 'topup')),
    amount_sats    INTEGER NOT NULL,
    PRIMARY KEY (withdrawal_id, utxo_id)
);
CREATE TABLE withdrawal_reservations (
    utxo_id     INTEGER PRIMARY KEY REFERENCES utxos(id),
    root_id     TEXT    NOT NULL,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE spends (
    utxo_id        INTEGER PRIMARY KEY REFERENCES utxos(id),
    withdrawal_id  TEXT    NOT NULL REFERENCES withdrawals(id),
    spent_at       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE change_outputs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    withdrawal_id  TEXT    NOT NULL REFERENCES withdrawals(id),
    change_index   INTEGER NOT NULL,
    address        TEXT    NOT NULL,
    amount_sats    INTEGER NOT NULL CHECK (amount_sats > 0),
    utxo_id        INTEGER NOT NULL REFERENCES utxos(id),
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (withdrawal_id)
);
CREATE TABLE ledger (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    op             TEXT    NOT NULL,
    root_id        TEXT,
    withdrawal_id  TEXT,
    detail         TEXT    NOT NULL,
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
"""


def test_old_sqlite_volume_reusable(tmp_path):
    """旧 SQLite 卷可续用：老库直接打开，归集、重报、重启都正常。"""
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(OLD_SCHEMA)
    now = "2026-01-01T00:00:00.000Z"
    # A withdrawal to the consolidation address confirmed before the upgrade:
    # input coin 1 spent, change coin 2 recorded at the tentative vout 1.
    conn.execute(
        "INSERT INTO utxos (id, txid, vout, amount_sats, address, created_at) "
        "VALUES (1, ?, 0, 10000, 'bcrt1qwallet', ?)", ("aa" * 32, now))
    conn.execute(
        "INSERT INTO withdrawals (id, root_id, version, to_address, "
        "to_amount_sats, fee_sats, change_sats, change_address, status, "
        "confirm_txid, confirmed_at, created_at) VALUES ('w1', 'r1', 1, ?, "
        "7000, 1000, 2000, 'bcrt1qchange', 'confirmed', ?, ?, ?)",
        (CONSOL_ADDR, "cc" * 32, now, now))
    conn.execute(
        "INSERT INTO withdrawal_inputs (withdrawal_id, utxo_id, role, "
        "amount_sats) VALUES ('w1', 1, 'base', 10000)")
    conn.execute(
        "INSERT INTO spends (utxo_id, withdrawal_id, spent_at) "
        "VALUES (1, 'w1', ?)", (now,))
    conn.execute(
        "INSERT INTO utxos (id, txid, vout, amount_sats, address, created_at) "
        "VALUES (2, ?, 1, 2000, 'bcrt1qchange', ?)", ("cc" * 32, now))
    conn.execute(
        "INSERT INTO change_outputs (withdrawal_id, change_index, address, "
        "amount_sats, utxo_id, created_at) "
        "VALUES ('w1', 1, 'bcrt1qchange', 2000, 2, ?)", (now,))
    conn.commit()
    conn.close()

    app = create_app(db, consolidation_address=CONSOL_ADDR)
    with TestClient(app) as c:
        # The pre-upgrade confirmation replays its first receipt.
        replay = confirm(c, "w1", "cc" * 32)
        assert replay.status_code == 200
        assert replay.json()["confirmation"]["change_utxo"]["vout"] == 1
        assert replay.json()["confirmation"]["spent_utxo_ids"] == [1]

        # The old confirmed withdrawal accepts an arrival report; the
        # recipient reuses the tentative index the change coin vacates.
        r = c.post("/api/consolidation-arrivals", json=arrival_body(
            "cc" * 32, 1, 7_000,
            change={"vout": 0, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["change"]["utxo_id"] == 2
        assert out["change"]["vout"] == 0
        recipient_id = out["recipient"]["utxo_id"]
        assert c.get(f"/api/utxos/{recipient_id}").json()["vout"] == 1

        # Replays after the arrival still return the first receipt.
        replay2 = confirm(c, "w1", "cc" * 32)
        assert replay2.json() == replay.json()

    # Restart against the migrated volume: everything still replays.
    app2 = create_app(db, consolidation_address=CONSOL_ADDR)
    with TestClient(app2) as c2:
        again = c2.post("/api/consolidation-arrivals", json=arrival_body(
            "cc" * 32, 1, 7_000,
            change={"vout": 0, "address": "bcrt1qchange", "amount_sats": 2_000},
        ))
        assert again.status_code == 201
        assert again.json()["recipient"]["utxo_id"] == recipient_id
        replay3 = confirm(c2, "w1", "cc" * 32)
        assert replay3.json()["confirmation"]["change_utxo"]["vout"] == 1


def test_openapi_includes_consolidation_arrival(client):
    spec = client.get("/openapi.json").json()
    assert "/api/consolidation-arrivals" in spec["paths"]
    schema = spec["components"]["schemas"]["ConsolidationArrivalCreate"]
    assert "examples" in schema
