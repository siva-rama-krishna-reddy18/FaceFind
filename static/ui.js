/* Shared UI behaviour for both pages: animation helpers, scroll reveal and
   the photo lightbox. No dependencies, no build step. */

/* Re-adding an animation class only replays it after a forced reflow. */
function replay(el, cls) {
  if (!el) return;
  el.classList.remove(cls);
  void el.offsetWidth;
  el.classList.add(cls);
}

/* Fade a photo in over its shimmering tile once the bytes have decoded. */
function revealOnLoad(tile, img, src) {
  const done = () => { img.classList.add("ready"); tile.classList.remove("loading"); };
  img.addEventListener("load", done, { once: true });
  img.addEventListener("error", done, { once: true });
  tile.classList.add("loading");
  img.src = src;
  if (img.complete) done();
}

/* Reveal elements as they scroll into view. Falls back to showing everything
   where IntersectionObserver is unavailable, so content is never stranded. */
const revealObserver = "IntersectionObserver" in window
  ? new IntersectionObserver((entries, obs) => {
      for (const e of entries) {
        if (!e.isIntersecting) continue;
        e.target.classList.add("in");
        obs.unobserve(e.target);
      }
    }, { rootMargin: "0px 0px -8% 0px", threshold: 0.05 })
  : null;

function observeReveal(el) {
  if (!el) return;
  if (!revealObserver) { el.classList.add("in"); return; }
  el.classList.add("reveal");
  revealObserver.observe(el);
}

/* ------------------------------------------------------------- lightbox */
const Lightbox = {
  items: [],
  index: 0,
  lastFocus: null,

  get el() { return document.getElementById("lightbox"); },

  open(items, index) {
    if (!items.length) return;
    this.items = items;
    this.index = index;
    this.lastFocus = document.activeElement;
    this.el.classList.remove("hidden");
    document.body.style.overflow = "hidden";
    this.render();
    document.getElementById("lbClose").focus();
  },

  close() {
    this.el.classList.add("hidden");
    document.body.style.overflow = "";
    document.getElementById("lbImg").removeAttribute("src");
    if (this.lastFocus && this.lastFocus.focus) this.lastFocus.focus();
  },

  step(delta) {
    if (this.items.length < 2) return;
    this.index = (this.index + delta + this.items.length) % this.items.length;
    this.render();
  },

  render() {
    const item = this.items[this.index];
    const img = document.getElementById("lbImg");
    replay(img, "zooming");
    img.src = item.url;
    img.alt = item.alt || "Event photo";
    document.getElementById("lbSave").href = item.url + "?download=1";
    document.getElementById("lbCount").textContent = `${this.index + 1} / ${this.items.length}`;
    const many = this.items.length > 1;
    document.getElementById("lbPrev").classList.toggle("hidden", !many);
    document.getElementById("lbNext").classList.toggle("hidden", !many);
  },

  init() {
    const el = this.el;
    if (!el) return;
    document.getElementById("lbClose").onclick = () => this.close();
    document.getElementById("lbPrev").onclick = () => this.step(-1);
    document.getElementById("lbNext").onclick = () => this.step(1);
    // backdrop click closes, clicks on the photo or controls do not
    el.addEventListener("click", e => { if (e.target === el) this.close(); });
    document.addEventListener("keydown", e => {
      if (el.classList.contains("hidden")) return;
      if (e.key === "Escape") this.close();
      else if (e.key === "ArrowLeft") this.step(-1);
      else if (e.key === "ArrowRight") this.step(1);
    });
  },
};

/* Make a tile open the lightbox by click or keyboard. */
function bindTile(tile, items, index) {
  tile.tabIndex = 0;
  tile.setAttribute("role", "button");
  tile.setAttribute("aria-label", "Open photo");
  const open = e => {
    // let the Save / Delete chips do their own job
    if (e.target.closest("a, button")) return;
    Lightbox.open(items, index);
  };
  tile.addEventListener("click", open);
  tile.addEventListener("keydown", e => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); Lightbox.open(items, index); }
  });
}

document.addEventListener("DOMContentLoaded", () => Lightbox.init());
