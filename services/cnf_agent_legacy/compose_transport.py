"""Fixed composition tools over operator-owned VM1 SSH; no model commands."""
from .live_transport import SshTransport


class ComposeTransport(SshTransport):
    def clock_now(self):
        if self.release_id is None:raise ValueError('Deploy the immutable release first')
        source=("import datetime,json,pathlib,sys; v=json.load(sys.stdin); "
            "p=pathlib.Path.home()/'.work/cnf-agent-f3a/releases'/v['release_id']; "
            "assert p.is_dir(), 'Unknown release'; "
            "print(json.dumps({'ok':True,'value':{'observed_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),"
            "'domain':'vm1','release_id':v['release_id']}}))")
        return self._python(source,{'release_id':self.release_id},timeout=15)

    def call(self,command,arguments):
        if self.release_id is None:raise ValueError('Deploy the immutable release first')
        if command not in ('inspect','preview','execute','result','online_start','online_preview','online_observe','online_update',
                'feedback_start','feedback_test_start','feedback_observe','feedback_submit'):raise ValueError('Unsupported composition tool')
        source=("import pathlib,runpy; p=pathlib.Path.home()/'.work/cnf-agent-f3a/releases'/"+repr(self.release_id)+
                "/'services/cnf_agent_legacy/compose_worker.py'; runpy.run_path(str(p),run_name='__main__')")
        return self._python(source,{'command':command,'arguments':arguments},timeout=150 if command=='inspect' else 30)
