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

    def test_historical_provenance_needs_an_intact_owner_without_cut_policy(self):
        examples = json.loads(
            (CONTRACT_DIR / 'single-copy.v1.11.json').read_text(encoding='utf-8')
        )
        validator = self._validator('SingleCopyState')
        for key in ('adopted', 'retained'):
            state = examples[key]
            validator.validate(state)
            for changed in (
                dict(policyVersion=3, sponsorBlock=False),
                dict(creatorId=None),
                dict(referenceCount=None),
                dict(outcome='joining'),
                dict(complete=False),
                dict(provenance='new'),
                dict(reason='UNVERIFIED'),
                dict(referenceCount=0 if key == 'adopted' else 1),
                dict(sidecars=[dict(language='en', automatic=True, state='pending')]),
            ):
                with self.subTest(key=key, change=changed):
                    self.assertFalse(validator.is_valid(state | changed))
            self.assertFalse(
                validator.is_valid(
                    {k: v for k, v in state.items() if k != 'provenance'}
                )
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

    def _validator(self, name, *, check_formats=True):
        try:
            import yaml
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest('Full OpenAPI validation needs PyYAML and jsonschema')
        doc = yaml.safe_load((CONTRACT_DIR / 'bridge-openapi.v1.yaml').read_text())
        return Draft202012Validator(
            {
                '$ref': f'#/components/schemas/{name}',
                'components': doc['components'],
            },
            format_checker=(
                Draft202012Validator.FORMAT_CHECKER if check_formats else None
            ),
        )

    def test_occurrence_filter_requires_exact_uuid_length_without_format_checker(self):
        try:
            import yaml
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest('Full OpenAPI validation needs PyYAML and jsonschema')
        doc = yaml.safe_load((CONTRACT_DIR / 'bridge-openapi.v1.yaml').read_text())
        media = doc['paths']['/sources/{sourceUuid}/media']['get']
        param = next(p for p in media['parameters'] if p.get('name') == 'occurrenceIds')
        validator = Draft202012Validator(param['schema'])
        value = 'abcd1234-1234-4321-8765-123456789abc'
        validator.validate([value])
        self.assertFalse(validator.is_valid([value + '\n']))

    def test_removal_path_validates_both_uuids_without_format_checker(self):
        try:
            import yaml
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest('Full OpenAPI validation needs PyYAML and jsonschema')
        doc = yaml.safe_load((CONTRACT_DIR / 'bridge-openapi.v1.yaml').read_text())
        route = '/sources/{sourceUuid}/media/{mediaId}/removal'
        params = doc['paths'][route]['post']['parameters']
        checked = set()
        for param in params:
            if '$ref' in param:
                param = doc['components']['parameters'][param['$ref'].split('/')[-1]]
            if param['in'] != 'path':
                continue
            checked.add(param['name'])
            validator = Draft202012Validator(
                param['schema'] | {'components': doc['components']}
            )
            valid = 'Abcdef12-3456-4789-aBCD-123456789abc'
            validator.validate(valid)
            for invalid in [None, valid + '\n', *self.examples['invalidUuids']]:
                with self.subTest(name=param['name'], value=invalid):
                    self.assertFalse(validator.is_valid(invalid))
        self.assertEqual(checked, {'sourceUuid', 'mediaId'})

    def test_retained_file_evidence_is_optional_and_only_for_a_final_detach(self):
        validator = self._validator('SingleCopyRemoval')
        receipt = self.examples['removals']['retained']
        state = self.examples['states']['retained']
        validator.validate(receipt)
        for changes in (
            {'referenceCount': 1},
            {'referenceCount': None},
            {'reason': 'MEDIA_BUSY'},
            {'fileId': None, 'generation': None},
        ):
            with self.subTest(legacy_receipt=changes):
                self.assertFalse(validator.is_valid(receipt | changes))
        proved = receipt | {'retainedState': state}
        validator.validate(proved)
        for changes in (
            {'outcome': 'detached'},
            {'referenceCount': 1},
            {'reason': 'MEDIA_BUSY'},
            {'fileId': None, 'generation': None},
            {'retainedState': None},
            {'retainedState': state | {'referenceCount': 1}},
            {'retainedState': state | {'outcome': 'reused'}},
            {'retainedState': state | {'reason': 'FILE_MISSING'}},
            {
                'retainedState': state
                | {'complete': False, 'relativePath': None, 'sizeBytes': None}
            },
        ):
            with self.subTest(changes=changes):
                self.assertFalse(validator.is_valid(proved | changes))

    def test_uuid_constraints_without_format_checker(self):
        # JSON Schema format annotations alone cannot enforce UUID versions
        # or variants. Require each identity field to enforce the same rules.
        mixed = 'Abcdef12-3456-4789-aBCD-123456789abc'
        maximum = 'ffffffff-ffff-ffff-ffff-ffffffffffff'
        valid = (
            mixed,
            mixed.upper(),
            '00000000-0000-0000-0000-000000000000',
            maximum,
            maximum.upper(),
        )
        for name, example, fields in (
            (
                'SingleCopyState',
                self.examples['states']['new'],
                ('occurrenceId', 'fileId'),
            ),
            (
                'SingleCopyRemovalRequest',
                self.examples['removalRequest'],
                ('fileId',),
            ),
            (
                'SingleCopyRemoval',
                self.examples['removals']['verified'],
                ('occurrenceId', 'sourceId', 'fileId'),
            ),
        ):
            validator = self._validator(name, check_formats=False)
            for field in fields:
                for value in valid:
                    with self.subTest(schema=name, field=field, valid=value):
                        validator.validate(example | {field: value})
                for value in self.examples['invalidUuids']:
                    with self.subTest(schema=name, field=field, invalid=value):
                        self.assertFalse(validator.is_valid(example | {field: value}))

    def test_snapshot_lifecycle_combinations(self):
        validator = self._validator('SingleCopyState')
        states = self.examples['states']
        for state in states.values():
            validator.validate(state)
        for name, changes in self.examples['validStateChanges'].items():
            for change in changes:
                with self.subTest(name=name, valid=change):
                    validator.validate(states[name] | change)
        for name, changes in self.examples['invalidStateChanges'].items():
            for change in changes:
                with self.subTest(name=name, invalid=change):
                    self.assertFalse(validator.is_valid(states[name] | change))

    def test_integer_limits_match_the_consumer(self):
        maximum = 2**53 - 1
        policy = self.examples['policy']
        refused = self.examples['removals']['refused']
        for name, example, field in (
            ('SingleCopyRemovalRequest', self.examples['removalRequest'], 'generation'),
            ('SingleCopyRemoval', refused, 'generation'),
            ('SingleCopyRemoval', refused, 'referenceCount'),
            ('SingleCopyPolicy', policy, 'version'),
            ('SingleCopyPolicyUpdate', {'sponsorBlock': True}, 'version'),
        ):
            with self.subTest(schema=name, field=field):
                schema = self._validator(name)
                schema.validate(example | {field: maximum})
                self.assertFalse(schema.is_valid(example | {field: maximum + 1}))

    def test_protected_items_require_a_matching_kind_and_snapshot(self):
        media = self._validator('MediaItem')
        protected = self._validator('ProtectedMediaItem')
        state = self.examples['states']['reused']
        plain = {
            'id': state['occurrenceId'],
            'sourceId': self.examples['removals']['verified']['sourceId'],
            'youtubeKey': state['uploadId'],
            'title': 'Concert',
            'publishedAt': None,
            'rawState': 'downloaded',
            'normalizedState': 'downloaded',
            'eligible': True,
            'relativePath': state['relativePath'],
            'filename': state['relativePath'].split('/')[-1],
            'sizeBytes': state['sizeBytes'],
            'downloadedAt': None,
            'retryAt': None,
            'error': None,
        }
        media.validate(plain)
        self.assertFalse(protected.is_valid(plain))
        managed = plain | {'singleCopyKind': 'managed', 'singleCopy': state}
        historical = plain | {'singleCopyKind': 'historical'}
        unclaimed = plain | {
            'singleCopyKind': 'unclaimed',
            'normalizedState': 'queued',
            'rawState': 'queued',
            'relativePath': None,
            'filename': None,
            'sizeBytes': None,
        }
        add = self._validator('AddVideoResult')
        protected_add = self._validator('ManagedAddResult')
        add.validate(plain)
        add.validate(managed)
        protected_add.validate(managed)
        self.assertFalse(protected_add.is_valid(plain))
        for invalid in (historical, unclaimed, plain | {'singleCopyKind': 'managed'}):
            self.assertFalse(add.is_valid(invalid))
            self.assertFalse(protected_add.is_valid(invalid))
        for valid in (managed, historical, unclaimed):
            protected.validate(valid)
        for invalid in (
            plain | {'singleCopy': state},
            plain | {'singleCopyKind': 'managed'},
            plain | {'singleCopyKind': 'other'},
            managed | {'singleCopy': None},
            managed | {'singleCopy': {}},
            historical | {'singleCopy': state},
            unclaimed | {'singleCopy': state},
            unclaimed | {'normalizedState': 'downloaded'},
        ):
            self.assertFalse(media.is_valid(invalid), invalid)
            self.assertFalse(protected.is_valid(invalid), invalid)

    def test_capabilities_and_receipts_obey_schema_conditions(self):
        receipt = self._validator('SingleCopyRemoval')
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
        flags = self._validator('Capabilities')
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
        request = self._validator('SingleCopyRemovalRequest')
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

    def test_shared_invalid_paths_fail_the_openapi_schema(self):
        schema = self._validator('SingleCopyState')
        state = self.examples['states']['reused']
        schema.validate(state)
        for path in self.examples['invalidPaths']:
            with self.subTest(path=path):
                self.assertFalse(schema.is_valid(state | {'relativePath': path}))

    def test_partial_and_out_of_root_payloads_violate_contract(self):
        for fields in (
            *({'relativePath': path} for path in self.examples['invalidPaths']),
            {'outcome': 'available'},
            {'generation': True},
        ):
            with self.subTest(fields=fields), self.assertRaises(AssertionError):
                assert_matches_schema(
                    self, self.examples['states']['reused'] | fields, 'SingleCopyState'
                )
        with self.assertRaises(AssertionError):
            assert_matches_schema(self, {'outcome': 'verified'}, 'SingleCopyRemoval')
