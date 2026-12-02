/* global window, document */
(function () {
  'use strict';

  const months = Array.from({ length: 12 }, (_, i) =>
    new Intl.DateTimeFormat(undefined, { month: 'short', timeZone: 'UTC' }).format(new Date(Date.UTC(2026, i, 1)))
  );
  const sinTheta = Array.from({ length: 49 }, (_, i) => Math.sin((i * Math.PI) / 24));
  const cosTheta = Array.from({ length: 49 }, (_, i) => Math.cos((i * Math.PI) / 24));
  let seed = 721;
  const grain = Array.from({ length: 240 }, () => {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed / 4294967296;
  });

  function ease(t) {
    return 1 - (1 - Math.min(1, Math.max(0, t))) ** 3;
  }

  function paint(ctx, w, h, palette, time, density) {
    ctx.fillStyle = palette.surface;
    ctx.fillRect(0, 0, w, h);
    ctx.save();
    ctx.scale(w / 400, h / 800);
    ctx.strokeStyle = ctx.fillStyle = palette.ink;
    ctx.lineWidth = 1.1;
    const wave = Math.sin(time * 1.55);
    ctx.globalAlpha = 0.24;
    if (palette.motif === 'orbit' || palette.motif === 'repeat') {
      ctx.beginPath();
      ctx.ellipse(318, palette.motif === 'repeat' ? 549 : 258, 46, 34, wave * 0.35, 0, Math.PI * 2);
      ctx.fill();
    } else if (palette.motif === 'sleeve' || palette.motif === 'collage') {
      for (let i = 0; i < 5; i++) {
        ctx.save();
        ctx.translate(357, 160 + i * 95);
        ctx.rotate((i - 2) * 0.22 + 0.04 * wave);
        ctx.fillRect(-18, -36, 82, 72);
        ctx.restore();
      }
    } else if (palette.motif === 'podium') {
      for (let i = 0; i < 3; i++) ctx.fillRect(221 + i * 70, 680 - [46, 125, 68][i], 64, 245);
    } else if (palette.motif === 'print') {
      ctx.strokeStyle = palette.accent;
      ctx.strokeRect(16, 20, 368, 760);
      ctx.fillRect(319, 20, 65, 16);
      ctx.strokeStyle = palette.ink;
    }

    if (['orbit', 'repeat', 'contour'].includes(palette.motif)) {
      const count = palette.motif === 'contour' ? 12 + Math.floor(density * 12) : 22;
      const cx = palette.motif === 'orbit' ? 313 : 365;
      const cy = palette.motif === 'repeat' ? 548 : 258;
      for (let j = 0; j < count; j++) {
        ctx.globalAlpha = 0.16 + (j % 4) * 0.05;
        const radius = 30 + 12.5 * j;
        ctx.beginPath();
        for (let i = 0; i < sinTheta.length; i++) {
          const shape = 1 + 0.18 * sinTheta[i] * cosTheta[i] + 0.1 * wave * cosTheta[i];
          const x = cx + radius * shape * cosTheta[i];
          const y = cy + radius * shape * sinTheta[i] * 0.72;
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        }
        ctx.closePath();
        ctx.stroke();
      }
    } else if (['race', 'podium'].includes(palette.motif)) {
      for (let i = 0; i < 16; i++) {
        ctx.globalAlpha = 0.05 + (i % 4) * 0.035;
        ctx.fillRect(i * 27 + wave * 10, 590 - (i % 5) * 16, 12, 280);
      }
    } else if (['ribbon', 'print'].includes(palette.motif)) {
      for (let i = 0; i < 18; i++) {
        ctx.globalAlpha = 0.12 + (i % 3) * 0.06;
        ctx.beginPath();
        ctx.moveTo(-20, 540 + i * 10);
        ctx.bezierCurveTo(100, 780 - wave * 105, 271, 470 + i * 12, 424, 620 + i * 13);
        ctx.stroke();
      }
    } else {
      ctx.translate(328, 345);
      ctx.rotate(((-17 + wave * 5) * Math.PI) / 180);
      ctx.translate(-328, -345);
      for (let i = 0; i < 15; i++) {
        ctx.globalAlpha = 0.1 + (i % 3) * 0.06;
        ctx.strokeRect(224 - i * 13, 144 - i * 8, 203 + i * 26, 376 + i * 22);
      }
      ctx.translate(328, 345);
      ctx.rotate(((17 - wave * 5) * Math.PI) / 180);
      ctx.translate(-328, -345);
    }
    ctx.fillStyle = '#fff';
    ctx.globalAlpha = 0.13;
    for (let i = 0; i < grain.length; i += 2) ctx.fillRect(grain[i] * 400, grain[i + 1] * 800, 1, 1);
    ctx.restore();
  }

  function mountBackdrop(container) {
    const canvas = document.createElement('canvas');
    const ctx = canvas.getContext('2d', { alpha: false });
    if (!ctx) return () => {};
    container.replaceChildren(canvas);
    let lastPalette;
    let lastTime;
    return (palette, time, density) => {
      const pixelRatio = Math.min(window.devicePixelRatio || 1, 1.5);
      const width = Math.max(1, Math.round(container.clientWidth * pixelRatio));
      const height = Math.max(1, Math.round(container.clientHeight * pixelRatio));
      const resized = canvas.width !== width || canvas.height !== height;
      if (resized) {
        canvas.width = width;
        canvas.height = height;
      }
      if (!resized && lastPalette === palette && lastTime === time) return;
      lastPalette = palette;
      lastTime = time;
      paint(ctx, width, height, palette, time, density);
    };
  }

  function raceModel(rows, winner) {
    const byMonth = Array.from({ length: 12 }, (_, i) =>
      (rows.find((item) => Number(item.month) === i + 1)?.artists || []).slice(0, 5)
    );
    const peak = Math.max(1, ...byMonth.flat().map((row) => Math.max(0, Number(row.played_seconds) || 0)));
    return { byMonth, peak, winner };
  }

  function raceFrame(model, elapsed, duration) {
    const step = Math.floor(Math.max(12000, duration - 2600) / 12);
    const index = Math.min(12, Math.floor(elapsed / step));
    const finale = index === 12;
    const rows = finale ? (model.winner ? [model.winner] : []) : model.byMonth[index];
    return {
      index,
      rows,
      label: finale
        ? model.winner
          ? 'Your artist of the year'
          : 'No annual leader yet'
        : rows.length
          ? months[index]
          : `${months[index]} · No listening data`,
      finale,
      peak: model.peak
    };
  }

  function poster(palette, info, square) {
    const canvas = document.createElement('canvas');
    canvas.width = 1080;
    canvas.height = square ? 1080 : 1920;
    const ctx = canvas.getContext('2d');
    paint(ctx, 1080, canvas.height, palette, 0.6, 0.5);
    const scale = square ? 1 : 1.24;
    function label(value, x, y, size, width = 936, accent = false) {
      ctx.font = `900 ${size}px "Arial Narrow", Arial, sans-serif`;
      ctx.fillStyle = accent ? palette.accent : '#fcf4ff';
      const text = String(value).replace(/[\r\n]+/g, ' ');
      let fitted = text;
      if (ctx.measureText(text).width > width) {
        const glyphs = Array.from(text);
        while (glyphs.length && ctx.measureText(glyphs.join('') + '…').width > width) glyphs.pop();
        fitted = glyphs.join('') + '…';
      }
      ctx.fillText(fitted, x, y);
    }
    ctx.fillStyle = palette.ink;
    ctx.fillRect(70, 76, 938, 16);
    label('AOEDE / WRAPPED', 70, 156 * scale, 42, 936, true);
    label(info.year, 57, 342 * scale, 212, 936, true);
    label(info.username, 70, 426 * scale, 65);
    label(info.listened, 70, 533 * scale, 67, 472, true);
    label(info.plays, 580, 533 * scale, 67, 421, true);
    label('TIME LISTENED', 70, 570 * scale, 27);
    label('TRACKED LISTENS', 580, 570 * scale, 27);
    label('TOP ARTISTS', 70, 668 * scale, 35, 472, true);
    label('TOP SONGS', 580, 668 * scale, 35, 421, true);
    for (let i = 0; i < 5; i++) {
      const y = 618 * scale + 107 + i * (square ? 58 : 116);
      if (info.artists[i]) label(`${i + 1}  ${info.artists[i]}`, 70, y, 36, 472);
      if (info.songs[i]) label(`${i + 1}  ${info.songs[i]}`, 580, y, 36, 421);
    }
    if (!info.artists.length) label('No artists yet', 70, 795 * scale, 32, 472);
    if (!info.songs.length) label('No songs yet', 580, 795 * scale, 32, 421);
    label('THE SHAPE OF YOUR SOUND', 70, canvas.height - 58, 29, 936, true);
    return new Promise((resolve, reject) =>
      canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error('Could not export Wrapped'))), 'image/png')
    );
  }

  window.AoedeWrappedGraphics = { ease, months, mountBackdrop, raceModel, raceFrame, poster };
})();
