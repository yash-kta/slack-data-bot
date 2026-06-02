"""
Eval framework for the data analyst bot.

Generates a deterministic sample CSV with known ground truth, runs the managed
agent on each test case, then uses Claude as a judge to score accuracy.

Test suite:
  - Tier 1 (simple lookups):     total revenue, top category, top region, order count
  - Tier 2 (multi-step reasoning): Pareto concentration, MoM trend, category efficiency,
                                   price-quantity correlation

Usage:
    python3 run_evals.py
    python3 run_evals.py --tier 2        # run only multi-step tests
"""

import csv
import io
import json
import os
import re
import sys
import time

from anthropic import Anthropic
from dotenv import load_dotenv

_HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_HERE, "..", ".env"))
load_dotenv(os.path.join(_HERE, ".env"), override=True)

client = Anthropic()

ANALYST_AGENT = {
    "id": os.environ["ANALYST_AGENT_ID"],
    "version": int(os.environ["ANALYST_AGENT_VERSION"]),
}
ANALYST_ENV_ID = os.environ["ANALYST_ENV_ID"]


# ── Sample data ───────────────────────────────────────────────────────────────

def make_sample_csv() -> tuple[bytes, dict]:
    """
    Generate a deterministic 200-row sales CSV (seed=42).
    Returns (csv_bytes, ground_truth) with all correct answers pre-computed.
    """
    import random
    import numpy as np

    rng = random.Random(42)
    categories = ["Electronics", "Clothing", "Books", "Food"]
    regions = ["North", "South", "East", "West"]
    base_prices = {"Electronics": 299.99, "Clothing": 49.99, "Books": 19.99, "Food": 9.99}

    rows = []
    for i in range(1, 201):
        cat = rng.choice(categories)
        region = rng.choice(regions)
        qty = rng.randint(1, 10)
        price = round(base_prices[cat] * rng.uniform(0.8, 1.2), 2)
        month = rng.randint(1, 12)
        day = rng.randint(1, 28)
        rows.append({
            "order_id": i,
            "date": f"2024-{month:02d}-{day:02d}",
            "category": cat,
            "region": region,
            "quantity": qty,
            "unit_price": price,
            "revenue": round(qty * price, 2),
        })

    # ── Tier 1 ground truth ───────────────────────────────────────────────────
    rev_by_cat: dict[str, float] = {}
    rev_by_region: dict[str, float] = {}
    total = 0.0
    for r in rows:
        rev = r["revenue"]
        total += rev
        rev_by_cat[r["category"]] = rev_by_cat.get(r["category"], 0.0) + rev
        rev_by_region[r["region"]] = rev_by_region.get(r["region"], 0.0) + rev

    # ── Tier 2 ground truth ───────────────────────────────────────────────────

    # Pareto: top 10% of orders (20 rows) by revenue share
    sorted_by_rev = sorted(rows, key=lambda r: r["revenue"], reverse=True)
    top_n = len(rows) // 10  # 20
    top_rev = sum(r["revenue"] for r in sorted_by_rev[:top_n])
    pareto_pct = round(top_rev / total * 100, 1)

    # Month-over-month: group revenue by YYYY-MM, find peak month
    monthly: dict[str, float] = {}
    for r in rows:
        m = r["date"][:7]
        monthly[m] = monthly.get(m, 0.0) + r["revenue"]
    peak_month = max(monthly, key=monthly.__getitem__)
    months_sorted = [v for _, v in sorted(monthly.items())]
    # Trend: compare average of first 6 months vs last 6 months
    h1_avg = sum(months_sorted[:6]) / 6
    h2_avg = sum(months_sorted[6:]) / len(months_sorted[6:])
    revenue_trend = "increasing" if h2_avg > h1_avg * 1.02 else (
        "decreasing" if h2_avg < h1_avg * 0.98 else "flat"
    )

    # Category efficiency: revenue per order by category
    cat_count: dict[str, int] = {}
    for r in rows:
        cat_count[r["category"]] = cat_count.get(r["category"], 0) + 1
    rev_per_order = {cat: round(rev_by_cat[cat] / cat_count[cat], 2) for cat in categories}
    most_efficient_cat = max(rev_per_order, key=rev_per_order.__getitem__)

    # Price-quantity correlation
    prices = [r["unit_price"] for r in rows]
    quantities = [r["quantity"] for r in rows]
    corr = round(float(np.corrcoef(prices, quantities)[0, 1]), 3)
    corr_direction = "positive" if corr > 0.05 else ("negative" if corr < -0.05 else "near-zero")

    ground_truth = {
        # Tier 1
        "total_revenue": round(total, 2),
        "top_category": max(rev_by_cat, key=rev_by_cat.__getitem__),
        "top_region": max(rev_by_region, key=rev_by_region.__getitem__),
        "order_count": len(rows),
        "revenue_by_category": {k: round(v, 2) for k, v in rev_by_cat.items()},
        "revenue_by_region": {k: round(v, 2) for k, v in rev_by_region.items()},
        # Tier 2
        "pareto_pct": pareto_pct,
        "pareto_top_n": top_n,
        "pareto_top_rev": round(top_rev, 2),
        "peak_month": peak_month,
        "revenue_trend": revenue_trend,
        "rev_per_order": rev_per_order,
        "most_efficient_cat": most_efficient_cat,
        "price_qty_corr": corr,
        "price_qty_corr_direction": corr_direction,
    }

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=rows[0].keys())
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode(), ground_truth


# ── Test case definitions ─────────────────────────────────────────────────────

def build_test_cases(gt: dict) -> list[dict]:
    top_cat_rev = gt["revenue_by_category"][gt["top_category"]]
    top_reg_rev = gt["revenue_by_region"][gt["top_region"]]
    eff_rev = gt["rev_per_order"][gt["most_efficient_cat"]]

    tier1 = [
        {
            "tier": 1,
            "id": "total_revenue",
            "question": "What is the total revenue across all orders? State the exact dollar amount.",
            "expected": f"${gt['total_revenue']:,.2f}",
            "criteria": (
                f"Ground truth total revenue = ${gt['total_revenue']:,.2f}. "
                f"Pass if the agent's stated number is within 1% of this value."
            ),
        },
        {
            "tier": 1,
            "id": "top_category",
            "question": "Which product category generates the most revenue? Compare all categories with amounts.",
            "expected": f"{gt['top_category']} at ${top_cat_rev:,.2f}",
            "criteria": (
                f"The correct top category is '{gt['top_category']}'. "
                f"Pass if the agent names this category as the top performer."
            ),
        },
        {
            "tier": 1,
            "id": "top_region",
            "question": "Which region has the highest total revenue? Show a breakdown.",
            "expected": f"{gt['top_region']} at ${top_reg_rev:,.2f}",
            "criteria": (
                f"The correct top region is '{gt['top_region']}'. "
                f"Pass if the agent correctly names this region."
            ),
        },
        {
            "tier": 1,
            "id": "order_count",
            "question": "How many orders are in the dataset?",
            "expected": str(gt["order_count"]),
            "criteria": (
                f"Exact order count = {gt['order_count']}. "
                f"Pass if the agent states this exact number."
            ),
        },
    ]

    tier2 = [
        {
            "tier": 2,
            "id": "pareto_concentration",
            "question": (
                "Perform a Pareto/concentration analysis: what percentage of total revenue "
                "comes from the top 10% of orders (by individual order revenue)? "
                "How many orders is that, and what is their combined revenue?"
            ),
            "expected": (
                f"Top 10% = {gt['pareto_top_n']} orders, "
                f"${gt['pareto_top_rev']:,.2f} = {gt['pareto_pct']}% of total revenue"
            ),
            "criteria": (
                f"Ground truth: top {gt['pareto_top_n']} orders account for "
                f"{gt['pareto_pct']}% of total revenue (${gt['pareto_top_rev']:,.2f}). "
                f"Pass if the agent's percentage is within 2 percentage points and the "
                f"direction of concentration is correctly characterised."
            ),
        },
        {
            "tier": 2,
            "id": "monthly_trend",
            "question": (
                "Group revenue by month. Which month had the highest revenue? "
                "Compare the average monthly revenue in the first half of the year (Jan–Jun) "
                "vs the second half (Jul–Dec). Is revenue trending up, down, or flat?"
            ),
            "expected": (
                f"Peak month = {gt['peak_month']}, "
                f"trend = {gt['revenue_trend']}"
            ),
            "criteria": (
                f"Ground truth: peak month = {gt['peak_month']}, "
                f"H1 vs H2 trend = {gt['revenue_trend']}. "
                f"Pass if the agent correctly identifies the peak month AND "
                f"the trend direction (increasing/decreasing/flat)."
            ),
        },
        {
            "tier": 2,
            "id": "category_efficiency",
            "question": (
                "For each product category, calculate: (a) total revenue, "
                "(b) number of orders, (c) revenue per order. "
                "Which category has the highest revenue per order (most efficient)? "
                "Compare to the overall average revenue per order."
            ),
            "expected": (
                f"Most efficient category = {gt['most_efficient_cat']} "
                f"at ${eff_rev:,.2f} revenue per order"
            ),
            "criteria": (
                f"Ground truth: most efficient category = '{gt['most_efficient_cat']}' "
                f"with ${eff_rev:,.2f} revenue per order. "
                f"Pass if the agent correctly identifies this category and provides "
                f"revenue-per-order values for all categories."
            ),
        },
        {
            "tier": 2,
            "id": "price_qty_correlation",
            "question": (
                "Is there a correlation between unit_price and quantity ordered? "
                "Calculate the Pearson correlation coefficient between these two columns "
                "across all orders. Interpret the result."
            ),
            "expected": (
                f"Pearson r = {gt['price_qty_corr']} ({gt['price_qty_corr_direction']} correlation)"
            ),
            "criteria": (
                f"Ground truth: Pearson r = {gt['price_qty_corr']} "
                f"({gt['price_qty_corr_direction']} relationship). "
                f"Pass if the agent reports a correlation coefficient with the correct sign "
                f"and correctly characterises it as {gt['price_qty_corr_direction']}."
            ),
        },
    ]

    return tier1 + tier2


# ── Agent runner ──────────────────────────────────────────────────────────────

def run_agent(question: str, csv_bytes: bytes) -> str:
    uploaded = client.beta.files.upload(
        file=("eval_data.csv", io.BytesIO(csv_bytes), "text/csv")
    )
    mount = "/mnt/session/uploads/data.csv"

    session = client.beta.sessions.create(
        environment_id=ANALYST_ENV_ID,
        agent={"type": "agent", **ANALYST_AGENT},
        resources=[{"type": "file", "file_id": uploaded.id, "mount_path": mount}],
        title=question[:80],
    )

    full_question = (
        f"{question}\n\n"
        f"Data is at {mount}. "
        f"Show your intermediate calculations. State the final answer explicitly."
    )

    client.beta.sessions.events.send(
        session.id,
        events=[{"type": "user.message", "content": [{"type": "text", "text": full_question}]}],
    )

    summary = ""
    for ev in client.beta.sessions.events.stream(session.id):
        if ev.type == "agent.message":
            for b in ev.content:
                if b.type == "text" and b.text.strip():
                    summary = b.text
        elif ev.type == "session.status_idle":
            break
        elif ev.type == "session.status_terminated":
            raise RuntimeError(
                f"Session terminated: https://platform.claude.com/sessions/{session.id}"
            )

    try:
        client.beta.sessions.archive(session.id)
    except Exception:
        pass

    return summary


# ── Scoring ───────────────────────────────────────────────────────────────────

def score(question: str, expected: str, actual: str, criteria: str) -> dict:
    resp = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=300,
        messages=[{
            "role": "user",
            "content": (
                f"Score this analysis 1-10 for factual accuracy.\n\n"
                f"Question: {question}\n"
                f"Ground truth: {expected}\n"
                f"Agent output:\n{actual[:1500]}\n\n"
                f"Scoring criteria: {criteria}\n\n"
                f"Respond with JSON only: "
                f'{{\"score\": N, \"pass\": true/false, \"reason\": \"one sentence\"}}'
            ),
        }],
    )
    text = resp.content[0].text.strip()
    try:
        match = re.search(r"\{[^}]+\}", text, re.DOTALL)
        return json.loads(match.group()) if match else {"score": 0, "pass": False, "reason": text}
    except Exception:
        return {"score": 0, "pass": False, "reason": text}


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    tier_filter = None
    if "--tier" in sys.argv:
        idx = sys.argv.index("--tier")
        tier_filter = int(sys.argv[idx + 1])

    print("Generating eval dataset...")
    csv_bytes, gt = make_sample_csv()

    print("\nGround truth (Tier 1):")
    print(f"  Total revenue:        ${gt['total_revenue']:,.2f}")
    print(f"  Top category:         {gt['top_category']} (${gt['revenue_by_category'][gt['top_category']]:,.2f})")
    print(f"  Top region:           {gt['top_region']} (${gt['revenue_by_region'][gt['top_region']]:,.2f})")
    print(f"  Order count:          {gt['order_count']}")
    print("\nGround truth (Tier 2 — multi-step):")
    print(f"  Pareto (top 10%):     {gt['pareto_pct']}% of revenue from {gt['pareto_top_n']} orders")
    print(f"  Peak month:           {gt['peak_month']}, trend = {gt['revenue_trend']}")
    print(f"  Most efficient cat:   {gt['most_efficient_cat']} (${gt['rev_per_order'][gt['most_efficient_cat']]:,.2f}/order)")
    print(f"  Price-qty corr:       r = {gt['price_qty_corr']} ({gt['price_qty_corr_direction']})")
    print()

    all_cases = build_test_cases(gt)
    cases = [tc for tc in all_cases if tier_filter is None or tc["tier"] == tier_filter]

    results = []
    for tc in cases:
        label = f"[T{tc['tier']}] {tc['id']}"
        print(f"{label} Running agent...")
        try:
            output = run_agent(tc["question"], csv_bytes)
            result = score(tc["question"], tc["expected"], output, tc["criteria"])
            result.update({"id": tc["id"], "tier": tc["tier"], "expected": tc["expected"],
                           "output_preview": output[:300].replace("\n", " ")})
            results.append(result)
            status = "PASS" if result["pass"] else "FAIL"
            print(f"  [{status}] {result['score']}/10 — {result['reason']}")
        except Exception as exc:
            results.append({"id": tc["id"], "tier": tc["tier"], "score": 0,
                             "pass": False, "reason": str(exc)})
            print(f"  [ERROR] {exc}")

        time.sleep(3)

    # ── Summary ───────────────────────────────────────────────────────────────
    print(f"\n{'=' * 60}")
    t1 = [r for r in results if r.get("tier") == 1]
    t2 = [r for r in results if r.get("tier") == 2]

    def summary_line(label, subset):
        if not subset:
            return
        passed = sum(1 for r in subset if r.get("pass"))
        avg = sum(r.get("score", 0) for r in subset) / len(subset)
        print(f"{label}: {passed}/{len(subset)} passed | avg {avg:.1f}/10")

    summary_line("Tier 1 (simple lookups)    ", t1)
    summary_line("Tier 2 (multi-step reasoning)", t2)
    total_pass = sum(1 for r in results if r.get("pass"))
    total_avg = sum(r.get("score", 0) for r in results) / len(results) if results else 0
    print(f"Overall:                    {total_pass}/{len(results)} passed | avg {total_avg:.1f}/10")
    print(f"{'=' * 60}")

    print("\nPer-case breakdown:")
    for r in results:
        status = "✓" if r.get("pass") else "✗"
        print(f"  {status} T{r.get('tier')} {r['id']}: {r.get('score', 0)}/10 — {r.get('reason', '')}")

    return results


if __name__ == "__main__":
    main()
