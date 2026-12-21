# Blanket Run ❄️

### Connecting winter donations with the communities that need them.

Blanket Run is a community-driven winter relief coordination platform that connects donors, volunteers, shelters, and organizations to streamline the collection and distribution of essential winter supplies.

The platform helps organizations track donation submissions, verify physically received items, manage available inventory, and review requests for assistance.

---

## 🌨️ The Problem

During winter, many people lack access to blankets and warm clothing. Although individuals and communities are willing to donate, coordinating donations, tracking available supplies, and connecting them with shelters can be challenging.

Blanket Run aims to bridge this gap through a centralized digital platform.

## 💡 Our Solution

Blanket Run provides a coordinated workflow for winter relief:

- **Donors** can submit donations of blankets, jackets, and other approved winter essentials.
- **Volunteers** can register their availability and indicate whether they can assist with on-site activities or deliveries.
- **Shelters and individuals** can submit requests for essential supplies.
- **Organizations** can securely access a dashboard to review donations, verify received quantities, manage inventory, and approve assistance requests.

### How It Works

1. **Collect:** Donors submit their donation intentions.
2. **Coordinate:** Organizations review incoming donations and requests.
3. **Connect:** Verified inventory and approved requests help coordinate assistance.
4. **Deliver:** Volunteers can contribute to winter relief activities.

**Important:** A submitted donation is not automatically counted as available inventory. Organizations must verify the quantity physically received before it is added to stock.

---

## ✨ Key Features

### Donation Management
- Donation submission form.
- Multiple winter essential categories.
- Quantity, condition, and collection preference.
- Organization verification of received quantities.

### Volunteer Registration
- Volunteer registration.
- On-site and delivery role preferences.
- Availability and preferred service area.

### Help Requests
- Support requests from shelters, organizations, individuals, and families.
- Essential supply selection.
- Organization review and approval.

### Organization Dashboard
- Organization staff authentication.
- Summary statistics for pending donations, available stock, pending requests, and active deliveries.
- Donation verification and inventory updates.
- Shelter request approval.

---

## ☁️ AWS Architecture

Blanket Run uses AWS services to support its backend operations and organization authentication.

| AWS Service | Responsibility |
|---|---|
| Amazon API Gateway | Receives frontend HTTP requests and routes them to backend operations. |
| AWS Lambda | Executes Python backend logic and processes application requests. |
| Amazon DynamoDB | Stores donation, volunteer, help request, inventory, and related records. |
| Amazon Cognito | Provides authentication for organization staff through OAuth 2.0 Authorization Code flow with PKCE. |
| AWS IAM | Controls permissions for backend access to AWS resources. |
| Amazon CloudWatch | Provides Lambda execution logs for monitoring and debugging. |

### Request Flow

```text
                  Blanket Run Frontend
                 (HTML, CSS, JavaScript)
                           |
                           v
                  Amazon API Gateway
                       (HTTP API)
                           |
                           v
                      AWS Lambda
                   (Python Backend)
                           |
                           v
                    Amazon DynamoDB
                   (Application Data)

Organization Authentication:

Organization Staff
        |
        v
Amazon Cognito Hosted UI
        |
        v
OAuth 2.0 + PKCE
        |
        v
JWT Access Token
        |
        v
Protected API Gateway Routes
```

**Security and access control:**
- Amazon Cognito handles organization staff authentication.
- API Gateway JWT authorization protects organization dashboard and management endpoints.
- AWS IAM controls the Lambda execution role's permissions to access DynamoDB.

The frontend currently runs locally during development using Live Server. It is not presented as an AWS-hosted frontend.

---

## 🛠️ Technology Stack

**Frontend**
- HTML5
- CSS3
- JavaScript

**Backend**
- Python
- AWS Lambda

**Cloud Infrastructure**
- Amazon API Gateway
- Amazon DynamoDB
- Amazon Cognito
- AWS IAM
- Amazon CloudWatch

---

## 🚀 Running the Frontend Locally

### Prerequisites
- Git
- Visual Studio Code
- Live Server extension

### 1. Clone the repository

```bash
git clone https://github.com/poreddyrithika/BlanketRun.git
```

### 2. Open the project

```bash
cd BlanketRun
```

Open the folder in Visual Studio Code.

### 3. Start Live Server

Open:

```text
frontend/index.html
```

Right-click and select **Open with Live Server**.

The application will open in your browser.

The frontend is configured to communicate with the deployed AWS API Gateway endpoints.

---

## 🔐 Security Notes

- Organization management endpoints use Cognito-issued JWT tokens.
- AWS credentials, private keys, passwords, and environment secrets must not be committed to the repository.
- Public donation, volunteer, and help request submissions are handled through the configured API.
- The application is a hackathon MVP and should undergo additional security, privacy, and operational testing before production deployment.

---

## 📌 Project Status

### Implemented Workflows

- Donation submission and organization verification.
- Volunteer registration and organization-led verification.
- Help request submission and approval.
- Organization staff authentication and dashboard.
- Collection-point inventory management.
- Volunteer pickup claiming with atomic reservation logic.
- Pickup tracking and delivery status updates.
- Shelter requirement updates and change tracking.
- Role-based access control for organization staff and verified volunteers.

### Development and Deployment Status

The extended application has been implemented and locally tested, with 20 automated backend tests passing.

The existing AWS deployment supports the earlier donation, inventory, shelter request, and volunteer API workflows. Deployment of the newly implemented authentication, inventory coordination, and extended delivery workflows to AWS remains pending.

---

## 👩‍💻 Built For

**Winter Hacks 2026**

Built to make winter relief coordination more organized, transparent, and accessible.

**Project:** Blanket Run

**Repository:** https://github.com/poreddyrithika/BlanketRun
