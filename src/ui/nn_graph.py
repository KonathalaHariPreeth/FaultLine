from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

import networkx as nx
import streamlit as st

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Inter', 'Segoe UI', system-ui, -apple-system, sans-serif; }
  body { overflow: hidden; user-select: none; background: transparent; }
  #wrap {
    display: flex; flex-direction: column; width: 100%; height: __HEIGHT__px;
    border-radius: 12px; overflow: hidden; border: 1px solid #1e293b;
    background: #070b14; color: #e2e8f0;
  }
  .topbar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 6px; padding: 7px 10px; background: #0b1120;
    border-bottom: 1px solid #1e293b; z-index: 10;
  }
  .btn-group { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
  .topbar button {
    background: #151e32; color: #cbd5e1; border: 1px solid #28354d;
    padding: 4px 9px; border-radius: 6px; font-size: 11px; font-weight: 600;
    cursor: pointer; transition: background 0.15s, border-color 0.15s, color 0.15s;
  }
  .topbar button:hover { background: #1e293b; border-color: #38bdf8; color: #38bdf8; }
  .topbar button.active { background: #0ea5e9; border-color: #38bdf8; color: #070b14; }
  #stage {
    position: relative; flex: 1; width: 100%; overflow: hidden;
    background-color: #070b14;
    background-image:
      radial-gradient(rgba(148, 163, 184, 0.16) 1px, transparent 1px),
      radial-gradient(circle at 50% 45%, #0f172a 0%, #070b14 78%);
    background-size: 28px 28px, 100% 100%;
  }
  canvas { display: block; width: 100%; height: 100%; cursor: grab; }
  canvas.panning { cursor: grabbing; }
  canvas.hovering { cursor: pointer; }
  .footer {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 8px; padding: 6px 10px; background: #0b1120;
    border-top: 1px solid #1e293b; font-size: 11px; color: #94a3b8;
  }
  .legend { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }
  .legend span { display: inline-flex; align-items: center; gap: 6px; color: #cbd5e1; }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  #tooltip {
    position: absolute; pointer-events: none; display: none; z-index: 20; max-width: 330px;
    background: rgba(9, 14, 26, 0.96);
    border: 1px solid rgba(56, 189, 248, 0.45); border-radius: 9px;
    padding: 9px 12px; font-size: 11.5px; line-height: 1.45;
    box-shadow: 0 12px 30px rgba(0, 0, 0, 0.6); color: #f1f5f9;
  }
  #tooltip .t-title { font-weight: 700; font-size: 12px; margin-bottom: 3px; word-break: break-all; }
  #tooltip .t-meta { color: #94a3b8; font-size: 10.5px; }
  #tooltip .t-score { color: #34d399; font-weight: 600; font-size: 10.5px; margin-top: 2px; }
  #tooltip .t-sig {
    margin-top: 6px; padding: 4px 7px; background: #0f172a; color: #38bdf8;
    border-radius: 5px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 10.5px; word-break: break-all;
  }
</style>
</head>
<body>
<div id="wrap">
  <div class="topbar">
    <div class="btn-group">
      <button id="btnWave" class="active">Replay</button>
      <button id="btnPlay">Pause</button>
      <button id="btnSpeed">1x</button>
      <button id="btnLayout"></button>
      <button id="btnIsolated" style="display:none;"></button>
    </div>
    <div class="btn-group">
      <button id="btnZoomOut">-</button>
      <button id="btnZoomIn">+</button>
      <button id="btnFit">Fit</button>
      <button id="btnReset">Reset</button>
    </div>
  </div>
  <div id="stage">
    <canvas id="nnCanvas"></canvas>
    <div id="tooltip"></div>
  </div>
  <div class="footer">
    <div class="legend" id="legendBar"></div>
    <div class="hint">Drag nodes · Pan canvas · Scroll to zoom · Click node to spotlight</div>
  </div>
</div>
<script>
const DATA = __GRAPH_DATA__;
const stage = document.getElementById("stage");
const canvas = document.getElementById("nnCanvas");
const ctx = canvas.getContext("2d", { alpha: true });
const tooltip = document.getElementById("tooltip");
const legendBar = document.getElementById("legendBar");
const btnWave = document.getElementById("btnWave");
const btnPlay = document.getElementById("btnPlay");
const btnSpeed = document.getElementById("btnSpeed");
const btnLayout = document.getElementById("btnLayout");
const btnIsolated = document.getElementById("btnIsolated");

const NODE_R = 20;

let W = 0, H = 0, dpr = Math.min(window.devicePixelRatio || 1, 2);
let cam = { x: 0, y: 0, zoom: 1 };
let layoutMode = "flow";
let paused = false;
let speedIdx = 1;
const speeds = [0.75, 1.4, 2.4];
const speedLabels = ["0.5x", "1x", "2x"];
let waveTime = 0;
let lastTs = performance.now();

let hoveredId = null;
let selectedId = null;
let dragNode = null;
let isPanning = false;
let pointerDown = { x: 0, y: 0 };
let dragMoved = false;
let dragOffset = { x: 0, y: 0 };
let panStart = { x: 0, y: 0 };

const glowSprites = Object.create(null);
const haloSprites = Object.create(null);

function getGlowSprite(color) {
  if (glowSprites[color]) return glowSprites[color];
  const s = document.createElement("canvas");
  s.width = 48;
  s.height = 48;
  const gctx = s.getContext("2d");
  const grad = gctx.createRadialGradient(24, 24, 0, 24, 24, 24);
  grad.addColorStop(0, "#ffffff");
  grad.addColorStop(0.28, color);
  grad.addColorStop(0.65, color + "44");
  grad.addColorStop(1, "rgba(0,0,0,0)");
  gctx.fillStyle = grad;
  gctx.fillRect(0, 0, 48, 48);
  glowSprites[color] = s;
  return s;
}

function getHaloSprite(color) {
  if (haloSprites[color]) return haloSprites[color];
  const s = document.createElement("canvas");
  s.width = 96;
  s.height = 96;
  const hctx = s.getContext("2d");
  const grad = hctx.createRadialGradient(48, 48, 12, 48, 48, 48);
  grad.addColorStop(0, color + "77");
  grad.addColorStop(0.55, color + "26");
  grad.addColorStop(1, "rgba(0,0,0,0)");
  hctx.fillStyle = grad;
  hctx.fillRect(0, 0, 96, 96);
  haloSprites[color] = s;
  return s;
}

const allNodes = DATA.nodes.map(n => ({ ...n, x: 0, y: 0, r: NODE_R, glow: 0, colIdx: 0 }));
const allNodeMap = Object.fromEntries(allNodes.map(n => [n.id, n]));
const allEdges = DATA.edges.filter(e => allNodeMap[e.source] && allNodeMap[e.target]);
const isolatedCount = allNodes.filter(n => n.isolated).length;
const connectedCount = allNodes.length - isolatedCount;
let showIsolated = DATA.mode === "query" || connectedCount === 0 || isolatedCount <= 3;

let visibleNodes = [];
let visibleEdges = [];
let guideColumns = [];
let guideRings = [];
let adjMap = new Map();

const legendItems = DATA.mode === "query"
  ? [
      ["#38bdf8", "Query Input"],
      ["#f59e0b", "Vector Seed"],
      ["#10b981", "Graph Hop"],
      ["#a78bfa", "Top-N Output"]
    ]
  : [
      ["#38bdf8", "Files / Entrypoints"],
      ["#a78bfa", "Classes"],
      ["#10b981", "Core Methods"],
      ["#f59e0b", "Helpers / Functions"]
    ];

legendBar.innerHTML = legendItems
  .map(([c, label]) => `<span><i class="dot" style="background:${c};box-shadow:0 0 8px ${c}"></i>${label}</span>`)
  .join("");

function updateButtons() {
  btnLayout.textContent = layoutMode === "flow" ? "Layout: Flow" : "Layout: Radial";
  btnPlay.textContent = paused ? "Play" : "Pause";
  btnSpeed.textContent = speedLabels[speedIdx];
  if (DATA.mode === "repo" && isolatedCount > 0 && connectedCount > 0) {
    btnIsolated.style.display = "inline-block";
    btnIsolated.textContent = showIsolated ? `Hide Isolated (${isolatedCount})` : `Show Isolated (${isolatedCount})`;
    btnIsolated.classList.toggle("active", !showIsolated);
  }
}

function rebuildVisible() {
  visibleNodes = showIsolated ? allNodes : allNodes.filter(n => !n.isolated);
  const visSet = new Set(visibleNodes.map(n => n.id));
  visibleEdges = allEdges.filter(e => visSet.has(e.source) && visSet.has(e.target));
  adjMap = new Map();
  visibleEdges.forEach(e => {
    if (!adjMap.has(e.source)) adjMap.set(e.source, new Set());
    if (!adjMap.has(e.target)) adjMap.set(e.target, new Set());
    adjMap.get(e.source).add(e.target);
    adjMap.get(e.target).add(e.source);
  });
  if (selectedId && !visSet.has(selectedId)) selectedId = null;
}

function resolveCollisions(list, minDx, minDy, steps) {
  for (let s = 0; s < steps; s++) {
    for (let i = 0; i < list.length; i++) {
      for (let j = i + 1; j < list.length; j++) {
        const a = list[i];
        const b = list[j];
        let dx = b.x - a.x;
        let dy = b.y - a.y;
        const d = Math.hypot(dx / minDx, dy / minDy);
        if (d < 1.0) {
          if (d < 0.001) { dx = 1; dy = 1; }
          const push = (1.0 - d) * 0.5;
          const ux = (dx / (d || 1)) * push;
          const uy = (dy / (d || 1)) * push;
          a.x -= ux; a.y -= uy;
          b.x += ux; b.y += uy;
        }
      }
    }
  }
}

function layoutNodes() {
  rebuildVisible();
  guideColumns = [];
  guideRings = [];

  const byLayer = new Map();
  visibleNodes.forEach(n => {
    if (!byLayer.has(n.layer)) byLayer.set(n.layer, []);
    byLayer.get(n.layer).push(n);
  });
  const sortedLayers = Array.from(byLayer.keys()).sort((a, b) => a - b);

  if (layoutMode === "flow") {
    const maxPerCol = 6;
    const rowGap = 94;
    const subColGap = 172;
    const layerGap = 230;
    let cursorX = 0;

    sortedLayers.forEach((layerKey, colIdx) => {
      const list = byLayer.get(layerKey);
      const subCols = Math.max(1, Math.ceil(list.length / maxPerCol));
      const perCol = Math.ceil(list.length / subCols);
      const blockW = (subCols - 1) * subColGap;
      let minY = Infinity, maxY = -Infinity;

      list.forEach((n, i) => {
        const sc = Math.floor(i / perCol);
        const row = i % perCol;
        const colCount = Math.min(perCol, list.length - sc * perCol);
        const colH = (colCount - 1) * rowGap;
        n.colIdx = colIdx;
        n.x = cursorX + sc * subColGap;
        n.y = -colH / 2 + row * rowGap;
        minY = Math.min(minY, n.y);
        maxY = Math.max(maxY, n.y);
      });

      const label = (DATA.layer_labels && DATA.layer_labels[layerKey]) || `LAYER ${colIdx + 1}`;
      guideColumns.push({
        x: cursorX + blockW / 2,
        w: blockW + 174,
        topY: minY - 58,
        botY: maxY + 66,
        label
      });
      cursorX += blockW + layerGap;
    });

    if (visibleNodes.length) {
      const cx = visibleNodes.reduce((s, n) => s + n.x, 0) / visibleNodes.length;
      const cy = visibleNodes.reduce((s, n) => s + n.y, 0) / visibleNodes.length;
      visibleNodes.forEach(n => { n.x -= cx; n.y -= cy; });
      guideColumns.forEach(c => { c.x -= cx; c.topY -= cy; c.botY -= cy; });
    }
  } else {
    const arcSpace = 152;
    const ringGap = 155;
    let prevR = 0;

    sortedLayers.forEach((layerKey, idx) => {
      const list = byLayer.get(layerKey);
      const label = (DATA.layer_labels && DATA.layer_labels[layerKey]) || `RING ${idx + 1}`;
      if (idx === 0 && list.length === 1) {
        list[0].colIdx = 0;
        list[0].x = 0;
        list[0].y = 0;
        prevR = 45;
        return;
      }
      const needR = (list.length * arcSpace) / (Math.PI * 2);
      const r = idx === 0 ? Math.max(135, needR) : Math.max(prevR + ringGap, needR);
      const rx = r * 1.24;
      const ry = r * 0.92;
      list.forEach((n, i) => {
        const ang = -Math.PI / 2 + (i * Math.PI * 2) / list.length;
        n.colIdx = idx;
        n.x = Math.cos(ang) * rx;
        n.y = Math.sin(ang) * ry;
      });
      guideRings.push({ rx, ry, label });
      prevR = r;
    });

    resolveCollisions(visibleNodes, 148, 96, 22);
  }
}

function fitView() {
  if (!visibleNodes.length || !W || !H) return;
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  visibleNodes.forEach(n => {
    minX = Math.min(minX, n.x - 92);
    maxX = Math.max(maxX, n.x + 92);
    minY = Math.min(minY, n.y - 60);
    maxY = Math.max(maxY, n.y + 68);
  });
  const bw = Math.max(220, maxX - minX);
  const bh = Math.max(180, maxY - minY);
  const zoom = Math.min(1.18, Math.max(0.3, Math.min((W - 56) / bw, (H - 56) / bh)));
  cam.zoom = zoom;
  cam.x = W / 2 - ((minX + maxX) / 2) * zoom;
  cam.y = H / 2 - ((minY + maxY) / 2) * zoom;
}

function resize(resetCam = false) {
  const rect = stage.getBoundingClientRect();
  W = rect.width;
  H = rect.height;
  canvas.width = Math.round(W * dpr);
  canvas.height = Math.round(H * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  if (resetCam) fitView();
}

function screenToWorld(sx, sy) {
  return { x: (sx - cam.x) / cam.zoom, y: (sy - cam.y) / cam.zoom };
}

function getEdgeGeom(a, b, idx) {
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const dist = Math.hypot(dx, dy) || 1;
  const rStart = a.r + 2;
  const rEnd = b.r + 7;

  if (layoutMode === "flow") {
    if (Math.abs(dx) < 55) {
      const side = idx % 2 === 0 ? 1 : -1;
      const p0 = { x: a.x + side * rStart, y: a.y };
      const p3 = { x: b.x + side * rEnd, y: b.y };
      const bend = side * Math.max(58, Math.min(125, Math.abs(dy) * 0.48));
      return {
        p0,
        cp1: { x: p0.x + bend, y: a.y + dy * 0.22 },
        cp2: { x: p3.x + bend, y: b.y - dy * 0.22 },
        p3
      };
    }
    const dir = dx >= 0 ? 1 : -1;
    const p0 = { x: a.x + dir * rStart, y: a.y };
    const p3 = { x: b.x - dir * rEnd, y: b.y };
    const span = Math.max(50, Math.abs(p3.x - p0.x) * 0.46);
    return {
      p0,
      cp1: { x: p0.x + dir * span, y: a.y },
      cp2: { x: p3.x - dir * span, y: b.y },
      p3
    };
  }

  const ux = dx / dist;
  const uy = dy / dist;
  const p0 = { x: a.x + ux * rStart, y: a.y + uy * rStart };
  const p3 = { x: b.x - ux * rEnd, y: b.y - uy * rEnd };
  const midX = (p0.x + p3.x) * 0.5;
  const midY = (p0.y + p3.y) * 0.5;
  const bend = Math.min(54, dist * 0.14) * (idx % 2 === 0 ? 1 : -1);
  const c = { x: midX - uy * bend, y: midY + ux * bend };
  return { p0, cp1: c, cp2: c, p3 };
}

function evalCubic(g, t) {
  const u = 1 - t;
  const u2 = u * u;
  const t2 = t * t;
  const x = u2 * u * g.p0.x + 3 * u2 * t * g.cp1.x + 3 * u * t2 * g.cp2.x + t2 * t * g.p3.x;
  const y = u2 * u * g.p0.y + 3 * u2 * t * g.cp1.y + 3 * u * t2 * g.cp2.y + t2 * t * g.p3.y;
  const tx = 3 * u2 * (g.cp1.x - g.p0.x) + 6 * u * t * (g.cp2.x - g.cp1.x) + 3 * t2 * (g.p3.x - g.cp2.x);
  const ty = 3 * u2 * (g.cp1.y - g.p0.y) + 6 * u * t * (g.cp2.y - g.cp1.y) + 3 * t2 * (g.p3.y - g.cp2.y);
  return { x, y, angle: Math.atan2(ty, tx) };
}

function roundRectPath(x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + w - r, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r);
  ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

function isHighlighted(id, focusId) {
  if (!focusId) return true;
  if (id === focusId) return true;
  const nbrs = adjMap.get(focusId);
  return nbrs ? nbrs.has(id) : false;
}

function render(now) {
  const dt = Math.min(0.05, (now - lastTs) / 1000);
  lastTs = now;
  const speed = speeds[speedIdx];
  const maxCols = Math.max(2, ...visibleNodes.map(n => n.colIdx + 1));
  const cycleLen = maxCols + 0.85;

  if (!paused) {
    waveTime = (waveTime + dt * 1.15 * speed) % cycleLen;
  }

  ctx.clearRect(0, 0, W, H);
  stage.style.backgroundPosition = `${cam.x % 28}px ${cam.y % 28}px, 0 0`;

  const focusId = hoveredId || selectedId;
  for (let i = 0; i < visibleNodes.length; i++) {
    visibleNodes[i].glow = Math.max(0, visibleNodes[i].glow - dt * 1.6);
  }

  ctx.save();
  ctx.translate(cam.x, cam.y);
  ctx.scale(cam.zoom, cam.zoom);

  for (let i = 0; i < guideColumns.length; i++) {
    const col = guideColumns[i];
    roundRectPath(col.x - col.w / 2, col.topY + 14, col.w, Math.max(76, col.botY - col.topY - 14), 14);
    ctx.fillStyle = "rgba(15, 23, 42, 0.42)";
    ctx.fill();
    ctx.strokeStyle = "rgba(56, 189, 248, 0.14)";
    ctx.lineWidth = 1;
    ctx.setLineDash([5, 6]);
    ctx.stroke();
    ctx.setLineDash([]);

    ctx.font = "700 10.5px Inter, Segoe UI, sans-serif";
    ctx.textAlign = "center";
    ctx.fillStyle = "rgba(148, 163, 184, 0.85)";
    ctx.fillText(col.label, col.x, col.topY + 2);
  }

  for (let i = 0; i < guideRings.length; i++) {
    const ring = guideRings[i];
    ctx.strokeStyle = "rgba(56, 189, 248, 0.14)";
    ctx.lineWidth = 1.1;
    ctx.setLineDash([5, 7]);
    ctx.beginPath();
    ctx.ellipse(0, 0, ring.rx, ring.ry, 0, 0, Math.PI * 2);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.font = "700 10.5px Inter, Segoe UI, sans-serif";
    ctx.textAlign = "center";
    ctx.fillStyle = "rgba(148, 163, 184, 0.72)";
    ctx.fillText(ring.label, 0, -ring.ry - 12);
  }

  for (let idx = 0; idx < visibleEdges.length; idx++) {
    const e = visibleEdges[idx];
    const a = allNodeMap[e.source];
    const b = allNodeMap[e.target];
    if (Math.hypot(b.x - a.x, b.y - a.y) < 4) continue;
    const g = getEdgeGeom(a, b, idx);
    const focused = !focusId || e.source === focusId || e.target === focusId;
    const localT = waveTime - a.colIdx * 0.78;
    const waveActive = localT >= 0 && localT <= 1.0;

    ctx.globalAlpha = focused ? (focusId ? 0.92 : (waveActive ? 0.74 : 0.28)) : 0.05;
    ctx.strokeStyle = e.color;
    ctx.lineWidth = focused && (focusId || waveActive) ? 2.1 : 1.25;
    if (e.dashed) ctx.setLineDash([5, 5]);
    ctx.beginPath();
    ctx.moveTo(g.p0.x, g.p0.y);
    ctx.bezierCurveTo(g.cp1.x, g.cp1.y, g.cp2.x, g.cp2.y, g.p3.x, g.p3.y);
    ctx.stroke();
    if (e.dashed) ctx.setLineDash([]);

    const arr = evalCubic(g, 0.98);
    ctx.save();
    ctx.translate(arr.x, arr.y);
    ctx.rotate(arr.angle);
    ctx.fillStyle = e.color;
    ctx.beginPath();
    ctx.moveTo(4.5, 0);
    ctx.lineTo(-4.5, -3.2);
    ctx.lineTo(-4.5, 3.2);
    ctx.closePath();
    ctx.fill();
    ctx.restore();

    if (focusId && focused && e.label) {
      const mid = evalCubic(g, 0.5);
      ctx.globalAlpha = 1.0;
      ctx.font = "700 9.5px Inter, Segoe UI, sans-serif";
      const tw = ctx.measureText(e.label).width;
      roundRectPath(mid.x - tw / 2 - 6, mid.y - 9, tw + 12, 18, 5);
      ctx.fillStyle = "rgba(7, 11, 20, 0.94)";
      ctx.fill();
      ctx.strokeStyle = e.color;
      ctx.lineWidth = 1;
      ctx.stroke();
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillStyle = "#f8fafc";
      ctx.fillText(e.label, mid.x, mid.y);
    }

    if (focused) {
      const sprite = getGlowSprite(e.color);
      const drawPulse = (t, size, alpha) => {
        for (let k = 0; k < 3; k++) {
          const tk = Math.max(0, t - k * 0.032);
          const pt = evalCubic(g, tk);
          const sz = size * (1 - k * 0.22);
          ctx.globalAlpha = alpha * (1 - k * 0.28);
          ctx.drawImage(sprite, pt.x - sz, pt.y - sz, sz * 2, sz * 2);
        }
      };

      if (waveActive) {
        drawPulse(localT, 11, 1.0);
        if (localT > 0.84) b.glow = Math.max(b.glow, 1.0);
        if (localT < 0.22) a.glow = Math.max(a.glow, 0.85);
      } else if (focusId) {
        const ambientT = ((now * 0.00065 * speed) + idx * 0.23) % 1;
        drawPulse(ambientT, 9, 0.9);
      }
    }
  }

  for (let idx = 0; idx < visibleNodes.length; idx++) {
    const n = visibleNodes[idx];
    const highlighted = isHighlighted(n.id, focusId);
    const isSel = n.id === selectedId || n.id === hoveredId;
    const r = n.r + (isSel ? 2.5 : 0);
    const breath = n.is_top ? (0.35 + 0.25 * Math.sin(now * 0.005 + idx)) : 0;
    const pulse = Math.max(n.glow, breath);

    ctx.globalAlpha = highlighted ? 1.0 : 0.16;

    if (pulse > 0.08 || isSel) {
      const haloR = r + 15 + pulse * 10;
      ctx.globalAlpha = (highlighted ? 0.85 : 0.1) * (isSel ? 1.0 : pulse);
      ctx.drawImage(getHaloSprite(n.color), n.x - haloR, n.y - haloR, haloR * 2, haloR * 2);

      ctx.beginPath();
      ctx.arc(n.x, n.y, r + 4.5 + pulse * 4, 0, Math.PI * 2);
      ctx.strokeStyle = isSel ? "#38bdf8" : n.color;
      ctx.globalAlpha = (highlighted ? 0.45 : 0.06) * (isSel ? 1.0 : pulse);
      ctx.lineWidth = 1.6;
      ctx.stroke();
      ctx.globalAlpha = highlighted ? 1.0 : 0.16;
    }

    ctx.beginPath();
    ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
    ctx.fillStyle = isSel ? "#17253d" : "#0d1526";
    ctx.fill();

    if (pulse > 0.15 || n.is_top) {
      ctx.beginPath();
      ctx.arc(n.x, n.y, r - 1.5, 0, Math.PI * 2);
      ctx.fillStyle = n.color;
      ctx.globalAlpha = (highlighted ? 0.22 : 0.04) * Math.max(pulse, n.is_top ? 0.45 : 0);
      ctx.fill();
      ctx.globalAlpha = highlighted ? 1.0 : 0.16;
    }

    ctx.beginPath();
    ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
    ctx.lineWidth = isSel ? 2.8 : (pulse > 0.35 ? 2.4 : 1.9);
    ctx.strokeStyle = isSel ? "#f8fafc" : n.color;
    ctx.stroke();

    if (n.badge) {
      ctx.font = "700 10px Inter, Segoe UI, sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillStyle = isSel || pulse > 0.45 ? "#ffffff" : n.color;
      ctx.fillText(n.badge, n.x, n.y + 0.5);
    }

    const titleText = n.label.length > 21 ? n.label.slice(0, 20) + "..." : n.label;
    ctx.font = isSel || n.is_top ? "700 11px Inter, Segoe UI, sans-serif" : "600 10.5px Inter, Segoe UI, sans-serif";
    const tw = ctx.measureText(titleText).width;
    const pillY = n.y + r + 6;
    roundRectPath(n.x - tw / 2 - 6, pillY, tw + 12, 16, 5);
    ctx.fillStyle = "rgba(7, 11, 20, 0.82)";
    ctx.fill();

    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = isSel ? "#38bdf8" : "#f1f5f9";
    ctx.fillText(titleText, n.x, pillY + 8.5);

    ctx.font = "500 9px Inter, Segoe UI, sans-serif";
    ctx.fillStyle = "#94a3b8";
    const subText = n.sub_label.length > 24 ? n.sub_label.slice(0, 23) + "..." : n.sub_label;
    ctx.fillText(subText, n.x, pillY + 23);
  }

  ctx.globalAlpha = 1.0;
  ctx.restore();
  requestAnimationFrame(render);
}

function getScreenPos(evt) {
  const rect = canvas.getBoundingClientRect();
  return { x: evt.clientX - rect.left, y: evt.clientY - rect.top };
}

function findNodeAt(wx, wy) {
  for (let i = visibleNodes.length - 1; i >= 0; i--) {
    const n = visibleNodes[i];
    if (Math.hypot(wx - n.x, wy - n.y) <= n.r + 10) {
      return n;
    }
  }
  return null;
}

canvas.addEventListener("mousedown", evt => {
  const sp = getScreenPos(evt);
  const wp = screenToWorld(sp.x, sp.y);
  pointerDown = sp;
  dragMoved = false;
  const hit = findNodeAt(wp.x, wp.y);
  if (hit) {
    dragNode = hit;
    dragOffset = { x: hit.x - wp.x, y: hit.y - wp.y };
  } else {
    isPanning = true;
    panStart = { x: sp.x - cam.x, y: sp.y - cam.y };
    canvas.classList.add("panning");
  }
});

window.addEventListener("mousemove", evt => {
  const sp = getScreenPos(evt);
  if (dragNode || isPanning) {
    if (Math.hypot(sp.x - pointerDown.x, sp.y - pointerDown.y) > 4) dragMoved = true;
  }
  if (dragNode) {
    const wp = screenToWorld(sp.x, sp.y);
    dragNode.x = wp.x + dragOffset.x;
    dragNode.y = wp.y + dragOffset.y;
    tooltip.style.display = "none";
    return;
  }
  if (isPanning) {
    cam.x = sp.x - panStart.x;
    cam.y = sp.y - panStart.y;
    tooltip.style.display = "none";
    return;
  }
  if (sp.x < 0 || sp.y < 0 || sp.x > W || sp.y > H) {
    hoveredId = null;
    tooltip.style.display = "none";
    return;
  }
  const wp = screenToWorld(sp.x, sp.y);
  const hit = findNodeAt(wp.x, wp.y);
  hoveredId = hit ? hit.id : null;
  canvas.classList.toggle("hovering", Boolean(hit));
  if (hit) {
    tooltip.style.display = "block";
    tooltip.innerHTML = `
      <div class="t-title">${hit.full_id}</div>
      <div class="t-meta">${hit.role}${hit.file_path ? " · " + hit.file_path + " (" + hit.lines + ")" : ""}</div>
      ${hit.score_line ? `<div class="t-score">${hit.score_line}</div>` : ""}
      ${hit.signature ? `<div class="t-sig">${hit.signature}</div>` : ""}
    `;
    tooltip.style.left = Math.min(W - 340, Math.max(10, sp.x + 14)) + "px";
    tooltip.style.top = Math.min(H - 120, Math.max(10, sp.y - 10)) + "px";
  } else {
    tooltip.style.display = "none";
  }
});

window.addEventListener("mouseup", () => {
  if (!dragMoved) {
    if (dragNode) selectedId = selectedId === dragNode.id ? null : dragNode.id;
    else if (isPanning) selectedId = null;
  }
  dragNode = null;
  isPanning = false;
  canvas.classList.remove("panning");
});

canvas.addEventListener("wheel", evt => {
  evt.preventDefault();
  const sp = getScreenPos(evt);
  const factor = evt.deltaY < 0 ? 1.12 : 0.89;
  const nextZoom = Math.max(0.25, Math.min(2.5, cam.zoom * factor));
  cam.x = sp.x - (sp.x - cam.x) * (nextZoom / cam.zoom);
  cam.y = sp.y - (sp.y - cam.y) * (nextZoom / cam.zoom);
  cam.zoom = nextZoom;
}, { passive: false });

function zoomCenter(factor) {
  const nextZoom = Math.max(0.25, Math.min(2.5, cam.zoom * factor));
  cam.x = W / 2 - (W / 2 - cam.x) * (nextZoom / cam.zoom);
  cam.y = H / 2 - (H / 2 - cam.y) * (nextZoom / cam.zoom);
  cam.zoom = nextZoom;
}

btnWave.addEventListener("click", () => {
  waveTime = 0;
  paused = false;
  updateButtons();
});
btnPlay.addEventListener("click", () => {
  paused = !paused;
  updateButtons();
});
btnSpeed.addEventListener("click", () => {
  speedIdx = (speedIdx + 1) % speeds.length;
  updateButtons();
});
btnLayout.addEventListener("click", () => {
  layoutMode = layoutMode === "flow" ? "radial" : "flow";
  updateButtons();
  layoutNodes();
  fitView();
});
document.getElementById("btnZoomIn").addEventListener("click", () => zoomCenter(1.2));
document.getElementById("btnZoomOut").addEventListener("click", () => zoomCenter(0.83));
document.getElementById("btnFit").addEventListener("click", fitView);
document.getElementById("btnReset").addEventListener("click", () => {
  selectedId = null;
  layoutNodes();
  fitView();
});
btnIsolated.addEventListener("click", () => {
  showIsolated = !showIsolated;
  updateButtons();
  layoutNodes();
  fitView();
});

window.addEventListener("resize", () => resize(false));
updateButtons();
layoutNodes();
resize(true);
requestAnimationFrame(render);
</script>
</body>
</html>
"""

EDGE_COLORS = {
    "CALLS": "#f97316",
    "IMPORTS": "#38bdf8",
    "DEFINES": "#64748b",
    "SEMANTIC": "#38bdf8",
    "RERANK": "#a78bfa",
}

TYPE_COLOR = {
    "file": "#38bdf8",
    "class": "#a78bfa",
    "function": "#f59e0b",
    "method": "#10b981",
}

TYPE_BADGE = {
    "file": "F",
    "class": "C",
    "function": "fn",
    "method": "m",
}


def _barycenter_sort(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_layer: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for n in nodes:
        by_layer[n["layer"]].append(n)

    neighbors: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        neighbors[e["source"]].append(e["target"])
        neighbors[e["target"]].append(e["source"])

    sorted_layers = sorted(by_layer.keys())
    pos_index: dict[str, float] = {}
    for layer in sorted_layers:
        by_layer[layer].sort(key=lambda x: (x.get("isolated", False), x["label"]))
        for idx, n in enumerate(by_layer[layer]):
            pos_index[n["id"]] = float(idx)

    for _ in range(3):
        for layer in sorted_layers:
            def avg_nbr(node: dict[str, Any]) -> tuple[bool, float, str]:
                nbrs = [pos_index[nb] for nb in neighbors.get(node["id"], []) if nb in pos_index]
                score = sum(nbrs) / len(nbrs) if nbrs else 9999.0
                return (node.get("isolated", False), score, node["label"])

            by_layer[layer].sort(key=avg_nbr)
            for idx, n in enumerate(by_layer[layer]):
                pos_index[n["id"]] = float(idx)

    ordered: list[dict[str, Any]] = []
    for layer in sorted_layers:
        ordered.extend(by_layer[layer])
    return ordered


def render_nn_graph(
    subgraph: nx.DiGraph,
    seed_ids: set[str] | None = None,
    top_ids: list[str] | set[str] | None = None,
    query_label: str = "",
    context_scores: dict[str, dict[str, Any]] | None = None,
    height_px: int = 540,
) -> None:
    if subgraph.number_of_nodes() == 0:
        st.info("No nodes to display for the current filter.")
        return

    seed_set = set(seed_ids or [])
    top_list = list(top_ids) if isinstance(top_ids, list) else list(top_ids or [])
    top_rank = {nid: idx + 1 for idx, nid in enumerate(top_list)}
    scores_map = context_scores or {}
    is_query_mode = bool(seed_set)

    payload_nodes: list[dict[str, Any]] = []
    payload_edges: list[dict[str, Any]] = []

    if is_query_mode:
        layer_labels = [
            "INPUT QUERY",
            "VECTOR SEEDS",
            "GRAPH HOPS",
            "TOP-N CONTEXT",
        ]
        payload_nodes.append(
            {
                "id": "__QUERY__",
                "label": "Query Prompt",
                "sub_label": "bge-small-en-v1.5",
                "full_id": query_label or "User Bug Report / Query",
                "role": "Input Embedding",
                "file_path": "",
                "lines": "",
                "signature": "",
                "score_line": "",
                "layer": 0,
                "color": "#38bdf8",
                "badge": "Q",
                "is_top": False,
                "isolated": False,
            }
        )
        payload_nodes.append(
            {
                "id": "__OUTPUT__",
                "label": "LLM Context",
                "sub_label": f"Top-{len(top_rank)} re-ranked",
                "full_id": "Re-Ranked Contexts -> Local Ollama LLM",
                "role": "Cross-Encoder Output",
                "file_path": "",
                "lines": "",
                "signature": "",
                "score_line": f"Top-{len(top_rank)} contexts selected",
                "layer": 3,
                "color": "#a78bfa",
                "badge": "LLM",
                "is_top": True,
                "isolated": False,
            }
        )

        for nid, attrs in subgraph.nodes(data=True):
            is_seed = nid in seed_set
            rank = top_rank.get(nid)
            sc = scores_map.get(nid, {})
            parts = []
            if sc.get("rerank_score") is not None:
                parts.append(f"Rerank: {sc['rerank_score']:.3f}")
            if sc.get("vector_score") is not None:
                parts.append(f"Vector: {sc['vector_score']:.3f}")
            if rank is not None:
                parts.append(f"Rank #{rank}")

            fpath = attrs.get("file_path", "")
            short_file = fpath.split("/")[-1] if fpath else attrs.get("node_type", "")
            sub_label = f"{'Seed' if is_seed else 'Hop 1+'} · {short_file}"

            payload_nodes.append(
                {
                    "id": nid,
                    "label": attrs.get("name", nid),
                    "sub_label": sub_label,
                    "full_id": nid,
                    "role": "Vector Seed (Hop 0)" if is_seed else "Graph-Discovered (Hop 1+)",
                    "file_path": fpath,
                    "lines": f"L{attrs.get('start_line', 1)}-L{attrs.get('end_line', 1)}",
                    "signature": attrs.get("signature", ""),
                    "score_line": " | ".join(parts),
                    "layer": 1 if is_seed else 2,
                    "color": "#f59e0b" if is_seed else "#10b981",
                    "badge": f"#{rank}" if rank else TYPE_BADGE.get(attrs.get("node_type", ""), ""),
                    "is_top": rank is not None,
                    "isolated": False,
                }
            )

            if is_seed:
                payload_edges.append(
                    {
                        "source": "__QUERY__",
                        "target": nid,
                        "label": "EMBED",
                        "color": EDGE_COLORS["SEMANTIC"],
                        "dashed": False,
                    }
                )
            if rank is not None:
                payload_edges.append(
                    {
                        "source": nid,
                        "target": "__OUTPUT__",
                        "label": f"#{rank}",
                        "color": EDGE_COLORS["RERANK"],
                        "dashed": False,
                    }
                )

        for u, v, attrs in subgraph.edges(data=True):
            rel = attrs.get("relation", "CALLS")
            payload_edges.append(
                {
                    "source": u,
                    "target": v,
                    "label": rel,
                    "color": EDGE_COLORS.get(rel, "#94a3b8"),
                    "dashed": rel == "IMPORTS",
                }
            )
    else:
        has_files = any(attrs.get("node_type") == "file" for _, attrs in subgraph.nodes(data=True))
        offset = 1 if has_files else 0
        layer_labels = (["FILES"] if has_files else []) + [
            "ENTRYPOINTS & CLASSES",
            "CORE METHODS",
            "HELPERS",
        ]

        call_in = {nid: 0 for nid in subgraph.nodes()}
        call_out = {nid: 0 for nid in subgraph.nodes()}
        for u, v, attrs in subgraph.edges(data=True):
            if attrs.get("relation") == "CALLS":
                call_out[u] += 1
                call_in[v] += 1

        for nid, attrs in subgraph.nodes(data=True):
            ntype = attrs.get("node_type", "function")
            deg = subgraph.degree(nid)
            is_isolated = deg == 0

            if ntype == "file":
                layer = 0
            elif ntype == "class":
                layer = offset
            elif ntype == "method":
                layer = offset + 1
            else:
                if call_out[nid] > 0 and call_in[nid] == 0:
                    layer = offset
                elif call_in[nid] > 0 and call_out[nid] == 0:
                    layer = offset + 2
                elif call_in[nid] > 0 and call_out[nid] > 0:
                    layer = offset + 1
                else:
                    layer = offset + 2

            fpath = attrs.get("file_path", "")
            short_file = fpath.split("/")[-1] if fpath else ntype
            color = "#38bdf8" if (ntype == "function" and layer == offset) else TYPE_COLOR.get(ntype, "#94a3b8")
            payload_nodes.append(
                {
                    "id": nid,
                    "label": attrs.get("name", nid),
                    "sub_label": f"{ntype} · {short_file}",
                    "full_id": nid,
                    "role": ntype.title(),
                    "file_path": fpath,
                    "lines": f"L{attrs.get('start_line', 1)}-L{attrs.get('end_line', 1)}",
                    "signature": attrs.get("signature", ""),
                    "score_line": f"Connections: {deg}" if deg else "",
                    "layer": layer,
                    "color": color,
                    "badge": TYPE_BADGE.get(ntype, ""),
                    "is_top": deg >= 4,
                    "isolated": is_isolated,
                }
            )

        for u, v, attrs in subgraph.edges(data=True):
            rel = attrs.get("relation", "CALLS")
            payload_edges.append(
                {
                    "source": u,
                    "target": v,
                    "label": rel,
                    "color": EDGE_COLORS.get(rel, "#94a3b8"),
                    "dashed": rel == "IMPORTS",
                }
            )

    payload_nodes = _barycenter_sort(payload_nodes, payload_edges)

    payload = {
        "mode": "query" if is_query_mode else "repo",
        "layer_labels": layer_labels,
        "nodes": payload_nodes,
        "edges": payload_edges,
    }
    html = (
        HTML_TEMPLATE
        .replace("__HEIGHT__", str(height_px))
        .replace("__GRAPH_DATA__", json.dumps(payload))
    )
    st.iframe(html, height=height_px + 12)