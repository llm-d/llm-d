#!/usr/bin/env python3
# Copyright 2026 The llm-d Authors.
# SPDX-License-Identifier: Apache-2.0
"""Exercise the manifest's decode demand query with real promtool evaluation."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def decode_config(topology):
    manifest = Path(__file__).resolve().parents[1] / topology / 'base/decode-scaledobject.yaml'
    source = manifest.read_text()
    section = source.split('      name: lam\n', 1)[1]
    query = section.split('        query: |\n', 1)[1].split('        threshold:', 1)[0]
    query = ' '.join(line.strip() for line in query.splitlines())
    formula = re.search(r'formula: "([^"]+)"', source).group(1)
    return query, formula


def main():
    query, formula = decode_config('pd-disaggregation')
    assert '(8.4 * 2133)' in formula and 'lam * gen / ok' in formula
    # Other guards are zero; mean successful output is 2048 tokens.
    desired = f'clamp(ceil(({query}) * 2048 / (8.4 * 2133)), 1, 3)'
    labels = 'namespace="llm-d-pd-disaggregation",job="pd-disaggregation-epp"'
    def series(name, values):
        return {'series': name, 'values': values}
    def classified(kind, values):
        return series('llm_d_epp_scaling_request_total{' + labels + ',classification="' + kind + '"}', values)
    def error(code, values):
        return series('llm_d_epp_request_error_total{' + labels + ',error_code="' + code + '"}', values)
    def assertion(expr, value, time='120s'):
        samples = [] if value is None else [{'labels': '{}', 'value': value}]
        return {'expr': expr, 'eval_time': time, 'exp_samples': samples}
    tests = []
    def case(name, inputs, rate, replicas):
        tests.append({'name': name, 'interval': '1s', 'input_series': inputs,
                      'promql_expr_test': [assertion(query, rate), assertion(desired, replicas)]})
    for status in ['400', '404']:
        case('mixed_' + status, [classified('retained', '0+2x180'), classified('refused', '0+20x180'),
             series('llm_d_epp_request_total{' + labels + '}', '0+22x180')], 2, 1)
        case('only_' + status, [classified('retained', '0+0x180'), classified('refused', '0+20x180')], 0, 1)
    for status in ['429', '503']:
        case('capacity_' + status, [classified('retained', '0+2x180'), classified('capacity', '0+20x180')], 22, 3)
    case('no_endpoints', [classified('retained', '0+2x180'), error('ServiceUnavailable', '0+20x180')], 22, 3)
    case('unresolved_dispatched', [classified('unknown', '0+22x180')], 22, 3)
    case('other_server_errors_retained', [classified('retained', '0+22x180')], 22, 3)
    case('late_refusals_do_not_cancel_healthy', [classified('retained', '0+0x60 20+20x120'),
         classified('refused', '0+0x60 20+20x60 1200+0x59'), error('ModelServerClientError', '0+0x60 20+20x60 1200+0x59')], 20, 3)
    case('reset', [classified('retained', '0+22x59 0+22x120')], 22, 3)
    case('idle', [classified('retained', '0+0x180')], 0, 1)
    case('missing', [], None, None)
    case('stale', [classified('retained', '0+22x30 stale _x150')], None, None)
    case('healthy_baseline', [classified('retained', '0+2x180')], 2, 1)
    tests.append({'name': 'short_healthy_outputs', 'interval': '1s', 'input_series': [classified('retained', '0+22x180')],
                  'promql_expr_test': [assertion(f'clamp(ceil(({query}) * (2047 / 10.94) / (8.4 * 2133)), 1, 3)', 1)]})
    tests.append({'name': 'cold_refused_only', 'interval': '1s', 'input_series': [classified('retained', '0+0x180'), classified('refused', '0+20x180')],
                  'promql_expr_test': [assertion(f'clamp(ceil(({query}) / 8.4), 1, 3)', 1)]})
    # Coordinator PD-only pipeline, 1 served request/s and 2 refusals/s.
    query, formula = decode_config('coord-disaggregation')
    assert '(0.919 * 2133)' in formula and 'lam * gen / ok' in formula
    desired = f'clamp(ceil(({query}) * 2048 / (0.919 * 2133)), 2, 4)'
    labels = 'namespace="llm-d-coord-disaggregation",job="coord-disaggregation-epp"'
    served = classified('retained', '0+1x180')
    refused = classified('refused', '0+2x180')
    prefill = series('llm_d_epp_prefix_prompt_tokens_count{' + labels +
                     ',endpoint_role="prefill",plugin_name="decode-prefix-producer"}', '0+1x180')
    case('coord_baseline', [served], 1, 2)
    case('coord_direct_refusals', [served, refused,
         series('llm_d_epp_request_total{' + labels + '}', '0+3x180')], 1, 2)
    case('coord_prefill_and_refusals', [classified('retained', '0+2x180'), prefill, refused], 1, 2)
    case('coord_capacity', [served, classified('capacity', '0+2x180')], 3, 4)
    case('coord_unknown', [served, classified('unknown', '0+2x180')], 3, 4)
    case('coord_no_endpoints', [served, error('ServiceUnavailable', '0+2x180')], 3, 4)
    case('coord_missing', [prefill], None, None)

    with tempfile.TemporaryDirectory() as directory:
        fixture = Path(directory) / 'decode.test.yml'
        fixture.write_text(json.dumps({'evaluation_interval': '1s', 'tests': tests}, indent=2))
        subprocess.run([os.environ.get('PROMTOOL', 'promtool'), 'test', 'rules', str(fixture)], check=True)
    print(f'{len(tests)} decode demand scenarios passed')


if __name__ == '__main__':
    main()
