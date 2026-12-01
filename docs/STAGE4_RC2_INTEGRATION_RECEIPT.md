# QUANT Stage 4 RC2 integration receipt

Task `TASK-S4-INTEGRATE-20261126` prepares the offline `1.0.0rc2` candidate on
`feat/stage4-integration-rc2-20261126`.

| Accepted input | Commit |
| --- | --- |
| RC1 | `2a404719a9875acba2706b2cd9f292343ff263b0` |
| Stage 4A and the sole merge base | `bedd2d753b7f64910f551fa70d7f9ad8177daaea` |
| Stage 4B and first merge parent | `cdfdfcf1f4105577f3898b55db0a1530c9b8b4c3` |
| Track C and second merge parent | `beb3d572879b3ccd0d2d50f7decd87757970cf61` |

The Track C merge is `69aa896413609c76165f10985b63dff2bd8ee14c`. The parent
diffs touch disjoint paths and the merge had no conflicts. The release commit
aligns the four distributions, dependency pins, CLI versions, Radar preflight
and service arguments, and the Hermes verifier and operational runbook.

The final candidate SHA, exact QA commands, JUnit evidence, wheel hashes,
replay comparisons, and independent reproduction instructions are in
`/tmp/quant-s4-integrate-20261126/`. The review and acceptance remain with
Gemini 4 Neon WEB and the Controller, respectively.
