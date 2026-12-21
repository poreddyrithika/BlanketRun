// =========================================
// MOBILE NAVIGATION
// =========================================

const menuToggle = document.getElementById("menuToggle");
const navLinks = document.getElementById("navLinks");

if (menuToggle && navLinks) {

    menuToggle.addEventListener("click", () => {

        const isOpen = navLinks.classList.toggle("open");

        menuToggle.setAttribute("aria-expanded", isOpen);
        menuToggle.textContent = isOpen ? "✕" : "☰";

    });

    navLinks.querySelectorAll("a").forEach(link => {

        link.addEventListener("click", () => {

            navLinks.classList.remove("open");
            menuToggle.setAttribute("aria-expanded", "false");
            menuToggle.textContent = "☰";

        });

    });

}


// =========================================
// API URL
// =========================================

const API_URL =
    (window.BLANKET_RUN_CONFIG && window.BLANKET_RUN_CONFIG.publicApiUrl) ||
    "https://zfio207ll7.execute-api.eu-north-1.amazonaws.com/prod/blanket-run-api";


// =========================================
// DONATION FORM - AWS SUBMISSION
// =========================================

const donationForm = document.getElementById("donationForm");

if (donationForm) {

    const formMessage = document.getElementById("formMessage");
    const submitButton = donationForm.querySelector('button[type="submit"]');

    const itemType = document.getElementById("itemType");
    const otherItemGroup = document.getElementById("otherItemGroup");
    const otherItemDescription = document.getElementById("otherItemDescription");


    // Conditional Other Essentials field
    function updateOtherItemField() {

        const isOther =
            itemType.value === "Other Approved Winter Essentials";

        otherItemGroup.hidden = !isOther;
        otherItemDescription.required = isOther;

        if (!isOther) {
            otherItemDescription.value = "";
            otherItemDescription.classList.remove("input-error");
            otherItemDescription.removeAttribute("aria-invalid");
        }

    }

    itemType.addEventListener("change", updateOtherItemField);
    updateOtherItemField();


    // Display validation errors
    function showDonationError(field, message) {

        field.classList.add("input-error");
        field.setAttribute("aria-invalid", "true");

        formMessage.className = "form-message error";
        formMessage.textContent = message;

        field.focus();

    }


    // Remove error highlighting when corrected
    donationForm.querySelectorAll("input, select, textarea").forEach(field => {

        field.addEventListener("input", () => {
            field.classList.remove("input-error");
            field.removeAttribute("aria-invalid");
        });

        field.addEventListener("change", () => {
            field.classList.remove("input-error");
            field.removeAttribute("aria-invalid");
        });

    });


    donationForm.addEventListener("submit", async function (event) {

        event.preventDefault();

        formMessage.textContent = "";
        formMessage.className = "form-message";

        donationForm.querySelectorAll(".input-error").forEach(field => {
            field.classList.remove("input-error");
            field.removeAttribute("aria-invalid");
        });


        // Required field validation
        const requiredFields = donationForm.querySelectorAll(
            "input[required], select[required], textarea[required]"
        );

        for (const field of requiredFields) {

            if (field.disabled || field.closest("[hidden]")) {
                continue;
            }

            if (field.type === "checkbox" && !field.checked) {
                showDonationError(
                    field,
                    "Please confirm the information before submitting."
                );
                return;
            }

            if (field.type !== "checkbox" && !field.value.trim()) {
                showDonationError(
                    field,
                    "Please fill in all required fields."
                );
                return;
            }

            if (!field.checkValidity()) {

                let message = "Please enter valid information.";

                if (field.id === "phone") {
                    message = "Please enter a valid 10-digit phone number.";
                } else if (field.id === "quantity") {
                    message = "Please enter a quantity of at least 1.";
                }

                showDonationError(field, message);
                return;
            }

        }


        // Optional email validation
        const email = donationForm.elements["email"];

        if (email.value.trim() && !email.checkValidity()) {
            showDonationError(email, "Please enter a valid email address.");
            return;
        }


        // Prepare donation data
        const donationData = {

            type: "donation",

            donorName: donationForm.elements["donorName"].value.trim(),

            phone: donationForm.elements["phone"].value.trim(),

            email: email.value.trim(),

            itemType: itemType.value,

            otherItemDescription:
                itemType.value === "Other Approved Winter Essentials"
                    ? otherItemDescription.value.trim()
                    : "",

            quantity: Number(donationForm.elements["quantity"].value),

            condition: donationForm.elements["condition"].value,

            location: donationForm.elements["location"].value.trim(),

            collection: donationForm.elements["collection"].value,

            message: donationForm.elements["message"].value.trim()

        };


        try {

            submitButton.disabled = true;
            submitButton.textContent = "Submitting...";

            formMessage.textContent =
                "Please wait while we submit your donation.";


            const response = await fetch(API_URL, {

                method: "POST",

                headers: {
                    "Content-Type": "application/json"
                },

                body: JSON.stringify(donationData)

            });


            const result = await response.json();

            if (!response.ok || result.status !== "success") {
                throw new Error(result.message || "Submission failed.");
            }


            donationForm.reset();
            updateOtherItemField();

            formMessage.className = "form-message success";

            formMessage.textContent =
                "Thank you! Your donation intention has been submitted successfully. Our organization will contact you about the next steps.";

            console.log("Donation saved:", result.data);

        }

        catch (error) {

            formMessage.className = "form-message error";

            formMessage.textContent =
                error.message === "Failed to fetch"
                    ? "Unable to connect to the server. Please try again."
                    : "Submission failed. Please try again.";

            console.error("Donation submission error:", error);

        }

        finally {

            submitButton.disabled = false;
            submitButton.textContent = "Submit Donation Intention →";

        }

    });

}



// =========================================
// VOLUNTEER FORM - AWS SUBMISSION
// =========================================

const volunteerForm = document.getElementById("volunteerForm");

if (volunteerForm) {

    const status = document.getElementById("volunteerMessageStatus");

    const submitButton = volunteerForm.querySelector(
        'button[type="submit"]'
    );


    volunteerForm.addEventListener("submit", async function (event) {

        event.preventDefault();

        status.textContent = "";
        status.className = "form-message";


        // Validate required fields
        if (!volunteerForm.checkValidity()) {

            volunteerForm.reportValidity();
            return;

        }


        // Prepare volunteer data
        const volunteerData = {

            type: "volunteer",

            volunteerName:
                document.getElementById("volunteerName").value.trim(),

            phone:
                document.getElementById("volunteerPhone").value.trim(),

            email:
                document.getElementById("volunteerEmail").value.trim(),

            volunteerType:
                document.getElementById("volunteerType").value,

            location:
                document.getElementById("volunteerLocation").value.trim(),

            availability:
                document.getElementById("volunteerAvailability").value,

            message:
                document.getElementById("volunteerMessage").value.trim(),

            consent:
                document.getElementById("volunteerConsent").checked

        };


        try {

            submitButton.disabled = true;
            submitButton.textContent = "Registering...";

            status.textContent =
                "Please wait while we submit your registration.";


            const response = await fetch(API_URL, {

                method: "POST",

                headers: {
                    "Content-Type": "application/json"
                },

                body: JSON.stringify(volunteerData)

            });


            const result = await response.json();

            if (!response.ok || result.status !== "success") {
                throw new Error(result.message || "Registration failed.");
            }


            volunteerForm.reset();

            status.className = "form-message success";
            status.replaceChildren();

            const heading = document.createElement("strong");
            heading.textContent = "Thank you for registering as a volunteer!";
            status.appendChild(heading);

            const body = document.createElement("p");
            body.style.marginTop = "8px";
            body.textContent =
                "Please kindly check your mail to check the status of your volunteering role. Please wait for 2–3 working days. If you haven't received an update yet, contact us at:";
            status.appendChild(body);

            const contactList = document.createElement("div");
            contactList.style.marginTop = "10px";
            contactList.style.lineHeight = "1.8";

            const phoneLine = document.createElement("div");
            phoneLine.appendChild(document.createTextNode("Call us: "));
            const phoneLink = document.createElement("a");
            phoneLink.href = "tel:+91XXXXXXXXXX";
            phoneLink.textContent = "+91 XXXXX XXXXX";
            phoneLink.style.fontWeight = "700";
            phoneLink.style.textDecoration = "underline";
            phoneLine.appendChild(phoneLink);

            const emailLine = document.createElement("div");
            emailLine.appendChild(document.createTextNode("Email: "));
            const emailLink = document.createElement("a");
            emailLink.href = "mailto:blanketrun@gmail.com";
            emailLink.textContent = "blanketrun@gmail.com";
            emailLink.style.fontWeight = "700";
            emailLink.style.textDecoration = "underline";
            emailLine.appendChild(emailLink);

            const locationLine = document.createElement("div");
            locationLine.textContent = "Location: Organization location, City, State";

            contactList.append(phoneLine, emailLine, locationLine);
            status.appendChild(contactList);

            console.log("Volunteer registration saved:", result.data);

        }

        catch (error) {

            status.className = "form-message error";

            status.textContent =
                error.message === "Failed to fetch"
                    ? "Unable to connect to the server. Please try again."
                    : "Registration failed. Please try again.";

            console.error("Volunteer registration error:", error);

        }

        finally {

            submitButton.disabled = false;
            submitButton.textContent = "Register as a volunteer →";

        }

    });

}



// =========================================
// REQUEST HELP - CONDITIONAL FIELDS
// =========================================

const requesterType = document.getElementById("requesterType");
const shelterNameGroup = document.getElementById("shelterNameGroup");
const shelterNameInput = document.getElementById("shelterName");

const essentialType = document.getElementById("essentialType");
const multipleEssentialsGroup =
    document.getElementById("multipleEssentialsGroup");

const multipleEssentialsInput =
    document.getElementById("multipleEssentials");


// Conditional shelter name field
function updateShelterField() {

    if (!requesterType || !shelterNameGroup || !shelterNameInput) {
        return;
    }

    const isShelter = requesterType.value === "shelter";

    shelterNameGroup.hidden = !isShelter;
    shelterNameInput.disabled = !isShelter;
    shelterNameInput.required = isShelter;

    if (!isShelter) {
        shelterNameInput.value = "";
    }

}


// Conditional Multiple Essentials field
function updateMultipleEssentialsField() {

    if (!essentialType || !multipleEssentialsGroup || !multipleEssentialsInput) {
        return;
    }

    const isMultiple = essentialType.value === "multiple";

    multipleEssentialsGroup.hidden = !isMultiple;
    multipleEssentialsInput.required = isMultiple;

    if (!isMultiple) {
        multipleEssentialsInput.value = "";
        multipleEssentialsInput.classList.remove("input-error");
        multipleEssentialsInput.removeAttribute("aria-invalid");
    }

}


// Attach conditional field listeners
if (requesterType) {
    requesterType.addEventListener("change", updateShelterField);
    updateShelterField();
}

if (essentialType) {
    essentialType.addEventListener("change", updateMultipleEssentialsField);
    updateMultipleEssentialsField();
}



// =========================================
// REQUEST HELP FORM - AWS SUBMISSION
// =========================================

const helpRequestForm = document.getElementById("helpRequestForm");

if (helpRequestForm) {

    const status = document.getElementById("helpRequestStatus");

    const submitButton = helpRequestForm.querySelector(
        'button[type="submit"]'
    );


    helpRequestForm.addEventListener("submit", async function (event) {

        event.preventDefault();

        status.textContent = "";
        status.className = "form-message";


        // Validate required fields
        if (!helpRequestForm.checkValidity()) {

            helpRequestForm.reportValidity();
            return;

        }


        // Validate optional email
        const email = document.getElementById("requestEmail");

        if (email.value.trim() && !email.checkValidity()) {

            email.focus();

            status.className = "form-message error";
            status.textContent = "Please enter a valid email address.";

            return;

        }


        // Prepare help request data
        const helpRequestData = {

            type: "help_request",

            requesterType: requesterType.value,

            requesterName:
                document.getElementById("requesterName").value.trim(),

            shelterName:
                requesterType.value === "shelter"
                    ? shelterNameInput.value.trim()
                    : "",

            phone:
                document.getElementById("requestPhone").value.trim(),

            email:
                email.value.trim(),

            location:
                document.getElementById("requestLocation").value.trim(),

            peopleCount:
                Number(document.getElementById("peopleCount").value),

            essentialType:
                essentialType.value,

            multipleEssentials:
                essentialType.value === "multiple"
                    ? multipleEssentialsInput.value.trim()
                    : "",

            essentialQuantity:
                Number(document.getElementById("essentialQuantity").value),

            reason:
                document.getElementById("requestReason").value.trim(),

            consent:
                document.getElementById("requestConsent").checked

        };


        try {

            submitButton.disabled = true;
            submitButton.textContent = "Submitting...";

            status.textContent =
                "Please wait while we submit your help request.";


            const response = await fetch(API_URL, {

                method: "POST",

                headers: {
                    "Content-Type": "application/json"
                },

                body: JSON.stringify(helpRequestData)

            });


            const result = await response.json();

            if (!response.ok || result.status !== "success") {

                throw new Error(
                    result.message || "Request submission failed."
                );

            }


            // Successful submission
            helpRequestForm.reset();

            updateShelterField();
            updateMultipleEssentialsField();

            status.className = "form-message success";

            status.textContent =
                "Your help request has been submitted successfully. Our organization will review your request and contact you.";

            console.log("Help request saved:", result.data);

        }

        catch (error) {

            status.className = "form-message error";

            status.textContent =
                error.message === "Failed to fetch"
                    ? "Unable to connect to the server. Please try again."
                    : "Request submission failed. Please try again.";

            console.error("Help request submission error:", error);

        }

        finally {

            submitButton.disabled = false;
            submitButton.textContent = "Submit Help Request →";

        }

    });

}