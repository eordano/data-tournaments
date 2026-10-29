import sqlite3

from bin.compile_signal_dataset import edit_hunks, eligible_branch, split_by_origin


def database():
    c = sqlite3.connect(':memory:')
    c.executescript('''CREATE TABLE fix_branch(id INTEGER, head_sha TEXT, patch_digest TEXT);
        CREATE TABLE fix_branch_review(fix_branch_id INTEGER,tested_sha TEXT,decision TEXT);
        CREATE TABLE fix_branch_validation(id INTEGER,fix_branch_id INTEGER,tested_sha TEXT,passed INTEGER,green_cmd TEXT);
        CREATE TABLE unity_validation_job(id INTEGER,fix_branch_id INTEGER,head_sha TEXT,platform TEXT,state TEXT,environment_digest TEXT,log_digest TEXT);
        INSERT INTO fix_branch VALUES(1,'new','patch');
        INSERT INTO unity_validation_job VALUES(1,1,'new','windows','passed','env','log');
        INSERT INTO unity_validation_job VALUES(2,1,'new','macos','passed','env','log');''')
    return c


def test_failed_regression_is_not_overridden_by_a_later_compile_pass():
    c=database()
    b={'id':1,'classification':'autonomous','head_sha':'new','patch_digest':'patch'}
    c.execute("INSERT INTO fix_branch_validation VALUES(1,1,'new',0,'native-unity-regression-candidate')")
    c.execute("INSERT INTO fix_branch_validation VALUES(2,1,'new',1,'compile')")
    assert not eligible_branch(c,b)
    c.execute("INSERT INTO fix_branch_validation VALUES(3,1,'new',1,'native-unity-regression-candidate')")
    assert eligible_branch(c,b)


def test_exact_head_positive_signal_excludes_assistance_stale_and_rejected():
    c = database()
    b = {'id': 1, 'classification': 'autonomous', 'head_sha': 'new', 'patch_digest': 'patch'}
    assert eligible_branch(c, b)
    assert not eligible_branch(c, dict(b, classification='manual_recovery'))
    assert not eligible_branch(c, dict(b, classification='supervisor_authored'))
    assert not eligible_branch(c, dict(b, head_sha='old'))
    c.execute("INSERT INTO fix_branch_review VALUES(1,'new','needs_changes')")
    assert not eligible_branch(c, b)


def test_latest_failure_overrides_older_pass_and_environments_must_match():
    c = database()
    b = {'id': 1, 'classification': 'autonomous', 'head_sha': 'new', 'patch_digest': 'patch'}
    c.execute("UPDATE unity_validation_job SET environment_digest='different' WHERE id=2")
    assert not eligible_branch(c, b)
    c.execute("UPDATE unity_validation_job SET environment_digest='env' WHERE id=2")
    c.execute("INSERT INTO unity_validation_job VALUES(3,1,'new','windows','failed','env','log')")
    assert not eligible_branch(c, b)


def test_hunks_keep_real_before_after_and_never_train_diff_headers():
    patch = 'diff --git a/a.cs b/a.cs\n--- a/a.cs\n+++ b/a.cs\n@@ -1,2 +1,2 @@\n context\n-old\n+new\n'
    assert list(edit_hunks(patch)) == [('a.cs', 'context\nold\n', 'context\nnew\n')]


def test_unknown_environments_are_not_matching_verified_environments():
    c = database()
    b = {'id': 1, 'classification': 'autonomous', 'head_sha': 'new', 'patch_digest': 'patch'}
    for missing in (None, ''):
        c.execute('UPDATE unity_validation_job SET environment_digest=?', (missing,))
        assert not eligible_branch(c, b)


def test_all_hunks_of_an_original_stay_in_one_split():
    rows = [{'origin_item_id': g, 'hunk': i} for g in ('a', 'b', 'c', 'd') for i in range(3)]
    train, held = split_by_origin(rows)
    assert len(train) == 9 and len(held) == 3
    assert {r['origin_item_id'] for r in train}.isdisjoint({r['origin_item_id'] for r in held})


def test_readiness_counts_original_work_orders_not_hunks_or_retries():
    from bin.compile_signal_dataset import dataset_readiness
    rows = [{'origin_item_id': 'original-a', 'branch_id': branch}
            for branch in (6, 14) for _ in range(3)]
    excluded = [{'branch_id': 11, 'reason': 'source review rejected'}]
    report = dataset_readiness(rows, excluded)
    assert report['status'] == 'insufficient_independent_work_orders'
    assert report['eligible_rows'] == 6
    assert report['independent_groups'] == 1
    assert report['eligible_branches'] == [6, 14]
    assert report['excluded'] == excluded
    assert report['independent_work_order_success'] is None
    assert report['promotion_allowed'] is False
    rows += [{'origin_item_id': origin, 'branch_id': branch}
             for origin, branch in [('original-b', 7), ('original-c', 8)]]
    assert dataset_readiness(rows, excluded)['status'] == 'ready'


def test_explicit_rejection_excludes_an_otherwise_compiled_positive():
    c = database()
    branch = {'id': 1, 'classification': 'autonomous', 'head_sha': 'new', 'patch_digest': 'patch'}
    c.execute("INSERT INTO fix_branch_review VALUES(1,'old','reject')")
    assert eligible_branch(c, branch)
    c.execute("INSERT INTO fix_branch_review VALUES(1,'new','needs-changes')")
    assert not eligible_branch(c, branch)


def test_reject_decision_blocks_training():
    c = database()
    c.execute("INSERT INTO fix_branch_review VALUES(1,'new','reject')")
    assert not eligible_branch(c, {'id': 1, 'classification': 'autonomous', 'head_sha': 'new', 'patch_digest': 'patch'})


def test_cli_requires_regression_unless_weak_signal_is_explicit():
    from bin.compile_signal_dataset import parse_args
    import pytest
    required = [part for name in ('audit', 'database', 'data-home', 'base', 'out')
                for part in ('--' + name, '/tmp/example-' + name)]
    assert parse_args(required).require_regression is True
    assert parse_args(required + ['--require-regression']).require_regression is True
    assert parse_args(required + ['--allow-compile-only']).require_regression is False
    with pytest.raises(SystemExit):
        parse_args(required + ['--require-regression', '--allow-compile-only'])


def test_explicit_long_window_preserves_budget_without_changing_signal_gate():
    import pytest
    from bin.compile_signal_dataset import parse_args
    required = [arg for name in ('audit', 'database', 'data-home', 'base', 'out')
                for arg in ('--' + name, '/tmp/fixture')]
    assert parse_args(required).max_tokens == 512
    for length in (2, 2048, 24576, 32768):
        args = parse_args(required + ['--max-tokens', str(length)])
        assert args.max_tokens == length
        assert args.require_regression is True
    for length in (1, 32769):
        with pytest.raises(SystemExit):
            parse_args(required + ['--max-tokens', str(length)])


def test_continual_split_keeps_old_holdout_when_new_lower_hash_origin_arrives():
    import hashlib
    origins = sorted([str(i) for i in range(20)], key=lambda x: hashlib.sha256(x.encode()).hexdigest())
    old = [{'origin_item_id': item} for item in origins[1:4]]
    train, held = split_by_origin(old)
    prior = {'train': {r['origin_item_id'] for r in train}, 'validation': {r['origin_item_id'] for r in held}}
    new_train, new_held = split_by_origin(old + [{'origin_item_id': origins[0]}], prior)
    assert new_held == held
    assert origins[0] in {r['origin_item_id'] for r in new_train}
    assert not prior['validation'] & {r['origin_item_id'] for r in new_train}


def test_continual_split_refuses_missing_holdout():
    import pytest
    rows = [{'origin_item_id': item} for item in ('a', 'b', 'c')]
    with pytest.raises(ValueError, match='held-out work orders are missing'):
        split_by_origin(rows, {'train': {'a', 'b'}, 'validation': {'missing'}})


def test_previous_split_verifies_provenance_bytes(tmp_path):
    import hashlib
    import json
    import pytest
    from bin.compile_signal_dataset import previous_split
    files = {}
    for split, origins in [('train', ['a', 'b']), ('validation', ['c'])]:
        name = split + '-provenance.json'
        raw = json.dumps([{'origin_item_id': item} for item in origins]).encode()
        (tmp_path / name).write_bytes(raw)
        files[name] = hashlib.sha256(raw).hexdigest()
    raw = json.dumps({'files': files}).encode()
    (tmp_path / 'manifest.json').write_bytes(raw)
    groups, digest = previous_split(tmp_path)
    assert groups == {'train': {'a', 'b'}, 'validation': {'c'}}
    assert digest == hashlib.sha256(raw).hexdigest()
    (tmp_path / 'validation-provenance.json').write_text('[]')
    with pytest.raises(ValueError, match='digest mismatch'):
        previous_split(tmp_path)


def test_full_context_reads_only_pinned_prefix_not_fixed_worktree(tmp_path):
    import subprocess
    import pytest
    from bin.compile_signal_dataset import contextual_edit
    def git(*args):
        return subprocess.check_output(['git', '-C', str(tmp_path), *args]).decode().strip()
    git('init', '-q')
    git('config', 'user.email', 'test@localhost')
    git('config', 'user.name', 'test')
    (tmp_path/'code.cs').write_text('ExistingAPI();\nBUG();\n')
    git('add', '.'); git('commit', '-qm', 'base'); base=git('rev-parse', 'HEAD')
    (tmp_path/'code.cs').write_text('SECRET_REFERENCE_FIX();\n')
    prompt, provenance=contextual_edit(tmp_path, base, 'code.cs', 'Repair bug', 'BUG();\n')
    assert 'ExistingAPI();' in prompt and 'SECRET_REFERENCE_FIX' not in prompt
    assert provenance['context_base_sha']==base
    with pytest.raises(ValueError, match='exactly once'):
        contextual_edit(tmp_path, base, 'code.cs', 'Repair bug', 'SECRET_REFERENCE_FIX();')
