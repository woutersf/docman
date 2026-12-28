// Small progressive enhancements. The site works without this file.
document.addEventListener("click", function (e) {
  var b = e.target.closest("[data-copy]");
  if (!b) return;
  navigator.clipboard.writeText(b.dataset.copy).then(function () {
    var s = b.querySelector("span") || b, old = s.textContent; s.textContent = "Copied"; setTimeout(function () { s.textContent = old; }, 1200);
  });
});
document.addEventListener("keydown", function (e) {
  if (e.key === "/" && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) {
    var i = document.querySelector("header.top input[type=search]");
    if (i) { e.preventDefault(); i.focus(); i.select(); }
  }
});
// Highlight the active main nav item (also after htmx navigations).
function markNav() {
  var p = location.pathname;
  document.querySelectorAll(".primary-nav a").forEach(function (a) {
    var h = a.getAttribute("href");
    var on = h === "/browse/" ? (p === "/" || p.indexOf("/browse") === 0 || p.indexOf("/doc") === 0 || p.indexOf("/search") === 0) : p.indexOf(h) === 0;
    a.classList.toggle("on", on);
  });
}
document.addEventListener("DOMContentLoaded", markNav);
document.body && document.body.addEventListener("htmx:afterSettle", markNav);
document.addEventListener("htmx:afterSettle", markNav);
window.addEventListener("popstate", markNav);

// Drag and drop upload. The plain file input keeps working without this.
(function () {
  function zone(e) { return e.target.closest && e.target.closest("[data-dropzone]"); }
  function hasFiles(e) { return e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], "Files") !== -1; }
  function list(z) {
    var input = z.querySelector("input[type=file]"), ul = z.querySelector(".picked");
    ul.innerHTML = "";
    Array.prototype.forEach.call(input.files, function (f) {
      var li = document.createElement("li");
      li.textContent = f.name + " (" + Math.max(1, Math.round(f.size / 1024)) + " KB)";
      ul.appendChild(li);
    });
  }
  // Stop the browser from opening a file that is dropped next to the zone.
  ["dragover", "drop"].forEach(function (t) {
    document.addEventListener(t, function (e) { if (hasFiles(e) && document.querySelector("[data-dropzone]")) e.preventDefault(); });
  });
  document.addEventListener("dragover", function (e) {
    var z = zone(e); document.querySelectorAll("[data-dropzone].over").forEach(function (o) { if (o !== z) o.classList.remove("over"); });
    if (z && hasFiles(e)) z.classList.add("over");
  });
  document.addEventListener("dragleave", function (e) {
    var z = zone(e); if (z && !z.contains(e.relatedTarget)) z.classList.remove("over");
  });
  document.addEventListener("drop", function (e) {
    var z = zone(e); if (!z || !hasFiles(e)) return;
    z.classList.remove("over");
    z.querySelector("input[type=file]").files = e.dataTransfer.files;
    list(z);
    z.classList.add("busy");
    z.submit();
  });
  document.addEventListener("change", function (e) {
    var z = zone(e); if (z && e.target.type === "file") list(z);
  });
})();

// Native <dialog> helpers: open by button, close by button or backdrop click.
document.addEventListener("click", function (e) {
  var o = e.target.closest("[data-dialog]");
  if (o) { var d = document.querySelector(o.dataset.dialog); if (d && d.showModal) { d.showModal(); var f = d.querySelector("input[type=text],input:not([type]),input[name=name]"); if (f) f.focus(); } return; }
  if (e.target.closest("[data-close]")) { e.target.closest("dialog").close(); return; }
  if (e.target.tagName === "DIALOG") e.target.close();
});

// Busy state for slow forms: the buttons go away and a spinner with a message shows, so a click is never ambiguous.
// The form still submits natively. htmx forms (hx-post) get the same treatment for the length of their request.
function setBusy(form, on) {
  var old = form.querySelector(":scope > .busybox");
  if (!on) { form.classList.remove("is-busy"); if (old) old.remove(); return; }
  if (form.classList.contains("is-busy")) return;
  form.classList.add("is-busy");
  var box = document.createElement("div");
  box.className = "busybox";
  box.setAttribute("role", "status");
  box.setAttribute("aria-live", "polite");
  box.innerHTML = '<span class="spinner"></span><span></span>';
  box.lastChild.textContent = (form.dataset.busy || "Working") + "\u2026";
  form.appendChild(box);
  // the dialog or page may be taller than the viewport: keep the message in view
  box.scrollIntoView({ block: "nearest" });
}
document.addEventListener("submit", function (e) {
  var f = e.target;
  if (!(f instanceof HTMLFormElement) || !f.dataset.busy || f.hasAttribute("hx-post")) return;
  // hide after the browser has collected the form data and the clicked button's formaction
  setTimeout(function () { setBusy(f, true); }, 0);
});
document.addEventListener("htmx:beforeRequest", function (e) {
  var f = e.target;
  if (f instanceof HTMLFormElement && f.dataset.busy) setBusy(f, true);
});
document.addEventListener("htmx:afterRequest", function (e) {
  var f = e.target;
  if (f instanceof HTMLFormElement && f.dataset.busy) setBusy(f, false);
});
// coming back with the back button must not show a stuck spinner
window.addEventListener("pageshow", function (e) {
  if (e.persisted) document.querySelectorAll("form.is-busy").forEach(function (f) { setBusy(f, false); });
});

// Drive sync: choosing a folder in the picker fills the hidden form fields
document.addEventListener("click", function (e) {
  var b = e.target.closest("[data-pick-id]");
  if (!b) return;
  var id = document.getElementById("pair-folder-id");
  if (!id) return;
  id.value = b.dataset.pickId;
  document.getElementById("pair-folder-name").value = b.dataset.pickName;
  document.getElementById("pair-chosen").textContent = b.dataset.pickName;
});
