/* Colour theme (system / light / dark) applied before first paint so a dark
   page never flashes white, plus the top-bar theme toggle and user menu close. */
(() => {
  const KEY = "lcf.theme";
  const DARK_MQ = window.matchMedia("(prefers-color-scheme: dark)");
  const root = document.documentElement;

  const saved = () => {
    try {
      const v = localStorage.getItem(KEY);
      return v === "light" || v === "dark" ? v : "system";
    } catch {
      return "system";
    }
  };

  const resolve = (choice) =>
    choice === "system" ? (DARK_MQ.matches ? "dark" : "light") : choice;

  const hint = (choice) => {
    if (choice === "light") return "Light theme · click for dark";
    if (choice === "dark") return "Dark theme · click for system";
    return `System theme (${DARK_MQ.matches ? "dark" : "light"} now) · click for light`;
  };

  const apply = (choice) => {
    root.dataset.themeChoice = choice;
    root.dataset.theme = resolve(choice);
    const btn = document.getElementById("theme-toggle");
    if (btn) {
      const text = hint(choice);
      btn.title = text;
      btn.setAttribute("aria-label", text);
    }
  };

  // Run immediately in <head>, before first paint.
  apply(saved());

  DARK_MQ.addEventListener("change", () => {
    if (saved() === "system") apply("system");
  });

  document.addEventListener("DOMContentLoaded", () => {
    apply(saved());
    const btn = document.getElementById("theme-toggle");
    if (btn) {
      btn.addEventListener("click", () => {
        const cur = saved();
        const next = cur === "system" ? "light" : cur === "light" ? "dark" : "system";
        try {
          if (next === "system") localStorage.removeItem(KEY);
          else localStorage.setItem(KEY, next);
        } catch {
          // Storage unavailable; applies for this page load only.
        }
        apply(next);
      });
    }

    // Close the user initials popover on outside click or Escape.
    document.addEventListener("click", (e) => {
      document.querySelectorAll("details.user-menu[open]").forEach((menu) => {
        if (!menu.contains(e.target)) menu.removeAttribute("open");
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        document.querySelectorAll("details.user-menu[open]").forEach((menu) => {
          menu.removeAttribute("open");
        });
      }
    });
  });
})();
