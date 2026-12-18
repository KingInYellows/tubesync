"""Contract-only checks. Runtime conformance lives with the gated handlers."""

import json

from django.test import SimpleTestCase

from .test_contract_conformance import CONTRACT_DIR
from .test_endpoints import SCHEMAS, assert_matches_schema


class SingleCopyContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.examples = json.loads(
            (CONTRACT_DIR / 'single-copy.v1.10.json').read_text(encoding='utf-8')
        )

    def test_every_lifecycle_and_receipt_has_an_example(self):
        for name, key in (
            ('SingleCopyState', 'states'),
            ('SingleCopyRemoval', 'removals'),
        ):
            schema = SCHEMAS[name]
            self.assertCountEqual(
                self.examples[key], schema['properties']['outcome']['enum']
            )
            for outcome, value in self.examples[key].items():
                with self.subTest(outcome=outcome):
                    assert_matches_schema(self, value, name)
                    self.assertEqual(value['outcome'], outcome)
                    for track in value.get('sidecars', []):
                        assert_matches_schema(self, track, 'SingleCopySidecar')

    def test_policy_and_verified_removal_are_bound_to_explicit_requests(self):
        assert_matches_schema(self, self.examples['policy'], 'SingleCopyPolicy')
        request = self.examples['removalRequest']
        assert_matches_schema(self, request, 'SingleCopyRemovalRequest')
        proof = self.examples['removals']['verified']
        for key in ('uploadId', 'fileId', 'generation'):
            self.assertEqual(request[key], proof[key])
            self.assertIsNotNone(proof[key])
        self.assertIs(request['deleteFiles'], True)
        self.assertEqual(proof['referenceCount'], 0)

    def test_removal_requires_a_bound_pair_for_explicit_delete(self):
        try:
            import yaml
        except ImportError:
            self.skipTest('PyYAML unavailable')

        schema = yaml.safe_load((CONTRACT_DIR / 'bridge-openapi.v1.yaml').read_text())
        schema = schema['components']['schemas']['SingleCopyRemovalRequest']
        bound, detach = schema['oneOf']
        self.assertEqual(bound['properties']['fileId']['type'], 'string')
        self.assertEqual(bound['properties']['generation']['type'], 'integer')
        self.assertEqual(detach['properties']['fileId']['type'], 'null')
        self.assertEqual(detach['properties']['generation']['type'], 'null')
        required = detach['properties']['deleteFiles']['const']
        self.assertIs(self.examples['detachWithoutFile']['deleteFiles'], required)
        self.assertIsNot(
            self.examples['invalidDeleteWithoutFile']['deleteFiles'], required
        )

    def test_capabilities_and_receipts_obey_schema_conditions(self):
        try:
            import yaml
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest('Full OpenAPI validation needs PyYAML and jsonschema')
        doc = yaml.safe_load((CONTRACT_DIR / 'bridge-openapi.v1.yaml').read_text())
        schemas = doc['components']['schemas']
        receipt = Draft202012Validator(schemas['SingleCopyRemoval'])
        for example in self.examples['removals'].values():
            receipt.validate(example)
        for example in self.examples['invalidVerified']:
            self.assertFalse(receipt.is_valid(example), example)
        for outcome in ('refused', 'pending'):
            value = self.examples['removals'][outcome]
            self.assertFalse(receipt.is_valid(value | {'reason': None}))
        detached = self.examples['removals']['detached']
        self.assertTrue(
            receipt.is_valid(detached | {'fileId': None, 'generation': None})
        )
        for field in ('fileId', 'generation'):
            self.assertFalse(receipt.is_valid(detached | {field: None}))
        flags = Draft202012Validator(schemas['Capabilities'])
        legacy = self.examples['capabilities']['legacy']
        for example in self.examples['capabilities'].values():
            flags.validate(example)
        flags.validate(legacy | {'singleCopy': False, 'singleCopyWrites': False})
        for partial in (
            {'singleCopy': True},
            {'singleCopy': False},
            {'singleCopyWrites': True},
            {'singleCopyWrites': False},
            {'singleCopy': False, 'singleCopyWrites': True},
            {'singleCopy': True, 'singleCopyWrites': 'true'},
            {'singleCopy': None, 'singleCopyWrites': False},
        ):
            self.assertFalse(flags.is_valid(legacy | partial), partial)
        request = Draft202012Validator(schemas['SingleCopyRemovalRequest'])
        request.validate(self.examples['detachWithoutFile'])
        self.assertFalse(request.is_valid(self.examples['invalidDeleteWithoutFile']))

    def test_extension_is_optional_for_legacy_clients(self):
        self.assertNotIn('singleCopy', SCHEMAS['MediaItem']['required'])
        for key in ('singleCopy', 'singleCopyWrites'):
            self.assertNotIn(key, SCHEMAS['Capabilities']['required'])
        for version, flags in self.examples['capabilities'].items():
            self.assertEqual(
                flags.get('singleCopy') is True
                and flags.get('singleCopyWrites') is True,
                version == 'active',
            )

    def test_partial_and_out_of_root_payloads_violate_contract(self):
        for fields in (
            {'relativePath': '../file'},
            {'relativePath': 'creator/../../file'},
            {'relativePath': 'C:/file'},
            {'relativePath': '/host/file'},
            {'outcome': 'available'},
            {'generation': True},
        ):
            with self.subTest(fields=fields), self.assertRaises(AssertionError):
                assert_matches_schema(
                    self, self.examples['states']['reused'] | fields, 'SingleCopyState'
                )
        with self.assertRaises(AssertionError):
            assert_matches_schema(self, {'outcome': 'verified'}, 'SingleCopyRemoval')
