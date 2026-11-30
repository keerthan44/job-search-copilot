// Which popup layout opens: the new tabbed one (popup.html) or the classic single page
// (popup-classic.html). The choice is kept in localStorage, so switching back is one click either way.
(() => {
  const KEY = "jsPopupLayout";
  const onClassic = location.pathname.endsWith("popup-classic.html");
  const want = localStorage.getItem(KEY) === "classic";
  if (want && !onClassic) location.replace("popup-classic.html");
  document.addEventListener("click", (e) => {
    const a = e.target.closest?.("a[data-layout]");
    if (a) localStorage.setItem(KEY, a.dataset.layout);
  });
})();
