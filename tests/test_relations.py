import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import relations


def git(*args):
    subprocess.run(['git', '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
                    '-c', 'init.defaultBranch=main', *args], check=True, capture_output=True)


class RelationsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / 'data'
        (self.root / 'config').mkdir(parents=True)
        (self.root / 'config/repos.txt').write_text('acme/web\nacme/api\n')
        self.github = Path(directory.name) / 'github'
        self.config = self.root / 'config/relations.json'

    def repo(self, slug, files=None):
        bare = self.github / f'{slug}.git'
        bare.parent.mkdir(parents=True, exist_ok=True)
        git('init', '--bare', '-q', str(bare))
        seed = Path(tempfile.mkdtemp(dir=self.github)) / slug.replace('/', '-')
        git('init', '-q', str(seed))
        for name, text in (files or {'README.md': f'# {slug}\n'}).items():
            path = seed / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git('-C', str(seed), 'add', '.')
        git('-C', str(seed), 'commit', '-qm', 'fixture')
        git('-C', str(seed), 'push', '-q', str(bare), 'HEAD:refs/heads/main')
        git('-C', str(bare), 'symbolic-ref', 'HEAD', 'refs/heads/main')
        return bare

    def snapshot(self, slug, files):
        work = self.root / 'runs' / relations.safe_name(slug)
        (work / 'src').mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            path = work / 'src' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return work

    def test_inference_only_accepts_known_repositories(self):
        work = self.snapshot('acme/web', {
            'README.md': 'Uses ghcr.io/acme/api:latest and ghcr.io/unknown/other:latest\n',
            'package.json': json.dumps({'dependencies': {'@acme/web': '1', 'acme/api': '2'}}),
        })
        edges = relations.infer(work / 'src', 'acme/web', {'acme/web', 'acme/api'}, {})
        self.assertEqual([edge['to'] for edge in edges], ['acme/api'])
        self.assertEqual(edges[0]['kind'], 'runtime-backend')
        self.assertTrue(any('ghcr.io/acme/api' in item for item in edges[0]['evidence']))

    def test_declared_edge_overrides_inferred_and_suppression_removes_it(self):
        work = self.snapshot('acme/web', {'README.md': 'ghcr.io/acme/api:latest\n'})
        declared = relations.normalize_document({'edges': [{
            'from': 'acme/web', 'to': 'acme/api', 'kind': 'runtime-backend',
            'validation': 'compose',
            'runtime': {'mode': 'image', 'image': 'ghcr.io/acme/api:latest', 'port': 8080},
        }]})
        inferred = relations.infer(work / 'src', 'acme/web', {'acme/web', 'acme/api'}, {})
        merged = relations.merge(declared, inferred)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['source'], 'declared')
        self.assertEqual(merged[0]['runtime']['port'], 8080)
        suppressed = relations.normalize_document({**declared, 'suppress': [
            {'from': 'acme/web', 'to': 'acme/api'}]})
        self.assertEqual(relations.merge(suppressed, inferred), [])

    def test_context_includes_the_inbound_neighbour(self):
        declared = relations.normalize_document({'edges': [{
            'from': 'acme/frontend', 'to': 'acme/web', 'kind': 'runtime-backend',
        }]})
        context = relations.context_for(relations.merge(declared, []), 'acme/web')
        self.assertEqual([item['repo'] for item in context], ['acme/frontend'])
        self.assertEqual(context[0]['direction'], 'inbound')

    def test_materialize_checkouts_related_repositories_and_writes_a_note(self):
        self.repo('acme/api', {'README.md': '# api\n', 'docs/openapi.yaml': 'openapi: 3.0.0\n'})
        work = self.snapshot('acme/web', {'README.md': 'see ghcr.io/acme/api:latest\n'})
        result = relations.materialize(self.config, self.root, 'acme/web', work,
                                       self.root / 'state/context-clones', str(self.github))
        self.assertEqual([item['repo'] for item in result['repos']], ['acme/api'])
        self.assertTrue((work / 'context/acme/api/README.md').is_file())
        self.assertTrue((work / 'context/acme/api/docs/openapi.yaml').is_file())
        index = json.loads((work / 'context/index.json').read_text())
        self.assertEqual(index['target'], 'acme/web')
        self.assertEqual(index['repos'][0]['repo'], 'acme/api')
        self.assertTrue(index['repos'][0]['commit'])
        note = (work / 'itemdb/notes/related-repositories.md').read_text()
        self.assertIn('context/acme/api/', note)
        self.assertIn('related_repos', note)
        self.assertIn('Only this tree may produce findings', note)

    def test_save_and_delete_edge(self):
        edge = relations.save_edge(self.config, {
            'from': 'acme/web', 'to': 'acme/api', 'kind': 'runtime-backend'})
        self.assertEqual(edge['from'], 'acme/web')
        self.assertEqual(len(relations.load(self.config)['edges']), 1)
        relations.delete_edge(self.config, 'acme/web', 'acme/api', suppress=True)
        document = relations.load(self.config)
        self.assertEqual(document['edges'], [])
        self.assertEqual(document['suppress'], [{'from': 'acme/web', 'to': 'acme/api'}])

    def test_deleting_a_target_forgets_its_edges_and_inferred_state(self):
        relations.save_edge(self.config, {'from': 'acme/web', 'to': 'acme/api'})
        relations.save_edge(self.config, {'from': 'acme/api', 'to': 'acme/auth'})
        relations.save_inferred(self.root, 'acme/api', [{
            'from': 'acme/api', 'to': 'acme/auth', 'kind': 'runtime-backend',
            'source': 'inferred', 'confidence': 'high', 'evidence': [],
        }])
        relations.forget(self.config, 'acme/api')
        document = relations.load(self.config)
        self.assertEqual([edge['from'] for edge in document['edges']], [])
        relations.remove_inferred(self.root, 'acme/api')
        self.assertEqual(relations.load_inferred(self.root), {})

    def test_invalid_runtime_is_rejected(self):
        with self.assertRaises(relations.RelationError):
            relations.normalize_edge({'from': 'acme/web', 'to': 'acme/api',
                                      'runtime': {'mode': 'image', 'port': 8080}})
        with self.assertRaises(relations.RelationError):
            relations.normalize_edge({'from': 'acme/web', 'to': 'acme/api',
                                      'runtime': {'mode': 'image', 'image': 'api', 'port': 0}})
        with self.assertRaises(relations.RelationError):
            relations.normalize_edge({'from': 'acme/web', 'to': 'acme/web'})

    def test_summary_marks_declared_and_inferred_edges(self):
        relations.save_edge(self.config, {'from': 'acme/web', 'to': 'acme/api'})
        relations.save_inferred(self.root, 'acme/web', [{
            'from': 'acme/web', 'to': 'acme/auth', 'kind': 'auth-proxy',
            'direction': 'outbound', 'validation': 'static', 'source': 'inferred',
            'confidence': 'high', 'evidence': ['README.md:1 ghcr.io/acme/auth'],
        }])
        summary = relations.summary(self.config, self.root, ['acme/web'])
        sources = {edge['to']: edge['source'] for edge in summary['acme/web']['edges']}
        self.assertEqual(sources, {'acme/api': 'declared', 'acme/auth': 'inferred'})

    def test_source_target_maps_context_paths_back_to_the_related_repository(self):
        # The review layer uses the same path convention as the prompt note.
        from review_records import source_links
        links = source_links('acme/web', 'abc1234', [], {
            'cross_repo_context': 'See `context/acme/api/src/main.go:12-13`.',
        }, {'acme/api': 'def5678'})
        self.assertEqual(links[0]['repo'], 'acme/api')
        self.assertEqual(links[0]['commit'], 'def5678')
        self.assertEqual(links[0]['path'], 'src/main.go')
        self.assertEqual(links[0]['url'],
                         'https://github.com/acme/api/blob/def5678/src/main.go#L12-L13')


if __name__ == '__main__':
    unittest.main()
