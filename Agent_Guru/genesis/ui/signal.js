/* Paint the instrument once. The compositor moves the layers, leaving
   the main thread available for conversation and workspace events. */
(function () {
  "use strict";
  var orb = document.getElementById("orb");
  var css = getComputedStyle(orb);
  var cyan = css.getPropertyValue("--beam").trim();
  var blue = css.getPropertyValue("--deep").trim();
  var light = css.getPropertyValue("--flare").trim();
  var tau = Math.PI * 2;
  var seed = 8231;
  function random() {
    seed = (seed * 16807) % 2147483647;
    return seed / 2147483647;
  }
  function layer(id) {
    var node = document.getElementById(id);
    var ctx = node.getContext("2d");
    if (ctx) {
      ctx.translate(node.width / 2, node.height / 2);
      ctx.scale(2, 2);
      ctx.globalCompositeOperation = "lighter";
    }
    return ctx;
  }
  var sphere = layer("sphere"), dial = layer("dial"), wave = layer("wave");
  if (!sphere || !dial || !wave) return;

  function ring(ctx, radius, start, end, color, width, opacity) {
    ctx.beginPath();
    ctx.arc(0, 0, radius, start, end);
    ctx.lineWidth = width;
    ctx.strokeStyle = color;
    ctx.globalAlpha = opacity;
    ctx.stroke();
  }
  function glow(x, y, size, color, opacity) {
    var g = sphere.createRadialGradient(x, y, 0, x, y, size);
    g.addColorStop(0, color);
    g.addColorStop(1, "transparent");
    sphere.globalAlpha = opacity;
    sphere.fillStyle = g;
    sphere.fillRect(x - size, y - size, size * 2, size * 2);
  }
  glow(0, 0, 220, blue, 0.45);
  glow(0, 0, 120, cyan, 0.14);
  for (var i = 0; i < 46; i++) {
    ring(sphere, 151, 0, tau, i < 9 ? cyan : blue, 1 + i * 1.5, 0.016);
  }

  // A deformed sphere, seen through both the near and far hemispheres.
  // Brighten its silhouette where the projected points bunch together.
  for (var row = -76; row <= 76; row++) {
    var lat = row / 77 * Math.PI / 2;
    var radius = 148 * Math.cos(lat);
    var count = Math.round(radius * 2.4);
    for (var k = 0; k < count; k++) {
      var angle = tau * (k + random() * 0.35) / count;
      var x = radius * Math.sin(angle), z = radius * Math.cos(angle);
      var y = 148 * Math.sin(lat);
      var ripple = Math.sin(angle * 3 + lat * 5) * Math.cos(lat);
      var px = x + 5 * ripple;
      var py = y + 16 * ripple + 7 * Math.sin(x / 51 + lat * 3);
      var edge = 1 - Math.abs(z) / 148;
      var size = 0.45 + random() * 1.05;
      sphere.fillStyle = z < 0 ? blue : cyan;
      sphere.globalAlpha = (z < 0 ? 0.12 : 0.25) + edge * 0.4;
      sphere.fillRect(px, py, size, size);
    }
  }

  // Two crossing bands of fine strands wind around the core.
  for (var band = 0; band < 2; band++) {
    for (var strand = 0; strand < 66; strand++) {
      var u = strand / 65 - 0.5;
      sphere.beginPath();
      for (var j = 0; j <= 400; j++) {
        var a = tau * j / 400;
        var r = 142 + 8 * Math.sin(3 * a + u + band * 2) + u * 13;
        var sx = Math.sin(a) * r;
        var sy = Math.cos(a) * (33 + u * 48) + Math.sin(3 * a + u * 2) * 19;
        sy += band ? -0.27 * sx : 0.32 * sx;
        sphere.lineTo(sx, sy);
      }
      sphere.closePath();
      sphere.lineWidth = strand % 10 ? 0.55 : 1.25;
      sphere.strokeStyle = band ? blue : cyan;
      sphere.globalAlpha = 0.14 + 0.12 * random();
      sphere.stroke();
    }
  }
  for (var thread = 0; thread < 54; thread++) {
    sphere.beginPath();
    for (var t = 0; t <= 360; t++) {
      var phi = tau * t / 360;
      var rad = 147 + 8 * Math.sin(4 * phi + thread / 19) + 6 * Math.cos(7 * phi + thread / 11);
      sphere.lineTo(rad * Math.cos(phi), rad * Math.sin(phi));
    }
    sphere.strokeStyle = thread % 4 ? blue : cyan;
    sphere.lineWidth = 0.62;
    sphere.globalAlpha = 0.24;
    sphere.stroke();
  }
  for (var star = 0; star < 1650; star++) {
    var theta = random() * tau, distance = Math.sqrt(random()) * 218;
    var dx = Math.cos(theta) * distance, dy = Math.sin(theta) * distance;
    sphere.fillStyle = random() < 0.5 ? cyan : light;
    sphere.globalAlpha = random() * (distance > 172 ? 0.55 : 0.96);
    var dot = random() ** 3 * 1.7 + 0.4;
    sphere.fillRect(dx, dy, dot, dot);
    if (dot > 2 && distance < 155) glow(dx, dy, 6, cyan, 0.36);
  }
  glow(-121, 74, 41, cyan, 0.39);
  glow(111, -84, 47, cyan, 0.47);
  glow(0, 0, 56, blue, 0.7);
  glow(0, 0, 23, cyan, 0.86);
  glow(0, 0, 9, light, 1);
  sphere.scale(1, 0.035);
  glow(0, 0, 128, light, 0.82);

  ring(dial, 174, 0, tau, cyan, 0.7, 0.48);
  ring(dial, 197, 0, tau, cyan, 0.6, 0.28);
  ring(dial, 218, 0, tau, cyan, 0.5, 0.19);
  for (var tick = 0; tick < 240; tick++) {
    var major = tick % 10 === 0;
    dial.fillStyle = cyan;
    dial.globalAlpha = major ? 0.86 : 0.45;
    dial.fillRect(-0.5, 182, major ? 1.6 : 0.8, major ? 10 : 4);
    if (tick % 30 === 0) {
      ring(dial, 202, 0.08, 0.55, cyan, 1.5, 0.62);
      ring(dial, 206, 0.17, 0.35, cyan, 3, 0.85);
      dial.fillRect(-2, 216, 4, 4);
    }
    dial.rotate(tau / 240);
  }
  for (var line = 0; line < 44; line++) {
    var f = line / 43 - 0.5;
    wave.beginPath();
    for (var s = -600; s <= 600; s += 2) {
      var v = Math.abs(s);
      var height = Math.sin(s / 57 + f * 3) * (31 + 23 * Math.cos(s / 63));
      height += Math.cos(s / 32 + f * 4) * 13 + 12 * f;
      wave.lineTo(s, height * Math.sin(v / 600 * Math.PI));
    }
    wave.globalAlpha = line % 8 ? 0.23 : 0.6;
    wave.strokeStyle = line < 22 ? blue : cyan;
    wave.lineWidth = line % 8 ? 0.55 : 0.9;
    wave.stroke();
  }
  orb.classList.add("painted");
})();
