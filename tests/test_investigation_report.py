import json
import os
import pytest
from bin import investigation_report as report


def valid():
    return {'summary':'Capture can drop queued data','evidence':['src/lib.rs:349 ignores try_send failure'],
            'checks':['No native reproduction performed'], 'unresolved':['Measured latency unknown'], 'owner':'decentraland/client-sdk-unity'}


def test_accepts_explicitly_limited_report_and_removes_control_file(tmp_path):
    p=tmp_path/report.FILENAME;p.write_text(json.dumps(valid()))
    assert report.take(tmp_path)==valid()
    assert not p.exists()


@pytest.mark.parametrize('data', [None, 'I already confirmed this. '*100, {},
    {**valid(),'checks':[]}, {**valid(),'evidence':['same','same']}, {**valid(),'owner':''},
    {**valid(),'summary':'x'*4001}, {**valid(),'extra':'untrusted'}])
def test_missing_or_unstructured_or_invalid_report_is_not_success(tmp_path,data):
    p=tmp_path/report.FILENAME
    if data is not None:p.write_text(data if isinstance(data,str) else json.dumps(data))
    with pytest.raises(ValueError):report.take(tmp_path)


@pytest.mark.parametrize('kind',['symlink','hardlink','fifo','oversized'])
def test_rejects_unsafe_report_files(tmp_path,kind):
    target=tmp_path/'target';target.write_text(json.dumps(valid()));p=tmp_path/report.FILENAME
    if kind=='symlink':p.symlink_to(target)
    elif kind=='hardlink':os.link(target,p)
    elif kind=='fifo':os.mkfifo(p)
    else:p.write_bytes(b'x'*(report.MAX_BYTES+1))
    with pytest.raises(ValueError):report.take(tmp_path)
    assert json.loads(target.read_text())==valid()


def test_readable_report_is_digest_bound_and_does_not_expose_private_logs(tmp_path, monkeypatch):
    import hashlib
    import json
    from bin import investigation_report
    monkeypatch.setenv('DATA_TOURNAMENTS_HOME', str(tmp_path))
    report = {'summary':'Observed source','evidence':['file.cs:1'],'checks':['Not run'],'unresolved':['Runtime verification'],'owner':'example/repo'}
    raw=json.dumps(report,ensure_ascii=False,sort_keys=True).encode()
    digest=hashlib.sha256(raw).hexdigest()
    investigation_report.publish(report,digest)
    saved=tmp_path/'investigation-reports'/(digest+'.json')
    assert saved.read_bytes()==raw
    assert saved.stat().st_mode & 0o777 == 0o640
    assert not (tmp_path/'campaign-vm-logs').exists()
    with pytest.raises(ValueError,match='digest'):
        investigation_report.publish(dict(report,summary='Changed'),digest)
    assert saved.read_bytes()==raw
