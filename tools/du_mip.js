/* Enable mild MIP corner rounding when chrome=0 (title bar hidden). */
(function () {
  try {
    var q = new URLSearchParams(location.search || "");
    var chrome = String(q.get("chrome") || "1").toLowerCase();
    if (chrome === "0" || chrome === "false" || chrome === "off" || chrome === "no") {
      document.documentElement.classList.add("du-mip-round");
    }
  } catch (e) { /* */ }
})();
