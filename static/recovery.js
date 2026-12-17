// Author: Codex
(() => {
  const form = document.getElementById("recovery-form");
  const status = document.getElementById("recovery-status");
  const reset = form.dataset.mode === "reset-password";
  const token = reset ? new URLSearchParams(location.hash.slice(1)).get("token") : null;
  if (reset) {
    history.replaceState(null, "", location.pathname);
    if (!token) {
      status.textContent = "This reset link is invalid or has expired.";
      return;
    }
  }
  form.hidden = false;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(form));
    if (reset && data.password !== data.confirm_password) {
      status.textContent = "Passwords do not match.";
      return;
    }
    if (reset) data.token = token;
    const button = form.querySelector("button");
    button.disabled = true;
    try {
      const response = await fetch("/api/auth/password-reset/" + (reset ? "confirm" : "request"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data),
        cache: "no-store",
      });
      const result = await response.json();
      if (!response.ok) {
        status.textContent = typeof result.detail === "string" ? result.detail : "Please check your details and try again.";
      } else if (reset) {
        location.assign("/auth/login");
      } else {
        status.textContent = result.message;
        form.reset();
      }
    } catch {
      status.textContent = "Couldn’t connect. Please try again.";
    } finally {
      button.disabled = false;
    }
  });
})();
