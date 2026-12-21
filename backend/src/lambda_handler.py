"""
AWS Lambda HTTP API v2 entrypoint for Blanket Run.

This module provides a clean, API Gateway HTTP API (payload format 2.0) compatible
handler that reuses the exact same domain rules and Cognito JWT verification logic
used by the local Flask server.

When deployed in AWS Lambda with `USE_DYNAMODB=true` and `boto3` (included in the
Lambda Python runtime), `DynamoDBAtomicOperations` provides real DynamoDB
`TransactWriteItems` and `ConditionExpression` guarantees.

NOTE: Do not deploy directly without reviewing backend/AWS_DEPLOYMENT.md for the
required DynamoDB table definitions, IAM permissions, API Gateway routes, and
Cognito User Pool group settings.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict

from auth import (
    AuthError,
    authenticate_request,
    claims_from_apigw_event,
    require_organization,
)
from store import (
    BlanketRunService,
    DomainError,
    DynamoDBAtomicOperations,
    ForbiddenError,
    InsufficientStockError,
    ValidationError,
)


_CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": os.environ.get("ALLOWED_ORIGIN", "*"),
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
}


def _response(status_code: int, body: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": _CORS_HEADERS,
        "body": json.dumps(body),
    }


def _get_table_names() -> Dict[str, str]:
    return {
        "inventory": os.environ.get("INVENTORY_TABLE", "BlanketRunInventory"),
        "requests": os.environ.get("REQUESTS_TABLE", "BlanketRunRequests"),
        "pickups": os.environ.get("PICKUPS_TABLE", "BlanketRunPickups"),
        "donations": os.environ.get("DONATIONS_TABLE", "BlanketRunDonations"),
        "volunteers": os.environ.get("VOLUNTEERS_TABLE", "BlanketRunVolunteers"),
        "history": os.environ.get("HISTORY_TABLE", "BlanketRunRequestHistory"),
        "notifications": os.environ.get("NOTIFICATIONS_TABLE", "BlanketRunNotifications"),
    }


def get_dynamodb_atomic_ops() -> DynamoDBAtomicOperations:
    """Lazily instantiate boto3 DynamoDB transactional adapter inside AWS Lambda."""
    import boto3  # Available in AWS Lambda runtime

    client = boto3.client("dynamodb")
    return DynamoDBAtomicOperations(client, _get_table_names())


def lambda_handler(event: Dict[str, Any], context: Any, service: BlanketRunService | None = None) -> Dict[str, Any]:
    """
    Dispatch API Gateway HTTP API v2 events.
    Pass `service` in unit tests to verify Lambda routing & Cognito claim enforcement locally.
    """
    method = (
        event.get("requestContext", {}).get("http", {}).get("method")
        or event.get("httpMethod")
        or "GET"
    ).upper()
    raw_path = event.get("rawPath") or event.get("path") or "/"
    # Strip stage prefix if present (e.g., /prod/organization/dashboard -> /organization/dashboard)
    stage = event.get("requestContext", {}).get("stage")
    if stage and raw_path.startswith(f"/{stage}/"):
        raw_path = raw_path[len(stage) + 1 :]

    if method == "OPTIONS":
        return _response(200, {"status": "ok"})

    if service is None:
        return _response(
            501,
            {
                "status": "error",
                "message": (
                    "Wire DynamoDB repository loader in AWS Lambda before production deployment. "
                    "See backend/AWS_DEPLOYMENT.md and DynamoDBAtomicOperations in store.py."
                ),
            },
        )

    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    apigw_claims = claims_from_apigw_event(event)

    raw_body = event.get("body") or "{}"
    try:
        body = json.loads(raw_body) if isinstance(raw_body, str) else (raw_body or {})
    except json.JSONDecodeError:
        return _response(400, {"status": "error", "message": "Invalid JSON request body."})

    def auth_org() -> Dict[str, Any]:
        principal = authenticate_request(headers.get("authorization"), apigw_claims=apigw_claims)
        allowed, err = require_organization(principal)
        if not allowed:
            raise ForbiddenError(err or "Organization authorization required.")
        return principal

    def auth_vol() -> Dict[str, Any]:
        principal = authenticate_request(headers.get("authorization"), apigw_claims=apigw_claims)
        if principal.get("role") == "organization":
            raise ForbiddenError("Volunteer authentication required.")
        return principal

    try:
        if method == "POST" and raw_path == "/blanket-run-api":
            rec_type = str(body.get("type") or "").strip().lower()
            if rec_type == "donation":
                return _response(201, {"status": "success", "data": service.create_donation(body)})
            if rec_type == "volunteer":
                return _response(201, {"status": "success", "data": service.register_volunteer(body)})
            if rec_type == "help_request":
                return _response(201, {"status": "success", "data": service.create_help_request(body)})
            raise ValidationError("Invalid submission type.")

        if method == "GET" and raw_path == "/organization/dashboard":
            auth_org()
            return _response(200, {"status": "success", "data": service.get_organization_dashboard()})

        if method == "POST" and raw_path == "/organization/accept-donation":
            auth_org()
            return _response(200, {"status": "success", "data": service.accept_donation(body.get("donationId", ""))})

        if method == "POST" and raw_path == "/organization/reject-donation":
            auth_org()
            return _response(
                200,
                {"status": "success", "data": service.reject_donation(body.get("donationId", ""), body.get("reason", ""))},
            )

        if method == "POST" and raw_path == "/organization/verify-donation":
            auth_org()
            res = service.verify_donation(
                body.get("donationId", ""),
                body.get("quantityReceived"),
                body.get("collectionPointId") or None,
            )
            return _response(200, {"status": "success", "data": res})

        if method == "POST" and raw_path == "/organization/approve-request":
            auth_org()
            res = service.approve_request(
                body.get("requestId", ""),
                collection_point_id=body.get("collectionPointId") or None,
                mapped_essential_type=body.get("essentialType") or None,
            )
            return _response(200, {"status": "success", "data": res})

        if method == "POST" and raw_path == "/organization/reject-request":
            auth_org()
            return _response(
                200,
                {"status": "success", "data": service.reject_request(body.get("requestId", ""), body.get("reason", ""))},
            )

        if method == "POST" and raw_path == "/organization/update-request":
            principal = auth_org()
            res = service.update_request_requirement(
                request_id=body.get("requestId", ""),
                new_quantity=body.get("essentialQuantity"),
                new_location=body.get("location"),
                reason=body.get("reason", ""),
                actor_email=principal.get("email") or "organization",
                expected_version=int(body["expectedVersion"]) if body.get("expectedVersion") is not None else None,
            )
            return _response(200, {"status": "success", "data": res})

        if method == "POST" and raw_path == "/organization/cancel-request":
            principal = auth_org()
            res = service.cancel_request(
                request_id=body.get("requestId", ""),
                reason=body.get("reason", ""),
                actor_email=principal.get("email") or "organization",
                expected_version=int(body["expectedVersion"]) if body.get("expectedVersion") is not None else None,
            )
            return _response(200, {"status": "success", "data": res})

        if method == "POST" and raw_path == "/organization/verify-volunteer":
            principal = auth_org()
            res = service.verify_volunteer(body.get("volunteerId", ""), actor_email=principal.get("email") or "organization")
            return _response(200, {"status": "success", "data": res})

        if method == "POST" and raw_path == "/organization/reject-volunteer":
            principal = auth_org()
            res = service.reject_volunteer(
                body.get("volunteerId", ""),
                reason=body.get("reason", ""),
                actor_email=principal.get("email") or "organization",
            )
            return _response(200, {"status": "success", "data": res})

        if method == "GET" and raw_path == "/volunteer/me":
            return _response(200, {"status": "success", "data": service.get_volunteer_profile(auth_vol())})

        if method == "GET" and raw_path == "/volunteer/approved-requests":
            return _response(
                200,
                {"status": "success", "data": service.list_approved_requests_for_volunteer(auth_vol())},
            )

        if method == "POST" and raw_path == "/volunteer/claim-request":
            res = service.claim_request(
                request_id=body.get("requestId", ""),
                principal=auth_vol(),
                collection_point_id=body.get("collectionPointId") or None,
                expected_version=int(body["expectedVersion"]) if body.get("expectedVersion") is not None else None,
            )
            return _response(200, {"status": "success", "data": res})

        if method == "GET" and raw_path == "/volunteer/my-pickups":
            return _response(200, {"status": "success", "data": service.list_my_pickups(auth_vol())})

        if method == "POST" and raw_path == "/volunteer/start-delivery":
            return _response(200, {"status": "success", "data": service.start_delivery(body.get("pickupId", ""), auth_vol())})

        if method == "POST" and raw_path == "/volunteer/complete-delivery":
            return _response(
                200,
                {"status": "success", "data": service.complete_delivery(body.get("pickupId", ""), auth_vol())},
            )

        if method == "POST" and raw_path == "/volunteer/acknowledge-change":
            return _response(
                200,
                {"status": "success", "data": service.acknowledge_change(body.get("pickupId", ""), auth_vol())},
            )

        return _response(404, {"status": "error", "message": f"Route not found: {method} {raw_path}"})

    except AuthError as exc:
        return _response(exc.status_code, {"status": "error", "message": exc.message})
    except InsufficientStockError as exc:
        return _response(
            exc.status_code,
            {
                "status": "error",
                "code": exc.code,
                "message": exc.message,
                "available": exc.available,
                "requested": exc.requested,
            },
        )
    except DomainError as exc:
        return _response(exc.status_code, {"status": "error", "code": exc.code, "message": exc.message})
    except Exception as exc:
        return _response(500, {"status": "error", "message": f"Internal server error: {exc}"})
