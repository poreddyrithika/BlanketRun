// =========================================
// BLANKET RUN - ENVIRONMENT & SESSION CONFIG
// =========================================
// Supports seamless switching between:
// - "local": Local Flask transactional backend (http://127.0.0.1:5000)
//            Works when opened via Flask (http://127.0.0.1:5000/app/...)
//            OR via VS Code Live Server (http://127.0.0.1:5500/frontend/...).
// - "aws":   Existing deployed AWS API Gateway + Cognito Hosted UI.
//
// Override anytime via URL query (?mode=local or ?mode=aws) or localStorage.

(function () {
    const AWS_API_BASE_URL =
        "https://zfio207ll7.execute-api.eu-north-1.amazonaws.com/prod";
    const LOCAL_API_BASE_URL = "http://127.0.0.1:5000";

    const COGNITO_DOMAIN =
        "https://eu-north-1qitd9o8ko.auth.eu-north-1.amazoncognito.com";
    const COGNITO_CLIENT_ID = "1ni8g4loo1808m34hgiv736ld";

    const STORAGE_KEYS = {
        mode: "blanket_run_mode",
        orgAccessToken: "cognito_access_token",
        orgIdToken: "cognito_id_token",
        orgAuthMode: "blanket_run_auth_mode",
        volAccessToken: "volunteer_access_token",
        volProfile: "volunteer_profile",
        volAuthMode: "blanket_run_vol_auth_mode",
    };

    const params = new URLSearchParams(window.location.search);
    const requestedMode = (params.get("mode") || "").toLowerCase();

    if (requestedMode === "local" || requestedMode === "aws") {
        localStorage.setItem(STORAGE_KEYS.mode, requestedMode);
    }

    const host = window.location.hostname;
    const port = window.location.port;
    const isLocalHost =
        host === "127.0.0.1" || host === "localhost" || host === "";
    const isLiveServer = isLocalHost && port === "5500";
    const isFlaskOrigin = isLocalHost && port === "5000";

    const storedMode = localStorage.getItem(STORAGE_KEYS.mode);

    // Default to local Flask backend whenever opened locally (port 5000 or 5500),
    // unless the user explicitly selected AWS mode.
    const mode =
        requestedMode === "aws" || requestedMode === "local"
            ? requestedMode
            : storedMode === "aws" || storedMode === "local"
              ? storedMode
              : isLocalHost
                ? "local"
                : "aws";

    const apiBaseUrl =
        mode === "local" ? LOCAL_API_BASE_URL : AWS_API_BASE_URL;

    function decodeJwtSegment(segment) {
        if (!segment) return null;
        try {
            const base64 = segment.replace(/-/g, "+").replace(/_/g, "/");
            const padded = base64 + "=".repeat((4 - (base64.length % 4)) % 4);
            return JSON.parse(atob(padded));
        } catch (_) {
            return null;
        }
    }

    function getTokenHeader(token) {
        if (typeof token !== "string" || token.split(".").length !== 3) {
            return null;
        }
        return decodeJwtSegment(token.split(".")[0]);
    }

    function getTokenPayload(token) {
        if (typeof token !== "string" || token.split(".").length !== 3) {
            return null;
        }
        return decodeJwtSegment(token.split(".")[1]);
    }

    function isTokenValid(token) {
        const payload = getTokenPayload(token);
        if (!payload || typeof payload.exp !== "number") return false;
        return payload.exp > Math.floor(Date.now() / 1000);
    }

    function resolveTokenRole(token) {
        const payload = getTokenPayload(token);
        if (!payload) return "";

        const explicit = String(payload.role || "").trim().toLowerCase();
        if (explicit === "organization" || explicit === "volunteer") {
            return explicit;
        }

        const groupsRaw = payload["cognito:groups"];
        const groups = Array.isArray(groupsRaw)
            ? groupsRaw.map((g) => String(g).trim().toLowerCase())
            : typeof groupsRaw === "string"
              ? groupsRaw
                    .replace(/[\[\]'"]/g, "")
                    .split(",")
                    .map((g) => g.trim().toLowerCase())
                    .filter(Boolean)
              : [];

        if (
            groups.includes("organization") ||
            groups.includes("organizations") ||
            groups.includes("admin")
        ) {
            return "organization";
        }
        if (groups.includes("volunteer") || groups.includes("volunteers")) {
            return "volunteer";
        }

        // Backward compatibility for the existing AWS Cognito organization pool
        if (
            typeof payload.iss === "string" &&
            payload.iss.startsWith("https://cognito-idp.")
        ) {
            return "organization";
        }

        return "";
    }

    function detectTokenAuthMode(token) {
        const header = getTokenHeader(token);
        if (!header) return "";
        const alg = String(header.alg || "").toUpperCase();
        if (alg === "HS256") return "local";
        if (alg === "RS256") return "aws";
        return "";
    }

    function isTokenCompatibleWithMode(token, expectedMode) {
        const detected = detectTokenAuthMode(token);
        if (!detected) return false;
        return detected === (expectedMode || mode);
    }

    // -- Organization Session Helpers (strictly isolated from volunteer keys) --

    function saveOrgSession(accessToken, idToken, authMode) {
        sessionStorage.setItem(STORAGE_KEYS.orgAccessToken, accessToken || "");
        sessionStorage.setItem(
            STORAGE_KEYS.orgIdToken,
            idToken || accessToken || ""
        );
        sessionStorage.setItem(
            STORAGE_KEYS.orgAuthMode,
            authMode || detectTokenAuthMode(accessToken) || mode
        );
    }

    function clearOrgSession() {
        sessionStorage.removeItem(STORAGE_KEYS.orgAccessToken);
        sessionStorage.removeItem(STORAGE_KEYS.orgIdToken);
        sessionStorage.removeItem(STORAGE_KEYS.orgAuthMode);
    }

    function getOrgSession() {
        const accessToken = sessionStorage.getItem(STORAGE_KEYS.orgAccessToken);
        const idToken = sessionStorage.getItem(STORAGE_KEYS.orgIdToken);
        const authMode = sessionStorage.getItem(STORAGE_KEYS.orgAuthMode);

        if (!accessToken || !idToken) {
            return { valid: false, reason: "missing" };
        }
        if (!isTokenValid(accessToken) || !isTokenValid(idToken)) {
            return { valid: false, reason: "expired" };
        }
        if (!isTokenCompatibleWithMode(accessToken, mode)) {
            return {
                valid: false,
                reason: "mode_mismatch",
                tokenMode: detectTokenAuthMode(accessToken),
                appMode: mode,
            };
        }
        if (authMode && authMode !== mode) {
            return {
                valid: false,
                reason: "mode_mismatch",
                tokenMode: authMode,
                appMode: mode,
            };
        }
        const role = resolveTokenRole(accessToken);
        if (role !== "organization") {
            return { valid: false, reason: "wrong_role", role };
        }

        return {
            valid: true,
            accessToken,
            idToken,
            authMode: authMode || mode,
            role,
            payload: getTokenPayload(accessToken),
        };
    }

    // -- Volunteer Session Helpers (strictly isolated from organization keys) --

    function saveVolunteerSession(accessToken, profile, authMode) {
        sessionStorage.setItem(STORAGE_KEYS.volAccessToken, accessToken || "");
        if (profile !== undefined) {
            sessionStorage.setItem(
                STORAGE_KEYS.volProfile,
                JSON.stringify(profile)
            );
        }
        sessionStorage.setItem(
            STORAGE_KEYS.volAuthMode,
            authMode || detectTokenAuthMode(accessToken) || mode
        );
    }

    function clearVolunteerSession() {
        sessionStorage.removeItem(STORAGE_KEYS.volAccessToken);
        sessionStorage.removeItem(STORAGE_KEYS.volProfile);
        sessionStorage.removeItem(STORAGE_KEYS.volAuthMode);
    }

    function getVolunteerSession() {
        const accessToken = sessionStorage.getItem(STORAGE_KEYS.volAccessToken);
        const authMode = sessionStorage.getItem(STORAGE_KEYS.volAuthMode);

        if (!accessToken) {
            return { valid: false, reason: "missing" };
        }
        if (!isTokenValid(accessToken)) {
            return { valid: false, reason: "expired" };
        }
        if (!isTokenCompatibleWithMode(accessToken, mode)) {
            return {
                valid: false,
                reason: "mode_mismatch",
                tokenMode: detectTokenAuthMode(accessToken),
                appMode: mode,
            };
        }
        if (authMode && authMode !== mode) {
            return {
                valid: false,
                reason: "mode_mismatch",
                tokenMode: authMode,
                appMode: mode,
            };
        }
        const role = resolveTokenRole(accessToken);
        if (role !== "volunteer") {
            return { valid: false, reason: "wrong_role", role };
        }

        let profile = null;
        try {
            profile = JSON.parse(
                sessionStorage.getItem(STORAGE_KEYS.volProfile) || "null"
            );
        } catch (_) {
            profile = null;
        }

        return {
            valid: true,
            accessToken,
            authMode: authMode || mode,
            role,
            profile,
            payload: getTokenPayload(accessToken),
        };
    }

    function isConnectionError(error) {
        if (!error) return false;
        const msg = String(error.message || error).toLowerCase();
        return (
            error.name === "TypeError" ||
            msg.includes("failed to fetch") ||
            msg.includes("networkerror") ||
            msg.includes("network request failed") ||
            msg.includes("load failed") ||
            msg.includes("connection refused")
        );
    }

    function getDefaultRedirectUri() {
        return window.location.origin + window.location.pathname;
    }

    function getDefaultSignoutUri() {
        try {
            return new URL("../index.html", window.location.href).href;
        } catch (_) {
            return `${window.location.origin}/frontend/index.html`;
        }
    }

    window.BLANKET_RUN_CONFIG = {
        mode,
        isLocalHost,
        isLiveServer,
        isFlaskOrigin,
        apiBaseUrl,
        awsApiBaseUrl: AWS_API_BASE_URL,
        localApiBaseUrl: LOCAL_API_BASE_URL,
        publicApiUrl: `${apiBaseUrl}/blanket-run-api`,
        cognitoDomain: COGNITO_DOMAIN,
        cognitoClientId: COGNITO_CLIENT_ID,
        storageKeys: STORAGE_KEYS,
        setMode(nextMode) {
            if (nextMode !== "local" && nextMode !== "aws") return;
            localStorage.setItem(STORAGE_KEYS.mode, nextMode);
            clearOrgSession();
            clearVolunteerSession();
            const url = new URL(window.location.href);
            url.searchParams.set("mode", nextMode);
            window.location.replace(url.toString());
        },
        getTokenHeader,
        getTokenPayload,
        isTokenValid,
        resolveTokenRole,
        detectTokenAuthMode,
        isTokenCompatibleWithMode,
        saveOrgSession,
        clearOrgSession,
        getOrgSession,
        saveVolunteerSession,
        clearVolunteerSession,
        getVolunteerSession,
        isConnectionError,
        getDefaultRedirectUri,
        getDefaultSignoutUri,
    };
})();
