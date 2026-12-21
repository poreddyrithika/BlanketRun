"""
Blanket Run core data store and transactional domain logic.

Provides:
1. `InMemoryTransactionalStore`: Thread-safe transactional store simulating
   DynamoDB ConditionExpression and TransactWriteItems semantics atomically.
   Supports optional JSON persistence for local development.
2. `DynamoDBStore`: Production AWS DynamoDB adapter using real
   `transact_write_items` and `ConditionExpression` checks so concurrent
   claims and competing shelter requests can never oversell stock.

Data invariants guaranteed across every operation:
- Inventory key is canonical (collectionPointId, essentialType). No duplicates.
- available >= 0, reserved >= 0, delivered >= 0, totalDonated >= 0.
- totalDonated == available + reserved + delivered.
- Pending, accepted (unverified), and rejected donations are NEVER counted as inventory.
- Verified donations cannot be verified twice (no double-counting).
- Pickup claims reserve stock atomically; concurrent claims never oversell or double-claim.
- Cancelled/released claims release stock exactly once (guarded by reservedReleased flag).
- Mid-route shelter requirement changes record full audit history, recalculate reserved
  stock atomically, notify assigned volunteers, and never auto-allocate released stock.
- Delivery completion transitions reserved -> delivered atomically and cannot run twice.
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from auth import generate_verification_code, hash_password, verify_password


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class DomainError(Exception):
    status_code: int = 400

    def __init__(self, message: str, status_code: Optional[int] = None, code: str = "error"):
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code
        self.code = code


class ValidationError(DomainError):
    status_code = 400


class UnauthorizedError(DomainError):
    status_code = 401


class ForbiddenError(DomainError):
    status_code = 403


class NotFoundError(DomainError):
    status_code = 404


class ConflictError(DomainError):
    status_code = 409


class InsufficientStockError(ConflictError):
    def __init__(
        self,
        message: str,
        available: int = 0,
        requested: int = 0,
        collection_point_id: str = "",
        essential_type: str = "",
    ):
        super().__init__(message, status_code=409, code="INSUFFICIENT_STOCK")
        self.available = available
        self.requested = requested
        self.collection_point_id = collection_point_id
        self.essential_type = essential_type


# ---------------------------------------------------------------------------
# Helpers & Normalization
# ---------------------------------------------------------------------------

LOW_STOCK_THRESHOLD = int(os.environ.get("LOW_STOCK_THRESHOLD", "5"))
DEFAULT_COLLECTION_POINT_ID = "cp-central"

ESSENTIAL_DISPLAY_NAMES = {
    "blankets": "Blankets",
    "jackets": "Jackets",
    "winter-clothing": "Winter Clothing",
    "beds": "Beds",
    "sweaters": "Sweaters",
    "gloves": "Gloves",
    "socks": "Socks",
    "other": "Other Winter Essentials",
    "multiple": "Multiple Essentials",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_essential_type(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if raw in ("blanket", "blankets"):
        return "blankets"
    if raw in ("jacket", "jackets"):
        return "jackets"
    if raw in ("bed", "beds", "mattress", "mattresses"):
        return "beds"
    if raw in ("winter clothing", "winter-clothing", "winter_clothing", "clothing"):
        return "winter-clothing"
    if "other approved winter essentials" in raw or raw == "other":
        return "other"
    if raw == "multiple":
        return "multiple"
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    return slug or "other"


def display_essential_name(essential_type: str) -> str:
    canonical = normalize_essential_type(essential_type)
    if canonical in ESSENTIAL_DISPLAY_NAMES:
        return ESSENTIAL_DISPLAY_NAMES[canonical]
    return canonical.replace("-", " ").title()


def compute_stock_status(available: int, threshold: int = LOW_STOCK_THRESHOLD) -> str:
    if available <= 0:
        return "Out of Stock"
    if available <= threshold:
        return "Low Stock"
    return "In Stock"


def parse_positive_int(value: Any, field_name: str = "quantity") -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{field_name} must be a positive whole number.")
    if isinstance(value, float) and not value.is_integer():
        raise ValidationError(f"{field_name} must be a positive whole number.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field_name} must be a positive whole number.") from exc
    if parsed <= 0:
        raise ValidationError(f"{field_name} must be at least 1.")
    return parsed


def parse_non_negative_int(value: Any, field_name: str = "quantity") -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{field_name} must be a non-negative whole number.")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field_name} must be a non-negative whole number.") from exc
    if parsed < 0:
        raise ValidationError(f"{field_name} cannot be negative.")
    return parsed


def normalize_phone(value: Any) -> str:
    digits = re.sub(r"\D+", "", str(value or ""))
    return digits


def normalize_email(value: Any) -> str:
    return str(value or "").strip().lower()


def inventory_key(collection_point_id: str, essential_type: str) -> str:
    return f"{collection_point_id}#{normalize_essential_type(essential_type)}"


def sanitize_volunteer(vol: Dict[str, Any]) -> Dict[str, Any]:
    """Never expose password hashes or raw verification codes unless explicitly returned."""
    return {
        k: copy.deepcopy(v)
        for k, v in vol.items()
        if k not in ("passwordHash", "verificationCodeHash", "verificationCode")
    }


def sanitize_org_user(user: Dict[str, Any]) -> Dict[str, Any]:
    return {k: copy.deepcopy(v) for k, v in user.items() if k != "passwordHash"}


# ---------------------------------------------------------------------------
# In-Memory Transactional Store (Simulates DynamoDB TransactWriteItems)
# ---------------------------------------------------------------------------

class BlanketRunService:
    """
    Core business logic backed by a thread-safe transactional state dictionary
    that mirrors the exact DynamoDB table design and conditional write rules.
    """

    def __init__(self, persistence_path: Optional[str] = None):
        self._lock = threading.RLock()
        self.persistence_path = persistence_path
        self.collection_points: Dict[str, Dict[str, Any]] = {}
        self.inventory: Dict[str, Dict[str, Any]] = {}
        self.donations: Dict[str, Dict[str, Any]] = {}
        self.volunteers: Dict[str, Dict[str, Any]] = {}
        self.requests: Dict[str, Dict[str, Any]] = {}
        self.pickups: Dict[str, Dict[str, Any]] = {}
        self.request_change_history: List[Dict[str, Any]] = []
        self.notifications: List[Dict[str, Any]] = []
        self.org_users: Dict[str, Dict[str, Any]] = {}

        if persistence_path and os.path.exists(persistence_path):
            self._load_from_disk()

    # -- persistence helpers (local dev only) --------------------------------

    def _save_to_disk(self) -> None:
        if not self.persistence_path or getattr(self, "_suspend_save", False):
            return
        os.makedirs(os.path.dirname(self.persistence_path), exist_ok=True)
        payload = {
            "collectionPoints": self.collection_points,
            "inventory": self.inventory,
            "donations": self.donations,
            "volunteers": self.volunteers,
            "requests": self.requests,
            "pickups": self.pickups,
            "requestChangeHistory": self.request_change_history,
            "notifications": self.notifications,
            "orgUsers": self.org_users,
        }
        serialized = json.dumps(payload, indent=2)
        tmp_path = f"{self.persistence_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(serialized)
        try:
            os.replace(tmp_path, self.persistence_path)
        except PermissionError:
            # Windows / OneDrive can briefly lock the target file during sync.
            with open(self.persistence_path, "w", encoding="utf-8") as fh:
                fh.write(serialized)
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    def _load_from_disk(self) -> None:
        with open(self.persistence_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        self.collection_points = payload.get("collectionPoints", {})
        self.inventory = payload.get("inventory", {})
        self.donations = payload.get("donations", {})
        self.volunteers = payload.get("volunteers", {})
        self.requests = payload.get("requests", {})
        self.pickups = payload.get("pickups", {})
        self.request_change_history = payload.get("requestChangeHistory", [])
        self.notifications = payload.get("notifications", [])
        self.org_users = payload.get("orgUsers", {})

    # -- internal helpers ----------------------------------------------------

    def _get_or_init_inventory(self, cp_id: str, essential_type: str) -> Dict[str, Any]:
        cp = self.collection_points.get(cp_id)
        if not cp:
            raise NotFoundError(f"Collection point '{cp_id}' was not found.")
        canonical = normalize_essential_type(essential_type)
        if not canonical or canonical == "multiple":
            raise ValidationError("A specific essential type (e.g., blankets, jackets, beds) is required.")
        key = inventory_key(cp_id, canonical)
        item = self.inventory.get(key)
        if item is None:
            now = utc_now_iso()
            item = {
                "id": key,
                "collectionPointId": cp_id,
                "collectionPointName": cp["name"],
                "collectionPointLocation": cp["location"],
                "essentialType": canonical,
                "essentialLabel": display_essential_name(canonical),
                "totalDonated": 0,
                "available": 0,
                "reserved": 0,
                "delivered": 0,
                "stockStatus": "Out of Stock",
                "version": 0,
                "updatedAt": now,
            }
            self.inventory[key] = item
        return item

    def _refresh_inventory_status(self, item: Dict[str, Any], now: str) -> None:
        item["stockStatus"] = compute_stock_status(item["available"])
        item["updatedAt"] = now
        # Hard invariant check to guarantee zero negative stock and exact conservation.
        if (
            item["available"] < 0
            or item["reserved"] < 0
            or item["delivered"] < 0
            or item["totalDonated"] < 0
            or item["totalDonated"] != item["available"] + item["reserved"] + item["delivered"]
        ):
            raise ConflictError("Inventory consistency check failed. Operation aborted.")

    def _add_notification(
        self,
        recipient_type: str,
        recipient_id: str,
        title: str,
        message: str,
        severity: str = "info",
        request_id: Optional[str] = None,
        pickup_id: Optional[str] = None,
        collection_point_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        note = {
            "id": f"notif-{uuid.uuid4().hex[:10]}",
            "recipientType": recipient_type,  # "organization" | "volunteer"
            "recipientId": recipient_id,
            "title": title,
            "message": message,
            "severity": severity,  # "info" | "warning" | "urgent"
            "requestId": request_id,
            "pickupId": pickup_id,
            "collectionPointId": collection_point_id,
            "read": False,
            "createdAt": utc_now_iso(),
        }
        self.notifications.append(note)
        return note

    def _resolve_collection_point_for_donation(self, cp_id: Optional[str], location: str = "") -> str:
        if cp_id:
            if cp_id not in self.collection_points:
                raise NotFoundError(f"Collection point '{cp_id}' was not found.")
            return cp_id
        # Backward compatibility: try matching location substring, else default CP.
        loc_lower = (location or "").strip().lower()
        if loc_lower:
            for existing_id, cp in self.collection_points.items():
                if cp["location"].lower() in loc_lower or cp["name"].lower() in loc_lower:
                    return existing_id
        if DEFAULT_COLLECTION_POINT_ID in self.collection_points:
            return DEFAULT_COLLECTION_POINT_ID
        if self.collection_points:
            return next(iter(self.collection_points.keys()))
        raise ValidationError("No collection point is configured. Please create a collection point first.")

    def _find_volunteer_by_identity(self, principal: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        vol_id = principal.get("volunteerId")
        if vol_id and vol_id in self.volunteers:
            return self.volunteers[vol_id]
        email = normalize_email(principal.get("email"))
        sub = str(principal.get("sub") or "")
        for vol in self.volunteers.values():
            if sub and vol.get("cognitoSub") == sub:
                return vol
            if email and normalize_email(vol.get("email")) == email:
                return vol
        return None

    def _require_verified_volunteer(self, principal: Dict[str, Any]) -> Dict[str, Any]:
        if principal.get("role") == "organization":
            raise ForbiddenError("Please sign in with a verified volunteer account to perform volunteer actions.")
        vol = self._find_volunteer_by_identity(principal)
        if not vol:
            raise ForbiddenError("Volunteer account not found. Please register and await organization verification.")
        status = str(vol.get("status", "pending")).lower()
        if status == "pending":
            raise ForbiddenError("Your volunteer registration is pending organization verification.")
        if status == "rejected":
            raise ForbiddenError("Your volunteer registration was rejected. Contact the organization for assistance.")
        if status != "verified":
            raise ForbiddenError("Only verified volunteers can access this resource.")
        return vol

    # -- Collection Points & Inventory ---------------------------------------

    def create_collection_point(
        self,
        name: str,
        location: str,
        cp_id: Optional[str] = None,
        description: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            clean_name = str(name or "").strip()
            clean_location = str(location or "").strip()
            if not clean_name or not clean_location:
                raise ValidationError("Collection point name and location are required.")

            new_id = cp_id or f"cp-{re.sub(r'[^a-z0-9]+', '-', clean_name.lower()).strip('-')[:24]}-{uuid.uuid4().hex[:4]}"
            if new_id in self.collection_points:
                raise ConflictError(f"Collection point '{new_id}' already exists.")

            for existing in self.collection_points.values():
                if existing["name"].lower() == clean_name.lower() and existing["location"].lower() == clean_location.lower():
                    raise ConflictError("A collection point with this name and location already exists.")

            now = utc_now_iso()
            cp = {
                "id": new_id,
                "name": clean_name,
                "location": clean_location,
                "description": str(description or "").strip(),
                "active": True,
                "createdAt": now,
            }
            self.collection_points[new_id] = cp
            self._save_to_disk()
            return copy.deepcopy(cp)

    def list_collection_points(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [copy.deepcopy(cp) for cp in self.collection_points.values()]

    def list_inventory(self, collection_point_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            items = []
            for item in self.inventory.values():
                if collection_point_id and item["collectionPointId"] != collection_point_id:
                    continue
                cp = self.collection_points.get(item["collectionPointId"])
                entry = copy.deepcopy(item)
                if cp:
                    entry["collectionPointName"] = cp["name"]
                    entry["collectionPointLocation"] = cp["location"]
                entry["stockStatus"] = compute_stock_status(entry["available"])
                items.append(entry)
            items.sort(key=lambda x: (x["collectionPointName"].lower(), x["essentialLabel"].lower()))
            return items

    def get_collection_point_inventory_summary(self) -> List[Dict[str, Any]]:
        with self._lock:
            result = []
            for cp in self.collection_points.values():
                cp_items = [
                    copy.deepcopy(item)
                    for item in self.inventory.values()
                    if item["collectionPointId"] == cp["id"]
                ]
                cp_items.sort(key=lambda x: x["essentialLabel"].lower())
                total_donated = sum(i["totalDonated"] for i in cp_items)
                total_available = sum(i["available"] for i in cp_items)
                total_reserved = sum(i["reserved"] for i in cp_items)
                total_delivered = sum(i["delivered"] for i in cp_items)
                result.append({
                    **copy.deepcopy(cp),
                    "items": cp_items,
                    "totals": {
                        "totalDonated": total_donated,
                        "available": total_available,
                        "reserved": total_reserved,
                        "delivered": total_delivered,
                    },
                    "stockStatus": compute_stock_status(total_available),
                })
            result.sort(key=lambda x: x["name"].lower())
            return result

    # -- Donations -----------------------------------------------------------

    def create_donation(self, data: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            donor_name = str(data.get("donorName") or data.get("name") or "").strip()
            phone = normalize_phone(data.get("phone"))
            email = normalize_email(data.get("email"))
            item_type = str(data.get("itemType") or "").strip()
            other_desc = str(data.get("otherItemDescription") or "").strip()
            condition = str(data.get("condition") or "").strip()
            location = str(data.get("location") or "").strip()
            collection = str(data.get("collection") or "").strip()
            message = str(data.get("message") or "").strip()
            cp_id = data.get("collectionPointId")

            if not donor_name:
                raise ValidationError("Donor name is required.")
            if len(phone) != 10:
                raise ValidationError("Please enter a valid 10-digit phone number.")
            if not item_type:
                raise ValidationError("Item type is required.")
            quantity = parse_positive_int(data.get("quantity"), "Quantity")
            if not location:
                raise ValidationError("Location is required.")
            if cp_id and cp_id not in self.collection_points:
                raise NotFoundError(f"Collection point '{cp_id}' was not found.")

            canonical_type = normalize_essential_type(item_type)
            now = utc_now_iso()
            donation_id = f"don-{uuid.uuid4().hex[:10]}"
            record = {
                "id": donation_id,
                "type": "donation",
                "donorName": donor_name,
                "phone": phone,
                "email": email,
                "itemType": item_type,
                "essentialType": canonical_type,
                "otherItemDescription": other_desc,
                "quantity": quantity,
                "verifiedQuantity": None,
                "condition": condition or "Gently Used",
                "location": location,
                "collection": collection or "Drop-off",
                "collectionPointId": cp_id or None,
                "message": message,
                "status": "pending",
                "createdAt": now,
                "acceptedAt": None,
                "verifiedAt": None,
                "rejectedAt": None,
                "version": 1,
            }
            self.donations[donation_id] = record
            self._save_to_disk()
            return copy.deepcopy(record)

    def accept_donation(self, donation_id: str) -> Dict[str, Any]:
        with self._lock:
            don = self.donations.get(donation_id)
            if not don:
                raise NotFoundError("Donation not found.")
            if don["status"] != "pending":
                raise ConflictError(f"Cannot accept donation in '{don['status']}' status.")
            now = utc_now_iso()
            don["status"] = "accepted"
            don["acceptedAt"] = now
            don["version"] = don.get("version", 1) + 1
            self._save_to_disk()
            return copy.deepcopy(don)

    def reject_donation(self, donation_id: str, reason: str = "") -> Dict[str, Any]:
        with self._lock:
            don = self.donations.get(donation_id)
            if not don:
                raise NotFoundError("Donation not found.")
            if don["status"] not in ("pending", "accepted"):
                raise ConflictError(f"Cannot reject donation in '{don['status']}' status.")
            now = utc_now_iso()
            don["status"] = "rejected"
            don["rejectedAt"] = now
            don["rejectionReason"] = str(reason or "").strip()
            don["version"] = don.get("version", 1) + 1
            self._save_to_disk()
            return copy.deepcopy(don)

    def verify_donation(
        self,
        donation_id: str,
        quantity_received: Any,
        collection_point_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            don = self.donations.get(donation_id)
            if not don:
                raise NotFoundError("Donation not found.")
            if don["status"] == "verified":
                raise ConflictError("This donation has already been verified and counted in inventory.")
            if don["status"] != "accepted":
                raise ConflictError(
                    f"Only accepted donations can be verified (current status: '{don['status']}')."
                )
            received = parse_positive_int(quantity_received, "Quantity received")
            cp_id = self._resolve_collection_point_for_donation(
                collection_point_id or don.get("collectionPointId"),
                don.get("location", ""),
            )
            canonical_type = normalize_essential_type(don.get("essentialType") or don.get("itemType"))
            if not canonical_type or canonical_type == "multiple":
                canonical_type = "other"

            now = utc_now_iso()
            inv = self._get_or_init_inventory(cp_id, canonical_type)

            # Atomic update (both donation & inventory checked & applied together inside lock)
            inv["totalDonated"] += received
            inv["available"] += received
            inv["version"] += 1
            self._refresh_inventory_status(inv, now)

            don["status"] = "verified"
            don["verifiedQuantity"] = received
            don["verifiedAt"] = now
            don["collectionPointId"] = cp_id
            don["collectionPointName"] = self.collection_points[cp_id]["name"]
            don["essentialType"] = canonical_type
            don["version"] = don.get("version", 1) + 1

            self._save_to_disk()
            return {
                "donation": copy.deepcopy(don),
                "inventory": copy.deepcopy(inv),
            }

    # -- Volunteers & Authentication -----------------------------------------

    def register_volunteer(self, data: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            name = str(data.get("volunteerName") or data.get("name") or "").strip()
            phone = normalize_phone(data.get("phone"))
            email = normalize_email(data.get("email"))
            vol_type = str(data.get("volunteerType") or "").strip()
            location = str(data.get("location") or "").strip()
            availability = str(data.get("availability") or "").strip()
            message = str(data.get("message") or "").strip()
            consent = bool(data.get("consent"))

            if not name:
                raise ValidationError("Full name is required.")
            if len(phone) != 10:
                raise ValidationError("Please enter a valid 10-digit phone number.")
            if not email or "@" not in email:
                raise ValidationError("Please enter a valid email address.")
            if not vol_type:
                raise ValidationError("Please select how you would like to volunteer.")
            if not location:
                raise ValidationError("Preferred area / location is required.")
            if not availability:
                raise ValidationError("Availability is required.")
            if not consent:
                raise ValidationError("Please agree to be contacted regarding volunteering activities.")

            # Prevent duplicate registration for same email/phone
            for existing in self.volunteers.values():
                if normalize_email(existing.get("email")) == email:
                    raise ConflictError("A volunteer registration with this email already exists.")
                if normalize_phone(existing.get("phone")) == phone:
                    raise ConflictError("A volunteer registration with this phone number already exists.")

            now = utc_now_iso()
            vol_id = f"vol-{uuid.uuid4().hex[:10]}"
            record = {
                "id": vol_id,
                "type": "volunteer",
                "volunteerName": name,
                "phone": phone,
                "email": email,
                "volunteerType": vol_type,
                "location": location,
                "availability": availability,
                "message": message,
                "consent": consent,
                # Always starts pending — organization must verify before login is permitted.
                "status": "pending",
                "verificationStatus": "pending",
                "passwordHash": None,
                "verificationCodeHash": None,
                "cognitoSub": None,
                "createdAt": now,
                "verifiedAt": None,
                "rejectedAt": None,
                "rejectionReason": "",
                "version": 1,
            }
            self.volunteers[vol_id] = record
            self._save_to_disk()
            return sanitize_volunteer(record)

    def verify_volunteer(self, volunteer_id: str, actor_email: str = "") -> Dict[str, Any]:
        with self._lock:
            vol = self.volunteers.get(volunteer_id)
            if not vol:
                raise NotFoundError("Volunteer registration not found.")
            if vol["status"] == "verified":
                raise ConflictError("Volunteer is already verified.")
            now = utc_now_iso()
            vol["status"] = "verified"
            vol["verificationStatus"] = "verified"
            vol["verifiedAt"] = now
            vol["verifiedBy"] = actor_email or "organization"
            vol["rejectedAt"] = None
            vol["rejectionReason"] = ""
            vol["version"] = vol.get("version", 1) + 1

            # Issue a one-time setup code so the verified volunteer can set a password
            # in local mode (in AWS Cognito, admin creates/enables user in `volunteer` group).
            setup_code = None
            if not vol.get("passwordHash"):
                setup_code = generate_verification_code()
                vol["verificationCodeHash"] = hash_password(setup_code)

            self._save_to_disk()
            result = sanitize_volunteer(vol)
            if setup_code:
                result["verificationCode"] = setup_code
            return result

    def reject_volunteer(self, volunteer_id: str, reason: str = "", actor_email: str = "") -> Dict[str, Any]:
        with self._lock:
            vol = self.volunteers.get(volunteer_id)
            if not vol:
                raise NotFoundError("Volunteer registration not found.")
            if vol["status"] == "rejected":
                raise ConflictError("Volunteer registration is already rejected.")
            now = utc_now_iso()
            vol["status"] = "rejected"
            vol["verificationStatus"] = "rejected"
            vol["rejectedAt"] = now
            vol["rejectedBy"] = actor_email or "organization"
            vol["rejectionReason"] = str(reason or "").strip()
            vol["verificationCodeHash"] = None
            vol["version"] = vol.get("version", 1) + 1
            self._save_to_disk()
            return sanitize_volunteer(vol)

    def set_volunteer_password(self, email: str, verification_code: str, new_password: str) -> Dict[str, Any]:
        with self._lock:
            clean_email = normalize_email(email)
            vol = next(
                (v for v in self.volunteers.values() if normalize_email(v.get("email")) == clean_email),
                None,
            )
            if not vol:
                raise NotFoundError("No volunteer account found for this email.")
            if vol["status"] != "verified":
                raise ForbiddenError("Only verified volunteers can activate login credentials.")
            if not vol.get("verificationCodeHash") or not verify_password(
                str(verification_code or "").strip(), vol.get("verificationCodeHash")
            ):
                raise UnauthorizedError("Invalid or expired verification code.")
            try:
                pw_hash = hash_password(new_password)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc

            vol["passwordHash"] = pw_hash
            vol["verificationCodeHash"] = None
            vol["passwordSetAt"] = utc_now_iso()
            vol["version"] = vol.get("version", 1) + 1
            self._save_to_disk()
            return sanitize_volunteer(vol)

    def authenticate_volunteer(self, email: str, password: str) -> Dict[str, Any]:
        with self._lock:
            clean_email = normalize_email(email)
            if not clean_email or not password:
                raise ValidationError("Email and password are required.")
            vol = next(
                (v for v in self.volunteers.values() if normalize_email(v.get("email")) == clean_email),
                None,
            )
            if not vol:
                raise UnauthorizedError("Invalid email or password.")
            if vol["status"] == "pending":
                raise ForbiddenError(
                    "Your volunteer registration is still pending organization verification. "
                    "You will be able to log in once verified."
                )
            if vol["status"] == "rejected":
                raise ForbiddenError(
                    "Your volunteer registration was not approved by the organization."
                )
            if vol["status"] != "verified":
                raise ForbiddenError("Only verified volunteers are permitted to log in.")
            if not vol.get("passwordHash"):
                raise UnauthorizedError(
                    "Please activate your account first using the verification code issued by the organization."
                )
            if not verify_password(password, vol.get("passwordHash")):
                raise UnauthorizedError("Invalid email or password.")
            return sanitize_volunteer(vol)

    def authenticate_organization(self, email: str, password: str) -> Dict[str, Any]:
        with self._lock:
            clean_email = normalize_email(email)
            if not clean_email or not password:
                raise ValidationError("Email and password are required.")
            user = self.org_users.get(clean_email)
            if not user or not verify_password(password, user.get("passwordHash")):
                raise UnauthorizedError("Invalid organization credentials.")
            return sanitize_org_user(user)

    def add_organization_user(self, email: str, password: str, name: str = "Organization Admin") -> Dict[str, Any]:
        """Internal/seed-only helper. Never exposed via any public HTTP endpoint."""
        with self._lock:
            clean_email = normalize_email(email)
            user = {
                "id": f"org-{uuid.uuid4().hex[:8]}",
                "email": clean_email,
                "name": name,
                "role": "organization",
                "passwordHash": hash_password(password),
                "createdAt": utc_now_iso(),
            }
            self.org_users[clean_email] = user
            self._save_to_disk()
            return sanitize_org_user(user)

    def get_volunteer_profile(self, principal: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            vol = self._require_verified_volunteer(principal)
            return sanitize_volunteer(vol)

    # -- Help / Shelter Requests ---------------------------------------------

    def create_help_request(self, data: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            requester_type = str(data.get("requesterType") or "").strip().lower()
            requester_name = str(data.get("requesterName") or data.get("name") or "").strip()
            shelter_name = str(data.get("shelterName") or "").strip()
            phone = normalize_phone(data.get("phone"))
            email = normalize_email(data.get("email"))
            location = str(data.get("location") or "").strip()
            essential_type_raw = str(data.get("essentialType") or "").strip()
            multiple_essentials = str(data.get("multipleEssentials") or "").strip()
            reason = str(data.get("reason") or "").strip()
            consent = bool(data.get("consent", True))

            if requester_type not in ("shelter", "individual"):
                raise ValidationError("Requester type must be 'shelter' or 'individual'.")
            if not requester_name:
                raise ValidationError("Contact name is required.")
            if requester_type == "shelter" and not shelter_name:
                raise ValidationError("Shelter / Organization name is required.")
            if len(phone) != 10:
                raise ValidationError("Please enter a valid 10-digit phone number.")
            if not location:
                raise ValidationError("Location / address is required.")
            people_count = parse_positive_int(data.get("peopleCount"), "Number of people")
            if not essential_type_raw:
                raise ValidationError("Essential type is required.")
            essential_qty = parse_positive_int(data.get("essentialQuantity"), "Essential quantity")
            if essential_type_raw.lower() == "multiple" and not multiple_essentials:
                raise ValidationError("Please specify the essentials you need.")

            canonical_type = normalize_essential_type(essential_type_raw)
            now = utc_now_iso()
            req_id = f"req-{uuid.uuid4().hex[:10]}"
            record = {
                "id": req_id,
                "type": "help_request",
                "requesterType": requester_type,
                "requesterName": requester_name,
                "shelterName": shelter_name if requester_type == "shelter" else "",
                "phone": phone,
                "email": email,
                "location": location,
                "peopleCount": people_count,
                "essentialType": canonical_type,
                "essentialLabel": display_essential_name(canonical_type),
                "multipleEssentials": multiple_essentials if canonical_type == "multiple" else "",
                "essentialQuantity": essential_qty,
                "originalQuantity": essential_qty,
                "reservedQuantity": 0,
                "deliveredQuantity": 0,
                "reservedReleased": False,
                "collectionPointId": None,
                "collectionPointName": "",
                "claimedBy": None,
                "claimedByName": "",
                "claimedByPhone": "",
                "claimedAt": None,
                "pickupId": None,
                "reason": reason,
                "consent": consent,
                "status": "pending",
                "hasPendingChange": False,
                "lastChangedAt": None,
                "lastChangeSummary": "",
                "changeHistory": [],
                "createdAt": now,
                "approvedAt": None,
                "rejectedAt": None,
                "cancelledAt": None,
                "deliveredAt": None,
                "version": 1,
            }
            self.requests[req_id] = record
            self._save_to_disk()
            return copy.deepcopy(record)

    def approve_request(
        self,
        request_id: str,
        collection_point_id: Optional[str] = None,
        mapped_essential_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            req = self.requests.get(request_id)
            if not req:
                raise NotFoundError("Shelter request not found.")
            if req["status"] != "pending":
                raise ConflictError(f"Cannot approve request in '{req['status']}' status.")

            if collection_point_id:
                cp = self.collection_points.get(collection_point_id)
                if not cp:
                    raise NotFoundError(f"Collection point '{collection_point_id}' was not found.")
                req["collectionPointId"] = cp["id"]
                req["collectionPointName"] = cp["name"]

            if mapped_essential_type:
                canonical = normalize_essential_type(mapped_essential_type)
                if canonical and canonical != "multiple":
                    req["essentialType"] = canonical
                    req["essentialLabel"] = display_essential_name(canonical)

            now = utc_now_iso()
            req["status"] = "approved"
            req["approvedAt"] = now
            req["version"] = req.get("version", 1) + 1
            self._save_to_disk()
            return copy.deepcopy(req)

    def reject_request(self, request_id: str, reason: str = "") -> Dict[str, Any]:
        with self._lock:
            req = self.requests.get(request_id)
            if not req:
                raise NotFoundError("Shelter request not found.")
            if req["status"] not in ("pending", "approved"):
                raise ConflictError(
                    f"Cannot reject request in '{req['status']}' status. Use cancel to safely release reserved stock."
                )
            now = utc_now_iso()
            req["status"] = "rejected"
            req["rejectedAt"] = now
            req["rejectionReason"] = str(reason or "").strip()
            req["version"] = req.get("version", 1) + 1
            self._save_to_disk()
            return copy.deepcopy(req)

    # -- Volunteer Pickup Listing, Atomic Claim & Delivery Lifecycle ---------

    def list_approved_requests_for_volunteer(self, principal: Dict[str, Any]) -> List[Dict[str, Any]]:
        with self._lock:
            self._require_verified_volunteer(principal)
            items = []
            for req in self.requests.values():
                if req["status"] != "approved":
                    continue
                entry = copy.deepcopy(req)
                cp_id = entry.get("collectionPointId")
                essential = normalize_essential_type(entry.get("essentialType"))
                matching_cps = []
                for cp in self.collection_points.values():
                    inv = self.inventory.get(inventory_key(cp["id"], essential))
                    avail = inv["available"] if inv else 0
                    matching_cps.append({
                        "collectionPointId": cp["id"],
                        "collectionPointName": cp["name"],
                        "collectionPointLocation": cp["location"],
                        "available": avail,
                        "stockStatus": compute_stock_status(avail),
                        "canFulfill": avail >= entry["essentialQuantity"],
                    })
                entry["stockOptions"] = matching_cps
                if cp_id:
                    inv = self.inventory.get(inventory_key(cp_id, essential))
                    entry["availableStock"] = inv["available"] if inv else 0
                else:
                    entry["availableStock"] = sum(m["available"] for m in matching_cps)
                items.append(entry)
            items.sort(key=lambda x: x.get("createdAt", ""))
            return items

    def claim_request(
        self,
        request_id: str,
        principal: Dict[str, Any],
        collection_point_id: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        ATOMIC transaction simulating DynamoDB TransactWriteItems:
        1. Caller must be an authenticated AND verified volunteer.
        2. Request must still be in 'approved' status (and version matches if provided).
        3. Target collection point must have available >= requested quantity.
        4. Atomically deducts available -> reserved, marks request claimed, creates pickup.
        First successful atomic claim owns the request.
        """
        with self._lock:
            vol = self._require_verified_volunteer(principal)

            req = self.requests.get(request_id)
            if not req:
                raise NotFoundError("Shelter request not found.")

            if req["status"] == "claimed" or req.get("claimedBy"):
                raise ConflictError("This request has already been claimed by another volunteer.")
            if req["status"] != "approved":
                raise ConflictError(f"Request cannot be claimed in '{req['status']}' status.")
            if expected_version is not None and req.get("version") != expected_version:
                raise ConflictError("This request was modified concurrently. Please refresh and try again.")

            essential = normalize_essential_type(req.get("essentialType"))
            if not essential or essential == "multiple":
                raise ValidationError(
                    "This request specifies multiple essentials and must be assigned a specific essential type "
                    "by the organization before stock can be reserved."
                )

            cp_id = collection_point_id or req.get("collectionPointId")
            if not cp_id:
                # Choose the collection point with sufficient available stock (preferring location match)
                candidates = [
                    cp_key
                    for cp_key in self.collection_points.keys()
                    if (self.inventory.get(inventory_key(cp_key, essential)) or {}).get("available", 0)
                    >= req["essentialQuantity"]
                ]
                if not candidates:
                    total_avail = sum(
                        (self.inventory.get(inventory_key(cp_key, essential)) or {}).get("available", 0)
                        for cp_key in self.collection_points.keys()
                    )
                    raise InsufficientStockError(
                        f"Insufficient {display_essential_name(essential)} stock to fulfill "
                        f"{req['essentialQuantity']} units (total available across collection points: {total_avail}).",
                        available=total_avail,
                        requested=req["essentialQuantity"],
                        essential_type=essential,
                    )
                cp_id = candidates[0]

            cp = self.collection_points.get(cp_id)
            if not cp:
                raise NotFoundError(f"Collection point '{cp_id}' was not found.")

            qty = parse_positive_int(req["essentialQuantity"], "Requested quantity")
            inv = self.inventory.get(inventory_key(cp_id, essential))
            available = inv["available"] if inv else 0

            # Conditional check: inventory.available >= qty
            if available < qty:
                raise InsufficientStockError(
                    f"Insufficient {display_essential_name(essential)} stock at {cp['name']}. "
                    f"Requested: {qty}, Available: {available}.",
                    available=available,
                    requested=qty,
                    collection_point_id=cp_id,
                    essential_type=essential,
                )

            now = utc_now_iso()
            pickup_id = f"pk-{uuid.uuid4().hex[:10]}"

            # --- Atomic commit (all 3 writes succeed together or none do) ---
            assert inv is not None
            inv["available"] -= qty
            inv["reserved"] += qty
            inv["version"] += 1
            self._refresh_inventory_status(inv, now)

            req["status"] = "claimed"
            req["claimedBy"] = vol["id"]
            req["claimedByName"] = vol["volunteerName"]
            req["claimedByPhone"] = vol["phone"]
            req["claimedAt"] = now
            req["pickupId"] = pickup_id
            req["collectionPointId"] = cp_id
            req["collectionPointName"] = cp["name"]
            req["reservedQuantity"] = qty
            req["reservedReleased"] = False
            req["version"] = req.get("version", 1) + 1

            pickup = {
                "pickupId": pickup_id,
                "id": pickup_id,
                "requestId": request_id,
                "volunteerId": vol["id"],
                "volunteerName": vol["volunteerName"],
                "volunteerPhone": vol["phone"],
                "volunteerEmail": vol["email"],
                "shelterName": req.get("shelterName") or req.get("requesterName"),
                "requesterName": req.get("requesterName"),
                "location": req.get("location"),
                "peopleCount": req.get("peopleCount"),
                "essentialType": essential,
                "essentialLabel": display_essential_name(essential),
                "multipleEssentials": req.get("multipleEssentials", ""),
                "essentialQuantity": qty,
                "originalQuantity": req.get("originalQuantity", qty),
                "reservedQuantity": qty,
                "deliveredQuantity": 0,
                "reservedReleased": False,
                "collectionPointId": cp_id,
                "collectionPointName": cp["name"],
                "collectionPointLocation": cp["location"],
                "status": "claimed",
                "hasUnreadChange": False,
                "changeAcknowledged": True,
                "lastChangedAt": None,
                "lastChangeSummary": "",
                "changeHistory": [],
                "createdAt": now,
                "startedAt": None,
                "deliveredAt": None,
                "cancelledAt": None,
                "version": 1,
            }
            self.pickups[pickup_id] = pickup

            if inv["stockStatus"] in ("Low Stock", "Out of Stock"):
                self._add_notification(
                    recipient_type="organization",
                    recipient_id="organization",
                    title=f"{inv['stockStatus']}: {inv['essentialLabel']}",
                    message=f"{cp['name']} has {inv['available']} {inv['essentialLabel'].lower()} remaining available.",
                    severity="warning" if inv["available"] > 0 else "urgent",
                    request_id=request_id,
                    pickup_id=pickup_id,
                    collection_point_id=cp_id,
                )

            self._save_to_disk()
            return {
                "pickup": copy.deepcopy(pickup),
                "request": copy.deepcopy(req),
                "inventory": copy.deepcopy(inv),
            }

    def list_my_pickups(self, principal: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            vol = self._require_verified_volunteer(principal)
            pickups = [
                copy.deepcopy(p)
                for p in self.pickups.values()
                if p.get("volunteerId") == vol["id"]
            ]
            pickups.sort(key=lambda x: x.get("createdAt", ""), reverse=True)
            notifications = [
                copy.deepcopy(n)
                for n in self.notifications
                if n.get("recipientType") == "volunteer" and n.get("recipientId") == vol["id"]
            ]
            notifications.sort(key=lambda x: x.get("createdAt", ""), reverse=True)
            return {
                "volunteer": sanitize_volunteer(vol),
                "pickups": pickups,
                "notifications": notifications,
            }

    def start_delivery(self, pickup_id: str, principal: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            vol = self._require_verified_volunteer(principal)
            pickup = self.pickups.get(pickup_id)
            if not pickup:
                raise NotFoundError("Pickup record not found.")
            if pickup.get("volunteerId") != vol["id"]:
                raise ForbiddenError("You can only start deliveries assigned to your account.")
            if pickup["status"] != "claimed":
                raise ConflictError(f"Cannot start delivery when pickup status is '{pickup['status']}'.")

            req = self.requests.get(pickup["requestId"])
            now = utc_now_iso()
            pickup["status"] = "in_transit"
            pickup["startedAt"] = now
            pickup["version"] = pickup.get("version", 1) + 1
            if req:
                req["status"] = "in_transit"
                req["startedAt"] = now
                req["version"] = req.get("version", 1) + 1

            self._save_to_disk()
            return copy.deepcopy(pickup)

    def complete_delivery(self, pickup_id: str, principal: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            vol = self._require_verified_volunteer(principal)
            pickup = self.pickups.get(pickup_id)
            if not pickup:
                raise NotFoundError("Pickup record not found.")
            if pickup.get("volunteerId") != vol["id"]:
                raise ForbiddenError("You can only complete deliveries assigned to your account.")
            if pickup["status"] == "delivered":
                raise ConflictError("This delivery has already been completed.")
            if pickup["status"] != "in_transit":
                raise ConflictError(
                    f"Delivery must be in transit before confirmation (current status: '{pickup['status']}')."
                )
            if pickup.get("reservedReleased"):
                raise ConflictError("Reserved stock for this delivery has already been released.")

            qty = int(pickup.get("reservedQuantity", 0))
            if qty <= 0:
                raise ConflictError("No reserved stock found for this delivery.")

            inv = self.inventory.get(inventory_key(pickup["collectionPointId"], pickup["essentialType"]))
            if not inv or inv["reserved"] < qty:
                raise ConflictError("Reserved stock mismatch detected. Contact organization staff.")

            now = utc_now_iso()
            req = self.requests.get(pickup["requestId"])

            # Atomic reserved -> delivered transition
            inv["reserved"] -= qty
            inv["delivered"] += qty
            inv["version"] += 1
            self._refresh_inventory_status(inv, now)

            pickup["status"] = "delivered"
            pickup["deliveredQuantity"] = qty
            pickup["reservedQuantity"] = 0
            pickup["reservedReleased"] = True
            pickup["deliveredAt"] = now
            pickup["version"] = pickup.get("version", 1) + 1

            if req:
                req["status"] = "delivered"
                req["deliveredQuantity"] = qty
                req["reservedQuantity"] = 0
                req["reservedReleased"] = True
                req["deliveredAt"] = now
                req["version"] = req.get("version", 1) + 1

            self._save_to_disk()
            return {
                "pickup": copy.deepcopy(pickup),
                "inventory": copy.deepcopy(inv),
            }

    def acknowledge_change(self, pickup_id: str, principal: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            vol = self._require_verified_volunteer(principal)
            pickup = self.pickups.get(pickup_id)
            if not pickup:
                raise NotFoundError("Pickup record not found.")
            if pickup.get("volunteerId") != vol["id"]:
                raise ForbiddenError("You can only acknowledge changes on your own pickups.")
            pickup["hasUnreadChange"] = False
            pickup["changeAcknowledged"] = True
            pickup["changeAcknowledgedAt"] = utc_now_iso()
            pickup["version"] = pickup.get("version", 1) + 1

            for note in self.notifications:
                if (
                    note.get("recipientType") == "volunteer"
                    and note.get("recipientId") == vol["id"]
                    and note.get("pickupId") == pickup_id
                ):
                    note["read"] = True

            self._save_to_disk()
            return copy.deepcopy(pickup)

    # -- Mid-Route Shelter Requirement Changes, Cancel & Reassign ------------

    def update_request_requirement(
        self,
        request_id: str,
        new_quantity: Optional[Any] = None,
        new_location: Optional[str] = None,
        reason: str = "",
        actor_email: str = "organization",
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Safely update a shelter request even after it has been claimed or is in transit.
        - Checks expected_version to prevent conflicting concurrent updates.
        - If claimed/in_transit and quantity DECREASES: releases excess reserved stock
          back to collection point available stock atomically (NEVER auto-allocates it).
        - If claimed/in_transit and quantity INCREASES: atomically reserves additional
          stock ONLY if sufficient available stock exists; otherwise rejects with 409.
        - Records immutable audit history and notifies assigned volunteer & organization.
        """
        with self._lock:
            req = self.requests.get(request_id)
            if not req:
                raise NotFoundError("Shelter request not found.")
            if req["status"] in ("delivered", "cancelled", "rejected"):
                raise ConflictError(f"Cannot modify a request in '{req['status']}' status.")
            if expected_version is not None and req.get("version") != expected_version:
                raise ConflictError(
                    "Conflict detected: this request was modified by another user. Please refresh and try again."
                )

            old_qty = int(req["essentialQuantity"])
            target_qty = old_qty if new_quantity is None else parse_positive_int(new_quantity, "New quantity")
            old_location = req.get("location", "")
            target_location = old_location if new_location is None else (str(new_location).strip() or old_location)
            clean_reason = str(reason or "").strip() or "Shelter requirement updated by organization."

            if target_qty == old_qty and target_location == old_location:
                raise ValidationError("No changes detected. Update the quantity or location.")

            previous_status = req["status"]
            was_claimed = previous_status in ("claimed", "in_transit")
            was_in_transit = previous_status == "in_transit"
            delta = target_qty - old_qty
            stock_released = 0
            additional_reserved = 0
            now = utc_now_iso()

            pickup = self.pickups.get(req.get("pickupId") or "") if was_claimed else None
            inv = None

            if was_claimed:
                if not pickup:
                    raise ConflictError("Active pickup record not found for claimed request.")
                if pickup.get("reservedReleased"):
                    raise ConflictError("Reserved stock has already been released for this pickup.")
                inv = self.inventory.get(
                    inventory_key(pickup["collectionPointId"], pickup["essentialType"])
                )
                if not inv:
                    raise ConflictError("Associated inventory record not found.")

                if delta < 0:
                    excess = -delta
                    if inv["reserved"] < excess:
                        raise ConflictError(
                            f"Cannot release {excess} units: only {inv['reserved']} currently reserved."
                        )
                    # Atomic release of excess reserved stock back to available
                    inv["reserved"] -= excess
                    inv["available"] += excess
                    inv["version"] += 1
                    self._refresh_inventory_status(inv, now)
                    stock_released = excess

                elif delta > 0:
                    # Atomic check & reserve additional stock
                    if inv["available"] < delta:
                        raise InsufficientStockError(
                            f"Insufficient available stock at {inv['collectionPointName']} to increase "
                            f"requirement from {old_qty} to {target_qty}. "
                            f"Additional needed: {delta}, Available: {inv['available']}.",
                            available=inv["available"],
                            requested=delta,
                            collection_point_id=inv["collectionPointId"],
                            essential_type=inv["essentialType"],
                        )
                    inv["available"] -= delta
                    inv["reserved"] += delta
                    inv["version"] += 1
                    self._refresh_inventory_status(inv, now)
                    additional_reserved = delta

            # Build summary string
            parts = []
            if target_qty != old_qty:
                parts.append(f"Quantity changed from {old_qty} to {target_qty}")
            if target_location != old_location:
                parts.append(f"Location updated to '{target_location}'")
            if stock_released > 0:
                parts.append(f"{stock_released} excess unit(s) released back to available stock")
            if additional_reserved > 0:
                parts.append(f"{additional_reserved} additional unit(s) reserved")
            summary = ". ".join(parts) + "."

            history_entry = {
                "id": f"chg-{uuid.uuid4().hex[:10]}",
                "requestId": request_id,
                "pickupId": pickup["pickupId"] if pickup else None,
                "changedAt": now,
                "changedBy": actor_email,
                "previousStatus": previous_status,
                "wasClaimed": was_claimed,
                "wasInTransit": was_in_transit,
                "oldQuantity": old_qty,
                "newQuantity": target_qty,
                "delta": delta,
                "stockReleased": stock_released,
                "additionalReserved": additional_reserved,
                "oldLocation": old_location,
                "newLocation": target_location,
                "reason": clean_reason,
                "summary": summary,
            }

            # Apply request updates
            req["essentialQuantity"] = target_qty
            req["location"] = target_location
            if was_claimed:
                req["reservedQuantity"] = target_qty
            req["hasPendingChange"] = True
            req["lastChangedAt"] = now
            req["lastChangeSummary"] = summary
            req.setdefault("changeHistory", []).append(copy.deepcopy(history_entry))
            req["version"] = req.get("version", 1) + 1

            # Apply pickup updates & notify volunteer if claimed/in transit
            if pickup:
                pickup["essentialQuantity"] = target_qty
                pickup["reservedQuantity"] = target_qty
                pickup["location"] = target_location
                pickup["hasUnreadChange"] = True
                pickup["changeAcknowledged"] = False
                pickup["lastChangedAt"] = now
                pickup["lastChangeSummary"] = summary
                pickup.setdefault("changeHistory", []).append(copy.deepcopy(history_entry))
                pickup["version"] = pickup.get("version", 1) + 1

                severity = "urgent" if was_in_transit else "warning"
                self._add_notification(
                    recipient_type="volunteer",
                    recipient_id=pickup["volunteerId"],
                    title=(
                        f"URGENT: Delivery Requirement Changed ({'In Transit' if was_in_transit else 'Claimed'})"
                    ),
                    message=f"{pickup['shelterName']}: {summary} Reason: {clean_reason}",
                    severity=severity,
                    request_id=request_id,
                    pickup_id=pickup["pickupId"],
                    collection_point_id=pickup.get("collectionPointId"),
                )

            self._add_notification(
                recipient_type="organization",
                recipient_id="organization",
                title=f"Requirement Updated ({previous_status.replace('_', ' ').title()})",
                message=f"{req.get('shelterName') or req.get('requesterName')}: {summary}",
                severity="urgent" if was_in_transit else "warning",
                request_id=request_id,
                pickup_id=pickup["pickupId"] if pickup else None,
                collection_point_id=req.get("collectionPointId"),
            )

            self.request_change_history.append(copy.deepcopy(history_entry))
            self._save_to_disk()

            return {
                "request": copy.deepcopy(req),
                "pickup": copy.deepcopy(pickup) if pickup else None,
                "inventory": copy.deepcopy(inv) if inv else None,
                "change": history_entry,
            }

    def cancel_request(
        self,
        request_id: str,
        reason: str = "",
        actor_email: str = "organization",
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Safely cancel a request and release any reserved stock exactly once."""
        with self._lock:
            req = self.requests.get(request_id)
            if not req:
                raise NotFoundError("Shelter request not found.")
            if req["status"] == "cancelled":
                raise ConflictError("Request is already cancelled (reserved stock already released).")
            if req["status"] == "delivered":
                raise ConflictError("Cannot cancel a request that has already been delivered.")
            if expected_version is not None and req.get("version") != expected_version:
                raise ConflictError("Conflict detected: this request was updated concurrently. Please refresh.")

            previous_status = req["status"]
            was_claimed = previous_status in ("claimed", "in_transit")
            was_in_transit = previous_status == "in_transit"
            clean_reason = str(reason or "").strip() or "Cancelled by organization."
            now = utc_now_iso()

            stock_released = 0
            pickup = self.pickups.get(req.get("pickupId") or "") if req.get("pickupId") else None
            inv = None

            if not req.get("reservedReleased") and int(req.get("reservedQuantity", 0)) > 0:
                reserved_qty = int(req["reservedQuantity"])
                cp_id = req.get("collectionPointId") or (pickup.get("collectionPointId") if pickup else None)
                essential = req.get("essentialType") or (pickup.get("essentialType") if pickup else "")
                inv = self.inventory.get(inventory_key(cp_id, essential)) if cp_id else None
                if inv:
                    if inv["reserved"] < reserved_qty:
                        raise ConflictError("Reserved stock mismatch prevents safe release.")
                    inv["reserved"] -= reserved_qty
                    inv["available"] += reserved_qty
                    inv["version"] += 1
                    self._refresh_inventory_status(inv, now)
                    stock_released = reserved_qty

            summary = f"Request cancelled (was {previous_status.replace('_', ' ')})."
            if stock_released > 0:
                summary += f" {stock_released} reserved unit(s) released back to available stock."

            history_entry = {
                "id": f"chg-{uuid.uuid4().hex[:10]}",
                "requestId": request_id,
                "pickupId": pickup["pickupId"] if pickup else None,
                "changedAt": now,
                "changedBy": actor_email,
                "previousStatus": previous_status,
                "wasClaimed": was_claimed,
                "wasInTransit": was_in_transit,
                "oldQuantity": int(req["essentialQuantity"]),
                "newQuantity": 0,
                "delta": -int(req["essentialQuantity"]),
                "stockReleased": stock_released,
                "additionalReserved": 0,
                "reason": clean_reason,
                "summary": summary,
            }

            req["status"] = "cancelled"
            req["cancelledAt"] = now
            req["cancellationReason"] = clean_reason
            req["reservedQuantity"] = 0
            req["reservedReleased"] = True
            req["hasPendingChange"] = True
            req["lastChangedAt"] = now
            req["lastChangeSummary"] = summary
            req.setdefault("changeHistory", []).append(copy.deepcopy(history_entry))
            req["version"] = req.get("version", 1) + 1

            if pickup and pickup["status"] not in ("delivered", "cancelled"):
                pickup["status"] = "cancelled"
                pickup["cancelledAt"] = now
                pickup["cancellationReason"] = clean_reason
                pickup["reservedQuantity"] = 0
                pickup["reservedReleased"] = True
                pickup["hasUnreadChange"] = True
                pickup["changeAcknowledged"] = False
                pickup["lastChangedAt"] = now
                pickup["lastChangeSummary"] = summary
                pickup.setdefault("changeHistory", []).append(copy.deepcopy(history_entry))
                pickup["version"] = pickup.get("version", 1) + 1

                self._add_notification(
                    recipient_type="volunteer",
                    recipient_id=pickup["volunteerId"],
                    title="URGENT: Assigned Pickup Cancelled",
                    message=f"{pickup['shelterName']}: {summary} Reason: {clean_reason}",
                    severity="urgent",
                    request_id=request_id,
                    pickup_id=pickup["pickupId"],
                    collection_point_id=pickup.get("collectionPointId"),
                )

            self._add_notification(
                recipient_type="organization",
                recipient_id="organization",
                title="Request Cancelled",
                message=f"{req.get('shelterName') or req.get('requesterName')}: {summary}",
                severity="warning",
                request_id=request_id,
                pickup_id=pickup["pickupId"] if pickup else None,
                collection_point_id=req.get("collectionPointId"),
            )

            self.request_change_history.append(copy.deepcopy(history_entry))
            self._save_to_disk()

            return {
                "request": copy.deepcopy(req),
                "pickup": copy.deepcopy(pickup) if pickup else None,
                "inventory": copy.deepcopy(inv) if inv else None,
                "stockReleased": stock_released,
                "change": history_entry,
            }

    def reassign_pickup(
        self,
        pickup_id: str,
        mode: str = "release_to_pool",
        new_volunteer_id: Optional[str] = None,
        reason: str = "",
        actor_email: str = "organization",
    ) -> Dict[str, Any]:
        """
        Safely reassign or release a claimed/in-transit pickup.
        - mode='release_to_pool': atomically releases reserved stock and returns request to 'approved'.
        - mode='reassign_volunteer': transfers pickup & existing reservation atomically to another verified volunteer.
        """
        with self._lock:
            pickup = self.pickups.get(pickup_id)
            if not pickup:
                raise NotFoundError("Pickup record not found.")
            if pickup["status"] not in ("claimed", "in_transit"):
                raise ConflictError(f"Cannot reassign pickup in '{pickup['status']}' status.")

            req = self.requests.get(pickup["requestId"])
            if not req:
                raise NotFoundError("Linked shelter request not found.")

            clean_reason = str(reason or "").strip() or "Pickup reassigned by organization."
            now = utc_now_iso()
            previous_status = pickup["status"]
            old_vol_id = pickup["volunteerId"]
            reserved_qty = int(pickup.get("reservedQuantity", 0))

            if mode == "release_to_pool":
                inv = None
                stock_released = 0
                if not pickup.get("reservedReleased") and reserved_qty > 0:
                    inv = self.inventory.get(
                        inventory_key(pickup["collectionPointId"], pickup["essentialType"])
                    )
                    if not inv or inv["reserved"] < reserved_qty:
                        raise ConflictError("Reserved stock mismatch prevents safe release.")
                    inv["reserved"] -= reserved_qty
                    inv["available"] += reserved_qty
                    inv["version"] += 1
                    self._refresh_inventory_status(inv, now)
                    stock_released = reserved_qty

                summary = (
                    f"Pickup released back to available pool (was {previous_status.replace('_', ' ')}). "
                    f"{stock_released} unit(s) returned to available stock."
                )
                history_entry = {
                    "id": f"chg-{uuid.uuid4().hex[:10]}",
                    "requestId": req["id"],
                    "pickupId": pickup_id,
                    "changedAt": now,
                    "changedBy": actor_email,
                    "previousStatus": previous_status,
                    "wasClaimed": True,
                    "wasInTransit": previous_status == "in_transit",
                    "oldQuantity": reserved_qty,
                    "newQuantity": int(req["essentialQuantity"]),
                    "delta": 0,
                    "stockReleased": stock_released,
                    "additionalReserved": 0,
                    "reason": clean_reason,
                    "summary": summary,
                }

                pickup["status"] = "cancelled"
                pickup["cancelledAt"] = now
                pickup["reassignedAt"] = now
                pickup["reservedQuantity"] = 0
                pickup["reservedReleased"] = True
                pickup["hasUnreadChange"] = True
                pickup["changeAcknowledged"] = False
                pickup["lastChangedAt"] = now
                pickup["lastChangeSummary"] = summary
                pickup.setdefault("changeHistory", []).append(copy.deepcopy(history_entry))
                pickup["version"] = pickup.get("version", 1) + 1

                req["status"] = "approved"
                req["claimedBy"] = None
                req["claimedByName"] = ""
                req["claimedByPhone"] = ""
                req["pickupId"] = None
                req["reservedQuantity"] = 0
                req["reservedReleased"] = True
                req["hasPendingChange"] = True
                req["lastChangedAt"] = now
                req["lastChangeSummary"] = summary
                req.setdefault("changeHistory", []).append(copy.deepcopy(history_entry))
                req["version"] = req.get("version", 1) + 1

                self._add_notification(
                    recipient_type="volunteer",
                    recipient_id=old_vol_id,
                    title="Pickup Released by Organization",
                    message=f"{pickup['shelterName']}: {summary} Reason: {clean_reason}",
                    severity="warning",
                    request_id=req["id"],
                    pickup_id=pickup_id,
                )
                self.request_change_history.append(copy.deepcopy(history_entry))
                self._save_to_disk()
                return {
                    "mode": mode,
                    "request": copy.deepcopy(req),
                    "pickup": copy.deepcopy(pickup),
                    "inventory": copy.deepcopy(inv) if inv else None,
                    "stockReleased": stock_released,
                }

            elif mode == "reassign_volunteer":
                if not new_volunteer_id or new_volunteer_id not in self.volunteers:
                    raise NotFoundError("Target verified volunteer not found.")
                new_vol = self.volunteers[new_volunteer_id]
                if new_vol["status"] != "verified":
                    raise ConflictError("Target volunteer must be verified before reassignment.")
                if new_vol["id"] == old_vol_id:
                    raise ValidationError("Choose a different volunteer to reassign this pickup.")

                new_pickup_id = f"pk-{uuid.uuid4().hex[:10]}"
                summary = (
                    f"Pickup reassigned from {pickup['volunteerName']} to {new_vol['volunteerName']} "
                    f"({reserved_qty} reserved unit(s) transferred)."
                )
                history_entry = {
                    "id": f"chg-{uuid.uuid4().hex[:10]}",
                    "requestId": req["id"],
                    "pickupId": new_pickup_id,
                    "changedAt": now,
                    "changedBy": actor_email,
                    "previousStatus": previous_status,
                    "wasClaimed": True,
                    "wasInTransit": previous_status == "in_transit",
                    "oldQuantity": reserved_qty,
                    "newQuantity": reserved_qty,
                    "delta": 0,
                    "stockReleased": 0,
                    "additionalReserved": 0,
                    "reason": clean_reason,
                    "summary": summary,
                }

                pickup["status"] = "cancelled"
                pickup["cancelledAt"] = now
                pickup["reassignedToPickupId"] = new_pickup_id
                pickup["reservedQuantity"] = 0
                pickup["reservedReleased"] = True  # reservation moved to new pickup; old pickup can never release it!
                pickup["hasUnreadChange"] = True
                pickup["changeAcknowledged"] = False
                pickup["lastChangedAt"] = now
                pickup["lastChangeSummary"] = summary
                pickup.setdefault("changeHistory", []).append(copy.deepcopy(history_entry))
                pickup["version"] = pickup.get("version", 1) + 1

                new_pickup = {
                    **copy.deepcopy(pickup),
                    "pickupId": new_pickup_id,
                    "id": new_pickup_id,
                    "volunteerId": new_vol["id"],
                    "volunteerName": new_vol["volunteerName"],
                    "volunteerPhone": new_vol["phone"],
                    "volunteerEmail": new_vol["email"],
                    "status": "claimed",
                    "reservedQuantity": reserved_qty,
                    "reservedReleased": False,
                    "transferredFromPickupId": pickup_id,
                    "createdAt": now,
                    "startedAt": None,
                    "deliveredAt": None,
                    "cancelledAt": None,
                    "hasUnreadChange": True,
                    "changeAcknowledged": False,
                    "lastChangedAt": now,
                    "lastChangeSummary": summary,
                    "version": 1,
                }
                new_pickup.pop("reassignedToPickupId", None)
                self.pickups[new_pickup_id] = new_pickup

                req["status"] = "claimed"
                req["claimedBy"] = new_vol["id"]
                req["claimedByName"] = new_vol["volunteerName"]
                req["claimedByPhone"] = new_vol["phone"]
                req["pickupId"] = new_pickup_id
                req["reservedQuantity"] = reserved_qty
                req["reservedReleased"] = False
                req["lastChangedAt"] = now
                req["lastChangeSummary"] = summary
                req.setdefault("changeHistory", []).append(copy.deepcopy(history_entry))
                req["version"] = req.get("version", 1) + 1

                self._add_notification(
                    recipient_type="volunteer",
                    recipient_id=old_vol_id,
                    title="Pickup Reassigned",
                    message=f"{pickup['shelterName']}: {summary}",
                    severity="warning",
                    request_id=req["id"],
                    pickup_id=pickup_id,
                )
                self._add_notification(
                    recipient_type="volunteer",
                    recipient_id=new_vol["id"],
                    title="New Pickup Assigned to You",
                    message=f"{pickup['shelterName']}: {reserved_qty} {pickup['essentialLabel']} from {pickup['collectionPointName']}.",
                    severity="info",
                    request_id=req["id"],
                    pickup_id=new_pickup_id,
                )
                self.request_change_history.append(copy.deepcopy(history_entry))
                self._save_to_disk()
                return {
                    "mode": mode,
                    "request": copy.deepcopy(req),
                    "previousPickup": copy.deepcopy(pickup),
                    "pickup": copy.deepcopy(new_pickup),
                }

            else:
                raise ValidationError("Invalid reassign mode. Use 'release_to_pool' or 'reassign_volunteer'.")

    # -- Organization Dashboard ----------------------------------------------

    def acknowledge_org_notification(self, notification_id: str) -> Dict[str, Any]:
        with self._lock:
            for note in self.notifications:
                if note["id"] == notification_id and note["recipientType"] == "organization":
                    note["read"] = True
                    self._save_to_disk()
                    return copy.deepcopy(note)
            raise NotFoundError("Notification not found.")

    def get_organization_dashboard(self) -> Dict[str, Any]:
        with self._lock:
            donations = list(self.donations.values())
            requests_list = list(self.requests.values())
            pickups = list(self.pickups.values())
            volunteers = [sanitize_volunteer(v) for v in self.volunteers.values()]
            inventory = self.list_inventory()
            cp_summary = self.get_collection_point_inventory_summary()
            org_notifications = sorted(
                [copy.deepcopy(n) for n in self.notifications if n["recipientType"] == "organization"],
                key=lambda x: x.get("createdAt", ""),
                reverse=True,
            )

            available_stock = sum(i["available"] for i in inventory)
            reserved_stock = sum(i["reserved"] for i in inventory)
            delivered_stock = sum(i["delivered"] for i in inventory)
            total_donated_stock = sum(i["totalDonated"] for i in inventory)

            summary = {
                "pendingDonations": sum(1 for d in donations if d.get("status") == "pending"),
                "availableStock": available_stock,
                "reservedStock": reserved_stock,
                "deliveredStock": delivered_stock,
                "totalDonatedStock": total_donated_stock,
                "pendingRequests": sum(1 for r in requests_list if r.get("status") == "pending"),
                "activeDeliveries": sum(1 for p in pickups if p.get("status") in ("claimed", "in_transit")),
                "completedDeliveries": sum(1 for p in pickups if p.get("status") == "delivered"),
                "cancelledDeliveries": sum(1 for p in pickups if p.get("status") == "cancelled"),
                "pendingVolunteers": sum(1 for v in volunteers if v.get("status") == "pending"),
                "verifiedVolunteers": sum(1 for v in volunteers if v.get("status") == "verified"),
                "unreadAlerts": sum(1 for n in org_notifications if not n.get("read")),
                "collectionPointsCount": len(self.collection_points),
            }

            return {
                "summary": summary,
                "donations": copy.deepcopy(donations),
                "requests": copy.deepcopy(requests_list),
                "pickups": copy.deepcopy(pickups),
                "deliveries": copy.deepcopy(pickups),
                "volunteers": volunteers,
                "collectionPoints": cp_summary,
                "inventory": inventory,
                "changeHistory": copy.deepcopy(
                    sorted(self.request_change_history, key=lambda x: x.get("changedAt", ""), reverse=True)
                ),
                "notifications": org_notifications,
            }


# ---------------------------------------------------------------------------
# AWS DynamoDB Transactional Adapter (for Lambda deployment with boto3)
# ---------------------------------------------------------------------------

class DynamoDBAtomicOperations:
    """
    Reference implementation of the exact DynamoDB TransactWriteItems calls
    used when deployed in AWS Lambda (requires boto3 and IAM permissions).

    Table layout (compatible with single-table OR multi-table DynamoDB designs):
    - BLANKET_RUN_INVENTORY_TABLE: PK=collectionPointId, SK=essentialType
    - BLANKET_RUN_REQUESTS_TABLE:  PK=id
    - BLANKET_RUN_PICKUPS_TABLE:   PK=pickupId
    - BLANKET_RUN_DONATIONS_TABLE: PK=id
    - BLANKET_RUN_VOLUNTEERS_TABLE: PK=id
    - BLANKET_RUN_HISTORY_TABLE:   PK=requestId, SK=changedAt#id
    - BLANKET_RUN_NOTIFS_TABLE:    PK=recipientKey, SK=createdAt#id
    """

    def __init__(self, dynamodb_client: Any, table_names: Dict[str, str]):
        self.client = dynamodb_client
        self.tables = table_names

    def atomic_claim_request(
        self,
        request_id: str,
        pickup_item: Dict[str, Any],
        collection_point_id: str,
        essential_type: str,
        quantity: int,
        volunteer_id: str,
        volunteer_name: str,
        volunteer_phone: str,
        now_iso: str,
    ) -> None:
        """
        Execute an atomic DynamoDB transaction that guarantees:
        - No overselling: inventory.available >= :qty
        - No duplicate claim: request.status = :approved AND attribute_not_exists(claimedBy)
        - No duplicate pickup: attribute_not_exists(pickupId)
        """
        self.client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": self.tables["inventory"],
                        "Key": {
                            "collectionPointId": {"S": collection_point_id},
                            "essentialType": {"S": normalize_essential_type(essential_type)},
                        },
                        "UpdateExpression": (
                            "SET available = available - :qty, "
                            "reserved = reserved + :qty, "
                            "version = if_not_exists(version, :zero) + :one, "
                            "updatedAt = :now"
                        ),
                        "ConditionExpression": "available >= :qty",
                        "ExpressionAttributeValues": {
                            ":qty": {"N": str(quantity)},
                            ":zero": {"N": "0"},
                            ":one": {"N": "1"},
                            ":now": {"S": now_iso},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": self.tables["requests"],
                        "Key": {"id": {"S": request_id}},
                        "UpdateExpression": (
                            "SET #s = :claimed, claimedBy = :vid, claimedByName = :vname, "
                            "claimedByPhone = :vphone, claimedAt = :now, pickupId = :pid, "
                            "collectionPointId = :cpid, reservedQuantity = :qty, "
                            "reservedReleased = :falseVal, "
                            "version = if_not_exists(version, :zero) + :one"
                        ),
                        "ConditionExpression": "#s = :approved AND attribute_not_exists(claimedBy)",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {
                            ":approved": {"S": "approved"},
                            ":claimed": {"S": "claimed"},
                            ":vid": {"S": volunteer_id},
                            ":vname": {"S": volunteer_name},
                            ":vphone": {"S": volunteer_phone},
                            ":pid": {"S": pickup_item["pickupId"]},
                            ":cpid": {"S": collection_point_id},
                            ":qty": {"N": str(quantity)},
                            ":falseVal": {"BOOL": False},
                            ":zero": {"N": "0"},
                            ":one": {"N": "1"},
                            ":now": {"S": now_iso},
                        },
                    }
                },
                {
                    "Put": {
                        "TableName": self.tables["pickups"],
                        "Item": {
                            "pickupId": {"S": pickup_item["pickupId"]},
                            "requestId": {"S": request_id},
                            "volunteerId": {"S": volunteer_id},
                            "volunteerName": {"S": volunteer_name},
                            "volunteerPhone": {"S": volunteer_phone},
                            "collectionPointId": {"S": collection_point_id},
                            "essentialType": {"S": normalize_essential_type(essential_type)},
                            "essentialQuantity": {"N": str(quantity)},
                            "reservedQuantity": {"N": str(quantity)},
                            "reservedReleased": {"BOOL": False},
                            "status": {"S": "claimed"},
                            "createdAt": {"S": now_iso},
                            "version": {"N": "1"},
                        },
                        "ConditionExpression": "attribute_not_exists(pickupId)",
                    }
                },
            ]
        )

    def atomic_verify_donation(
        self,
        donation_id: str,
        collection_point_id: str,
        essential_type: str,
        quantity_received: int,
        now_iso: str,
    ) -> None:
        """Atomically mark donation verified and increment inventory (prevents double-counting)."""
        self.client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": self.tables["donations"],
                        "Key": {"id": {"S": donation_id}},
                        "UpdateExpression": (
                            "SET #s = :verified, verifiedQuantity = :qty, "
                            "verifiedAt = :now, collectionPointId = :cpid, "
                            "version = if_not_exists(version, :zero) + :one"
                        ),
                        "ConditionExpression": "#s = :accepted",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {
                            ":accepted": {"S": "accepted"},
                            ":verified": {"S": "verified"},
                            ":qty": {"N": str(quantity_received)},
                            ":cpid": {"S": collection_point_id},
                            ":zero": {"N": "0"},
                            ":one": {"N": "1"},
                            ":now": {"S": now_iso},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": self.tables["inventory"],
                        "Key": {
                            "collectionPointId": {"S": collection_point_id},
                            "essentialType": {"S": normalize_essential_type(essential_type)},
                        },
                        "UpdateExpression": (
                            "SET totalDonated = if_not_exists(totalDonated, :zero) + :qty, "
                            "available = if_not_exists(available, :zero) + :qty, "
                            "reserved = if_not_exists(reserved, :zero), "
                            "delivered = if_not_exists(delivered, :zero), "
                            "version = if_not_exists(version, :zero) + :one, "
                            "updatedAt = :now"
                        ),
                        "ExpressionAttributeValues": {
                            ":qty": {"N": str(quantity_received)},
                            ":zero": {"N": "0"},
                            ":one": {"N": "1"},
                            ":now": {"S": now_iso},
                        },
                    }
                },
            ]
        )

    def atomic_complete_delivery(
        self,
        pickup_id: str,
        request_id: str,
        volunteer_id: str,
        collection_point_id: str,
        essential_type: str,
        quantity: int,
        now_iso: str,
    ) -> None:
        """Atomically move reserved -> delivered for the owning volunteer."""
        self.client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": self.tables["inventory"],
                        "Key": {
                            "collectionPointId": {"S": collection_point_id},
                            "essentialType": {"S": normalize_essential_type(essential_type)},
                        },
                        "UpdateExpression": (
                            "SET reserved = reserved - :qty, delivered = delivered + :qty, "
                            "version = version + :one, updatedAt = :now"
                        ),
                        "ConditionExpression": "reserved >= :qty",
                        "ExpressionAttributeValues": {
                            ":qty": {"N": str(quantity)},
                            ":one": {"N": "1"},
                            ":now": {"S": now_iso},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": self.tables["pickups"],
                        "Key": {"pickupId": {"S": pickup_id}},
                        "UpdateExpression": (
                            "SET #s = :delivered, deliveredQuantity = :qty, reservedQuantity = :zero, "
                            "reservedReleased = :trueVal, deliveredAt = :now, version = version + :one"
                        ),
                        "ConditionExpression": "#s = :in_transit AND volunteerId = :vid AND reservedReleased = :falseVal",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {
                            ":delivered": {"S": "delivered"},
                            ":in_transit": {"S": "in_transit"},
                            ":vid": {"S": volunteer_id},
                            ":qty": {"N": str(quantity)},
                            ":zero": {"N": "0"},
                            ":one": {"N": "1"},
                            ":trueVal": {"BOOL": True},
                            ":falseVal": {"BOOL": False},
                            ":now": {"S": now_iso},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": self.tables["requests"],
                        "Key": {"id": {"S": request_id}},
                        "UpdateExpression": (
                            "SET #s = :delivered, deliveredQuantity = :qty, reservedQuantity = :zero, "
                            "reservedReleased = :trueVal, deliveredAt = :now, version = version + :one"
                        ),
                        "ConditionExpression": "#s = :in_transit AND reservedReleased = :falseVal",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {
                            ":delivered": {"S": "delivered"},
                            ":in_transit": {"S": "in_transit"},
                            ":qty": {"N": str(quantity)},
                            ":zero": {"N": "0"},
                            ":one": {"N": "1"},
                            ":trueVal": {"BOOL": True},
                            ":falseVal": {"BOOL": False},
                            ":now": {"S": now_iso},
                        },
                    }
                },
            ]
        )

    def atomic_release_stock_on_cancel(
        self,
        request_id: str,
        pickup_id: str,
        collection_point_id: str,
        essential_type: str,
        reserved_qty: int,
        now_iso: str,
    ) -> None:
        """Atomically release reserved stock on cancellation, guarded against double release."""
        self.client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": self.tables["inventory"],
                        "Key": {
                            "collectionPointId": {"S": collection_point_id},
                            "essentialType": {"S": normalize_essential_type(essential_type)},
                        },
                        "UpdateExpression": (
                            "SET reserved = reserved - :qty, available = available + :qty, "
                            "version = version + :one, updatedAt = :now"
                        ),
                        "ConditionExpression": "reserved >= :qty",
                        "ExpressionAttributeValues": {
                            ":qty": {"N": str(reserved_qty)},
                            ":one": {"N": "1"},
                            ":now": {"S": now_iso},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": self.tables["requests"],
                        "Key": {"id": {"S": request_id}},
                        "UpdateExpression": (
                            "SET #s = :cancelled, reservedQuantity = :zero, reservedReleased = :trueVal, "
                            "cancelledAt = :now, version = version + :one"
                        ),
                        "ConditionExpression": "#s <> :cancelled AND #s <> :delivered AND reservedReleased = :falseVal",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {
                            ":cancelled": {"S": "cancelled"},
                            ":delivered": {"S": "delivered"},
                            ":zero": {"N": "0"},
                            ":one": {"N": "1"},
                            ":trueVal": {"BOOL": True},
                            ":falseVal": {"BOOL": False},
                            ":now": {"S": now_iso},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": self.tables["pickups"],
                        "Key": {"pickupId": {"S": pickup_id}},
                        "UpdateExpression": (
                            "SET #s = :cancelled, reservedQuantity = :zero, reservedReleased = :trueVal, "
                            "cancelledAt = :now, version = version + :one"
                        ),
                        "ConditionExpression": "reservedReleased = :falseVal",
                        "ExpressionAttributeNames": {"#s": "status"},
                        "ExpressionAttributeValues": {
                            ":cancelled": {"S": "cancelled"},
                            ":zero": {"N": "0"},
                            ":one": {"N": "1"},
                            ":trueVal": {"BOOL": True},
                            ":falseVal": {"BOOL": False},
                            ":now": {"S": now_iso},
                        },
                    }
                },
            ]
        )
