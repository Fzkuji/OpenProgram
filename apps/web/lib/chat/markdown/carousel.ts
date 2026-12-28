/**
 * ````carousel blocks inside chat markdown (Antigravity format).
 *
 * Slides are separated by standalone `<!-- slide -->` markers outside fenced
 * code blocks. Each slide is rendered through the caller's sanitized markdown
 * pipeline so local images, videos, code cards, and XSS sanitization behave
 * identically to normal reply prose. Navigation runs via delegated click
 * handling in bubbles/markdown.ts (no inline scripts or handlers).
 */
import { retagOpenFence } from "./open-fence.ts";

export const CAROUSEL_LANG = "carousel";
export const CAROUSEL_PARTIAL_LANG = "carousel-partial";

const FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})/;
const SLIDE_SEPARATOR = /^ {0,3}<!--\s*slide\s*-->[ \t]*$/i;

export function markOpenCarouselFence(src: string): string {
  return retagOpenFence(src, CAROUSEL_LANG, CAROUSEL_PARTIAL_LANG);
}

/** Split a carousel body on `<!-- slide -->` lines, ignoring markers inside
 *  nested fenced code blocks. */
export function splitCarouselSlides(body: string): string[] {
  const lines = body.replace(/\r\n?/g, "\n").split("\n");
  const slides: string[] = [];
  let current: string[] = [];
  let fenceChar = "";
  let fenceLen = 0;

  for (const line of lines) {
    if (fenceChar) {
      current.push(line);
      const trimmed = line.trim();
      if (
        trimmed.length >= fenceLen &&
        trimmed.startsWith(fenceChar.repeat(fenceLen)) &&
        new RegExp(`^\\${fenceChar}{${fenceLen},}\\s*$`).test(trimmed)
      ) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    const open = FENCE_OPEN.exec(line);
    if (open) {
      fenceChar = open[1][0];
      fenceLen = open[1].length;
      current.push(line);
      continue;
    }
    if (SLIDE_SEPARATOR.test(line)) {
      const slide = current.join("\n").trim();
      if (slide) slides.push(slide);
      current = [];
      continue;
    }
    current.push(line);
  }
  const tail = current.join("\n").trim();
  if (tail) slides.push(tail);
  return slides;
}

/** Quiet skeleton while a ````carousel fence is still streaming. */
export function carouselPending(): string {
  return '<div class="md-carousel md-carousel-pending" aria-busy="true">'
    + '<span class="md-carousel-skeleton"></span>'
    + '<span class="md-carousel-skeleton"></span>'
    + "</div>";
}

/** Render a carousel block into static accessible markup. Returns null when
 *  there are no non-empty slides. */
export function renderCarousel(
  body: string,
  renderSlide: (markdown: string) => string,
): string | null {
  const slides = splitCarouselSlides(body);
  if (slides.length === 0) return null;

  const panels = slides
    .map((slide, index) => {
      const hidden = index === 0 ? "" : " hidden";
      return `<div class="md-carousel-slide" data-carousel-slide="${index}" aria-hidden="${index === 0 ? "false" : "true"}"${hidden}>${renderSlide(slide)}</div>`;
    })
    .join("");

  if (slides.length === 1) {
    return `<div class="md-carousel" data-carousel-count="1" data-carousel-index="0">`
      + `<div class="md-carousel-viewport">${panels}</div>`
      + `</div>`;
  }

  const dots = slides
    .map((_, index) =>
      `<button type="button" class="md-carousel-dot" data-carousel-goto="${index}" role="tab" aria-selected="${index === 0 ? "true" : "false"}" aria-label="Slide ${index + 1}"></button>`,
    )
    .join("");

  return `<div class="md-carousel" data-carousel-count="${slides.length}" data-carousel-index="0">`
    + `<div class="md-carousel-viewport">${panels}</div>`
    + `<div class="md-carousel-nav" role="group" aria-label="Carousel">`
    + `<button type="button" class="md-carousel-btn" data-carousel-nav="prev" aria-label="Previous slide" disabled>\u2039</button>`
    + `<div class="md-carousel-dots" role="tablist">${dots}</div>`
    + `<span class="md-carousel-counter" aria-live="polite">1 / ${slides.length}</span>`
    + `<button type="button" class="md-carousel-btn" data-carousel-nav="next" aria-label="Next slide">\u203a</button>`
    + `</div>`
    + `</div>`;
}

/** Handle delegated clicks on carousel Prev/Next and dot controls. */
export function selectCarouselSlide(control: HTMLElement): void {
  const carousel = control.closest<HTMLElement>(".md-carousel");
  if (!carousel) return;
  const slides = Array.from(carousel.querySelectorAll<HTMLElement>(":scope > .md-carousel-viewport > .md-carousel-slide"));
  if (slides.length <= 1) return;

  const current = Number(carousel.dataset.carouselIndex) || 0;
  let next = current;
  if (control.dataset.carouselGoto !== undefined) {
    const parsed = Number(control.dataset.carouselGoto);
    if (!Number.isNaN(parsed)) next = parsed;
  } else if (control.dataset.carouselNav === "prev") {
    next = current - 1;
  } else if (control.dataset.carouselNav === "next") {
    next = current + 1;
  }
  next = Math.max(0, Math.min(slides.length - 1, next));

  carousel.dataset.carouselIndex = String(next);
  slides.forEach((slide, index) => {
    const active = index === next;
    slide.hidden = !active;
    slide.setAttribute("aria-hidden", String(!active));
  });
  const nav = carousel.querySelector<HTMLElement>(":scope > .md-carousel-nav");
  if (!nav) return;
  const dots = Array.from(nav.querySelectorAll<HTMLElement>(".md-carousel-dot"));
  dots.forEach((dot, index) => dot.setAttribute("aria-selected", String(index === next)));
  const counter = nav.querySelector<HTMLElement>(".md-carousel-counter");
  if (counter) counter.textContent = `${next + 1} / ${slides.length}`;
  const prev = nav.querySelector<HTMLButtonElement>('[data-carousel-nav="prev"]');
  const nextBtn = nav.querySelector<HTMLButtonElement>('[data-carousel-nav="next"]');
  if (prev) prev.disabled = next <= 0;
  if (nextBtn) nextBtn.disabled = next >= slides.length - 1;
}
