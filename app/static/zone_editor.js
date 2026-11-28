// Редактор зоны на <canvas> (ARCHITECTURE 6.2).
// Клик ставит точку, двойной клик замыкает зону, точку можно перетащить,
// правый клик удаляет точку. Координаты — доли кадра 0..1.
(function () {
  'use strict';
  var canvas = document.getElementById('zone-canvas');
  if (!canvas) return;
  var ctx = canvas.getContext('2d');
  var form = document.getElementById('zone-form');
  var input = document.getElementById('zone-polygon');
  var pointsError = document.getElementById('zone-points-error');
  var noFrame = document.getElementById('zone-no-frame');
  var deleteForm = document.getElementById('zone-delete');
  var kindSelect = document.getElementById('zone-kind');
  var capacityField = document.getElementById('zone-capacity-field');
  var capacityInput = document.getElementById('zone-capacity');

  // цвет контура по типу зоны (ARCHITECTURE 6.6): платная — зелёная, запрет остановки — красная
  var COLORS = {
    paid: {stroke: '#20c997', fill: 'rgba(25,135,84,.25)', point: '#198754', other: 'rgba(32,201,151,.7)'},
    no_stopping: {stroke: '#ff4d5e', fill: 'rgba(220,53,69,.25)', point: '#dc3545', other: 'rgba(255,77,94,.7)'}
  };
  function colors(kind) { return COLORS[kind] || COLORS.paid; }

  var points = parse(canvas.dataset.polygon);
  var others = parse(canvas.dataset.others);
  var closed = points.length >= 3;
  var image = null;
  var drag = -1;
  var hover = -1;
  var HIT_PX = 12; // радиус попадания в точку, CSS-пиксели

  function parse(text) {
    try { var v = JSON.parse(text || '[]'); return Array.isArray(v) ? v : []; } catch (e) { return []; }
  }

  function clamp(v) { return Math.min(1, Math.max(0, v)); }

  function toFrac(ev) {
    var r = canvas.getBoundingClientRect();
    return [clamp((ev.clientX - r.left) / r.width), clamp((ev.clientY - r.top) / r.height)];
  }

  function hit(ev) {
    var r = canvas.getBoundingClientRect();
    var x = ev.clientX - r.left, y = ev.clientY - r.top;
    var best = -1, bestDist = HIT_PX;
    points.forEach(function (p, i) {
      var d = Math.hypot(p[0] * r.width - x, p[1] * r.height - y);
      if (d <= bestDist) { best = i; bestDist = d; }
    });
    return best;
  }

  function sync() {
    input.value = JSON.stringify(points.map(function (p) {
      return [Math.round(p[0] * 10000) / 10000, Math.round(p[1] * 10000) / 10000];
    }));
    if (points.length >= 3) pointsError.classList.add('d-none');
  }

  function path(poly, close) {
    ctx.beginPath();
    poly.forEach(function (p, i) {
      var x = p[0] * canvas.width, y = p[1] * canvas.height;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    if (close) ctx.closePath();
  }

  function draw() {
    var w = canvas.width, h = canvas.height;
    var unit = Math.max(1, w / 1280); // толщина линий не зависит от разрешения кадра
    ctx.clearRect(0, 0, w, h);
    if (image) ctx.drawImage(image, 0, 0, w, h);
    else { ctx.fillStyle = '#1b1f24'; ctx.fillRect(0, 0, w, h); }

    // остальные зоны камеры — бледным пунктиром цвета своего типа
    ctx.setLineDash([8 * unit, 6 * unit]);
    ctx.lineWidth = 2 * unit;
    others.forEach(function (z) {
      if (!z.polygon || z.polygon.length < 3) return;
      ctx.strokeStyle = colors(z.kind).other;
      path(z.polygon, true);
      ctx.stroke();
    });
    ctx.setLineDash([]);

    if (points.length) {
      var c = colors(kindSelect ? kindSelect.value : 'paid');
      path(points, closed);
      if (closed) { ctx.fillStyle = c.fill; ctx.fill(); }
      ctx.lineWidth = 3 * unit;
      ctx.strokeStyle = c.stroke;
      ctx.stroke();
      points.forEach(function (p, i) {
        ctx.beginPath();
        ctx.arc(p[0] * w, p[1] * h, (i === hover || i === drag ? 8 : 6) * unit, 0, Math.PI * 2);
        ctx.fillStyle = i === 0 && !closed ? '#ffc107' : '#fff';
        ctx.fill();
        ctx.lineWidth = 2 * unit;
        ctx.strokeStyle = c.point;
        ctx.stroke();
      });
    }
  }

  function setSize(w, h) {
    canvas.width = w;
    canvas.height = h;
    draw();
  }

  // Текущий чистый кадр камеры; без кадра — zone.no_frame на тёмном фоне 16:9
  var img = new Image();
  img.onload = function () { image = img; noFrame.classList.add('d-none'); setSize(img.naturalWidth, img.naturalHeight); };
  img.onerror = function () { image = null; noFrame.classList.remove('d-none'); setSize(1280, 720); };
  setSize(1280, 720);
  img.src = canvas.dataset.snapshot + '?t=' + Date.now();

  canvas.addEventListener('pointerdown', function (ev) {
    if (ev.button !== 0) return;
    ev.preventDefault();
    var i = hit(ev);
    if (i >= 0) {
      drag = i;
      canvas.setPointerCapture(ev.pointerId);
    } else if (!closed) {
      points.push(toFrac(ev));
      sync();
    }
    draw();
  });

  canvas.addEventListener('pointermove', function (ev) {
    if (drag >= 0) {
      points[drag] = toFrac(ev);
      sync();
      draw();
      return;
    }
    var i = hit(ev);
    canvas.style.cursor = i >= 0 ? 'grab' : (closed ? 'default' : 'crosshair');
    if (i !== hover) { hover = i; draw(); }
  });

  function endDrag(ev) {
    if (drag < 0) return;
    drag = -1;
    if (canvas.hasPointerCapture(ev.pointerId)) canvas.releasePointerCapture(ev.pointerId);
    draw();
  }
  canvas.addEventListener('pointerup', endDrag);
  canvas.addEventListener('pointercancel', endDrag);

  canvas.addEventListener('dblclick', function (ev) {
    ev.preventDefault();
    if (points.length >= 3) { closed = true; draw(); }
  });

  canvas.addEventListener('contextmenu', function (ev) {
    ev.preventDefault();
    var i = hit(ev);
    if (i < 0) return;
    points.splice(i, 1);
    if (points.length < 3) closed = false;
    hover = -1;
    sync();
    draw();
  });

  // число мест — только у платной зоны (ARCHITECTURE 6.2)
  function applyKind() {
    var paid = kindSelect.value === 'paid';
    capacityField.hidden = !paid;
    capacityInput.required = paid;
    draw();
  }
  if (kindSelect) kindSelect.addEventListener('change', applyKind);

  document.getElementById('zone-clear').addEventListener('click', function () {
    points = [];
    closed = false;
    sync();
    draw();
  });

  form.addEventListener('submit', function (ev) {
    if (points.length < 3) {
      ev.preventDefault();
      pointsError.classList.remove('d-none');
      return;
    }
    sync();
  });

  if (deleteForm) {
    deleteForm.addEventListener('submit', function (ev) {
      if (!window.confirm(deleteForm.dataset.confirm)) ev.preventDefault();
    });
  }
})();
