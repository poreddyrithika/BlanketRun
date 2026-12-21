"""
API route definitions for Blanket Run.

Registers all public, organization-protected, and volunteer-protected routes
on a Flask Blueprint while keeping full compatibility with the existing
AWS API Gateway / Lambda contract.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Tuple
from flask import Blueprint, Request, jsonify, request

from auth import (
    AuthError,
    authenticate_request,
    create_access_token,
    require_organization,
)
from store import (
    BlanketRunService,
    DomainError,
    ForbiddenError,
    InsufficientStockError,
    ValidationError,
)


def _error_response(message: str, status_code: int = 400, extra: Optional[Dict[str, Any]] = None):
    body: Dict[str, Any] = {"status": "error", "message": message}
    if extra:
        body.update(extra)
    return jsonify(body), status_code


def _ok_response(data: Any = None, message: str = "Success", status_code: int = 200):
    body: Dict[str, Any] = {"status": "success", "message": message}
    if data is not None:
        body["data"] = data
    return jsonify(body), status_code


def _json_body(req: Request) -> Dict[str, Any]:
    data = req.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValidationError("Request body must be valid JSON.")
    return data


def _authenticate(req: Request) -> Dict[str, Any]:
    auth_header = req.headers.get("Authorization")
    return authenticate_request(auth_header)


def _authenticate_org(req: Request) -> Dict[str, Any]:
    principal = _authenticate(req)
    allowed, err = require_organization(principal)
    if not allowed:
        raise ForbiddenError(err or "Organization authorization required.")
    return principal


def _authenticate_volunteer(req: Request) -> Dict[str, Any]:
    principal = _authenticate(req)
    if principal.get("role") != "volunteer":
        raise ForbiddenError("Verified volunteer authentication required for this endpoint.")
    return principal


def _handle(fn: Callable[[], Tuple[Any, int]]):
    try:
        return fn()
    except AuthError as exc:
        return _error_response(exc.message, exc.status_code)
    except InsufficientStockError as exc:
        return _error_response(
            exc.message,
            exc.status_code,
            extra={
                "code": exc.code,
                "available": exc.available,
                "requested": exc.requested,
                "collectionPointId": exc.collection_point_id,
                "essentialType": exc.essential_type,
            },
        )
    except DomainError as exc:
        return _error_response(exc.message, exc.status_code, extra={"code": exc.code})
    except Exception as exc:
        return _error_response(f"Internal server error: {exc}", 500)


def create_api_blueprint(service: BlanketRunService) -> Blueprint:
    bp = Blueprint("blanket_run_api", __name__)

    # ------------------------------------------------------------------
    # Public Submissions (preserved API Gateway contract)
    # ------------------------------------------------------------------

    @bp.route("/blanket-run-api", methods=["POST"])
    def blanket_run_public_submit():
        def action():
            data = _json_body(request)
            record_type = str(data.get("type") or "").strip().lower()
            if record_type == "donation":
                created = service.create_donation(data)
                return _ok_response(created, "Donation submitted successfully.", 201)
            if record_type == "volunteer":
                created = service.register_volunteer(data)
                return _ok_response(
                    created,
                    "Volunteer registration submitted and pending organization verification.",
                    201,
                )
            if record_type == "help_request":
                created = service.create_help_request(data)
                return _ok_response(created, "Help request submitted successfully.", 201)
            raise ValidationError(
                "Invalid submission type. Expected 'donation', 'volunteer', or 'help_request'."
            )

        return _handle(action)

    @bp.route("/collection-points", methods=["GET"])
    def public_collection_points():
        return _handle(lambda: _ok_response(service.list_collection_points()))

    # ------------------------------------------------------------------
    # Authentication Endpoints (no public org self-registration!)
    # ------------------------------------------------------------------

    @bp.route("/auth/volunteer/login", methods=["POST"])
    def volunteer_login():
        def action():
            data = _json_body(request)
            vol = service.authenticate_volunteer(data.get("email", ""), data.get("password", ""))
            token = create_access_token(
                subject=vol["id"],
                role="volunteer",
                email=vol["email"],
                name=vol["volunteerName"],
                volunteer_id=vol["id"],
                extra_claims={"phone": vol["phone"], "verificationStatus": vol["status"]},
            )
            return _ok_response(
                {"accessToken": token, "volunteer": vol},
                "Volunteer login successful.",
            )

        return _handle(action)

    @bp.route("/auth/volunteer/set-password", methods=["POST"])
    def volunteer_set_password():
        def action():
            data = _json_body(request)
            vol = service.set_volunteer_password(
                email=data.get("email", ""),
                verification_code=data.get("verificationCode", ""),
                new_password=data.get("password", ""),
            )
            return _ok_response(
                vol,
                "Password set successfully! You can now log in as a verified volunteer.",
            )

        return _handle(action)

    @bp.route("/auth/organization/login", methods=["POST"])
    def organization_login():
        def action():
            data = _json_body(request)
            user = service.authenticate_organization(data.get("email", ""), data.get("password", ""))
            token = create_access_token(
                subject=user["id"],
                role="organization",
                email=user["email"],
                name=user["name"],
            )
            return _ok_response(
                {"accessToken": token, "user": user},
                "Organization login successful.",
            )

        return _handle(action)

    # ------------------------------------------------------------------
    # Organization Routes (protected)
    # ------------------------------------------------------------------

    @bp.route("/organization/dashboard", methods=["GET"])
    def organization_dashboard():
        def action():
            _authenticate_org(request)
            return _ok_response(service.get_organization_dashboard())

        return _handle(action)

    @bp.route("/organization/accept-donation", methods=["POST"])
    def organization_accept_donation():
        def action():
            _authenticate_org(request)
            data = _json_body(request)
            donation_id = str(data.get("donationId") or "").strip()
            if not donation_id:
                raise ValidationError("donationId is required.")
            updated = service.accept_donation(donation_id)
            return _ok_response(updated, "Donation accepted successfully.")

        return _handle(action)

    @bp.route("/organization/reject-donation", methods=["POST"])
    def organization_reject_donation():
        def action():
            _authenticate_org(request)
            data = _json_body(request)
            donation_id = str(data.get("donationId") or "").strip()
            if not donation_id:
                raise ValidationError("donationId is required.")
            updated = service.reject_donation(donation_id, data.get("reason", ""))
            return _ok_response(updated, "Donation rejected.")

        return _handle(action)

    @bp.route("/organization/verify-donation", methods=["POST"])
    def organization_verify_donation():
        def action():
            _authenticate_org(request)
            data = _json_body(request)
            donation_id = str(data.get("donationId") or "").strip()
            if not donation_id:
                raise ValidationError("donationId is required.")
            result = service.verify_donation(
                donation_id=donation_id,
                quantity_received=data.get("quantityReceived"),
                collection_point_id=data.get("collectionPointId") or None,
            )
            return _ok_response(result, "Donation verified and inventory updated.")

        return _handle(action)

    @bp.route("/organization/approve-request", methods=["POST"])
    def organization_approve_request():
        def action():
            _authenticate_org(request)
            data = _json_body(request)
            request_id = str(data.get("requestId") or "").strip()
            if not request_id:
                raise ValidationError("requestId is required.")
            updated = service.approve_request(
                request_id=request_id,
                collection_point_id=data.get("collectionPointId") or None,
                mapped_essential_type=data.get("essentialType") or None,
            )
            return _ok_response(updated, "Shelter request approved.")

        return _handle(action)

    @bp.route("/organization/reject-request", methods=["POST"])
    def organization_reject_request():
        def action():
            _authenticate_org(request)
            data = _json_body(request)
            request_id = str(data.get("requestId") or "").strip()
            if not request_id:
                raise ValidationError("requestId is required.")
            updated = service.reject_request(request_id, data.get("reason", ""))
            return _ok_response(updated, "Shelter request rejected.")

        return _handle(action)

    @bp.route("/organization/update-request", methods=["POST"])
    def organization_update_request():
        def action():
            principal = _authenticate_org(request)
            data = _json_body(request)
            request_id = str(data.get("requestId") or "").strip()
            if not request_id:
                raise ValidationError("requestId is required.")
            expected_version = data.get("expectedVersion")
            if expected_version is not None:
                expected_version = int(expected_version)
            result = service.update_request_requirement(
                request_id=request_id,
                new_quantity=data.get("essentialQuantity"),
                new_location=data.get("location"),
                reason=data.get("reason", ""),
                actor_email=principal.get("email") or "organization",
                expected_version=expected_version,
            )
            return _ok_response(result, "Shelter requirement updated safely.")

        return _handle(action)

    @bp.route("/organization/cancel-request", methods=["POST"])
    def organization_cancel_request():
        def action():
            principal = _authenticate_org(request)
            data = _json_body(request)
            request_id = str(data.get("requestId") or "").strip()
            if not request_id:
                raise ValidationError("requestId is required.")
            expected_version = data.get("expectedVersion")
            if expected_version is not None:
                expected_version = int(expected_version)
            result = service.cancel_request(
                request_id=request_id,
                reason=data.get("reason", ""),
                actor_email=principal.get("email") or "organization",
                expected_version=expected_version,
            )
            return _ok_response(result, "Request cancelled and reserved stock released.")

        return _handle(action)

    @bp.route("/organization/reassign-pickup", methods=["POST"])
    def organization_reassign_pickup():
        def action():
            principal = _authenticate_org(request)
            data = _json_body(request)
            pickup_id = str(data.get("pickupId") or "").strip()
            if not pickup_id:
                raise ValidationError("pickupId is required.")
            result = service.reassign_pickup(
                pickup_id=pickup_id,
                mode=str(data.get("mode") or "release_to_pool"),
                new_volunteer_id=data.get("newVolunteerId") or None,
                reason=data.get("reason", ""),
                actor_email=principal.get("email") or "organization",
            )
            return _ok_response(result, "Pickup updated successfully.")

        return _handle(action)

    @bp.route("/organization/collection-points", methods=["POST"])
    def organization_create_collection_point():
        def action():
            _authenticate_org(request)
            data = _json_body(request)
            cp = service.create_collection_point(
                name=data.get("name", ""),
                location=data.get("location", ""),
                description=data.get("description", ""),
            )
            return _ok_response(cp, "Collection point created.", 201)

        return _handle(action)

    @bp.route("/organization/inventory", methods=["GET"])
    def organization_inventory():
        def action():
            _authenticate_org(request)
            cp_id = request.args.get("collectionPointId") or None
            return _ok_response({
                "collectionPoints": service.get_collection_point_inventory_summary(),
                "items": service.list_inventory(cp_id),
            })

        return _handle(action)

    @bp.route("/organization/volunteers", methods=["GET"])
    def organization_list_volunteers():
        def action():
            _authenticate_org(request)
            dash = service.get_organization_dashboard()
            vols = dash["volunteers"]
            return _ok_response({
                "pending": [v for v in vols if v.get("status") == "pending"],
                "verified": [v for v in vols if v.get("status") == "verified"],
                "rejected": [v for v in vols if v.get("status") == "rejected"],
                "all": vols,
            })

        return _handle(action)

    @bp.route("/organization/verify-volunteer", methods=["POST"])
    def organization_verify_volunteer():
        def action():
            principal = _authenticate_org(request)
            data = _json_body(request)
            vol_id = str(data.get("volunteerId") or "").strip()
            if not vol_id:
                raise ValidationError("volunteerId is required.")
            updated = service.verify_volunteer(vol_id, actor_email=principal.get("email") or "organization")
            return _ok_response(updated, "Volunteer verified successfully.")

        return _handle(action)

    @bp.route("/organization/reject-volunteer", methods=["POST"])
    def organization_reject_volunteer():
        def action():
            principal = _authenticate_org(request)
            data = _json_body(request)
            vol_id = str(data.get("volunteerId") or "").strip()
            if not vol_id:
                raise ValidationError("volunteerId is required.")
            updated = service.reject_volunteer(
                vol_id,
                reason=data.get("reason", ""),
                actor_email=principal.get("email") or "organization",
            )
            return _ok_response(updated, "Volunteer registration rejected.")

        return _handle(action)

    @bp.route("/organization/acknowledge-notification", methods=["POST"])
    def organization_ack_notification():
        def action():
            _authenticate_org(request)
            data = _json_body(request)
            note_id = str(data.get("notificationId") or "").strip()
            if not note_id:
                raise ValidationError("notificationId is required.")
            note = service.acknowledge_org_notification(note_id)
            return _ok_response(note, "Notification marked as read.")

        return _handle(action)

    # ------------------------------------------------------------------
    # Volunteer Routes (strictly authenticated + verified volunteer only)
    # Never trusts volunteerPhone supplied by the browser!
    # ------------------------------------------------------------------

    @bp.route("/volunteer/me", methods=["GET"])
    def volunteer_me():
        def action():
            principal = _authenticate_volunteer(request)
            return _ok_response(service.get_volunteer_profile(principal))

        return _handle(action)

    @bp.route("/volunteer/approved-requests", methods=["GET"])
    def volunteer_approved_requests():
        def action():
            principal = _authenticate_volunteer(request)
            return _ok_response(service.list_approved_requests_for_volunteer(principal))

        return _handle(action)

    @bp.route("/volunteer/claim-request", methods=["POST"])
    def volunteer_claim_request():
        def action():
            principal = _authenticate_volunteer(request)
            data = _json_body(request)
            request_id = str(data.get("requestId") or "").strip()
            if not request_id:
                raise ValidationError("requestId is required.")
            expected_version = data.get("expectedVersion")
            if expected_version is not None:
                expected_version = int(expected_version)
            # Intentionally ignore any client-supplied volunteerPhone/volunteerId!
            result = service.claim_request(
                request_id=request_id,
                principal=principal,
                collection_point_id=data.get("collectionPointId") or None,
                expected_version=expected_version,
            )
            return _ok_response(result, "Pickup claimed and stock reserved atomically.")

        return _handle(action)

    @bp.route("/volunteer/my-pickups", methods=["GET"])
    def volunteer_my_pickups():
        def action():
            principal = _authenticate_volunteer(request)
            # Intentionally ignores ?phone=... query param!
            payload = service.list_my_pickups(principal)
            return _ok_response(payload)

        return _handle(action)

    @bp.route("/volunteer/start-delivery", methods=["POST"])
    def volunteer_start_delivery():
        def action():
            principal = _authenticate_volunteer(request)
            data = _json_body(request)
            pickup_id = str(data.get("pickupId") or "").strip()
            if not pickup_id:
                raise ValidationError("pickupId is required.")
            pickup = service.start_delivery(pickup_id, principal)
            return _ok_response(pickup, "Delivery started.")

        return _handle(action)

    @bp.route("/volunteer/complete-delivery", methods=["POST"])
    def volunteer_complete_delivery():
        def action():
            principal = _authenticate_volunteer(request)
            data = _json_body(request)
            pickup_id = str(data.get("pickupId") or "").strip()
            if not pickup_id:
                raise ValidationError("pickupId is required.")
            result = service.complete_delivery(pickup_id, principal)
            return _ok_response(result, "Delivery completed and inventory updated.")

        return _handle(action)

    @bp.route("/volunteer/acknowledge-change", methods=["POST"])
    def volunteer_acknowledge_change():
        def action():
            principal = _authenticate_volunteer(request)
            data = _json_body(request)
            pickup_id = str(data.get("pickupId") or "").strip()
            if not pickup_id:
                raise ValidationError("pickupId is required.")
            pickup = service.acknowledge_change(pickup_id, principal)
            return _ok_response(pickup, "Requirement change acknowledged.")

        return _handle(action)

    return bp
