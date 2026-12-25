import type { LiveData } from '../../adapters/apiAdapter';
import { decimal, obj, safeSymbol } from '../../contracts';
import type { PositionLayoutMode } from '../helpers';
import { label } from '../labels';
import { PortfolioManifestCard } from '../PortfolioAttributionPanel';

// Sparse service records must never enter the simulation engine or its history charts.
export function LiveAccountView({
  data,
  hide,
  layout,
  mobile,
}: {
  data: LiveData;
  hide: boolean;
  layout: PositionLayoutMode;
  mobile: boolean;
}) {
  const { account, positions, orders, fills, risk } = data;
  const amount = (v: string) => (hide ? '••••' : v === '—' ? '暂无数据' : v);
  const asset = (s: string) => (safeSymbol(s) ? s : s === '—' ? '合约待同步' : '观察外');
  const daily = decimal(obj(risk.daily_loss_utilization).used_pct);

  return (
    <>
      <section className={mobile ? 'r42-m-hero' : 'r42-masthead'}>
        <div className="r42-masthead-left">
          <div className="r42-label">
            账户总权益 (USDT) · {label(account.freshness_status)}
          </div>
          <div className={mobile ? 'r42-m-equity r42-num' : 'r42-equity-row r42-num'}>
            <span className={mobile ? '' : 'r42-equity-whole'}>{amount(account.total_equity_usdt)}</span>
          </div>
        </div>
        <div className="r42-ledger-kv r42-num">
          <div>
            <span>可用保证金</span>
            <strong>{amount(account.available_margin_usdt)}</strong>
          </div>
          <div>
            <span>总敞口</span>
            <strong>{amount(account.gross_exposure_usdt)}</strong>
          </div>
          <div>
            <span>今日已实现盈亏</span>
            <strong>{amount(account.today_realized_pnl_usdt)}</strong>
          </div>
          <div>
            <span>当日亏损额度使用率（UTC）</span>
            <strong>{daily === '—' ? '暂无数据' : daily + '%'}</strong>
          </div>
          <div>
            <span>账户状态</span>
            <strong>{label(risk.account_state)}</strong>
          </div>
        </div>
      </section>
      <section className="r42-surface r42-diag-card">
        <h3>当前持仓</h3>
        {!positions.length ? (
          <p>暂无数据</p>
        ) : layout === 'table' ? (
          <div className="r42-table-wrap">
            <table className="r42-table">
              <thead>
                <tr>
                  {['合约', '方向', '数量', '入场价', '标记价', '浮盈亏', '止损保护'].map((t) => (
                    <th key={t}>{t}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {positions.map((p, i) => (
                  <tr key={i}>
                    <td>{asset(p.symbol)}</td>
                    <td>{label(p.side)}</td>
                    <td>{amount(p.qty)}</td>
                    <td>{p.entry_price}</td>
                    <td>{p.mark_price}</td>
                    <td>{amount(p.unrealized_pnl_usdt)}</td>
                    <td>{label(p.protection_status)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="r42-pos-grid">
            {positions.map((p, i) => (
              <article
                key={i}
                className={`r42-pos-card ${
                  p.protection_status !== 'EXCHANGE_PROTECTED' ? 'is-unprotected' : ''
                }`}
              >
                <div className="r42-pos-card-top">
                  <strong>
                    {asset(p.symbol)} · {label(p.side)}
                  </strong>
                  <span>{label(p.protection_status)}</span>
                </div>
                <div className="r42-ledger-kv compact r42-num">
                  {Object.entries({
                    数量: amount(p.qty),
                    入场价: p.entry_price,
                    标记价: p.mark_price,
                    止损价: p.sl_price,
                    浮盈亏: amount(p.unrealized_pnl_usdt),
                  }).map(([k, v]) => (
                    <div key={k}>
                      <span>{k}</span>
                      <strong>{v}</strong>
                    </div>
                  ))}
                </div>
              </article>
            ))}
          </div>
        )}
      </section>
      <section className="r42-surface r42-diag-card">
        <h3>当前委托</h3>
        {!orders.length && <p>暂无数据</p>}
        {orders.map((o, i) => (
          <p key={i}>
            {asset(o.symbol)} · {label(o.side)} · {label(o.state)} · {amount(o.qty)} × {o.price}
          </p>
        ))}
        <h3>历史成交</h3>
        {!fills.length && <p>尚未接入历史流水</p>}
        {fills.map((f, i) => (
          <p key={i}>
            {asset(f.symbol)} · {label(f.side)} · {amount(f.qty)} × {f.price} · 手续费 {amount(f.fee_usdt)}
          </p>
        ))}
      </section>
      <PortfolioManifestCard portfolio={data.portfolio_v2} hide={hide} />
    </>
  );
}
