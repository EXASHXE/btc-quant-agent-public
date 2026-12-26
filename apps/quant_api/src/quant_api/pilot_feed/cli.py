"""CLI parser and single-writer entrypoint for quant-pilot-burnin.service."""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

from quant_core.execution_kernel import ExecutionDisabledError
from quant_core.pilot1 import PRIMARY, STEP
from quant_core.portfolio_rebalancer import REBALANCER_CHECKPOINT_KIND
from quant_transport.routes import SYMBOLS
from quant_transport.sqlite_util import guarded_sqlite_path

from ..config import Config
from ..execution_store import ExecutionReader
from ..execution_worker import ExecutionWorker
from ..pilot1 import ACTIVE_MANIFESTS_RELPATH, PilotRuntime, resolve_manifest_registry
from ..push.escalation import StderrEscalationSink
from ..push.notifier import PushNotifier, Severity
from ..push.ntfy import add_ntfy_cli_args, ntfy_config_kwargs_from_args, resolve_cli_push_adapter
from ..push.registry import PushInstallationRegistry
from ..terminal_store import TerminalStore
from .binance_feed import BinancePilotFeed, create_pilot_feed
from .errors import CATCHUP_MODES, FEED_VERSIONS, now_ms, validate_proxy_url
from .runner import BurnInRunner

_CLI_DESCRIPTION = "Owner-launched USD-M public data feed for the isolated Pilot paper and shadow lanes."


@contextmanager
def _open_writer_lease(path: Path):
    with (
        guarded_sqlite_path(path, create_private=True),
        closing(sqlite3.connect(path, timeout=0)) as lease,
    ):
        yield lease


def _resolve_create_pilot_feed():
    facade = sys.modules.get("quant_api.pilot1_feed")
    factory = getattr(facade, "create_pilot_feed", None) if facade is not None else None
    return factory if callable(factory) else create_pilot_feed


def build_burnin_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=_CLI_DESCRIPTION)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--trade-mode", choices=("DISABLED", "SIMULATION"), default="DISABLED")
    run = parser.add_mutually_exclusive_group(required=True)
    run.add_argument("--once", action="store_true")
    run.add_argument("--loop", action="store_true")
    parser.add_argument("--max-catchup-slots", type=int, default=12)
    parser.add_argument("--catchup-mode", choices=CATCHUP_MODES, default="bounded_chunked")
    parser.add_argument("--poll-buffer-sec", type=int, default=20)
    parser.add_argument("--exchange-info-refresh-sec", type=int, default=900)
    parser.add_argument("--backoff-initial-sec", type=float, default=1.0)
    parser.add_argument("--backoff-max-sec", type=float, default=60.0)
    parser.add_argument("--poll-interval-sec", type=float, default=1.0)
    parser.add_argument(
        "--allow-holdout-warmup",
        action="store_true",
        help="Explicit post-S3-reveal opt-in allowing warmup windows overlapping sealed Holdout",
    )
    parser.add_argument("--proxy", default=None, help="Optional explicit HTTP/HTTPS/SOCKS5 proxy URL")
    parser.add_argument(
        "--feed-version",
        choices=FEED_VERSIONS,
        default="v1",
        help="Public feed implementation ('v1' legacy Pilot feed or 'v2' ABI-V4 market_feed_v2)",
    )
    parser.add_argument(
        "--manifest-config",
        type=Path,
        default=None,
        help="Optional explicit path to ABI-V4 active_manifests.json registry",
    )
    add_ntfy_cli_args(parser)
    return parser


def main(
    argv=None,
    *,
    transport=None,
    ntfy_transport=None,
    clock=now_ms,
    sampler=None,
    sleep=time.sleep,
):
    parser = build_burnin_cli_parser()
    args = parser.parse_args(argv)
    if args.trade_mode != "SIMULATION":
        parser.error("Pilot burn-in requires explicit --trade-mode SIMULATION")
    if not 0 <= args.poll_buffer_sec < STEP // 1000:
        parser.error("--poll-buffer-sec must be in [0, 300)")
    if min(args.max_catchup_slots, args.exchange_info_refresh_sec) < 1:
        parser.error("Catch-up and refresh settings must be positive")
    if (
        args.backoff_initial_sec <= 0
        or args.backoff_max_sec < args.backoff_initial_sec
        or args.poll_interval_sec <= 0
    ):
        parser.error("Backoff and poll interval settings must be positive")
    try:
        proxy = validate_proxy_url(args.proxy)
        config = Config(
            args.state_root, trade_mode=args.trade_mode, **ntfy_config_kwargs_from_args(args)
        )
        adapter = resolve_cli_push_adapter(
            config, token_env=args.ntfy_token_env, transport=ntfy_transport
        )
    except ValueError as exc:
        parser.error(str(exc))
    # A process-scoped SQLite writer lease releases on normal exit or process death.
    config.state_root.mkdir(parents=True, exist_ok=True)
    with _open_writer_lease(config.state_root / "pilot1_burnin.lock.sqlite") as lease:
        try:
            lease.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            parser.error("Could not acquire the Pilot burn-in writer lease")
        store = TerminalStore(config.terminal_db)
        attach = getattr(adapter, "attach_registry", None)
        if callable(attach):
            attach(PushInstallationRegistry(store))
        notifier = PushNotifier(store, adapter, clock)
        has_v4_manifests = (
            args.manifest_config is not None
            or (config.state_root / ACTIVE_MANIFESTS_RELPATH).is_file()
        )
        effective_feed_version = args.feed_version
        if effective_feed_version == "auto":
            existing_ckpt = ExecutionReader(config.execution_db).pilot_checkpoint()
            if (
                not has_v4_manifests
                and existing_ckpt is not None
                and existing_ckpt.get("kind") != REBALANCER_CHECKPOINT_KIND
            ):
                effective_feed_version = "v1"
            else:
                effective_feed_version = "v2"
        if args.feed_version == "v1" and has_v4_manifests:
            raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
        if args.feed_version == "v2" and not has_v4_manifests:
            raise ExecutionDisabledError("V2_FEED_REQUIRES_V4_MANIFESTS")

        if effective_feed_version == "v2":
            registry = resolve_manifest_registry(config, args.manifest_config)
            if args.feed_version == "v2" and (registry is None or not registry.all_plugins):
                raise ExecutionDisabledError("V2_FEED_REQUIRES_V4_MANIFESTS")
            if registry is not None and registry.primary is not None:
                active_symbols = registry.primary.symbols
            elif registry is not None and registry.all_plugins:
                active_symbols = registry.all_plugins[0].symbols
            else:
                active_symbols = SYMBOLS
            feed_factory = _resolve_create_pilot_feed()
            feed = feed_factory(
                "v2",
                state_root=config.state_root,
                symbols=active_symbols,
                include_4h=True,
                transport=transport,
                proxy=proxy,
                refresh_ms=args.exchange_info_refresh_sec * 1000,
                clock=clock,
                sampler=sampler,
                sleep=sleep,
                allow_holdout_warmup=args.allow_holdout_warmup,
            )
        else:
            feed = BinancePilotFeed(
                transport=transport,
                proxy=proxy,
                refresh_ms=args.exchange_info_refresh_sec * 1000,
                clock=clock,
                sampler=sampler,
                sleep=sleep,
                allow_holdout_warmup=args.allow_holdout_warmup,
            )
        with feed.client:
            if effective_feed_version == "v2":
                worker = ExecutionWorker(
                    config,
                    now=clock,
                    notifier=notifier,
                    manifest_config=args.manifest_config,
                    filter_resolver=feed.resolve_filter,
                )
                runtime = PilotRuntime(
                    config,
                    worker,
                    filter_resolver=feed.resolve_filter,
                    manifest_config=args.manifest_config,
                )
            else:
                worker = ExecutionWorker(
                    config,
                    now=clock,
                    notifier=notifier,
                    pilot_strategy_id=PRIMARY,
                    filter_resolver=feed.resolve_filter,
                )
                runtime = PilotRuntime(config, worker, filter_resolver=feed.resolve_filter)
            runner = BurnInRunner(
                feed,
                runtime,
                notifier,
                max_catchup_slots=args.max_catchup_slots,
                poll_buffer_sec=args.poll_buffer_sec,
                catchup_mode=args.catchup_mode,
                backoff_initial_sec=args.backoff_initial_sec,
                backoff_max_sec=args.backoff_max_sec,
                poll_interval_sec=args.poll_interval_sec,
                escalation_sink=StderrEscalationSink(),
            )
            runner._alert(Severity.INFO, "PILOT_BURNIN_STARTED", clock())
            try:
                if args.once:
                    runner.poll()
                    return
                runner.run_loop(sleep=sleep)
            except KeyboardInterrupt:
                return
