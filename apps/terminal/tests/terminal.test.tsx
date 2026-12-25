import { describe, it, expect } from 'vitest';
import { decimal, sumDecimals } from '../src/contracts';
import { WebPushClient } from '../src/platform/pushClient';
describe('wire integrity',()=>{it('keeps decimal strings exactly, refuses numeric wire amounts, sums exact values',()=>{expect(decimal('0.123456789000000001')).toBe('0.123456789000000001');expect(decimal(1.23)).toBe('—');expect(sumDecimals(['0.100000000000000001','-0.000000000000000002'])).toBe('0.099999999999999999');expect(sumDecimals(['2',null])).toBe(null)})});
 it('validates episode deep links',()=>{const push=new WebPushClient();expect(push.episodeFromUrl('https://quant.test/?episode=fixture-0')).toBe('fixture-0');expect(push.episodeFromUrl('https://quant.test/?episode=%2Fetc%2Fpasswd')).toBeNull()});