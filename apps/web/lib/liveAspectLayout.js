import { effectiveFrameRatio } from "./frameAspectRatio.js";
export { effectiveFrameRatio, savedFrameRatio } from "./frameAspectRatio.js";

// Pixel-based packing of complete frames. Playback, ordering and saved stream choices are untouched.
const finite = value => typeof value === "number" && Number.isFinite(value);

function* arrangements(ratios) {
  const count = ratios.length;
  if (count <= 7) {
    // Try non-adjacent cameras together, without permuting the workspace's camera list.
    const groups = [];
    function* visit(index) {
      if (index === count) {
        yield groups.slice().sort((a, b) => b.length - a.length || a[0] - b[0]);
        return;
      }
      for (const group of groups) {
        group.push(index);
        yield* visit(index + 1);
        group.pop();
      }
      groups.push([index]);
      yield* visit(index + 1);
      groups.pop();
    }
    yield* visit(0);
    return;
  }
  // Keep resize costs bounded on larger walls. Try both like-shaped and mixed groups.
  const indices = ratios.map((_, index) => index);
  const ranked = indices.slice().sort((a, b) => ratios[b] - ratios[a] || a - b);
  const mixed = indices.map(index => ranked[index % 2 ? count - 1 - (index >> 1) : index >> 1]);
  const seen = new Set();
  for (const order of [indices, ranked, mixed]) {
    for (let lanes = 1; lanes <= count; lanes += 1) {
      const base = Math.floor(count / lanes), extra = count % lanes;
      for (const offset of new Set([0, Math.floor(lanes / 2), lanes - 1])) {
        let start = 0;
        const groups = Array.from({ length: lanes }, (_, lane) => {
          const size = base + (Number((lane + offset) % lanes < extra));
          return order.slice(start, start += size).sort((a, b) => a - b);
        }).sort((a, b) => b.length - a.length || a[0] - b[0]);
        const key = groups.map(group => group.join(",")).join("|");
        if (!seen.has(key)) {
          seen.add(key);
          yield groups;
        }
      }
    }
  }
}

function pack(ratios, groups, width, height, header, border, gap, columns, justified) {
  const cross = columns ? height : width, along = columns ? width : height;
  const crossExtra = count => columns ? count * (header + 2 * border) : count * 2 * border;
  const alongExtra = columns ? 2 * border : header + 2 * border;
  const extents = groups.map(indices => {
    const values = indices.map(index => ratios[index]);
    const factors = values.map(ratio => justified ? (columns ? 1 / ratio : ratio) : (columns ? 1 / Math.sqrt(ratio) : Math.sqrt(ratio)));
    const perpendicular = values.map(ratio => columns ? Math.sqrt(ratio) : 1 / Math.sqrt(ratio));
    const available = cross - crossExtra(indices.length) - gap * (indices.length - 1);
    return { indices, values, capacity: available / factors.reduce((a, b) => a + b, 0),
      perpendicular: Math.max(...perpendicular) };
  });
  const availableAlong = along - groups.length * alongExtra - gap * (groups.length - 1);
  const scale = justified
    ? Math.min(1, availableAlong / extents.reduce((sum, group) => sum + group.capacity, 0))
    : Math.min(...extents.map(group => group.capacity),
      availableAlong / extents.reduce((sum, group) => sum + group.perpendicular, 0));
  if (!finite(scale) || scale <= 0 || extents.some(group => !finite(group.capacity) || group.capacity <= 0)) return null;
  const groupScales = extents.map(group => justified ? scale * group.capacity : scale);
  if (!justified) {
    // If the smallest lane hits its width limit, the others can still use the remaining height.
    const free = availableAlong - scale * extents.reduce((sum, group) => sum + group.perpendicular, 0);
    const headroom = extents.reduce((sum, group) => sum + (group.capacity - scale) * group.perpendicular, 0);
    const growth = headroom > 0 ? Math.max(0, Math.min(1, free / headroom)) : 0;
    extents.forEach((group, index) => { groupScales[index] += growth * (group.capacity - scale); });
  }
  const groupSizes = extents.map((group, index) => groupScales[index] * (justified ? 1 : group.perpendicular));
  const occupied = groupSizes.reduce((sum, size) => sum + size + alongExtra, 0) + gap * (groups.length - 1);
  let alongPosition = (along - occupied) / 2;
  const rectangles = Array(ratios.length), areas = [];
  for (let g = 0; g < extents.length; g += 1) {
    const group = extents[g];
    const sizes = group.values.map(ratio => {
      const videoWidth = justified ? (columns ? groupSizes[g] : groupSizes[g] * ratio) : groupScales[g] * Math.sqrt(ratio);
      const videoHeight = justified ? (columns ? groupSizes[g] / ratio : groupSizes[g]) : groupScales[g] / Math.sqrt(ratio);
      return { width: videoWidth + 2 * border, height: videoHeight + header + 2 * border, area: videoWidth * videoHeight };
    });
    const occupiedCross = sizes.reduce((sum, size) => sum + (columns ? size.height : size.width), 0) + gap * (sizes.length - 1);
    let crossPosition = (cross - occupiedCross) / 2;
    for (let i = 0; i < sizes.length; i += 1) {
      const size = sizes[i];
      const crossSize = columns ? size.height : size.width, alongSize = columns ? size.width : size.height;
      const centredAlong = alongPosition + (groupSizes[g] + alongExtra - alongSize) / 2;
      rectangles[group.indices[i]] = { x: columns ? centredAlong : crossPosition, y: columns ? crossPosition : centredAlong,
        width: size.width, height: size.height };
      areas.push(size.area);
      crossPosition += crossSize + gap;
    }
    alongPosition += groupSizes[g] + alongExtra + gap;
  }
  const minimum = Math.min(...areas);
  if (minimum <= 0) return null;
  if (rectangles.some(r => r.x < -.001 || r.y < -.001 || r.x + r.width > width + .001 || r.y + r.height > height + .001)) return null;
  return { rectangles, area: areas.reduce((a, b) => a + b, 0) };
}

// Mixed row/column trees, grown by inserting a frame next to any existing
// frame or group. A bounded beam keeps distinct geometries, not camera presets.
function soloFrames(ratios, width, height, bar, border) {
  return ratios.map(ratio => {
    const h = Math.min(Math.max(0, height - bar - 2 * border), Math.max(0, width - 2 * border) / ratio);
    return { w: h * ratio, h };
  });
}

function split(a, b, row) {
  return { a, b, row, shape: (row ? "H" : "V") + "(" + a.shape + "," + b.shape + ")" };
}

function* insert(tree, leaf) {
  yield split(tree, leaf, true);
  yield split(tree, leaf, false);
  if (!tree.a) return;
  for (const a of insert(tree.a, leaf)) yield split(a, tree.b, tree.row);
  for (const b of insert(tree.b, leaf)) yield split(tree.a, b, tree.row);
}

function* mixedLayouts(ratios, solo, width, height, bar, border, gap) {
  const n = ratios.length, edge = 2 * border;
  if (n < 3 || solo.some(frame => !frame.h)) return;
  const leaves = ratios.map((ratio, index) => ({ index, shape: String(ratio) }));
  function envelope(tree, scale) {
    if (!tree.a) {
      const own = solo[tree.index];
      return { w: own.w * scale + edge, h: own.h * scale + bar + edge };
    }
    const a = envelope(tree.a, scale), b = envelope(tree.b, scale);
    return tree.row ? { w: a.w + b.w + gap, h: Math.max(a.h, b.h) }
      : { w: Math.max(a.w, b.w), h: a.h + b.h + gap };
  }
  function floor(tree, w, h, low = 0) {
    let high = 1;
    for (let pass = 0; pass < 12; pass += 1) {
      const mid = (low + high) / 2, need = envelope(tree, mid);
      if (need.w <= w + 1e-8 && need.h <= h + 1e-8) low = mid;
      else high = mid;
    }
    return low;
  }
  function render(tree, common) {
    const rectangles = Array(n);
    function allocate(node, x, y, w, h) {
      if (!node.a) {
        const ratio = ratios[node.index];
        const videoH = Math.max(0, Math.min(h - bar - edge, (w - edge) / ratio));
        const wide = videoH * ratio + edge, tall = videoH + bar + edge;
        rectangles[node.index] = { x: x + (w - wide) / 2, y: y + (h - tall) / 2, width: wide, height: tall };
        return;
      }
      const axis = node.row ? "w" : "h";
      const avail = (node.row ? w : h) - gap;
      const baseA = envelope(node.a, common)[axis], baseB = envelope(node.b, common)[axis];
      const cap = child => floor(child, node.row ? Infinity : w, node.row ? h : Infinity, common);
      const growA = Math.max(0, envelope(node.a, cap(node.a))[axis] - baseA);
      const growB = Math.max(0, envelope(node.b, cap(node.b))[axis] - baseB);
      const slack = Math.max(0, avail - baseA - baseB);
      const first = baseA + slack * (growA + growB > 0 ? growA / (growA + growB) : .5);
      if (node.row) {
        allocate(node.a, x, y, first, h);
        allocate(node.b, x + first + gap, y, avail - first, h);
      } else {
        allocate(node.a, x, y, w, first);
        allocate(node.b, x, y + first + gap, w, avail - first);
      }
    }
    allocate(tree, 0, 0, width, height);
    return { rectangles };
  }
  const sorted = leaves;
  const mixed = sorted.map((_, i) => sorted[i % 2 ? n - 1 - (i >> 1) : i >> 1]);
  const winners = new Map();
  if (n <= 12) {
    const beamSize = n <= 6 ? 14 : 6;
    for (const order of [sorted, sorted.slice().reverse(), mixed]) {
      let beam = [order[0]];
      for (const leaf of order.slice(1)) {
        const seen = new Map();
        for (const base of beam) {
          yield;
          for (const tree of insert(base, leaf)) {
            if (seen.has(tree.shape)) continue;
            const score = floor(tree, width, height);
            if (score > 0) seen.set(tree.shape, { tree, score });
          }
        }
        const ranked = [...seen.values()].sort((a, b) => b.score - a.score);
        // Include both top-level directions in the beam when available.
        beam = [...ranked.filter(x => x.tree.row).slice(0, beamSize),
          ...ranked.filter(x => !x.tree.row).slice(0, beamSize)].map(x => x.tree);
        if (!beam.length) break;
      }
      for (const tree of beam) if (!winners.has(tree.shape)) winners.set(tree.shape, tree);
    }
  } else {
    function divide(order, row, alternate) {
      if (order.length === 1) return order[0];
      const mid = Math.ceil(order.length / 2), next = alternate ? !row : row;
      return split(divide(order.slice(0, mid), next, alternate), divide(order.slice(mid), next, alternate), row);
    }
    for (const order of [sorted, mixed]) for (const row of [false, true]) {
      const tree = divide(order, row, true);
      winners.set(tree.shape, tree);
    }
  }
  for (const tree of winners.values()) {
    const common = floor(tree, width, height);
    if (common > 0) yield render(tree, common);
  }
}

function allowToolbarWidth(rectangles, width, minimumWidth, gap) {
  const result = rectangles.map(rectangle => ({ ...rectangle }));
  if (!finite(minimumWidth) || minimumWidth <= 0) return result;
  for (const r of result) {
    if (r.width >= minimumWidth) continue;
    let left = 0, right = width;
    for (const other of result) {
      if (other === r || other.y + other.height <= r.y + .001 || r.y + r.height <= other.y + .001) continue;
      if (other.x + other.width <= r.x + .001) left = Math.max(left, other.x + other.width + gap);
      else if (other.x >= r.x + r.width - .001) right = Math.min(right, other.x - gap);
    }
    const nextWidth = Math.max(r.width, Math.min(minimumWidth, right - left));
    r.x = Math.max(left, Math.min(right - nextWidth, r.x - (nextWidth - r.width) / 2));
    r.width = nextWidth;
  }
  return result;
}

// Work in CSS pixels. The variable s is the square root of visible video area:
// video width = k*s, video height = s/k. Padding for controls never earns area.
const RETAIN = 0.90;
const GAIN = 1.25;
const EPS = 64 * Number.EPSILON;
const ascending = (a, b) => a - b;
const sumArea = sizes => sizes.reduce((sum, s) => sum + s * s, 0);

function compareNumber(a, b) {
  if (a === b) return 0;
  return Math.abs(a - b) <= EPS * Math.max(1, Math.abs(a), Math.abs(b)) ? 0 : Math.sign(a - b);
}
function lex(a, b) {
  for (let i = 0; i < a.length; i++) {
    const difference = compareNumber(a[i], b[i]);
    if (difference) return difference;
  }
  return 0;
}
function compareKey(a, b) { return a < b ? -1 : a > b ? 1 : 0; }

function prepare(tiles, cameras, bounds, options) {
  const W = Number(bounds?.width), H = Number(bounds?.height);
  if (!Array.isArray(tiles) || !tiles.length || !finite(W) || !finite(H) || W <= 0 || H <= 0) return null;
  const byId = new Map((Array.isArray(cameras) ? cameras : []).map(c => [String(c.id), c]));
  const items = tiles.map((tile, index) => {
    const camera = String(tile.cameraId), id = String(tile.id), m = options.measuredFrames?.get(tile.id);
    return { index, camera, id, ratio: effectiveFrameRatio(tile, byId.get(camera), m), tile };
  }).sort((a, b) => a.ratio - b.ratio || compareKey(a.camera, b.camera) || compareKey(a.id, b.id));
  const nonnegative = (v, fallback) => finite(v) && v >= 0 ? v : fallback;
  const bar = nonnegative(options.headerHeight, 34), border = nonnegative(options.border, 1);
  const gap = nonnegative(options.gap, 6), edge = 2 * border, cap = bar + edge;
  const n = items.length;
  const minimumWidth = nonnegative(options.minimumWidth, 0);
  const minimumHeight = nonnegative(options.minimumHeight, 0);
  const preferredWidth = Math.max(minimumWidth, nonnegative(options.preferredMinimumWidth, 0));
  // A footprint set only by chrome must grow for any positive picture; a
  // larger hard minimum can contain some video without growing. Only a
  // preference may be dropped.
  const slots = (available, chrome, minimum) => {
    if (minimum > chrome) return Math.max(0, Math.floor((available + gap) / (minimum + gap)));
    if (chrome + gap === 0) return n;
    return Math.max(0, Math.ceil((available + gap) / (chrome + gap)) - 1);
  };
  const rows = slots(H, cap, minimumHeight);
  const toolbar = slots(W, edge, preferredWidth) * rows >= n ? preferredWidth : minimumWidth;
  const columns = slots(W, edge, toolbar);
  const ids = items.map((_, i) => i).sort((a, b) => compareKey(items[a].camera, items[b].camera) || compareKey(items[a].id, items[b].id));
  const ratios = items.map(item => item.ratio), k = ratios.map(Math.sqrt);
  const priority = items.findIndex(item => item.camera === String(options.framePriorityCameraId ?? ""));
  const previous = items.map(({tile}) => [tile.xPct, tile.yPct, tile.wPct, tile.hPct].every(finite)
    ? [tile.xPct + tile.wPct / 2, tile.yPct + tile.hPct / 2] : null);
  return { W, H, n, items, ratios, k, previous, bar, border, edge, cap, gap, toolbar, minimumHeight, ids, priority,
    feasible: columns * rows >= n, solo: k.map(v => Math.min((W - edge) / v, (H - cap) * v)) };
}

function validRects(p, rectangles) {
  const tol = EPS * Math.max(1, p.W, p.H);
  for (let i = 0; i < rectangles.length; i++) {
    const a = rectangles[i];
    if (!a || ![a.x, a.y, a.width, a.height].every(finite) || a.width < p.toolbar - tol ||
        a.height < p.minimumHeight - tol || a.width <= p.edge || a.height <= p.cap || a.x < -tol || a.y < -tol ||
        a.x + a.width > p.W + tol || a.y + a.height > p.H + tol) return false;
    for (let j = 0; j < i; j++) {
      const b = rectangles[j], g = p.gap - tol;
      if (a.x + a.width + g > b.x && b.x + b.width + g > a.x &&
          a.y + a.height + g > b.y && b.y + b.height + g > a.y) return false;
    }
  }
  return true;
}

function movement(p, rects) {
  let result = 0;
  for (let i = 0; i < p.n; i++) {
    const old = p.previous[i], r = rects[i];
    if (old) result = Math.max(result, Math.abs((r.x + r.width / 2) / p.W - old[0]),
      Math.abs((r.y + r.height / 2) / p.H - old[1]));
  }
  return result;
}

function layout(p, rectangles) {
  if (!validRects(p, rectangles)) return null;
  const sizes = rectangles.map((r, i) => Math.min((r.width - p.edge) / p.k[i], (r.height - p.cap) * p.k[i]));
  return { rectangles, sizes, sorted: sizes.slice().sort(ascending), area: sumArea(sizes), distance: movement(p, rectangles) };
}
function compareReference(p, a, b) {
  if (!b) return 1;
  const fair = lex(a.sorted, b.sorted);
  if (fair) return fair;
  for (const i of p.ids) {
    const order = compareNumber(a.sizes[i], b.sizes[i]);
    if (order) return order;
  }
  return 0;
}
export function frameTradeAllowed(smallestRatio, largestRatio) {
  return finite(smallestRatio) && finite(largestRatio)
    && compareNumber(smallestRatio, RETAIN) >= 0
    && (compareNumber(smallestRatio, 1) >= 0 || compareNumber(largestRatio, GAIN) >= 0);
}

function scoreTrade(candidate, ref) {
  if (!candidate) return null;
  const relative = candidate.sizes.map((s, i) => (s / ref.sizes[i]) ** 2).sort(ascending);
  return frameTradeAllowed(relative[0], relative[relative.length - 1]) ? { ...candidate, relative } : null;
}

function compareTrade(p, candidate, best) {
  // Priority is a tie-breaker, never a reason to lose total video area or
  // to redefine the per-camera reference computed before this stage.
  return compareNumber(candidate.area, best.area)
    || lex(candidate.relative, best.relative)
    || (p.priority < 0 ? 0 : compareNumber(candidate.sizes[p.priority], best.sizes[p.priority]));
}

// Construct feasible starts only. The search below determines reference sizes
// independently of this candidate family, previous rectangles, and insertion order.
function gridStart(p) {
  let best = null;
  for (let cols = 1; cols <= p.n; cols++) {
    const rows = Math.ceil(p.n / cols);
    const w = (p.W - (cols - 1) * p.gap) / cols, h = (p.H - (rows - 1) * p.gap) / rows;
    if (w < p.toolbar || h < p.minimumHeight || w <= p.edge || h <= p.cap) continue;
    const sizes = p.k.map(k => Math.min((w - p.edge) / k, (h - p.cap) * k));
    const grid = { sizes, sorted: [...sizes].sort(ascending), w, h, cols };
    if (compareReference(p, grid, best) > 0) best = grid;
  }
  if (!best) return null;
  const { w, h, cols } = best;
  return layout(p, best.sizes.map((s, i) => {
    const width = Math.max(p.toolbar, p.k[i] * s + p.edge), height = Math.max(p.minimumHeight, s / p.k[i] + p.cap);
    return { x: (i % cols) * (w + p.gap) + (w - width) / 2,
      y: Math.floor(i / cols) * (h + p.gap) + (h - height) / 2, width, height };
  }));
}

function previousLayoutGraph(p) {
  if (!p.previous.every(Boolean)) return null;
  const edges = [[], []];
  for (let i = 0; i < p.n; i++) {
    for (let j = 0; j < i; j++) {
      const a = p.items[i].tile, b = p.items[j].tile;
      const gaps = [b.xPct - (a.xPct + a.wPct), a.xPct - (b.xPct + b.wPct),
        b.yPct - (a.yPct + a.hPct), a.yPct - (b.yPct + b.hPct)];
      const space = Math.max(...gaps);
      if (space < -EPS) return null;
      const direction = gaps.indexOf(space);
      edges[direction >> 1].push(direction % 2 ? [j, i] : [i, j]);
    }
  }
  const graph = edges.map(axis => makeAxis(p.n, axis));
  return graph.every(Boolean) ? graph : null;
}

// A bounded free-rectangle pack supplies an incumbent, not a proof. Better
// incumbents cut whole losing branches of the exact search on dense walls.
function packCommonScale(p, level, recipe) {
  const sizes = Array(p.n).fill(level);
  const w = axisLengths(p, sizes, 0).map(value => value + p.gap);
  const h = axisLengths(p, sizes, 1).map(value => value + p.gap);
  const area = i => w[i] * h[i];
  const orderBy = recipe % 8, fitBy = Math.floor(recipe / 8) % 6;
  // Use repeatable, diverse orders to find tighter incumbents than a
  // single descending dimension, without depending on camera metadata.
  const salt = recipe + 1;
  const shuffle = i => {
    let x = Math.imul(salt ^ 0x9e3779b9, i + 1);
    x = Math.imul(x ^ (x >>> 16), 0x7feb352d);
    return (x ^ (x >>> 15)) >>> 0;
  };
  const noise = recipe >= 8 ? w.map((_, i) => shuffle(i) / 0xffffffff * Math.min(p.W, p.H) * .5) : null;
  const rank = (a, b) => {
    const x = w[b] - w[a], y = h[b] - h[a];
    switch (orderBy) {
      case 0: return y || x;
      case 1: return x || y;
      case 2: return area(b) - area(a);
      case 3: return Math.max(w[b], h[b]) - Math.max(w[a], h[a]);
      case 4: return Math.min(w[b], h[b]) - Math.min(w[a], h[a]);
      case 5: return x - y;
      case 6: return y - x;
      default: return 0;
    }
  };
  const order = p.ids.slice().sort((a, b) => {
    const plain = rank(a, b);
    if (!noise) return plain;
    return plain * .35 + noise[a] - noise[b];
  });
  let free = [{ x: 0, y: 0, r: p.W + p.gap, b: p.H + p.gap }];
  const rectangles = [];
  for (const i of order) {
    let best = null, score = Infinity;
    for (const box of free) {
      const dx = box.r - box.x - w[i], dy = box.b - box.y - h[i];
      if (dx < 0 || dy < 0) continue;
      let cost;
      switch (fitBy) {
        case 1: cost = Math.max(dx, dy) + Math.min(dx, dy) / (p.W + p.H + 1); break;
        case 2: cost = box.b - box.y + (box.r - box.x) * .01; break;
        case 3: cost = (box.r - box.x) * (box.b - box.y); break;
        case 4: cost = box.y + box.x / (p.W + 1); break;
        case 5: cost = box.x + box.y / (p.H + 1); break;
        default: cost = Math.min(dx, dy) + Math.max(dx, dy) / (p.W + p.H + 1);
      }
      if (cost < score) { best = box; score = cost; }
    }
    if (!best) return null;
    const x = best.x, y = best.y, r = x + w[i], b = y + h[i];
    rectangles[i] = { x, y, width: w[i] - p.gap, height: h[i] - p.gap };
    const remainder = [];
    for (const box of free) {
      if (r <= box.x || b <= box.y || x >= box.r || y >= box.b) { remainder.push(box); continue; }
      if (x > box.x) remainder.push({ ...box, r: x });
      if (y > box.y) remainder.push({ ...box, b: y });
      if (r < box.r) remainder.push({ ...box, x: r });
      if (b < box.b) remainder.push({ ...box, y: b });
    }
    free = remainder.filter((box, j) => !remainder.some((other, k) => j !== k
      && other.x <= box.x && other.y <= box.y && other.r >= box.r && other.b >= box.b
      && (k < j || other.x < box.x || other.y < box.y || other.r > box.r || other.b > box.b)));
    if (free.length > 48) {
      free.sort((a, b) => (b.b - b.y) * (b.r - b.x) - (a.b - a.y) * (a.r - a.x));
      free.length = 48;
    }
  }
  return rectangles;
}

function* seeds(p, initial) {
  let ref = initial;
  const offers = [];
  const offer = rectangles => {
    if (!rectangles) return;
    if (p.toolbar && rectangles.some(r => r.width < p.toolbar)) {
      rectangles = allowToolbarWidth(rectangles, p.W, p.toolbar, p.gap);
    }
    const candidate = layout(p, rectangles);
    if (!candidate) return;
    offers.push(candidate);
    // These are optional warm starts. Bound their memory on a large wall.
    if (offers.length === 256) {
      offers.sort((a, b) => b.area - a.area);
      offers.length = 64;
    }
    if (compareReference(p, candidate, ref) > 0) ref = candidate;
  };
  const previousGraph = previousLayoutGraph(p);
  if (previousGraph) {
    const sizes = fairSizes(p, previousGraph, p.solo);
    if (sizes) offer(rectsFromBox(box(p, previousGraph, sizes), true));
  }
  for (const groups of arrangements(p.ratios)) {
    yield;
    for (const columns of [false, true]) for (const justified of [false, true]) {
      const c = pack(p.ratios, groups, p.W, p.H, p.bar, p.border, p.gap, columns, justified);
      if (c) offer(c.rectangles);
    }
  }
  const solo = soloFrames(p.ratios, p.W, p.H, p.bar, p.border);
  for (const c of mixedLayouts(p.ratios, solo, p.W, p.H, p.bar, p.border, p.gap)) {
    if (c) offer(c.rectangles);
    yield;
  }
  if (ref && p.n >= 8) {
    const recipes = p.n >= 12 && new Set(p.ratios).size > 1 ? 96 : 3;
    for (let order = 0; order < recipes; order++) {
      let low = ref.sorted[0], high = Math.min(...p.solo);
      for (let i = 0; i < 9 && high - low > 0.05; i++) {
        yield;
        const level = (low + high) / 2;
        const rectangles = packCommonScale(p, level, order);
        if (rectangles) { low = level; offer(rectangles); }
        else high = level;
      }
    }
  }
  return { ref, offers };
}

// An edge i→j requires that tile i precede tile j on this axis. Unassigned
// pairs are relaxed. Longest paths give the exact space required by a DAG.
function makeAxis(n, edges) {
  const next = Array.from({
      length: n
    }, () => []),
    indegree = Array(n).fill(0);
  for (const [a, b] of edges) {
    next[a].push(b);
    indegree[b]++;
  }
  const order = [];
  for (let i = 0; i < n; i++) if (!indegree[i]) order.push(i);
  for (let j = 0; j < order.length; j++) {
    for (const child of next[order[j]]) if (--indegree[child] === 0) order.push(child);
  }
  return order.length === n ? {
    edges,
    next,
    order
  } : null;
}

// A reference-search child adds constraints to one axis. Reuse the
// unchanged adjacency rows, but keep the original traversal's exact queue
// order (some numerical ties depend on which camera was seen first).
function extendReferenceAxis(axis, added) {
  const n = axis.next.length;
  if (!axis.initialDegrees) {
    const counts = Array(n).fill(0);
    for (const [, to] of axis.edges) counts[to]++;
    axis.initialDegrees = counts;
  }
  const initialDegrees = axis.initialDegrees.slice(), next = axis.next.slice();
  for (const [from, to] of added) {
    if (next[from] === axis.next[from]) next[from] = next[from].slice();
    next[from].push(to);
    initialDegrees[to]++;
  }
  const pending = initialDegrees.slice(), order = [];
  for (let i = 0; i < n; i++) if (!pending[i]) order.push(i);
  for (let j = 0; j < order.length; j++) {
    for (const child of next[order[j]]) if (--pending[child] === 0) order.push(child);
  }
  return order.length === n ? { edges: [...axis.edges, ...added], next, order, initialDegrees } : null;
}

// Orders implied by a path need not be repeated as explicit edges.
// Their transitive closure identifies identical geometric subproblems.
function closure(axis) {
  if (axis.reach) return axis.reach;
  if (axis.next.length <= 16) {
    const reach = new Uint16Array(axis.next.length);
    for (let t = axis.order.length - 1; t >= 0; t--) {
      const i = axis.order[t];
      for (const j of axis.next[i]) reach[i] |= (1 << j) | reach[j];
    }
    axis.reach = reach;
    return reach;
  }
  const reach = axis.next.map(() => 0n);
  for (let t = axis.order.length - 1; t >= 0; t--) {
    const i = axis.order[t];
    for (const j of axis.next[i]) reach[i] |= (1n << BigInt(j)) | reach[j];
  }
  axis.reach = reach;
  return reach;
}

const MAX_EQUIVALENT_GRAPHS = 2048;
// Each reachable-set row fits in one UTF-16 code unit on walls up to 16
// tiles. Keep more exact memo entries there without stringifying BigInts.
const MAX_COMPACT_EQUIVALENT_GRAPHS = 24576;

function visitedConstraints(graph, visited) {
  if (!visited) return false;
  // Same transitive orders mean the same separation constraints. A path
  // implies the direct order with at least the same gap, for every size.
  const compact = graph[0].next.length <= 16;
  const key = compact ? String.fromCharCode(...closure(graph[0]), ...closure(graph[1]))
    : graph.map(axis => closure(axis).map(value => value.toString(36)).join(",")).join("|");
  if (visited.has(key)) return true;
  if (visited.size < (compact ? MAX_COMPACT_EQUIVALENT_GRAPHS : MAX_EQUIVALENT_GRAPHS)) visited.add(key);
  return false;
}

function axisLengths(p, sizes, dim) {
  return sizes.map((s, i) => dim === 0 ? Math.max(p.toolbar, p.k[i] * s + p.edge)
    : Math.max(p.minimumHeight, s / p.k[i] + p.cap));
}

// The dense reference stage calls these constraints many times. Keep the
// same addition order and numerical comparisons as span(), but avoid callbacks
// and re-evaluating the same predecessor finish for each outgoing constraint.
function referenceSpan(p, axis, lengths, dim) {
  const n = p.n, extent = dim === 0 ? p.W : p.H;
  const early = Array(n).fill(0), late = Array(n);
  for (let i = 0; i < n; i++) late[i] = extent - lengths[i];
  const { order, next } = axis, gap = p.gap;
  for (let t = 0; t < n; t++) {
    const i = order[t], end = early[i] + lengths[i] + gap, successors = next[i];
    for (let a = 0; a < successors.length; a++) {
      const j = successors[a];
      early[j] = Math.max(early[j], end);
    }
  }
  for (let t = n - 1; t >= 0; t--) {
    const i = order[t], length = lengths[i], successors = next[i];
    let latest = late[i];
    for (let a = 0; a < successors.length; a++) latest = Math.min(latest, late[successors[a]] - length - gap);
    late[i] = latest;
  }
  const tolerance = EPS * Math.max(1, extent);
  let fits = true;
  for (let i = 0; i < n; i++) if (!(early[i] <= late[i] + tolerance)) { fits = false; break; }
  return { early, late, fits };
}

function span(p, axis, lengths, dim, radius, usePrevious) {
  if (p.referenceScratch && !usePrevious) return referenceSpan(p, axis, lengths, dim);
  const extent = dim === 0 ? p.W : p.H,
    n = p.n;
  const early = Array(n).fill(0),
    late = lengths.map(v => extent - v);
  if (usePrevious) for (let i = 0; i < n; i++) {
    if (!p.previous[i]) continue;
    const pos = p.previous[i][dim] * extent - lengths[i] / 2;
    early[i] = Math.max(0, pos - radius * extent);
    late[i] = Math.min(late[i], pos + radius * extent);
  }
  for (const i of axis.order) for (const j of axis.next[i]) {
    early[j] = Math.max(early[j], early[i] + lengths[i] + p.gap);
  }
  for (let t = n - 1; t >= 0; t--) {
    const i = axis.order[t];
    for (const j of axis.next[i]) late[i] = Math.min(late[i], late[j] - lengths[i] - p.gap);
  }
  return {
    early,
    late,
    fits: early.every((v, i) => v <= late[i] + EPS * Math.max(1, extent))
  };
}

function box(p, graph, sizes, radius = 0, usePrevious = false) {
  const floor = p.referenceScratch?.floor;
  const widths = floor?.sizes === sizes ? floor.widths : axisLengths(p, sizes, 0),
    heights = floor?.sizes === sizes ? floor.heights : axisLengths(p, sizes, 1);
  const x = span(p, graph[0], widths, 0, radius, usePrevious);
  const y = span(p, graph[1], heights, 1, radius, usePrevious);
  return {
    x,
    y,
    widths,
    heights,
    fits: x.fits && y.fits
  };
}

function boundsAt(p, b) {
  return p.k.map((k, i) => Math.min((b.widths[i] + b.x.late[i] - b.x.early[i] - p.edge) / k, (b.heights[i] + b.y.late[i] - b.y.early[i] - p.cap) * k));
}

function rectsFromBox(b, center) {
  return b.widths.map((width, i) => ({
    x: center ? (b.x.early[i] + b.x.late[i]) / 2 : b.x.early[i],
    y: center ? (b.y.early[i] + b.y.late[i]) / 2 : b.y.early[i],
    width,
    height: b.heights[i]
  }));
}

function nearestBox(p, graph, sizes, maxRadius = Infinity) {
  let best = box(p, graph, sizes);
  if (!best.fits) return null;
  if (!p.previous.some(Boolean)) return {
    best,
    lowerRadius: 0
  };
  const zero = box(p, graph, sizes, 0, true);
  if (zero.fits) return {
    best: zero,
    lowerRadius: 0
  };
  let high = movement(p, rectsFromBox(best, true)),
    low = 0;
  if (maxRadius < high) {
    best = box(p, graph, sizes, maxRadius, true);
    if (!best.fits) return null;
    high = maxRadius;
  }
  for (let pass = 0; pass < 48; pass++) {
    const mid = (low + high) / 2,
      candidate = box(p, graph, sizes, mid, true);
    if (candidate.fits) {
      high = mid;
      best = candidate;
    } else low = mid;
  }
  return {
    best,
    lowerRadius: low
  };
}

function positioned(p, graph, sizes) {
  const nearest = nearestBox(p, graph, sizes);
  return nearest ? layout(p, rectsFromBox(nearest.best, true)) : null;
}

// At a trial water level each active tile has the same s. A longest path
// gives a supporting affine bound in that level, including toolbar breakpoints.
function waterCut(p, axis, values, active, dim, level) {
  const n = p.n,
    extent = dim === 0 ? p.W : p.H;
  // Pure scalar result; no reference to these arrays escapes waterCut.
  const scratch = p.referenceScratch;
  const start = scratch ? scratch.start.fill(0) : Array(n).fill(0),
    slope = scratch ? scratch.slope.fill(0) : Array(n).fill(0);
  const scales = scratch?.scales[dim];
  const chrome = dim === 0 ? p.edge : p.cap, pad = dim === 0 ? p.toolbar : p.minimumHeight;
  const cutoff = extent + EPS * Math.max(1, extent);
  let limit = level;
  for (const i of axis.order) {
    const k = scales ? scales[i] : dim === 0 ? p.k[i] : 1 / p.k[i];
    const natural = k * values[i] + chrome,
      end = start[i] + Math.max(pad, natural);
    const derivative = slope[i] + (active[i] && natural >= pad ? k : 0);
    if (end > cutoff) {
      if (!derivative) return -Infinity;
      limit = Math.min(limit, level - (end - extent) / derivative);
    }
    for (const j of axis.next[i]) {
      const pos = end + p.gap;
      if (pos > start[j] || pos === start[j] && derivative > slope[j]) {
        start[j] = pos;
        slope[j] = derivative;
      }
    }
  }
  return limit;
}

function fairSizes(p, graph, limits, incumbent = null) {
  const active = Array(p.n).fill(true),
    values = Array(p.n).fill(0);
  let remaining = p.n,
    previous = 0,
    tied = Boolean(incumbent),
    rank = 0;
  while (remaining) {
    let level = Infinity;
    for (let i = 0; i < p.n; i++) if (active[i]) level = Math.min(level, limits[i]);
    for (;;) {
      for (let i = 0; i < p.n; i++) if (active[i]) values[i] = level;
      const cut = Math.min(waterCut(p, graph[0], values, active, 0, level), waterCut(p, graph[1], values, active, 1, level));
      if (cut <= 0 || compareNumber(cut, previous) < 0) return null;
      if (cut >= level) break;
      level = cut;
    }
    const b = box(p, graph, values);
    if (!b.fits) return null;
    const caps = boundsAt(p, b).map((s, i) => Math.min(s, limits[i]));
    // A blocked tile cannot grow even when the other active tiles stay put.
    // Convexity and downward closure make progressive filling leximin on this graph.
    let first = -1;
    for (let i = 0; i < p.n; i++) if (active[i] && (first < 0 || caps[i] < caps[first])) first = i;
    for (let i = 0; i < p.n; i++) if (active[i] && (i === first || compareNumber(caps[i], level) <= 0)) {
      if (tied) {
        // The remaining water levels cannot change this sorted prefix.
        // Only prune a strict loss; preserve every equal prefix and ID tie.
        const order = compareNumber(level, incumbent[rank++]);
        if (order < 0) return null;
        if (order > 0) tied = false;
      }
      active[i] = false;
      remaining--;
    }
    previous = level;
  }
  return values;
}

const orderCount = [0, 1, 1, 2, 1, 2, 2, 3, 1, 2, 2, 3, 2, 3, 3, 4];

function possibleOrders(p, b, i, j) {
  const tx = EPS * Math.max(1, p.W), ty = EPS * Math.max(1, p.H);
  return (b.x.early[i] + b.widths[i] + p.gap <= b.x.late[j] + tx ? 1 : 0)
    | (b.x.early[j] + b.widths[j] + p.gap <= b.x.late[i] + tx ? 2 : 0)
    | (b.y.early[i] + b.heights[i] + p.gap <= b.y.late[j] + ty ? 4 : 0)
    | (b.y.early[j] + b.heights[j] + p.gap <= b.y.late[i] + ty ? 8 : 0);
}

function forcedOrders(p, graph, lower, b) {
  if (!b.fits) return null;
  // All further sizes are >= lower. If a pair can separate in only one
  // direction at lower, every feasible descendant must use that direction.
  // Batch the implications; both axes may tighten each other on the next pass.
  for (;;) {
    const edges = [[], []];
    const reach = p.searchBits ? graph.map(closure) : null;
    for (let i = 0; i < p.n; i++) for (let j = i + 1; j < p.n; j++) {
      if (reach && (reach[0][i] & p.searchBits[j] || reach[0][j] & p.searchBits[i]
        || reach[1][i] & p.searchBits[j] || reach[1][j] & p.searchBits[i])) continue;
      const mask = possibleOrders(p, b, i, j);
      if (!mask) return null;
      if (orderCount[mask] !== 1) continue;
      const dim = mask < 4 ? 0 : 1;
      const [a, c] = mask === 1 || mask === 4 ? [i, j] : [j, i];
      if (!graph[dim].next[a].includes(c)) edges[dim].push([a, c]);
    }
    if (!edges[0].length && !edges[1].length) return { graph, b };
    graph = graph.map((axis, dim) => !edges[dim].length ? axis
      : p.referenceScratch ? extendReferenceAxis(axis, edges[dim]) : makeAxis(p.n, [...axis.edges, ...edges[dim]]));
    if (graph.some(axis => !axis)) return null;
    b = box(p, graph, lower);
    if (!b.fits) return null;
  }
}

function collision(p, rects, lowerBox) {
  const tol = EPS * Math.max(1, p.W, p.H);
  let result = null,
    severity = 0, alternatives = Infinity;
  for (let i = 0; i < p.n; i++) for (let j = i + 1; j < p.n; j++) {
    const a = rects[i],
      b = rects[j];
    const dx = Math.min(a.x + a.width + p.gap - b.x, b.x + b.width + p.gap - a.x);
    const dy = Math.min(a.y + a.height + p.gap - b.y, b.y + b.height + p.gap - a.y);
    if (dx > tol && dy > tol) {
      const options = lowerBox ? orderCount[possibleOrders(p, lowerBox, i, j)] : 4;
      if (options < alternatives || (options === alternatives && dx * dy > severity)) {
        severity = dx * dy;
        alternatives = options;
        result = [i, j];
      }
    }
  }
  return result;
}

function* children(p, graph, pair, mirror, lowerBox) {
  const [i, j] = pair;
  for (let dim = 0; dim < 2; dim++) {
    // Reflection about either empty axis preserves every achievable size.
    const variations = mirror && !graph[dim].edges.length ? [[i, j]] : [[i, j], [j, i]];
    for (const edge of variations) {
      if (lowerBox) {
        const span = dim ? lowerBox.y : lowerBox.x;
        const lengths = dim ? lowerBox.heights : lowerBox.widths;
        const [a, b] = edge;
        // If the earliest finish is later than the latest start even at
        // these lower sizes, larger pictures cannot make this order fit.
        const tolerance = EPS * Math.max(1, dim ? p.H : p.W);
        if (span.early[a] + lengths[a] + p.gap > span.late[b] + tolerance) continue;
      }
      const axis = p.referenceScratch ? extendReferenceAxis(graph[dim], [edge]) : makeAxis(p.n, [...graph[dim].edges, edge]);
      if (axis) {
        const g = graph.slice();
        g[dim] = axis;
        yield g;
      }
    }
  }
}

// Partition possible starts into strips narrower than the smallest tile plus
// its gap. All tiles starting in one horizontal strip must fit side by side.
// This necessary capacity bound often proves regular large walls at the root.
function capacityCaps(p, lower) {
  const widths = axisLengths(p, lower, 0),
    heights = axisLengths(p, lower, 1);
  // Adding one gap to the right and bottom of each rectangle keeps it
  // disjoint from the others inside (W+gap) × (H+gap).
  const paddedCanvas = (p.W + p.gap) * (p.H + p.gap);
  const paddedAreas = widths.map((w, i) => (w + p.gap) * (heights[i] + p.gap));
  const paddedSpare = paddedCanvas - paddedAreas.reduce((sum, area) => sum + area, 0)
    + EPS * paddedCanvas * Math.max(1, p.n);
  if (paddedSpare < 0) return null;
  const slots = (extent, lengths) => Math.floor((extent + p.gap + EPS * Math.max(1, extent)) / (Math.min(...lengths) + p.gap));
  const cols = slots(p.W, widths),
    rows = slots(p.H, heights);
  if (cols * rows < p.n) return null;
  function perTile(extent, lengths, sameStrip) {
    const count = Math.max(0, sameStrip - 1);
    if (!count) return Array(p.n).fill(extent);
    const sorted = [...lengths].sort(ascending);
    const used = sorted.slice(0, count).reduce((sum, value) => sum + value + p.gap, 0);
    return lengths.map(length => extent - used - Math.max(0, sorted[count] - length));
  }
  const w = perTile(p.W, widths, p.n - cols * (rows - 1));
  const h = perTile(p.H, heights, p.n - rows * (cols - 1));
  const xChrome = p.edge + p.gap, yChrome = p.cap + p.gap;
  const caps = p.k.map((k, i) => {
    const allowance = paddedAreas[i] + paddedSpare;
    const linear = k * yChrome + xChrome / k;
    const surplus = Math.max(0, allowance - xChrome * yChrome);
    // The positive root of s² + linear*s + xChrome*yChrome <= allowance.
    // Min tile dimensions can only increase the true footprint.
    const denominator = linear + Math.sqrt(linear * linear + 4 * surplus);
    const areaCap = denominator > 0 ? 2 * surplus / denominator : Infinity;
    return Math.min((w[i] - p.edge) / k, (h[i] - p.cap) * k, areaCap);
  });
  return caps.some((s, i) => compareNumber(s, lower[i]) < 0) ? null : caps;
}

// If every pair is forced onto one axis, all orders have identical size constraints.
function sizeGraph(p, root, lower) {
  if (p.n < 2) return root;
  for (let dim = 0; dim < 2; dim++) {
    const lengths = axisLengths(p, lower, dim).sort(ascending);
    if (compareNumber(lengths[0] + lengths[1] + p.gap, dim ? p.H : p.W) <= 0) continue;
    const edges = p.ids.slice(1).map((id, i) => [p.ids[i], id]);
    const graph = root.slice();
    graph[1 - dim] = makeAxis(p.n, edges);
    return graph;
  }
  return root;
}

function* referenceSearch(p, graph, state) {
  yield;
  // Drop branches that cannot even match the incumbent's smallest area.
  const level = state.ref.sorted[0];
  const scratch = p.referenceScratch;
  if (scratch && scratch.floor?.level !== level) {
    const sizes = Array(p.n).fill(level);
    scratch.floor = { level, sizes, widths: axisLengths(p, sizes, 0), heights: axisLengths(p, sizes, 1) };
  }
  const lower = scratch?.floor.sizes ?? Array(p.n).fill(level);
  const forced = forcedOrders(p, graph, lower, box(p, graph, lower));
  if (!forced) return;
  graph = forced.graph;
  if (visitedConstraints(graph, state.referenceSeen)) return;
  const sizes = fairSizes(p, graph, state.refCaps, p.searchBits ? state.ref.sorted : null);
  if (!sizes) return;
  const bound = {
    sizes,
    sorted: sizes.slice().sort(ascending)
  };
  if (compareReference(p, bound, state.ref) <= 0) return;
  const b = box(p, graph, sizes),
    rects = rectsFromBox(b, false);
  const conflict = collision(p, rects, forced.b);
  if (!conflict) {
    const c = layout(p, rects);
    if (c && compareReference(p, c, state.ref) > 0) {
      if (p.searchBits && compareNumber(c.sorted[0], state.ref.sorted[0]) > 0) {
        const caps = capacityCaps(p, Array(p.n).fill(c.sorted[0]));
        if (caps) state.refCaps = caps.map((value, i) => Math.min(value, state.refCaps[i]));
      }
      state.ref = c;
    }
    return;
  }
  for (const child of children(p, graph, conflict, true, forced.b)) yield* referenceSearch(p, child, state);
}

function unresolved(p, graph) {
  const reach = graph.map(closure);
  for (let i = 0; i < p.n; i++) for (let j = i + 1; j < p.n; j++) {
    const a = p.searchBits?.[i] ?? (1 << i), b = p.searchBits?.[j] ?? (1 << j);
    if (!reach.some(m => (m[i] & b) || (m[j] & a))) return [i, j];
  }
  return null;
}

// The outer-size sum on a longest path is an exact separation oracle.
// Where a toolbar sets the width, that summand is locally constant. Each
// returned affine inequality is valid everywhere, including across that kink.
function violatedPlane(p, graph, sizes) {
  for (let d = 0; d < 2; d++) {
    const axis = graph[d],
      lengths = axisLengths(p, sizes, d),
      extent = d === 0 ? p.W : p.H;
    const start = Array(p.n).fill(0),
      parent = Array(p.n).fill(-1);
    const minimum = d ? p.minimumHeight : p.toolbar;
    for (const i of axis.order) {
      const end = start[i] + lengths[i];
      if (end > extent + EPS * Math.max(1, extent)) {
        const a = Array(p.n).fill(0);
        let budget = extent;
        for (let j = i; j !== -1; j = parent[j]) {
          if (j !== i) budget -= p.gap;
          const coefficient = d === 0 ? p.k[j] : 1 / p.k[j], chrome = d === 0 ? p.edge : p.cap;
          if (sizes[j] * coefficient + chrome < minimum) budget -= minimum;
          else { a[j] = coefficient; budget -= chrome; }
        }
        return {
          a,
          b: budget
        };
      }
      for (const j of axis.next[i]) if (end + p.gap > start[j]) {
        start[j] = end + p.gap;
        parent[j] = i;
      }
    }
  }
  return null;
}

// Solve a small square system with partial pivoting. Singular combinations
// do not identify a vertex. All points are rechecked against the inequalities.
function intersection(planes) {
  const n = planes.length,
    m = planes.map(c => [...c.a, c.b]);
  for (let col = 0; col < n; col++) {
    let pivot = col;
    for (let row = col + 1; row < n; row++) if (Math.abs(m[row][col]) > Math.abs(m[pivot][col])) pivot = row;
    if (Math.abs(m[pivot][col]) <= Number.EPSILON * 8) return null;
    [m[pivot], m[col]] = [m[col], m[pivot]];
    const divisor = m[col][col];
    for (let k = col; k <= n; k++) m[col][k] /= divisor;
    for (let row = 0; row < n; row++) if (row !== col) {
      const f = m[row][col];
      for (let k = col; k <= n; k++) m[row][k] -= f * m[col][k];
    }
  }
  return m.map(row => row[n]);
}

function recordTrade(p, candidate, state) {
  const scored = scoreTrade(candidate, state.ref);
  if (!scored) return;
  const order = compareTrade(p, scored, state.best);
  if (order < 0) return;
  if (order > 0) state.ties.clear();
  // Reoptimize positions, including reflections, for each tied size vector.
  const key = scored.sizes.join(",");
  state.ties.set(key, scored.sizes);
  if (order > 0 || compareNumber(scored.distance, state.best.distance) < 0) {
    state.best = scored;
    state.revision++;
  }
}

function swapFrameIdentity(p, candidate, i, j) {
  const rectangles = candidate.rectangles.slice(), sizes = candidate.sizes.slice();
  [rectangles[i], rectangles[j]] = [rectangles[j], rectangles[i]];
  [sizes[i], sizes[j]] = [sizes[j], sizes[i]];
  return { ...candidate, sizes, rectangles, distance: movement(p, rectangles) };
}

function referencePriorityDonor(p, ref) {
  const i = p.priority;
  if (i < 0) return -1;
  let donor = i;
  for (const j of p.ids) {
    if (p.ratios[i] === p.ratios[j] && compareNumber(ref.sizes[j], ref.sizes[donor]) > 0) donor = j;
  }
  return donor === i ? -1 : donor;
}

function record(p, candidate, state) {
  if (!candidate || compareNumber(candidate.area, state.best.area) < 0) return;
  recordTrade(p, candidate, state);
  const i = p.priority;
  if (i < 0) return;
  for (let j = 0; j < p.n; j++) {
    if (p.ratios[i] !== p.ratios[j] || compareNumber(candidate.sizes[j], candidate.sizes[i]) <= 0) continue;
    // Giving an existing bigger slot to the same picture shape costs no
    // space. In particular this resolves identical-shape seeds immediately.
    // Validate the trade again: the reference belongs to each camera ID,
    // even when two cameras have the same aspect ratio.
    recordTrade(p, swapFrameIdentity(p, candidate, i, j), state);
  }
}

function* polytopeMax(p, graph, lower, upper, state) {
  // Enumerate vertices without mixing opposing coordinate bounds in a linear
  // system. With k independent tight path cuts, pin n-k coordinates to their
  // bounds and solve the k×k system on the remaining coordinates. This covers
  // the same vertices and skips singular/lower-area box corners early.
  const free = [];
  for (let i = 0; i < p.n; i++) if (compareNumber(upper[i], lower[i]) > 0) free.push(i);
  const m = free.length;
  if (!m) {
    record(p, positioned(p, graph, lower), state);
    return;
  }
  const lo = free.map(i => lower[i]), hi = free.map(i => upper[i]);
  const penalties = hi.map((s, j) => s * s - lo[j] * lo[j]);
  const upperArea = sumArea(upper);
  const cuts = [], active = new Set(free), values = lo.slice();
  const keys = new Set();
  function* checkVertex() {
    yield;
    const sizes = lower.slice();
    free.forEach((i, j) => { sizes[i] = values[j]; });
    if (compareNumber(sumArea(sizes), state.best.area) < 0) return;
    for (const c of cuts) {
      let sum = 0;
      for (let j = 0; j < m; j++) sum += c.a[j] * values[j];
      if (compareNumber(sum, c.b) > 0) return;
    }
    const violation = violatedPlane(p, graph, sizes);
    if (!violation) {
      record(p, positioned(p, graph, sizes), state);
      return;
    }
    let budget = violation.b;
    for (let i = 0; i < p.n; i++) if (!active.has(i)) budget -= violation.a[i] * lower[i];
    const a = free.map(id => violation.a[id]);
    const key = a.join(",") + "|" + budget;
    if (!keys.has(key)) {
      keys.add(key);
      cuts.push({
        a,
        b: budget
      });
    }
  }
  // Try upper bounds first to establish a useful incumbent quickly.
  function* pinned(keep, j, area, apply) {
    if (compareNumber(area, state.best.area) < 0) return;
    if (j === m) {
      yield* apply();
      return;
    }
    if (keep.has(j)) {
      yield* pinned(keep, j + 1, area, apply);
    } else {
      values[j] = hi[j];
      yield* pinned(keep, j + 1, area, apply);
      values[j] = lo[j];
      yield* pinned(keep, j + 1, area - penalties[j], apply);
    }
  }
  yield* pinned(new Set(), 0, upperArea, checkVertex);

  const selected = [], floating = [];
  function* chooseCoordinates(from, left) {
    if (left) {
      for (let j = from; j <= m - left; j++) {
        if (!selected.some(c => c.a[j] !== 0)) continue;
        floating.push(j);
        yield* chooseCoordinates(j + 1, left - 1);
        floating.pop();
      }
      return;
    }
    const keep = new Set(floating);
    const rows = selected.map(c => floating.map(j => c.a[j]));
    yield* pinned(keep, 0, upperArea, function* () {
      yield;
      const solution = intersection(selected.map((c, i) => {
        let b = c.b;
        for (let j = 0; j < m; j++) if (!keep.has(j)) b -= c.a[j] * values[j];
        return { a: rows[i], b };
      }));
      if (!solution || !solution.every((v, i) => finite(v) && compareNumber(v, lo[floating[i]]) >= 0
        && compareNumber(v, hi[floating[i]]) <= 0)) return;
      floating.forEach((j, i) => { values[j] = Math.max(lo[j], Math.min(hi[j], solution[i])); });
      yield* checkVertex();
    });
  }
  function* chooseCuts(from, left, ceiling) {
    if (!left) {
      yield* chooseCoordinates(0, selected.length);
      return;
    }
    for (let i = from; i <= ceiling - left; i++) {
      selected.push(cuts[i]);
      yield* chooseCuts(i + 1, left - 1, ceiling);
      selected.pop();
    }
  }
  // Every new vertex must use a new cut. Enumerate each combination under
  // its largest cut index, including cuts discovered further in the search.
  for (let last = 0; last < cuts.length; last++) {
    selected.push(cuts[last]);
    for (let count = 1; count <= m && count <= last + 1; count++) {
      yield* chooseCuts(0, count - 1, last);
    }
    selected.pop();
  }
}

function* areaSearch(p, graph, lower, globalCaps, state, seen = null) {
  yield;
  const forced = forcedOrders(p, graph, lower, box(p, graph, lower));
  if (!forced) return;
  graph = forced.graph;
  if (visitedConstraints(graph, seen)) return;
  const b = forced.b;
  const upper = boundsAt(p, b).map((s, i) => Math.min(s, globalCaps[i]));
  if (compareNumber(Math.min(p.W * p.H, sumArea(upper)), state.best.area) < 0) return;
  const high = box(p, graph, upper);
  if (high.fits) {
    const rects = rectsFromBox(high, false),
      conflict = collision(p, rects, b);
    if (!conflict) {
      record(p, layout(p, rects), state);
      return;
    }
    for (const child of children(p, graph, conflict, true, b)) yield* areaSearch(p, child, lower, globalCaps, state, seen);
    return;
  }
  const pair = collision(p, rectsFromBox(b, false), b) || unresolved(p, graph);
  if (pair) {
    for (const child of children(p, graph, pair, true, b)) yield* areaSearch(p, child, lower, globalCaps, state, seen);
  } else yield* polytopeMax(p, graph, lower, upper, state);
}

// Minimize the largest normalized displacement of a previously visible center.
// At fixed sizes the per-axis intervals are difference constraints. If the
// relaxed optimum overlaps, branching on that pair covers all legal placements.
function* placeSearch(p, graph, sizes, state) {
  yield;
  const nearest = nearestBox(p, graph, sizes, state.best.distance);
  if (!nearest || compareNumber(nearest.lowerRadius, state.best.distance) >= 0) return;
  const rects = rectsFromBox(nearest.best, true),
    pair = collision(p, rects);
  if (!pair) {
    const candidate = scoreTrade(layout(p, rects), state.ref);
    if (candidate && compareTrade(p, candidate, state.best) >= 0 && compareNumber(candidate.distance, state.best.distance) < 0) state.best = candidate;
    return;
  }
  for (const child of children(p, graph, pair, false)) yield* placeSearch(p, child, sizes, state);
}

function output(p, candidate, ref, status, upperArea, referenceComplete) {
  const sorted = p.items.map((item, i) => ({
    item, rect: candidate.rectangles[i], size: candidate.sizes[i], base: ref.sizes[i],
  })).sort((a, b) => a.item.index - b.item.index);
  return {
    status, referenceComplete, area: candidate.area, upperArea, coverage: candidate.area / (p.W * p.H),
    frames: sorted.map(({ item, size, base }) => ({
      id: item.id, cameraId: item.camera, videoArea: size ** 2,
      referenceArea: referenceComplete ? base ** 2 : null,
      ratio: referenceComplete ? (size / base) ** 2 : null,
    })),
    tiles: sorted.map(({ item, rect }) => ({
      ...item.tile, xPct: rect.x / p.W, yPct: rect.y / p.H,
      wPct: rect.width / p.W, hPct: rect.height / p.H,
    })),
  };
}

function noLayout(status, tiles) {
  return { status, tiles, referenceComplete: false, area: 0, upperArea: null, coverage: 0, frames: [] };
}

// The UI can ask for a geometry-only first paint without entering the search.
export function previewFrameLayout(tiles, cameras, bounds, options = {}) {
  const p = prepare(tiles, cameras, bounds, options);
  if (!p?.feasible) return null;
  const grid = gridStart(p);
  return grid && output(p, grid, grid, "preview", p.W * p.H, false);
}

// Empty yields are cancellation/scheduling points. Only a complete reference
// can produce an accepted trade. All bounds here use floating-point CSS pixels.
export function* frameLayoutSearch(tiles, cameras, bounds, options = {}) {
  if (!tiles?.length) return noLayout("empty", tiles);
  const p = prepare(tiles, cameras, bounds, options);
  if (!p) return noLayout("hidden", tiles);
  if (!p.feasible) return noLayout("infeasible", tiles);
  // On small walls book-keeping costs more than the repeated search.
  p.searchBits = p.n >= 8 ? Array.from({ length: p.n }, (_, i) => p.n <= 16 ? 1 << i : 1n << BigInt(i)) : null;

  const fieldArea = p.W * p.H;
  const grid = gridStart(p);
  if (grid) yield output(p, grid, grid, "preview", fieldArea, false);
  const axis = makeAxis(p.n, []), root = [axis, axis];
  if (grid && p.n === 1) {
    const fitted = positioned(p, root, p.solo) ?? grid;
    return output(p, fitted, fitted, "optimal-numeric", fitted.area, true);
  }

  const { ref, offers } = yield* seeds(p, grid);
  if (!ref) return noLayout("infeasible", tiles);
  if (ref !== grid) yield output(p, ref, ref, "preview", fieldArea, false);
  const floor = Array(p.n).fill(ref.sorted[0]);
  const state = {
    ref, refCaps: capacityCaps(p, floor) ?? p.solo, referenceSeen: p.searchBits ? new Set() : null,
    best: null, ties: new Map(), revision: 0,
  };
  p.referenceScratch = p.searchBits ? {
    start: Array(p.n).fill(0), slope: Array(p.n).fill(0),
    scales: [p.k, p.k.map(root => 1 / root)],
  } : null;
  yield* referenceSearch(p, sizeGraph(p, root, floor), state);
  p.referenceScratch = null;
  state.referenceSeen = null; // The independent trade search does not need these keys.
  const donor = referencePriorityDonor(p, state.ref);
  // In a shape class the canonical reference's ID tie is arbitrary: trading
  // labels preserves the entire sorted reference and bijects all admissible
  // layouts (including their per-camera 90% / 125% constraints).
  if (donor >= 0) state.ref = swapFrameIdentity(p, state.ref, p.priority, donor);
  state.best = { ...state.ref, relative: Array(p.n).fill(1) };
  state.ties.set("reference", state.ref.sizes);
  for (const candidate of offers) {
    record(p, donor >= 0 ? swapFrameIdentity(p, candidate, p.priority, donor) : candidate, state);
  }
  yield output(p, state.best, state.ref, "feasible", fieldArea, true);

  // Leximin is Pareto maximal. Every admissible size vector other than the
  // reference therefore needs at least one winner meeting the gain threshold.
  let revision = state.revision;
  for (const winner of p.ids) {
    const lower = state.ref.sizes.map((size, i) => size * Math.sqrt(i === winner ? GAIN : RETAIN));
    if (lower.some((s, i) => compareNumber(s, p.solo[i]) > 0)) continue;
    const caps = capacityCaps(p, lower);
    if (!caps) continue;
    const seen = p.searchBits ? new Set() : null;
    for (const step of areaSearch(p, sizeGraph(p, root, lower), lower, caps, state, seen)) {
      if (revision !== state.revision) {
        revision = state.revision;
        yield output(p, state.best, state.ref, "feasible", fieldArea, true);
      } else yield step;
    }
  }
  if (p.previous.some(Boolean) && state.best.distance > 0) {
    yield output(p, state.best, state.ref, "area-optimal", state.best.area, true);
    for (const sizes of state.ties.values()) {
      if (compareNumber(state.best.distance, 0) === 0) break;
      yield* placeSearch(p, root, sizes, state);
    }
  }
  return output(p, state.best, state.ref, "optimal-numeric", state.best.area, true);
}

export function solveFrameLayout(tiles, cameras, bounds, options) {
  const search = frameLayoutSearch(tiles, cameras, bounds, options);
  let step;
  do { step = search.next(); } while (!step.done);
  return step.value;
}

export function fitCameraFrames(tiles, cameras, bounds, options) {
  return solveFrameLayout(tiles, cameras, bounds, options).tiles;
}

export function sameFrameLayout(a, b) {
  return a.length === b.length && a.every((tile, i) => tile.id === b[i].id &&
    ["xPct", "yPct", "wPct", "hPct"].every(key => Math.abs(tile[key] - b[i][key]) < 0.000001));
}
