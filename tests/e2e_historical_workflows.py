"""Two policy revisions through real document HTTP, durable Agent jobs and recorded synthesis."""
import argparse
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import uuid

from e2e_support import Services, eventually, write_report


@contextmanager
def synthesis_fixture():
    calls = []
    key = uuid.uuid4().hex

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert self.path == "/v1/chat/completions" and self.headers["Authorization"] == "Bearer " + key
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            evidence = json.loads(payload["messages"][-1]["content"])
            if evidence["sources"]:
                source, = evidence["sources"]
                calls.append(source)
                answer, ids = f"{source['text']} [{source['chunk_id']}]", [source['chunk_id']]
            else:
                counts = evidence["observations"]
                calls.append(counts)
                answer = " ".join(f"As of {item['as_of'][:10]} there were {item['value']} completed orders." for item in counts)
                ids = []
            result = {"outcome": "success", "answer": answer, "cited_ids": ids, "refusal_reason": None}
            body = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}],
                               "usage": {"prompt_tokens": 100, "completion_tokens": 40}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', key, calls
        finally:
            server.shutdown()
            thread.join(5)


def exercise():
    checks = {}
    with ExitStack() as stack:
        url, key, calls = stack.enter_context(synthesis_fixture())
        agent_env = {'TEMPORAL_FIXTURE_KEY': key, 'AGENT_MODEL_ROUTES_JSON': json.dumps([{
            'name': 'capture-historical-context', 'provider': 'openai', 'model': 'deterministic-extractive-fixture',
            'base_url': url, 'api_key_env': 'TEMPORAL_FIXTURE_KEY', 'purposes': ['synthesis'],
        }])}
        fixture = stack.enter_context(Services(step_timeout=25, agent_env=agent_env))
        goal = 'What is the warehouse return period?'
        revisions = {}
        for days, start in [(14, '2020-01-01T00:00:00Z'), (30, '2022-01-01T00:00:00Z')]:
            saved = fixture.request('POST', '/documents', rag=True, expected=201, data={
                'document_id': 'warehouse-returns', 'title': f'Warehouse returns ({days} days)',
                'text': f'The warehouse return period is {days} days.', 'valid_from': start})
            revisions[days] = saved['revision']
        assert revisions[14] != revisions[30]
        observations = [
            ('historical', '2022-01-01T07:59:59+08:00', '2021-12-31T23:59:59.000000+00:00', 14),
            ('revision_boundary', '2022-01-01T08:00:00+08:00', '2022-01-01T00:00:00.000000+00:00', 30),
            ('current', None, None, 30),
        ]
        for number, (label, requested, canonical, days) in enumerate(observations, 1):
            args = {'top_k': 1, 'mode': 'sparse'}
            if requested:
                args['as_of'] = requested
            workflow = fixture.submit(goal, steps=[{'id': 'lookup', 'tool': 'rag.search', 'args': args},
                                                  {'id': 'answer', 'tool': 'model.summarize', 'depends_on': ['lookup']}])
            state = fixture.finish(workflow, timeout=45)
            assert state['status'] == 'completed', state
            results = {node['id']: node['result'] for node in state['steps']}
            retrieved = results['lookup']
            final = results['answer']
            assert len(calls) == number and final['outcome'] == 'success', (label, len(calls), final, retrieved)
            cited, = final['citations']
            captured = calls[-1]
            assert captured['chunk_id'] == cited['chunk_id'] == retrieved['citations'][0]['chunk_id']
            assert cited['document_id'] == 'warehouse-returns' and cited['revision'] == revisions[days]
            assert captured['text'] == cited['text'] == f'The warehouse return period is {days} days.'
            assert captured['text'] in final['answer']
            if requested:
                assert retrieved['as_of'] == canonical and captured['requested_as_of'] == [canonical]
                assert captured['title'] == cited['title'] == f'Warehouse returns ({days} days)'
                assert captured['revision'] == revisions[days] and captured['origin_source'] == 'local'
                assert captured['valid_from'] == cited['valid_from'] == ('2020' if days == 14 else '2022') + '-01-01T00:00:00.000000+00:00'
                assert captured['valid_to'] == cited['valid_to'] == ('2022-01-01T00:00:00.000000+00:00' if days == 14 else None)
            else:
                assert 'as_of' not in retrieved and 'requested_as_of' not in cited
                assert set(captured) == {'chunk_id', 'document_id', 'text'}
            checks[label] = {'as_of': canonical, 'days': days, 'revision': cited['revision'],
                             'chunk_id': cited['chunk_id'], 'synthesis_source': captured}
        legacy_question = 'What was the historical warehouse return period?'
        legacy_peer = fixture.proxy.fault(legacy_question, ignore_as_of=True)
        workflow = fixture.submit(legacy_question, steps=[
            {'id': 'lookup', 'tool': 'rag.search', 'args': {'mode': 'sparse', 'as_of': observations[0][1]}},
            {'id': 'answer', 'tool': 'model.summarize', 'depends_on': ['lookup']},
        ])
        failed = fixture.finish(workflow)
        lookup, answer = failed['steps']
        assert failed['status'] == 'failed' and lookup['status'] == 'failed' and lookup['attempts'] == 1
        assert answer['attempts'] == 0 and len(calls) == len(observations) and legacy_peer.forwarded == 1
        events = fixture.events(workflow)
        assert 'Historical search requires RAG to confirm the requested as_of' in json.dumps(events)
        checks['legacy_peer_ignored_scope'] = {'workflow_status': 'failed', 'retrieval_attempts': 1,
                                               'synthesis_calls': 0}
        # The first authenticated query has already selected the open revision.
        # Hold its reply until a publication closes that same revision.
        first_question = 'What was the warehouse return period in 2023?'
        first_read = fixture.proxy.fault(first_question, hold_requests=1)
        workflow = fixture.submit(goal, steps=[
            {'id': 'before', 'tool': 'rag.search', 'args': {'question': first_question, 'mode': 'sparse',
                                                           'top_k': 1, 'as_of': '2023-01-01T00:00:00Z'}},
            {'id': 'after', 'tool': 'rag.search', 'depends_on': ['before'],
             'args': {'question': goal, 'mode': 'sparse', 'top_k': 1, 'as_of': '2024-01-01T00:00:00Z'}},
            {'id': 'answer', 'tool': 'model.summarize', 'depends_on': ['before', 'after']},
        ])
        try:
            eventually(lambda: first_read.forwarded == 1, description='first revision lookup')
            fixture.request('POST', '/documents', rag=True, expected=201, data={
                'document_id': 'warehouse-returns', 'title': 'Warehouse returns (45 days)',
                'text': 'The warehouse return period is 45 days.', 'valid_from': '2025-01-01T00:00:00Z',
                'expected_revision': revisions[30]})
        finally:
            first_read.release.set()
        state = fixture.finish(workflow, timeout=45)
        assert state['status'] == 'completed', state
        results = {node['id']: node['result'] for node in state['steps']}
        before, = results['before']['citations']
        after, = results['after']['citations']
        cited, = results['answer']['citations']
        assert before['valid_to'] is None and after['valid_to'] == '2025-01-01T00:00:00.000000+00:00'
        assert before['chunk_id'] == after['chunk_id'] == cited['chunk_id'] == calls[-1]['chunk_id']
        assert cited['revision'] == revisions[30] and cited['valid_to'] == after['valid_to'] == calls[-1]['valid_to']
        assert cited['requested_as_of'] == calls[-1]['requested_as_of'] == before['requested_as_of'] + after['requested_as_of']
        checks['revision_closed_between_lookups'] = {'valid_to': cited['valid_to'], 'requested_as_of': cited['requested_as_of']}
        fixture.request('POST', '/documents', rag=True, expected=201, data={
            'document_id': 'orders', 'title': 'Order history', 'rows': [{'state': 'pending'}],
            'valid_from': '2020-01-01T00:00:00Z'})
        count = {'mode': 'structured', 'row_filters': [{'field': 'state', 'op': 'eq', 'value': 'completed'}],
                 'aggregate': {'operation': 'count'}}
        instants = ['2022-01-01T00:00:00.000000+00:00', '2024-01-01T00:00:00.000000+00:00']
        workflow = fixture.submit('Count completed orders at both snapshots.', steps=[
            {'id': 'first', 'tool': 'rag.search', 'args': {**count, 'as_of': instants[0]}},
            {'id': 'second', 'tool': 'rag.search', 'args': {**count, 'as_of': instants[1]}},
            {'id': 'answer', 'tool': 'model.summarize', 'depends_on': ['first', 'second']},
        ])
        state = fixture.finish(workflow, timeout=45)
        assert state['status'] == 'completed', state
        final = next(step['result'] for step in state['steps'] if step['id'] == 'answer')
        assert final['citations'] == [] and final['observations'] == calls[-1]
        assert sorted(item['as_of'] for item in calls[-1]) == instants
        assert all(item['value'] == 0 and item['matched_rows'] == 0 for item in calls[-1])
        assert all(instant[:10] in final['answer'] for instant in instants)
        checks['scoped_empty_counts'] = {'instants': instants, 'values': [item['value'] for item in calls[-1]]}
    return {'schema': 'agent-document-history-v1', 'passed': True, 'checks': checks,
            'services': ['RAG document HTTP', 'Agent workflow HTTP', 'independent worker', 'recording synthesis fixture']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', required=True)
    args = parser.parse_args()
    report = exercise()
    write_report(args.report, report)
    print(json.dumps({'passed': True, 'checks': list(report['checks'])}))
