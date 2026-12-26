import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { adaptApi } from '../src/adapters/apiAdapter';
import { unavailable, type CommandInput, type Wire } from '../src/contracts';
import { verifyExplicitConfirmation } from '../src/platform/confirmAction';
import { FixtureClient } from '../src/platform/fixture';
import type { Service } from '../src/r42/session';
import StrategyCenterView from '../src/r42/strategies/StrategyCenterView';

const def = 'SP2_DEFENSIVE_RB5_R1B_3M';
const bal = 'SP2_BALANCED_RB5_R1B_3M';
const hold = 'SP2_ALPHA_SC4_R1B_3M';
const snap = (value: Wire) => ({ ...unavailable('AVAILABLE'), ...value });
const card = (name: string) => within(screen.getByRole('article', {name}));
const click = (name: string) => fireEvent.click(screen.getByRole('button', {name}));
afterEach(cleanup);

async function panel(mode = 'SIMULATION', answer?: Wire, extraOps: Wire = {}) {
  const fixture = new FixtureClient(mode === 'SIMULATION' ? 'SIMULATION' : 'DISABLED');
  const submitCommand = vi.fn(async (command: CommandInput) => answer ? snap(answer) : fixture.submitCommand(command));
  const ops = {...await fixture.get('/v1/ops'), ...extraOps};
  const data = adaptApi({ops});
  const service = {data, mode, client:{submitCommand}, refresh: vi.fn()} as unknown as Service;
  render(<StrategyCenterView service={service}/>);
  return submitCommand;
}

describe('strategy projection and safeguards', () => {
  it('handles legacy manifests, missing metrics, mapped catalogs and malformed payloads', () => {
    const legacy = adaptApi({ops:snap({registered_manifests:[{strategy_id:def}], portfolio_manifest:{strategy_id:bal}})}).ops;
    expect(legacy.strategy_catalog.map(s=>s.strategy_id)).toEqual([def,bal]);
    expect(legacy.strategy_writable).toBe(false);
    expect(legacy.strategy_catalog[1]).toMatchObject({mode:'ACTIVE',allocation:'—',qualification:'CANDIDATE'});
    const mapped = adaptApi({ops:snap({strategy_catalog:{[def]:{qualification:'QUALIFIED'}},
      strategy_states:[{strategy_id:def,mode:'PAUSE_NEW_ENTRIES'}],active_allocations:{[def]:'0.65'}})}).ops;
    expect(mapped.strategy_catalog[0]).toMatchObject({mode:'PAUSE_NEW_ENTRIES',allocation:'0.65',dev:{net:'—'}});
    expect(adaptApi({ops:snap({strategy_catalog:[null,{},'oops']})}).ops.strategy_catalog).toEqual([]);
  });

  it('filters independently, displays DEV and forward attribution and keeps HOLD read-only', async () => {
    const submit = await panel();
    expect(card(def).getByText('DEV 历史参考 · $5,000')).toBeTruthy();
    expect(card(bal).getByText(/Shadow 1.04%/)).toBeTruthy();
    click('未准入');
    expect(screen.getAllByRole('article')).toHaveLength(1);
    expect(card(hold).getByText('未准入 · HOLD')).toBeTruthy();
    expect(card(hold).getByRole('button').hasAttribute('disabled')).toBe(true);
    expect(screen.queryByLabelText(hold+' 权重百分比')).toBeNull();
    click('运行中');
    expect(screen.getAllByRole('article')).toHaveLength(2);
    click('退出 Shadow 赛马');
    expect(submit.mock.calls[0][0]).toMatchObject({command_type:'STRATEGY_SET_MODE',strategy_id:bal,target_mode:'INACTIVE'});
    await screen.findByText(/已受理/);
    click('待启用');
    expect(screen.queryAllByRole('article')).toHaveLength(0);
  });

  it.each(['DISABLED','LIVE_PILOT'])('allows shadow toggle in %s while keeping active edits read-only', async mode => {
    const submit = await panel(mode);
    expect(screen.getByText(/Shadow 赛马可随时切换/)).toBeTruthy();
    click('暂停新开仓');
    expect(submit).not.toHaveBeenCalled();
    expect(screen.getByLabelText(def+' 权重百分比').hasAttribute('disabled')).toBe(true);
    const shadowBtn = card(bal).getByRole('button', {name:'退出 Shadow 赛马'});
    expect(shadowBtn.hasAttribute('disabled')).toBe(false);
    fireEvent.click(shadowBtn);
    await screen.findByText(/已受理/);
    expect(submit.mock.calls[0][0]).toMatchObject({
      command_type:'STRATEGY_SET_MODE',
      strategy_id:bal,
      target_mode:'INACTIVE',
    });
  });

  it('renders reload_required banner when allocations await restart', async () => {
    await panel('SIMULATION', undefined, {reload_required:true});
    expect(screen.getByTestId('reload-required-banner').textContent).toContain('待重启生效');
  });

  it('sends pause-new-entries independently of flatten', async () => {
    const submit = await panel();
    expect(screen.getByText('暂停新开仓，继续保护与管理已有持仓')).toBeTruthy();
    click('暂停新开仓');
    await screen.findByText(/已受理/);
    expect(submit.mock.calls[0][0]).toMatchObject({target_mode:'PAUSE_NEW_ENTRIES',strategy_id:def});
  });

  it.each([
    [{command_status:'PENDING'}, '已受理 / 等待平仓回执'],
    [{result:{accepted:true,status:'QUEUED_FOR_WORKER'}}, '已受理 / 等待平仓回执'],
    [{result:{accepted:false},command_status:'REJECTED'}, '执行失败'],
  ] as const)('uses worker receipts without optimistic pause %j', async (response,message) => {
    const submit = await panel('SIMULATION',response);
    click('平仓并暂停');
    expect(submit).not.toHaveBeenCalled();
    const check = screen.getByLabelText(/确认平掉/);
    fireEvent.click(check);
    click('平仓并暂停');
    await screen.findByText(message);
    expect(submit.mock.calls[0][0]).toMatchObject({command_type:'STRATEGY_SET_MODE', strategy_id:def,
      target_mode:'FLATTEN_AND_PAUSE',confirm:true,idempotency_key:expect.stringMatching(/^cmd_/)});
    expect((check as HTMLInputElement).checked).toBe(false);
    expect(card(def).getByText('ACTIVE')).toBeTruthy();
  });

  it('rejects sub-float overflows, resets confirmation on edit and submits exact decimal strings', async () => {
    const submit = await panel();
    const set = (id:string,value:string) => fireEvent.change(screen.getByLabelText(id+' 权重百分比'),{target:{value}});
    const check = screen.getByLabelText('确认应用模拟盘权重');
    set(def,'60');
    set(bal,'40.000000000000000001');
    expect(screen.getByRole('alert').textContent).toContain('超过 100%');
    expect(check.hasAttribute('disabled')).toBe(true);
    set(bal,'40');
    fireEvent.click(check);
    set(bal,'39.5');
    click('应用组合权重');
    expect(submit).not.toHaveBeenCalled();
    set(bal,'40.0');
    fireEvent.click(check);
    click('应用组合权重');
    await screen.findByText(/已受理/);
    expect(submit.mock.calls[0][0]).toMatchObject({command_type:'STRATEGY_SET_ALLOCATIONS',
      allocations:{[def]:'0.60',[bal]:'0.40'},confirm:true,idempotency_key:expect.any(String)});
  });

  it('enforces confirmation, qualification and budget in the simulator itself', async () => {
    const fixture = new FixtureClient('SIMULATION');
    const command: CommandInput = {command_type:'STRATEGY_SET_ALLOCATIONS',idempotency_key:'weights',allocations:{[def]:'1.00'}};
    expect((await fixture.submitCommand(command)).reason).toBe('EXPLICIT_CONFIRMATION_REQUIRED');
    expect(verifyExplicitConfirmation({commandType:'STRATEGY_SET_MODE',targetMode:'FLATTEN_AND_PAUSE',
      explicitlyConfirmed:false,summary:''}).confirmed).toBe(false);
    const invalid: Record<string,string>[] = [{[def]:'1.00',[bal]:'0.00001'}, {[hold]:'0.01'}, {[bal]:'-0.1'}];
    for (const allocations of invalid) {
      expect((await fixture.submitCommand({...command,confirm:true,allocations})).reason).toBe('INVALID_ALLOCATIONS');
    }
    expect((await fixture.submitCommand({command_type:'STRATEGY_SET_MODE',strategy_id:hold,
      target_mode:'SHADOW',idempotency_key:'shadow'})).reason).toBe('STRATEGY_NOT_QUALIFIED');
    await fixture.submitCommand({...command,confirm:true,allocations:{[bal]:'1.00'}});
    const data = adaptApi({ops:await fixture.get('/v1/ops')});
    expect(data.ops.strategy_catalog[1]).toMatchObject({mode:'ACTIVE',allocation:'1.00'});
  });
});
