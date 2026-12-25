import { MARKET_SYMBOLS, OPPORTUNITIES } from '../../data/fixtures';
import type { OpportunityRecord } from '../../types/terminal';
import { formatPrice } from '../../utils/format';
import { baseAsset, formatEntryPositionText, oppFamilyText, oppStatusText, sideText } from '../helpers';
import { AssetIcon, IconChevronRight } from '../Icons';

export function OpportunityList({
  selectedEpisodeId,
  hide,
  isMobile,
  mobileDetailOpen,
  onSelectOpp,
}: {
  selectedEpisodeId: string;
  hide: boolean;
  isMobile: boolean;
  mobileDetailOpen: boolean;
  onSelectOpp: (opp: OpportunityRecord) => void;
}) {
  const eligibleCount = OPPORTUNITIES.filter((o) => o.market_status === 'ELIGIBLE').length;
  const watchCount = OPPORTUNITIES.filter((o) => o.market_status === 'WATCH').length;

  return (
    <div className="r42-opp-list" role="listbox" aria-label="交易机会列表">
      <div className="r42-opp-list-head">
        <h2 style={{ fontSize: 16, margin: 0 }}>趋势机会雷达</h2>
        <p className="r42-row-sub">
          {eligibleCount} 项可审查 · {watchCount} 项观察中 · 按权威状态分层
        </p>
      </div>

      {OPPORTUNITIES.map((opp) => {
        const m = MARKET_SYMBOLS.find((s) => s.symbol === opp.symbol);
        const isSel = opp.episode_id === selectedEpisodeId && (!isMobile || mobileDetailOpen);
        const isNoSetup = opp.market_status === 'NO_SETUP';
        const isWatch = opp.market_status === 'WATCH';
        const ep = m ? formatEntryPositionText(m.mark_price, opp.entry_low, opp.entry_high) : null;

        return (
          <button
            key={opp.episode_id}
            type="button"
            role="option"
            aria-selected={isSel}
            className={`r42-opp-item ${isSel ? 'active' : ''} state-${opp.market_status.toLowerCase()}`}
            onClick={() => onSelectOpp(opp)}
            data-testid={`opp-card-${opp.symbol}`}
          >
            <div className="r42-opp-item-top">
              <div className="r42-sym-line">
                <AssetIcon symbol={opp.symbol} size={26} />
                <strong>{baseAsset(opp.symbol)} 永续</strong>
                {!isNoSetup && (
                  <span className={`r42-pill ${opp.direction === 'LONG' ? 'long' : 'short'}`}>
                    {sideText(opp.direction)}
                  </span>
                )}
              </div>
              <span
                className={`r42-pill ${
                  opp.market_status === 'ELIGIBLE'
                    ? 'status-eligible'
                    : opp.market_status === 'WATCH'
                    ? 'status-watch'
                    : 'status-none'
                }`}
              >
                {oppStatusText(opp.market_status)}
              </span>
            </div>

            {opp.market_status === 'ELIGIBLE' && (
              <>
                <div className="r42-opp-item-metrics r42-num">
                  <div>
                    <span>入场参考带</span>
                    <strong>
                      {formatPrice(opp.entry_low, hide)} – {formatPrice(opp.entry_high, hide)}
                    </strong>
                  </div>
                  <div className="right">
                    <span>净盈亏比</span>
                    <strong className="positive">{opp.net_rr}</strong>
                  </div>
                </div>
                <div className="r42-opp-item-foot">
                  <span className="r42-entry-status in">{ep?.label}</span>
                  {isMobile && <IconChevronRight size={14} />}
                </div>
              </>
            )}

            {isWatch && (
              <>
                <div className="r42-opp-watch-note">
                  {oppFamilyText(opp.family)} · 1D/4H/1H 多头对齐，等待 15m 触发确认
                </div>
                <div className="r42-opp-item-foot r42-num">
                  <span>{ep?.label}</span>
                  {isMobile && <IconChevronRight size={14} />}
                </div>
              </>
            )}

            {isNoSetup && (
              <div className="r42-opp-nosetup-note">
                <span>周期冲突 · 1D 震荡不满足顺势准入</span>
                {isMobile && <IconChevronRight size={14} />}
              </div>
            )}
          </button>
        );
      })}
    </div>
  );
}
