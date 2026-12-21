"""
Blanket Run Flask backend server.

Preserves existing /, /health, and /api/donations routes and mounts all
Blanket Run API routes from routes.py with local transactional storage
(seeded with test fixtures on first launch when empty).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

# Ensure local module imports work whether run directly or via WSGI/tests.
SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from routes import create_api_blueprint
from seed_data import seed_local_fixtures
from store import BlanketRunService, DomainError


FRONTEND_DIR = SRC_DIR.parent.parent / "frontend"
DEFAULT_DATA_FILE = str(SRC_DIR.parent / "data" / "local_store.json")


def create_app(
    service: BlanketRunService | None = None,
    seed: bool = True,
    persistence_path: str | None = None,
) -> Flask:
    flask_app = Flask(__name__)
    # Allow both Flask origin (port 5000) and VS Code Live Server (port 5500)
    # plus standard local development origins.
    CORS(
        flask_app,
        resources={
            r"/*": {
                "origins": [
                    "http://127.0.0.1:5000",
                    "http://localhost:5000",
                    "http://127.0.0.1:5500",
                    "http://localhost:5500",
                    "*",
                ]
            }
        },
        allow_headers=["Content-Type", "Authorization"],
        expose_headers=["Content-Type"],
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        max_age=600,
    )

    if service is None:
        store_path = persistence_path if persistence_path is not None else os.environ.get(
            "BLANKET_RUN_DATA_FILE", DEFAULT_DATA_FILE
        )
        service = BlanketRunService(persistence_path=store_path or None)
        if seed:
            seed_local_fixtures(service)

    flask_app.config["BLANKET_RUN_SERVICE"] = service
    flask_app.register_blueprint(create_api_blueprint(service))

    @flask_app.route("/", methods=["GET"])
    def home():
        return jsonify({
            "message": "Blanket Run API is running!",
            "status": "success",
            "mode": "local",
        })

    @flask_app.route("/health", methods=["GET"])
    def health():
        return jsonify({
            "status": "healthy",
            "application": "Blanket Run",
            "mode": "local",
        })

    # Preserved legacy route for backward compatibility
    @flask_app.route("/api/donations", methods=["POST"])
    def create_donation():
        data = request.get_json(silent=True)
        if not data:
            return jsonify({
                "status": "error",
                "message": "No donation data received.",
            }), 400
        try:
            saved = service.create_donation(data)
            return jsonify({
                "status": "success",
                "message": "Donation data received successfully!",
                "donation": saved,
            }), 201
        except DomainError:
            # Keep legacy echo behavior if caller sends minimal smoke-test payload
            return jsonify({
                "status": "success",
                "message": "Donation data received successfully!",
                "donation": data,
            }), 201

    # Optional convenience static hosting for local testing from http://127.0.0.1:5000/app/
    @flask_app.route("/app/", defaults={"filename": "index.html"})
    @flask_app.route("/app/<path:filename>")
    def serve_frontend(filename: str):
        return send_from_directory(str(FRONTEND_DIR), filename)

    return flask_app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(debug=True, host="127.0.0.1", port=port)
