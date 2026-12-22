// What every page needs: a click is answered at once (the button says it is working, a bar shows a
// page is on its way), a failed update is said in words, clocks tick, and the chat shows its newest
// message. Without JavaScript every link and form still works.
"use strict";

(() => {
  const bar = document.getElementById("page-progress");
  const loading = (on) => { if (bar) bar.classList.toggle("is-loading", on); };

  // A button that has been pressed cannot be pressed again, and says what is happening.
  const busy = (button) => {
    if (!button || button.classList.contains("is-busy")) return;
    button.dataset.label = button.textContent.trim();
    button.textContent = button.dataset.busy || "Working…";
    button.classList.add("is-busy");
    button.setAttribute("aria-busy", "true");
  };
  const ready = (button) => {
    if (!button || !button.classList.contains("is-busy")) return;
    button.textContent = button.dataset.label;
    button.classList.remove("is-busy");
    button.removeAttribute("aria-busy");
  };
  const submitOf = (form, event) => (event && event.submitter) || form.querySelector("button[type=submit], button:not([type])");

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || form.hasAttribute("hx-put") || form.hasAttribute("hx-post")) return; // htmx tells us itself
    loading(true);
    if (form.method === "post") {
      const button = submitOf(form, event);
      setTimeout(() => busy(button)); // after the form is read: a changed button would not be sent
    }
  });
  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || link.target || link.hasAttribute("download") || link.origin !== location.origin || link.getAttribute("href").startsWith("#")) return;
    loading(true);
  });
  // Coming back with the browser's Back button shows the page as it was left: undo the waiting.
  window.addEventListener("pageshow", () => {
    loading(false);
    document.querySelectorAll(".is-busy").forEach(ready);
  });

  document.addEventListener("htmx:beforeRequest", (event) => {
    notice.hidden = true;
    const from = event.detail.elt;
    if (from.matches("form")) busy(submitOf(from, event.detail.requestConfig && event.detail.requestConfig.triggeringEvent));
    else if (from.matches("a")) loading(true);
    else if (from.matches("button")) from.disabled = true;
  });
  document.addEventListener("htmx:afterRequest", (event) => {
    loading(false);
    const from = event.detail.elt;
    if (from.matches("form")) ready(submitOf(from));
    else if (from.matches("button")) from.disabled = false;
  });

  // A request that fails swaps nothing (an expired form, the service down): say so here, in the error
  // page's own words when the server sent one. textContent, never innerHTML: it is shown as text.
  const notice = document.getElementById("htmx-error");
  const show = (text) => { notice.textContent = text; notice.hidden = false; notice.scrollIntoView({ block: "nearest" }); };
  document.addEventListener("htmx:responseError", (event) => {
    const page = new DOMParser().parseFromString(event.detail.xhr.responseText, "text/html");
    const title = page.getElementById("error-title");
    const message = title && title.nextElementSibling;
    show(title ? `${title.textContent}: ${message ? message.textContent : ""}` : `The page could not be updated (HTTP ${event.detail.xhr.status}). Reload it and try again.`);
  });
  document.addEventListener("htmx:sendError", () => show("The page could not be updated: the server could not be reached. Reload it and try again."));

  // Clocks: how long the step under way has taken, from the moment the server gave.
  setInterval(() => {
    document.querySelectorAll("[data-since]").forEach((clock) => {
      const seconds = Math.max(0, Math.round((Date.now() - Date.parse(clock.dataset.since)) / 1000));
      clock.textContent = seconds < 60 ? `${seconds} s` : `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
    });
  }, 1000);

  // The chat shows its newest message, from its first line when it is a long one, as it is written.
  // Once the reader scrolls it stays where they put it, until they ask the next question.
  const newest = (log) => { const last = log.lastElementChild; if (last) log.scrollTop = last.offsetTop - log.offsetTop; };
  const watch = (root) => root.querySelectorAll(".chat-log").forEach((log) => {
    const follow = () => { if (!log.classList.contains("is-read")) newest(log); };
    follow();
    document.fonts.ready.then(follow); // only then is the text as high as it will be
    ["wheel", "touchmove", "pointerdown", "keydown"].forEach((kind) => log.addEventListener(kind, () => log.classList.add("is-read"), { passive: true }));
    new MutationObserver(follow).observe(log, { childList: true, subtree: true, characterData: true });
  });
  document.addEventListener("DOMContentLoaded", () => watch(document));
  document.addEventListener("htmx:afterSwap", (event) => {
    const { target, elt } = event.detail;
    if (target.id === "chat-log") { target.classList.remove("is-read"); newest(target); }
    else if (elt.querySelectorAll) watch(elt);
  });
})();
