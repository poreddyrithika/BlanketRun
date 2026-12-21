"""
Local development seed fixtures for Blanket Run.

ONLY loaded when running locally with an empty store so that developers and
reviewers can immediately test every workflow end-to-end without live AWS access.
Never replaces live DynamoDB records in AWS Lambda.
"""

from __future__ import annotations

import os
from auth import hash_password
from store import BlanketRunService, DEFAULT_COLLECTION_POINT_ID


def seed_local_fixtures(service: BlanketRunService) -> None:
    """Populate realistic winter-relief sample data if the store is empty."""
    if service.collection_points:
        return

    service._suspend_save = True
    try:
        _populate_fixtures(service)
    finally:
        service._suspend_save = False
    service._save_to_disk()


def _populate_fixtures(service: BlanketRunService) -> None:

    # Local dev organization account (never self-registered publicly)
    org_email = os.environ.get("LOCAL_ORG_EMAIL", "admin@blanketrun.local")
    org_password = os.environ.get("LOCAL_ORG_PASSWORD", "OrgAdmin@2026")
    service.add_organization_user(org_email, org_password, name="Organization Admin")

    # 1. Collection Points
    service.create_collection_point(
        name="Central Relief Hub",
        location="MG Road, Sector 4",
        cp_id=DEFAULT_COLLECTION_POINT_ID,
        description="Primary city drop-off and dispatch warehouse.",
    )
    service.create_collection_point(
        name="Northside Community Center",
        location="Indiranagar, 12th Main",
        cp_id="cp-north",
        description="Northern district blanket & jacket collection point.",
    )
    service.create_collection_point(
        name="East Shelter Depot",
        location="Whitefield Main Road",
        cp_id="cp-east",
        description="Emergency beds and winter clothing depot.",
    )

    # 2. Donations (showing verified, accepted, and pending — only verified count as stock!)
    d1 = service.create_donation({
        "donorName": "Ananya Sharma",
        "phone": "9876543201",
        "email": "ananya@example.com",
        "itemType": "Blankets",
        "quantity": 20,
        "condition": "New",
        "location": "MG Road",
        "collection": "Drop-off",
        "collectionPointId": DEFAULT_COLLECTION_POINT_ID,
    })
    service.accept_donation(d1["id"])
    service.verify_donation(d1["id"], 20, DEFAULT_COLLECTION_POINT_ID)

    d2 = service.create_donation({
        "donorName": "Rohan Verma",
        "phone": "9876543202",
        "email": "rohan@example.com",
        "itemType": "Jackets",
        "quantity": 12,
        "condition": "Gently Used",
        "location": "Indiranagar",
        "collection": "Drop-off",
        "collectionPointId": "cp-north",
    })
    service.accept_donation(d2["id"])
    service.verify_donation(d2["id"], 12, "cp-north")

    d3 = service.create_donation({
        "donorName": "Kavya Nair",
        "phone": "9876543203",
        "email": "kavya@example.com",
        "itemType": "Beds",
        "quantity": 4,
        "condition": "New",
        "location": "Whitefield",
        "collection": "Pickup",
        "collectionPointId": "cp-east",
    })
    service.accept_donation(d3["id"])
    service.verify_donation(d3["id"], 4, "cp-east")

    # Accepted but NOT yet verified (must NOT appear in available inventory)
    d4 = service.create_donation({
        "donorName": "Vikram Patel",
        "phone": "9876543204",
        "email": "vikram@example.com",
        "itemType": "Blankets",
        "quantity": 15,
        "condition": "New",
        "location": "Indiranagar",
        "collection": "Drop-off",
        "collectionPointId": "cp-north",
    })
    service.accept_donation(d4["id"])

    # Pending donation (must NOT appear in available inventory)
    service.create_donation({
        "donorName": "Meera Iyer",
        "phone": "9876543205",
        "email": "meera@example.com",
        "itemType": "Winter Clothing",
        "quantity": 25,
        "condition": "Gently Used",
        "location": "Koramangala",
        "collection": "Pickup",
    })

    # 3. Volunteers (1 verified with password, 1 pending verification)
    v1 = service.register_volunteer({
        "volunteerName": "Arjun Mehta",
        "phone": "9876500001",
        "email": "volunteer@blanketrun.local",
        "volunteerType": "delivery",
        "location": "Central & North City",
        "availability": "flexible",
        "message": "Have a car available for evening deliveries.",
        "consent": True,
    })
    service.verify_volunteer(v1["id"], actor_email=org_email)
    # Set predictable local fixture password
    service.volunteers[v1["id"]]["passwordHash"] = hash_password(
        os.environ.get("LOCAL_VOLUNTEER_PASSWORD", "Volunteer@2026")
    )
    service.volunteers[v1["id"]]["verificationCodeHash"] = None

    service.register_volunteer({
        "volunteerName": "Priya Reddy",
        "phone": "9876500002",
        "email": "priya.pending@blanketrun.local",
        "volunteerType": "both",
        "location": "East City",
        "availability": "weekends",
        "message": "Happy to help sort or deliver blankets.",
        "consent": True,
    })

    # 4. Shelter Requests (2 approved competing for Central Hub's 20 blankets, 1 pending)
    r1 = service.create_help_request({
        "requesterType": "shelter",
        "requesterName": "Suresh Rao",
        "shelterName": "Hope Night Shelter",
        "phone": "9123456701",
        "email": "hope@shelter.org",
        "location": "Shivajinagar, Block B",
        "peopleCount": 15,
        "essentialType": "blankets",
        "essentialQuantity": 15,
        "reason": "Cold wave forecast tonight.",
        "consent": True,
    })
    service.approve_request(r1["id"], collection_point_id=DEFAULT_COLLECTION_POINT_ID)

    r2 = service.create_help_request({
        "requesterType": "shelter",
        "requesterName": "Lakshmi Menon",
        "shelterName": "Warmth Haven Shelter",
        "phone": "9123456702",
        "email": "warmth@shelter.org",
        "location": "Hebbal Ring Road",
        "peopleCount": 10,
        "essentialType": "blankets",
        "essentialQuantity": 10,
        "reason": "New arrivals this evening.",
        "consent": True,
    })
    service.approve_request(r2["id"], collection_point_id=DEFAULT_COLLECTION_POINT_ID)

    service.create_help_request({
        "requesterType": "shelter",
        "requesterName": "David George",
        "shelterName": "Grace Community Home",
        "phone": "9123456703",
        "email": "grace@shelter.org",
        "location": "Whitefield Extension",
        "peopleCount": 6,
        "essentialType": "jackets",
        "essentialQuantity": 6,
        "reason": "Winter jackets needed for residents.",
        "consent": True,
    })
