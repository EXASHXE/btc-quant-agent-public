import { IconAssistant, IconChevronRight } from '../Icons';
import { TOPICS, type BriefReply, type BriefTopic } from './topics';

export function AssistantPanel({
  threadTopics,
  latestTopic,
  onAskTopic,
  buildReply,
}: {
  threadTopics: BriefTopic[];
  latestTopic: BriefTopic;
  onAskTopic: (id: BriefTopic) => void;
  buildReply: (topic: BriefTopic) => BriefReply;
}) {
  return (
    <section className="r42-ai-layout" aria-label="AI 投研与决策支持工作台">
      {/* Prompt Rail (Vertical List on Desktop, Scrollable Pill Strip on Mobile) */}
      <div className="r42-ai-prompts" role="tablist" aria-label="快捷投研提问">
        <div className="r42-ai-prompts-head">
          <div className="r42-sym-line">
            <IconAssistant size={17} />
            <strong>快捷决策提问</strong>
          </div>
          <p className="r42-row-sub">实时读取本地账户、持仓止损与行情快照，不伪造 AI 推理</p>
        </div>

        {TOPICS.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            aria-selected={latestTopic === t.id}
            className={`r42-prompt-btn ${latestTopic === t.id ? 'active' : ''}`}
            onClick={() => onAskTopic(t.id)}
            data-testid={`ai-topic-${t.id}`}
          >
            <div>
              <strong>{t.label}</strong>
              <span>{t.sub}</span>
            </div>
            <IconChevronRight size={14} />
          </button>
        ))}
      </div>

      {/* Conversational Decision-Support Thread Canvas */}
      <div className="r42-surface r42-ai-canvas" data-testid="ai-briefing-canvas">
        <div className="r42-ai-thread">
          {threadTopics.map((tid) => {
            const topicMeta = TOPICS.find((x) => x.id === tid)!;
            const reply = buildReply(tid);
            return (
              <div className="r42-ai-turn" key={tid}>
                {/* User Question Bubble */}
                <div className="r42-user-bubble">
                  <span>{topicMeta.question}</span>
                </div>

                {/* Deterministic Assistant Reply Card */}
                <div className="r42-assistant-bubble">
                  <div className="r42-assistant-head">
                    <div className="r42-sym-line">
                      <IconAssistant size={15} className="r42-accent-icon" />
                      <strong>{reply.title}</strong>
                    </div>
                    <span className="r42-sub-tag" data-testid="ai-card-source-badge">规则摘要</span>
                  </div>

                  <p className="r42-ai-summary">{reply.summary}</p>

                  <div className="r42-ai-metrics r42-num">
                    {reply.metrics.map((m) => (
                      <div key={m.label} className="r42-ai-metric">
                        <span>{m.label}</span>
                        <strong
                          className={
                            m.tone === 'warn'
                              ? 'r42-warn-text'
                              : m.tone === 'positive'
                              ? 'positive'
                              : m.tone === 'negative'
                              ? 'negative'
                              : ''
                          }
                        >
                          {m.value}
                        </strong>
                      </div>
                    ))}
                  </div>

                  <details className="r42-disclosure" open={tid === latestTopic}>
                    <summary>展开明细依据 ({reply.bullets.length})</summary>
                    <ul className="r42-ai-bullets-list">
                      {reply.bullets.map((line) => (
                        <li key={line}>{line}</li>
                      ))}
                    </ul>
                  </details>

                  <div className="r42-ai-actions">
                    {reply.actions.map((act) => (
                      <button
                        key={act.label}
                        type="button"
                        className={`r42-btn ${act.primary ? 'primary' : 'subtle'} sm`}
                        onClick={act.onClick}
                      >
                        {act.label}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            );
          })}
        </div>

        {/* Honest Offline Composer Boundary */}
        <div className="r42-ai-composer" aria-label="在线对话输入边界说明">
          <input
            type="text"
            disabled
            value=""
            placeholder="选择快捷问题查看演示摘要"
            aria-label="在线 AI 对话输入框（离线已禁用）"
          />
          <button type="button" className="r42-btn subtle sm" disabled>
            离线不可用
          </button>
        </div>
      </div>
    </section>
  );
}
