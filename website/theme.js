"use strict";

(() => {
  const storageKey = "theme";
  const root = document.documentElement;
  const systemDark = window.matchMedia("(prefers-color-scheme: dark)");
  let preference;

  function readPreference() {
    try {
      const saved = localStorage.getItem(storageKey);
      preference = saved === "light" || saved === "dark" ? saved : undefined;
    } catch {
      // Keep any in-memory selection when storage is unavailable.
    }
  }

  function applyTheme() {
    root.dataset.theme = preference ?? (systemDark.matches ? "dark" : "light");
  }

  // Run in the head before the stylesheets and page content are parsed.
  readPreference();
  applyTheme();

  document.addEventListener("DOMContentLoaded", () => {
    const button = document.querySelector(".theme-toggle");
    const icon = button.querySelector("[data-theme-icon]");
    const action = button.querySelector("[data-theme-action]");

    function updateToggle() {
      const offerLight = root.dataset.theme === "dark";
      icon.textContent = offerLight ? "☀" : "☾";
      action.textContent = offerLight ? "Light mode" : "Dark mode";
      button.setAttribute("aria-label", `Switch to ${action.textContent.toLowerCase()}`);
    }

    button.addEventListener("click", () => {
      preference = root.dataset.theme === "dark" ? "light" : "dark";
      applyTheme();
      updateToggle();
      try {
        localStorage.setItem(storageKey, preference);
      } catch {
        // Keep the selected theme for the current page.
      }
    });

    systemDark.addEventListener("change", () => {
      if (preference) return;
      applyTheme();
      updateToggle();
    });

    window.addEventListener("pageshow", (event) => {
      if (!event.persisted) return;
      // Another page may have changed the preference while this one was cached.
      readPreference();
      applyTheme();
      updateToggle();
    });

    applyTheme();
    updateToggle();
    button.hidden = false;
  });
})();
