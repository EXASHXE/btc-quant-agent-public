import { useRef, useState } from 'react';
import type { DisplayCurrency, UniverseSymbol } from '../types/terminal';
import type { R42ActionTarget } from './AccountView';
import { useHorizontalTabSwipe } from './gestures';
import type { DerivedAccount, DerivedPosition, SimOrderRecord } from './simEngine';
import { AssistantPanel } from './system/AssistantPanel';
import { DiagnosticsPanel } from './system/DiagnosticsPanel';
import { buildBriefReply, SYSTEM_TABS, type BriefTopic, type SystemSubTab } from './system/topics';

export { LiveSystemView } from './system/LiveSystemView';

export function SystemView({
  account,
  positions,
  openOrders,
  hide,
  currency,
  isMobile = false,
  onSettings,
  onJumpAccount,
  onJumpMarket,
  onJumpOpportunity,
  onManage,
}: {
  account: DerivedAccount;
  positions: DerivedPosition[];
  openOrders: SimOrderRecord[];
  hide: boolean;
  currency: DisplayCurrency;
  isMobile?: boolean;
  onSettings: () => void;
  onJumpAccount: () => void;
  onJumpMarket: (sym: UniverseSymbol) => void;
  onJumpOpportunity: (sym: UniverseSymbol) => void;
  onManage: (target: R42ActionTarget) => void;
}) {
  const [subTab, setSubTab] = useState<SystemSubTab>('assistant');
  const [subTabDir, setSubTabDir] = useState<'left' | 'right' | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const subTabStageRef = useRef<HTMLDivElement>(null);
  const changeSubTab = (next: SystemSubTab, dir?: 'left' | 'right') => {
    setSubTab((prev) => {
      if (prev === next) return prev;
      setSubTabDir(dir ?? (SYSTEM_TABS.indexOf(next) > SYSTEM_TABS.indexOf(prev) ? 'left' : 'right'));
      return next;
    });
  };
  useHorizontalTabSwipe({
    enabled: isMobile,
    tabs: SYSTEM_TABS,
    activeTab: subTab,
    onChangeTab: (next, dir) => {
      setSubTabDir(dir);
      setSubTab(next);
    },
    containerRef: rootRef,
    stageRef: subTabStageRef,
  });
  const [threadTopics, setThreadTopics] = useState<BriefTopic[]>(['protection']);

  const openIncidents = account.active_incidents.filter((i) => i.state === 'OPEN');

  const askTopic = (id: BriefTopic) => {
    setThreadTopics((prev) => {
      const without = prev.filter((t) => t !== id);
      return [...without, id].slice(-3); // Keep last 3 contextual turns cleanly readable
    });
  };

  const buildReply = (topic: BriefTopic) =>
    buildBriefReply(topic, {
      account,
      positions,
      openOrders,
      hide,
      currency,
      onJumpAccount,
      onJumpMarket,
      onJumpOpportunity,
      onManage,
      onOpenDiagnostics: () => changeSubTab('diagnostics'),
    });

  const latestTopic = threadTopics[threadTopics.length - 1];

  return (
    <div ref={rootRef} className="r42-stack" data-testid="system-view-root">
      <div className="r42-sys-bar">
        <div className="r42-underline-tabs" role="tablist" aria-label="AI与系统视图切换">
          <button
            type="button"
            role="tab"
            aria-selected={subTab === 'assistant'}
            className={`r42-utab ${subTab === 'assistant' ? 'active' : ''}`}
            onClick={() => changeSubTab('assistant')}
            data-testid="sys-tab-assistant"
          >
            AI 投研与决策支持
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={subTab === 'diagnostics'}
            className={`r42-utab ${subTab === 'diagnostics' ? 'active' : ''}`}
            onClick={() => changeSubTab('diagnostics')}
            data-testid="sys-tab-diagnostics"
          >
            系统诊断与运行状态
            {openIncidents.length > 0 && <span className="r42-count r42-num">{openIncidents.length}</span>}
          </button>
        </div>

        <button className="r42-btn subtle sm" onClick={onSettings}>设置</button>
        <div className="r42-sys-status-pill" data-testid="ai-offline-status">
          <span className="r42-dot warn" />
          <span>AI 未连接 · 演示数据</span>
        </div>
      </div>

      <div
        key={subTab}
        ref={subTabStageRef}
        className={`r42-tab-stage ${subTabDir === 'left' ? 'enter-from-right' : subTabDir === 'right' ? 'enter-from-left' : ''}`}
      >
        {subTab === 'assistant' ? (
          <AssistantPanel
            threadTopics={threadTopics}
            latestTopic={latestTopic}
            onAskTopic={askTopic}
            buildReply={buildReply}
          />
        ) : (
          <DiagnosticsPanel account={account} openIncidents={openIncidents} />
        )}
      </div>
    </div>
  );
}
