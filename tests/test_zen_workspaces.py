"""Configuration tests for Zen workspace selectors."""

import pytest

import toml_edit
import zen_workspaces as zen


@pytest.fixture(autouse=True)
def isolated_locks(tmp_path, monkeypatch):
    monkeypatch.setattr(toml_edit, "lock_dir", lambda: tmp_path / "locks")


def test_legacy_last_nonempty_is_separate_from_saved_list(tmp_path, monkeypatch):
    path = tmp_path / 'zen.conf'
    monkeypatch.setattr(zen, 'ZEN_CONFIG_PATH', path)
    assert zen.load_zen_config() == {'WORKSPACE_ID': None, 'workspaces': []}
    path.write_text('WORKSPACE_ID=old\n WORKSPACE_ID = legacy=value \nWORKSPACE_ID=\n')
    assert zen.load_zen_config() == {'WORKSPACE_ID': 'legacy=value', 'workspaces': []}
    path.write_text('WORKSPACE_ID=legacy\nWORKSPACE_ID_1=wrk_A\n')
    assert zen.load_zen_config(path) == {
        'WORKSPACE_ID': 'legacy',
        'workspaces': [{'index': 1, 'workspaceId': 'wrk_A', 'title': ''}],
    }


def test_reads_do_not_require_a_lock_or_writable_home(tmp_path, monkeypatch):
    path = tmp_path / 'zen.conf'

    def fail_lock():
        raise PermissionError('read-only home')

    monkeypatch.setattr(toml_edit, 'lock_dir', fail_lock)
    assert zen.load_zen_config(path) == {'WORKSPACE_ID': None, 'workspaces': []}
    path.write_text('WORKSPACE_ID_1=wrk_A\n')
    assert zen.load_saved_workspaces(path) == [
        {'index': 1, 'workspaceId': 'wrk_A', 'title': ''}
    ]


def test_numbered_selectors_in_numeric_order(tmp_path):
    path = tmp_path / 'zen.conf'
    path.write_text(
        'WORKSPACE_ID_10=wrk_Ten\nWORKSPACE_ID_3=wrk_A-1_b\n'
        'WORKSPACE_ID_2=wrk_old\nWORKSPACE_ID_2=wrk_A-1_b\n'
        'WORKSPACE_TITLE_2=Team (west)\nWORKSPACE_TITLE_3=Duplicate\n'
        'WORKSPACE_ID_0=wrk_zero\nWORKSPACE_ID_01=wrk_leading\n'
        'WORKSPACE_ID_4=wrk_bad/path\nWORKSPACE_ID_5=private\nCOOKIE=secret\n'
    )
    saved = zen.load_saved_workspaces(path)
    assert saved == [
        {'index': 2, 'workspaceId': 'wrk_A-1_b', 'title': 'Team (west)'},
        {'index': 10, 'workspaceId': 'wrk_Ten', 'title': ''},
    ]
    assert zen.workspace_titles(saved) == ['Team (west)', 'wrk_Ten']


def test_replace_renumbers_and_clear_preserves_credentials_and_fallback(tmp_path):
    path = tmp_path / 'zen.conf'
    unrelated = b'# WORKSPACE_ID_3=comment\r\nCOOKIE=private==\r\nWORKSPACE_ID=wrk_old\r\n'
    path.write_bytes(unrelated + b'WORKSPACE_ID_7=wrk_A\r\nWORKSPACE_TITLE_7=A\r\n'
                     b'WORKSPACE_ID_00=wrk_bad\r\nWORKSPACE_TITLE_09=stale\r\n')
    entries = [{'workspaceId': 'wrk_B', 'title': ' B (2) '}, {'workspaceId': 'wrk_A'}]
    saved = zen.update_zen_workspaces(entries, zen.load_saved_workspaces(path), path)
    assert saved == zen.load_saved_workspaces(path) == [
        {'index': 1, 'workspaceId': 'wrk_B', 'title': 'B (2)'},
        {'index': 2, 'workspaceId': 'wrk_A', 'title': ''},
    ]
    assert path.stat().st_mode & 0o777 == 0o600
    assert zen.update_zen_workspaces([], saved, path) == []
    assert path.read_bytes() == unrelated


@pytest.mark.parametrize('entries', [
    None, [None], [{}], [{'workspaceId': None}], [{'workspaceId': 'wrk_'}],
    [{'workspaceId': 'wrk_é'}], [{'workspaceId': 'wrk_x/y'}], [{'workspaceId': 'private'}],
    [{'workspaceId': 'wrk_A'}, {'workspaceId': 'wrk_A'}],
    [{'workspaceId': 'wrk_A', 'title': 'x\nCOOKIE=private'}],
    [{'workspaceId': 'wrk_A', 'title': 'x' * 41}],
])
def test_invalid_replacement_leaves_file_unchanged(tmp_path, entries):
    path = tmp_path / 'zen.conf'
    path.write_text('COOKIE=private\n')
    with pytest.raises(ValueError) as error:
        zen.update_zen_workspaces(entries, [], path)
    assert 'private' not in str(error.value)
    assert path.read_text() == 'COOKIE=private\n'


def test_snapshot_required_and_checks_id_even_with_same_title(tmp_path):
    path = tmp_path / 'zen.conf'
    saved = zen.update_zen_workspaces([{'workspaceId': 'wrk_A'}], [], path)
    current = zen.update_zen_workspaces([{'workspaceId': 'wrk_B'}], saved, path)
    for expected in (None, {}, [], saved):
        with pytest.raises(ValueError):
            zen.update_zen_workspaces([], expected, path)
    assert zen.load_saved_workspaces(path) == current


def test_only_growth_past_ten_is_rejected(tmp_path):
    path = tmp_path / 'zen.conf'
    entries = [{'workspaceId': f'wrk_{i}'} for i in range(11)]
    with pytest.raises(ValueError):
        zen.update_zen_workspaces(entries, [], path)
    path.write_text(''.join(f'WORKSPACE_ID_{i}=wrk_{i}\n' for i in range(1, 13)))
    assert len(zen.update_zen_workspaces(entries, zen.load_saved_workspaces(path), path)) == 11
