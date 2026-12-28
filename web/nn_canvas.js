(() => {
  const NODE_R = 20;
  const BLAST_DEPTHS = [1, 2, 3, 4, 6];
  const BLAST_HOP_COLORS = {
    0: "#ef4444",
    1: "#f97316",
    2: "#eab308",
    3: "#fb7185",
  };
  const SPEEDS = [0.75, 1.4, 2.4];
  const SPEED_LABELS = ["0.5x", "1x", "2x"];

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function normPath(p) {
    return String(p || "").replace(/\\/g, "/").replace(/^\.\//, "").trim();
  }

  function hopColor(hop) {
    if (hop <= 0) return BLAST_HOP_COLORS[0];
    if (hop === 1) return BLAST_HOP_COLORS[1];
    if (hop === 2) return BLAST_HOP_COLORS[2];
    return BLAST_HOP_COLORS[3];
  }

  function classifyRisk(extFilesCount, impactedCount) {
    if (extFilesCount >= 5 || impactedCount >= 12) return "Critical";
    if (extFilesCount >= 3 || impactedCount >= 6) return "High";
    if (extFilesCount >= 1 || impactedCount >= 2) return "Medium";
    return "Low";
  }

  class FaultLineNNGraph {
    constructor(mountEl, callbacks = {}) {
      this.mountEl = mountEl;
      this.callbacks = callbacks;
      this.glowSprites = Object.create(null);
      this.haloSprites = Object.create(null);

      this.W = 0;
      this.H = 0;
      this.dpr = Math.min(window.devicePixelRatio || 1, 2);
      this.cam = { x: 0, y: 0, zoom: 1 };
      this.layoutMode = "flow";
      this.paused = false;
      this.speedIdx = 1;
      this.waveTime = 0;
      this.lastTs = performance.now();

      this.data = null;
      this.allNodes = [];
      this.allNodeMap = {};
      this.allEdges = [];
      this.visibleNodes = [];
      this.visibleEdges = [];
      this.guideColumns = [];
      this.guideRings = [];
      this.adjMap = new Map();
      this.reverseAdj = new Map();
      this.isolatedCount = 0;
      this.connectedCount = 0;
      this.showIsolated = false;

      this.blastMode = false;
      this.blastDepth = 4;
      this.blastState = null;

      this.hoveredId = null;
      this.selectedId = null;
      this.dragNode = null;
      this.isPanning = false;
      this.pointerDown = { x: 0, y: 0 };
      this.pointerShift = false;
      this.dragMoved = false;
      this.dragOffset = { x: 0, y: 0 };
      this.panStart = { x: 0, y: 0 };
      this.rafId = null;
      this._destroyed = false;

      this._buildDom();
      this._bindEvents();
      this._startLoop();
    }

    _buildDom() {
      this.mountEl.innerHTML = `
        <div class="nn-wrap">
          <div class="nn-topbar">
            <div class="nn-btn-group">
              <button data-act="wave" class="active">Replay</button>
              <button data-act="play">Pause</button>
              <button data-act="speed">1x</button>
              <button data-act="layout">Layout: Flow</button>
              <button data-act="blast" title="Click any node (or Shift+Click) to trace upstream callers and files">Blast Radius</button>
              <button data-act="depth" style="display:none;" title="Max upstream hop depth">Depth: 4</button>
              <button data-act="isolated" style="display:none;"></button>
            </div>
            <div class="nn-btn-group">
              <button data-act="zoomOut">-</button>
              <button data-act="zoomIn">+</button>
              <button data-act="fit">Fit</button>
              <button data-act="reset">Reset</button>
            </div>
          </div>
          <div class="nn-stage">
            <canvas class="nn-canvas"></canvas>
            <div class="nn-blast-hud"></div>
            <div class="nn-tooltip"></div>
          </div>
          <div class="nn-footer">
            <div class="nn-legend"></div>
            <div class="nn-hint">Drag nodes · Pan · Scroll zoom · Click spotlight · Double-click code · Shift+Click Blast Radius</div>
          </div>
        </div>
      `;

      this.stage = this.mountEl.querySelector(".nn-stage");
      this.canvas = this.mountEl.querySelector(".nn-canvas");
      this.ctx = this.canvas.getContext("2d", { alpha: true });
      this.tooltip = this.mountEl.querySelector(".nn-tooltip");
      this.blastHud = this.mountEl.querySelector(".nn-blast-hud");
      this.legendBar = this.mountEl.querySelector(".nn-legend");
      this.hintBar = this.mountEl.querySelector(".nn-hint");

      this.btns = {};
      this.mountEl.querySelectorAll("[data-act]").forEach((b) => {
        this.btns[b.dataset.act] = b;
      });
    }

    getGlowSprite(color) {
      if (this.glowSprites[color]) return this.glowSprites[color];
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
      this.glowSprites[color] = s;
      return s;
    }

    getHaloSprite(color) {
      if (this.haloSprites[color]) return this.haloSprites[color];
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
      this.haloSprites[color] = s;
      return s;
    }

    loadData(DATA) {
      this.data = DATA || { mode: "repo", layer_labels: [], nodes: [], edges: [] };
      this.allNodes = (this.data.nodes || []).map((n) => ({
        ...n,
        x: 0,
        y: 0,
        r: NODE_R,
        glow: 0,
        colIdx: 0,
      }));
      this.allNodeMap = Object.fromEntries(this.allNodes.map((n) => [n.id, n]));
      this.allEdges = (this.data.edges || []).filter(
        (e) => this.allNodeMap[e.source] && this.allNodeMap[e.target]
      );
      this.isolatedCount = this.allNodes.filter((n) => n.isolated).length;
      this.connectedCount = this.allNodes.length - this.isolatedCount;
      this.showIsolated =
        this.data.mode === "query" || this.connectedCount === 0 || this.isolatedCount <= 3;

      this.blastMode = Boolean(this.data.blast_mode);
      this.blastDepth = Number(this.data.blast_depth) || 4;
      this.selectedId = this.data.initial_blast_id || null;
      this.hoveredId = null;
      this.waveTime = 0;

      this.updateButtons();
      this.layoutNodes();
      this.resize(true);
    }

    renderLegend() {
      const mode = this.data ? this.data.mode : "repo";
      const items = this.blastMode
        ? [
            ["#ef4444", "Blast Origin"],
            ["#f97316", "Hop 1 (Direct Caller)"],
            ["#eab308", "Hop 2 (Indirect)"],
            ["#fb7185", "Hop 3+ (Ripple)"],
          ]
        : mode === "query"
          ? [
              ["#38bdf8", "Query Input"],
              ["#f59e0b", "Vector Seed"],
              ["#10b981", "Graph Hop"],
              ["#a78bfa", "Top-N Output"],
            ]
          : [
              ["#38bdf8", "Files / Entrypoints"],
              ["#a78bfa", "Classes"],
              ["#10b981", "Core Methods"],
              ["#f59e0b", "Helpers / Functions"],
            ];

      this.legendBar.innerHTML = items
        .map(
          ([c, label]) =>
            `<span><i class="nn-dot" style="background:${c};box-shadow:0 0 8px ${c}"></i>${label}</span>`
        )
        .join("");
    }

    updateButtons() {
      this.btns.layout.textContent =
        this.layoutMode === "flow" ? "Layout: Flow" : "Layout: Radial";
      this.btns.play.textContent = this.paused ? "Play" : "Pause";
      this.btns.speed.textContent = SPEED_LABELS[this.speedIdx];
      this.btns.blast.classList.toggle("blast-active", this.blastMode);
      this.btns.blast.textContent = this.blastMode ? "Blast Radius: ON" : "Blast Radius";
      this.btns.depth.style.display = this.blastMode ? "inline-block" : "none";
      this.btns.depth.textContent = `Depth: ${this.blastDepth}`;
      this.hintBar.textContent = this.blastMode
        ? "Blast Radius Mode: Click node to trace upstream · Double-click to open source"
        : "Drag · Pan · Scroll zoom · Click spotlight · Double-click source · Shift+Click Blast";

      if (this.data && this.data.mode === "repo" && this.isolatedCount > 0 && this.connectedCount > 0) {
        this.btns.isolated.style.display = "inline-block";
        this.btns.isolated.textContent = this.showIsolated
          ? `Hide Isolated (${this.isolatedCount})`
          : `Show Isolated (${this.isolatedCount})`;
        this.btns.isolated.classList.toggle("active", !this.showIsolated);
      } else {
        this.btns.isolated.style.display = "none";
      }
      this.renderLegend();
    }

    rebuildVisible() {
      this.visibleNodes = this.showIsolated
        ? this.allNodes
        : this.allNodes.filter((n) => !n.isolated);
      const visSet = new Set(this.visibleNodes.map((n) => n.id));
      this.visibleEdges = this.allEdges.filter(
        (e) => visSet.has(e.source) && visSet.has(e.target)
      );
      this.adjMap = new Map();
      this.reverseAdj = new Map();

      this.visibleEdges.forEach((e) => {
        if (!this.adjMap.has(e.source)) this.adjMap.set(e.source, new Set());
        if (!this.adjMap.has(e.target)) this.adjMap.set(e.target, new Set());
        this.adjMap.get(e.source).add(e.target);
        this.adjMap.get(e.target).add(e.source);

        const rel = String(e.relation || e.label || "").toUpperCase();
        if (rel === "CALLS" || rel === "IMPORTS") {
          if (!this.reverseAdj.has(e.target)) this.reverseAdj.set(e.target, []);
          this.reverseAdj.get(e.target).push({ source: e.source, relation: rel });
        }
      });

      if (this.selectedId && !visSet.has(this.selectedId)) this.selectedId = null;
      this.recomputeBlast();
    }

    recomputeBlast() {
      if (
        !this.blastMode ||
        !this.selectedId ||
        this.selectedId === "__QUERY__" ||
        this.selectedId === "__OUTPUT__"
      ) {
        this.blastState = null;
        this.renderBlastHud();
        return;
      }

      const root = this.allNodeMap[this.selectedId];
      if (!root) {
        this.blastState = null;
        this.renderBlastHud();
        return;
      }

      const seeds = [this.selectedId];
      if (root.node_type === "file") {
        const fNorm = normPath(root.file_path || root.id);
        this.visibleNodes.forEach((n) => {
          if (n.id !== this.selectedId && normPath(n.file_path) === fNorm) {
            seeds.push(n.id);
          }
        });
      } else if (
        this.data &&
        this.data.initial_blast_id === this.selectedId &&
        Array.isArray(this.data.initial_seed_ids)
      ) {
        this.data.initial_seed_ids.forEach((sid) => {
          if (sid !== this.selectedId && this.allNodeMap[sid]) seeds.push(sid);
        });
      }

      const seedSet = new Set(seeds);
      const seedFiles = new Set(
        seeds
          .map((id) =>
            normPath((this.allNodeMap[id] && this.allNodeMap[id].file_path) || id.split("::")[0])
          )
          .filter(Boolean)
      );

      const hopMap = new Map();
      const queue = [];
      seeds.forEach((id) => {
        hopMap.set(id, { hop: 0, relation: "SEED" });
        queue.push({ id, depth: 0 });
      });

      const impactedNodes = [];
      const impactedEdgeSet = new Set();
      let maxHopReached = 0;

      while (queue.length > 0) {
        const { id: curr, depth } = queue.shift();
        if (depth >= this.blastDepth) continue;

        const incoming = this.reverseAdj.get(curr) || [];
        for (let i = 0; i < incoming.length; i++) {
          const { source, relation } = incoming[i];
          if (source === "__QUERY__" || source === "__OUTPUT__") continue;

          if (!hopMap.has(source)) {
            const nextHop = depth + 1;
            hopMap.set(source, { hop: nextHop, relation });
            maxHopReached = Math.max(maxHopReached, nextHop);
            impactedEdgeSet.add(`${source}->${curr}`);
            const nodeObj = this.allNodeMap[source];
            if (nodeObj) {
              impactedNodes.push({ node: nodeObj, hop: nextHop, relation });
            }
            queue.push({ id: source, depth: nextHop });
          } else {
            const srcInfo = hopMap.get(source);
            if (srcInfo && srcInfo.hop > depth) {
              impactedEdgeSet.add(`${source}->${curr}`);
            }
          }
        }
      }

      impactedNodes.sort((a, b) => a.hop - b.hop || a.node.label.localeCompare(b.node.label));

      const externalFileSet = new Set();
      impactedNodes.forEach((item) => {
        const fp = normPath(item.node.file_path || item.node.id.split("::")[0]);
        if (fp && !seedFiles.has(fp)) externalFileSet.add(fp);
      });
      const externalFiles = Array.from(externalFileSet).sort();
      const riskLevel = classifyRisk(externalFiles.length, impactedNodes.length);

      this.blastState = {
        rootId: this.selectedId,
        rootNode: root,
        seedSet,
        hopMap,
        impactedNodes,
        externalFiles,
        impactedEdgeSet,
        maxHopReached,
        riskLevel,
      };
      this.renderBlastHud();
    }

    focusWorldNode(nodeId) {
      const n = this.allNodeMap[nodeId];
      if (!n || !this.W || !this.H) return;
      this.cam.zoom = Math.max(this.cam.zoom, 0.9);
      this.cam.x = this.W / 2 - n.x * this.cam.zoom;
      this.cam.y = this.H / 2 - n.y * this.cam.zoom;
      n.glow = 1.0;
    }

    renderBlastHud() {
      if (!this.blastState) {
        this.blastHud.style.display = "none";
        this.blastHud.innerHTML = "";
        return;
      }

      const bs = this.blastState;
      const riskClass = `nn-risk-${bs.riskLevel.toLowerCase()}`;
      const topCallers = bs.impactedNodes.slice(0, 10);
      const callerRows = topCallers.length
        ? topCallers
            .map((item) => {
              const c = hopColor(item.hop);
              return `
                <button class="bh-item" data-nid="${escapeHtml(item.node.id)}" title="${escapeHtml(item.node.full_id)}">
                  <span class="bh-name">${escapeHtml(item.node.label)}</span>
                  <span class="bh-hop" style="background:${c}26;color:${c};border:1px solid ${c}66">H${item.hop} · ${escapeHtml(item.relation)}</span>
                </button>
              `;
            })
            .join("")
        : `<div class="bh-empty">Isolated — no upstream callers in this graph.</div>`;

      const fileRows = bs.externalFiles.length
        ? `<div class="bh-sec">Impacted External Files (${bs.externalFiles.length})</div>
           <div class="bh-list">${bs.externalFiles
             .slice(0, 8)
             .map(
               (f) =>
                 `<div class="bh-item" style="cursor:default;"><span class="bh-name">${escapeHtml(f)}</span></div>`
             )
             .join("")}</div>`
        : "";

      this.blastHud.innerHTML = `
        <div class="bh-head">
          <div class="bh-title">${escapeHtml(bs.rootNode.label)}</div>
          <button class="bh-close" title="Clear selection">&times;</button>
        </div>
        <div>
          <span class="bh-badge ${riskClass}">${escapeHtml(bs.riskLevel)} Blast Risk</span>
          <span style="color:#94a3b8;margin-left:6px;font-size:10px;">${escapeHtml(bs.rootNode.file_path || bs.rootNode.role)}</span>
        </div>
        <div class="bh-stats">
          <div class="bh-stat"><b>${bs.impactedNodes.length}</b><span>Callers</span></div>
          <div class="bh-stat"><b>${bs.externalFiles.length}</b><span>Ext Files</span></div>
          <div class="bh-stat"><b>${bs.maxHopReached}/${this.blastDepth}</b><span>Max Hop</span></div>
        </div>
        <div class="bh-sec">Upstream Impact Chain</div>
        <div class="bh-list">${callerRows}</div>
        ${fileRows}
      `;
      this.blastHud.style.display = "block";

      const closeBtn = this.blastHud.querySelector(".bh-close");
      if (closeBtn) {
        closeBtn.addEventListener("click", () => {
          this.selectedId = null;
          this.recomputeBlast();
        });
      }
      this.blastHud.querySelectorAll(".bh-item[data-nid]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const nid = btn.getAttribute("data-nid");
          if (nid) this.focusWorldNode(nid);
        });
      });
    }

    resolveCollisions(list, minDx, minDy, steps) {
      for (let s = 0; s < steps; s++) {
        for (let i = 0; i < list.length; i++) {
          for (let j = i + 1; j < list.length; j++) {
            const a = list[i];
            const b = list[j];
            let dx = b.x - a.x;
            let dy = b.y - a.y;
            const d = Math.hypot(dx / minDx, dy / minDy);
            if (d < 1.0) {
              if (d < 0.001) {
                dx = 1;
                dy = 1;
              }
              const push = (1.0 - d) * 0.5;
              const ux = (dx / (d || 1)) * push;
              const uy = (dy / (d || 1)) * push;
              a.x -= ux;
              a.y -= uy;
              b.x += ux;
              b.y += uy;
            }
          }
        }
      }
    }

    layoutNodes() {
      this.rebuildVisible();
      this.guideColumns = [];
      this.guideRings = [];

      const byLayer = new Map();
      this.visibleNodes.forEach((n) => {
        if (!byLayer.has(n.layer)) byLayer.set(n.layer, []);
        byLayer.get(n.layer).push(n);
      });
      const sortedLayers = Array.from(byLayer.keys()).sort((a, b) => a - b);

      if (this.layoutMode === "flow") {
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
          let minY = Infinity,
            maxY = -Infinity;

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

          const label =
            (this.data && this.data.layer_labels && this.data.layer_labels[layerKey]) ||
            `LAYER ${colIdx + 1}`;
          this.guideColumns.push({
            x: cursorX + blockW / 2,
            w: blockW + 174,
            topY: minY - 58,
            botY: maxY + 66,
            label,
          });
          cursorX += blockW + layerGap;
        });

        if (this.visibleNodes.length) {
          const cx = this.visibleNodes.reduce((s, n) => s + n.x, 0) / this.visibleNodes.length;
          const cy = this.visibleNodes.reduce((s, n) => s + n.y, 0) / this.visibleNodes.length;
          this.visibleNodes.forEach((n) => {
            n.x -= cx;
            n.y -= cy;
          });
          this.guideColumns.forEach((c) => {
            c.x -= cx;
            c.topY -= cy;
            c.botY -= cy;
          });
        }
      } else {
        const arcSpace = 152;
        const ringGap = 155;
        let prevR = 0;

        sortedLayers.forEach((layerKey, idx) => {
          const list = byLayer.get(layerKey);
          const label =
            (this.data && this.data.layer_labels && this.data.layer_labels[layerKey]) ||
            `RING ${idx + 1}`;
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
          this.guideRings.push({ rx, ry, label });
          prevR = r;
        });

        this.resolveCollisions(this.visibleNodes, 148, 96, 22);
      }
    }

    fitView() {
      if (!this.visibleNodes.length || !this.W || !this.H) return;
      let minX = Infinity,
        maxX = -Infinity,
        minY = Infinity,
        maxY = -Infinity;
      this.visibleNodes.forEach((n) => {
        minX = Math.min(minX, n.x - 92);
        maxX = Math.max(maxX, n.x + 92);
        minY = Math.min(minY, n.y - 60);
        maxY = Math.max(maxY, n.y + 68);
      });
      const bw = Math.max(220, maxX - minX);
      const bh = Math.max(180, maxY - minY);
      const zoom = Math.min(
        1.18,
        Math.max(0.28, Math.min((this.W - 56) / bw, (this.H - 56) / bh))
      );
      this.cam.zoom = zoom;
      this.cam.x = this.W / 2 - ((minX + maxX) / 2) * zoom;
      this.cam.y = this.H / 2 - ((minY + maxY) / 2) * zoom;
    }

    resize(resetCam = false) {
      const rect = this.stage.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      this.W = rect.width;
      this.H = rect.height;
      this.canvas.width = Math.round(this.W * this.dpr);
      this.canvas.height = Math.round(this.H * this.dpr);
      this.ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      if (resetCam) this.fitView();
    }

    screenToWorld(sx, sy) {
      return {
        x: (sx - this.cam.x) / this.cam.zoom,
        y: (sy - this.cam.y) / this.cam.zoom,
      };
    }

    getEdgeGeom(a, b, idx) {
      const dx = b.x - a.x;
      const dy = b.y - a.y;
      const dist = Math.hypot(dx, dy) || 1;
      const rStart = a.r + 2;
      const rEnd = b.r + 7;

      if (this.layoutMode === "flow") {
        if (Math.abs(dx) < 55) {
          const side = idx % 2 === 0 ? 1 : -1;
          const p0 = { x: a.x + side * rStart, y: a.y };
          const p3 = { x: b.x + side * rEnd, y: b.y };
          const bend = side * Math.max(58, Math.min(125, Math.abs(dy) * 0.48));
          return {
            p0,
            cp1: { x: p0.x + bend, y: a.y + dy * 0.22 },
            cp2: { x: p3.x + bend, y: b.y - dy * 0.22 },
            p3,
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
          p3,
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

    evalCubic(g, t) {
      const u = 1 - t;
      const u2 = u * u;
      const t2 = t * t;
      const x =
        u2 * u * g.p0.x +
        3 * u2 * t * g.cp1.x +
        3 * u * t2 * g.cp2.x +
        t2 * t * g.p3.x;
      const y =
        u2 * u * g.p0.y +
        3 * u2 * t * g.cp1.y +
        3 * u * t2 * g.cp2.y +
        t2 * t * g.p3.y;
      const tx =
        3 * u2 * (g.cp1.x - g.p0.x) +
        6 * u * t * (g.cp2.x - g.cp1.x) +
        3 * t2 * (g.p3.x - g.cp2.x);
      const ty =
        3 * u2 * (g.cp1.y - g.p0.y) +
        6 * u * t * (g.cp2.y - g.cp1.y) +
        3 * t2 * (g.p3.y - g.cp2.y);
      return { x, y, angle: Math.atan2(ty, tx) };
    }

    roundRectPath(x, y, w, h, r) {
      const ctx = this.ctx;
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

    isHighlighted(id, focusId) {
      if (this.blastState) return this.blastState.hopMap.has(id);
      if (!focusId) return true;
      if (id === focusId) return true;
      const nbrs = this.adjMap.get(focusId);
      return nbrs ? nbrs.has(id) : false;
    }

    _render(now) {
      if (this._destroyed) return;
      if (document.hidden || this.stage.offsetParent === null) {
        this.lastTs = now;
        this.rafId = requestAnimationFrame((ts) => this._render(ts));
        return;
      }
      const dt = Math.min(0.05, (now - this.lastTs) / 1000);
      this.lastTs = now;

      if (this.W > 0 && this.H > 0) {
        const ctx = this.ctx;
        const speed = SPEEDS[this.speedIdx];
        const maxCols = Math.max(2, ...this.visibleNodes.map((n) => n.colIdx + 1));
        const cycleLen = maxCols + 0.85;

        if (!this.paused) {
          this.waveTime = (this.waveTime + dt * 1.15 * speed) % cycleLen;
        }

        ctx.clearRect(0, 0, this.W, this.H);
        this.stage.style.backgroundPosition = `${this.cam.x % 28}px ${this.cam.y % 28}px, 0 0`;

        const focusId = this.blastState
          ? this.blastState.rootId
          : this.hoveredId || this.selectedId;

        for (let i = 0; i < this.visibleNodes.length; i++) {
          this.visibleNodes[i].glow = Math.max(0, this.visibleNodes[i].glow - dt * 1.6);
        }

        ctx.save();
        ctx.translate(this.cam.x, this.cam.y);
        ctx.scale(this.cam.zoom, this.cam.zoom);

        for (let i = 0; i < this.guideColumns.length; i++) {
          const col = this.guideColumns[i];
          this.roundRectPath(
            col.x - col.w / 2,
            col.topY + 14,
            col.w,
            Math.max(76, col.botY - col.topY - 14),
            14
          );
          ctx.fillStyle = "rgba(15, 23, 42, 0.42)";
          ctx.fill();
          ctx.strokeStyle = this.blastState
            ? "rgba(239, 68, 68, 0.14)"
            : "rgba(56, 189, 248, 0.14)";
          ctx.lineWidth = 1;
          ctx.setLineDash([5, 6]);
          ctx.stroke();
          ctx.setLineDash([]);

          ctx.font = "700 10.5px Inter, Segoe UI, sans-serif";
          ctx.textAlign = "center";
          ctx.fillStyle = "rgba(148, 163, 184, 0.85)";
          ctx.fillText(col.label, col.x, col.topY + 2);
        }

        for (let i = 0; i < this.guideRings.length; i++) {
          const ring = this.guideRings[i];
          ctx.strokeStyle = this.blastState
            ? "rgba(239, 68, 68, 0.15)"
            : "rgba(56, 189, 248, 0.14)";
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

        for (let idx = 0; idx < this.visibleEdges.length; idx++) {
          const e = this.visibleEdges[idx];
          const a = this.allNodeMap[e.source];
          const b = this.allNodeMap[e.target];
          if (Math.hypot(b.x - a.x, b.y - a.y) < 4) continue;
          const g = this.getEdgeGeom(a, b, idx);

          if (this.blastState) {
            const edgeKey = `${e.source}->${e.target}`;
            const isBlastEdge = this.blastState.impactedEdgeSet.has(edgeKey);
            const srcInfo = this.blastState.hopMap.get(e.source);
            const edgeColor = isBlastEdge ? hopColor((srcInfo && srcInfo.hop) || 1) : e.color;

            ctx.globalAlpha = isBlastEdge ? 0.92 : 0.04;
            ctx.strokeStyle = edgeColor;
            ctx.lineWidth = isBlastEdge ? 2.4 : 1.1;
            if (e.dashed) ctx.setLineDash([5, 5]);
            ctx.beginPath();
            ctx.moveTo(g.p0.x, g.p0.y);
            ctx.bezierCurveTo(g.cp1.x, g.cp1.y, g.cp2.x, g.cp2.y, g.p3.x, g.p3.y);
            ctx.stroke();
            if (e.dashed) ctx.setLineDash([]);

            const arr = this.evalCubic(g, 0.98);
            ctx.save();
            ctx.translate(arr.x, arr.y);
            ctx.rotate(arr.angle);
            ctx.fillStyle = edgeColor;
            ctx.beginPath();
            ctx.moveTo(4.5, 0);
            ctx.lineTo(-4.5, -3.2);
            ctx.lineTo(-4.5, 3.2);
            ctx.closePath();
            ctx.fill();
            ctx.restore();

            if (isBlastEdge) {
              if (
                this.blastState.impactedEdgeSet.size <= 16 ||
                e.source === this.hoveredId ||
                e.target === this.hoveredId
              ) {
                const mid = this.evalCubic(g, 0.5);
                ctx.globalAlpha = 0.96;
                ctx.font = "700 9px Inter, Segoe UI, sans-serif";
                const tw = ctx.measureText(e.label).width;
                this.roundRectPath(mid.x - tw / 2 - 5, mid.y - 8, tw + 10, 16, 4);
                ctx.fillStyle = "rgba(7, 11, 20, 0.94)";
                ctx.fill();
                ctx.strokeStyle = edgeColor;
                ctx.lineWidth = 1;
                ctx.stroke();
                ctx.textAlign = "center";
                ctx.textBaseline = "middle";
                ctx.fillStyle = "#f8fafc";
                ctx.fillText(e.label, mid.x, mid.y);
              }

              if (!this.paused) {
                const sprite = this.getGlowSprite(edgeColor);
                const phase = (now * 0.00075 * speed + idx * 0.19) % 1;
                const revT = 1 - phase;
                for (let k = 0; k < 3; k++) {
                  const tk = Math.min(1, revT + k * 0.032);
                  const pt = this.evalCubic(g, tk);
                  const sz = 10 * (1 - k * 0.22);
                  ctx.globalAlpha = 0.95 * (1 - k * 0.28);
                  ctx.drawImage(sprite, pt.x - sz, pt.y - sz, sz * 2, sz * 2);
                }
                if (revT < 0.14) a.glow = Math.max(a.glow, 0.95);
              }
            }
            continue;
          }

          const focused = !focusId || e.source === focusId || e.target === focusId;
          const localT = this.waveTime - a.colIdx * 0.78;
          const waveActive = localT >= 0 && localT <= 1.0;

          ctx.globalAlpha = focused ? (focusId ? 0.92 : waveActive ? 0.74 : 0.28) : 0.05;
          ctx.strokeStyle = e.color;
          ctx.lineWidth = focused && (focusId || waveActive) ? 2.1 : 1.25;
          if (e.dashed) ctx.setLineDash([5, 5]);
          ctx.beginPath();
          ctx.moveTo(g.p0.x, g.p0.y);
          ctx.bezierCurveTo(g.cp1.x, g.cp1.y, g.cp2.x, g.cp2.y, g.p3.x, g.p3.y);
          ctx.stroke();
          if (e.dashed) ctx.setLineDash([]);

          const arr = this.evalCubic(g, 0.98);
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
            const mid = this.evalCubic(g, 0.5);
            ctx.globalAlpha = 1.0;
            ctx.font = "700 9.5px Inter, Segoe UI, sans-serif";
            const tw = ctx.measureText(e.label).width;
            this.roundRectPath(mid.x - tw / 2 - 6, mid.y - 9, tw + 12, 18, 5);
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
            const sprite = this.getGlowSprite(e.color);
            const drawPulse = (t, size, alpha) => {
              for (let k = 0; k < 3; k++) {
                const tk = Math.max(0, t - k * 0.032);
                const pt = this.evalCubic(g, tk);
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
              const ambientT = (now * 0.00065 * speed + idx * 0.23) % 1;
              drawPulse(ambientT, 9, 0.9);
            }
          }
        }

        for (let idx = 0; idx < this.visibleNodes.length; idx++) {
          const n = this.visibleNodes[idx];
          const blastInfo = this.blastState ? this.blastState.hopMap.get(n.id) : null;
          const highlighted = this.isHighlighted(n.id, focusId);
          const isSel = n.id === this.selectedId || n.id === this.hoveredId;
          const isBlastSeed = Boolean(blastInfo && blastInfo.hop === 0);
          const nodeColor = blastInfo ? hopColor(blastInfo.hop) : n.color;

          const r = n.r + (isSel || isBlastSeed ? 2.5 : 0);
          const breath = isBlastSeed
            ? 0.55 + 0.35 * Math.sin(now * 0.007)
            : n.is_top
              ? 0.35 + 0.25 * Math.sin(now * 0.005 + idx)
              : 0;
          const pulse = Math.max(n.glow, breath, blastInfo ? 0.5 : 0);

          ctx.globalAlpha = highlighted ? 1.0 : this.blastState ? 0.1 : 0.16;

          if (isBlastSeed && !this.paused) {
            const radar = (now * 0.00095 * speed) % 1;
            ctx.beginPath();
            ctx.arc(n.x, n.y, r + 6 + radar * 34, 0, Math.PI * 2);
            ctx.strokeStyle = "#ef4444";
            ctx.globalAlpha = (1 - radar) * 0.72;
            ctx.lineWidth = 2.0;
            ctx.stroke();
            ctx.globalAlpha = 1.0;
          }

          if (pulse > 0.08 || isSel) {
            const haloR = r + 15 + pulse * 10;
            ctx.globalAlpha = (highlighted ? 0.85 : 0.08) * (isSel || blastInfo ? 1.0 : pulse);
            ctx.drawImage(
              this.getHaloSprite(nodeColor),
              n.x - haloR,
              n.y - haloR,
              haloR * 2,
              haloR * 2
            );

            ctx.beginPath();
            ctx.arc(n.x, n.y, r + 4.5 + pulse * 4, 0, Math.PI * 2);
            ctx.strokeStyle = isBlastSeed ? "#ef4444" : isSel ? "#38bdf8" : nodeColor;
            ctx.globalAlpha = (highlighted ? 0.48 : 0.05) * (isSel || blastInfo ? 1.0 : pulse);
            ctx.lineWidth = 1.6;
            ctx.stroke();
            ctx.globalAlpha = highlighted ? 1.0 : this.blastState ? 0.1 : 0.16;
          }

          ctx.beginPath();
          ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
          ctx.fillStyle = isBlastSeed ? "#2a121b" : isSel ? "#17253d" : "#0d1526";
          ctx.fill();

          if (pulse > 0.15 || n.is_top || blastInfo) {
            ctx.beginPath();
            ctx.arc(n.x, n.y, r - 1.5, 0, Math.PI * 2);
            ctx.fillStyle = nodeColor;
            ctx.globalAlpha = (highlighted ? 0.24 : 0.04) * Math.max(pulse, n.is_top ? 0.45 : 0);
            ctx.fill();
            ctx.globalAlpha = highlighted ? 1.0 : this.blastState ? 0.1 : 0.16;
          }

          ctx.beginPath();
          ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
          ctx.lineWidth = isBlastSeed ? 3.0 : isSel ? 2.8 : pulse > 0.35 ? 2.4 : 1.9;
          ctx.strokeStyle = isSel && !blastInfo ? "#f8fafc" : nodeColor;
          ctx.stroke();

          if (n.badge) {
            ctx.font = "700 10px Inter, Segoe UI, sans-serif";
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            ctx.fillStyle = isSel || blastInfo || pulse > 0.45 ? "#ffffff" : nodeColor;
            ctx.fillText(n.badge, n.x, n.y + 0.5);
          }

          if (blastInfo) {
            const bText = blastInfo.hop === 0 ? "SRC" : `H${blastInfo.hop}`;
            ctx.font = "700 8.5px Inter, Segoe UI, sans-serif";
            const bw = ctx.measureText(bText).width + 8;
            const bx = n.x + r - bw / 2 + 4;
            const by = n.y - r - 6;
            this.roundRectPath(bx, by, bw, 14, 4);
            ctx.fillStyle = nodeColor;
            ctx.fill();
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            ctx.fillStyle = blastInfo.hop === 2 ? "#070b14" : "#ffffff";
            ctx.fillText(bText, bx + bw / 2, by + 7.5);
          }

          const titleText = n.label.length > 21 ? n.label.slice(0, 20) + "..." : n.label;
          ctx.font =
            isSel || n.is_top || blastInfo
              ? "700 11px Inter, Segoe UI, sans-serif"
              : "600 10.5px Inter, Segoe UI, sans-serif";
          const tw = ctx.measureText(titleText).width;
          const pillY = n.y + r + 6;
          this.roundRectPath(n.x - tw / 2 - 6, pillY, tw + 12, 16, 5);
          ctx.fillStyle = "rgba(7, 11, 20, 0.86)";
          ctx.fill();

          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillStyle = blastInfo ? nodeColor : isSel ? "#38bdf8" : "#f1f5f9";
          ctx.fillText(titleText, n.x, pillY + 8.5);

          ctx.font = "500 9px Inter, Segoe UI, sans-serif";
          ctx.fillStyle = "#94a3b8";
          const subText = n.sub_label.length > 24 ? n.sub_label.slice(0, 23) + "..." : n.sub_label;
          ctx.fillText(subText, n.x, pillY + 23);
        }

        ctx.globalAlpha = 1.0;
        ctx.restore();
      }

      this.rafId = requestAnimationFrame((ts) => this._render(ts));
    }

    _startLoop() {
      this.rafId = requestAnimationFrame((ts) => this._render(ts));
    }

    getScreenPos(evt) {
      const rect = this.canvas.getBoundingClientRect();
      return { x: evt.clientX - rect.left, y: evt.clientY - rect.top };
    }

    findNodeAt(wx, wy) {
      for (let i = this.visibleNodes.length - 1; i >= 0; i--) {
        const n = this.visibleNodes[i];
        if (Math.hypot(wx - n.x, wy - n.y) <= n.r + 10) return n;
      }
      return null;
    }

    zoomCenter(factor) {
      const nextZoom = Math.max(0.25, Math.min(2.5, this.cam.zoom * factor));
      this.cam.x = this.W / 2 - (this.W / 2 - this.cam.x) * (nextZoom / this.cam.zoom);
      this.cam.y = this.H / 2 - (this.H / 2 - this.cam.y) * (nextZoom / this.cam.zoom);
      this.cam.zoom = nextZoom;
    }

    _bindEvents() {
      this.canvas.addEventListener("mousedown", (evt) => {
        const sp = this.getScreenPos(evt);
        const wp = this.screenToWorld(sp.x, sp.y);
        this.pointerDown = sp;
        this.pointerShift = Boolean(evt.shiftKey);
        this.dragMoved = false;
        const hit = this.findNodeAt(wp.x, wp.y);
        if (hit) {
          this.dragNode = hit;
          this.dragOffset = { x: hit.x - wp.x, y: hit.y - wp.y };
        } else {
          this.isPanning = true;
          this.panStart = { x: sp.x - this.cam.x, y: sp.y - this.cam.y };
          this.canvas.classList.add("panning");
        }
      });

      this.canvas.addEventListener("dblclick", (evt) => {
        const sp = this.getScreenPos(evt);
        const wp = this.screenToWorld(sp.x, sp.y);
        const hit = this.findNodeAt(wp.x, wp.y);
        if (hit && hit.file_path && this.callbacks.onOpenSource) {
          this.callbacks.onOpenSource(hit);
        }
      });

      this._onMouseMove = (evt) => {
        const sp = this.getScreenPos(evt);
        if (this.dragNode || this.isPanning) {
          if (Math.hypot(sp.x - this.pointerDown.x, sp.y - this.pointerDown.y) > 4) {
            this.dragMoved = true;
          }
        }
        if (this.dragNode) {
          const wp = this.screenToWorld(sp.x, sp.y);
          this.dragNode.x = wp.x + this.dragOffset.x;
          this.dragNode.y = wp.y + this.dragOffset.y;
          this.tooltip.style.display = "none";
          return;
        }
        if (this.isPanning) {
          this.cam.x = sp.x - this.panStart.x;
          this.cam.y = sp.y - this.panStart.y;
          this.tooltip.style.display = "none";
          return;
        }
        if (sp.x < 0 || sp.y < 0 || sp.x > this.W || sp.y > this.H) {
          this.hoveredId = null;
          this.tooltip.style.display = "none";
          return;
        }
        const wp = this.screenToWorld(sp.x, sp.y);
        const hit = this.findNodeAt(wp.x, wp.y);
        this.hoveredId = hit ? hit.id : null;
        this.canvas.classList.toggle("hovering", Boolean(hit));
        if (hit) {
          let blastLine = "";
          if (this.blastState && this.blastState.hopMap.has(hit.id)) {
            const info = this.blastState.hopMap.get(hit.id);
            blastLine =
              info.hop === 0
                ? `<div class="t-blast" style="color:#f87171;">BLAST ORIGIN · Target Under Edit</div>`
                : `<div class="t-blast">BLAST IMPACT · Hop ${info.hop} upstream (${escapeHtml(info.relation)})</div>`;
          }
          this.tooltip.style.display = "block";
          this.tooltip.innerHTML = `
            <div class="t-title">${escapeHtml(hit.full_id)}</div>
            <div class="t-meta">${escapeHtml(hit.role)}${hit.file_path ? " · " + escapeHtml(hit.file_path) + " (" + escapeHtml(hit.lines) + ")" : ""}</div>
            ${hit.score_line ? `<div class="t-score">${escapeHtml(hit.score_line)}</div>` : ""}
            ${blastLine}
            ${hit.signature ? `<div class="t-sig">${escapeHtml(hit.signature)}</div>` : ""}
          `;
          this.tooltip.style.left = Math.min(this.W - 350, Math.max(10, sp.x + 14)) + "px";
          this.tooltip.style.top = Math.min(this.H - 135, Math.max(10, sp.y - 10)) + "px";
        } else {
          this.tooltip.style.display = "none";
        }
      };

      this._onMouseUp = () => {
        if (!this.dragMoved) {
          if (this.dragNode) {
            const clicked = this.dragNode;
            if (this.pointerShift && !this.blastMode) {
              this.blastMode = true;
              this.selectedId = clicked.id;
              this.updateButtons();
              this.recomputeBlast();
            } else {
              this.selectedId = this.selectedId === clicked.id ? null : clicked.id;
              this.recomputeBlast();
            }
            if (clicked.file_path && this.callbacks.onSelectNode) {
              this.callbacks.onSelectNode(clicked);
            }
          } else if (this.isPanning) {
            this.selectedId = null;
            this.recomputeBlast();
          }
        }
        this.dragNode = null;
        this.isPanning = false;
        this.pointerShift = false;
        this.canvas.classList.remove("panning");
      };

      window.addEventListener("mousemove", this._onMouseMove);
      window.addEventListener("mouseup", this._onMouseUp);

      this.canvas.addEventListener(
        "wheel",
        (evt) => {
          evt.preventDefault();
          const sp = this.getScreenPos(evt);
          const factor = evt.deltaY < 0 ? 1.12 : 0.89;
          const nextZoom = Math.max(0.25, Math.min(2.5, this.cam.zoom * factor));
          this.cam.x = sp.x - (sp.x - this.cam.x) * (nextZoom / this.cam.zoom);
          this.cam.y = sp.y - (sp.y - this.cam.y) * (nextZoom / this.cam.zoom);
          this.cam.zoom = nextZoom;
        },
        { passive: false }
      );

      this.btns.wave.addEventListener("click", () => {
        this.waveTime = 0;
        this.paused = false;
        this.updateButtons();
      });
      this.btns.play.addEventListener("click", () => {
        this.paused = !this.paused;
        this.updateButtons();
      });
      this.btns.speed.addEventListener("click", () => {
        this.speedIdx = (this.speedIdx + 1) % SPEEDS.length;
        this.updateButtons();
      });
      this.btns.layout.addEventListener("click", () => {
        this.layoutMode = this.layoutMode === "flow" ? "radial" : "flow";
        this.updateButtons();
        this.layoutNodes();
        this.fitView();
      });
      this.btns.blast.addEventListener("click", () => {
        this.blastMode = !this.blastMode;
        this.updateButtons();
        this.recomputeBlast();
      });
      this.btns.depth.addEventListener("click", () => {
        const idx = BLAST_DEPTHS.indexOf(this.blastDepth);
        this.blastDepth = BLAST_DEPTHS[(idx + 1) % BLAST_DEPTHS.length];
        this.updateButtons();
        this.recomputeBlast();
      });
      this.btns.zoomIn.addEventListener("click", () => this.zoomCenter(1.2));
      this.btns.zoomOut.addEventListener("click", () => this.zoomCenter(0.83));
      this.btns.fit.addEventListener("click", () => this.fitView());
      this.btns.reset.addEventListener("click", () => {
        this.selectedId = null;
        this.blastMode = false;
        this.updateButtons();
        this.layoutNodes();
        this.fitView();
        if (this.callbacks.onReset) this.callbacks.onReset();
      });
      this.btns.isolated.addEventListener("click", () => {
        this.showIsolated = !this.showIsolated;
        this.updateButtons();
        this.layoutNodes();
        this.fitView();
      });

      this._ro = new ResizeObserver(() => this.resize(false));
      this._ro.observe(this.stage);
    }

    destroy() {
      this._destroyed = true;
      if (this.rafId) cancelAnimationFrame(this.rafId);
      if (this._ro) this._ro.disconnect();
      window.removeEventListener("mousemove", this._onMouseMove);
      window.removeEventListener("mouseup", this._onMouseUp);
    }
  }

  window.FaultLineNNGraph = FaultLineNNGraph;
})();