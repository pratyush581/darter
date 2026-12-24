// Fallback: Material loads mermaid from unpkg itself; if that CDN load
// fails or is blocked, diagrams stay as raw code. We pin mermaid via
// extra_javascript (loaded before this file) so Material uses it
// directly, and this timer renders anything Material left behind.
window.addEventListener("load", function () {
  setTimeout(function () {
    if (typeof mermaid === "undefined") return;
    var pending = document.querySelectorAll("pre.mermaid:not(:has(svg))");
    if (!pending.length) return;
    mermaid.initialize({ startOnLoad: false });
    pending.forEach(function (pre, i) {
      var code = pre.textContent;
      mermaid.render("darter-mermaid-" + i, code).then(function (r) {
        var div = document.createElement("div");
        div.className = "mermaid";
        div.innerHTML = r.svg;
        pre.replaceWith(div);
      }).catch(function () { /* leave code visible */ });
    });
  }, 1500);
});
