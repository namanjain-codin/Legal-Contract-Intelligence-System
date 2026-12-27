// Builds the Phase 2 presentation: node build_deck.js  (needs pptxgenjs, sharp, react, react-dom, react-icons)
const path = require("path");
const pptxgen = require("pptxgenjs");
const sharp = require("sharp");
const React = require("react");
const ReactDOMServer = require("react-dom/server");
const Lu = require("react-icons/lu");
const { applyTheme } = require(process.env.PPTX_SKILL + "/scripts/apply_theme.js");

const OUT = path.join(__dirname, "BTP_Phase2_Presentation.pptx");
const LOGO = path.join(__dirname, "..", "Figures", "LNMIIT.png");

const HEX = {
  ink: "1B2638", navy: "24406E", tint: "EEF2F8", amber: "E39B2D",
  teal: "2E8B7A", red: "C0392B", muted: "5B6576", line: "D3DAE5",
};
const THEME = {
  name: "DeepRead Light",
  headFontFace: "Arial",
  bodyFontFace: "Arial",
  colors: {
    dk1: HEX.ink, lt1: "FFFFFF", dk2: HEX.navy, lt2: HEX.tint,
    accent1: HEX.navy, accent2: HEX.amber, accent3: HEX.teal,
    accent4: HEX.red, accent5: HEX.muted, accent6: HEX.line,
    hlink: HEX.navy, folHlink: HEX.muted,
  },
};

const pres = new pptxgen();
pres.layout = "LAYOUT_16x9"; // 10 x 5.625 in
pres.theme = { headFontFace: THEME.headFontFace, bodyFontFace: THEME.bodyFontFace };
pres.title = "NLP and RAG based Legal Contracts Intelligence System - Phase 2";
pres.author = "Deepanshu Sharma, Naman Jain, Ojas Samar";
const C = pres.SchemeColor;
const INK = C.text1, NAVY = C.accent1, AMBER = C.accent2, TEAL = C.accent3,
      RED = C.accent4, MUTED = C.accent5, LINE = C.accent6, TINT = C.background2, WHITE = C.background1;

// ---------- layouts ----------
pres.defineSlideMaster({ title: "TITLE", background: { color: WHITE }, objects: [] });
pres.defineSlideMaster({
  title: "CONTENT",
  background: { color: WHITE },
  margin: [0.5, 0.5, 0.5, 0.5],
  objects: [
    { placeholder: { options: { name: "title", type: "title", x: 0.5, y: 0.28, w: 9.0, h: 0.66,
        fontSize: 28, bold: true, color: NAVY, valign: "middle", margin: 0 }, text: "" } },
    { text: { text: "DeepRead AI  ·  Legal Contracts Intelligence System  ·  LNMIIT",
        options: { x: 0.5, y: 5.27, w: 6.5, h: 0.26, fontSize: 10, color: MUTED, margin: 0 } } },
  ],
  slideNumber: { x: 8.9, y: 5.27, w: 0.6, h: 0.26, fontSize: 10, color: MUTED, align: "right", margin: 0 },
});

// ---------- helpers ----------
const iconCache = {};
async function icon(name, color) {
  const key = name + color;
  if (!iconCache[key]) {
    const svg = ReactDOMServer.renderToStaticMarkup(
      React.createElement(Lu[name], { color: "#" + color, size: 256, strokeWidth: 2 }));
    const png = await sharp(Buffer.from(svg)).png().toBuffer();
    iconCache[key] = "image/png;base64," + png.toString("base64");
  }
  return iconCache[key];
}
async function iconCircle(slide, name, x, y, d, fill, fg = "FFFFFF", objectName = "icon") {
  slide.addShape(pres.shapes.OVAL, { x, y, w: d, h: d, fill: { color: fill }, line: { color: fill }, objectName: objectName + " circle" });
  const p = d * 0.24;
  slide.addImage({ data: await icon(name, fg), x: x + p, y: y + p, w: d - 2 * p, h: d - 2 * p, objectName: objectName + " glyph", altText: name.replace(/^Lu/, "") + " icon" });
}
const shadow = () => ({ type: "outer", color: "1B2638", opacity: 0.12, blur: 6, offset: 1.5, angle: 90 });
function card(slide, x, y, w, h, o = {}) {
  slide.addShape(pres.shapes.ROUNDED_RECTANGLE, {
    x, y, w, h, rectRadius: o.r ?? 0.08, fill: { color: o.fill ?? TINT, transparency: o.transparency ?? 0 },
    line: o.line ? { color: o.line, width: o.lineW ?? 1 } : { type: "none" },
    shadow: o.shadow ? shadow() : undefined, objectName: o.name ?? "card",
  });
}
function text(slide, t, x, y, w, h, o = {}) {
  slide.addText(t, { x, y, w, h, isTextBox: true, margin: 0, fontSize: 14, color: INK, valign: "top", ...o });
}
function title(slide, t) { slide.addText(t, { placeholder: "title" }); }
// straight connector; arrow at the end unless arrow:false
function line(slide, x1, y1, x2, y2, o = {}) {
  slide.addShape(pres.shapes.LINE, {
    x: Math.min(x1, x2), y: Math.min(y1, y2), w: Math.abs(x2 - x1), h: Math.abs(y2 - y1),
    flipH: x2 < x1, flipV: y2 < y1,
    line: { color: o.color ?? MUTED, width: o.width ?? 1.5, dashType: o.dash ? "dash" : "solid",
            endArrowType: o.arrow === false ? undefined : "triangle" },
    objectName: o.name ?? "connector",
  });
}
function node(slide, x, y, w, h, head, sub, o = {}) {
  slide.addShape(o.shape ?? pres.shapes.ROUNDED_RECTANGLE, {
    x, y, w, h, rectRadius: 0.06, fill: { color: o.fill ?? WHITE },
    line: { color: o.border ?? NAVY, width: 1.25 }, objectName: head,
  });
  const runs = [{ text: head, options: { bold: true, fontSize: o.size ?? 11, color: o.color ?? INK, breakLine: !!sub } }];
  if (sub) runs.push({ text: sub, options: { fontSize: 10, color: o.subColor ?? MUTED } });
  slide.addText(runs, { x, y: y + (o.textDy ?? 0), w, h: h - (o.textDy ?? 0), isTextBox: true, margin: 0.03,
    align: "center", valign: "middle", objectName: head + " label" });
}

async function documentIllustration(slide, x, y) {
  // a contract page with highlighted risky clauses
  card(slide, x, y, 2.45, 3.25, { fill: WHITE, line: LINE, shadow: true, r: 0.06, name: "contract page" });
  text(slide, "SPONSORSHIP AGREEMENT", x + 0.22, y + 0.2, 2.0, 0.22, { fontSize: 10, bold: true, color: NAVY, charSpacing: 1 });
  const rows = [0.6, 0.78, 0.96, 1.14, 1.42, 1.6, 1.78, 2.06, 2.24, 2.42, 2.6, 2.78];
  const widths = [1.95, 1.8, 1.95, 1.2, 1.95, 1.9, 1.5, 1.95, 1.85, 1.95, 1.7, 1.0];
  rows.forEach((dy, i) => {
    const hl = i === 4 || i === 5 ? AMBER : i === 8 || i === 9 ? RED : null;
    if (hl) slide.addShape(pres.shapes.RECTANGLE, { x: x + 0.17, y: y + dy - 0.04, w: widths[i] + 0.1, h: 0.14,
      fill: { color: hl, transparency: 72 }, line: { type: "none" }, objectName: "highlight" });
    slide.addShape(pres.shapes.RECTANGLE, { x: x + 0.22, y: y + dy, w: widths[i], h: 0.06,
      fill: { color: LINE }, line: { type: "none" }, objectName: "text line" });
  });
  const pill = (label, col, py) => {
    slide.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: x + 1.3, y: y + py, w: 1.25, h: 0.3, rectRadius: 0.15,
      fill: { color: col }, line: { type: "none" }, shadow: shadow(), objectName: label + " tag" });
    text(slide, label, x + 1.3, y + py, 1.25, 0.3, { fontSize: 10, bold: true, color: WHITE, align: "center", valign: "middle" });
  };
  pill("MEDIUM · IP", AMBER, 1.35);
  pill("HIGH · PAYMENT", RED, 2.0);
  await iconCircle(slide, "LuScanSearch", x - 0.35, y + 2.75, 0.8, NAVY, "FFFFFF", "magnifier");
}

(async () => {
  // ===== 1. Title =====
  {
    pres.addSection({ title: "Introduction" });
    const s = pres.addSlide({ masterName: "TITLE", sectionTitle: "Introduction" });
    s.addShape(pres.shapes.RECTANGLE, { x: 6.45, y: 0, w: 3.55, h: 5.625, fill: { color: TINT }, line: { type: "none" }, objectName: "side panel" });
    s.addImage({ path: LOGO, x: 0.6, y: 0.42, w: 1.3, h: 1.3 * 152 / 331, altText: "LNMIIT logo" });
    text(s, "B.TECH PROJECT  ·  PHASE 2", 0.6, 1.2, 5.5, 0.3, { fontSize: 12, bold: true, color: MUTED, charSpacing: 2 });
    text(s, "NLP & RAG based Legal Contracts Intelligence System", 0.6, 1.52, 5.6, 1.62,
      { fontSize: 30, bold: true, color: NAVY, valign: "top", fit: "none" });
    text(s, "DeepRead AI: finding, explaining and discussing the risky clauses in a contract",
      0.6, 3.17, 5.5, 0.6, { fontSize: 15, color: MUTED });
    text(s, "PRESENTED BY", 0.6, 3.95, 2.9, 0.25, { fontSize: 10, bold: true, color: MUTED, charSpacing: 2 });
    text(s, [
      { text: "Deepanshu Sharma", options: { bold: true } }, { text: "  23UCS561", options: { color: MUTED, breakLine: true } },
      { text: "Naman Jain", options: { bold: true } }, { text: "  23UCS654", options: { color: MUTED, breakLine: true } },
      { text: "Ojas Samar", options: { bold: true } }, { text: "  23UCS658", options: { color: MUTED } },
    ], 0.6, 4.22, 3.0, 0.95, { fontSize: 14, paraSpaceAfter: 3 });
    text(s, "SUPERVISOR", 3.75, 3.95, 2.5, 0.25, { fontSize: 10, bold: true, color: MUTED, charSpacing: 2 });
    text(s, [
      { text: "Dr. Priyanka Gupta", options: { bold: true, breakLine: true } },
      { text: "The LNM Institute of Information Technology, Jaipur", options: { color: MUTED, fontSize: 12 } },
    ], 3.75, 4.22, 2.5, 0.95, { fontSize: 14, paraSpaceAfter: 3 });
    await documentIllustration(s, 7.0, 1.15);
    s.addNotes("Introduce the team and the supervisor. One line on the project: DeepRead AI reads a contract, flags risky clauses across 15 categories, explains them, and lets the user ask questions about the contract.");
  }

  // ===== 2. Contents =====
  {
    const s = pres.addSlide({ masterName: "CONTENT", sectionTitle: "Introduction" });
    title(s, "Contents");
    const items = [
      ["Problem Statement", "Why contracts are hard to review"],
      ["Introduction & Motivation", "The cost of manual review"],
      ["Contracts & Risk Categories", "4 contract types, 15 risk categories"],
      ["Core Architecture", "The end-to-end RAG pipeline"],
      ["Phase 2 Contributions", "Categories, frontend, QnA, evaluation"],
      ["References", "Works this project builds on"],
      ["Future Work", "What comes next"],
      ["Questions", "Discussion"],
    ];
    for (let i = 0; i < items.length; i++) {
      const col = i < 4 ? 0 : 1, row = i % 4;
      const x = 0.5 + col * 4.65, y = 1.2 + row * 0.97;
      card(s, x, y, 4.35, 0.8, { name: "contents item " + (i + 1) });
      s.addShape(pres.shapes.OVAL, { x: x + 0.18, y: y + 0.14, w: 0.52, h: 0.52, fill: { color: NAVY }, line: { color: NAVY }, objectName: "number circle" });
      text(s, String(i + 1).padStart(2, "0"), x + 0.18, y + 0.14, 0.52, 0.52, { fontSize: 14, bold: true, color: WHITE, align: "center", valign: "middle" });
      text(s, [{ text: items[i][0], options: { bold: true, fontSize: 16, color: INK, breakLine: true } },
               { text: items[i][1], options: { fontSize: 12, color: MUTED } }],
        x + 0.88, y + 0.08, 3.35, 0.64, { valign: "middle" });
    }
    s.addNotes("Overview of the talk. Sections 1 to 3 give the background, 4 and 5 describe the system and the Phase 2 work, and 6 and 7 close with references and future work.");
  }

  // ===== 3. Problem Statement =====
  {
    pres.addSection({ title: "Background" });
    const s = pres.addSlide({ masterName: "CONTENT", sectionTitle: "Background" });
    title(s, "Problem Statement");
    const rows = [
      ["LuMessageSquareWarning", "Linguistic & Semantic Ambiguity", [
        ["Vague Terminology: ", "Phrases like “best efforts” or “reasonable time” create loopholes that lead to litigation."],
        ["Legal Jargon vs. Common Usage: ", "Terms like “Indemnification” or “Waiver” have precise meanings that non-lawyers often misread."]]],
      ["LuPuzzle", "Structural “Traps”", [
        ["Clause Interdependency: ", "A fair “Termination” clause may become predatory when read with a hidden “Liability” subclause."],
        ["Reference Chains: ", "Risks are scattered across exhibits, schedules and definitions, making them easy to miss."]]],
      ["LuTriangleAlert", "The High Stakes (Examples)", [
        ["Sponsorships: ", "IP rights that accidentally extend “in perpetuity”."],
        ["Freelance: ", "Auto-renewals paired with “10-day notice” rate hikes."],
        ["Real Estate: ", "Narrow definitions that exclude structural repairs from the seller’s duties."]]],
    ];
    let y = 1.15;
    for (const [ic, head, subs] of rows) {
      const h = 1.25;
      card(s, 0.5, y, 9.0, h, { name: head });
      await iconCircle(s, ic, 0.7, y + 0.17, 0.46, NAVY, "FFFFFF", head);
      text(s, head, 0.7, y + 0.68, 1.95, 0.5, { fontSize: 14, bold: true, color: NAVY });
      const x0 = 2.85, wAll = 6.45, gap = 0.2, n = subs.length, w = (wAll - gap * (n - 1)) / n;
      subs.forEach(([lab, body], i) => {
        text(s, [{ text: lab, options: { bold: true, color: INK } }, { text: body, options: { color: INK } }],
          x0 + i * (w + gap), y + 0.14, w, h - 0.24, { fontSize: 14, valign: "middle" });
      });
      y += h + 0.1;
    }
    s.addNotes("Contracts are hard to read for three reasons: their wording is ambiguous, their risks are spread across linked clauses, and the consequences are expensive. The examples show the kind of traps the system is built to catch.");
  }

  // ===== 4. Introduction & Motivation =====
  {
    const s = pres.addSlide({ masterName: "CONTENT", sectionTitle: "Background" });
    title(s, "Introduction & Motivation");
    const stats = [
      ["40–50 pages", "Typical length of a commercial agreement, all dense legal text"],
      ["₹5,000–15,000", "Typical cost of a manual legal review, per document"],
      ["1–2 weeks", "Time a thorough manual review usually takes"],
    ];
    stats.forEach(([num, lab], i) => {
      const x = 0.5 + i * 3.08;
      card(s, x, 1.12, 2.84, 1.2, { name: "stat " + num });
      text(s, num, x + 0.22, 1.24, 2.5, 0.5, { fontSize: 26, bold: true, color: NAVY, valign: "middle" });
      text(s, lab, x + 0.22, 1.74, 2.45, 0.5, { fontSize: 12, color: MUTED });
    });
    const cols = [
      ["LuTriangleAlert", AMBER, "Why manual review fails", [
        ["Human error: ", "“oversight fatigue” leads to missed clauses in long documents."],
        ["Information asymmetry: ", "complex wording hides unfair terms from non-experts."],
        ["Financial risk: ", "misread terms lead to costly disputes."]]],
      ["LuSparkles", NAVY, "What LLMs and RAG offer", [
        ["Grounded answers: ", "retrieval ties every finding to the contract’s own text."],
        ["Hybrid search: ", "meaning-based and keyword search together catch the details."],
        ["Speed and access: ", "a first review in about a minute, usable by non-lawyers."]]],
    ];
    for (let i = 0; i < cols.length; i++) {
      const [ic, col, head, pts] = cols[i];
      const x = 0.5 + i * 4.62;
      card(s, x, 2.55, 4.38, 2.5, { fill: WHITE, line: LINE, name: head });
      await iconCircle(s, ic, x + 0.22, 2.72, 0.44, col, "FFFFFF", head);
      text(s, head, x + 0.8, 2.72, 3.4, 0.44, { fontSize: 16, bold: true, color: NAVY, valign: "middle" });
      text(s, pts.flatMap(([a, b], j) => [
          { text: a, options: { bold: true, bullet: { indent: 14 } } },
          { text: b, options: { breakLine: j < pts.length - 1 } }]),
        x + 0.22, 3.3, 4.0, 1.68, { fontSize: 14, paraSpaceAfter: 6 });
    }
    s.addNotes("Manual review is slow, expensive and error-prone. Large language models combined with retrieval make it possible to give a grounded first review in about a minute, which a lawyer can then confirm.");
  }

  // ===== 5. Contract types & risk categories =====
  {
    const s = pres.addSlide({ masterName: "CONTENT", sectionTitle: "Background" });
    title(s, "Contract Types & Risk Categories");
    text(s, "Contract types studied", 0.5, 1.08, 3.7, 0.35, { fontSize: 16, bold: true, color: NAVY });
    const types = [
      ["LuTrophy", "Sponsorship Agreements", "“worldwide, royalty-free, in perpetuity” licences", true],
      ["LuBriefcase", "Independent Contractor", "one-way indemnity, “pay when paid”", false],
      ["LuBuilding", "Residential Lease", "non-refundable deposits, auto-renewal", false],
      ["LuHandshake", "Real Estate Purchase", "no due-diligence period, “due on sale”", false],
    ];
    for (let i = 0; i < types.length; i++) {
      const [ic, name, trap, focus] = types[i];
      const y = 1.5 + i * 0.9;
      card(s, 0.5, y, 3.7, 0.78, { fill: focus ? WHITE : TINT, line: focus ? NAVY : undefined, lineW: 1.5, name });
      await iconCircle(s, ic, 0.65, y + 0.15, 0.48, focus ? NAVY : MUTED, "FFFFFF", name);
      text(s, [{ text: name, options: { bold: true, fontSize: 14, color: INK, breakLine: true } },
               { text: trap, options: { fontSize: 12, color: MUTED } }], 1.27, y + 0.07, 2.85, 0.64, { valign: "middle" });
    }
    text(s, "Main focus", 2.95, 1.38, 1.1, 0.24, { fontSize: 10, bold: true, color: WHITE, align: "center", valign: "middle", fill: { color: NAVY } });

    text(s, "15 risk categories checked in every contract", 4.6, 1.08, 4.9, 0.35, { fontSize: 16, bold: true, color: NAVY });
    const p1 = ["Termination", "Exclusivity", "Liability", "IP Rights", "Payment", "Performance", "Dispute Resolution", "Confidentiality", "Renewal", "Morality"];
    const p2 = ["Compliance", "Warranties", "Assignment", "Force Majeure", "Post-termination"];
    const colW = 1.55, gap = 0.13, x0 = 4.6, top = 1.92, rowH = 0.5, rowGap = 0.13;
    text(s, "Phase 1  ·  10 categories", x0, 1.53, colW * 2 + gap, 0.3, { fontSize: 12, bold: true, color: MUTED });
    text(s, "Added in Phase 2", x0 + 2 * (colW + gap), 1.53, colW + 0.1, 0.3, { fontSize: 12, bold: true, color: "9A5B00" });
    p1.forEach((lab, i) => {
      const x = x0 + (i % 2) * (colW + gap), y = top + Math.floor(i / 2) * (rowH + rowGap);
      card(s, x, y, colW, rowH, { fill: TINT, r: 0.25, name: lab });
      text(s, lab, x, y, colW, rowH, { fontSize: 12, bold: true, color: NAVY, align: "center", valign: "middle" });
    });
    p2.forEach((lab, i) => {
      const x = x0 + 2 * (colW + gap), y = top + i * (rowH + rowGap);
      card(s, x, y, colW, rowH, { fill: AMBER, r: 0.25, name: lab + " (new)" });
      text(s, lab, x, y, colW, rowH, { fontSize: 12, bold: true, color: INK, align: "center", valign: "middle" });
    });
    s.addNotes("The approach applies to many contract types; the project concentrates on sponsorship agreements. Every contract is checked against fifteen risk categories: the ten from Phase 1 and five added in Phase 2 (compliance, warranties, assignment, force majeure and post-termination obligations).");
  }

  // ===== 6. Core Architecture =====
  {
    pres.addSection({ title: "System" });
    const s = pres.addSlide({ masterName: "CONTENT", sectionTitle: "System" });
    title(s, "Core Architecture");
    // zones
    const zone = (x, y, w, h, label, lx = x + 0.12) => {
      s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: 0.08, fill: { color: TINT, transparency: 30 },
        line: { color: LINE, width: 1, dashType: "dash" }, objectName: label + " zone" });
      text(s, label.toUpperCase(), lx, y + 0.05, 6.0, 0.22, { fontSize: 10, bold: true, color: MUTED, charSpacing: 1 });
    };
    zone(0.3, 1.0, 5.2, 1.28, "API layer");
    zone(5.82, 1.0, 3.88, 3.0, "Ingestion & dual indexing");
    zone(0.3, 4.15, 9.4, 0.98, "Retrieval, analysis & output  ·  15 categories in parallel");

    // row A
    const A = 1.36, Ah = 0.62;
    node(s, 0.45, A, 1.3, Ah, "Web UI", "upload · chat", { fill: WHITE });
    node(s, 2.05, A, 1.3, Ah, "FastAPI", "background jobs", { fill: WHITE });
    node(s, 3.62, 1.28, 1.66, 0.8, "Already indexed?", null, { shape: pres.shapes.DIAMOND, fill: "FFF4E2", border: AMBER, size: 10 });
    node(s, 6.0, A, 1.65, Ah, "Text Extraction", "7 formats · OCR · translation");
    node(s, 7.9, A, 1.65, Ah, "Recursive Chunking", "1000 chars / 100 overlap");
    line(s, 1.75, A + Ah / 2, 2.05, A + Ah / 2);
    line(s, 3.35, A + Ah / 2, 3.62, A + Ah / 2);
    line(s, 5.28, A + Ah / 2, 6.0, A + Ah / 2);
    text(s, "no", 5.4, A + 0.03, 0.4, 0.22, { fontSize: 10, color: MUTED, italic: true, align: "center" });
    line(s, 7.65, A + Ah / 2, 7.9, A + Ah / 2);
    // branch from chunking to both indexing paths
    const Bt = 2.42, Bh = 0.6, c1 = 6.825, c2 = 8.725;
    line(s, c2, A + Ah, c2, 2.22, { arrow: false });
    line(s, c1, 2.22, c2, 2.22, { arrow: false });
    line(s, c1, 2.22, c1, Bt);
    line(s, c2, 2.22, c2, Bt);
    // row B
    node(s, 6.0, Bt, 1.65, Bh, "NLTK Tokeniser", "keywords + stopwords");
    node(s, 7.9, Bt, 1.65, Bh, "Nemotron Embeddings", "2048-dimensional vectors");
    // row C: storage
    const Ct = 3.2, Ch = 0.68;
    node(s, 6.0, Ct, 1.65, Ch, "Astra DB", "keyword index", { shape: pres.shapes.CAN, fill: TINT, textDy: 0.06 });
    node(s, 7.9, Ct, 1.65, Ch, "Astra DB", "vector index", { shape: pres.shapes.CAN, fill: TINT, textDy: 0.06 });
    node(s, 3.85, Ct, 1.2, Ch, "Redis", "indexed docs", { shape: pres.shapes.CAN, fill: TINT, textDy: 0.06 });
    line(s, c1, Bt + Bh, c1, Ct);
    line(s, c2, Bt + Bh, c2, Ct);
    line(s, 4.45, 2.08, 4.45, Ct, { dash: true, arrow: false });
    text(s, "lookup", 4.52, 2.55, 0.7, 0.22, { fontSize: 10, color: MUTED, italic: true });
    // row D
    const Dt = 4.42, Dh = 0.6;
    node(s, 5.4, Dt, 4.15, Dh, "Hybrid Retriever", "semantic (0.7) + keyword (0.3) search, top 30 each");
    node(s, 3.75, Dt, 1.35, Dh, "Cross-Encoder", "rerank · top 15");
    node(s, 2.05, Dt, 1.4, Dh, "LLM Analysis", "risk JSON", { fill: "FFF4E2", border: AMBER });
    node(s, 0.45, Dt, 1.3, Dh, "Risk Report", "merged · deduped", { fill: NAVY, border: NAVY, color: WHITE, subColor: "DCE3EE" });
    line(s, c1, Ct + Ch, c1, Dt);
    line(s, c2, Ct + Ch, c2, Dt);
    // cached path: Redis -> retrieval
    line(s, 5.05, Ct + Ch / 2, 5.62, Ct + Ch / 2, { dash: true, arrow: false });
    line(s, 5.62, Ct + Ch / 2, 5.62, Dt, { dash: true });
    text(s, "yes: skip indexing", 4.0, 3.95, 1.55, 0.2, { fontSize: 10, color: MUTED, italic: true, align: "right" });
    line(s, 5.4, Dt + Dh / 2, 5.1, Dt + Dh / 2);
    line(s, 3.75, Dt + Dh / 2, 3.45, Dt + Dh / 2);
    line(s, 2.05, Dt + Dh / 2, 1.75, Dt + Dh / 2);
    // back to the UI
    line(s, 1.1, Dt, 1.1, A + Ah, { color: TEAL, width: 1.75 });
    text(s, "JSON report +\nlive progress", 1.22, 2.95, 1.4, 0.45, { fontSize: 10, color: TEAL, italic: true });
    s.addNotes("One analysis, end to end. A new document is extracted, chunked and indexed twice: as keywords and as dense vectors. Redis remembers indexed documents so a repeat upload skips straight to retrieval. For each of the 15 categories, hybrid search finds candidate passages, a cross-encoder reranks them, and the LLM returns the risky clauses as JSON. The results are merged and deduplicated into one report, and the web UI shows live progress throughout.");
  }

  // ===== 7. Phase 2 contributions =====
  {
    const s = pres.addSlide({ masterName: "CONTENT", sectionTitle: "System" });
    title(s, "Phase 2: What We Added");
    const cards = [
      ["LuLayers", "Extended Risk Categories", ["10 → 15 categories", "New: compliance, warranties, assignment, force majeure, post-termination"], "1.00", "Recall@15, new categories"],
      ["LuLayoutDashboard", "Web Frontend", ["Drag-and-drop upload, 7 formats", "Progress bar driven by the real pipeline", "Clause cards with filters and search"], "19–81 s", "for a full 15-category analysis"],
      ["LuBotMessageSquare", "QnA Assistant", ["Answers from the report and the full contract", "Understands “clause 10” and follow-ups", "Cites report [C] and contract [D]"], "4.2 s", "median time to first words"],
      ["LuGauge", "Evaluation Framework", ["Context Recall@15, computed in code", "Faithfulness and Category Precision", "LLM judge: yes/no per claim"], "0.944", "Faithfulness (Recall 0.905)"],
    ];
    for (let i = 0; i < cards.length; i++) {
      const [ic, head, pts, stat, statLab] = cards[i];
      const x = 0.5 + i * 2.28, y = 1.12, w = 2.16, h = 3.98;
      card(s, x, y, w, h, { fill: WHITE, line: LINE, shadow: true, name: head });
      await iconCircle(s, ic, x + 0.18, y + 0.2, 0.52, AMBER, "FFFFFF", head);
      text(s, head, x + 0.18, y + 0.82, w - 0.3, 0.55, { fontSize: 15, bold: true, color: NAVY, valign: "middle" });
      text(s, pts.map((p, j) => ({ text: p, options: { bullet: { indent: 12 }, breakLine: j < pts.length - 1 } })),
        x + 0.18, y + 1.45, w - 0.3, 1.65, { fontSize: 13, paraSpaceAfter: 5, color: INK });
      s.addShape(pres.shapes.RECTANGLE, { x: x + 0.18, y: y + 3.12, w: w - 0.36, h: 0.01, fill: { color: LINE }, line: { type: "none" }, objectName: "divider" });
      text(s, stat, x + 0.18, y + 3.18, w - 0.3, 0.42, { fontSize: 24, bold: true, color: NAVY, valign: "middle" });
      text(s, statLab, x + 0.18, y + 3.6, w - 0.3, 0.3, { fontSize: 10, color: MUTED });
    }
    s.addNotes("The four main additions of Phase 2. First, five new risk categories. Second, a web frontend whose progress bar follows the real pipeline. Third, a question answering assistant that combines the report with the full contract and cites both. Fourth, an evaluation framework: Recall@15 of 0.905, Faithfulness of 0.944 and Category Precision of 0.672.");
  }

  // ===== 8-9. References =====
  const refs = [
    "S. Liu et al., “ContractEval: Benchmarking LLMs for clause-level legal risk identification in commercial contracts,” arXiv:2508.03080, 2025.",
    "V. R. Karna et al., “A hybrid RAG-LLaMA framework for scalable and accurate interpretation of legal texts,” Applied Artificial Intelligence, vol. 40, no. 1, 2026.",
    "P. Raptopoulos et al., “PAKTON: A multi-agent framework for question answering in long legal agreements,” arXiv:2506.00608, 2025.",
    "Y. Gao et al., “Retrieval-augmented generation for large language models: A survey,” arXiv:2312.10997, 2023.",
    "P. Lewis et al., “Retrieval-augmented generation for knowledge-intensive NLP tasks,” Advances in NeurIPS, vol. 33, pp. 9459–9474, 2020.",
    "Y. Amazou et al., “Accurate AI assistance in contract law using retrieval-augmented generation to advance legal technology,” IJACSA, vol. 16, no. 2, 2025.",
    "W. Zhang et al., “Towards comprehensive legal document analysis: A multi-round RAG approach,” Proc. Int. Conf. on Multimedia Retrieval, 2025.",
    "M. Buffa et al., “Enhancing legal document building with retrieval-augmented generation,” Computer Law & Security Review, vol. 59, 2025.",
    "R. C. Barron et al., “Bridging legal knowledge and AI: RAG with vector stores, knowledge graphs, and hierarchical NMF,” arXiv:2502.20364, 2025.",
    "A. Singhal et al., “Generating clarification questions for disambiguating contracts,” Proc. LREC-COLING, 2024.",
    "D. Hendrycks et al., “CUAD: An expert-annotated NLP dataset for legal contract review,” NeurIPS Datasets and Benchmarks Track, 2021.",
    "X. Ma et al., “Query rewriting for retrieval-augmented large language models,” Proc. EMNLP, 2023.",
    "L. Zheng et al., “Judging LLM-as-a-judge with MT-Bench and Chatbot Arena,” NeurIPS Datasets and Benchmarks Track, 2023.",
  ];
  pres.addSection({ title: "Closing" });
  const refSlide = (from, to, label) => {
    const s = pres.addSlide({ masterName: "CONTENT", sectionTitle: "Closing" });
    title(s, label);
    const paras = [];
    for (let i = from; i < to; i++) {
      paras.push({ text: `[${i + 1}]`, options: { bold: true, color: NAVY } });
      paras.push({ text: "\t" + refs[i], options: { color: INK, breakLine: i < to - 1 } });
    }
    text(s, paras, 0.5, 1.15, 9.0, 3.95, { fontSize: 13, paraSpaceAfter: 9, indentLevel: 0,
      tabStops: [{ position: 0.55, alignment: "l" }], valign: "top" });
    s.addNotes(from === 0 ? "References 1 to 10 are the works surveyed in Phase 1." : "References 11 to 13 were added in Phase 2: the CUAD dataset used for evaluation, query rewriting for the assistant, and LLM-as-a-judge evaluation.");
  };
  refSlide(0, 7, "References (1/2)");
  refSlide(7, 13, "References (2/2)");

  // ===== 10. Future Work =====
  {
    const s = pres.addSlide({ masterName: "CONTENT", sectionTitle: "Closing" });
    title(s, "Future Work");
    const items = [
      ["LuShieldAlert", "Report missing protections", "Flag protections a contract lacks, such as a missing force majeure clause."],
      ["LuTarget", "Sharper category assignment", "Clearer definitions, borderline examples and a final reassignment step."],
      ["LuListChecks", "Larger benchmark", "More CUAD contracts and a labelled question set for the assistant."],
      ["LuServer", "Multi-user deployment", "Persistent job store, user accounts and authentication."],
      ["LuRepeat", "Higher reliability", "Retry database calls; move to a paid or self-hosted model tier."],
      ["LuPenLine", "Clause redrafting", "Suggest revised wording and compare against a preferred template."],
    ];
    for (let i = 0; i < items.length; i++) {
      const [ic, head, body] = items[i];
      const x = 0.5 + (i % 3) * 3.07, y = 1.15 + Math.floor(i / 3) * 2.0;
      card(s, x, y, 2.86, 1.82, { name: head });
      await iconCircle(s, ic, x + 0.2, y + 0.2, 0.5, NAVY, "FFFFFF", head);
      text(s, head, x + 0.85, y + 0.2, 1.9, 0.5, { fontSize: 15, bold: true, color: NAVY, valign: "middle" });
      text(s, body, x + 0.2, y + 0.85, 2.48, 0.85, { fontSize: 14, color: INK });
    }
    s.addNotes("Six directions for future work, from reporting missing protections to multi-user deployment and suggesting revised clause wording.");
  }

  // ===== 11. Thank you =====
  {
    const s = pres.addSlide({ masterName: "TITLE", sectionTitle: "Closing" });
    s.addShape(pres.shapes.RECTANGLE, { x: 6.45, y: 0, w: 3.55, h: 5.625, fill: { color: TINT }, line: { type: "none" }, objectName: "side panel" });
    s.addImage({ path: LOGO, x: 0.6, y: 0.42, w: 1.3, h: 1.3 * 152 / 331, altText: "LNMIIT logo" });
    text(s, "Thank You", 0.6, 1.55, 5.5, 0.9, { fontSize: 44, bold: true, color: NAVY, valign: "middle" });
    text(s, "Questions and discussion are welcome.", 0.6, 2.45, 5.5, 0.45, { fontSize: 18, color: MUTED });
    text(s, [
      { text: "Deepanshu Sharma  ·  Naman Jain  ·  Ojas Samar", options: { bold: true, breakLine: true } },
      { text: "Supervisor: Dr. Priyanka Gupta", options: { color: MUTED } },
    ], 0.6, 4.1, 5.6, 0.7, { fontSize: 14, paraSpaceAfter: 4 });
    await documentIllustration(s, 7.0, 1.15);
    s.addNotes("Thank the panel and invite questions. A live demo of upload, report and assistant can follow if time permits.");
  }

  await pres.writeFile({ fileName: OUT });
  await applyTheme(OUT, THEME);
  console.log("wrote", OUT);
})().catch((e) => { console.error(e); process.exit(1); });
