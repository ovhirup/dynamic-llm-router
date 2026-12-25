"""Deterministic routing evals for Skill++ when_not_to_use / differs_from metadata (#511)."""
import tempfile
import unittest
from pathlib import Path

from llm_router import shared_skills


def _write_skill(root: Path, name: str, frontmatter: str, body: str = '- Rule one.\n'):
    (root / f'{name}.md').write_text(f'---\n{frontmatter}\n---\n{body}', encoding='utf-8')


class SkillRoutingMetadataLoadTests(unittest.TestCase):
    def test_skill_without_optional_fields_matches_legacy_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_skill(
                root,
                'legacy-skill',
                'name: legacy-skill\ndescription: Does one thing well.',
            )
            meta, body = shared_skills.parse_skill_document(
                (root / 'legacy-skill.md').read_text(encoding='utf-8')
            )
            self.assertEqual(meta['name'], 'legacy-skill')
            self.assertEqual(meta['description'], 'Does one thing well.')
            self.assertNotIn('when_not_to_use', meta)
            self.assertNotIn('differs_from', meta)
            self.assertIn('Rule one', body)
            routed = shared_skills.route_skill_candidates(
                ['legacy-skill'],
                'do the one thing',
                directory=root,
            )
            self.assertEqual(routed['selected'], 'legacy-skill')
            self.assertEqual(routed['excluded'], [])

    def test_packaged_review_skill_loads_with_optional_routing_fields(self):
        folder = shared_skills.skills_dir()
        meta, _body = shared_skills.parse_skill_document(
            (folder / 'code-review.md').read_text(encoding='utf-8')
        )
        self.assertEqual(meta['name'], 'code-review')
        self.assertIn('diff review', meta['description'].lower())


class SkillRoutingRenderTests(unittest.TestCase):
    def test_render_class_skills_includes_routing_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = {'class_plugins': {'review': ['code-review']}}
            _write_skill(
                root,
                'code-review',
                (
                    'name: code-review\n'
                    'description: Alpha skill.\n'
                    'when_not_to_use: ["tasks that only need beta"]\n'
                    'differs_from: ["beta: alpha handles alpha work only"]\n'
                ),
            )
            rendered = shared_skills.render_class_skills(policy, 'review', directory=root)
            self.assertIn('When not to use', rendered)
            self.assertIn('tasks that only need beta', rendered)
            self.assertIn('Differs from', rendered)
            self.assertIn('beta:', rendered)
            self.assertNotIn('when_not_to_use:', rendered)

    def test_render_routing_metadata_for_worker_role_dict(self):
        meta = shared_skills.normalize_routing_metadata({
            'name': 'reviewer',
            'description': 'Reviews diffs.',
            'when_not_to_use': 'simplification-only',
            'differs_from': ['simplifier: no defect hunt'],
        })
        block = shared_skills.render_routing_metadata_block(meta)
        self.assertIn('When not to use', block)
        self.assertIn('simplification-only', block)
        self.assertIn('Differs from', block)


class SkillRoutingEvalTests(unittest.TestCase):
    def test_when_not_to_use_excludes_overlapping_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_skill(
                root,
                'diff-review',
                'name: diff-review\ndescription: Review a diff for defects and regressions.',
            )
            _write_skill(
                root,
                'simplify-only',
                (
                    'name: simplify-only\n'
                    'description: Simplify code for clarity while preserving behavior.\n'
                    'when_not_to_use: ["review the diff for defects", "defect hunt"]\n'
                    'differs_from: ["diff-review: does not judge defects"]\n'
                ),
            )
            task = 'Review the diff for defects and run a defect hunt before we merge.'
            result = shared_skills.route_skill_candidates(
                ['diff-review', 'simplify-only'],
                task,
                directory=root,
            )
            self.assertEqual(result['selected'], 'diff-review')
            self.assertEqual(result['excluded'], ['simplify-only'])
            self.assertIn('defect hunt', result['exclusion_reasons']['simplify-only'])

    def test_differs_from_disambiguates_when_both_descriptions_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_skill(
                root,
                'overlap-a',
                (
                    'name: overlap-a\n'
                    'description: Improve code quality in the pull request.\n'
                    'differs_from: ["overlap-b: prefer when the task names simplification or clarity"]\n'
                ),
            )
            _write_skill(
                root,
                'overlap-b',
                (
                    'name: overlap-b\n'
                    'description: Improve code quality in the pull request.\n'
                    'differs_from: ["overlap-a: prefer when the task names review or defects"]\n'
                ),
            )
            task = 'Improve code quality via simplification and clarity in this PR.'
            result = shared_skills.route_skill_candidates(
                ['overlap-a', 'overlap-b'],
                task,
                directory=root,
            )
            self.assertEqual(result['selected'], 'overlap-b')
            self.assertEqual(result['excluded'], [])


class SkillRoutingMalformedTests(unittest.TestCase):
    def test_malformed_when_not_to_use_raises_clear_error(self):
        with self.assertRaises(shared_skills.SkillRoutingMetadataError) as ctx:
            shared_skills.normalize_routing_metadata({
                'name': 'bad',
                'description': 'x',
                'when_not_to_use': 42,
            })
        self.assertIn('when_not_to_use', str(ctx.exception))

    def test_malformed_differs_from_raises_clear_error(self):
        with self.assertRaises(shared_skills.SkillRoutingMetadataError) as ctx:
            shared_skills.normalize_routing_metadata({
                'name': 'bad',
                'description': 'x',
                'differs_from': {'not': 'a list'},
            })
        self.assertIn('differs_from', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()