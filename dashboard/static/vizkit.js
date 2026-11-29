/* Regalia visualization kit: runs inside the quest guide's sandboxed viz frame.

   The guide answers "visualize X" with a ```viz block of JavaScript written
   against these globals (the contract is spelled out in QUEST_GUIDE_SYSTEM in
   app.py; keep the two in step):

     plane({x, y, height, equal})        coordinate plane → P.fn P.param P.point
                                         P.vector P.segment P.line P.polygon
                                         P.circle P.area P.grid P.text
     diagram({height})                   600-wide pixel canvas → D.box D.arrow
                                         D.text D.circle D.array D.graph
     slider toggle choice button drag    controls; each returns a getter
     draw(fn)                            redraws on every control change
     animate(fn, {duration, loop})       fn(t) with play/pause and a scrubber
     note readout tex fmt color          captions, live numbers, KaTeX, palette

   Shapes drawn inside draw()/animate() are cleared before each redraw; shapes
   drawn outside them stay. The page passes the theme in VIZ_THEME and the
   frame's id in VIZ_ID; the frame reports its height and any error to the
   page with postMessage. Plain d3 (v7) is available for anything else. */
(function () {
  'use strict';
  const T = window.VIZ_THEME || {};
  const ID = window.VIZ_ID || '';
  const W = 600;
  const PAL = T.palette || ['#e7c59a', '#7fb2ff', '#6fbf8a', '#ff8a80', '#c3a6ff', '#ededed'];
  const NAMED = { accent: PAL[0], amber: PAL[0], blue: PAL[1], green: PAL[2], red: PAL[3],
                  purple: PAL[4], text: T.text || PAL[5], muted: T.muted || '#a1a1a1',
                  faint: T.faint || '#888', border: T.border || '#2e2e2e' };
  const stage = document.getElementById('stage');
  const controls = document.getElementById('controls');
  const surfaces = [];
  const draws = [];
  let inDraw = false, queued = false, failed = false;

  function post(msg) {
    try { parent.postMessage(Object.assign({ regaliaViz: ID }, msg), '*'); } catch (e) { /* detached */ }
  }
  function fail(err) {
    if (failed) return;
    failed = true;
    setTimeout(postHeight, 0);
    const text = String((err && (err.message || err)) || 'Unknown error').slice(0, 400);
    const box = document.createElement('div');
    box.className = 'viz-err';
    box.textContent = 'This visualization failed: ' + text;
    document.body.appendChild(box);
    post({ error: text });
  }
  window.addEventListener('error', e => fail(e.error || e.message));
  window.addEventListener('unhandledrejection', e => fail(e.reason));
  window.addEventListener('message', e => {
    if (e.source === parent && e.data && e.data.regaliaVizFull != null) {
      document.body.classList.toggle('full', !!e.data.regaliaVizFull);
      if (!e.data.regaliaVizFull) { lastH = 0; postHeight(); }
    }
  });

  function color(c, i) {
    if (c == null) return PAL[(i || 0) % PAL.length];
    if (typeof c === 'number') return PAL[((c % PAL.length) + PAL.length) % PAL.length];
    return NAMED[c] || c;
  }
  function escHtml(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  // Text with $…$ / $$…$$ typeset by KaTeX; everything else escaped.
  function tex(s) {
    const str = String(s == null ? '' : s);
    if (!window.katex || str.indexOf('$') < 0) return escHtml(str);
    return str.split(/(\$\$[\s\S]+?\$\$|\$[^$]+?\$)/g).map(part => {
      const disp = /^\$\$[\s\S]+\$\$$/.test(part);
      if (!disp && !/^\$[^$]+\$$/.test(part)) return escHtml(part);
      const body = disp ? part.slice(2, -2) : part.slice(1, -1);
      try { return katex.renderToString(body, { displayMode: disp, throwOnError: false, strict: 'ignore' }); }
      catch (e) { return escHtml(part); }
    }).join('');
  }
  function fmt(x, d) {
    if (typeof x !== 'number') return String(x);
    if (!isFinite(x)) return x > 0 ? '∞' : x < 0 ? '−∞' : 'undefined';
    const r = Number(x.toFixed(d == null ? 2 : d));
    return (Object.is(r, -0) ? 0 : r).toString().replace('-', '−');
  }

  function redraw() {
    if (queued) return;
    queued = true;
    Promise.resolve().then(runDraws);
  }
  function runDraws() {
    queued = false;
    if (failed) return;
    surfaces.forEach(s => s.clearDynamic());
    inDraw = true;
    try { draws.forEach(fn => fn()); }
    catch (e) { fail(e); }
    finally { inDraw = false; }
    postHeight();
  }
  // The page sizes the frame to its content. Measured on every redraw and
  // load as well as by ResizeObserver, which a hidden frame may never get.
  let lastH = 0;
  function postHeight() {
    if (document.body.classList.contains('full')) return;
    const h = Math.ceil(document.body.getBoundingClientRect().height);
    if (h && h !== lastH) { lastH = h; post({ h }); }
  }
  function draw(fn) {
    if (typeof fn !== 'function') throw new Error('draw() takes a function');
    draws.push(fn);
    inDraw = true;
    try { fn(); } finally { inDraw = false; }
    return fn;
  }

  // ── Surfaces ────────────────────────────────────────────────────────────
  // An SVG in a W×H viewBox with an HTML label overlay positioned in percent,
  // so both scale together. Two layers each: static (drawn outside draw())
  // and dynamic (cleared before every redraw).
  function surface(H, clipped) {
    const wrap = document.createElement('div');
    wrap.className = 'viz-surface';
    wrap.style.setProperty('--ar', (W / H).toFixed(4));
    stage.appendChild(wrap);
    const svg = d3.select(wrap).append('svg').attr('viewBox', `0 0 ${W} ${H}`)
      .attr('preserveAspectRatio', 'xMidYMid meet');
    const cid = 'clip' + Math.random().toString(36).slice(2);
    svg.append('clipPath').attr('id', cid).append('rect').attr('width', W).attr('height', H);
    const base = svg.append('g');
    const body = svg.append('g').attr('clip-path', clipped ? `url(#${cid})` : null);
    const gs = body.append('g'), gd = body.append('g');
    const handles = svg.append('g');
    const ls = document.createElement('div'), ld = document.createElement('div');
    ls.className = ld.className = 'viz-labels';
    wrap.append(ls, ld);
    const s = {
      wrap, svg, base, handles, W, H,
      g() { return inDraw ? gd : gs; },
      labels() { return inDraw ? ld : ls; },
      clearDynamic() { gd.selectAll('*').remove(); ld.textContent = ''; },
      label(px, py, text, o) {
        if (text == null || text === '' || px < -20 || px > W + 20 || py < -20 || py > H + 20) return;
        const el = document.createElement('div');
        el.className = 'viz-label' + (o && o.center ? ' c' : py < 22 ? ' below' : '');
        el.style.left = (px / W * 100) + '%';
        el.style.top = (py / H * 100) + '%';
        if (o && o.color) el.style.color = o.color;
        el.innerHTML = tex(text);
        s.labels().appendChild(el);
        return el;
      },
    };
    surfaces.push(s);
    return s;
  }
  function stroke(sel, o, i) {
    const c = color(o.color, i);
    sel.attr('fill', 'none').attr('stroke', c).attr('stroke-width', o.width || 2.2)
      .attr('stroke-linecap', 'round').attr('stroke-linejoin', 'round');
    if (o.dash) sel.attr('stroke-dasharray', o.dash === true ? '6 5' : o.dash);
    if (o.opacity != null) sel.attr('opacity', o.opacity);
    return c;
  }
  function arrowHead(g, x1, y1, x2, y2, c, size) {
    const a = Math.atan2(y2 - y1, x2 - x1), L = size || 11, sp = 0.42;
    g.append('path').attr('fill', c).attr('stroke', 'none')
      .attr('d', `M${x2},${y2}L${x2 - L * Math.cos(a - sp)},${y2 - L * Math.sin(a - sp)}`
               + `L${x2 - L * Math.cos(a + sp)},${y2 - L * Math.sin(a + sp)}Z`);
  }

  // ── Coordinate plane ───────────────────────────────────────────────────
  function plane(o) {
    o = o || {};
    let xr = (o.x || [-5, 5]).slice(), yr = o.y ? o.y.slice() : null;
    const H = Math.max(160, Math.min(560, o.height || 380));
    if (!yr) {
      const half = (xr[1] - xr[0]) * H / W / 2;
      yr = [-half, half];
    } else {
      const ratio = (yr[1] - yr[0]) / (xr[1] - xr[0]);
      const equal = o.equal != null ? o.equal : ratio > 0.25 && ratio < 4;
      if (equal) {                    // grow one range so a unit is square
        const k = Math.max((xr[1] - xr[0]) / W, (yr[1] - yr[0]) / H);
        const cx = (xr[0] + xr[1]) / 2, cy = (yr[0] + yr[1]) / 2;
        xr = [cx - k * W / 2, cx + k * W / 2];
        yr = [cy - k * H / 2, cy + k * H / 2];
      }
    }
    const s = surface(H, true);
    const sx = d3.scaleLinear(xr, [0, W]), sy = d3.scaleLinear(yr, [H, 0]);
    const X = v => sx(v), Y = v => sy(v);
    const px = p => [X(p[0]), Y(p[1])];
    const unit = (Math.abs(sx(1) - sx(0)) + Math.abs(sy(1) - sy(0))) / 2;

    if (o.grid !== false) {
      const g = s.base.append('g').attr('stroke', NAMED.border).attr('stroke-width', 1);
      sx.ticks(12).forEach(t => g.append('line').attr('x1', X(t)).attr('x2', X(t)).attr('y1', 0).attr('y2', H));
      sy.ticks(10).forEach(t => g.append('line').attr('y1', Y(t)).attr('y2', Y(t)).attr('x1', 0).attr('x2', W));
    }
    if (o.axes !== false) {
      const ax = Math.min(Math.max(X(0), 0), W), ay = Math.min(Math.max(Y(0), 0), H);
      const g = s.base.append('g').attr('stroke', NAMED.muted).attr('stroke-width', 1.2);
      g.append('line').attr('x1', 0).attr('x2', W).attr('y1', ay).attr('y2', ay);
      g.append('line').attr('y1', 0).attr('y2', H).attr('x1', ax).attr('x2', ax);
      // Tick numbers live in the HTML overlay, so they keep their size when
      // the figure is scaled down to a narrow column.
      const fx = sx.tickFormat(8), fy = sy.tickFormat(7);
      const tick = (x, y, text, cls) => {
        const el = document.createElement('div');
        el.className = 'viz-tick ' + cls;
        el.style.left = (x / W * 100) + '%'; el.style.top = (y / H * 100) + '%';
        el.textContent = text.replace('-', '−');
        s.wrap.appendChild(el);
      };
      sx.ticks(8).forEach(v => { if (v !== 0 && X(v) > 12 && X(v) < W - 12) tick(X(v), Math.min(ay, H - 14), fx(v), 'x'); });
      sy.ticks(7).forEach(v => { if (v !== 0 && Y(v) > 10 && Y(v) < H - 10) tick(Math.max(ax, 22), Y(v), fy(v), 'y'); });
      if (o.xlabel) s.label(W - 8, ay - 10, o.xlabel, { color: NAMED.muted });
      if (o.ylabel) s.label(ax + 8, 12, o.ylabel, { color: NAMED.muted });
    }
    let n = 0;
    const next = () => n++;

    function path(pts) { return d3.line()(pts); }
    const P = {
      x: xr, y: yr, toPx: px, svg: s.svg,
      fromPx(p) { return [sx.invert(p[0]), sy.invert(p[1])]; },
      fn(f, oo) {
        oo = oo || {};
        const [a, b] = oo.domain || xr, N = 700, span = yr[1] - yr[0];
        const segs = []; let cur = [], prev = null;
        for (let i = 0; i <= N; i++) {
          const x = a + (b - a) * i / N;
          let y; try { y = f(x); } catch (e) { y = NaN; }
          const ok = typeof y === 'number' && isFinite(y) && Math.abs(y - (yr[0] + yr[1]) / 2) < span * 20;
          if (!ok || (prev != null && Math.abs(y - prev) > span * 2)) {
            if (cur.length > 1) segs.push(cur);
            cur = [];
          }
          if (ok) cur.push([X(x), Y(y)]);
          prev = ok ? y : null;
        }
        if (cur.length > 1) segs.push(cur);
        const c = stroke(s.g().append('path').attr('d', segs.map(path).join('')), oo, next());
        // Label the curve where it is on screen, toward its right end.
        const shown = [].concat(...segs).filter(q => q[0] > 8 && q[0] < W - 40 && q[1] > 16 && q[1] < s.H - 8);
        if (oo.label && shown.length) {
          const q = shown[Math.floor(shown.length * 0.85)];
          s.label(q[0], q[1], oo.label, { color: c });
        }
        return P;
      },
      param(f, range, oo) {
        oo = oo || {};
        const [t0, t1] = range || [0, 1], N = 600, pts = [];
        for (let i = 0; i <= N; i++) {
          const p = f(t0 + (t1 - t0) * i / N);
          if (p && isFinite(p[0]) && isFinite(p[1])) pts.push(px(p));
        }
        const c = stroke(s.g().append('path').attr('d', path(pts)), oo, next());
        if (oo.label && pts.length) s.label(pts[pts.length - 1][0], pts[pts.length - 1][1], oo.label, { color: c });
        return P;
      },
      point(p, oo) {
        oo = oo || {};
        const c = color(oo.color, oo.color == null ? 0 : undefined);
        s.g().append('circle').attr('cx', X(p[0])).attr('cy', Y(p[1])).attr('r', oo.r || 4.5)
          .attr('fill', oo.hollow ? 'none' : c).attr('stroke', c).attr('stroke-width', 2);
        if (oo.label) s.label(X(p[0]), Y(p[1]), oo.label, { color: c });
        return P;
      },
      vector(v, oo) {
        oo = oo || {};
        const f = oo.from || [0, 0], [x1, y1] = px(f), [x2, y2] = px([f[0] + v[0], f[1] + v[1]]);
        const g = s.g(), c = color(oo.color, oo.color == null ? next() : undefined);
        const len = Math.hypot(x2 - x1, y2 - y1);
        if (len > 1) {
          const k = Math.max(0, (len - 8) / len);
          g.append('line').attr('x1', x1).attr('y1', y1).attr('x2', x1 + (x2 - x1) * k).attr('y2', y1 + (y2 - y1) * k)
            .attr('stroke', c).attr('stroke-width', oo.width || 2.6).attr('stroke-linecap', 'round')
            .attr('stroke-dasharray', oo.dash ? (oo.dash === true ? '6 5' : oo.dash) : null);
          arrowHead(g, x1, y1, x2, y2, c);
        }
        if (oo.label) s.label(x2, y2, oo.label, { color: c });
        return P;
      },
      segment(a, b, oo) {
        oo = oo || {};
        const c = stroke(s.g().append('line').attr('x1', X(a[0])).attr('y1', Y(a[1])).attr('x2', X(b[0])).attr('y2', Y(b[1])), oo, next());
        if (oo.label) s.label((X(a[0]) + X(b[0])) / 2, (Y(a[1]) + Y(b[1])) / 2, oo.label, { color: c });
        return P;
      },
      line(a, b, oo) {               // the whole line through a and b
        const d = [b[0] - a[0], b[1] - a[1]], big = 1e3 * Math.max(xr[1] - xr[0], yr[1] - yr[0]);
        const n0 = Math.hypot(d[0], d[1]) || 1;
        return P.segment([a[0] - d[0] / n0 * big, a[1] - d[1] / n0 * big],
                         [a[0] + d[0] / n0 * big, a[1] + d[1] / n0 * big], Object.assign({}, oo, { label: null }));
      },
      polygon(pts, oo) {
        oo = oo || {};
        const c = color(oo.color, oo.color == null ? next() : undefined);
        s.g().append('path').attr('d', path(pts.map(px)) + 'Z').attr('fill', oo.fill || c)
          .attr('fill-opacity', oo.fill ? 1 : (oo.opacity != null ? oo.opacity : 0.18))
          .attr('stroke', c).attr('stroke-width', oo.width || 1.6);
        if (oo.label) {
          const cx = d3.mean(pts, p => p[0]), cy = d3.mean(pts, p => p[1]);
          s.label(X(cx), Y(cy), oo.label, { color: c, center: true });
        }
        return P;
      },
      circle(cen, r, oo) {
        oo = oo || {};
        const c = color(oo.color, oo.color == null ? next() : undefined);
        s.g().append('ellipse').attr('cx', X(cen[0])).attr('cy', Y(cen[1]))
          .attr('rx', Math.abs(sx(r) - sx(0))).attr('ry', Math.abs(sy(r) - sy(0)))
          .attr('fill', oo.fill ? c : 'none').attr('fill-opacity', 0.15)
          .attr('stroke', c).attr('stroke-width', oo.width || 2);
        return P;
      },
      area(f, range, oo) {           // shade between f and g (g defaults to 0)
        oo = oo || {};
        const g = oo.g || (() => 0), [a, b] = range, N = 300, top = [], bot = [];
        for (let i = 0; i <= N; i++) {
          const x = a + (b - a) * i / N;
          top.push([X(x), Y(f(x))]); bot.push([X(x), Y(g(x))]);
        }
        const c = color(oo.color, oo.color == null ? next() : undefined);
        s.g().append('path').attr('d', path(top.concat(bot.reverse())) + 'Z')
          .attr('fill', c).attr('fill-opacity', oo.opacity != null ? oo.opacity : 0.22).attr('stroke', 'none');
        if (oo.label) s.label(X((a + b) / 2), Y(f((a + b) / 2) / 2), oo.label, { color: c, center: true });
        return P;
      },
      // The integer grid carried by the 2×2 matrix M = [[a, b], [c, d]]
      // (rows), with the images of the basis vectors unless basis: false.
      grid(M, oo) {
        oo = oo || {};
        const [[a, b], [c, d]] = M;
        const K = Math.min(60, Math.ceil(Math.max(...xr.map(Math.abs), ...yr.map(Math.abs))) * 3 + 2);
        const g = s.g().append('g').attr('stroke', color(oo.color || 'blue')).attr('stroke-width', 1)
          .attr('opacity', oo.opacity != null ? oo.opacity : 0.55);
        const big = K * 4;
        for (let k = -K; k <= K; k++) {
          g.append('line').attr('x1', X(a * k - b * big)).attr('y1', Y(c * k - d * big))
            .attr('x2', X(a * k + b * big)).attr('y2', Y(c * k + d * big));
          g.append('line').attr('x1', X(-a * big + b * k)).attr('y1', Y(-c * big + d * k))
            .attr('x2', X(a * big + b * k)).attr('y2', Y(c * big + d * k));
        }
        if (oo.basis !== false) {
          P.vector([a, c], { color: 'green', label: oo.labels === false ? null : '$\\hat\\imath$' });
          P.vector([b, d], { color: 'red', label: oo.labels === false ? null : '$\\hat\\jmath$' });
        }
        return P;
      },
      text(p, str, oo) {
        oo = oo || {};
        s.label(X(p[0]), Y(p[1]), str, { color: oo.color ? color(oo.color) : null, center: oo.center !== false });
        return P;
      },
      _s: s, _sx: sx, _sy: sy, _unit: unit,
    };
    return P;
  }

  // ── Diagram (pixel coordinates, 600 wide) ──────────────────────────────
  const layouts = new Map();
  function diagram(o) {
    o = o || {};
    const H = Math.max(80, Math.min(700, o.height || 260));
    const s = surface(H, false);
    let n = 0;
    const D = {
      width: W, height: H, svg: s.svg,
      box(x, y, w, h, label, oo) {
        oo = oo || {};
        const c = oo.color != null ? color(oo.color) : NAMED.muted;
        s.g().append('rect').attr('x', x).attr('y', y).attr('width', w).attr('height', h).attr('rx', oo.r != null ? oo.r : 6)
          .attr('fill', oo.fill ? color(oo.fill) : 'none').attr('fill-opacity', oo.fill ? 0.2 : 0)
          .attr('stroke', c).attr('stroke-width', oo.width || 1.6);
        if (label != null) s.label(x + w / 2, y + h / 2, label, { center: true, color: oo.color != null ? c : null });
        return D;
      },
      arrow(a, b, oo) {
        oo = oo || {};
        const g = s.g(), c = oo.color != null ? color(oo.color) : NAMED.muted;
        const d = Math.hypot(b[0] - a[0], b[1] - a[1]) || 1, k = Math.max(0, (d - 8) / d);
        if (oo.curve) {
          const mx = (a[0] + b[0]) / 2 - (b[1] - a[1]) * oo.curve, my = (a[1] + b[1]) / 2 + (b[0] - a[0]) * oo.curve;
          g.append('path').attr('d', `M${a[0]},${a[1]}Q${mx},${my} ${b[0]},${b[1]}`).attr('fill', 'none')
            .attr('stroke', c).attr('stroke-width', oo.width || 1.8);
          arrowHead(g, mx, my, b[0], b[1], c, 9);
          if (oo.label) s.label(mx, my, oo.label, { center: true, color: c });
        } else {
          g.append('line').attr('x1', a[0]).attr('y1', a[1]).attr('x2', a[0] + (b[0] - a[0]) * k).attr('y2', a[1] + (b[1] - a[1]) * k)
            .attr('stroke', c).attr('stroke-width', oo.width || 1.8)
            .attr('stroke-dasharray', oo.dash ? (oo.dash === true ? '6 5' : oo.dash) : null);
          arrowHead(g, a[0], a[1], b[0], b[1], c, 9);
          if (oo.label) s.label((a[0] + b[0]) / 2, (a[1] + b[1]) / 2 - 10, oo.label, { center: true, color: c });
        }
        return D;
      },
      text(p, str, oo) {
        oo = oo || {};
        s.label(p[0], p[1], str, { center: oo.center !== false, color: oo.color ? color(oo.color) : null });
        return D;
      },
      circle(p, r, label, oo) {
        oo = oo || {};
        const c = oo.color != null ? color(oo.color) : NAMED.muted;
        s.g().append('circle').attr('cx', p[0]).attr('cy', p[1]).attr('r', r)
          .attr('fill', oo.fill ? color(oo.fill) : 'none').attr('fill-opacity', oo.fill ? 0.22 : 0)
          .attr('stroke', c).attr('stroke-width', oo.width || 1.6);
        if (label != null) s.label(p[0], p[1], label, { center: true });
        return D;
      },
      // A row of cells: highlight {index: color}, pointers {name: index}.
      array(values, oo) {
        oo = oo || {};
        const vals = Array.from(values || []), cell = oo.cell || Math.min(56, (W - 40) / Math.max(1, vals.length));
        const x0 = oo.x != null ? oo.x : (W - cell * vals.length) / 2, y0 = oo.y != null ? oo.y : 40;
        const hl = oo.highlight || {};
        vals.forEach((v, i) => {
          D.box(x0 + i * cell, y0, cell, cell, v == null ? '' : String(v),
                { r: 0, fill: hl[i] != null ? hl[i] : null, color: hl[i] != null ? hl[i] : null });
          if (oo.index !== false) s.label(x0 + (i + 0.5) * cell, y0 - 10, String(i), { center: true, color: NAMED.faint });
        });
        Object.entries(oo.pointers || {}).forEach(([name, i], k) => {
          if (i == null || i < 0 || i > vals.length) return;
          const x = x0 + (i + 0.5) * cell, y = y0 + cell + 6;
          D.arrow([x, y + 26], [x, y], { color: k + 1 });
          s.label(x, y + 36, name, { center: true, color: color(k + 1) });
        });
        return D;
      },
      // nodes: [{id, label}] or ids; edges: [[from, to, label?]]. Layout is
      // computed once per shape, so redraws with new highlights don't move it.
      graph(g, oo) {
        oo = Object.assign({}, g, oo || {});
        const nodes = (oo.nodes || []).map(v => typeof v === 'object' ? v : { id: v });
        const edges = (oo.edges || []).map(e => Array.isArray(e) ? e : [e.from, e.to, e.label]);
        const box = { x: oo.x || 30, y: oo.y || 30, w: oo.w || W - 60, h: oo.h || H - 60 };
        const key = JSON.stringify([nodes.map(v => v.id), edges.map(e => [e[0], e[1]]), oo.layout, box]);
        let pos = layouts.get(key);
        if (!pos) { pos = layout(nodes, edges, oo.layout, box); layouts.set(key, pos); }
        const r = oo.r || 18, hl = oo.highlight || {}, ehl = oo.edgeHighlight || {};
        edges.forEach(([a, b, lab]) => {
          const p = pos[a], q = pos[b];
          if (!p || !q) return;
          const d = Math.hypot(q[0] - p[0], q[1] - p[1]) || 1, ux = (q[0] - p[0]) / d, uy = (q[1] - p[1]) / d;
          const from = [p[0] + ux * r, p[1] + uy * r], to = [q[0] - ux * r, q[1] - uy * r];
          const c = ehl[a + '-' + b] != null ? color(ehl[a + '-' + b]) : NAMED.muted;
          if (oo.directed) D.arrow(from, to, { color: c, label: lab });
          else {
            s.g().append('line').attr('x1', from[0]).attr('y1', from[1]).attr('x2', to[0]).attr('y2', to[1])
              .attr('stroke', c).attr('stroke-width', 1.6);
            if (lab != null) s.label((from[0] + to[0]) / 2, (from[1] + to[1]) / 2, lab, { center: true, color: NAMED.faint });
          }
        });
        nodes.forEach(v => {
          const p = pos[v.id];
          if (p) D.circle(p, r, v.label != null ? v.label : String(v.id),
                          { color: hl[v.id] != null ? hl[v.id] : null, fill: hl[v.id] != null ? hl[v.id] : null });
        });
        return D;
      },
      _s: s,
    };
    return D;
  }
  function layout(nodes, edges, kind, box) {
    const ids = nodes.map(v => v.id), pos = {};
    const indeg = Object.fromEntries(ids.map(i => [i, 0]));
    edges.forEach(e => { if (e[1] in indeg) indeg[e[1]]++; });
    const roots = ids.filter(i => indeg[i] === 0);
    const isTree = edges.length === ids.length - 1 && roots.length === 1 && ids.every(i => indeg[i] <= 1);
    kind = kind || (isTree ? 'tree' : 'force');
    if (kind === 'tree' && roots.length) {
      const kids = {};
      edges.forEach(([a, b]) => { (kids[a] = kids[a] || []).push(b); });
      const seen = new Set();
      const build = id => { seen.add(id); return { id, children: (kids[id] || []).filter(k => !seen.has(k)).map(build) }; };
      const root = d3.hierarchy(build(roots[0]));
      d3.tree().size([box.w, box.h])(root);
      root.each(d => { pos[d.data.id] = [box.x + d.x, box.y + d.y]; });
      ids.forEach((id, i) => { if (!pos[id]) pos[id] = [box.x + box.w * (i + 0.5) / ids.length, box.y + box.h]; });
      return pos;
    }
    if (kind === 'circle' || kind === 'force') {
      const cx = box.x + box.w / 2, cy = box.y + box.h / 2, R = Math.min(box.w, box.h) / 2;
      ids.forEach((id, i) => {
        const a = -Math.PI / 2 + 2 * Math.PI * i / Math.max(1, ids.length);
        pos[id] = [cx + R * Math.cos(a), cy + R * Math.sin(a)];
      });
      if (kind === 'circle') return pos;
      const sim = nodes.map(v => ({ id: v.id, x: pos[v.id][0], y: pos[v.id][1] }));
      const links = edges.filter(e => e[0] in pos && e[1] in pos).map(e => ({ source: e[0], target: e[1] }));
      const f = d3.forceSimulation(sim).stop()
        .force('link', d3.forceLink(links).id(d => d.id).distance(Math.min(box.w, box.h) / 3))
        .force('charge', d3.forceManyBody().strength(-400))
        .force('center', d3.forceCenter(cx, cy));
      for (let i = 0; i < 300; i++) f.tick();
      const xs = d3.extent(sim, d => d.x), ys = d3.extent(sim, d => d.y);
      const sx = (box.w) / Math.max(1, xs[1] - xs[0]), sy = (box.h) / Math.max(1, ys[1] - ys[0]), k = Math.min(sx, sy, 1.5);
      sim.forEach(d => { pos[d.id] = [cx + (d.x - (xs[0] + xs[1]) / 2) * k, cy + (d.y - (ys[0] + ys[1]) / 2) * k]; });
      return pos;
    }
    return layout(nodes, edges, 'circle', box);
  }

  // ── Controls ───────────────────────────────────────────────────────────
  function row(labelHtml) {
    const r = document.createElement('label');
    r.className = 'viz-ctl';
    const l = document.createElement('span');
    l.className = 'viz-name';
    l.innerHTML = labelHtml;
    r.appendChild(l);
    controls.appendChild(r);
    return r;
  }
  function slider(name, min, max, value, step) {
    const r = row(tex(name));
    const inp = document.createElement('input');
    inp.type = 'range'; inp.min = min; inp.max = max;
    inp.step = step != null ? step : (max - min) / 200;
    inp.value = value != null ? value : (min + max) / 2;
    const out = document.createElement('span');
    out.className = 'viz-val';
    r.append(inp, out);
    const dec = Math.max(0, Math.min(4, -Math.floor(Math.log10(Number(inp.step) || 1))));
    const show = () => { out.textContent = fmt(Number(inp.value), dec); };
    show();
    inp.addEventListener('input', () => { show(); redraw(); });
    const get = () => Number(inp.value);
    get.set = v => { inp.value = v; show(); redraw(); };
    get.input = inp;
    return get;
  }
  function toggle(name, value) {
    const r = row(tex(name));
    const inp = document.createElement('input');
    inp.type = 'checkbox'; inp.checked = !!value;
    r.insertBefore(inp, r.firstChild);
    r.classList.add('check');
    inp.addEventListener('change', redraw);
    const get = () => inp.checked;
    get.set = v => { inp.checked = !!v; redraw(); };
    return get;
  }
  function choice(name, options, value) {
    const r = row(tex(name));
    const sel = document.createElement('select');
    options.forEach(op => { const e = document.createElement('option'); e.value = e.textContent = op; sel.appendChild(e); });
    if (value != null) sel.value = value;
    r.appendChild(sel);
    sel.addEventListener('change', redraw);
    const get = () => sel.value;
    get.set = v => { sel.value = v; redraw(); };
    return get;
  }
  function button(name, fn) {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'viz-btn'; b.innerHTML = tex(name);
    b.addEventListener('click', () => { try { fn(); } catch (e) { fail(e); } redraw(); });
    controls.appendChild(b);
    return b;
  }
  // A point on a plane the user can drag; the getter returns [x, y].
  function drag(P, start, o) {
    o = o || {};
    if (!P || !P._s) throw new Error('drag(P, [x, y]) needs a plane as its first argument');
    let p = start.slice();
    const s = P._s, c = color(o.color != null ? o.color : 0);
    const h = s.handles.append('circle').attr('r', o.r || 7).attr('fill', c).attr('stroke', T.bg || '#000')
      .attr('stroke-width', 2).style('cursor', 'grab').style('touch-action', 'none');
    const halo = s.handles.insert('circle', ':first-child').attr('r', 16).attr('fill', c).attr('opacity', 0.15)
      .style('cursor', 'grab').style('touch-action', 'none');
    const lab = document.createElement('div');
    lab.className = 'viz-label';
    lab.style.color = c;
    s.wrap.appendChild(lab);
    function place() {
      const [x, y] = P.toPx(p);
      h.attr('cx', x).attr('cy', y); halo.attr('cx', x).attr('cy', y);
      lab.style.left = (x / W * 100) + '%'; lab.style.top = (y / s.H * 100) + '%';
      lab.innerHTML = o.label ? tex(typeof o.label === 'function' ? o.label(p) : o.label) : '';
    }
    function move(ev) {
      const m = s.svg.node().getScreenCTM();
      if (!m) return;
      const pt = new DOMPoint(ev.clientX, ev.clientY).matrixTransform(m.inverse());
      let [x, y] = P.fromPx([pt.x, pt.y]);
      x = Math.min(Math.max(x, P.x[0]), P.x[1]); y = Math.min(Math.max(y, P.y[0]), P.y[1]);
      if (o.snap) { x = Math.round(x / o.snap) * o.snap; y = Math.round(y / o.snap) * o.snap; }
      if (o.constrain) [x, y] = o.constrain([x, y]);
      p = [x, y]; place(); redraw();
    }
    [h, halo].forEach(el => el.on('pointerdown', ev => {
      ev.preventDefault();
      const t = ev.target; t.setPointerCapture(ev.pointerId);
      const up = () => { t.removeEventListener('pointermove', move); t.removeEventListener('pointerup', up); };
      t.addEventListener('pointermove', move); t.addEventListener('pointerup', up);
    }));
    place();
    const get = () => p.slice();
    get.set = v => { p = v.slice(); place(); redraw(); };
    return get;
  }
  // fn(t) with t in seconds over [0, duration]. Plays once on load (unless
  // the page asks for reduced motion); loop: true repeats for up to a minute.
  function animate(fn, o) {
    o = o || {};
    const dur = o.duration || 4;
    const t = slider(o.name || '$t$', 0, dur, o.reduced || T.reduced ? dur : 0, dur / 400);
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'viz-btn';
    t.input.parentNode.insertBefore(b, t.input);
    let playing = false, last = 0, started = 0;
    function frame(now) {
      if (!playing) return;
      const dt = (now - last) / 1000; last = now;
      let v = t() + dt;
      if (v >= dur) {
        if (o.loop && now - started < 60000) v = 0;
        else { v = dur; playing = false; }
      }
      t.set(v); label();
      if (playing) requestAnimationFrame(frame);
    }
    function label() { b.textContent = playing ? 'Pause' : (t() >= dur ? 'Replay' : 'Play'); }
    function play() {
      if (t() >= dur) t.set(0);
      playing = true; last = started = performance.now(); label();
      requestAnimationFrame(frame);
    }
    b.addEventListener('click', () => { if (playing) { playing = false; label(); } else play(); });
    t.input.addEventListener('input', () => { playing = false; label(); });
    draw(() => fn(t()));
    label();
    if (!(o.reduced || T.reduced) && o.autoplay !== false) play();
    return t;
  }
  function note(text) {
    const p = document.createElement('div');
    p.className = 'viz-note';
    p.innerHTML = tex(text);
    stage.appendChild(p);
    return p;
  }
  // A caption recomputed on every redraw: readout(() => `$\det A = ${fmt(d)}$`).
  function readout(fn) {
    const p = note('');
    p.classList.add('viz-readout');
    draws.push(() => { p.innerHTML = tex(fn()); });
    try { p.innerHTML = tex(fn()); } catch (e) { fail(e); }
    return p;
  }

  Object.assign(window, { plane, diagram, slider, toggle, choice, button, drag, draw, animate,
                          note, readout, tex, fmt, color, redraw, stage, palette: PAL });
  window.__vizFail = fail;
  window.__vizDone = () => { postHeight(); if (!failed) post({ ok: true }); };
  window.addEventListener('load', postHeight);
  new ResizeObserver(postHeight).observe(document.body);
})();
