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


def main():
    manifest = Path(__file__).resolve().parents[1] / 'pd-disaggregation/base/decode-scaledobject.yaml'
    source = manifest.read_text()
    section = source.split('      name: lam\n', 1)[1]
    query = section.split('        query: |\n', 1)[1].split('        threshold:', 1)[0]
    query = ' '.join(line.strip() for line in query.splitlines())
    formula = re.search(r'formula: "([^"]+)"', source).group(1)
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
    with tempfile.TemporaryDirectory() as directory:
        fixture = Path(directory) / 'decode.test.yml'
        fixture.write_text(json.dumps({'evaluation_interval': '1s', 'tests': tests}, indent=2))
        subprocess.run([os.environ.get('PROMTOOL', 'promtool'), 'test', 'rules', str(fixture)], check=True)
    print(f'{len(tests)} decode demand scenarios passed')


if __name__ == '__main__':
    main()
