"""Run an isolated candidate and market control and freeze the first prospective batch."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE/'runtime'), str(HERE/'runtime/v5'), str(HERE)]
from research.analysis_freeze import digest, verify
from research_program import kpi_score_candidate, kpi_validation, market_baseline, market_score_ranker, prior_team_strength
from research_program.future_validation import read, sha, write_new


def issue(data, artifact, out):
    out.mkdir(parents=True, exist_ok=True)
    engines = {kpi_score_candidate.VERSION:kpi_score_candidate.predict,
               market_score_ranker.VERSION:market_score_ranker.predict,
               prior_team_strength.VERSION:prior_team_strength.predict}
    forecast = engines[artifact['version']]

    candidate_id = {'version':artifact['version'], 'artifact_sha256':artifact['artifact_sha256']}
    if (artifact['version'] == kpi_score_candidate.VERSION and artifact.get('use_xg') is True
            and artifact['selected_recipe'] in ('form_xg', 'blend_25', 'blend_50')):
        candidate_id['required_feature'] = 'prior_team_xg'
    baseline_id = {'version':market_baseline.VERSION,
                   'artifact_sha256':digest({'formula':sha(market_baseline.__file__),
                                            'method':market_baseline.METHOD})}
    batch = kpi_validation.register(data, candidate_id, baseline_id)
    plan = verify(read(batch['path']))
    receipts = {}
    audit_xg = artifact['version'] == kpi_score_candidate.VERSION
    form_forecasts = []
    for row in data:
        fixture = dict(row)
        index = fixture['match_id'].replace(':','-')
        saved = out/(index+'-receipt.json')
        details=out/(index+'-forecast.json')
        if saved.is_file():
            receipt=read(saved)
            record=verify(read(receipt['path']))
            if record['record_sha256']!=receipt['sha256'] or record['payload']['plan_sha256']!=plan['record_sha256']:
                raise ValueError('existing prospective receipt does not match plan')
            if audit_xg:
                expected = record['payload']['candidate'].get('forecast_evidence_sha256')
                if expected and details.is_file():
                    if sha(details) != expected:
                        raise ValueError('candidate detail differs from the frozen forecast')
                    form_forecasts.append(read(details)['candidate'])
                else:
                    form_forecasts.append({})
            receipts[row['match_id']]=receipt
            continue
        if details.is_file():
            evidence=read(details)
            fixture=evidence['fixture']
        else:
            fixture['cutoff_at'] = datetime.now(timezone.utc).isoformat()
            candidate = forecast(artifact, fixture)
            baseline = market_baseline.predict(fixture)
            evidence={'fixture':fixture,'candidate':candidate,'baseline':baseline,
                      'generated_at':datetime.now(timezone.utc).isoformat()}
            write_new(details,evidence)
        if (evidence['fixture']['match_id'] != row['match_id']
                or evidence['candidate'].get('version') != candidate_id['version']
                or evidence['candidate'].get('artifact_sha256') != candidate_id['artifact_sha256']
                or evidence['baseline'].get('version') != baseline_id['version']
                or evidence['baseline'].get('match_id') != row['match_id']):
            raise ValueError('stored forecast evidence differs from registered models or fixture')
        def selection(spec,value,total,wdl):
            return {**spec,'generated_at':evidence['generated_at'],'primary':value.get('primary'),
                    'top3':value.get('top3'),'wdl':wdl,'total_line':total.get('line'),
                    'total_side':total.get('direction'),'forecast_evidence_sha256':sha(details)}
        c,m=evidence['candidate'],evidence['baseline']
        frow=selection(candidate_id,c,c.get('total') or {},c.get('wdl'))
        if 'required_feature' in candidate_id:
            frow.update(feature_triggered=c['feature_triggered'], fallback_reasons=c['fallback_reasons'])
        mrow=selection(baseline_id,m,m.get('full_win_total') or {},m.get('lowest_price_1x2'))
        receipt=kpi_validation.capture(plan,fixture,frow,mrow)
        write_new(saved,receipt)
        receipts[row['match_id']]=receipt
        if audit_xg:
            form_forecasts.append(c)
    result={'register':batch,'matches':receipts}
    location=out/'receipts.json'
    if not location.exists():
        write_new(location,result)
    elif read(location)!=result:
        raise ValueError('output path conflicts with saved prospective batch')
    if audit_xg:
        result['xg_coverage'] = kpi_validation.xg_coverage(form_forecasts)
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures',required=True,type=Path)
    parser.add_argument('--artifact',required=True,type=Path)
    parser.add_argument('--out',required=True,type=Path)
    args=parser.parse_args()
    a=read(args.artifact)
    result=issue(read(args.fixtures),a,args.out)
    print(result['register']['freeze_id'], len(result['matches']))
    if 'xg_coverage' in result:
        print(json.dumps(result['xg_coverage'], ensure_ascii=False, sort_keys=True))
