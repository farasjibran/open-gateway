/* Console behaviour: theme persistence, pool health indicator, dialog plumbing.
   Everything here is enhancement only; every control also works without JS. */
(function () {
  "use strict";

  var ROOT = document.documentElement;

  function currentTheme() {
    return ROOT.getAttribute("data-theme") === "dark" ? "dark" : "light";
  }

  function syncToggle() {
    var dark = currentTheme() === "dark";
    document.querySelectorAll("[data-theme-toggle]").forEach(function (button) {
      button.setAttribute("aria-pressed", dark ? "true" : "false");
      button.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
      var label = button.querySelector("[data-theme-label]");
      if (label) {
        label.textContent = dark ? "Light" : "Dark";
      }
    });
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-theme-toggle]");
    if (!button) return;
    var next = currentTheme() === "dark" ? "light" : "dark";
    if (next === "dark") {
      ROOT.setAttribute("data-theme", "dark");
    } else {
      ROOT.removeAttribute("data-theme");
    }
    try {
      localStorage.setItem("og-theme", next);
    } catch (error) {
      /* persistence is a nicety, the toggle still works */
    }
    syncToggle();
  });

  document.addEventListener("DOMContentLoaded", syncToggle);

  /* Pool health: the header dot reports whether any account is configured. */
  function paintHealth() {
    var holder = document.querySelector("[data-health-url]");
    if (!holder) return;
    fetch(holder.getAttribute("data-health-url"), { headers: { Accept: "application/json" } })
      .then(function (response) {
        if (!response.ok) throw new Error("health request failed");
        return response.json();
      })
      .then(function (data) {
        var dot = holder.querySelector("[data-health-dot]");
        var text = holder.querySelector("[data-health-text]");
        var total = Object.values(data.accounts_by_provider || {}).reduce(function (a, b) {
          return a + b;
        }, 0);
        if (dot) {
          dot.className = "dot " + (total > 0 ? "bg-ok" : "bg-fail");
        }
        if (text) {
          text.textContent = total + (total === 1 ? " account" : " accounts");
        }
      })
      .catch(function () {
        var dot = holder.querySelector("[data-health-dot]");
        var text = holder.querySelector("[data-health-text]");
        if (dot) dot.className = "dot bg-fail";
        if (text) text.textContent = "unreachable";
      });
  }

  document.addEventListener("DOMContentLoaded", paintHealth);

  /* Copy buttons: the console shows a secret exactly once, so copying beats selecting.
     Without the Clipboard API the value is selected instead and the label says so. */
  function selectContents(node) {
    var selection = window.getSelection();
    if (!selection || !document.createRange) return;
    var range = document.createRange();
    range.selectNodeContents(node);
    selection.removeAllRanges();
    selection.addRange(range);
  }

  function copyLabel(button, attribute) {
    return button.getAttribute(attribute) || button.textContent.trim();
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-copy-target]");
    if (!button) return;
    var node = document.getElementById(button.getAttribute("data-copy-target"));
    if (!node) return;
    var value = node.textContent.trim();
    var status = button.parentElement.querySelector("[data-copy-status]");
    var restore = copyLabel(button, "data-copy-label");

    function report(message) {
      button.textContent = message;
      if (status) status.textContent = message;
      window.setTimeout(function () {
        button.textContent = restore;
        if (status) status.textContent = "";
      }, 2500);
    }

    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(value).then(
        function () {
          report(copyLabel(button, "data-copy-done"));
        },
        function () {
          selectContents(node);
          report(copyLabel(button, "data-copy-failed"));
        }
      );
      return;
    }
    selectContents(node);
    report(copyLabel(button, "data-copy-failed"));
  });

  /* Call detail dialog: HTMX fills #dialog-body, this opens the surrounding <dialog>. */
  document.addEventListener("htmx:afterSwap", function (event) {
    if (event.target && event.target.id === "dialog-body") {
      var dialog = document.getElementById("call-dialog");
      if (dialog && typeof dialog.showModal === "function" && !dialog.open) {
        dialog.showModal();
      }
    }
  });

  document.addEventListener("click", function (event) {
    var closer = event.target.closest("[data-dialog-close]");
    if (!closer) return;
    var dialog = closer.closest("dialog");
    if (dialog) dialog.close();
  });
})();