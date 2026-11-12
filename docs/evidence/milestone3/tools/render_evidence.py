"""Render selected preserved records without calling cloud services or changing them.

Usage: python3 docs/evidence/milestone3/tools/render_evidence.py
Requires Google Chrome (or CHROME_BIN); uses an isolated temporary profile.
"""
import hashlib
import html
import json
import os
import struct
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def read(name):
    return json.loads((ROOT / 'records' / name).read_text())

def esc(value):
    return html.escape(str(value))

def code(value):
    return '<pre>' + esc(value) + '</pre>'

def table(headers, rows):
    return '<table><thead><tr>' + ''.join('<th>'+esc(x)+'</th>' for x in headers) + '</tr></thead><tbody>' + ''.join('<tr>'+''.join('<td>'+esc(x)+'</td>' for x in row)+'</tr>' for row in rows)+'</tbody></table>'

STYLE = '''body{margin:0;background:#f3f6fa;color:#182436;font:17px/1.5 -apple-system,BlinkMacSystemFont,Arial,sans-serif}main{max-width:1080px;margin:30px auto;padding:30px 36px;background:white;border:1px solid #d6dfeb;border-radius:16px}h1{font-size:32px;line-height:1.2;margin:12px 0 20px}h2{font-size:21px;margin:22px 0 8px}.eyebrow{color:#315a80;letter-spacing:1px;font-size:12px;font-weight:700}.badge{display:inline-block;background:#e0f2e7;color:#146534;padding:6px 12px;border-radius:20px;font-weight:700}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f4f7fb;border:1px solid #dbe3ed;padding:14px;font:14px/1.5 ui-monospace,monospace}table{border-collapse:collapse;width:100%;font-size:16px}th,td{text-align:left;border-bottom:1px solid #dbe3ed;padding:9px 10px;vertical-align:top}th{font-size:13px;color:#536176}.note{background:#edf3f9;border-left:4px solid #6485a6;padding:12px 16px;font-size:15px}footer{font-size:13px;color:#536176;margin-top:20px}.cards{display:flex;gap:12px}.card{flex:1;background:#f1f6fb;padding:14px;border-radius:8px}.card b{display:block;font-size:28px}a{color:#235e91}'''

def page(name, title, body):
    (ROOT/'reports'/name).write_text('<!doctype html><html lang="en"><meta charset="utf-8"><title>'+esc(title)+'</title><style>'+STYLE+'</style><main><div class="eyebrow">PRESERVED NOVEMBER 9, 2026 EXECUTION · LOCAL RECORD VIEW</div><h1>'+esc(title)+'</h1>'+body+'</main></html>')

run=read('evaluation-run.json'); metrics=read('evaluation-metrics.json'); m=metrics['hybrid']
params=(ROOT/'records/dvclive-params.yaml').read_text()
assert run['success'] and run['run_id'] in params
original=(ROOT/'reports/dvclive-report.html').read_text()
assert run['run_id'] in original and str(m['hit_at_1']) in original
cards='<div class="cards">'+''.join('<div class="card">'+label+'<b>'+value+'</b></div>' for label,value in [('Hit@1',f"{m['hit_at_1']:.2%}"),('Hit@5',f"{m['hit_at_5']:.0%}"),('MRR@5',f"{m['mrr']:.4f}")])+'</div>'
page('tracking-summary.html','DVC / DVCLive tracked evaluation', '<p><span class="badge">Successful evaluation</span> &nbsp; Experiment: <b>m3-hybrid-final</b></p>'+cards+'<h2>Tracked configuration and identity</h2>'+code(params)+'<h2>Logged measurements</h2>'+table(['Metric','Recorded value'],[('Scored test questions',m['answerable_count']),('Out-of-corpus diagnostics',m['unanswerable_count']),('Diagnostics returning passages',m['unanswerable_results_returned']),('Mean SQL retrieval (excludes embeddings)',f"{m['retrieval_seconds_mean']*1000:.2f} ms"),('Embedding requests / total embedding time',f"{metrics['embedding_calls']} / {metrics['embedding_seconds']:.3f} s")])+'<p class="note">This is a RAG indexing/evaluation run, not model weight training. One aggregate tracking step is logged per run. Scores apply to four frozen documents / 20 chunks; retrieval has no abstention threshold.</p><footer>Readable rendering of preserved DVCLive parameters and evaluation metrics, cross-checked against the original tracker HTML. <a href="dvclive-report.html">Original DVCLive report</a> · <a href="../records/evaluation-run.json">Full run</a> · <a href="../records/evaluation-metrics.json">Raw metrics</a></footer>')
rows=[]
for q in run['queries'][:5]:
    rows.append((q['id'],q['query'],str(q['evidence_first_ranks'])))
page('evaluation-summary.html','Frozen-corpus retrieval evaluation', '<p><span class="badge">Run succeeded</span></p>'+code('Run: '+run['run_id']+'\nRecorded start (UTC): '+run['started_at'])+cards+'<h2>What was evaluated</h2><p>Hybrid retrieval over four frozen documents / 20 chunks. The test split contains 22 scored questions and four out-of-corpus diagnostics. Expected evidence must match the source URI and all labeled text anchors in a retrieved chunk.</p><h2>Sample query-level results</h2>'+table(['Query ID','Question','Expected evidence rank(s)'],rows)+'<p class="note">All 22 scored questions found their expected evidence in the first five passages. All four out-of-corpus diagnostics also returned passages. This measures retrieval quality, not generated answers, upgrade correctness, or broad generalization.</p><footer>Sample rows are the first five scored queries, in stored order. <a href="evaluation-report.html">Original full report</a> · <a href="../records/evaluation-run.json">Complete query results and citations</a></footer>')
r=read('deployed-response.json'); logs=read('production-request-log.json'); assert r['success'] and r['http_status']==200
request_id=r['response_headers'].get('x-request-id') or r['response_headers'].get('X-Request-ID')
assert any(x['jsonPayload']['request_id']==request_id for x in logs)
request=r['request']; response=r['response']; results=response['results']
curl='curl -i -X POST "'+r['url'].rstrip('/')+'/search" \\\n  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \\\n  -H \'Content-Type: application/json\' \\\n  -d \''+json.dumps(request,separators=(',',':'))+'\''
# A readable excerpt; retain the full original response in its existing JSON file.
excerpt={'query':response['query'],'results':[{'rank':x.get('rank'), 'source_uri':x.get('source_uri'), 'content':x['content'][:230]+'… [excerpt]'} for x in results]}
page('deployed-request.html','Authenticated Cloud Run API response','<p><span class="badge">HTTP 200 · '+str(len(results))+' cited passages</span></p><p>Recorded at '+esc(r['checked_at'])+' (UTC). This view shows the saved execution, not a new request.</p><h2>Reproduce this request</h2>'+code(curl)+'<h2>Recorded response (content excerpts)</h2>'+code(json.dumps(excerpt,ensure_ascii=False,indent=2))+'<h2>Request-to-log correlation</h2>'+table(['Field','Recorded value'],[('Request ID',request_id),('Cloud Run revision',logs[0]['jsonPayload']['revision']),('Model / ranking',logs[0]['jsonPayload']['model']+' / '+logs[0]['jsonPayload']['retrieval_mode']),('Application log status / result count',str(logs[0]['jsonPayload']['status'])+' / '+str(logs[0]['jsonPayload']['result_count']))])+'<p class="note">The same request ID occurs in the response headers and the saved Cloud Logging record. Cloud Run requires an approved Google identity. No authorization token is saved here.</p><footer><a href="../records/deployed-response.json">Full response, headers, corpus and deployment identity</a> · <a href="../records/production-request-log.json">Matching production log</a></footer>')

chrome=os.getenv('CHROME_BIN','/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
shots=[('evaluation-summary.html','01-tracked-evaluation.png',1200,1050),('tracking-summary.html','02-dvclive-tracking.png',1200,1280),('tracked-experiments.html','03-dvc-experiment-comparison.png',1440,880),('deployed-request.html','04-deployed-response.png',1200,1540),('managed-workflow.html','05-managed-workflow.png',1440,1000)]
for report,png,width,height in shots:
    with tempfile.TemporaryDirectory(prefix='bridgewatch-evidence-') as profile:
        subprocess.run([chrome,'--headless','--disable-gpu','--hide-scrollbars','--no-pdf-header-footer','--user-data-dir='+profile,'--window-size='+str(width)+','+str(height),'--screenshot='+str(ROOT/'screenshots'/png),(ROOT/'reports'/report).as_uri()],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    print('Captured',png)
# Keep historical capture identity intact; record this presentation-only refresh separately.
p=ROOT/'capture-provenance.json'; provenance=json.loads(p.read_text())
provenance['presentation_refresh']={'date_et':'2026-11-12','method':'Isolated headless Chrome; readable local views of unchanged November 9 records. No new cloud execution.','generator':'tools/render_evidence.py','screenshots_visually_inspected':False}
for name in list(provenance['files'])+['reports/tracking-summary.html','reports/evaluation-summary.html','tools/render_evidence.py']:
    f=ROOT/name
    if not f.exists(): continue
    raw=f.read_bytes(); info={'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw)}
    if f.suffix=='.png': info['dimensions']=list(struct.unpack('>II',raw[16:24]))
    provenance['files'][name]=info
p.write_text(json.dumps(provenance,indent=2)+'\n')
