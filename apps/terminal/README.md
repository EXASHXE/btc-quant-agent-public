# QUANT 2.0 Terminal — WP-2
Mobile-first Vite/React/TypeScript/Tailwind, dark chart-first workstation based on the Owner-selected MagicPath V2. Preview-only. No live order submit, execution commands, API keys in URLs, or persisted bearer tokens.

## Offline review
npm ci --ignore-scripts (public dependencies only, separately authorized)
npm run typecheck; npm run lint; npm test; npm run build
npm run dev (loopback only). Starts in explicitly labeled FIXTURE_MODE. Open connection settings to enter an approved API_BASE_URL and an ephemeral bearer token; no credentials are included. Health is unauthenticated; all other reads are scoped. No live venue requests. Android packaging is reserved for WP-6.

## Interface pin and limits
Engineering base 5488078ddfaaa797b5ff3a09b183bf1481be5041; API reference candidate b241a223615f505c148289a830651535d2423129, not yet independently accepted. Contract G0 SHA 08db27f5ff27d886eb7db82dc592eb28682c0f25e7fd2579d0bf3e5ffead69f1. No API source copied or changed.
The current backend accepts one protective SL and up to ten TP legs. Instrument rules are explicitly supplied and unverified; no invented venue rules in real mode. Fixed-R requires an available authorized account snapshot. Historical PnL, ROI and remaining portfolio budget are not supplied by WP-1; missing fields remain unavailable. Total unrealized PnL is derived by exact BigInt decimal-string addition over the same complete position snapshot, never by floating-point sizing. Synthetic sample histories only exist in FIXTURE_MODE. Six recorded public quantity-only trade preview examples were generated directly from pinned WP-1 pure Core preview with synthetic inputs and no database or network access. Only exact input matches replay a recorded plan; all other fixture previews are UNAVAILABLE. No frontend order-size math. Lightweight Charts accepts numeric coordinates only, while all financial text is rendered from decimal strings.
