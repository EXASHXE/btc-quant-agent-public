# Advisory Evidence Bundle V3 — field/source plan

Status: candidate implementation; runtime projection availability is explicit. Bind every bundle to immutable
publication, request, strategy and skill identifiers, scope, source times,
freshness and data availability. Each field carries an evidence reference and
source class: DIRECT, CERTIFIED_DERIVED, PROXY, KNOWLEDGE or UNAVAILABLE.

- Core: current market status, reason codes, strategy ID/version, episode and
  candidate IDs, eligibility and validity windows, publication SHA and scan ID.
- Structure: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote
  actionability; existing EMA/ATR/Swing/structure, no model-computed substitutes.
- Microstructure: volume, price/volume change, OI level/change and funding,
  VWAP/volume profile/liq-sweep proxy only when present and qualified. Basis,
  spread and fee/slippage inputs are distinct. Never call a proxy real orderflow.
- Candidate economics: Core direction, entry range, trigger, SL, TP, net RR,
  chase distance, failure/expiration reasons. WATCH preview geometry is not
  an executable plan. Reference numeric values via immutable field IDs.
- Cross-symbol: one causal publication, configured universe, relative strength,
  trend alignment, breadth, missing coverage; no unsupported correlation claim.
- History: bounded prior genuine publications and episode evolution; use only
  verified data available at analysis time, distinguish prior and current facts.
- Strategy knowledge: compact registry with version, status, eligible market
  regimes, symbols/horizons, entry and exit rationale, known failure modes,
  empirical evidence scope and limitations. No holdout or unpublished claims.
- Optional account/private inputs: not part of the initial public-only release.
  Preserve existing independently authorized account workflows, but never mix
  private data into the new public advisory bundle without explicit approval.

Per surface: MARKET uses one five-symbol aggregate and no candidate creation;
INSPECTION focuses on a selected symbol; CANDIDATE includes its exact episode,
revision and current ACK binding. Missing optional features are labeled, not
imputed. Do not send raw databases or whole historical series to the provider.
