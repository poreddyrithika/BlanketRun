

from flask import Flask, jsonify, request
from flask_cors import CORS

app = Flask(__name__)

CORS(app)


@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "message": "Blanket Run API is running!",
        "status": "success"
    })


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "healthy",
        "application": "Blanket Run"
    })


# Receive donation form data
@app.route("/api/donations", methods=["POST"])
def create_donation():
    data = request.get_json(silent=True)

    if not data:
        return jsonify({
            "status": "error",
            "message": "No donation data received."
        }), 400

    return jsonify({
        "status": "success",
        "message": "Donation data received successfully!",
        "donation": data
    }), 201


if __name__ == "__main__":
    app.run(debug=True, port=5000)
