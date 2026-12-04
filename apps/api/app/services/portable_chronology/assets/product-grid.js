// Generated from apps/web/lib/workspaceEqualGrid.js.
function workspaceGridSlots(count) {
  return count < 2 ? count : count + count % 2;
}

const FRAME_RATIO = 16 / 9;

// Maximize the common 16:9 aperture, not the outside rectangle. A short
// last row has exactly the required slots and is centered independently.
function fitWorkspaceGrid(count, bounds, { headerHeight = 34, border = 1, gap = 6 } = {}) {
  const slots = workspaceGridSlots(count), W = bounds?.width, H = bounds?.height;
  if (!slots || !(W > 0) || !(H > 0)) return null;
  const widthMin = .05 * W, heightMin = .05 * H;
  const chromeX = 2 * border, chromeY = chromeX + headerHeight;
  let best = null;
  for (let cols = 1; cols <= slots; cols++) {
    const rows = Math.ceil(slots / cols);
    const maxW = (W - gap * (cols - 1)) / cols, maxH = (H - gap * (rows - 1)) / rows;
    const videoW = Math.min(maxW - chromeX, (maxH - chromeY) * FRAME_RATIO);
    if (!(videoW > 0) || maxW < widthMin || maxH < heightMin) continue;
    const w = Math.max(widthMin, videoW + chromeX), h = Math.max(heightMin, videoW / FRAME_RATIO + chromeY);
    if (!best || videoW > best.videoW + 1e-7 ||
      Math.abs(videoW - best.videoW) <= 1e-7 && cols * rows < best.cols * best.rows) {
      best = { cols, rows, slots, w, h, videoW, gap };
    }
  }
  // A reduced/very short canvas may not have room for its fixed toolbar.
  // Keep all tiles disjoint and inside it rather than inflating their saved
  // percentages. The existing player still contains the frame in each tile.
  if (!best) {
    for (let cols = 1; cols <= slots; cols++) {
      const rows = Math.ceil(slots / cols), w = W / cols, h = H / rows;
      const videoW = Math.min(w, h * FRAME_RATIO);
      if (!best || videoW > best.videoW) best = { cols, rows, slots, w, h, videoW, gap: 0 };
    }
  }
  return best;
}

function layoutWorkspaceGrid(tiles, bounds, options) {
  const fit = fitWorkspaceGrid(tiles.length, bounds, options);
  if (!fit) return tiles;
  const { cols, rows, slots, w, h, gap } = fit, { width: W, height: H } = bounds;
  const top = Math.max(0, (H - rows * h - (rows - 1) * gap) / 2);
  return tiles.map((tile, i) => {
    const row = Math.floor(i / cols), rowSlots = Math.min(cols, slots - row * cols);
    const left = Math.max(0, (W - rowSlots * w - (rowSlots - 1) * gap) / 2);
    return { ...tile, xPct: (left + (i % cols) * (w + gap)) / W,
      yPct: (top + row * (h + gap)) / H, wPct: w / W, hPct: h / H };
  });
}
