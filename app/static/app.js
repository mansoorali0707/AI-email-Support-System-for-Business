// Auto-refresh pages that are waiting on background work (AI pipeline, sending).
document.addEventListener("DOMContentLoaded", () => {
  const el = document.querySelector("[data-autorefresh]");
  if (!el) return;
  const seconds = parseInt(el.dataset.autorefresh, 10) || 3;
  let typing = false;
  document.querySelectorAll("textarea, input").forEach((i) => i.addEventListener("input", () => (typing = true)));
  setTimeout(() => { if (!typing) window.location.reload(); }, seconds * 1000);
});
