"""
Comprehensive automated test suite for Blanket Run.

Tests all 15+ required scenarios including multi-threaded concurrency races,
atomic stock reservation/release, mid-route requirement changes, volunteer
verification & auth separation, Cognito claim enforcement via lambda_handler,
and DynamoDB TransactWriteItems contract verification.
"""

from __future__ import annotations

import json
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock

# Ensure backend/src is importable
SRC_DIR = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC_DIR))

from app import create_app
from auth import create_access_token
from lambda_handler import lambda_handler
from store import (
    BlanketRunService,
    DEFAULT_COLLECTION_POINT_ID,
    DynamoDBAtomicOperations,
    InsufficientStockError,
    inventory_key,
)


class BlanketRunTestCase(unittest.TestCase):
    def setUp(self):
        self.service = BlanketRunService(persistence_path=None)
        self.service.add_organization_user("admin@blanketrun.local", "OrgAdmin@2026", "Org Admin")
        self.service.create_collection_point("Collection Point A", "MG Road", cp_id=DEFAULT_COLLECTION_POINT_ID)
        self.service.create_collection_point("Collection Point B", "Indiranagar", cp_id="cp-b")

        self.app = create_app(service=self.service, seed=False, persistence_path="")
        self.client = self.app.test_client()

        # Login as organization admin
        resp = self.client.post(
            "/auth/organization/login",
            json={"email": "admin@blanketrun.local", "password": "OrgAdmin@2026"},
        )
        self.assertEqual(resp.status_code, 200)
        self.org_token = resp.get_json()["data"]["accessToken"]
        self.org_headers = {"Authorization": f"Bearer {self.org_token}"}

    # -- helpers -------------------------------------------------------------

    def _register_and_verify_volunteer(self, name: str, phone: str, email: str, password: str = "Pass@1234"):
        reg = self.client.post(
            "/blanket-run-api",
            json={
                "type": "volunteer",
                "volunteerName": name,
                "phone": phone,
                "email": email,
                "volunteerType": "delivery",
                "location": "Central",
                "availability": "flexible",
                "message": "Ready to help",
                "consent": True,
            },
        )
        self.assertEqual(reg.status_code, 201)
        vol = reg.get_json()["data"]

        ver = self.client.post(
            "/organization/verify-volunteer",
            headers=self.org_headers,
            json={"volunteerId": vol["id"]},
        )
        self.assertEqual(ver.status_code, 200)
        code = ver.get_json()["data"]["verificationCode"]

        act = self.client.post(
            "/auth/volunteer/set-password",
            json={"email": email, "verificationCode": code, "password": password},
        )
        self.assertEqual(act.status_code, 200)

        login = self.client.post(
            "/auth/volunteer/login",
            json={"email": email, "password": password},
        )
        self.assertEqual(login.status_code, 200)
        token = login.get_json()["data"]["accessToken"]
        return vol["id"], token, {"Authorization": f"Bearer {token}"}

    def _stock_blankets(self, cp_id: str, qty: int, donor_phone: str = "9000000001"):
        d = self.client.post(
            "/blanket-run-api",
            json={
                "type": "donation",
                "donorName": "Donor Test",
                "phone": donor_phone,
                "email": "donor@example.com",
                "itemType": "Blankets",
                "quantity": qty,
                "condition": "New",
                "location": "MG Road",
                "collection": "Drop-off",
                "collectionPointId": cp_id,
            },
        )
        self.assertEqual(d.status_code, 201)
        don_id = d.get_json()["data"]["id"]
        self.assertEqual(
            self.client.post("/organization/accept-donation", headers=self.org_headers, json={"donationId": don_id}).status_code,
            200,
        )
        v = self.client.post(
            "/organization/verify-donation",
            headers=self.org_headers,
            json={"donationId": don_id, "quantityReceived": qty, "collectionPointId": cp_id},
        )
        self.assertEqual(v.status_code, 200)
        return don_id

    def _create_approved_request(self, shelter: str, qty: int, essential: str = "blankets", cp_id: str | None = DEFAULT_COLLECTION_POINT_ID):
        r = self.client.post(
            "/blanket-run-api",
            json={
                "type": "help_request",
                "requesterType": "shelter",
                "requesterName": "Shelter Lead",
                "shelterName": shelter,
                "phone": "9111111111",
                "email": "shelter@example.com",
                "location": "Shelter Address",
                "peopleCount": qty,
                "essentialType": essential,
                "essentialQuantity": qty,
                "reason": "Winter need",
                "consent": True,
            },
        )
        self.assertEqual(r.status_code, 201)
        req_id = r.get_json()["data"]["id"]
        a = self.client.post(
            "/organization/approve-request",
            headers=self.org_headers,
            json={"requestId": req_id, "collectionPointId": cp_id},
        )
        self.assertEqual(a.status_code, 200)
        return req_id

    def _get_inv(self, cp_id: str, essential: str = "blankets"):
        return self.service.inventory[inventory_key(cp_id, essential)]

    def _assert_inventory_invariant(self, cp_id: str, essential: str = "blankets"):
        inv = self._get_inv(cp_id, essential)
        self.assertGreaterEqual(inv["available"], 0)
        self.assertGreaterEqual(inv["reserved"], 0)
        self.assertGreaterEqual(inv["delivered"], 0)
        self.assertEqual(inv["totalDonated"], inv["available"] + inv["reserved"] + inv["delivered"])

    # -- 1. Volunteer registration -------------------------------------------
    def test_01_volunteer_registration_starts_pending(self):
        resp = self.client.post(
            "/blanket-run-api",
            json={
                "type": "volunteer",
                "volunteerName": "Asha Kumar",
                "phone": "9876543210",
                "email": "asha@example.com",
                "volunteerType": "both",
                "location": "South City",
                "availability": "weekends",
                "message": "Happy to assist",
                "consent": True,
            },
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()["data"]
        self.assertEqual(data["status"], "pending")
        self.assertEqual(data["verificationStatus"], "pending")
        # Duplicate registration rejected
        dup = self.client.post(
            "/blanket-run-api",
            json={
                "type": "volunteer",
                "volunteerName": "Asha Duplicate",
                "phone": "9876543210",
                "email": "asha@example.com",
                "volunteerType": "both",
                "location": "South City",
                "availability": "weekends",
                "consent": True,
            },
        )
        self.assertEqual(dup.status_code, 409)

    # -- 2. Pending volunteer cannot access dashboard ------------------------
    def test_02_pending_volunteer_cannot_login_or_access_dashboard(self):
        self.client.post(
            "/blanket-run-api",
            json={
                "type": "volunteer",
                "volunteerName": "Pending Vol",
                "phone": "9876543211",
                "email": "pending@example.com",
                "volunteerType": "delivery",
                "location": "Central",
                "availability": "weekdays",
                "consent": True,
            },
        )
        # Login rejected
        login = self.client.post(
            "/auth/volunteer/login",
            json={"email": "pending@example.com", "password": "SomePassword"},
        )
        self.assertEqual(login.status_code, 403)
        # Direct unauthenticated access to approved-requests / my-pickups blocked
        self.assertEqual(self.client.get("/volunteer/approved-requests").status_code, 401)
        self.assertEqual(self.client.get("/volunteer/my-pickups?phone=9876543211").status_code, 401)
        # Forged token for pending volunteer still blocked server-side by status check
        forged_vol_token = create_access_token(
            subject="fake-pending",
            role="volunteer",
            email="pending@example.com",
            name="Pending Vol",
        )
        self.assertEqual(
            self.client.get(
                "/volunteer/approved-requests",
                headers={"Authorization": f"Bearer {forged_vol_token}"},
            ).status_code,
            403,
        )

    # -- 3. Verified volunteer can log in ------------------------------------
    def test_03_verified_volunteer_can_login_and_view_requests(self):
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 20)
        self._create_approved_request("Shelter One", 5)
        _, _, vol_headers = self._register_and_verify_volunteer("Vikram", "9876501001", "vikram@example.com")

        resp = self.client.get("/volunteer/approved-requests", headers=vol_headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.get_json()["data"]), 1)
        # Verified volunteer cannot access organization dashboard
        self.assertEqual(self.client.get("/organization/dashboard", headers=vol_headers).status_code, 403)

    # -- 4. Unverified volunteer cannot claim a pickup -----------------------
    def test_04_unverified_volunteer_cannot_claim_pickup_and_no_phone_spoof(self):
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 20)
        req_id = self._create_approved_request("Shelter One", 5)
        # Register pending volunteer
        reg = self.client.post(
            "/blanket-run-api",
            json={
                "type": "volunteer",
                "volunteerName": "Unverified",
                "phone": "9876509999",
                "email": "unverified@example.com",
                "volunteerType": "delivery",
                "location": "Central",
                "availability": "flexible",
                "consent": True,
            },
        )
        unverified_id = reg.get_json()["data"]["id"]

        # Unauthenticated phone-number claim fails
        resp1 = self.client.post(
            "/volunteer/claim-request",
            json={"requestId": req_id, "volunteerPhone": "9876509999"},
        )
        self.assertEqual(resp1.status_code, 401)

        # Authenticated token for unverified volunteer fails
        unver_token = create_access_token(
            subject=unverified_id,
            role="volunteer",
            email="unverified@example.com",
            volunteer_id=unverified_id,
        )
        resp2 = self.client.post(
            "/volunteer/claim-request",
            headers={"Authorization": f"Bearer {unver_token}"},
            json={"requestId": req_id},
        )
        self.assertEqual(resp2.status_code, 403)

        # Verified volunteer spoofing someone else's phone still owns claim as themselves
        v1_id, _, v1_headers = self._register_and_verify_volunteer("Real Vol", "9876502222", "real@example.com")
        claim = self.client.post(
            "/volunteer/claim-request",
            headers=v1_headers,
            json={"requestId": req_id, "volunteerPhone": "9876509999"},
        )
        self.assertEqual(claim.status_code, 200)
        self.assertEqual(claim.get_json()["data"]["pickup"]["volunteerId"], v1_id)
        self.assertEqual(claim.get_json()["data"]["pickup"]["volunteerPhone"], "9876502222")

    # -- 5. Organization can verify and reject volunteers --------------------
    def test_05_organization_verify_and_reject_volunteers(self):
        r1 = self.client.post(
            "/blanket-run-api",
            json={
                "type": "volunteer",
                "volunteerName": "Vol A",
                "phone": "9000010001",
                "email": "vola@example.com",
                "volunteerType": "onsite",
                "location": "North",
                "availability": "weekends",
                "consent": True,
            },
        ).get_json()["data"]["id"]
        r2 = self.client.post(
            "/blanket-run-api",
            json={
                "type": "volunteer",
                "volunteerName": "Vol B",
                "phone": "9000010002",
                "email": "volb@example.com",
                "volunteerType": "delivery",
                "location": "East",
                "availability": "weekdays",
                "consent": True,
            },
        ).get_json()["data"]["id"]

        self.assertEqual(
            self.client.post("/organization/verify-volunteer", headers=self.org_headers, json={"volunteerId": r1}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/organization/reject-volunteer",
                headers=self.org_headers,
                json={"volunteerId": r2, "reason": "Incomplete contact details"},
            ).status_code,
            200,
        )

        vols = self.client.get("/organization/volunteers", headers=self.org_headers).get_json()["data"]
        self.assertEqual([v["id"] for v in vols["verified"]], [r1])
        self.assertEqual([v["id"] for v in vols["rejected"]], [r2])
        # Rejected volunteer cannot log in
        self.assertEqual(
            self.client.post("/auth/volunteer/login", json={"email": "volb@example.com", "password": "x"}).status_code,
            403,
        )

    # -- 6. Donation verification updates inventory accurately ---------------
    def test_06_donation_verification_and_no_double_counting(self):
        # Pending donation must NOT count
        d_pending = self.client.post(
            "/blanket-run-api",
            json={
                "type": "donation",
                "donorName": "P",
                "phone": "9000001111",
                "itemType": "Blankets",
                "quantity": 10,
                "condition": "New",
                "location": "MG Road",
                "collection": "Drop-off",
            },
        ).get_json()["data"]["id"]
        self.assertEqual(self.service.get_organization_dashboard()["summary"]["availableStock"], 0)

        # Rejecting donation must NOT count
        self.client.post("/organization/reject-donation", headers=self.org_headers, json={"donationId": d_pending})
        self.assertEqual(self.service.get_organization_dashboard()["summary"]["availableStock"], 0)

        # Accepted but unverified donation must NOT count
        don_id = self.client.post(
            "/blanket-run-api",
            json={
                "type": "donation",
                "donorName": "D",
                "phone": "9000002222",
                "itemType": "Blankets",
                "quantity": 12,
                "condition": "New",
                "location": "MG Road",
                "collection": "Drop-off",
                "collectionPointId": DEFAULT_COLLECTION_POINT_ID,
            },
        ).get_json()["data"]["id"]
        self.client.post("/organization/accept-donation", headers=self.org_headers, json={"donationId": don_id})
        self.assertEqual(self.service.get_organization_dashboard()["summary"]["availableStock"], 0)

        # Verify actual received quantity = 10 (less than pledged 12)
        ver = self.client.post(
            "/organization/verify-donation",
            headers=self.org_headers,
            json={"donationId": don_id, "quantityReceived": 10, "collectionPointId": DEFAULT_COLLECTION_POINT_ID},
        )
        self.assertEqual(ver.status_code, 200)
        inv = self._get_inv(DEFAULT_COLLECTION_POINT_ID, "blankets")
        self.assertEqual(inv["totalDonated"], 10)
        self.assertEqual(inv["available"], 10)
        self.assertEqual(inv["stockStatus"], "In Stock")

        # Double-verification MUST be rejected
        dup_ver = self.client.post(
            "/organization/verify-donation",
            headers=self.org_headers,
            json={"donationId": don_id, "quantityReceived": 10, "collectionPointId": DEFAULT_COLLECTION_POINT_ID},
        )
        self.assertEqual(dup_ver.status_code, 409)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID, "blankets")["totalDonated"], 10)

        # Canonical key merges 'blankets' and 'Blankets' into single inventory record
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 5)
        self.assertEqual(len([k for k in self.service.inventory if k.startswith(DEFAULT_COLLECTION_POINT_ID)]), 1)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID, "blankets")["available"], 15)

    # -- 7. Two volunteers claiming the same request simultaneously ----------
    def test_07_concurrent_duplicate_claim_same_request(self):
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 20)
        req_id = self._create_approved_request("Shared Shelter", 10)
        v1_id, _, _ = self._register_and_verify_volunteer("Vol 1", "9800000001", "v1@example.com")
        v2_id, _, _ = self._register_and_verify_volunteer("Vol 2", "9800000002", "v2@example.com")

        barrier = threading.Barrier(2)
        results = []

        def worker(vol_id, email):
            principal = {"sub": vol_id, "volunteerId": vol_id, "email": email, "role": "volunteer"}
            barrier.wait()
            try:
                res = self.service.claim_request(req_id, principal, DEFAULT_COLLECTION_POINT_ID)
                results.append(("ok", vol_id, res))
            except Exception as exc:
                results.append(("err", vol_id, exc))

        t1 = threading.Thread(target=worker, args=(v1_id, "v1@example.com"))
        t2 = threading.Thread(target=worker, args=(v2_id, "v2@example.com"))
        t1.start(); t2.start(); t1.join(); t2.join()

        successes = [r for r in results if r[0] == "ok"]
        failures = [r for r in results if r[0] == "err"]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        inv = self._get_inv(DEFAULT_COLLECTION_POINT_ID, "blankets")
        self.assertEqual(inv["available"], 10)
        self.assertEqual(inv["reserved"], 10)
        self._assert_inventory_invariant(DEFAULT_COLLECTION_POINT_ID)

    # -- 8. Two shelter requests competing for insufficient inventory --------
    def test_08_competing_requests_prevent_overselling(self):
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 20)
        r1 = self._create_approved_request("Shelter 1", 15)
        r2 = self._create_approved_request("Shelter 2", 10)
        v1_id, _, _ = self._register_and_verify_volunteer("Vol 1", "9810000001", "race1@example.com")
        v2_id, _, _ = self._register_and_verify_volunteer("Vol 2", "9810000002", "race2@example.com")

        barrier = threading.Barrier(2)
        results = []

        def worker(req_id, vol_id, email):
            principal = {"sub": vol_id, "volunteerId": vol_id, "email": email, "role": "volunteer"}
            barrier.wait()
            try:
                res = self.service.claim_request(req_id, principal, DEFAULT_COLLECTION_POINT_ID)
                results.append(("ok", req_id, res))
            except InsufficientStockError as exc:
                results.append(("insufficient", req_id, exc))

        t1 = threading.Thread(target=worker, args=(r1, v1_id, "race1@example.com"))
        t2 = threading.Thread(target=worker, args=(r2, v2_id, "race2@example.com"))
        t1.start(); t2.start(); t1.join(); t2.join()

        successes = [r for r in results if r[0] == "ok"]
        insufficient = [r for r in results if r[0] == "insufficient"]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(insufficient), 1)

        inv = self._get_inv(DEFAULT_COLLECTION_POINT_ID, "blankets")
        self.assertLessEqual(inv["reserved"], 20)
        self.assertGreaterEqual(inv["available"], 0)
        self._assert_inventory_invariant(DEFAULT_COLLECTION_POINT_ID)

    # -- 9. Stock reservation and release ------------------------------------
    def test_09_stock_reservation_and_release_no_double_release(self):
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 20)
        req_id = self._create_approved_request("Release Shelter", 12)
        _, _, vol_headers = self._register_and_verify_volunteer("Vol R", "9820000001", "rel@example.com")

        claim = self.client.post("/volunteer/claim-request", headers=vol_headers, json={"requestId": req_id})
        self.assertEqual(claim.status_code, 200)
        pickup_id = claim.get_json()["data"]["pickup"]["pickupId"]
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["available"], 8)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["reserved"], 12)

        rel = self.client.post(
            "/organization/reassign-pickup",
            headers=self.org_headers,
            json={"pickupId": pickup_id, "mode": "release_to_pool", "reason": "Volunteer unavailable"},
        )
        self.assertEqual(rel.status_code, 200)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["available"], 20)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["reserved"], 0)
        # Request is safely back in approved pool
        self.assertEqual(self.service.requests[req_id]["status"], "approved")
        # Double-release blocked
        rel2 = self.client.post(
            "/organization/reassign-pickup",
            headers=self.org_headers,
            json={"pickupId": pickup_id, "mode": "release_to_pool"},
        )
        self.assertEqual(rel2.status_code, 409)
        self._assert_inventory_invariant(DEFAULT_COLLECTION_POINT_ID)

    # -- 10. Delivery completion updates stock correctly ---------------------
    def test_10_delivery_completion_updates_stock_once(self):
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 20)
        req_id = self._create_approved_request("Delivery Shelter", 14)
        _, _, vol_headers = self._register_and_verify_volunteer("Driver", "9830000001", "drv@example.com")

        pickup_id = self.client.post(
            "/volunteer/claim-request", headers=vol_headers, json={"requestId": req_id}
        ).get_json()["data"]["pickup"]["pickupId"]

        # Cannot complete before starting delivery
        self.assertEqual(
            self.client.post("/volunteer/complete-delivery", headers=vol_headers, json={"pickupId": pickup_id}).status_code,
            409,
        )

        # Start delivery
        self.assertEqual(
            self.client.post("/volunteer/start-delivery", headers=vol_headers, json={"pickupId": pickup_id}).status_code,
            200,
        )
        # Complete delivery
        self.assertEqual(
            self.client.post("/volunteer/complete-delivery", headers=vol_headers, json={"pickupId": pickup_id}).status_code,
            200,
        )
        inv = self._get_inv(DEFAULT_COLLECTION_POINT_ID)
        self.assertEqual(inv["available"], 6)
        self.assertEqual(inv["reserved"], 0)
        self.assertEqual(inv["delivered"], 14)
        self._assert_inventory_invariant(DEFAULT_COLLECTION_POINT_ID)

        # Second completion blocked
        self.assertEqual(
            self.client.post("/volunteer/complete-delivery", headers=vol_headers, json={"pickupId": pickup_id}).status_code,
            409,
        )

    # -- 11. Shelter requirement changes after request is claimed ------------
    def test_11_requirement_change_after_claimed(self):
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 20)
        r1 = self._create_approved_request("Shelter 1", 15)
        r2 = self._create_approved_request("Shelter 2", 10)
        _, _, vol_headers = self._register_and_verify_volunteer("Vol C", "9840000001", "vc@example.com")

        claim = self.client.post("/volunteer/claim-request", headers=vol_headers, json={"requestId": r1})
        self.assertEqual(claim.status_code, 200)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["available"], 5)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["reserved"], 15)

        # Reduce from 15 to 10 -> releases 5 excess units to available (does NOT auto-allocate to r2!)
        req_ver = self.service.requests[r1]["version"]
        upd = self.client.post(
            "/organization/update-request",
            headers=self.org_headers,
            json={
                "requestId": r1,
                "essentialQuantity": 10,
                "reason": "Shelter now only needs 10",
                "expectedVersion": req_ver,
            },
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["available"], 10)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["reserved"], 10)
        # Released stock was NOT auto-allocated to r2
        self.assertEqual(self.service.requests[r2]["status"], "approved")
        self.assertEqual(len(self.service.requests[r1]["changeHistory"]), 1)

        # Stale version conflict rejected
        stale = self.client.post(
            "/organization/update-request",
            headers=self.org_headers,
            json={"requestId": r1, "essentialQuantity": 8, "expectedVersion": req_ver},
        )
        self.assertEqual(stale.status_code, 409)

        # Increase beyond available stock rejected cleanly
        over = self.client.post(
            "/organization/update-request",
            headers=self.org_headers,
            json={"requestId": r1, "essentialQuantity": 25, "reason": "Too many"},
        )
        self.assertEqual(over.status_code, 409)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["reserved"], 10)
        self._assert_inventory_invariant(DEFAULT_COLLECTION_POINT_ID)

    # -- 12. Shelter requirement changes while delivery is IN TRANSIT --------
    def test_12_requirement_change_while_in_transit(self):
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 20)
        req_id = self._create_approved_request("Transit Shelter", 15)
        _, _, vol_headers = self._register_and_verify_volunteer("Vol T", "9850000001", "vt@example.com")

        pickup_id = self.client.post(
            "/volunteer/claim-request", headers=vol_headers, json={"requestId": req_id}
        ).get_json()["data"]["pickup"]["pickupId"]
        self.client.post("/volunteer/start-delivery", headers=vol_headers, json={"pickupId": pickup_id})

        # Mid-route change: 15 -> 10 while in transit
        upd = self.client.post(
            "/organization/update-request",
            headers=self.org_headers,
            json={"requestId": req_id, "essentialQuantity": 10, "reason": "5 beds moved to another shelter"},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertTrue(upd.get_json()["data"]["change"]["wasInTransit"])
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["available"], 10)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["reserved"], 10)

        # Assigned volunteer sees urgent unread alert on their private dashboard
        my = self.client.get("/volunteer/my-pickups", headers=vol_headers).get_json()["data"]
        self.assertTrue(my["pickups"][0]["hasUnreadChange"])
        self.assertTrue(any(not n["read"] and n["severity"] == "urgent" for n in my["notifications"]))

        # Volunteer acknowledges change
        ack = self.client.post(
            "/volunteer/acknowledge-change", headers=vol_headers, json={"pickupId": pickup_id}
        )
        self.assertEqual(ack.status_code, 200)
        self.assertFalse(ack.get_json()["data"]["hasUnreadChange"])

        # Complete delivery -> delivers updated 10 units (NOT 15!)
        done = self.client.post(
            "/volunteer/complete-delivery", headers=vol_headers, json={"pickupId": pickup_id}
        )
        self.assertEqual(done.status_code, 200)
        inv = self._get_inv(DEFAULT_COLLECTION_POINT_ID)
        self.assertEqual(inv["available"], 10)
        self.assertEqual(inv["reserved"], 0)
        self.assertEqual(inv["delivered"], 10)
        self._assert_inventory_invariant(DEFAULT_COLLECTION_POINT_ID)

    # -- 13. Cancelled requests release reserved stock -----------------------
    def test_13_cancelled_request_releases_reserved_stock_once(self):
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 20)
        req_id = self._create_approved_request("Cancel Shelter", 15)
        _, _, vol_headers = self._register_and_verify_volunteer("Vol X", "9860000001", "vx@example.com")

        self.client.post("/volunteer/claim-request", headers=vol_headers, json={"requestId": req_id})
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["available"], 5)

        cancel = self.client.post(
            "/organization/cancel-request",
            headers=self.org_headers,
            json={"requestId": req_id, "reason": "Shelter closed temporarily"},
        )
        self.assertEqual(cancel.status_code, 200)
        self.assertEqual(cancel.get_json()["data"]["stockReleased"], 15)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["available"], 20)
        self.assertEqual(self._get_inv(DEFAULT_COLLECTION_POINT_ID)["reserved"], 0)
        # Double-cancel blocked
        self.assertEqual(
            self.client.post("/organization/cancel-request", headers=self.org_headers, json={"requestId": req_id}).status_code,
            409,
        )
        self._assert_inventory_invariant(DEFAULT_COLLECTION_POINT_ID)

    # -- 14. Existing workflows & legacy Flask endpoints still work ----------
    def test_14_existing_workflows_and_legacy_routes(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(
            self.client.post("/api/donations", json={"donorName": "Legacy", "phone": "9999999999", "itemType": "Blankets", "quantity": 2, "location": "City"}).status_code,
            201,
        )
        # Full donation + request flow via /blanket-run-api
        self._stock_blankets(DEFAULT_COLLECTION_POINT_ID, 8)
        self._create_approved_request("Legacy Shelter", 4)
        dash = self.client.get("/organization/dashboard", headers=self.org_headers).get_json()["data"]
        self.assertEqual(dash["summary"]["availableStock"], 8)
        self.assertEqual(len(dash["requests"]), 1)

    # -- 15. Organization auth & Cognito Lambda compatibility ----------------
    def test_15_org_auth_and_lambda_cognito_claims(self):
        # Bad org credentials rejected
        self.assertEqual(
            self.client.post("/auth/organization/login", json={"email": "admin@blanketrun.local", "password": "wrong"}).status_code,
            401,
        )
        # Unauthenticated org dashboard rejected
        self.assertEqual(self.client.get("/organization/dashboard").status_code, 401)
        # No public org self-registration route exists
        self.assertEqual(
            self.client.post("/auth/organization/register", json={"email": "evil@x.com", "password": "pw"}).status_code,
            404,
        )
        # Lambda handler accepts verified Cognito HTTP API v2 claims
        event = {
            "requestContext": {
                "http": {"method": "GET"},
                "authorizer": {
                    "jwt": {
                        "claims": {
                            "sub": "cognito-org-1",
                            "email": "staff@blanketrun.org",
                            "cognito:groups": ["organization"],
                            "iss": "https://cognito-idp.eu-north-1.amazonaws.com/eu-north-1_demo",
                        }
                    }
                },
            },
            "rawPath": "/organization/dashboard",
        }
        res = lambda_handler(event, None, service=self.service)
        self.assertEqual(res["statusCode"], 200)
        self.assertEqual(json.loads(res["body"])["status"], "success")

        # Volunteer Cognito group is denied on org route
        vol_event = {
            "requestContext": {
                "http": {"method": "GET"},
                "authorizer": {
                    "jwt": {
                        "claims": {
                            "sub": "cognito-vol-1",
                            "email": "vol@blanketrun.org",
                            "cognito:groups": ["volunteer"],
                        }
                    }
                },
            },
            "rawPath": "/organization/dashboard",
        }
        self.assertEqual(lambda_handler(vol_event, None, service=self.service)["statusCode"], 403)

    # -- 16. DynamoDB TransactWriteItems contract check ----------------------
    def test_16_dynamodb_atomic_transactions_contract(self):
        mock_ddb = MagicMock()
        ops = DynamoDBAtomicOperations(
            mock_ddb,
            {
                "inventory": "Inv",
                "requests": "Req",
                "pickups": "Pick",
                "donations": "Don",
            },
        )
        ops.atomic_claim_request(
            request_id="req-1",
            pickup_item={"pickupId": "pk-1"},
            collection_point_id="cp-central",
            essential_type="Blankets",
            quantity=15,
            volunteer_id="vol-1",
            volunteer_name="Test Vol",
            volunteer_phone="9999999999",
            now_iso="2026-12-21T00:00:00Z",
        )
        call_kwargs = mock_ddb.transact_write_items.call_args.kwargs
        items = call_kwargs["TransactItems"]
        self.assertEqual(len(items), 3)
        self.assertIn("available >= :qty", items[0]["Update"]["ConditionExpression"])
        self.assertIn("attribute_not_exists(claimedBy)", items[1]["Update"]["ConditionExpression"])
        self.assertIn("attribute_not_exists(pickupId)", items[2]["Put"]["ConditionExpression"])

    # -- 17. Token expiry, invalid sig, RS256 mismatch, and missing token ----
    def test_17_org_dashboard_token_validation_cases(self):
        # Missing token -> 401
        r_missing = self.client.get("/organization/dashboard")
        self.assertEqual(r_missing.status_code, 401)

        # Malformed token -> 401
        r_bad = self.client.get("/organization/dashboard", headers={"Authorization": "Bearer not-a-jwt"})
        self.assertEqual(r_bad.status_code, 401)

        # Invalid signature -> 401
        parts = self.org_token.split(".")
        tampered = f"{parts[0]}.{parts[1]}.invalidsignature"
        r_sig = self.client.get("/organization/dashboard", headers={"Authorization": f"Bearer {tampered}"})
        self.assertEqual(r_sig.status_code, 401)

        # Expired token -> 401
        expired = create_access_token(
            subject="org-1",
            role="organization",
            email="admin@blanketrun.local",
            ttl_seconds=-10,
        )
        r_exp = self.client.get("/organization/dashboard", headers={"Authorization": f"Bearer {expired}"})
        self.assertEqual(r_exp.status_code, 401)
        self.assertIn("expired", r_exp.get_json()["message"].lower())

        # AWS Cognito RS256 token sent to local Flask -> 401 with helpful message
        import base64
        def b64u(obj):
            return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
        fake_rs256 = f"{b64u({'alg': 'RS256', 'typ': 'JWT'})}.{b64u({'sub': 'cog-1', 'exp': 9999999999})}.fakesig"
        r_rs256 = self.client.get("/organization/dashboard", headers={"Authorization": f"Bearer {fake_rs256}"})
        self.assertEqual(r_rs256.status_code, 401)
        self.assertIn("rs256", r_rs256.get_json()["message"].lower())

        # Valid org token -> 200
        r_ok = self.client.get("/organization/dashboard", headers=self.org_headers)
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.get_json()["status"], "success")

    # -- 18. Strict org vs volunteer role separation on protected routes -----
    def test_18_strict_role_separation_org_and_volunteer(self):
        _, _, vol_headers = self._register_and_verify_volunteer("Role Test Vol", "9888800001", "role@example.com")

        # Volunteer token rejected by org-only routes
        for path in ("/organization/dashboard", "/organization/inventory", "/organization/volunteers"):
            resp = self.client.get(path, headers=vol_headers)
            self.assertEqual(resp.status_code, 403, f"Expected 403 on {path} for volunteer token")

        # Organization token rejected by volunteer-only routes
        for path in ("/volunteer/me", "/volunteer/approved-requests", "/volunteer/my-pickups"):
            resp = self.client.get(path, headers=self.org_headers)
            self.assertEqual(resp.status_code, 403, f"Expected 403 on {path} for organization token")

        # Unknown-role token rejected by both org and volunteer routes
        unknown_token = create_access_token(subject="u-1", role="", email="u@example.com")
        uh = {"Authorization": f"Bearer {unknown_token}"}
        self.assertEqual(self.client.get("/organization/dashboard", headers=uh).status_code, 403)
        self.assertEqual(self.client.get("/volunteer/me", headers=uh).status_code, 403)

    # -- 19. CORS support for VS Code Live Server (port 5500) & Flask (5000) -
    def test_19_cors_allows_live_server_and_flask_origins(self):
        for origin in ("http://127.0.0.1:5500", "http://localhost:5500", "http://127.0.0.1:5000"):
            preflight = self.client.open(
                "/organization/dashboard",
                method="OPTIONS",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "Authorization, Content-Type",
                },
            )
            self.assertIn(preflight.status_code, (200, 204))
            allow_origin = preflight.headers.get("Access-Control-Allow-Origin")
            self.assertIn(allow_origin, (origin, "*"))
            allow_headers = (preflight.headers.get("Access-Control-Allow-Headers") or "").lower()
            self.assertIn("authorization", allow_headers)

            actual = self.client.get(
                "/organization/dashboard",
                headers={**self.org_headers, "Origin": origin},
            )
            self.assertEqual(actual.status_code, 200)
            self.assertIn(actual.headers.get("Access-Control-Allow-Origin"), (origin, "*"))

    # -- 20. Persistent local JWT secret survives module cache reset ---------
    def test_20_persistent_local_jwt_secret(self):
        import auth
        old_env = auth.os.environ.pop("BLANKET_RUN_JWT_SECRET", None)
        old_cached = auth._CACHED_SECRET
        try:
            auth._CACHED_SECRET = None
            secret_1 = auth._get_jwt_secret()
            auth._CACHED_SECRET = None
            secret_2 = auth._get_jwt_secret()
            self.assertEqual(secret_1, secret_2)
            self.assertGreaterEqual(len(secret_1), 32)
        finally:
            auth._CACHED_SECRET = old_cached
            if old_env is not None:
                auth.os.environ["BLANKET_RUN_JWT_SECRET"] = old_env


if __name__ == "__main__":
    unittest.main(verbosity=2)
