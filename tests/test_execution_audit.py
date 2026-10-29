from bin.execution_audit import scope_evidence


def test_unique_filename_is_only_a_suggestion_not_permission():
    result = scope_evidence(['ChatMessageFeedView.cs'], ['Explorer/Chat/ChatMessageFeedView.cs'])
    assert result['state'] == 'needs-grounding'
    assert result['rules'][0]['matches'] == []
    assert result['rules'][0]['suggestions'] == ['Explorer/Chat/ChatMessageFeedView.cs']


def test_generated_paths_and_ambiguous_names_are_not_silently_rewritten():
    result = scope_evidence(['DCL.Social__20.cpp', 'View.cs'], ['A/View.cs', 'B/View.cs'])
    assert result['rules'][0]['suggestions'] == []
    assert result['rules'][1]['suggestions'] == ['A/View.cs', 'B/View.cs']
    assert result['state'] == 'needs-grounding'


def test_real_globs_and_empty_or_invalid_scopes():
    assert scope_evidence(['Explorer/**/*.cs'], ['Explorer/Chat/View.cs'])['state'] == 'grounded'
    assert scope_evidence([], ['Explorer/Chat/View.cs'])['state'] == 'needs-grounding'
    assert scope_evidence(['../escape.cs'], [])['state'] == 'invalid'


def test_regression_scope_reports_matching_tests_without_expanding_authority():
    from bin.execution_audit import regression_scope_evidence
    source = 'Materials/Systems/ResetMaterialSystem.cs'
    test = 'Materials/Tests/ResetMaterialSystemShould.cs'
    paths = [source, test, 'Other/Tests/ResetMaterialSystemShould.cs']
    files = [source]
    evidence = regression_scope_evidence(files, paths)
    assert evidence['outside_scope'] == [test]
    assert files == [source]
    assert regression_scope_evidence([source, test], paths)['outside_scope'] == []
    assert regression_scope_evidence([source], [source])['state'] == 'no-matching-test-gap-observed'
