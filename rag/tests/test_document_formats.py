import json
import sys

import freeze_corpus
import ingest
import pytest
import yaml

from bridgewatch_rag.documents import FORMATS, source_format
from bridgewatch_rag.snapshots import read_snapshot


@pytest.mark.parametrize('uri,expected', [
    ('https://example.org/spec.json?raw=true', 'json'),
    ('spec.YML', 'yaml'), ('guide.html', 'html'), ('guide.txt', 'text'),
    ('guide.rst', 'rst'), ('https://example.org/guide', 'markdown'),
    ('manual.pdf', 'pdf'),
])
def test_format_detection(uri, expected):
    assert source_format({'source_uri': uri}) == expected
    assert source_format({'source_uri': uri, 'format': 'markdown'}) == 'markdown'


def test_large_minified_openapi_preserves_operations_refs_and_paths():
    spec = {'openapi': '3.1.0', 'paths': {
        f'/customers/{i}': {'get': {'operationId': f'getCustomer{i}',
            'description': 'Fetch a customer',
            'responses': {'200': {'$ref': '#/components/responses/Customer'}}}}
        for i in range(100)
    }}
    chunks = list(ingest.chunk_document(json.dumps(spec), 'openapi_json'))
    assert len(chunks) > 1
    for i in range(100):
        assert any(f'getCustomer{i}' in body and f'/paths/~1customers~1{i}' in section
                   and '#/components/responses/Customer' in body for section, body in chunks)
    assert all(len(ingest.tokenizer().encode(body)) <= 700 for _, body in chunks)


@pytest.mark.parametrize('format', ['json', 'openapi_json', 'yaml', 'openapi_yaml'])
def test_structured_unicode_long_values_are_lossless(format):
    value = '🧪日本語 ' * 1000
    document = {'description': value}
    raw = json.dumps(document, ensure_ascii=False) if 'json' in format else yaml.safe_dump(document, allow_unicode=True)
    chunks = list(ingest.chunk_document(raw, format))
    assert all(section == '/description' for section, _ in chunks)
    assert json.loads(''.join(body for _, body in chunks)) == value
    assert all(len(ingest.tokenizer().encode(body)) <= 700 for _, body in chunks)


def test_html_visible_text_excludes_scripts_and_keeps_code():
    html = '<h1>Upgrade</h1><p>Use <code>Client()</code> &amp; retry.</p><script>secret()</script><style>hidden</style><pre>x = 1\ny = 2</pre>'
    text = '\n'.join(body for _, body in ingest.chunk_document(html, 'html'))
    assert 'Upgrade' in text and 'Use Client() & retry.' in text
    assert 'x = 1\ny = 2' in text
    assert 'secret()' not in text and 'hidden' not in text


@pytest.mark.parametrize('format', ['text', 'rst'])
def test_plain_docs_do_not_interpret_fences(format):
    raw = '```unclosed\n' + 'migration instructions\n' * 1000
    chunks = list(ingest.chunk_document(raw, format))
    assert chunks
    assert sum(body.count('migration instructions') for _, body in chunks) == 1000


@pytest.mark.parametrize('raw,format', [('{bad', 'json'), ('x: [', 'yaml'), ('x: &loop [*loop]', 'yaml')])
def test_invalid_structured_inputs_fail(raw, format):
    with pytest.raises((ValueError, yaml.YAMLError)):
        list(ingest.chunk_document(raw, format))


def test_yaml_unsafe_tags_are_rejected():
    with pytest.raises(yaml.YAMLError):
        list(ingest.chunk_document('!!python/object/apply:os.system [echo unsafe]', 'yaml'))


@pytest.mark.parametrize('format', list(FORMATS))
def test_freeze_restore_and_ingestion_dry_run_for_every_format(tmp_path, monkeypatch, capsys, format):
    raw = {'markdown': '# Upgrade\n\nUse newClient.', 'json': '{"client": "newClient"}',
           'openapi_json': '{"openapi":"3.1.0","paths":{}}',
           'yaml': 'client: newClient', 'openapi_yaml': 'openapi: 3.1.0\npaths: {}',
           'html': '<h1>Upgrade</h1><p>Use newClient.</p>',
           'text': 'Use newClient.', 'rst': 'Upgrade\n=======\nUse newClient.'}[format]
    source = tmp_path / ('source.' + FORMATS[format][0])
    source.write_text(raw)
    manifest = tmp_path / 'sources.json'
    manifest.write_text(json.dumps([{'source_type': 'internal', 'provider': 'example',
        'title': 'Upgrade', 'source_uri': str(source), 'format': format}]))
    frozen = tmp_path / 'frozen'
    freeze_corpus.freeze_corpus(manifest, frozen)
    entry = json.loads((frozen / 'manifest.json').read_text())[0]
    assert read_snapshot(entry, frozen / 'manifest.json') == raw
    assert entry['snapshot_path'].endswith('.' + FORMATS[format][0])
    monkeypatch.setattr(ingest, 'source_commit', lambda: 'test')
    monkeypatch.setattr(ingest, 'connect', lambda: pytest.fail('Dry run must not connect'))
    monkeypatch.setattr(sys, 'argv', ['ingest.py', '--manifest', str(frozen / 'manifest.json'),
        '--repo-id', 'format-test', '--dry-run'])
    ingest.main()
    output = capsys.readouterr().out
    assert 'Skipping' not in output
    assert 'Dry run complete: 0 chunks' not in output


@pytest.mark.parametrize('format,raw', [
    ('openapi_json', '{"paths":{"/customers":{"get":{"description":"List customers"}}}}'),
    ('yaml', 'description: List customers'),
    ('html', '<p>List customers</p><script>doNotIndex()</script>'),
])
def test_ingestion_writes_parsed_evidence_and_original_snapshot(tmp_path, monkeypatch, format, raw):
    from contextlib import nullcontext
    calls, rows, uploads, inputs = [], [], [], []

    class Database:
        def execute(self, sql, args):
            calls.append((sql, args))
            return self

        def fetchone(self):
            return None  # No cached embedding.

        def transaction(self):
            return nullcontext()

        def cursor(self):
            return nullcontext(self)

        def executemany(self, sql, args):
            rows.extend(args)

    class Bucket:
        def blob(self, name):
            self.name = name
            return self

        def upload_from_string(self, text, **kwargs):
            uploads.append((self.name, text, kwargs['content_type']))

    class Storage:
        def bucket(self, name):
            return Bucket()

    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps([{'source_type': 'external', 'provider': 'example',
        'title': 'Customers', 'source_uri': 'https://example.com/docs', 'format': format}]))
    monkeypatch.setattr(ingest, 'read_source', lambda source: raw)
    monkeypatch.setattr(ingest, 'source_commit', lambda: 'test')
    monkeypatch.setattr(ingest, 'connect', lambda: nullcontext(Database()))
    monkeypatch.setattr(ingest.storage, 'Client', lambda **kwargs: Storage())
    monkeypatch.setattr(ingest, 'embed', lambda text, task: inputs.append(text) or [0.0] * 768)
    monkeypatch.setattr(sys, 'argv', ['ingest.py', '--manifest', str(manifest), '--repo-id', 'format-test'])
    ingest.main()
    assert len(uploads) == 1
    assert uploads[0][0].endswith('.' + FORMATS[format][0])
    assert uploads[0][1:] == (raw, FORMATS[format][1])
    assert rows and inputs and all('List customers' in row[2] for row in rows)
    assert all('doNotIndex' not in text for text in inputs)
    document = next(args for sql, args in calls if 'INSERT INTO documents' in sql)
    assert document[5].obj['format'] == format
    assert document[5].obj['chunker_version'] == 'structured-documents-v1'


def test_html_image_evidence_requires_publisher_text():
    html = '<p>Diagram</p><img src="secret-name.png" alt="RAG API"><figcaption>Request flow</figcaption>'
    text = ' '.join(body for _, body in ingest.chunk_document(html, 'html'))
    assert 'RAG API' in text and 'Request flow' in text and 'secret-name' not in text
    assert list(ingest.chunk_document('<img src="unlabeled.png">', 'html')) == []
