"""Validate source-bound edit proposals without treating syntax as a verified fix."""
import hashlib
import json
from pathlib import PurePosixPath


class EditRejected(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise EditRejected('duplicate_field: '+key)
        result[key] = value
    return result


def validate_edit(raw, *, path, source, old_text):
    """Return edited text in memory; callers retain responsibility for real checks."""
    try:
        edit = json.loads(raw, object_pairs_hook=_unique_object)
    except json.JSONDecodeError as error:
        raise EditRejected('invalid_json: return one JSON object without fences or prose') from error
    keys = {'path', 'source_sha256', 'old_text', 'new_text'}
    if not isinstance(edit, dict) or set(edit) != keys or not all(isinstance(v, str) for v in edit.values()):
        raise EditRejected('invalid_fields: require exactly path, source_sha256, old_text, new_text strings')
    target = PurePosixPath(edit['path'])
    if target.is_absolute() or '..' in target.parts or '\\' in edit['path'] or edit['path'] != path:
        raise EditRejected('wrong_path: use the supplied relative file path')
    if edit['source_sha256'] != hashlib.sha256(source.encode()).hexdigest():
        raise EditRejected('stale_source: use the supplied pre-fix source digest')
    if not old_text or edit['old_text'] != old_text or source.count(old_text) != 1:
        raise EditRejected('wrong_boundary: old_text must equal the supplied unique excerpt')
    if edit['new_text'] == old_text:
        raise EditRejected('empty_edit: replacement must change the excerpt')
    return source.replace(old_text, edit['new_text'], 1)


def example(title, path, source, before, after):
    envelope = {'path': path, 'source_sha256': hashlib.sha256(source.encode()).hexdigest(),
                'old_text': before, 'new_text': after}
    completion = json.dumps(envelope, ensure_ascii=False)
    validate_edit(completion, path=path, source=source, old_text=before)
    supplied = {key: value for key, value in envelope.items() if key != 'new_text'}
    prompt = (f'Task: {title}\nUse only APIs supported by the pre-fix source. '
              'Return one JSON object with exactly path, source_sha256, old_text, new_text. '
              'Copy the supplied fields exactly and supply only the revised excerpt in new_text. '
              'Do not continue the rest of the file. No markdown or explanation.\n\n'
              f'Edit contract:\n{json.dumps(supplied, ensure_ascii=False)}\n\nPre-fix source:\n{source}')
    return prompt, completion


def feedback(raw, *, failed_candidate_sha256=(), **contract):
    try:
        candidate = validate_edit(raw, **contract)
    except EditRejected as error:
        return {'status': 'edit_rejected', 'reason': str(error), 'verified_fix': False}
    digest = hashlib.sha256(candidate.encode()).hexdigest()
    if digest in failed_candidate_sha256:
        return {'status': 'edit_rejected', 'reason': 'repeated_failed_candidate',
                'candidate_sha256': digest, 'verified_fix': False}
    return {'status': 'edit_valid', 'candidate_sha256': digest,
            'verified_fix': False, 'next_step': 'Compile and run the applicable regression tests.'}
