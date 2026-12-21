# Blanket Run — AWS Schema, Cognito & Deployment Guide

This guide documents the AWS changes required to deploy the updated Blanket Run backend logic to production. **No AWS infrastructure was modified automatically from this workspace.**

## 1. Locally Tested vs. Requires AWS Deployment

| Capability | Locally Tested | Requires AWS Deployment |
|---|---|---|
| Public donation, volunteer, help request submission | ✅ Tested via Flask & unit tests | Deploy updated Lambda code behind `/blanket-run-api` |
| Volunteer verification & rejection workflow | ✅ Tested via Flask & unit tests | Add `/organization/verify-volunteer`, `/organization/reject-volunteer`, `/organization/volunteers` routes |
| Volunteer authentication separation (verified only) | ✅ Tested with local HS256 JWT + Cognito claim simulation in `lambda_handler.py` | Configure Cognito User Pool `volunteer` group & API Gateway JWT Authorizer on `/volunteer/*` |
| Collection point inventory tracking | ✅ Tested via Flask & unit tests | Create `BlanketRunInventory` & `BlanketRunCollectionPoints` DynamoDB tables |
| Atomic stock reservation & concurrency | ✅ Multi-threaded barrier race tests + mocked `DynamoDBAtomicOperations` contract test | Wire `DynamoDBAtomicOperations` (`TransactWriteItems`) into live Lambda with IAM permissions |
| Mid-route shelter requirement changes & history | ✅ Tested claimed & in-transit edits, optimistic locking, stock release, notifications | Create history & notifications tables + add API Gateway routes |
| Live AWS Cognito Hosted UI & PKCE redirect | ⚠️ Preserved existing client config verbatim (not executed against live Cognito) | Verify callback URLs include `volunteer-login.html` & `volunteer-dashboard.html` |

---

## 2. DynamoDB Schema Changes

Use `PAY_PER_REQUEST` billing mode. Preserve all existing tables and add/extend the attributes below:

### New Table: `BlanketRunCollectionPoints`
- **PK**: `id` (String, e.g., `cp-central`)
- Attributes: `name`, `location`, `description`, `active` (Bool), `createdAt`

### New Table: `BlanketRunInventory`
- **PK**: `collectionPointId` (String)
- **SK**: `essentialType` (String, canonical lowercase slug: `blankets`, `jackets`, `beds`, `winter-clothing`)
- Attributes: `totalDonated` (N), `available` (N), `reserved` (N), `delivered` (N), `version` (N), `updatedAt` (S)
- **Invariant**: `totalDonated == available + reserved + delivered`, all `>= 0`.

### Extended Existing Table: `BlanketRunDonations`
- **PK**: `id` (String)
- New attributes: `essentialType` (S), `collectionPointId` (S), `collectionPointName` (S), `verifiedQuantity` (N), `version` (N)
- Condition on verify: `status = "accepted"` (prevents double-counting).

### Extended Existing Table: `BlanketRunVolunteers`
- **PK**: `id` (String)
- **Recommended GSI**: `email-index` (PK: `email`) and `cognitoSub-index` (PK: `cognitoSub`)
- New attributes: `status` (`pending` | `verified` | `rejected`), `verificationStatus` (S), `cognitoSub` (S), `verifiedAt` (S), `verifiedBy` (S), `rejectedAt` (S), `rejectionReason` (S), `version` (N)

### Extended Existing Table: `BlanketRunRequests`
- **PK**: `id` (String)
- New attributes: `originalQuantity` (N), `reservedQuantity` (N), `deliveredQuantity` (N), `reservedReleased` (BOOL), `collectionPointId` (S), `collectionPointName` (S), `claimedBy` (S), `claimedByName` (S), `claimedByPhone` (S), `claimedAt` (S), `pickupId` (S), `hasPendingChange` (BOOL), `lastChangedAt` (S), `lastChangeSummary` (S), `changeHistory` (L), `version` (N)

### Extended Existing Table: `BlanketRunPickups`
- **PK**: `pickupId` (String)
- **Recommended GSI**: `volunteerId-index` (PK: `volunteerId`)
- New attributes: `volunteerId` (S), `volunteerEmail` (S), `collectionPointId` (S), `collectionPointName` (S), `essentialType` (S), `reservedQuantity` (N), `deliveredQuantity` (N), `reservedReleased` (BOOL), `hasUnreadChange` (BOOL), `changeAcknowledged` (BOOL), `lastChangedAt` (S), `lastChangeSummary` (S), `changeHistory` (L), `version` (N)

### New Table: `BlanketRunRequestHistory`
- **PK**: `requestId` (String)
- **SK**: `changedAt#id` (String)
- Immutable audit log of every mid-route requirement edit, cancellation, and reassignment.

### New Table: `BlanketRunNotifications`
- **PK**: `recipientKey` (String: `organization` or `volunteer#<volunteerId>`)
- **SK**: `createdAt#id` (String)
- Attributes: `title`, `message`, `severity` (`info` | `warning` | `urgent`), `requestId`, `pickupId`, `read` (BOOL)

---

## 3. AWS Cognito Configuration

1. Keep the existing Cognito User Pool and disable public self-registration for organization accounts (`AllowAdminCreateUserOnly = true` on the Organization pool/app client).
2. Create two Cognito User Pool groups:
   - `organization` — assigned manually by admins only.
   - `volunteer` — assigned by Lambda/admin **only when a volunteer is verified**.
3. Add allowed callback URLs in the App Client:
   - `http://127.0.0.1:5500/frontend/pages/login.html`
   - `http://127.0.0.1:5500/frontend/pages/volunteer-login.html`
4. Add allowed sign-out URLs:
   - `http://127.0.0.1:5500/frontend/index.html`
5. Map `cognito:groups` and `email` in the JWT access/ID tokens. Lambda reads claims strictly from API Gateway's verified JWT authorizer (`event.requestContext.authorizer.jwt.claims`) and **never trusts `volunteerPhone` supplied by the browser**.

---

## 4. API Gateway HTTP API Routes to Add / Update

Protect all `/organization/*` routes with the JWT authorizer (Lambda enforces `organization` group).
Protect all `/volunteer/*` routes with the JWT authorizer (Lambda enforces `volunteer` group + DynamoDB `status == "verified"` check).

| Method | Path | Auth |
|---|---|---|
| `POST` | `/blanket-run-api` | Public (existing) |
| `GET` | `/collection-points` | Public (read-only metadata) |
| `GET` | `/organization/dashboard` | Org JWT (existing, extended response) |
| `POST` | `/organization/accept-donation` | Org JWT (existing) |
| `POST` | `/organization/reject-donation` | Org JWT (existing) |
| `POST` | `/organization/verify-donation` | Org JWT (existing, now accepts `collectionPointId`) |
| `POST` | `/organization/approve-request` | Org JWT (existing, now accepts `collectionPointId`, `essentialType`) |
| `POST` | `/organization/reject-request` | Org JWT (existing) |
| `POST` | `/organization/update-request` | Org JWT (new) |
| `POST` | `/organization/cancel-request` | Org JWT (new) |
| `POST` | `/organization/reassign-pickup` | Org JWT (new) |
| `POST` | `/organization/collection-points` | Org JWT (new) |
| `GET` | `/organization/inventory` | Org JWT (new) |
| `GET` | `/organization/volunteers` | Org JWT (new) |
| `POST` | `/organization/verify-volunteer` | Org JWT (new) |
| `POST` | `/organization/reject-volunteer` | Org JWT (new) |
| `POST` | `/organization/acknowledge-notification` | Org JWT (new) |
| `GET` | `/volunteer/me` | Verified Volunteer JWT (new) |
| `GET` | `/volunteer/approved-requests` | Verified Volunteer JWT (protected!) |
| `POST` | `/volunteer/claim-request` | Verified Volunteer JWT (protected, atomic!) |
| `GET` | `/volunteer/my-pickups` | Verified Volunteer JWT (protected!) |
| `POST` | `/volunteer/start-delivery` | Verified Volunteer JWT (protected!) |
| `POST` | `/volunteer/complete-delivery` | Verified Volunteer JWT (protected, atomic!) |
| `POST` | `/volunteer/acknowledge-change` | Verified Volunteer JWT (new) |

---

## 5. Lambda IAM Permissions

Grant the Lambda execution role least-privilege access to:
- `dynamodb:GetItem`, `dynamodb:PutItem`, `dynamodb:UpdateItem`, `dynamodb:Query`, `dynamodb:Scan`, `dynamodb:TransactWriteItems` on the tables listed above.
- `cognito-idp:AdminCreateUser`, `cognito-idp:AdminAddUserToGroup`, `cognito-idp:AdminDisableUser` (optional, if automating Cognito volunteer provisioning upon verification).

Environment variables:
- `INVENTORY_TABLE`, `REQUESTS_TABLE`, `PICKUPS_TABLE`, `DONATIONS_TABLE`, `VOLUNTEERS_TABLE`, `HISTORY_TABLE`, `NOTIFICATIONS_TABLE`
- `COGNITO_ORG_GROUP=organization`
- `COGNITO_VOLUNTEER_GROUP=volunteer`
- `LOW_STOCK_THRESHOLD=5`
- `ALLOWED_ORIGIN=<your frontend origin>`
