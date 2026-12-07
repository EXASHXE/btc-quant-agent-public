# V6 Custom Icon Registry & Local Upload Runbook

## Why mobile cards render native standard icons by default

Bundled editable vector/raster financial icons live in:
`packages/quant_agent_bridge/src/quant_agent_bridge/resources/financial_trend/`

| Semantic Role | Bundled Assets | Env Variable | Verified Native Fallback (`standard_icon`) |
|---|---|---|---|
| `long` | `long.png` / `long.svg` | `QUANT_FEISHU_TREND_LONG_IMAGE_KEY` | `arrow-up_outlined` (`gain`) |
| `short` | `short.png` / `short.svg` | `QUANT_FEISHU_TREND_SHORT_IMAGE_KEY` | `arrow-down_outlined` (`short`) |
| `ai` | `brain.png` / `brain.svg` | `QUANT_FEISHU_BRAIN_IMAGE_KEY` | `robot_outlined` (`ai`) |
| `market` | `chart-candlestick.png` / `chart-candlestick.svg` | `QUANT_FEISHU_CHART_CANDLESTICK_IMAGE_KEY` | `insert-chart_outlined` |
| `activity` | `activity.png` / `activity.svg` | `QUANT_FEISHU_ACTIVITY_IMAGE_KEY` | `signal_outlined` |

Feishu Card JSON 2.0 `custom_icon` (`{"tag": "custom_icon", "img_key": "img_..."}`) enforces **app-scoped image ownership** at send time:
- An `img_key` must be uploaded via the **same Feishu app** (`app_id`) that sends the card.
- Offline code must never hardcode invented `img_key`s or external image URLs.
- When no valid app-owned key is bound, `quant_agent_bridge.native_card_ui.semantic_icon()` fails closed to the verified `standard_icon` token above.

## Official Feishu Upload API Contract (Operator-Local Only)

Reference: Feishu Open Platform `POST /open-apis/im/v1/images` (Upload Image).

1. **Required app permission**: `im:v1:images` (*Read and upload images or other files* / 读取与上传图片或文件) enabled and published on the exact sending Feishu app.
2. **Acquire `tenant_access_token`** locally using the operator's existing protected app credentials (never in repo or logs).
3. **Upload each 96×96 transparent PNG** (`long.png`, `short.png`, `brain.png`, `chart-candlestick.png`, `activity.png`) with `multipart/form-data`:
   - `image_type=message`
   - `image=@<asset>.png`
   - Endpoint: `https://open.feishu.cn/open-apis/im/v1/images`
4. **Record the returned `data.image_key`** for each asset into either:
   - **Option A (Optional Local Registry JSON — recommended for multi-icon management)**:
     Set `QUANT_FEISHU_ICON_REGISTRY_PATH=/path/to/private/feishu-icons.json` (`chmod 0600`):
     ```json
     {
       "icons": {
         "long": {"img_key": "img_v3_..."},
         "short": {"img_key": "img_v3_..."},
         "ai": {"img_key": "img_v3_..."},
         "market": {"img_key": "img_v3_..."},
         "activity": {"img_key": "img_v3_..."}
       }
     }
     ```
   - **Option B (Per-role environment variables)**:
     Set the corresponding `QUANT_FEISHU_*_IMAGE_KEY` variables (environment variables override the registry file).

## Validation & Fail-Closed Rules

- Every key is validated against `^img_(?:v[0-9]+_)?[A-Za-z0-9][A-Za-z0-9_-]{23,127}$`.
- Duplicate keys across different semantic roles are rejected fail-closed (both roles revert to `standard_icon`).
- Inspect active binding state offline (non-secret output only):
  ```bash
  python3 -c "import json; from quant_agent_bridge.native_card_ui import icon_registry_status; print(json.dumps(icon_registry_status(), indent=2))"
  ```
- Re-verify custom assets on a real device only via an explicit, Owner-approved visual send after binding app-owned keys.
