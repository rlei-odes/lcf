/* Authentication admin helpers: live OIDC redirect URI preview, clipboard copy,
   and interactive OIDC test popup handoff. */

(() => {
  const form = document.getElementById("auth-form");
  if (!form) return;

  // Keep the test-login pane in sync with the chosen method radio.
  const workspace = form.closest(".auth-workspace");
  const syncMethod = () => {
    const checked = form.querySelector('input[name="method"]:checked');
    if (workspace && checked) {
      workspace.dataset.method = checked.value;
    }
  };
  form.addEventListener("change", (e) => {
    if (e.target && e.target.name === "method") syncMethod();
  });
  syncMethod();

  // Live Redirect URI preview as Public URL is typed.
  const pubInput = form.querySelector("[data-redirect-source]");
  const preview = document.getElementById("oidc-redirect-preview");
  if (pubInput && preview) {
    const updatePreview = () => {
      const base = (pubInput.value.trim() || pubInput.placeholder || "").replace(/\/+$/, "");
      preview.textContent = `${base}/auth/oidc/callback`;
    };
    pubInput.addEventListener("input", updatePreview);
    updatePreview();
  }

  // Copy Redirect URI button.
  const copyBtn = form.querySelector("[data-copy-redirect]");
  if (copyBtn && preview) {
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(preview.textContent || "");
        const prev = copyBtn.textContent;
        copyBtn.textContent = "copied";
        setTimeout(() => { copyBtn.textContent = prev; }, 1600);
      } catch {
        // Clipboard API unavailable on non-HTTPS origins; ignore quietly.
      }
    });
  }

  // Interactive OIDC test sign-in popup.
  const oidcBtn = document.querySelector("[data-oidc-test-btn]");
  const oidcStatus = document.getElementById("oidc-test-status");
  const testOut = document.getElementById("out-auth-login-test");

  if (oidcBtn) {
    oidcBtn.addEventListener("click", async () => {
      oidcBtn.disabled = true;
      if (oidcStatus) oidcStatus.textContent = "Starting OIDC test…";
      try {
        const res = await fetch("/admin/auth/test-oidc", {
          method: "POST",
          body: new FormData(form),
        });
        const data = await res.json();
        if (!res.ok || !data.url) {
          if (testOut) {
            testOut.innerHTML =
              '<div class="auth-banner fail"><span class="mark">✗</span><div>' +
              "<strong>Could not start OIDC test</strong><div></div></div></div>";
            testOut.querySelector(".auth-banner div div").textContent =
              data.error || `HTTP ${res.status}`;
          }
          if (oidcStatus) oidcStatus.textContent = "";
          return;
        }
        window.open(data.url, "lcf-oidc-test", "width=540,height=720");
        if (oidcStatus) oidcStatus.textContent = "Complete sign-in in the popup window…";
      } catch (err) {
        if (oidcStatus) oidcStatus.textContent = String(err);
      } finally {
        oidcBtn.disabled = false;
      }
    });
  }

  // Receive test result from the OIDC popup window and load the rendered step list.
  window.addEventListener("message", async (e) => {
    if (e.origin !== window.location.origin || !e.data || typeof e.data.lcfOidcTest !== "string") {
      return;
    }
    const state = encodeURIComponent(e.data.lcfOidcTest);
    try {
      const res = await fetch(`/admin/auth/oidc-test/${state}`);
      if (res.ok && testOut) {
        testOut.innerHTML = await res.text();
        if (oidcStatus) oidcStatus.textContent = "";
      }
    } catch {
      // Popup itself already shows the full result.
    }
  });
})();
