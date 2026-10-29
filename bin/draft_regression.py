"""Verified behavioral feedback for drafts, without candidate validation credit."""
import hashlib
import json
import os
import re
import tempfile

from bin import catalog, dbutil, fix_branches, unity_regression


def _context(branch_id, manifest_sha256):
    if not re.fullmatch('[a-f0-9]{64}', manifest_sha256):
        raise ValueError('Invalid draft manifest identity')
    directory = dbutil.data_home() / 'incomplete-drafts' / manifest_sha256
    raw = (directory / 'manifest.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest_sha256:
        raise ValueError('Draft manifest digest mismatch')
    manifest = json.loads(raw)
    branch = fix_branches.get_branch(branch_id)
    if (manifest['kind'] != 'incomplete-agent-draft-v1'
            or manifest['parent_sha'] != branch['head_sha']
            or any(manifest[key] is not False for key in (
                'agent_completed', 'registered_candidate_advanced',
                'positive_training_signal', 'promotion_allowed'))):
        raise ValueError('Expected an incomplete draft of the current candidate')
    return directory, dict(branch, head_sha=manifest['snapshot_sha'])


def record(branch_id, manifest_sha256, before_receipt, before_xml,
           after_receipt, after_xml, test_paths, expected_assertions):
    directory, draft = _context(branch_id, manifest_sha256)
    evidence, _ = unity_regression.verify_native_pair(
        draft, before_receipt, before_xml, after_receipt, after_xml,
        test_paths, expected_assertions)
    evidence.update(branch_id=branch_id, manifest_sha256=manifest_sha256,
                    test_paths=test_paths, expected_assertions=expected_assertions)
    for raw in (before_xml, after_xml):
        catalog.cas_write(hashlib.sha256(raw).hexdigest(), raw)
    raw = json.dumps(evidence, sort_keys=True).encode()
    digest = hashlib.sha256(raw).hexdigest()
    catalog.cas_write(digest, raw)
    with tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False) as f:
        f.write(digest)
        temporary = f.name
    os.replace(temporary, directory / 'regression-feedback.sha256')
    return digest


def feedback(branch_id, manifest_sha256):
    directory, draft = _context(branch_id, manifest_sha256)
    pointer = directory / 'regression-feedback.sha256'
    if not pointer.exists():
        return None
    digest = pointer.read_text().strip()
    if not re.fullmatch('[a-f0-9]{64}', digest):
        raise ValueError('Invalid draft regression identity')
    raw = catalog.cas_path(digest).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('Draft regression digest mismatch')
    evidence = json.loads(raw)
    if evidence['branch_id'] != branch_id or evidence['manifest_sha256'] != manifest_sha256:
        raise ValueError('Draft regression belongs to another draft')
    before, after = evidence['before_receipt'], evidence['after_receipt']
    xml = []
    for receipt in (before, after):
        identity = receipt['test_xml_sha256']
        if not re.fullmatch('[a-f0-9]{64}', identity):
            raise ValueError('Invalid draft regression XML identity')
        xml.append(catalog.cas_path(identity).read_bytes())
    verified, _ = unity_regression.verify_native_pair(
        draft, before, xml[0], after, xml[1], evidence['test_paths'],
        evidence['expected_assertions'])
    return dict(log_digest=digest, snapshot_sha=draft['head_sha'],
                comparison=verified['comparison'],
                diagnostics=verified['regression_diagnostics'],
                positive_training_signal=False, candidate_approved=False)
