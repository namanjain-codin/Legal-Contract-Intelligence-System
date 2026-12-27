"""Generates the charts used in the report (Figures/plots/*.pdf).
Data sources:
  - Phase 1 numbers: the Phase 1 report (five CUAD sponsorship agreements).
  - Evaluation: ../../evals/results/eval_report.csv
  - Phase 2 timings and chatbot runs: /tmp/btp_bench/bench2.json (copied to plots/bench2.json)."""
import csv, json, os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "..", "Figures", "plots")
os.makedirs(OUT, exist_ok=True)

plt.rcParams.update({
    "font.family": "serif", "font.serif": ["Times New Roman", "Times"], "font.size": 10,
    "axes.titlesize": 10, "axes.labelsize": 10, "legend.fontsize": 8.5, "xtick.labelsize": 8.5,
    "ytick.labelsize": 8.5, "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "grid.alpha": 0.3, "grid.linewidth": 0.6, "axes.axisbelow": True,
    "savefig.bbox": "tight", "savefig.pad_inches": 0.03, "pdf.fonttype": 42,
})
BLUE, ORANGE, GREEN, RED, GREY, PURPLE = "#4C72B0", "#DD8452", "#55A868", "#C44E52", "#8C8C8C", "#8172B3"
LABELS = {"termination": "Termination", "exclusivity": "Exclusivity", "liability": "Liability", "ip": "IP Rights",
          "payment": "Payment", "performance": "Performance", "dispute": "Dispute", "confidentiality": "Confidentiality",
          "renewal": "Renewal", "morality": "Morality", "compliance": "Compliance", "warranties": "Warranties",
          "assignment": "Assignment", "force_majeure": "Force Majeure", "post_termination": "Post-Termination"}
P1 = ["termination", "exclusivity", "liability", "ip", "payment", "performance", "dispute", "confidentiality", "renewal", "morality"]
P2 = ["compliance", "warranties", "assignment", "force_majeure", "post_termination"]


def save(fig, name):
    fig.savefig(os.path.join(OUT, name))
    plt.close(fig)
    print("wrote", name)


# ---------------- Phase 1 recap ----------------
def phase1_recap():
    fig, (a, b) = plt.subplots(1, 2, figsize=(6.4, 2.5), gridspec_kw={"width_ratios": [1.2, 1]})
    chunks = ["20", "29", "39", "41", "58"]; t = [4.85, 8.30, 9.39, 6.47, 6.52]
    bars = a.bar(chunks, t, color=BLUE, width=0.55)
    a.bar_label(bars, fmt="%.2f", fontsize=8, padding=2)
    a.set_xlabel("Document (by chunk count)"); a.set_ylabel("Indexing time (s)"); a.set_ylim(0, 11.5)
    a.set_title("(a) Indexing time per document")
    shares = [13.2, 22.1, 29.4, 35.3]; names = ["Indexing", "Retrieval", "Reranking", "LLM analysis"]
    b.pie(shares, labels=[f"{n}\n{s:.1f}%" for n, s in zip(names, shares)], colors=[BLUE, GREEN, ORANGE, RED],
          startangle=90, counterclock=False, wedgeprops={"linewidth": 1, "edgecolor": "white"}, textprops={"fontsize": 8})
    b.set_title("(b) Share of end-to-end latency")
    b.axis("equal")
    save(fig, "phase1_recap.pdf")


# ---------------- Evaluation ----------------
def load_eval():
    rows = list(csv.DictReader(open(os.path.join(HERE, "..", "..", "evals", "results", "eval_report.csv"))))
    return {r["category"]: r for r in rows if r["category"] != "MACRO AVERAGE"}


def eval_per_category(ev):
    order = P1 + P2
    rec = [float(ev[c]["context_recall"]) if ev[c]["context_recall"] else np.nan for c in order]
    fai = [float(ev[c]["faithfulness"]) for c in order]
    pre = [float(ev[c]["category_precision"]) for c in order]
    x = np.arange(len(order)); w = 0.27
    fig, ax = plt.subplots(figsize=(6.6, 3.0))
    ax.bar(x - w, rec, w, label="Context Recall@15", color=BLUE)
    ax.bar(x, fai, w, label="Faithfulness", color=GREEN)
    ax.bar(x + w, pre, w, label="Category Precision", color=ORANGE)
    i = order.index("force_majeure")
    ax.text(x[i] - w, 0.04, "n/a", ha="center", fontsize=7, rotation=90, color=GREY)
    ax.axvspan(len(P1) - 0.5, len(order) - 0.5, color=ORANGE, alpha=0.07, lw=0)
    ax.text(len(P1) + 2, 1.13, "added in Phase 2", ha="center", fontsize=8, color="#a35a1f")
    ax.text(4.5, 1.13, "Phase 1 categories", ha="center", fontsize=8, color=GREY)
    ax.set_xticks(x); ax.set_xticklabels([LABELS[c] for c in order], rotation=40, ha="right")
    ax.set_ylim(0, 1.2); ax.set_yticks(np.arange(0, 1.01, 0.2)); ax.set_ylabel("Score")
    ax.legend(ncol=3, loc="upper center", bbox_to_anchor=(0.5, -0.38), frameon=False)
    save(fig, "eval_per_category.pdf")


def eval_counts(ev):
    order = P1 + P2
    flagged = [int(ev[c]["flagged_clauses"]) for c in order]
    inc = [int(ev[c]["in_category"]) for c in order]
    sup = [int(ev[c]["claims_supported"]) for c in order]
    tot = [int(ev[c]["claims_total"]) for c in order]
    fig, (a, b) = plt.subplots(1, 2, figsize=(6.6, 2.7))
    x = np.arange(len(order))
    a.bar(x, flagged, color=GREY, alpha=0.45, label="flagged")
    a.bar(x, inc, color=ORANGE, label="judged in-category")
    a.set_xticks(x); a.set_xticklabels([LABELS[c] for c in order], rotation=60, ha="right", fontsize=7)
    a.set_ylabel("Clauses"); a.set_title("(a) Flagged vs in-category clauses"); a.legend(frameon=False)
    b.bar(x, tot, color=GREY, alpha=0.45, label="claims checked")
    b.bar(x, sup, color=GREEN, label="supported")
    b.set_xticks(x); b.set_xticklabels([LABELS[c] for c in order], rotation=60, ha="right", fontsize=7)
    b.set_ylabel("Quotes + factual claims"); b.set_title("(b) Faithfulness verdicts"); b.legend(frameon=False)
    fig.tight_layout()
    save(fig, "eval_counts.pdf")


# ---------------- Phase 2 benchmark ----------------
def bench_plots(bench):
    an = [dict(r) for r in bench["analysis"] if r["errors_429"] == 0]
    # sponsorshipagreement.pdf turned out to be the same file as the University sample: treat it as run 2.
    for r in an:
        r["run"] = 2 if r["doc"] == "Sponsorship agreement" else 1
        r["doc"] = "University" if r["doc"] in ("University sample", "Sponsorship agreement") else "GGGI-Hanwha"
    docs = ["GGGI-Hanwha", "University"]

    # (1) latency breakdown fresh vs cached per document
    fig, ax = plt.subplots(figsize=(6.4, 3.1))
    labels, idx_t, ret_t, llm_t = [], [], [], []
    for d in docs:
      for run in (1, 2):
        for fresh in (True, False):
            r = next((x for x in an if x["doc"] == d and x["fresh"] == fresh and x["run"] == run), None)
            if not r: continue
            lt = r["log_timings"]
            index = r["index_s"]
            retr = lt.get("Legal risk retrieval complete", 0.0)
            llm = lt.get("Legal risk LLM analysis complete", 0.0) - retr
            labels.append(f"{d}, run {run}, {'fresh' if fresh else 'cached'}")
            idx_t.append(index); ret_t.append(retr); llm_t.append(llm)
    y = np.arange(len(labels))[::-1]
    ax.barh(y, idx_t, color=BLUE, label="Indexing (extract, chunk, embed, store)")
    ax.barh(y, ret_t, left=idx_t, color=GREEN, label="Retrieval + reranking (15 queries)")
    left2 = np.array(idx_t) + np.array(ret_t)
    ax.barh(y, llm_t, left=left2, color=RED, label="LLM risk analysis (15 calls)")
    for yy, tot in zip(y, left2 + np.array(llm_t)):
        ax.text(tot + 1, yy, f"{tot:.1f} s", va="center", fontsize=8)
    ax.set_yticks(y); ax.set_yticklabels(labels, fontsize=7.5); ax.set_xlabel("Time (s)")
    ax.set_xlim(0, max(left2 + np.array(llm_t)) * 1.15)
    ax.legend(frameon=False, loc="upper center", bbox_to_anchor=(0.45, -0.22), ncol=2)
    save(fig, "latency_breakdown.pdf")

    # (2) progress vs time for the fresh run of the largest document
    r = next(x for x in an if x["fresh"] and x["doc"] == docs[0] and x["run"] == 1)
    st = r["stage_first_seen"]; lt = r["log_timings"]
    pts = [(0, 0)]
    order = [("extract", 5), ("index", 15), ("embed", 25), ("store", 45), ("retrieve", 55)]
    for s, p in order:
        if s in st: pts.append((st[s], p))
    t_ret_start = st.get("retrieve", 0)
    t_ana_start = st.get("analyze", t_ret_start + lt.get("Legal risk retrieval complete", 0))
    # Reranking runs one category after another at the end of retrieval; each finished
    # category advances the bar from 55% towards 65% (measured batch durations).
    rr = r.get("rerank_batch_s") or []
    if rr:
        t = t_ana_start - sum(rr)
        pts.append((t, 55))
        for i, d in enumerate(rr, 1):
            t += d
            pts.append((t, 55 + 10 * i / len(rr)))
    pts.append((t_ana_start, 65))
    for i, d in enumerate(sorted(r["llm_call_s"]), 1):
        pts.append((t_ana_start + d, 65 + 33 * i / len(r["llm_call_s"])))
    pts.append((r["total_s"], 100))
    xs, ys = zip(*pts)
    fig, ax = plt.subplots(figsize=(6.0, 2.6))
    ax.step(xs, ys, where="post", color=BLUE, lw=1.6)
    ax.plot(xs, ys, "o", color=BLUE, ms=2.5)
    for s, p, name in [("index", 15, "chunk + keyword index"), ("embed", 25, "embeddings"), ("retrieve", 55, "retrieval"),
                       ("analyze", 65, "LLM analysis starts")]:
        if s in st:
            ax.annotate(name, (st[s], p), xytext=(st[s] + 2, p - 9), fontsize=7.5, color=GREY)
    ax.set_xlabel("Elapsed time (s)"); ax.set_ylabel("Progress shown (%)"); ax.set_ylim(0, 105)
    ax.set_title(f"GGGI-Hanwha contract, fresh upload ({r['chunks']} chunks)")
    save(fig, "progress_curve.pdf")

    # (3) categories of flagged clauses across documents (cached + fresh runs averaged)
    cats = P1 + P2
    fig, ax = plt.subplots(figsize=(6.6, 2.7))
    x = np.arange(len(cats)); w = 0.8 / len(docs); colors = [BLUE, GREEN, PURPLE]
    for i, d in enumerate(docs):
        runs = [x_ for x_ in an if x_["doc"] == d]
        vals = [np.mean([rr["category_counts"].get(c, 0) for rr in runs]) for c in cats]
        ax.bar(x + (i - (len(docs) - 1) / 2) * w, vals, w, label=d, color=colors[i % 3])
    ax.axvspan(len(P1) - 0.5, len(cats) - 0.5, color=ORANGE, alpha=0.07, lw=0)
    ax.set_xticks(x); ax.set_xticklabels([LABELS[c] for c in cats], rotation=40, ha="right")
    ax.set_ylabel("Flagged clauses (avg. per run)")
    ax.legend(frameon=False, ncol=3, loc="upper center", bbox_to_anchor=(0.5, 1.14))
    save(fig, "category_distribution.pdf")

    # (4) chatbot latency by question type
    ch = bench["chat"]
    types = ["report", "document", "mixed", "follow-up", "invalid"]
    names = {"report": "Report only", "document": "Contract only", "mixed": "Mixed", "follow-up": "Follow-up", "invalid": "Invalid clause"}
    types = [t for t in types if any(c["type"] == t for c in ch)]
    ft = [np.median([c["first_token_s"] for c in ch if c["type"] == t]) for t in types]
    tt = [np.median([c["total_s"] for c in ch if c["type"] == t]) for t in types]
    fig, ax = plt.subplots(figsize=(5.8, 2.6))
    x = np.arange(len(types)); w = 0.36
    b1 = ax.bar(x - w / 2, ft, w, color=BLUE, label="First words shown (median)")
    b2 = ax.bar(x + w / 2, tt, w, color=ORANGE, label="Complete answer (median)")
    ax.bar_label(b1, fmt="%.1f", fontsize=7.5, padding=1); ax.bar_label(b2, fmt="%.1f", fontsize=7.5, padding=1)
    ax.set_xticks(x); ax.set_xticklabels([names[t] for t in types]); ax.set_ylabel("Time (s)")
    ax.set_ylim(0, max(tt) * 1.25); ax.legend(frameon=False)
    save(fig, "chat_latency.pdf")


def chunks_of(an, d):
    return next((x["chunks"] for x in an if x["doc"] == d and x["chunks"]), "?")


if __name__ == "__main__":
    phase1_recap()
    ev = load_eval()
    eval_per_category(ev)
    eval_counts(ev)
    bp = os.path.join(HERE, "bench2.json")
    if os.path.exists(bp):
        bench_plots(json.load(open(bp)))
