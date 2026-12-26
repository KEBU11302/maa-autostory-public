"""Job-source regressions. No live MAA, network, or runtime writes."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from autostory import job_search as search, job_sources as sources, jobs
from autostory.common import read_json, write_json


def doc(stage='internal', difficulty=3):
    return dict(stage_name=stage, difficulty=difficulty, opers=[],
                actions=[dict(type='SkillDaemon')])


def page(*rows):
    return dict(data=[dict(id=i, content=json.dumps(d)) for i,d in rows], has_next=False)


class Supplemental(unittest.TestCase):
    def setUp(self):
        tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.root=Path(tmp)
        self.store=object.__new__(jobs.JobStore)
        self.store.cache=self.root/'jobs'
        self.store.catalog=Mock()
        self.store.catalog.maps=[]
        self.store.catalog.code.side_effect=lambda key:'S-1' if key=='internal' else 'S-2'
        self.store.get=Mock(return_value=page((12,doc())))
        self.index=dict(name='author',url='https://example.invalid/author',uploader='A')
        self.config={'prts_indexes':[self.index],'pending_refresh_seconds':3600}
        self.save()
        for mod in (sources,search):
            self.enterContext(patch.object(mod,'ROOT',self.root))
            self.enterContext(patch.object(mod,'check_stop'))
        self.enterContext(patch.object(sources,'MAA',self.root))
        self.enterContext(patch.object(jobs,'check_stop'))
        self.enterContext(patch.object(jobs,'catalogue',return_value={'stages':{
            'S-1:raid':{'stage_id':'internal#f#'}}}))
        self.enterContext(patch.object(search.workflow,'update'))
        self.enterContext(patch.object(search,'query_specs',return_value=[('stage',{'levelKeyword':'internal'})]))
        self.fetch=self.enterContext(patch.object(sources,'cached_public',side_effect=AssertionError))

    def save(self,**base):
        write_json(self.root/'job-sources.json',dict(supplemental=self.config,**base))

    def snapshot(self,*ids):
        self.fetch.side_effect=None
        self.fetch.return_value=dict(uploader='A',total=len(ids),
                                     assignments=[dict(id=i,stageName='internal') for i in ids])

    def pending(self):
        return self.store.pending_candidates('S-1','raid',lambda _:True)

    def test_index_only_resolves_missing_ids_and_checks_mode_and_stage(self):
        self.snapshot(12,13,14,15,16)
        self.store.get.side_effect=[page((12,doc()),(13,doc(difficulty=1))),
                                    page((14,doc('elsewhere')),(15,doc(difficulty=1)),(16,dict(doc(),version=3)))]
        rows=self.pending()
        self.assertEqual({r['id'] for r in rows},{12,16})
        self.assertEqual(self.store.get.call_args.args[1]['copilotIds'],'14,15,16')
        self.assertTrue(all(any(o['kind']=='author_index' for o in row['provenance']) for row in rows))
        self.assertEqual(self.store.last_search['stop_reason'],'eligible')
        self.assertFalse(self.store.last_search['exhausted'])
        self.assertEqual(self.pending(),rows)
        self.assertEqual(self.store.get.call_count,2)

    def test_bad_or_offline_index_uses_bundled_ids_and_marks_incomplete(self):
        self.index['fallback']='data/author.json'
        self.save()
        write_json(self.root/self.index['fallback'],dict(uploader='A',total=2,generatedAt='snapshot',
                                                        stages={'internal':[12],'other':[19]}))
        self.fetch.side_effect=TimeoutError('timeout')
        rows=self.store.search('S-1',mode='raid')
        self.assertEqual([r['id'] for r in rows],[12])
        self.assertEqual(self.store.get.call_count,1)
        meta=self.store.last_search
        self.assertEqual(meta['sources'][1]['revision_mode'],'bundled_snapshot')
        self.assertFalse(meta['complete'])
        self.assertEqual(meta['sources'][1]['jobs'],1)

    def test_invalid_assignment_is_not_executed(self):
        self.snapshot(True)
        self.assertEqual([r['id'] for r in self.pending()],[12])
        self.assertEqual(self.store.get.call_count,1)
        self.assertTrue(self.store.last_search['sources'][1]['errors'])

    def test_cancel_is_not_swallowed_by_optional_sources(self):
        self.fetch.side_effect=InterruptedError('stop')
        with self.assertRaises(InterruptedError):self.pending()

    def test_unrelated_author_response_cannot_inject_jobs(self):
        self.snapshot(17)
        self.store.get.side_effect=[page((12,doc())),page((19,dict(doc(),version=2)))]
        self.assertEqual([r['id'] for r in self.pending()],[12])
        self.assertFalse(self.store.last_search['sources'][1]['complete'])

    def test_stale_refresh_can_fall_back_and_retries(self):
        f=self.store.cache/'S-1-raid-search.json'
        old=[dict(id=15,preview=doc())]
        write_json(f,old)
        stamp=time.time()-4000
        os.utime(f,(stamp,stamp))
        self.store.get.side_effect=jobs.JobServiceUnavailable('offline')
        self.assertEqual(self.pending(),old)
        self.assertFalse(self.store.last_search['sources'][-1]['complete'])
        self.assertEqual(read_json(f),old)
        self.store.get.side_effect=None
        self.snapshot(12)
        self.assertEqual([r['id'] for r in self.pending()],[12])
        self.assertEqual(self.store.get.call_count,2)

    def test_superset_replaces_only_matching_verified_archives(self):
        full=dict(name='full',url='https://a.invalid/f',sha256='a'*64,supersedes_sha256=['b'*64])
        old=dict(name='old',url='https://a.invalid/b',sha256='b'*64)
        self.config['json_archives']=[full]
        self.save(json_archives=[old])
        with patch.object(sources,'archive_documents',return_value=[doc()]) as reader:
            rows,reports=sources.additional_jobs(self.store.cache)
            self.assertEqual(reader.call_count,1)
            self.assertEqual(rows[0]['source'],'full')
            reader.side_effect=[ValueError('bad hash'),[doc()]]
            rows,reports=sources.additional_jobs(self.store.cache)
            self.assertEqual(rows[0]['source'],'old')
            self.assertFalse(reports[-2]['complete'])

    def test_manifest_rejects_mismatched_file_and_skips_other_stages(self):
        ref='c'*40
        source=dict(repository='a/b',ref=ref,manifest='data/manifest.json',path='test')
        self.config['github_repositories']=[source]
        self.save()
        tree=[dict(type='blob',path=f'test/{i}.json',stage_hint=key,document_sha256=sources.sha(doc()))
              for i,key in enumerate(('internal','other'))]
        write_json(self.root/source['manifest'],dict(repository='a/b',sha=ref,truncated=False,tree=tree))
        self.fetch.side_effect=[dict(doc(),version=2)]
        rows,reports=sources.additional_jobs(self.store.cache,code='S-1',catalog=self.store.catalog)
        self.assertFalse(rows)
        self.assertFalse(reports[-1]['complete'])
        self.assertEqual(self.fetch.call_count,1)

    def test_shared_content_is_deduplicated_with_provenance(self):
        self.snapshot(12)
        self.config['json_archives']=[dict(name='full',url='https://a.invalid/f',sha256='a'*64)]
        self.save()
        with patch.object(sources,'archive_documents',return_value=[doc()]):
            rows=self.pending()
        self.assertEqual(len(rows),1)
        self.assertEqual({r['name'] for r in rows[0]['provenance']},{'PRTS Plus','author','full'})

    def test_shipped_indexes_and_fallbacks_match_configuration(self):
        root=Path(__file__).resolve().parents[1]
        cfg=read_json(root/'job-sources.json')
        ext=cfg['supplemental']
        for src in ext['github_repositories']:
            manifest=read_json(root/src['manifest'])
            self.assertEqual((manifest['repository'],manifest['sha']),(src['repository'],src['ref']))
            self.assertTrue(manifest['tree'])
            self.assertTrue(all(row['stage_hint'] and len(row['document_sha256'])==64 for row in manifest['tree']))
        for src in ext['prts_indexes']:
            snapshot=read_json(root/src['fallback'])
            self.assertEqual(snapshot['uploader'],src['uploader'])
            self.assertEqual(snapshot['total'],sum(map(len,snapshot['stages'].values())))
