# Technical analysis and risk reading for the IG DEMO trial

Reviewed 3 December 2026 (SAST). Reference: `TECHNICAL_RISK_READING_V1`.

These are complementary selections for this trial, not an objective ranking of
every trading book. Publication and popularity do not establish an edge in our
markets. This guide is an original synthesis of the accessible materials below.
Full books were not purchased or read. The Wiley sample-chapter links could not
be retrieved; publisher contents are distinguished from reviewed author texts.

## Reading selection and actual source coverage

| Book | Reason to study it | Material reviewed |
| --- | --- | --- |
| John J. Murphy, *Technical Analysis of the Financial Markets* (Prentice Hall Press, 1999; ISBN 9780735200661) | Broad chart-analysis foundation | Publisher description; Murphy's own Ten Laws essay |
| Adam Grimes, *The Art and Science of Technical Analysis* (Wiley, 2012; ISBN 9781118115121) | Market structure and testing ideas | Publisher contents; two author articles |
| Alexander Elder, *The New Trading for a Living* (Wiley, 2014; ISBN 9781118443927) | Trade plans, capital discipline and journals | Publisher description and contents |
| Van K. Tharp, *Trade Your Way to Financial Freedom*, 2nd edition (McGraw Hill, published 2006, copyright 2007; ISBN 9780071478717) | Original risk, expectancy and sizing | Publisher contents; institute R-multiple lesson; YouTube transcript |

Publisher and author sources:

1. [Murphy publisher](https://www.penguinrandomhouse.com/books/350647/technical-analysis-of-the-financial-markets-by-john-j-murphy/) and [author essay](https://chartschool.stockcharts.com/table-of-contents/overview/john-murphys-10-laws-of-technical-trading).
2. [Grimes publisher](https://www.wiley-vch.de/en/?isbn=978-1-118-11512-1&option=com_eshop&view=product), [market model](https://www.adamhgrimes.com/toward-a-simple-model-of-price-behavior/) and [author philosophy](https://www.adamhgrimes.com/my-approach-to-markets-and-trading/).
3. [Elder publisher and contents](https://www.wiley-vch.de/en/areas-interest/finance-economics-law/the-new-trading-for-a-living-978-1-118-44392-7).
4. [Tharp publisher](https://www.mheducation.com/highered/mhp/product/trade-your-way-financial-freedom.html) and [institute lesson](https://vantharp.com/wp-content/uploads/2018/06/A_Short_Lesson_on_R_and_R-multiple.pdf).
5. [Van Tharp Institute video](https://www.youtube.com/watch?v=RKFJQo8Ogsw), *Position Sizing Strategies | Van Tharp Teaches Risk Management*, published 31 August 2024. Reviewed the displayed transcript: expectancy/R at 2:33–3:30; sizing calculation at 3:39–4:44; sizing objectives and loss-recovery escalation at 5:59–8:54. Automatic captions contain errors; numeric game examples and the video's interpretation of a 1991 portfolio study are not adopted as verified performance evidence.

## Practical synthesis and adaptation

Murphy's essay puts broader chart context before shorter-term timing and uses
prior swings to locate decision areas. The bot receives H4/H1/M15 evidence,
so our adaptation uses those frames; it must not pretend to have examined
daily/weekly charts. A chart level is a hypothesis rather than an assurance.

Grimes describes momentum and reversion as competing, timeframe-dependent
forces. His articles stress context, transaction costs and statistical scrutiny.
Our adaptation asks what regime supports the setup, where it may fail, and
what counterevidence could invalidate the forecast. It does not enforce an
indicator crossover, Fibonacci ratio, or a claimed universal chart pattern.

Elder's published contents cover stops, targets, testing, trade plans and
journals. We use that emphasis to require a plan and a review of its evidence.
We have not implemented his full Triple Screen system or adopted a risk
percentage from a table of contents.

Tharp's public lesson defines results relative to original risk and explains
why win frequency alone is inadequate. The video demonstrates that exposure
changes outcomes even with the same sequence of trades. We ask the analyst
to acknowledge cash-risk uncertainty and avoid sizing up to recover losses.
The video's example percentages are examples, not our selected risk budget.

## Application in the running bot

`analysis_reference.py` provides a short, original checklist included in every
guarded entry and position-review request. It is request-time guidance; it
does not retrain model weights or download a book during trading. The reference
ID is bound to the hashed input context, returned with the decision and retained
with entry rationale metadata. Analyst status exposes the ID and source coverage.

The deterministic 1.5 reward/risk gate, IG-held original stop/target, post-fill
verification, DEMO-only scope and durable 96/day request budget remain authoritative.
This adds text to existing requests; no additional scheduled analysis call is
introduced. Input tokens and their estimated cost can increase slightly.

No new forecast edge is claimed. We have not backtested these qualitative
instructions against a held-out dataset. A regression test proves only that
the intended guide is sent to both analysis paths with the existing budget.
Existing default contract sizing is not constant account-risk sizing. A cash
risk budget and verified contract/currency conversion would be needed for that.

## Trial review protocol

Preserve every loss and rejected setup. Record the reference ID and source
version so changes in guidance are visible. Review entry context, the nearby
opposing zone, original invalidation, actual fills, exit cause, broker-held
protection and cash/cost coverage. Use broker-settled cash for profitability.
Calculate R only when original risk and currency conversion are available;
do not manufacture account-level R or allocate unknown operating costs to a trade.

The first Bitcoin short in the fresh run lost USD 49.45 before operating costs.
It remains in the trial; the risk gate in release 6.18 rejects its 0.467R setup.
One trade cannot tell us whether the new reading framework improves expectancy.
Evaluate consecutive trades, drawdowns and costs; do not tune rules to explain
away an isolated loss or promote the trial to real-money trading.

Further video/book ideas remain candidates until their source content is
actually reviewed. Use authorised material or public-domain editions for PDFs;
no unlicensed full-book text is stored in this repository or sent to OpenAI.
