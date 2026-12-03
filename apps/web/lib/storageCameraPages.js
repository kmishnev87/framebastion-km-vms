export const STORAGE_CAMERAS_PER_PAGE = 16;

export function storageCameraPage(rows, requested) {
  const count = Math.max(1, Math.ceil(rows.length / STORAGE_CAMERAS_PER_PAGE));
  const page = Math.min(count, Math.max(1, Number.isInteger(requested) ? requested : 1));
  const start = (page - 1) * STORAGE_CAMERAS_PER_PAGE;
  const items = rows.slice(start, start + STORAGE_CAMERAS_PER_PAGE);
  const numbers = count <= 6 ? Array.from({ length: count }, (_, index) => index + 1)
    : [...new Set([1, 2, page - 1, page, page + 1, count - 1, count])]
      .filter(number => number >= 1 && number <= count).sort((a, b) => a - b);
  return { page, count, items, numbers, first: rows.length ? start + 1 : 0, last: start + items.length };
}
