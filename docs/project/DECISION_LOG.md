# QUANT v1.0 — Decision and Evidence Ledger

This is an append-only index of Owner decisions, independent QA receipts, Controller closeouts, release identities, and evidence seals. It does not reproduce raw receipts or grant contents.

Full raw QA and execution evidence remains in the Owner-controlled private evidence store. Public records contain identifiers and digests only.

| Date (UTC) | Decision / event | Receipt or authority | Accepted scope / result | Evidence digest |
|---|---|---|---|---|
| 2026-11-29 | RC3 release candidate frozen | RC3 source commit and release manifest | Offline release identity; not production runtime | Source c6d0ea8b79ba14b13a182a03164a2505e0239e27; manifest 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638 |
| 2026-11-30 | A2-R-LITE Phase 2 accepted | QA-RECEIPT-NEON-A2R-LITE-PHASE2-20261130; CTRL-CLOSEOUT-SOL-A2R-LITE-20261130 | Isolated plugin load/registration smoke test only | de1827aba48b982ae9ac134bf1066369af5a1c8516c315dd25a8b39195e8ccf9 |
| 2026-11-30 / 2026-12-01 | F2-B single-use DEV evidence closed | QA-RECEIPT-SOL-F2B-SINGLE-USE-BLIND-AUDIT-20261130; CTRL-CLOSEOUT-NEON-F2B-20261201; Owner authority OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z | One DEV-only event; BLIND_INSUFFICIENT_POWER / INCONCLUSIVE; no DSR increment or promotion | Private evidence seal; M_global=19, DSR increment=0 |
| 2026-12-01 | M2 RC3 installation accepted | OWNER-M2-LIVE-DEPLOY-20261130-R3; QA-RECEIPT-SOL-M2-A2I-TXN-LITE-EXECUTION-20261201; CTRL-CLOSEOUT-NEON-M2-20261201-REAFFIRMED | RC3 installed-stopped; five managed files changed; rollback not attempted; no runtime claim | a05066761d3dbcf8d4b7e6addb416d9b1ad45e62300d9566ec875835fac8f408 |
| 2026-12-01 | M3 Option A startup accepted | OWNER-AUTH-M3-PROD-START-20261201T023727Z; QA-RECEIPT-SOL-M3-PROD-START-20261201; CTRL-CLOSEOUT-NEON-M3-20261201 | Bounded startup scope accepted; in-process runtime remains unverified; G-01/G-02 closed; G-03 warnings open | Full receipt and host evidence remain private |
| 2026-12-01 | Personal MVP planning cut accepted | ARCH-DECISION-NEON-PERSONAL-MVP-CUT-20261201; QA-RECEIPT-SOL-PERSONAL-MVP-CUT-20261201 | KEEP/FREEZE/RETIRE planning baseline accepted with LB-F01–LB-F05 corrections | Decision and QA receipt IDs |
| 2026-12-01 | Documentation architecture audit | PEER-REVIEW-NEON-DOCS-ARCH-20261201 | ACCEPT_WITH_CORRECTIONS; identified CJK inventory, stale status, link and publication risks | Review source retained in the project conversation |
| 2026-12-01 | Documentation consolidation | Owner instruction in the current project conversation | Canonical 17-file active architecture; English-only Markdown; role UI/copy contract; isolated branch and PR workflow | Branch docs/engineering-refactor-20261201; base 899f6640f41390b4757717448685206e93ce5ce7 |
| 2026-12-01 | Wave 3 Lean Gate B Worker delivery | WAVE-H-W3-3A-LEAN-GATE-B-EXEC-20261201; post-execution review PEER-REVIEW-SOL-W3-LEAN-GATE-B-EXEC-20261201 | Worker LB-01–05 PASS, LB-06/07 HOLD; later closed for progression by Owner waiver, not by technical PASS | Spec df93a2a8a7a610b84ac2b1dc4396737584d02d13bf49b9e720e6bd5c04975405 (2/2); prep 8fb80be65dae84b0dea864953e9c69fb8cd648df1134709b4fbf619276aa0207 (4/4); execution e11923c9297bcf77d468d514b3f8d9a8e362206f4e18a80ed49d2cac1bf1138c (9/9), directly verified hashes only |
| 2026-12-01 | Wave 3 Owner waiver and Wave I Package I-1 dispatch | OWNER-WAIVER-W3-LB06-LB07-20261201T084824Z; WAVE-I-PKG-I1-MONITORING-MULTISYMBOL-EVENTBUS-20261201 | Wave 3 closed for progression with LB-06/LB-07 waived; isolated v1.1 offline I-1 development dispatched to Codex under Neon Controller. I-1 remains RUNNING; no final QA or evidence seal yet | RC3 source c6d0ea8b79ba14b13a182a03164a2505e0239e27; archive SHA-256 79ab4fcf412e656a07bfacedf155082d0ac73a9653336f6453356bd8c70197b8; first test attempt 63 PASS / 55 FAIL |
| 2026-12-01 | Owner test-scratch scope extension and I-1 targeted regression | Owner response in the active I-1 T3 thread at 2026-12-01T09:10:49Z; WAVE-I-PKG-I1-MONITORING-MULTISYMBOL-EVENTBUS-20261201 | Private temporary storage approved for synthetic pytest scratch only; evidence reports remain in the authorized evidence directory. Affected suites subsequently passed 139/139; full offline suite in editable and wheel-install modes still running with partial editable-mode failures; final totals pending | No final I-1 seal or handoff yet |

## Evidence interpretation rules

- A receipt ID identifies a review artifact; it does not expand the accepted scope.
- A Controller closeout binds the reviewed evidence and exact scope; it is not a new Owner grant.
- A hash identifies bytes; it does not prove runtime behavior or permission.
- Private evidence paths, grant contents, raw logs, local host paths, and private T3 links are intentionally excluded from this public ledger.
- Append a new row for each material Owner decision, independent QA disposition, Controller closeout, or accepted release identity. Do not rewrite prior decisions to make later status appear contemporaneous.
