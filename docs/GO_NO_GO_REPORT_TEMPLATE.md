# Go / No-Go Report Template (mandatory six-line minimum)

Template integrated 2026-12-03 from arXiv 2611.18934 ("Short Windows,
Unmodelled Costs, Unknown Cutoffs: A Pre-Registered Evidence Audit of 91 LLM
Trading Papers"). That audit pre-registered a 91-paper corpus and a ten-field
rubric: 51% of papers with a trading test deduct NO trading costs, only 9%
model costs from data, only 9% report a multiplicity-adjusted result, and
just five papers combine deducted costs, a leakage control and a reported
trial count. The six lines below are the reporting minimum; a HydrogenBot
verdict that leaves any of them empty is not a verdict.

Every field is answered from pipeline evidence, never from prose:

1. **Costs deducted.** Fee model per venue, from the venue's own schedule
   (Kalshi quadratic maker 0 on KXBTC15M/KXETH15M; Poly US maker 0; any other
   Kalshi series fails closed). Slippage modelled separately where simulated.
   Answer: the exact fee config hash and where costs enter the accounting.

2. **Leakage control.** How the study prevents future information: queue-aware
   fills (fill requires prints that STRICTLY exceed recorded depth ahead),
   entry at first touch of the quoted price (not the tick a signal crosses),
   outcomes joined only after the window closes. Answer: the mechanism, and
   the known bias direction (e.g. sweep-size overstatement makes fills an
   upper bound).

3. **Trial count.** The number of distinct configurations searched, including
   the walk-forward grid and every sub-band, with the Benjamini-Hochberg
   adjustment applied across them. Repeated seeds do not count as trials.
   Answer: the integer, and the BH-adjusted verdict.

4. **Test window.** Chronological span, the number of distinct windows, and
   the IS/OOS split dates. Answer: dates + window counts per bucket.

5. **Post-cutoff / chronological consistency.** Whether everything evaluated
   lived strictly after everything used to build it, and whether any forward
   (unseen) evidence was touched. Answer: yes/no with the evidence file.

6. **Multiplicity-adjusted result.** The BH-adjusted verdict for every swept
   band and threshold. Answer: the adjusted verdict table.

**Verdict block** (after the six lines): GO / NO-GO with the binding reason,
the 95% LCB of net EV per contract from the stationary block bootstrap,
+30s and expiry markouts, and max drawdown against the tiered shield
(-3%/-6%/-10%). If NO-GO, state the exact breakeven entry band or the
toxicity filter that would restore positive EV - a rejection with the
condition for reversal is a result; a bare rejection is not.