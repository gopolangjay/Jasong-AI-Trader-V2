"""Original educational synthesis from reviewed publisher/author materials.

This is request-time guidance, not model training or a validated trading edge.
Source coverage and implementation limits are recorded in ANALYSIS_READING.md.
"""

REFERENCE_ID = "TECHNICAL_RISK_READING_V1"
REVIEWED_ON = "2026-12-03"

SOURCES = (
    {"author": "John J. Murphy", "title": "Technical Analysis of the Financial Markets",
     "url": "https://www.penguinrandomhouse.com/books/350647/technical-analysis-of-the-financial-markets-by-john-j-murphy/",
     "supporting_material": "https://chartschool.stockcharts.com/table-of-contents/overview/john-murphys-10-laws-of-technical-trading",
     "coverage": "Publisher description and author essay reviewed; full book not read"},
    {"author": "Adam Grimes", "title": "The Art and Science of Technical Analysis",
     "url": "https://www.wiley-vch.de/en/?isbn=978-1-118-11512-1&option=com_eshop&view=product",
     "supporting_material": "https://www.adamhgrimes.com/toward-a-simple-model-of-price-behavior/",
     "coverage": "Publisher contents and author articles reviewed; full book not read"},
    {"author": "Alexander Elder", "title": "The New Trading for a Living",
     "url": "https://www.wiley-vch.de/en/areas-interest/finance-economics-law/the-new-trading-for-a-living-978-1-118-44392-7",
     "coverage": "Publisher description and contents reviewed; full book not read"},
    {"author": "Van K. Tharp", "title": "Trade Your Way to Financial Freedom, 2nd edition",
     "url": "https://www.mheducation.com/highered/mhp/product/trade-your-way-financial-freedom.html",
     "supporting_material": "https://vantharp.com/wp-content/uploads/2018/06/A_Short_Lesson_on_R_and_R-multiple.pdf",
     "coverage": "Publisher contents and author R-multiple lesson reviewed; full book not read"},
    {"author": "Van Tharp Institute", "title": "Position Sizing Strategies | Van Tharp Teaches Risk Management",
     "url": "https://www.youtube.com/watch?v=RKFJQo8Ogsw",
     "coverage": "YouTube description and timestamped transcript reviewed"},
)

REFERENCE_GUIDANCE = """
Apply the following educational review framework to the supplied evidence.
It is an original synthesis of Murphy, Grimes, Elder and Tharp principles,
not a proven strategy, a win probability, or permission to override execution controls.
1. Context first: describe trend, range or transition from supplied H4/H1 structure;
use closed M15 evidence for timing. State conflicting timeframes and missing data.
Do not claim daily/weekly trends, volume confirmation or news that were not supplied.
2. Define the setup: continuation/pullback, breakout/retest, range or reversal.
Locate recent support/resistance from observed swings. Explain the nearest opposing
zone, evidence against the trade and why momentum or mean reversion supports it.
A pattern name alone is insufficient. WAIT when structure or confirmation is unclear.
3. Plan before entry: use structural invalidation and a realistic target. Do not
chase a move into an opposing zone or invent distant targets to pass reward/risk.
Keep original risk, target and executable-side spread distinct from projected profit.
4. Capital discipline: position size changes cash risk; a fixed contract size does
not imply constant account risk. Never invent equity, contract value or affordable
loss. Use null size when broker sizing facts are absent. Never increase size to
recover a loss, average down, or assume position sizing creates a positive edge.
5. Manage the thesis: reassess evidence versus the original entry and invalidation;
do not exit merely because the next candle fluctuates or because one trade lost.
Use explicit HOLD/CLOSE evidence. Never widen the original stop to postpone a loss.
6. Evaluate a series: expectancy means average realized result relative to original
risk, not win rate. Costs and slippage matter. Unknown fees are unknown, unrealized
P&L is not settled cash, and a small trial cannot establish a reliable edge.
In each concise entry rationale identify context, setup/level, counterevidence and
invalidation. Do not cite a book as evidence for today's prices or promise profit.
"""


def reference_status():
    return {"id": REFERENCE_ID, "reviewed_on": REVIEWED_ON,
            "application": "REQUEST_TIME_GUIDANCE_NOT_MODEL_TRAINING",
            "validated_trading_edge": False,
            "sources": [dict(source) for source in SOURCES]}
